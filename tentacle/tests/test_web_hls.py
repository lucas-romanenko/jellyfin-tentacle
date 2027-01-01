"""Live pictures for iPhones (services/web_hls.py, routers/multiview.py): the
Tentacle web app's guide preview and multi-view picture as HLS (Safari on an
iPhone plays HLS natively, not a live fragmented MP4).

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import asyncio
import os
import shutil
import types
import unittest
from unittest import mock

from fastapi import HTTPException
from tmp_dirs import temp_dir

from services import web_hls as HLS
from test_web_stream import _make_ts, _probe


class Args(unittest.TestCase):
    def test_multiview_copies_one_sound_into_ts_segments(self):
        args = HLS.multiview_args("ffmpeg", 2, "/tmp/x")
        self.assertIn("0:a:2?", args)
        self.assertEqual(args[args.index("-c") + 1], "copy")
        self.assertNotIn("aac_adtstoasc", args)   # ADTS stays as it is in MPEG-TS
        self.assertNotIn("pipe:1", args)
        self.assertEqual("hls", args[args.index("-f", args.index("pipe:0") + 1) + 1])
        self.assertEqual("/tmp/x/index.m3u8", args[-1])

    def test_preview_is_small_silent_hls(self):
        args = HLS.preview_args("ffmpeg", "/tmp/x")
        self.assertIn("-an", args)
        self.assertIn("scale=-2:360", args[args.index("-vf") + 1])
        self.assertNotIn("-movflags", args)
        self.assertEqual("/tmp/x/seg%d.ts", args[args.index("-hls_segment_filename") + 1])


def _job(source=None, done=None, make_args=None):
    async def empty():
        if False:
            yield b""
    return HLS.Job("k", "o", source or empty(), make_args or (lambda d: ["true"]), done)


class Names(unittest.TestCase):
    def test_only_its_own_segments_are_served(self):
        job = _job()
        try:
            open(os.path.join(job.dir, "seg3.ts"), "wb").close()
            self.assertEqual(os.path.join(job.dir, "seg3.ts"), job.segment_path("seg3.ts"))
            for bad in ("../seg3.ts", "seg3.ts/..", "index.m3u8", "seg.ts", "x/seg3.ts", "", None, "seg4.ts"):
                self.assertIsNone(job.segment_path(bad), bad)
        finally:
            shutil.rmtree(job.dir, ignore_errors=True)

    def test_playlist_only_once_it_names_a_segment(self):
        job = _job()
        try:
            self.assertIsNone(job.playlist())
            with open(os.path.join(job.dir, "index.m3u8"), "w") as f:
                f.write("#EXTM3U\n")
            self.assertIsNone(job.playlist())
            with open(os.path.join(job.dir, "index.m3u8"), "w") as f:
                f.write("#EXTM3U\n#EXTINF:1.0,\nseg0.ts\n")
            self.assertIn("seg0.ts", job.playlist())
        finally:
            shutil.rmtree(job.dir, ignore_errors=True)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class Real(unittest.TestCase):
    """The real ffmpeg, fed the way the routes feed it (an async source)."""

    @classmethod
    def setUpClass(cls):
        cls.dir = temp_dir(cls)
        _make_ts(f"{cls.dir}/in.ts", 4)
        with open(f"{cls.dir}/in.ts", "rb") as f:
            cls.ts = f.read()

    def _source(self, closed: list, loop_forever=False):
        data = self.ts

        async def gen():
            try:
                while True:
                    for i in range(0, len(data), 188 * 100):
                        yield data[i:i + 188 * 100]
                        await asyncio.sleep(0.005)
                    if not loop_forever:
                        break
            finally:
                closed.append(True)
        return gen()

    def _start(self, make_args, closed, done, key="t"):
        async def on_done():
            done.append(True)
        return HLS.Job(key, "o", self._source(closed, loop_forever=True), make_args, on_done)

    def test_preview_playlist_and_segment(self):
        closed, done = [], []

        async def main():
            job = await HLS.start(self._start(lambda d: HLS.preview_args("ffmpeg", d), closed, done))
            try:
                text = await HLS.first_playlist(job, wait=90)
                self.assertIsNotNone(text)
                name = [l for l in text.splitlines() if l.endswith(".ts")][0]
                shutil.copy(job.segment_path(name), f"{self.dir}/seg.ts")
            finally:
                self.assertTrue(await HLS.stop(job.key))
            return job.dir
        folder = asyncio.run(main())
        streams = _probe(f"{self.dir}/seg.ts")
        self.assertEqual([("h264", "video", 360)],
                         [(s["codec_name"], s["codec_type"], s.get("height")) for s in streams])
        self.assertFalse(os.path.exists(folder))   # stop removes its folder
        self.assertEqual([True], done)             # and gives the channel back
        self.assertEqual([True], closed)           # the channel's read ends

    def test_multiview_segment_has_picture_and_one_sound(self):
        closed, done = [], []

        async def main():
            job = await HLS.start(self._start(lambda d: HLS.multiview_args("ffmpeg", 1, d), closed, done))
            try:
                text = await HLS.first_playlist(job, wait=90)
                self.assertIsNotNone(text)
                name = [l for l in text.splitlines() if l.endswith(".ts")][0]
                shutil.copy(job.segment_path(name), f"{self.dir}/mv.ts")
            finally:
                await HLS.stop(job.key)
        asyncio.run(main())
        kinds = sorted(s["codec_type"] for s in _probe(f"{self.dir}/mv.ts"))
        self.assertEqual(["audio", "video"], kinds)

    def test_nobody_asking_ends_it(self):
        closed, done = [], []

        async def main():
            with mock.patch.object(HLS, "IDLE", 1.0):
                job = await HLS.start(self._start(lambda d: HLS.preview_args("ffmpeg", d), closed, done, key="idle"))
                for _ in range(60):
                    if job.ended and done:
                        break
                    await asyncio.sleep(0.1)
                return job
        job = asyncio.run(main())
        self.assertTrue(job.ended)
        self.assertIsNone(HLS.get("idle"))
        self.assertFalse(os.path.exists(job.dir))
        self.assertEqual([True], done)


class Routes(unittest.TestCase):
    def setUp(self):
        from routers import multiview as R
        from routers import livetv as LT
        self.R, self.LT = R, LT
        self.user = types.SimpleNamespace(jellyfin_user_id="u-1", id=1)
        for p in (mock.patch.object(R.MV, "_ffmpeg", lambda: "ffmpeg"),
                  mock.patch.object(HLS, "_jobs", {})):
            p.start()
            self.addCleanup(p.stop)
        self.started = []

        async def start(job):
            self.started.append(job)
            HLS._jobs[job.key] = job
            return job

        async def playlist_of(job):
            return job
        for p in (mock.patch.object(HLS, "start", start),
                  mock.patch.object(R, "_playlist_of", playlist_of)):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        for job in self.started:
            shutil.rmtree(job.dir, ignore_errors=True)

    def test_an_ended_multiview_is_404(self):
        for call in (self.R.multiview_hls("nope", 0), self.R.multiview_hls_segment("nope", 0, "seg0.ts")):
            with self.assertRaises(HTTPException) as e:
                asyncio.run(call)
            self.assertEqual(404, e.exception.status_code)

    def test_multiview_one_sound_at_a_time(self):
        async def reader():
            yield b""
        s = types.SimpleNamespace(tiles=[1, 2, 3], read=reader)
        stopped = []
        real_stop = HLS.stop

        async def stop(key):
            stopped.append(key)
            return await real_stop(key)
        with mock.patch.object(self.R.MV, "get", lambda sid: s), mock.patch.object(HLS, "stop", stop):
            job = asyncio.run(self.R.multiview_hls("s" * 20, 9))
            self.assertEqual("mv:" + "s" * 20 + ":2", job.key)   # clamped to the last tile
            self.assertIn("mv:" + "s" * 20 + ":0", stopped)       # other sounds end
            again = asyncio.run(self.R.multiview_hls("s" * 20, 2))
        self.assertIs(job, again)                                  # the running one is reused
        self.assertEqual(1, len(self.started))

    def _preview(self, previews=True, open_already=False, item="ab" * 16, user=None):
        opened = []

        async def stream_proxy(cid, db):
            opened.append(cid)

            async def body():
                yield b"ts"
            return types.SimpleNamespace(body_iterator=body(), headers={})

        async def live_preview(previewing=False, user=None, db=None):
            return {"previews": previews}
        shared = {7: types.SimpleNamespace(_closed=False)} if open_already else {}
        with mock.patch.object(self.R, "_picks", lambda db, user, body, count=True: [(7, "PBS Kids", "k", "i")]), \
                mock.patch.object(self.LT, "live_preview", live_preview), \
                mock.patch.object(self.LT, "_shared_streams", shared), \
                mock.patch.object(self.LT, "stream_proxy", stream_proxy):
            job = asyncio.run(self.R.preview_hls(item, user=user or self.user, db=None))
        return job, opened

    def test_preview_refused_without_a_spare_connection(self):
        with self.assertRaises(HTTPException) as e:
            self._preview(previews=False)
        self.assertEqual(409, e.exception.status_code)

    def test_preview_of_a_channel_already_open(self):
        job, opened = self._preview(previews=False, open_already=True)
        self.assertEqual([7], opened)
        self.assertEqual("ab" * 16, job.owner)

    def test_someone_else_cant_read_or_stop_it(self):
        job, _ = self._preview()
        other = types.SimpleNamespace(jellyfin_user_id="u-2", id=2)
        with self.assertRaises(HTTPException) as e:
            asyncio.run(self.R.preview_hls_segment("ab" * 16, "seg0.ts", user=other))
        self.assertEqual(404, e.exception.status_code)
        asyncio.run(self.R.preview_hls_stop("ab" * 16, user=other))
        self.assertFalse(job.ended)

    def test_delete_gives_it_back(self):
        job, _ = self._preview()
        left = []

        async def leave():
            left.append(True)
        job._done = leave   # the route wires lambda: _leave(resp)
        asyncio.run(self.R.preview_hls_stop("AB" * 16, user=self.user))
        self.assertTrue(job.ended)
        self.assertEqual(1, len(left))
        self.assertIsNone(HLS.get(job.key))


if __name__ == "__main__":
    unittest.main()
