using System.Diagnostics;
using System.Globalization;
using System.Text.RegularExpressions;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// A finished Live TV recording whose clock jumps (#869): the provider closed the stream,
/// Tentacle dialled again and the new stream came with its own clock, hours away. Nothing
/// is lost, but ffprobe (and so Jellyfin) takes the length from the first and last
/// timestamps: a 3 h 45 min game shows as 21.7 h and seeking past the jump misbehaves.
///
/// The check: the probed length against the file's wall-clock window (from when it began,
/// see <see cref="Began"/>, to its last write). Far over it, ffmpeg copies the file
/// (<c>-fflags +genpts+discardcorrupt -c copy</c>: its MPEG-TS input carries on across a
/// timestamp jump instead of keeping it) into a hidden temp file next to it. Far too short for
/// its own bytes (the clock went back, #924) or no duration at all (it went back further, #1033)
/// is copied the same way, and so is one much shorter than its window whose own pieces say it
/// holds more (the clock went back less far: a 4 h game that shows 47 min). The copy takes the
/// recording's place (one rename) only when its length fits the window and its bytes, it
/// kept nearly every byte and the recording didn't change meanwhile; otherwise the copy is
/// deleted and the recording stays as it was.
///
/// Only the file work is here (no Jellyfin types); RecordingRetimeController finds the
/// item, refuses a recording that is still being written and refreshes it afterwards.
/// </summary>
public static class RecordingRetime
{
    /// <summary>The probed length may exceed the wall-clock window by this factor…</summary>
    public const double Slack = 1.25;

    /// <summary>…plus this many seconds before the recording counts as broken.</summary>
    public const double SlackSeconds = 600;

    /// <summary>A file written to this recently may still be recording.</summary>
    public static readonly TimeSpan Settle = TimeSpan.FromMinutes(10);

    /// <summary>The copy must keep this share of the recording's bytes.</summary>
    public const double MinSizeShare = 0.95;

    /// <summary>A window this short for the file's size isn't its real one (no recording is sent this fast).</summary>
    public const double MaxBitsPerSecond = 60_000_000;

    /// <summary>A length under this share of the window is measured by the file's bytes (<see cref="LengthByBytes"/>).</summary>
    public const double ShortShare = 0.7;

    /// <summary>The bytes must hold this many times the probed length before it counts as too short.</summary>
    public const double HoldsMore = 1.5;

    private const long SliceBytes = 64L * 1024 * 1024;

    private const long SpareBytes = 2L * 1024 * 1024 * 1024;

    private static readonly SemaphoreSlim OneAtATime = new(1, 1);

    /// <summary>What the check found or did.</summary>
    public sealed record Outcome(
        string State,
        double? Duration = null,
        double? Wall = null,
        double? After = null,
        string? Error = null);

    /// <summary>True when a probed length is far over its wall-clock window.</summary>
    public static bool TooLong(double duration, double wall) => duration > (wall * Slack) + SlackSeconds;

    /// <summary>
    /// True when a probed length is far too short for the file's bytes (#924): the provider's clock
    /// went back near the end, so the last timestamp lands just after the first (a 4 h game probes
    /// as seconds). Short for its window says nothing (a split recording's later parts, one that
    /// began late); no recording is sent at over <see cref="MaxBitsPerSecond"/>.
    /// </summary>
    public static bool TooShort(double duration, long size) => size * 8 / Math.Max(duration, 1) > MaxBitsPerSecond;

