using System.Globalization;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// A Live TV recording that is still being written (.ts), listed as an HLS
/// EVENT playlist of byte ranges of the file itself (#929): no remux.
///
/// Why: Jellyfin plays a recording in progress through an ffmpeg remux from
/// 0:00 at no more than 10× (<c>-readrate 10</c>), so the part already
/// recorded can't be reached for minutes, and its <c>-copyts</c> remux stops
/// at the first clock reset of the provider's stream. A player reading the
/// file by byte range has the whole recorded part at once.
///
/// How: the file is read once, as it grows (<see cref="Pump"/> reads only
/// what was written since the last call). A segment starts at the last PAT
/// before a keyframe (the random-access flag, or an H.264 SPS/IDR or HEVC
/// IRAP/VPS/SPS at the start of the access unit: some provider streams never
/// set the flag), about <see cref="SegmentSeconds"/> apart; a step of the
/// video clock starts a segment with <c>#EXT-X-DISCONTINUITY</c>. Lost sync
/// (a provider cut that left a partial packet) is found again. The file is
/// kept open, so a recording replaced on disk later (the after-recording
/// check's retimed copy) never shifts the ranges of a list already handed
/// out. No Jellyfin types: the tests compile this file on its own.
/// </summary>
public sealed class GrowingIndex : IDisposable
{
    /// <summary>About how long a segment is.</summary>
    public const double SegmentSeconds = 6.0;

    private const int P = 188;
    private const int Chunk = P * 5576;          // ~1 MB a read
    private const double OneFrame = 0.04;          // a frame, where only one end is known

    private readonly object _lock = new();
    private readonly SafeFileHandle _handle;
    private readonly byte[] _buf = new byte[Chunk];
    private readonly List<Segment> _segments = new();
    private readonly List<int> _audioPids = new();
    private readonly List<string> _audio = new();

    private long _pos;
    private long _lastPat = -1;
    private int _pmtPid = -1;
    private int _videoPid = -1;
    private bool _hevc;
    private string? _video;
    private long _pmtCrc = -1;                    // the PMT read last (its CRC): a re-dial may bring another
    private int _target = 10;                     // #EXT-X-TARGETDURATION: only ever grows (an EVENT list keeps it)

    // the open segment
    private bool _open;
    private long _curStart;
    private double _curPts;
    private bool _curDisc;
    private double _high;                         // highest pts on the current clock
    private double? _last;                        // last frame's pts
    private long _lastAt = -1;                    // where the last frame started

    // a frame start whose keyframe-ness the next video packet decides
    private bool _pending;
    private long _pendingAt;
    private double _pendingPts;

    private bool _disposed;

