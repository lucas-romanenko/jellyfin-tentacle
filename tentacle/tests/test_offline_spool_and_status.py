"""Save offline (#1001): the copy folder, the status answer and ranges.

Run from the tentacle/ directory:  python -m unittest tests.test_offline_spool_and_status

(1) get_or_start checked the free space against ONE title's estimate; a show
saved in one tap queues every episode at once, each checked against the same
free space, so together they could fill the disk (by default Tentacle's /data).
(2) sweep_left_files deleted every top-level file in the folder that no job
knew of and that hadn't changed for 3 h, whatever it was, and stopped at the
first sub-folder.
(3) offline_saves.status() answered about another person's copy.
(4) an inverted Range on a finished copy gave a negative Content-Length, and
a suffix range (bytes=-N) was served from byte 0.
"""
import asyncio
import os
import time
import unittest
from collections import namedtuple
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from test_offline_background import ITEM, _Saves
from tmp_dirs import temp_dir

GB = 1 << 30
_Usage = namedtuple("usage", "total used free")


class _Spool(unittest.TestCase):
    def setUp(self):
        from services import offline_convert as C
        self.C = C
        self.dir = temp_dir(self)
        env = mock.patch.dict(os.environ, {"OFFLINE_READY_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        C.forget_all()
        self.addCleanup(C.forget_all)


class RoomIsCountedForEveryCopy(_Spool):
    def _queue(self, n, free):
        C = self.C
        accepted = []

        async def never_run(*a, **k):
            await asyncio.sleep(3600)

        async def go():
            with mock.patch.object(C.shutil, "which", lambda n: "/usr/bin/" + n), \
                    mock.patch.object(C.shutil, "disk_usage", lambda p: _Usage(100 * GB, 90 * GB, free)), \
                    mock.patch.object(C, "_run", never_run):
                for i in range(n):
                    iid = f"{i:032x}"
                    try:
                        C.get_or_start(iid, frozenset(), "http://jf/Items/x/Download", "k", 3 * GB, "test")
                        accepted.append(iid)
                    except Exception:
                        pass
                for job in list(C._jobs.values()):
                    if job.task:
                        job.task.cancel()
        asyncio.run(go())
        return accepted

    def test_a_show_in_one_tap_never_promises_more_than_the_disk_has(self):
        accepted = self._queue(10, 10 * GB)
        # 10 GB free, 2 GB kept spare: at most two 3 GB copies fit
        self.assertLessEqual(len(accepted) * 3 * GB * 1.1, 10 * GB - self.C.ROOM_SPARE + 1,
                             f"{len(accepted)} copies of ~3 GB accepted with 10 GB free")
        self.assertEqual(2, len(accepted))

    def test_a_queued_copy_looks_again_when_its_turn_comes(self):
        C = self.C
        job = C.Job(f"{1:032x}-base", f"{1:032x}", 3 * GB)
        C._jobs[job.key] = job
        with mock.patch.object(C.shutil, "disk_usage", lambda p: _Usage(100 * GB, 99 * GB, 1 * GB)):
            self.assertFalse(C._room_for(job))
        with mock.patch.object(C.shutil, "disk_usage", lambda p: _Usage(100 * GB, 90 * GB, 10 * GB)):
            self.assertTrue(C._room_for(job))


class TheSweepOnlyDeletesItsOwnCopies(_Spool):
    def test_a_file_it_did_not_make_is_kept(self):
        old = time.time() - self.C.KEEP_DONE_S - 60
        theirs = os.path.join(self.dir, "Holiday Video.mkv")
        ours = os.path.join(self.dir, f"{'ab' * 16}-base.mp4")
        for p in (theirs, ours):
            with open(p, "wb") as f:
                f.write(b"x")
            os.utime(p, (old, old))
        self.C.sweep_left_files()
        self.assertFalse(os.path.exists(ours), "its own left-over copy should go")
        self.assertTrue(os.path.exists(theirs), "a file Tentacle did not make was deleted")

    def test_a_sub_folder_neither_stops_the_sweep_nor_goes(self):
        old = time.time() - self.C.KEEP_DONE_S - 60
        sub = os.path.join(self.dir, f"{'00' * 16}-base.mp4")      # a folder with a copy's name
        os.mkdir(sub)
        os.utime(sub, (old, old))
        ours = os.path.join(self.dir, f"{'ff' * 16}-phone-hevc.done")
        with open(ours, "wb") as f:
            f.write(b"x")
        os.utime(ours, (old, old))
        from pathlib import Path
        first_the_folder = [Path(sub), Path(ours)]
        with mock.patch.object(type(Path(self.dir)), "iterdir", lambda _: iter(first_the_folder)):
            self.C.sweep_left_files()
        self.assertTrue(os.path.isdir(sub))
        self.assertFalse(os.path.exists(ours), "the sweep stopped at the folder")


class StatusIsOnlyYours(_Saves):
    def test_someone_elses_copy_is_unknown_to_you(self):
        from models.database import TentacleUser
        self.S.request(self.db, self.me, ITEM, False, frozenset())          # Roman saves it
        kid = TentacleUser(jellyfin_user_id="bb" * 16, display_name="Kid", kids_level=1)
        self.db.add(kid)
        self.db.commit()
        got = self.S.status(self.db, kid, [ITEM], False, frozenset())
        self.assertEqual([{"id": ITEM.replace("-", ""), "state": "unknown"}], got)


def _req(rng):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    return Request({"type": "http", "method": "GET", "headers": [(b"range", rng.encode())], "path": "/",
                    "query_string": b"", "scheme": "http", "server": ("t", 1), "client": ("c", 1)}, receive)


class Ranges(unittest.TestCase):
    def _job(self):
        from services import offline_convert as C
        job = C.Job("ab" * 16 + "-base", "ab" * 16, 0)
        job.done, job.size = True, 1000
        return job

    def _made(self, rng):
        from routers import offline as R
        resp = R._made(self._job(), _req(rng))
        resp.body_iterator.aclose and asyncio.run(resp.body_iterator.aclose())
        return resp

    def test_an_inverted_range_is_refused(self):
        with self.assertRaises(HTTPException) as e:
            self._made("bytes=100-50")
        self.assertEqual(416, e.exception.status_code)

    def test_a_suffix_range_is_the_last_bytes(self):
        resp = self._made("bytes=-500")
        self.assertEqual("bytes 500-999/1000", resp.headers["content-range"])
        self.assertEqual("500", resp.headers["content-length"])


if __name__ == "__main__":
    unittest.main()