    /// <summary>
    /// How long the file is by its bytes: ffprobe times three pieces of 64 MB inside it (it reads
    /// only their ends, not the recording), and the middle answer is taken for the whole. Unlike the
    /// window this tells a clock that went back from a good short recording (a split's later part,
    /// one that began late): that one's pieces say what the file says. Null for a small file or
    /// pieces ffprobe can't time.
    /// </summary>
    private static async Task<double?> LengthByBytes(string ffprobe, string path, long size, CancellationToken cancellationToken)
    {
        if (size < SliceBytes * 4)
        {
            return null;
        }

        var lengths = new List<double>();
        foreach (var share in new[] { 0.1, 0.5, 0.9 })
        {
            var start = (long)(size * share) / 188 * 188;      // a whole MPEG-TS packet
            var end = Math.Min(size, start + SliceBytes);
            var piece = string.Create(CultureInfo.InvariantCulture, $"subfile,,start,{start},end,{end},,:{path}");
            if (await Probe(ffprobe, piece, cancellationToken).ConfigureAwait(false) is { } seconds && seconds > 0)
            {
                lengths.Add(seconds * size / (end - start));
            }
        }

        lengths.Sort();
        return lengths.Count == 3 ? lengths[1] : null;
    }

    /// <summary>
    /// When a recording began (#900): the earliest of Jellyfin's DateCreated, the programme's
    /// start the server knows (its booking, else the guide) and the start in the file name
    /// (Jellyfin names it after the programme's start in its own time zone, "… 2026_10_30_13_45_00.ts").
    /// DateCreated alone isn't it: a refresh as the recording stops resets it to about its last
    /// write (a 1 s window, so a good recording was copied for nothing), and one still recording
    /// carries local time stamped as UTC. One that didn't stop normally keeps that (#931): west of
    /// UTC hours before the programme, so a DateCreated before the programme counts only as the
    /// pre-padding it could be (<see cref="MaxPrePadding"/>), and its local-time reading may be it.
    /// </summary>
    public static DateTime Began(string path, DateTime createdUtc, DateTime? startUtc)
    {
        DateTime? programme = null;
        foreach (var other in new[] { startUtc, NamedStart(path) })
        {
            if (other is { } t && t != default && (programme is null || Utc(t) < programme))
            {
                programme = Utc(t);
            }
        }

        var created = Utc(createdUtc);
        if (programme is not { } p)
        {
            return created;
        }

        // Before the programme only as a pre-padding: of its UTC and local-time readings (the stamp
        // of a recording still recording), the latest that is one; none, the programme's start.
        var began = p;
        foreach (var reading in new[] { created, AsLocal(createdUtc) })
        {
            if (reading is { } r && r < p && r >= p - MaxPrePadding && (began == p || r > began))
            {
                began = r;
            }
        }

        return began;
    }

    /// <summary>The longest pre-padding a recording has (Tentacle's rules allow 0–6 h), plus a few minutes.</summary>
    public static readonly TimeSpan MaxPrePadding = TimeSpan.FromHours(6) + TimeSpan.FromMinutes(10);

    private static DateTime? AsLocal(DateTime stamp)
    {
        try
        {
            return TimeZoneInfo.ConvertTimeToUtc(DateTime.SpecifyKind(stamp, DateTimeKind.Unspecified), TimeZoneInfo.Local);
        }
        catch (ArgumentException)
        {
            return null;    // a time the clock skipped (the spring change)
        }
    }

    /// <summary>A date as UTC (one without a kind is taken as UTC, as Jellyfin stores them).</summary>
    public static DateTime Utc(DateTime date) =>
        date.Kind == DateTimeKind.Unspecified ? DateTime.SpecifyKind(date, DateTimeKind.Utc) : date.ToUniversalTime();

    private static DateTime? NamedStart(string path)
    {
        var m = Regex.Match(Path.GetFileName(path), @"(\d{4}_\d{2}_\d{2}_\d{2}_\d{2}_\d{2})(?: - \d+)*\.ts$", RegexOptions.IgnoreCase);
        if (!m.Success
            || !DateTime.TryParseExact(m.Groups[1].Value, "yyyy_MM_dd_HH_mm_ss", CultureInfo.InvariantCulture, DateTimeStyles.None, out var local))
        {
            return null;
        }

        try
        {
            return TimeZoneInfo.ConvertTimeToUtc(local, TimeZoneInfo.Local);
        }
        catch (ArgumentException)
        {
            return null;    // a time the clock skipped (the spring change)
        }
    }

