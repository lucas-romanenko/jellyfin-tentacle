"""Skip intro / Skip credits: the season job's guards from #998 (#1002)
that no test held yet (found by mutation testing: each test fails when its
guard is taken out).

Run from the tentacle/ directory:  python -m unittest tests.test_skip_intro_season_guards

- A busy provider (503) costs a title no attempt; any other failure does,
  and the worker waits before the next title.
- A failed title is queued again by a play only a day later, then with all
  its attempts back and the player's priority.
- A restart that cut a read short costs no attempt.
- Each episode is compared with its NEAREST episodes only; stretches whose
  edges are within AGREE_S are one stretch; both edges must agree.
- The tail's start is a whole second; the length is rounded up; an
  audio-only title is read without the video options.
"""
import asyncio
import os
import random
import struct
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tmp_dirs import temp_dir


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir()}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


class _Env(unittest.TestCase):
    def setUp(self):
        self.data = temp_dir()
        p = mock.patch.dict(os.environ, {"DATA_DIR": self.data})
        p.start()
        self.addCleanup(p.stop)
        self.Session = _db()
        import services.segments as S
        self.S = S
        q = mock.patch.object(S, "SessionLocal", self.Session)
        q.start()
        self.addCleanup(q.stop)

    def _job(self, iid, **kw):
        from models.database import SegmentJob
        db = self.Session()
        job = SegmentJob(jellyfin_item_id=iid, season_id=kw.pop("season_id", None), priority=kw.pop("priority", 2),
                         state=kw.pop("state", "queued"), **kw)
        db.add(job)
        db.commit()
        job_id = job.id
        db.close()
        return job_id

    def _get(self, job_id):
        from models.database import SegmentJob
        db = self.Session()
        job = db.get(SegmentJob, job_id)
        out = (job.state, job.attempts, job.priority, job.duration_s)
        db.close()
        return out

    def _title(self):
        import services.subtitles as sub
        return (mock.patch.object(sub, "jellyfin_items", lambda db, ids: [{"Id": ids[0], "Path": "/media/x.mkv",
                                                                            "MediaSources": [{"Path": "/media/x.mkv"}]}]),
                mock.patch.object(sub, "local_path", lambda p: Path("/media/x.mkv")))


class ABusyProviderCostsNoAttempt(_Env):
    def test_three_refusals_in_a_row_leave_the_title_queued_with_its_attempts(self):
        S = self.S
        job_id = self._job("a" * 32)

        async def refused(*a, **k):
            raise RuntimeError("ffprobe failed: Server returned 503 Service Unavailable")
        a, b = self._title()
        with a, b, mock.patch.object(S, "probe", refused):
            for _ in range(S.MAX_ATTEMPTS + 1):
                asyncio.run(S.run_job(job_id))
        state, attempts, _, _ = self._get(job_id)
        self.assertEqual(("queued", 0), (state, attempts),
                         "every connection was busy: that is not the title's fault, it must not use up its attempts")

    def test_another_failure_does_cost_an_attempt(self):
        S = self.S
        job_id = self._job("b" * 32)

        async def broken(*a, **k):
            raise RuntimeError("ffprobe failed: Invalid data found when processing input")
        a, b = self._title()
        with a, b, mock.patch.object(S, "probe", broken):
            for _ in range(S.MAX_ATTEMPTS):
                asyncio.run(S.run_job(job_id))
        self.assertEqual("failed", self._get(job_id)[0])


class TheWorkerWaitsAfterATitleNotRead(_Env):
    def test_two_broken_titles_are_not_tried_over_and_over_within_a_second(self):
        S = self.S
        ids = [self._job(c * 32) for c in "cd"]
        calls = []

        async def broken(*a, **k):
            calls.append(1)
            raise RuntimeError("ffprobe failed: Invalid data found when processing input")

        async def go():
            a, b = self._title()
            with a, b, mock.patch.object(S, "probe", broken):
                task = asyncio.get_running_loop().create_task(S._worker())
                await asyncio.sleep(1.0)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        asyncio.run(go())
        self.assertEqual(1, len(calls), f"{len(calls)} reads in one second: the worker must wait RETRY_WAIT_S "
                                        f"after a title that was not read")
        self.assertEqual("queued", self._get(ids[1])[0])


