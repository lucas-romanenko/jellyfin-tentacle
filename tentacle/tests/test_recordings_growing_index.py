"""A recording in progress, listed by byte range instead of remuxed (#929).

Rob, Dec 2026: Jellyfin plays a recording that is still recording through an
ffmpeg remux from 0:00 at no more than 10x (`-readrate 10`): a viewer 45 min
into a game can't seek past the 2 minutes remuxed so far, and Jellyfin's
`-copyts` remux stops at the provider's first clock reset (one game stopped
1 h 38 min in). Lucas chose the byte-range playlist: the plugin lists the
growing .ts as an HLS EVENT playlist of ~6 s `#EXT-X-BYTERANGE` segments,
`#EXT-X-DISCONTINUITY` where the clock steps, `#EXT-X-ENDLIST` once it ended.

The plugin's GrowingIndex.cs (no Jellyfin types) is compiled and run here on
made-up recordings: H.264 + AAC from ffmpeg, a second part on another clock
joined after a cut packet (as a provider re-dial does), written in random
pieces while it is indexed (skipped without dotnet or ffmpeg).

Run from the tentacle/ directory:  python tests/hermetic.py test_recordings_growing_index
"""
import os
import random
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from tmp_dirs import temp_dir

PLUGIN = Path("../tentacle-plugin")

HARNESS = r'''
using Jellyfin.Plugin.Tentacle.Services;

var mode = args[0];
if (mode == "grow")
{
    // copy args[1] into args[2] in random pieces (seed args[3]), indexing after each
    var src = File.ReadAllBytes(args[1]);
    var rnd = new Random(int.Parse(args[3]));
    using var w = new FileStream(args[2], FileMode.Create, FileAccess.Write, FileShare.ReadWrite | FileShare.Delete);
    w.Write(src, 0, 1000); w.Flush();
    using var idx = new GrowingIndex(args[2]);
    var at = 1000;
    while (at < src.Length)
    {
        var n = Math.Min(src.Length - at, rnd.Next(1, 400_000));
        w.Write(src, at, n); w.Flush(); at += n;
        idx.Pump();
    }
    idx.Pump();
    Console.Write(idx.Playlist("rec.ts", true));
}
else if (mode == "once" || mode == "live")
{
    using var idx = new GrowingIndex(args[1]);
    idx.Pump();
    Console.WriteLine("#CODECS " + idx.Video + " " + string.Join(",", idx.Audio));
    Console.Write(idx.Playlist("rec.ts", mode == "once"));
}
else if (mode == "copyrule")
{
    int? first = args[2] == "-" ? null : int.Parse(args[2]);
    Console.Write(GrowingCopyRule.MayUseList(args[1], first, long.Parse(args[3]), long.Parse(args[4])) ? "yes" : "no");
}
else if (mode == "range")
{
    var (a, b) = GrowingIndex.ByteRange(args[1], long.Parse(args[2]));
    Console.Write(a + " " + b);
}
else if (mode == "replaced")
{
    // a list handed out, then the file replaced on disk (the retimed copy): the ranges still read the old bytes
    using var idx = new GrowingIndex(args[1]);
    idx.Pump();
    File.Copy(args[2], args[1] + ".new");
    File.Move(args[1] + ".new", args[1], true);
    var buf = new byte[188];
    idx.Read(0, buf);
    Console.Write(Convert.ToHexString(buf));
}
'''


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=300)


def _segments(playlist):
    """[(offset, length, duration, discontinuity)] from a playlist."""
    out, disc, dur = [], False, None
    for line in playlist.splitlines():
        if line == "#EXT-X-DISCONTINUITY":
            disc = True
        elif line.startswith("#EXTINF:"):
            dur = float(line[8:].rstrip(","))
        elif line.startswith("#EXT-X-BYTERANGE:"):
            n, o = line[17:].split("@")
            out.append((int(o), int(n), dur, disc))
            disc = False
    return out