    /// <summary>Opens <paramref name="path"/> for reading, shared with its writer (and a delete).</summary>
    public GrowingIndex(string path)
    {
        Path = path;
        _handle = File.OpenHandle(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
        LastUsed = DateTime.UtcNow;
    }

    /// <summary>The file listed.</summary>
    public string Path { get; }

    /// <summary>When a player last asked for the list or a range (UTC).</summary>
    public DateTime LastUsed { get; set; }

    /// <summary>How far the file has been read.</summary>
    public long Indexed
    {
        get { lock (_lock) { return _pos; } }
    }

    /// <summary>The video codec ("h264", "hevc", "mpeg2", "other"), null until the PMT was read.</summary>
    public string? Video
    {
        get { lock (_lock) { return _video; } }
    }

    /// <summary>The audio streams, in PMT order: "aac-lc", "aac-main", "aac", "aac-latm", "mp2", "ac3", "eac3", "other".</summary>
    public IReadOnlyList<string> Audio
    {
        get { lock (_lock) { return _audio.ToArray(); } }
    }

    /// <summary>The segments listed so far.</summary>
    public int Count
    {
        get { lock (_lock) { return _segments.Count; } }
    }

    /// <summary>The length of what's listed, in seconds.</summary>
    public double Seconds
    {
        get { lock (_lock) { return _segments.Sum(s => s.Duration); } }
    }

    /// <summary>The file's size now (it grows while it records).</summary>
    public long Length => RandomAccess.GetLength(_handle);

    /// <summary>Reads what was written since the last call (at most <paramref name="maxBytes"/>).</summary>
    public void Pump(long maxBytes = long.MaxValue)
    {
        lock (_lock)
        {
            ObjectDisposedException.ThrowIf(_disposed, this);
            var end = RandomAccess.GetLength(_handle);
            long done = 0;
            while (done < maxBytes)
            {
                var avail = end - _pos;
                if (avail < P * 3)
                {
                    break;
                }

                var n = (int)Math.Min(Math.Min(avail, Chunk), Math.Max(P * 3, maxBytes - done));
                var read = RandomAccess.Read(_handle, _buf.AsSpan(0, n), _pos);
                if (read <= 0)
                {
                    break;
                }

                var used = Process(read);
                if (used <= 0)
                {
                    break;
                }

                _pos += used;
                done += used;
            }
        }
    }

    /// <summary>Reads <paramref name="buffer"/>.Length bytes at <paramref name="offset"/> (fewer at the end).</summary>
    public int Read(long offset, Span<byte> buffer) => RandomAccess.Read(_handle, buffer, offset);

    /// <summary>
    /// The HLS playlist; each segment's URI is <paramref name="uri"/>. <paramref name="ended"/>:
    /// the recording is over (and was pumped to its end), so the open segment is listed to the
    /// end of the file and the list ends with <c>#EXT-X-ENDLIST</c>. <paramref name="caughtUp"/>: everything
    /// written so far was read, said with <c>#EXT-X-TENTACLE-CAUGHT-UP</c> (players skip unknown tags).
    /// </summary>
    public string Playlist(string uri, bool ended, bool caughtUp = false)
    {
        lock (_lock)
        {
            var segs = new List<Segment>(_segments);
            if (ended && _open && _pos > _curStart)
            {
                segs.Add(new Segment(_curStart, _pos - _curStart, Math.Max(_high - _curPts + OneFrame, OneFrame), _curDisc));
            }

            _target = Math.Max(_target, (int)Math.Ceiling(segs.Count == 0 ? 0 : segs.Max(s => s.Duration)));
            var target = _target;
            var sb = new StringBuilder(64 + (segs.Count * (40 + uri.Length)));
            // EXT-X-START: a plain Play starts at 0:00 like a finished recording, not at the live end
            // (Tentacle's Watch live seeks there itself)
            sb.Append("#EXTM3U\n#EXT-X-VERSION:4\n#EXT-X-TARGETDURATION:").Append(target)
              .Append("\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n");
            foreach (var s in segs)
            {
                if (s.Discontinuity)
                {
                    sb.Append("#EXT-X-DISCONTINUITY\n");
                }

                sb.Append("#EXTINF:").Append(s.Duration.ToString("0.000", CultureInfo.InvariantCulture)).Append(",\n")
                  .Append("#EXT-X-BYTERANGE:").Append(s.Length).Append('@').Append(s.Offset).Append('\n')
                  .Append(uri).Append('\n');
            }

            if (caughtUp)
            {
                // players ignore a tag they don't know; Tentacle's web page reads it (the whole recorded part is listed)
                sb.Append("#EXT-X-TENTACLE-CAUGHT-UP\n");
            }

            if (ended)
            {
                sb.Append("#EXT-X-ENDLIST\n");
            }

            return sb.ToString();
        }
    }

    /// <summary>
    /// A single <c>bytes=</c> range of a file of <paramref name="size"/> bytes as (from, to), the whole
    /// file without one; (-1, -1) when it can't be served.
    /// </summary>
    public static (long From, long To) ByteRange(string header, long size)
    {
        if (string.IsNullOrWhiteSpace(header))
        {
            return size > 0 ? (0, size - 1) : (-1, -1);
        }

        if (!header.StartsWith("bytes=", StringComparison.OrdinalIgnoreCase) || header.Contains(',', StringComparison.Ordinal))
        {
            return (-1, -1);
        }

        var spec = header[6..].Trim();
        var dash = spec.IndexOf('-', StringComparison.Ordinal);
        if (dash < 0)
        {
            return (-1, -1);
        }

        var a = spec[..dash].Trim();
        var b = spec[(dash + 1)..].Trim();
        if (a.Length == 0)
        {
            // the last N bytes
            return long.TryParse(b, out var last) && last > 0 && size > 0 ? (Math.Max(0, size - last), size - 1) : (-1, -1);
        }

        if (!long.TryParse(a, out var from) || from < 0 || from >= size)
        {
            return (-1, -1);
        }

        if (b.Length == 0)
        {
            return (from, size - 1);
        }

        return long.TryParse(b, out var to) && to >= from ? (from, Math.Min(to, size - 1)) : (-1, -1);
    }

    /// <inheritdoc />
    public void Dispose()
    {
        lock (_lock)
        {
            if (_disposed)
            {
                return;
            }

            _disposed = true;
            _handle.Dispose();
        }
    }

    // Packets in _buf[0..read) at file offset _pos; returns the bytes used (whole packets,
    // or skipped garbage). Keeps enough at the end to find sync again next time.
    private int Process(int read)
    {
        var i = 0;
        while (i + P <= read)
        {
            if (_buf[i] != 0x47 || (i + P < read && _buf[i + P] != 0x47))
            {
                var j = Resync(i + 1, read);
                if (j < 0)
                {
                    // none here: keep the last two packets' worth to look again with more data
                    return Math.Max(i, read - (2 * P));
                }

                i = j;
                continue;
            }

            Packet(i, _pos + i);
            i += P;
        }

        return i;
    }

    // The first offset from `from` where three packets in a row start with the sync byte.
    private int Resync(int from, int read)
    {
        for (var k = from; k + (2 * P) < read; k++)
        {
            if (_buf[k] == 0x47 && _buf[k + P] == 0x47 && _buf[k + (2 * P)] == 0x47)
            {
                return k;
            }
        }

        return -1;
    }

    private void Packet(int o, long at)
    {
        var b = _buf;
        if ((b[o + 1] & 0x80) != 0)
        {
            return; // transport error
        }

        var pusi = (b[o + 1] & 0x40) != 0;
        var pid = ((b[o + 1] & 0x1F) << 8) | b[o + 2];
        var afc = (b[o + 3] >> 4) & 3;
        var ps = 4 + ((afc & 2) != 0 ? 1 + b[o + 4] : 0);
        if ((afc & 1) == 0 || ps >= P)
        {
            return;
        }

        if (pid == 0)
        {
            if (pusi)
            {
                _lastPat = at;
                Pat(o + ps, o + P);    // every time: a re-dial may come back with other ids
            }

            return;
        }

        if (pid == _pmtPid)
        {
            if (pusi)
            {
                Pmt(o + ps, o + P);
            }

            return;
        }

        if (pid == _videoPid)
        {
            if (pusi)
            {
                if (_pending)
                {
                    Frame(_pendingAt, _pendingPts, false);
                    _pending = false;
                }

                VideoStart(o, ps, at, afc);
            }
            else if (_pending)
            {
                var k = Nals(o + ps, o + P);
                Frame(_pendingAt, _pendingPts, k == true);
                _pending = false;
            }

            return;
        }

        if (pusi && _audio.Contains("aac"))
        {
            var idx = _audioPids.IndexOf(pid);
            if (idx >= 0 && _audio[idx] == "aac")
            {
                _audio[idx] = AacProfile(o + ps, o + P) ?? "aac";
            }
        }
    }

    private void Pat(int a, int end)
    {
        var t = a + 1 + _buf[a];
        if (t + 12 > end || _buf[t] != 0)
        {
            return;
        }

        var len = ((_buf[t + 1] & 0x0F) << 8) | _buf[t + 2];
        var stop = Math.Min(end, t + 3 + len - 4);
        for (var e = t + 8; e + 4 <= stop; e += 4)
        {
            var program = (_buf[e] << 8) | _buf[e + 1];
            if (program != 0)
            {
                var pmt = ((_buf[e + 2] & 0x1F) << 8) | _buf[e + 3];
                if (pmt != _pmtPid)
                {
                    _pmtPid = pmt;
                    _pmtCrc = -1;
                }

                return;
            }
        }
    }

    private void Pmt(int a, int end)
    {
        var t = a + 1 + _buf[a];
        if (t + 12 > end || _buf[t] != 2)
        {
            return;
        }

        var len = ((_buf[t + 1] & 0x0F) << 8) | _buf[t + 2];
        if (len < 13 || t + 3 + len > end)
        {
            return; // a PMT over more than one packet: not read (never seen in a recording)
        }

        // the same table as last time (by its CRC; muxers restart at version 0 after a re-dial)
        var c = t + 3 + len - 4;
        var crc = ((long)_buf[c] << 24) | ((long)_buf[c + 1] << 16) | ((long)_buf[c + 2] << 8) | _buf[c + 3];
        if (crc == _pmtCrc)
        {
            return;
        }

        _pmtCrc = crc;
        _audioPids.Clear();
        _audio.Clear();
        _videoPid = -1;
        _hevc = false;
        var stop = t + 3 + len - 4;
        var e = t + 12 + (((_buf[t + 10] & 0x0F) << 8) | _buf[t + 11]);
        string? video = null;
        while (e + 5 <= stop)
        {
            var type = _buf[e];
            var pid = ((_buf[e + 1] & 0x1F) << 8) | _buf[e + 2];
            var info = ((_buf[e + 3] & 0x0F) << 8) | _buf[e + 4];
            string? audio = type switch
            {
                0x0F => "aac",
                0x11 => "aac-latm",
                0x03 or 0x04 => "mp2",
                0x81 => "ac3",
                0x87 => "eac3",
                0x06 => Descriptor(e + 5, Math.Min(stop, e + 5 + info)),
                _ => null,
            };
            if (video is null && type is 0x1B or 0x24 or 0x02)
            {
                video = type == 0x1B ? "h264" : type == 0x24 ? "hevc" : "mpeg2";
                _videoPid = pid;
                _hevc = type == 0x24;
            }
            else if (audio is not null)
            {
                _audioPids.Add(pid);
                _audio.Add(audio);
            }

            e += 5 + info;
        }

        _video = video ?? "other";
    }

    // A private-data stream's codec from its descriptors (DVB AC-3 / E-AC-3), else null.
    private string? Descriptor(int d, int end)
    {
        while (d + 2 <= end)
        {
            if (_buf[d] == 0x6A)
            {
                return "ac3";
            }

            if (_buf[d] == 0x7A)
            {
                return "eac3";
            }

            d += 2 + _buf[d + 1];
        }

        return null;
    }

    // "aac-lc" / "aac-main" from the first ADTS header in a PES packet, null when not found.
    private string? AacProfile(int a, int end)
    {
        if (a + 9 > end || _buf[a] != 0 || _buf[a + 1] != 0 || _buf[a + 2] != 1)
        {
            return null;
        }

        var p = a + 9 + _buf[a + 8];
        for (; p + 3 <= end; p++)
        {
            if (_buf[p] == 0xFF && (_buf[p + 1] & 0xF6) == 0xF0)
            {
                return ((_buf[p + 2] >> 6) & 3) switch { 0 => "aac-main", 1 => "aac-lc", _ => "aac-other" };
            }
        }

        return null;
    }

    private void VideoStart(int o, int ps, long at, int afc)
    {
        var a = o + ps;
        if (a + 14 > o + P || _buf[a] != 0 || _buf[a + 1] != 0 || _buf[a + 2] != 1 || (_buf[a + 7] & 0x80) == 0)
        {
            return;
        }

        var q = a + 9;
        double pts = ((long)((_buf[q] >> 1) & 7) << 30 | (long)_buf[q + 1] << 22 | (long)(_buf[q + 2] >> 1) << 15
                      | (long)_buf[q + 3] << 7 | (long)(_buf[q + 4] >> 1)) / 90000.0;
        var rai = (afc & 2) != 0 && _buf[o + 4] > 0 && (_buf[o + 5] & 0x40) != 0;
        if (rai)
        {
            Frame(at, pts, true);
            return;
        }

        var key = Nals(a + 9 + _buf[a + 8], o + P);
        if (key is null)
        {
            // nothing decisive in this packet: the next one of the video says
            _pending = true;
            _pendingAt = at;
            _pendingPts = pts;
            return;
        }

        Frame(at, pts, key.Value);
    }

    // true: a keyframe's NAL (H.264 IDR/SPS, HEVC IRAP/VPS/SPS, MPEG-2 sequence header);
    // false: a picture that isn't one; null: neither in these bytes.
    private bool? Nals(int p, int end)
    {
        for (; p + 3 < end; p++)
        {
            if (_buf[p] != 0 || _buf[p + 1] != 0 || _buf[p + 2] != 1)
            {
                continue;
            }

            int n = _buf[p + 3];
            if (_video == "mpeg2")
            {
                if (n == 0xB3)
                {
                    return true;
                }

                if (n == 0x00)
                {
                    return false;
                }
            }
            else if (_hevc)
            {
                var t = (n >> 1) & 0x3F;
                if ((t >= 16 && t <= 21) || t == 32 || t == 33)
                {
                    return true;
                }

                if (t <= 9)
                {
                    return false;
                }
            }
            else
            {
                var t = n & 0x1F;
                if (t == 5 || t == 7)
                {
                    return true;
                }

                if (t == 1)
                {
                    return false;
                }
            }

            p += 3;
        }

        return null;
    }

    private void Frame(long at, double pts, bool key)
    {
        var step = _last.HasValue && !(pts - _last.Value > -1.0 && pts - _last.Value < 5.0);
        var prevAt = _lastAt;
        _last = pts;
        _lastAt = at;
        if (!_open)
        {
            if (key)
            {
                _open = true;
                _curStart = _lastPat >= 0 && _lastPat <= at ? _lastPat : at;
                _curPts = pts;
                _curDisc = false;
                _high = pts;
            }

            return;
        }

        // A clock step cuts the segment where it is, keyframe or not: no segment holds two clocks
        // (a re-dial that comes back mid-GOP starts with pictures the player drops until a keyframe).
        if (step || (key && pts - _curPts >= SegmentSeconds))
        {
            // at the PAT just before this frame, if there is one since the last frame; else at the frame
            var start = _lastPat > _curStart && _lastPat > prevAt && _lastPat <= at ? _lastPat : at;
            var d = step ? _high - _curPts + OneFrame : pts - _curPts;
            if (start > _curStart)
            {
                _segments.Add(new Segment(_curStart, start - _curStart, Math.Max(d, OneFrame), _curDisc));
                _curStart = start;
                _curDisc = step;
            }
            else
            {
                _curDisc |= step;
            }

            _curPts = pts;
            _high = pts;
            return;
        }

        _high = Math.Max(_high, pts);
    }

    private readonly record struct Segment(long Offset, long Length, double Duration, bool Discontinuity);
}