    /// <summary>The hidden temp file the copy is written to (same folder, so the swap is one rename).</summary>
    public static string TempPath(string path) =>
        Path.Combine(Path.GetDirectoryName(path) ?? ".", "." + Path.GetFileName(path) + ".retime.tmp");

    /// <summary>
    /// Checks one finished recording and, when its clock jumps and <paramref name="dryRun"/>
    /// is false, puts a retimed copy in its place. States: ok, retimed, would_retime (dry
    /// run: the copy was good and is deleted), not_fixed (the copy wasn't good, nothing
    /// changed), recording (written to within <see cref="Settle"/>), busy (another check
    /// runs), no_window, no_space, missing, failed.
    /// </summary>
    public static async Task<Outcome> Run(
        string ffmpeg,
        string ffprobe,
        string path,
        DateTime beganUtc,
        bool dryRun,
        ILogger? logger,
        CancellationToken cancellationToken)
    {
        if (!await OneAtATime.WaitAsync(0, cancellationToken).ConfigureAwait(false))
        {
            return new Outcome("busy");
        }

        try
        {
            return await RunLocked(ffmpeg, ffprobe, path, beganUtc, dryRun, logger, cancellationToken).ConfigureAwait(false);
        }
        finally
        {
            OneAtATime.Release();
        }
    }

    private static async Task<Outcome> RunLocked(
        string ffmpeg,
        string ffprobe,
        string path,
        DateTime beganUtc,
        bool dryRun,
        ILogger? logger,
        CancellationToken cancellationToken)
    {
        var file = new FileInfo(path);
        if (!file.Exists)
        {
            return new Outcome("missing");
        }

        var written = file.LastWriteTimeUtc;
        var size = file.Length;
        if (DateTime.UtcNow - written < Settle)
        {
            return new Outcome("recording");
        }

        var wall = (written - Utc(beganUtc)).TotalSeconds;
        if (wall <= 0 || size * 8 / wall > MaxBitsPerSecond)
        {
            return new Outcome("no_window", Wall: Math.Max(0, wall));
        }

        // No duration at all is a clock that went back further still (#1033: a 3.6 h game whose
        // clock stepped back twice probes duration=N/A): copied the same way. A file ffmpeg
        // can't read fails at the copy, and a copy without a duration is never swapped in.
        var duration = await Probe(ffprobe, path, cancellationToken).ConfigureAwait(false);
        if (duration is { } probed && !TooLong(probed, wall) && !TooShort(probed, size)
            && !(probed < wall * ShortShare
                 && await LengthByBytes(ffprobe, path, size, cancellationToken).ConfigureAwait(false) is { } holds
                 && holds > probed * HoldsMore))
        {
            return new Outcome("ok", duration, wall);
        }

        var free = new DriveInfo(file.DirectoryName ?? "/").AvailableFreeSpace;
        if (free < size + SpareBytes)
        {
            return new Outcome("no_space", duration, wall);
        }

        var temp = TempPath(path);
        DeleteQuietly(temp);
        logger?.LogInformation(
            "[Tentacle] Recording {Path}: probed {Duration} s in a {Wall:F0} s window, copying it with continuous timestamps{Dry}",
            path, duration?.ToString("F0", CultureInfo.InvariantCulture) ?? "no duration", wall, dryRun ? " (dry run)" : string.Empty);
        var swapped = false;
        try
        {
            // Copying runs at disk speed; allow 10 MB/s and never less than 10 minutes.
            var limit = TimeSpan.FromSeconds(Math.Max(600, size / (10 * 1024 * 1024)));
            var error = await Remux(ffmpeg, path, temp, limit, cancellationToken).ConfigureAwait(false);
            if (error is not null)
            {
                return new Outcome("failed", duration, wall, Error: error);
            }

            var after = await Probe(ffprobe, temp, cancellationToken).ConfigureAwait(false);
            var copied = new FileInfo(temp).Length;
            var shorter = duration is { } was && !TooLong(was, wall) && after < was;      // was too short, and still is
            if (after is null || shorter || TooLong(after.Value, wall) || TooShort(after.Value, copied) || copied < size * MinSizeShare)
            {
                logger?.LogWarning(
                    "[Tentacle] Recording {Path}: the copy isn't right ({After} s, {Copied} of {Size} bytes); left as it was",
                    path, after?.ToString("F0", CultureInfo.InvariantCulture) ?? "no duration", copied, size);
                return new Outcome("not_fixed", duration, wall, after);
            }

            file.Refresh();
            if (!file.Exists || file.Length != size || file.LastWriteTimeUtc != written)
            {
                return new Outcome("recording", duration, wall, after);
            }

            if (dryRun)
            {
                return new Outcome("would_retime", duration, wall, after);
            }

            // The end of the recording stays its last write, so a later check finds the same window.
            File.SetLastWriteTimeUtc(temp, written);
            File.Move(temp, path, overwrite: true);
            swapped = true;
            logger?.LogInformation(
                "[Tentacle] Recording {Path}: retimed, {Duration} s → {After:F0} s",
                path, duration?.ToString("F0", CultureInfo.InvariantCulture) ?? "no duration", after);
            return new Outcome("retimed", duration, wall, after);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            return new Outcome("failed", duration, wall, Error: ex.Message);
        }
        finally
        {
            // Whatever happened (a bad copy, a dry run, a cancelled request), no copy is left behind.
            if (!swapped)
            {
                DeleteQuietly(temp);
            }
        }
    }