@unittest.skipUnless(shutil.which("dotnet") and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "needs dotnet and ffmpeg")
class GrowingRecording(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        d = Path(temp_dir(cls))
        cls.dir = d
        major = subprocess.run(["dotnet", "--version"], capture_output=True, text=True, timeout=60).stdout.split(".")[0]
        (d / "h.csproj").write_text(
            f"<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><OutputType>Exe</OutputType>"
            f"<TargetFramework>net{major}.0</TargetFramework><Nullable>enable</Nullable>"
            f"<ImplicitUsings>enable</ImplicitUsings></PropertyGroup>"
            f"<ItemGroup><Compile Include=\"{(PLUGIN / 'Services/GrowingIndex.cs').resolve()}\" />"
            f"<Compile Include=\"{(PLUGIN / 'Services/GrowingCopyRule.cs').resolve()}\" /></ItemGroup></Project>")
        (d / "Program.cs").write_text(HARNESS)
        (d / "tmp").mkdir()
        cls.env = {**os.environ, "TMPDIR": str(d / "tmp"), "DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                   "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1", "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "1"}
        built = subprocess.run(["dotnet", "build", "--disable-build-servers", "-nologo", "-v", "q", "-o",
                                str(d / "out"), str(d / "h.csproj")], capture_output=True, text=True, timeout=600,
                               env=cls.env)
        assert built.returncode == 0, built.stdout[-3000:]

        # 60 s, then a re-dial onto another clock 30 s long, joined after a cut packet
        src = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=frequency=440",
               "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
               "-c:a", "aac", "-b:a", "64k", "-f", "mpegts"]
        _ffmpeg(*src[:8], "-t", "60", *src[8:], str(d / "a.ts"))
        _ffmpeg(*src[:8], "-t", "30", *src[8:], "-output_ts_offset", "5000", str(d / "b.ts"))
        a, b = (d / "a.ts").read_bytes(), (d / "b.ts").read_bytes()
        cls.plain = d / "plain.ts"
        cls.plain.write_bytes(a)
        cls.joined = d / "joined.ts"
        cls.joined.write_bytes(a + b[:100] + b)          # the cut left 100 bytes of a packet
        # some provider edge groups never set the random-access flag: keyframes by their NALs
        no_rai = bytearray(a)
        for o in range(0, len(no_rai) - 187, 188):
            if no_rai[o + 3] & 0x20 and no_rai[o + 4] > 0:
                no_rai[o + 5] &= ~0x40 & 0xFF
        cls.no_rai = d / "no_rai.ts"
        cls.no_rai.write_bytes(bytes(no_rai))
        # a re-dial that comes back mid-GOP (1 s into a 2 s GOP), and one with other PIDs
        mid = cls._packet_after(b, 1.0)
        cls.midgop = d / "midgop.ts"
        cls.midgop.write_bytes(a + b[mid:])
        _ffmpeg(*src[:8], "-t", "30", *src[8:], "-output_ts_offset", "5000", "-mpegts_start_pid", "0x300",
                str(d / "e.ts"))
        cls.samepmt = d / "samepmt.ts"      # the same PMT PID and version 0, other stream PIDs
        cls.samepmt.write_bytes(a + (d / "e.ts").read_bytes())
        _ffmpeg(*src[:8], "-t", "30", *src[8:], "-output_ts_offset", "5000", "-mpegts_pmt_start_pid", "0x1200",
                "-mpegts_start_pid", "0x300", str(d / "c.ts"))
        cls.otherpids = d / "otherpids.ts"
        cls.otherpids.write_bytes(a + (d / "c.ts").read_bytes())
        cls.hevc = d / "hevc.ts"
        _ffmpeg(*src[:8], "-t", "20", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
                "keyint=50:min-keyint=50:scenecut=0:log-level=error", "-c:a", "aac", "-f", "mpegts", str(cls.hevc))

    @staticmethod
    def _packet_after(data, seconds):
        """The offset of the first video PES start whose PTS is `seconds` past the first one."""
        first = None
        for o in range(0, len(data) - 187, 188):
            if data[o] != 0x47 or not data[o + 1] & 0x40:
                continue
            afc = (data[o + 3] >> 4) & 3
            ps = 4 + (1 + data[o + 4] if afc & 2 else 0)
            q = data[o + ps:o + ps + 14]
            if len(q) < 14 or q[:3] != b"\0\0\1" or q[3] != 0xE0 or not q[7] & 0x80:
                continue
            pts = (((q[9] >> 1) & 7) << 30 | q[10] << 22 | (q[11] >> 1) << 15 | q[12] << 7 | q[13] >> 1) / 90000
            first = pts if first is None else first
            if pts - first >= seconds:
                return o
        raise AssertionError("no such frame")

    def video_pts(self, data, o, n):
        """The first and last video PTS in data[o:o+n], by ffprobe."""
        piece = self.dir / "piece.ts"
        piece.write_bytes(data[o:o + n])
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time",
                              "-of", "csv=p=0", str(piece)], capture_output=True, text=True, timeout=60).stdout.split()
        times = [float(t.strip(",")) for t in out if t.strip(",") not in ("", "N/A")]
        return min(times), max(times)

    def run_h(self, *args):
        out = subprocess.run(["dotnet", str(self.dir / "out" / "h.dll"), *map(str, args)],
                             capture_output=True, text=True, timeout=300, env=self.env)
        self.assertEqual(0, out.returncode, out.stderr)
        return out.stdout

    def test_the_codecs_come_from_the_pmt(self):
        self.assertIn("#CODECS h264 aac-lc", self.run_h("once", self.plain))

    def test_a_plain_recording_lists_in_about_6_s_segments_that_add_up(self):
        segs = _segments(self.run_h("once", self.plain))
        self.assertGreaterEqual(len(segs), 9)
        self.assertAlmostEqual(60.0, sum(s[2] for s in segs), delta=1.0)
        self.assertTrue(all(5.9 <= s[2] <= 8.1 for s in segs[:-1]), segs)
        self.assertFalse(any(s[3] for s in segs))
        # back to back, from the first PAT to the end of the file
        for prev, nxt in zip(segs, segs[1:]):
            self.assertEqual(prev[0] + prev[1], nxt[0])
        self.assertEqual(self.plain.stat().st_size, segs[-1][0] + segs[-1][1])

    def test_every_segment_starts_with_a_pat_and_opens_on_a_keyframe(self):
        data = self.plain.read_bytes()
        for i, (o, n, _, _) in enumerate(_segments(self.run_h("once", self.plain))):
            self.assertEqual(0x47, data[o])
            self.assertEqual(0, ((data[o + 1] & 0x1F) << 8) | data[o + 2], f"segment {i} doesn't start with the PAT")
            piece = self.dir / "piece.ts"
            piece.write_bytes(data[o:o + n])
            first = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                                    "frame=key_frame", "-read_intervals", "%+#1", "-of", "csv=p=0", str(piece)],
                                   capture_output=True, text=True, timeout=60).stdout.replace(",", " ").split()
            self.assertEqual("1", first[0] if first else None, f"segment {i}")

    def test_keyframes_without_the_random_access_flag_are_found_by_their_nals(self):
        self.assertEqual(self.run_h("once", self.plain), self.run_h("once", self.no_rai))

    def test_hevc_lists_too(self):
        pl = self.run_h("once", self.hevc)
        self.assertIn("#CODECS hevc aac-lc", pl)
        segs = _segments(pl)
        self.assertGreaterEqual(len(segs), 3)
        self.assertAlmostEqual(20.0, sum(s[2] for s in segs), delta=1.0)

    def test_a_re_dial_mid_gop_is_cut_where_the_clock_steps(self):
        # no segment holds two clocks, and the tag is on the segment the new clock starts in
        data = self.midgop.read_bytes()
        segs = _segments(self.run_h("once", self.midgop))
        steps = [i for i, s in enumerate(segs) if s[3]]
        self.assertEqual(1, len(steps), segs)
        for i, (o, n, _, _) in enumerate(segs):
            lo, hi = self.video_pts(data, o, n)
            self.assertLess(hi - lo, 10, f"segment {i} spans {lo}..{hi}")
        self.assertGreater(self.video_pts(data, *segs[steps[0]][:2])[0], 4000)
        self.assertAlmostEqual(60.0, sum(s[2] for s in segs[:steps[0]]), delta=1.0)

    def test_a_re_dial_with_other_ids_keeps_the_list_growing(self):
        segs = _segments(self.run_h("once", self.otherpids))
        self.assertEqual(1, sum(1 for s in segs if s[3]))
        self.assertAlmostEqual(90.0, sum(s[2] for s in segs), delta=1.5)

    def test_a_re_dial_with_the_same_pmt_version_but_other_pids_keeps_growing(self):
        segs = _segments(self.run_h("once", self.samepmt))
        self.assertAlmostEqual(90.0, sum(s[2] for s in segs), delta=1.5)

    def test_a_plain_play_starts_at_the_beginning(self):
        self.assertIn("#EXT-X-START:TIME-OFFSET=0,PRECISE=YES", self.run_h("live", self.plain))

    def test_the_caught_up_mark_only_when_asked(self):
        self.assertNotIn("#EXT-X-TENTACLE-CAUGHT-UP", self.run_h("live", self.plain))

    def test_the_list_only_where_jellyfin_would_copy(self):
        base = "/videos/x/live.m3u8?DeviceId=d&VideoCodec=h264&AudioCodec=aac&AudioStreamIndex=1&SegmentContainer=ts"
        cases = [
            ((base, "1", 0, 0), "yes"),
            ((base + "&TranscodeReasons=ContainerNotSupported", "1", 0, 0), "yes"),
            ((base + "&TranscodeReasons=ContainerNotSupported,ContainerBitrateExceedsLimit", "1", 0, 0), "no"),
            ((base + "&TranscodeReasons=VideoProfileNotSupported", "1", 0, 0), "no"),
            ((base + "&SubtitleMethod=Encode&SubtitleStreamIndex=3", "1", 0, 0), "no"),
            ((base.replace("AudioStreamIndex=1", "AudioStreamIndex=2"), "1", 0, 0), "no"),   # the second language
            ((base, "-", 0, 0), "yes"),
            ((base, "1", 9_000_000, 3_000_000), "no"),        # a 3 Mbit/s cap, a 9 Mbit/s file
            ((base, "1", 2_000_000, 3_000_000), "yes"),
        ]
        for (url, first, rate, cap), want in cases:
            self.assertEqual(want, self.run_h("copyrule", url, first, rate, cap), url)

    def test_a_clock_step_is_a_discontinuity_and_the_lengths_stay_right(self):
        segs = _segments(self.run_h("once", self.joined))
        steps = [i for i, s in enumerate(segs) if s[3]]
        self.assertEqual(1, len(steps), segs)
        self.assertAlmostEqual(60.0, sum(s[2] for s in segs[:steps[0]]), delta=1.0)
        self.assertAlmostEqual(30.0, sum(s[2] for s in segs[steps[0]:]), delta=1.0)
        self.assertLess(max(s[2] for s in segs), 8.5)

    def test_the_cut_packet_is_found_past_and_the_second_part_is_listed(self):
        data = self.joined.read_bytes()
        segs = _segments(self.run_h("once", self.joined))
        step = next(s for s in segs if s[3])
        self.assertEqual(0x47, data[step[0]])
        self.assertEqual(len(data), segs[-1][0] + segs[-1][1])

    def test_ffmpeg_reads_the_whole_list_without_an_error(self):
        pl = self.dir / "list.m3u8"
        pl.write_text(self.run_h("once", self.joined).split("\n", 1)[1].replace("rec.ts", self.joined.name))
        out = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-allowed_extensions", "ALL",
                              "-i", str(pl), "-map", "0", "-c", "copy", "-f", "null", "-"],
                             capture_output=True, text=True, timeout=300)
        self.assertEqual(0, out.returncode, out.stderr)
        self.assertNotIn("rror", out.stderr)

    def test_while_it_records_the_open_segment_waits_and_the_list_has_no_end(self):
        live = self.run_h("live", self.plain)
        done = self.run_h("once", self.plain)
        self.assertNotIn("#EXT-X-ENDLIST", live)
        self.assertTrue(done.rstrip().endswith("#EXT-X-ENDLIST"))
        self.assertEqual(len(_segments(done)) - 1, len(_segments(live)))
        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", live)

    def test_a_list_made_as_the_file_grows_is_the_one_made_in_one_pass(self):
        once = self.run_h("once", self.joined).split("\n", 1)[1]
        for seed in (1, 2, 3, 4):
            grown = self.run_h("grow", self.joined, self.dir / f"grow{seed}.ts", seed)
            self.assertEqual(once, grown, f"seed {seed}")

    def test_the_target_duration_covers_every_segment(self):
        pl = self.run_h("once", self.joined)
        target = int(re.search(r"#EXT-X-TARGETDURATION:(\d+)", pl).group(1))
        self.assertTrue(all(round(s[2]) <= target for s in _segments(pl)))

    def test_a_file_replaced_on_disk_still_reads_the_bytes_listed(self):
        rec = self.dir / "replaced.ts"
        shutil.copy(self.plain, rec)
        other = self.dir / "other.bin"
        other.write_bytes(bytes(range(256)) * 4)
        self.assertEqual(self.plain.read_bytes()[:188].hex().upper(), self.run_h("replaced", rec, other))


    def test_byte_ranges(self):
        cases = {
            ("bytes=0-187", 1000): "0 187",
            ("bytes=500-", 1000): "500 999",
            ("bytes=900-5000", 1000): "900 999",          # past what's written so far: up to it
            ("bytes=-100", 1000): "900 999",
            ("", 1000): "0 999",
            ("bytes=1000-1200", 1000): "-1 -1",           # not written yet
            ("bytes=5-2", 1000): "-1 -1",
            ("bytes=0-1,5-9", 1000): "-1 -1",
            ("items=0-5", 1000): "-1 -1",
        }
        for (header, size), want in cases.items():
            self.assertEqual(want, self.run_h("range", header, size), header)


