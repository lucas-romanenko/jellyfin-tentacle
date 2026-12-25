"""Save offline: a source that breaks half way is not "ready" as half a film.

Run from the tentacle/ directory:  python -m unittest discover -s tests

ffmpeg reads the title over HTTP. When the connection ends early it tries
again, and when that fails too it finishes without an error: whatever it had
was marked ready to save. An MKV was worse off: read with `-seekable 0`,
ffmpeg asked again without a Range and got the start of the file instead of
the rest, so one short break was enough for a copy that ends early.

- One break: the copy is the whole film, once.
- Broken for good: not ready; the page says it couldn't get it ready.
- A title that says it is longer than it is: made twice, then kept.
"""
import asyncio
import http.server
import json
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

from tmp_dirs import temp_dir

ITEM = "0123456789abcdef0123456789abcdef"
SECONDS = 90
FRAMES = SECONDS * 10


class _Source(http.server.BaseHTTPRequestHandler):
    """Sends half of the file and hangs up, once; then the rest, or 503."""
    protocol_version = "HTTP/1.1"
    data, breaks, comes_back, asked = b"", True, True, []

    def log_message(self, *a):
        pass

    def do_GET(self):
        cls = type(self)
        cls.asked.append(self.headers.get("Range"))
        first = len(cls.asked) == 1
        if not first and not cls.comes_back:
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rng, total = self.headers.get("Range"), len(self.data)
        start = int(rng.split("=")[1].split("-")[0]) if rng else 0
        self.send_response(206 if rng else 200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total - start))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
        self.end_headers()
        try:
            self.wfile.write(self.data[start:total // 2] if first and self.breaks else self.data[start:])
        except OSError:
            pass
        self.close_connection = True


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg (in the image)")
class ASourceThatBreaksHalfWay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(temp_dir(cls))
        cls.files = {}
        for ext, extra in (("mkv", []), ("mp4", ["-movflags", "+faststart"])):
            path = cls.dir / f"film.{ext}"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x180:r=10:d={SECONDS}",
                            "-f", "lavfi", "-i", f"sine=d={SECONDS}", "-c:v", "libx264", "-preset", "ultrafast",
                            "-g", "20", "-c:a", "aac", *extra, str(path)], check=True)
            cls.files[ext] = path

    def make(self, ext, breaks=True, comes_back=True, says_longer=0.0):
        from services import offline_convert as C
        handler = type("Source", (_Source,), {"data": self.files[ext].read_bytes(), "breaks": breaks,
                                              "comes_back": comes_back, "asked": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                                          "-show_format", str(self.files[ext])], capture_output=True).stdout)
        plan = C.plan(info, frozenset())
        plan["duration"] += says_longer
        job = C.Job(f"{ITEM}-base", ITEM, 0)
        job.path, job.marker = self.dir / f"{self.id()}.mp4", self.dir / f"{self.id()}.done"
        with mock.patch.object(C, "_someone_watching", lambda: False):
            asyncio.run(asyncio.wait_for(C._ffmpeg_until_made(
                job, plan, f"http://127.0.0.1:{server.server_port}/film.{ext}", "t", "Roman", "x264"), 60))
        return job, handler.asked

    def frames(self, job):
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-count_packets", "-show_entries",
                              "stream=nb_read_packets", "-of", "csv=p=0", str(job.path)], capture_output=True, text=True)
        return int(out.stdout.strip().strip(","))

    def assertGivenUp(self, job):
        from services import offline_convert as C
        self.assertFalse(job.done, "half a film was ready to save")
        self.assertEqual(C.BROKE, job.error)
        self.assertFalse(job.path.exists() or job.marker.exists())

    def test_an_mkv_goes_on_where_it_broke(self):
        job, asked = self.make("mkv")
        self.assertTrue(job.done)
        self.assertEqual(FRAMES, self.frames(job))
        self.assertAlmostEqual(SECONDS, job.reached, delta=1)
        self.assertEqual(2, len(asked))
        self.assertNotIn(asked[1], (None, "bytes=0-"))

    def test_an_mp4_goes_on_where_it_broke(self):
        job, _asked = self.make("mp4")
        self.assertTrue(job.done)
        self.assertEqual(FRAMES, self.frames(job))

    def test_an_mkv_broken_for_good_is_not_ready(self):
        self.assertGivenUp(self.make("mkv", comes_back=False)[0])

    def test_an_mp4_broken_for_good_is_not_ready(self):
        self.assertGivenUp(self.make("mp4", comes_back=False)[0])

    def test_an_mkv_is_read_straight_through(self):
        job, asked = self.make("mkv", breaks=False)
        self.assertTrue(job.done)
        self.assertEqual(1, len(asked), "it jumped to the index at the file's end")

    def test_a_title_shorter_than_it_says_is_made_twice_then_kept(self):
        job, asked = self.make("mkv", breaks=False, says_longer=60)
        self.assertTrue(job.done)
        self.assertEqual("", job.error)
        self.assertEqual(2, len(asked))
        self.assertEqual(FRAMES, self.frames(job))


class WhatEndsShort(unittest.TestCase):
    def short(self, duration, reached, before=None):
        from services import offline_convert as C
        job = C.Job(f"{ITEM}-base", ITEM, 0)
        job.reached, job.ended_at = reached, before
        return C._ends_short(job, {"duration": duration})

    def test_by_half_a_minute_or_2_percent(self):
        self.assertFalse(self.short(1200, 1171))
        self.assertTrue(self.short(1200, 1169))
        self.assertFalse(self.short(7200, 7057))        # 2% of two hours: credits without sound
        self.assertTrue(self.short(7200, 7055))

    def test_an_unknown_length_is_never_short(self):
        self.assertFalse(self.short(None, 10))

    def test_ending_at_the_same_place_again_is_the_titles_own_end(self):
        self.assertFalse(self.short(7200, 3600, before=3602))
        self.assertTrue(self.short(7200, 3600, before=1800))


if __name__ == "__main__":
    unittest.main()
