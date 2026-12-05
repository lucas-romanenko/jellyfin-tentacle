"""Skip intro / Skip credits (#984-#986): the season job.

Run from the tentacle/ directory:  python -m unittest tests.test_skip_intro_season

- A title the provider refused (every connection busy: the relay answers
  503 after 5 s) is tried again at once, three times in seconds, then
  "failed" for good: a later play never queues it again.
- The season's comparison runs on the event loop: nothing else in Tentacle
  (live TV, recordings, the relay) runs while it does.
- A "Previously on" recap one other episode shares is not the intro every
  episode shares (work_out_season keeps the LONGEST stretch any one other
  episode shares, so a recap longer than the theme wins).
"""
import asyncio
import os
import random
import struct
import time
import unittest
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
        for name, value in (("SessionLocal", self.Session),):
            q = mock.patch.object(S, name, value)
            q.start()
            self.addCleanup(q.stop)


class ARefusedTitleIsTriedAgainLater(_Env):
    def test_a_busy_provider_does_not_fail_the_title_for_good_within_seconds(self):
        S = self.S
        db = self.Session()
        S.queue(db, "a" * 32, S.WATCHING, "s" * 32, "Show S01E02")
        db.close()
        import services.subtitles as sub

        async def refused(*a, **k):
            raise RuntimeError("ffprobe failed: Server returned 503 Service Unavailable")

        async def go():
            with mock.patch.object(sub, "jellyfin_items", lambda db, ids: [{"Id": ids[0], "Path": "/media/x.strm",
                                                                         "MediaSources": [{"Path": "http://t/api/vod/movie/x"}]}]), \
                    mock.patch.object(sub, "local_path", lambda p: Path("/media/x.strm")), \
                    mock.patch.object(sub, "relay_title", lambda p, db=None: "movie/x"), \
                    mock.patch.object(S, "probe", refused):
                task = asyncio.get_running_loop().create_task(S._worker())
                await asyncio.sleep(1.0)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        asyncio.run(go())
        db = self.Session()
        job = db.query(__import__("models.database", fromlist=["SegmentJob"]).SegmentJob).one()
        self.assertNotEqual("failed", job.state,
                            f"refused by a busy provider, the title used all {job.attempts} attempts within a second")
        db.close()

    def test_a_later_play_queues_a_failed_title_again(self):
        S = self.S
        from models.database import SegmentJob
        from datetime import datetime, timedelta
        db = self.Session()
        db.add(SegmentJob(jellyfin_item_id="b" * 32, season_id="s" * 32, state="failed", priority=2,
                          attempts=S.MAX_ATTEMPTS, error="ffprobe failed: 503",
                          finished_at=datetime.utcnow() - timedelta(days=2)))
        db.commit()
        S.queue(db, "b" * 32, S.WATCHING, "s" * 32, "Show S01E03")
        job = db.query(SegmentJob).one()
        self.assertEqual("queued", job.state,
                         "two days later someone plays it again: still 'failed', never read again "
                         "(queue()'s retry branch needs attempts < MAX_ATTEMPTS, but 'failed' is only set at MAX_ATTEMPTS)")
        db.close()


class TheSeasonIsWorkedOutOffTheEventLoop(_Env):
    def test_the_event_loop_keeps_running_while_a_season_is_compared(self):
        S = self.S
        from models.database import SegmentJob
        rng = random.Random(7)
        db = self.Session()
        for i in range(16):
            iid = f"{i:032x}"
            db.add(SegmentJob(jellyfin_item_id=iid, season_id="s" * 32, state="done", priority=2,
                              duration_s=2700, tail_start_s=2340))
            for end in ("head", "tail"):
                S._save_points(S._dir() / f"{iid}.{end}", struct.pack("<2886I", *[rng.getrandbits(32) for _ in range(2886)]))
        last = SegmentJob(jellyfin_item_id="f" * 32, season_id="s" * 32, state="queued", priority=1)
        db.add(last)
        db.commit()
        job_id = last.id
        db.close()
        import services.subtitles as sub
        gaps = []

        async def probe(*a, **k):
            return 2700.0, [], [{"codec_type": "audio", "index": 1}]

        async def read_ends(*a, **k):
            return (struct.pack("<2886I", *[rng.getrandbits(32) for _ in range(2886)]),
                    struct.pack("<2886I", *[rng.getrandbits(32) for _ in range(2886)]), 2340.0, [])

        async def ticker(stop):
            t = time.perf_counter()
            while not stop.is_set():
                await asyncio.sleep(0.05)
                now = time.perf_counter()
                gaps.append(now - t)
                t = now

        async def go():
            stop = asyncio.Event()
            tick = asyncio.get_running_loop().create_task(ticker(stop))
            with mock.patch.object(sub, "jellyfin_items", lambda db, ids: [{"Id": ids[0], "Path": "/media/x.mkv",
                                                                         "MediaSources": [{"Path": "/media/x.mkv"}]}]), \
                    mock.patch.object(sub, "local_path", lambda p: Path("/media/x.mkv")), \
                    mock.patch.object(S, "probe", probe), mock.patch.object(S, "read_ends", read_ends):
                await S.run_job(job_id)
            stop.set()
            await tick
        asyncio.run(go())
        self.assertLess(max(gaps), 1.0,
                        f"Tentacle's event loop stood still {max(gaps):.1f}s while one 17-episode season was compared "
                        f"(live TV pumps, the VOD relay and every request wait meanwhile)")