class AFailedTitleIsQueuedAgainADayLater(_Env):
    def test_not_within_the_day(self):
        S = self.S
        from models.database import SegmentJob
        job_id = self._job("e" * 32, state="failed", attempts=S.MAX_ATTEMPTS, finished_at=datetime.utcnow() - timedelta(hours=1))
        db = self.Session()
        S.queue(db, "e" * 32, S.WATCHING)
        db.close()
        self.assertEqual("failed", self._get(job_id)[0], "a title that failed an hour ago is read again on every play")

    def test_a_day_later_with_its_attempts_back_and_the_players_priority(self):
        S = self.S
        job_id = self._job("f" * 32, state="failed", attempts=S.MAX_ATTEMPTS, priority=S.SEASON,
                           finished_at=datetime.utcnow() - timedelta(days=2))
        db = self.Session()
        S.queue(db, "f" * 32, S.WATCHING)
        db.close()
        state, attempts, priority, _ = self._get(job_id)
        self.assertEqual(("queued", 0, S.WATCHING), (state, attempts, priority),
                         "queued again with its old attempts it fails for good after one more try")


class ARestartCostsNoAttempt(_Env):
    def test_a_read_cut_short_by_a_restart_keeps_its_attempts(self):
        S = self.S
        job_id = self._job("1" * 32, state="running", attempts=1)
        seen = []

        async def run_job(jid):
            seen.append(self._get(jid)[:2])
            raise asyncio.CancelledError

        async def go():
            with mock.patch.object(S, "run_job", run_job):
                try:
                    await S._worker()
                except asyncio.CancelledError:
                    pass
        asyncio.run(go())
        self.assertEqual([("queued", 0)], seen)


class TheSeasonVote(unittest.TestCase):
    def test_stretches_a_second_apart_are_one_stretch(self):
        from services.segments import _vote
        found = [("e2", (60.0, 100.0)), ("e3", (61.0, 101.0)), ("e4", (60.5, 99.5)), ("e5", (0.0, 110.0))]
        self.assertEqual((60.0, 100.0), _vote(found),
                         "three episodes share the theme give or take a second: it outvotes a longer stretch one shares")

    def test_both_edges_must_agree(self):
        from services.segments import _vote
        found = [("e2", (60.0, 100.0)), ("e3", (60.0, 100.0)), ("e4", (60.0, 150.0))]
        self.assertEqual((60.0, 100.0), _vote(found),
                         "a stretch with the same start but another end is another stretch")


class EachEpisodeIsComparedWithItsNearest(_Env):
    def test_a_long_season_is_not_compared_every_with_every(self):
        S = self.S
        from services import segment_detect as D
        rng = random.Random(3)
        n = 400
        for i in range(20):
            iid = f"{i:032x}"
            self._job(iid, season_id="s", state="done", duration_s=1500, tail_start_s=1140)
            for end in ("head", "tail"):
                S._save_points(S._dir() / f"{iid}.{end}", struct.pack(f"<{n}I", *[rng.getrandbits(32) for _ in range(n)]))
        calls = []
        real = D.intros_between

        def counting(a, b):
            calls.append(1)
            return real(a, b)
        db = self.Session()
        with mock.patch.object(D, "intros_between", counting):
            S.work_out_season(db, "s")
        db.close()
        self.assertLessEqual(len(calls), 20 * S.NEAREST, "every episode compared with every other (#998)")


class TheTitlesLengthsAndTracks(_Env):
    def test_the_tail_starts_on_a_whole_second_with_video_too(self):
        S = self.S
        cmds = []

        async def ffmpeg(cmd, background=False):
            cmds.append(cmd)
            for i, a in enumerate(cmd):
                if a == "raw":
                    Path(cmd[i + 1]).write_bytes(b"\0" * 8)
            return ""
        with mock.patch.object(S, "_ffmpeg", ffmpeg):
            _, _, tail_start, _ = asyncio.run(S.read_ends("/media/x.mkv", False, 1000.7, "2" * 32))
        self.assertEqual(float(int(tail_start)), tail_start)
        tail = cmds[1]
        self.assertEqual(tail_start, float(tail[tail.index("-ss") + 1]))

    def _run(self, duration, streams):
        S = self.S
        job_id = self._job("3" * 32)
        got = {}

        async def probe(*a, **k):
            return duration, [], streams

        async def read_ends(*a, **k):
            got.update(k)
            return b"", b"", 1000.0, []
        a, b = self._title()
        with a, b, mock.patch.object(S, "probe", probe), mock.patch.object(S, "read_ends", read_ends):
            asyncio.run(S.run_job(job_id))
        return got, self._get(job_id)

    def test_the_length_is_rounded_up(self):
        _, (_, _, _, duration_s) = self._run(1300.4, [{"codec_type": "audio", "index": 1}, {"codec_type": "video", "index": 0}])
        self.assertEqual(1301, duration_s, "rounded down, credits_end can end before the real end")

    def test_an_audio_only_title_is_read_without_video_options(self):
        got, _ = self._run(1300.0, [{"codec_type": "audio", "index": 0}])
        self.assertIs(False, got.get("video"))


if __name__ == "__main__":
    unittest.main()