    /// <summary>The container's duration in seconds, as ffprobe reads it (Jellyfin does the same).</summary>
    public static async Task<double?> Probe(string ffprobe, string path, CancellationToken cancellationToken)
    {
        var (code, output, _) = await RunProcess(
            ffprobe,
            new[] { "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path },
            TimeSpan.FromMinutes(2),
            cancellationToken).ConfigureAwait(false);
        return code == 0 && double.TryParse(output.Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out var seconds) && seconds > 0
            ? seconds
            : null;
    }

    private static async Task<string?> Remux(string ffmpeg, string input, string output, TimeSpan limit, CancellationToken cancellationToken)
    {
        var (code, _, error) = await RunProcess(
            ffmpeg,
            new[]
            {
                "-nostdin", "-v", "error", "-y", "-fflags", "+genpts+discardcorrupt", "-i", input,
                "-map", "0", "-c", "copy", "-f", "mpegts", output,
            },
            limit,
            cancellationToken).ConfigureAwait(false);
        if (code == 0 && File.Exists(output))
        {
            return null;
        }

        var last = error.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).LastOrDefault();
        return code == -1 ? "ffmpeg took too long" : $"ffmpeg exited {code}: {last ?? "no message"}";
    }

    private static async Task<(int Code, string Output, string Error)> RunProcess(
        string file, IEnumerable<string> arguments, TimeSpan limit, CancellationToken cancellationToken)
    {
        var info = new ProcessStartInfo
        {
            FileName = file,
            CreateNoWindow = true,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        foreach (var argument in arguments)
        {
            info.ArgumentList.Add(argument);
        }

        using var process = new Process { StartInfo = info };
        process.Start();
        try
        {
            // nice 19: a copy must never slow down someone watching
            process.PriorityClass = ProcessPriorityClass.Idle;
        }
        catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception or PlatformNotSupportedException)
        {
        }

        var output = process.StandardOutput.ReadToEndAsync(cancellationToken);
        var error = process.StandardError.ReadToEndAsync(cancellationToken);
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(limit);
        try
        {
            await process.WaitForExitAsync(timeout.Token).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            try
            {
                process.Kill(true);
            }
            catch (InvalidOperationException)
            {
            }

            cancellationToken.ThrowIfCancellationRequested();
            return (-1, string.Empty, string.Empty);
        }

        return (process.ExitCode, await output.ConfigureAwait(false), await error.ConfigureAwait(false));
    }

    private static void DeleteQuietly(string path)
    {
        try
        {
            File.Delete(path);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
        }
    }
}