class ARecapIsNotAnIntro(unittest.TestCase):
    def test_the_theme_every_episode_shares_wins_over_a_recap_one_episode_shares(self):
        import models.database as mdb
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from services import segment_detect as D
        data = temp_dir()
        with mock.patch.dict(os.environ, {"DATA_DIR": data}):
            from services import segments as S
            db = sessionmaker(bind=create_engine(f"sqlite:///{data}/t.db"))()
            mdb.Base.metadata.create_all(db.get_bind())
            rng = random.Random(5)
            n = 2886
            at = lambda s: int(round(s / D.POINT_S))
            theme = [rng.getrandbits(32) for _ in range(at(40))]
            heads = []
            for k in range(4):
                pts = [rng.getrandbits(32) for _ in range(n)]
                pts[at(60):at(60) + len(theme)] = theme
                if k:
                    clip = heads[k - 1][at(120):at(165)]          # the previous episode's story
                    pts[0:len(clip)] = clip
                heads.append(pts)
            for k, pts in enumerate(heads):
                iid = f"{k + 1:032x}"
                db.add(mdb.SegmentJob(jellyfin_item_id=iid, season_id="s", state="done", priority=2,
                                      duration_s=1500, tail_start_s=1140))
                S._save_points(S._dir() / f"{iid}.head", struct.pack(f"<{n}I", *pts))
                S._save_points(S._dir() / f"{iid}.tail", struct.pack(f"<{n}I", *[rng.getrandbits(32) for _ in range(n)]))
            db.commit()
            S.work_out_season(db, "s")
            got = {int(r.jellyfin_item_id, 16): (r.start_ms / 1000, r.end_ms / 1000)
                   for r in db.query(mdb.MediaSegment).filter(mdb.MediaSegment.kind == "intro")}
        for k in range(1, 5):
            self.assertIn(k, got)
            s, e = got[k]
            self.assertTrue(55 <= s <= 65 and 95 <= e <= 101,
                            f"episode {k}: Skip intro {s:.1f}-{e:.1f} s, its theme is 60-100 s" +
                            (" (that is its own story)" if s >= 110 else ""))


class AnAudioOnlyFileIsRead(_Env):
    def test_no_video_decoder_option_without_video(self):
        S = self.S
        cmds = []

        async def ffmpeg(cmd, background=False):
            cmds.append(cmd)
            for i, a in enumerate(cmd):
                if a == "raw":
                    Path(cmd[i + 1]).write_bytes(b"\0" * 8)
            return ""
        with mock.patch.object(S, "_ffmpeg", ffmpeg):
            asyncio.run(S.read_ends("/media/x.mka", False, 1500.0, "c" * 32, video=False))
        tail = cmds[1]
        self.assertNotIn("-skip_frame", tail, "-skip_frame is a video decoder option: ffmpeg exits 234 on audio only")
        self.assertNotIn("blackframe=amount=0:threshold=32", " ".join(tail))
        self.assertEqual(int(tail[tail.index("-ss") + 1].split(".")[0]), float(tail[tail.index("-ss") + 1]),
                         "the tail starts on a whole second (tail_start_s is stored as an integer)")


if __name__ == "__main__":
    unittest.main()