PLUGIN_SRC = {name: (PLUGIN / name).read_text(encoding="utf-8") for name in (
    "Services/GrowingRecordingWebFilter.cs", "Api/GrowingRecordingController.cs", "Services/GrowingRecordings.cs",
    "PluginServiceRegistrator.cs")}


class Wiring(unittest.TestCase):
    """The plugin's rules around the list (its C# has no test host here: read for the rules)."""

    def test_only_jellyfin_web_is_sent_to_the_list(self):
        src = PLUGIN_SRC["Services/GrowingRecordingWebFilter.cs"]
        self.assertIn('private const string WebClient = "Jellyfin Web";', src)
        self.assertIn('"GetPostedPlaybackInfo" or "OpenLiveStream"', src)

    def test_only_what_a_browser_plays_as_it_is(self):
        # H.264 + AAC LC; anything else keeps Jellyfin's remux (it re-encodes what it must)
        src = PLUGIN_SRC["Services/GrowingRecordingWebFilter.cs"]
        self.assertIn('=> video == "h264" && audio.Count > 0 && audio.All(a => a == "aac-lc");', src)
        self.assertIn("if (!GrowingCopyRule.MayUseList(source.TranscodingUrl, firstAudio, fileBitrate, maxBitrate))", src)

    def test_only_while_jellyfin_records_it(self):
        self.assertIn("|| !_lists.IsActive(item.Path))", PLUGIN_SRC["Services/GrowingRecordingWebFilter.cs"])
        src = PLUGIN_SRC["Api/GrowingRecordingController.cs"]
        self.assertIn("uri, !active && GrowingRecordings.Settled(item.Path) && GrowingRecordings.AllRead(idx), GrowingRecordings.AllRead(idx)),", src)
        # a list is never opened again for a recording that ended: the file at the path may be the retimed copy
        self.assertIn("var idx = _lists.Get(item.Path, active);", src)
        self.assertIn("if (!active)\n            {\n                return null;", PLUGIN_SRC["Services/GrowingRecordings.cs"])

    def test_only_for_someone_who_may_see_the_recording(self):
        src = PLUGIN_SRC["Api/GrowingRecordingController.cs"]
        self.assertEqual(2, src.count("[Authorize]"))
        self.assertIn("CallerIdentity.ResolveAsync(_authContext, HttpContext, default)", src)
        self.assertIn("!RecordingFiles.IsRecording(video, _recordingsManager)", src)
        self.assertIn("!video.IsVisibleStandalone(user) || !user.HasPermission(PermissionKind.EnableLiveTvAccess)", src)

    def test_the_segments_carry_the_token_as_hls_js_sends_no_header(self):
        self.assertIn('"growing.ts" + (string.IsNullOrEmpty(token) ? string.Empty : "?ApiKey="',
                      PLUGIN_SRC["Api/GrowingRecordingController.cs"])

    def test_registered_as_a_filter_and_a_follower(self):
        src = PLUGIN_SRC["PluginServiceRegistrator.cs"]
        self.assertIn("options.Filters.AddService<GrowingRecordingWebFilter>()", src)
        self.assertIn("AddSingleton<IHostedService>(sp => sp.GetRequiredService<GrowingRecordings>())", src)


if __name__ == "__main__":
    random.seed(0)
    unittest.main()
