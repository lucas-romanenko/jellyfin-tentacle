"""Skip intro read-ahead: opening a show's page has its next episode read before the play.

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_skip_intro_read_ahead.py

Detection only started on a play, and an episode has no intro until a
partner episode is read too, so the first episode anybody watched of a
show never offered Skip intro (Lucas, That '70s Show S01E12 on his phone).
Now opening a show's, season's or episode's page queues the episode they'd
play next, the one before it and the next few, below every play.

Fake Jellyfin, no streams, no provider.
"""
import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

from tmp_dirs import temp_dir

USER = "u" * 32
SERIES, SPECIALS, SEASON1, SEASON2 = "1" * 32, "2" * 32, "3" * 32, "4" * 32


def _ep(season_id, season_no, n, played=False, pos=0):
    return {"Id": f"{season_no:02d}{n:02d}".ljust(32, "e"), "Type": "Episode", "SeriesId": SERIES,
            "SeriesName": "Show", "SeasonId": season_id, "ParentIndexNumber": season_no, "IndexNumber": n,
            "LocationType": "FileSystem",
            "UserData": {"Played": played, "PlaybackPositionTicks": pos}}


def _db(owner=None):
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir(owner)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


class _FakeJellyfin:
    """Answers the few requests read_ahead makes, as the person."""

    def __init__(self, episodes, next_up=None):
        self.episodes = episodes            # every episode of SERIES, specials first as Jellyfin lists them
        self.next_up = next_up
        self.asked_as = set()

    def items(self):
        found = {e["Id"]: e for e in self.episodes}
        found[SERIES] = {"Id": SERIES, "Type": "Series"}
        found[SEASON1] = {"Id": SEASON1, "Type": "Season", "SeriesId": SERIES}
        found["movie".ljust(32, "m")] = {"Id": "movie".ljust(32, "m"), "Type": "Movie"}
        return found

    def get(self, url, params=None, headers=None, timeout=None):
        params = params or {}
        self.asked_as.add(params.get("userId"))
        path = url.split("http://jf", 1)[1]
        if path == "/Items":
            body = {"Items": [self.items()[i] for i in params["Ids"].split(",") if i in self.items()]}
        elif path == "/Shows/NextUp":
            body = {"Items": [self.next_up] if self.next_up else []}
        elif path == f"/Shows/{SERIES}/Episodes":
            sid = params.get("seasonId")
            body = {"Items": [e for e in self.episodes if not sid or e["SeasonId"] == sid]}
        else:
            raise AssertionError(f"unexpected request {path}")
        r = mock.Mock()
        r.json.return_value = json.loads(json.dumps(body))     # a fresh copy each answer, as over HTTP
        r.raise_for_status.return_value = None
        return r


class _Env(unittest.TestCase):
    def setUp(self):
        self.data = temp_dir(self)
        p = mock.patch.dict(os.environ, {"DATA_DIR": self.data})
        p.start()
        self.addCleanup(p.stop)
        self.Session = _db(self)
        import services.segments as S
        self.S = S
        for q in (mock.patch.object(S, "SessionLocal", self.Session), mock.patch.object(S, "_wake", None),
                  mock.patch.object(S, "_loop", None), mock.patch.dict(S._opened, clear=True)):
            q.start()
            self.addCleanup(q.stop)
        from models.database import set_setting
        db = self.Session()
        set_setting(db, "jellyfin_url", "http://jf")
        set_setting(db, "jellyfin_api_key", "k")
        db.close()
        self.specials = [_ep(SPECIALS, 0, 1)]
        self.s1 = [_ep(SEASON1, 1, n) for n in range(1, 11)]
        self.s2 = [_ep(SEASON2, 2, n) for n in range(1, 4)]

    def open(self, item_id, fake, user=USER):
        db = self.Session()
        try:
            with mock.patch("requests.get", fake.get):
                return self.S.read_ahead(db, user, item_id)
        finally:
            db.close()

    def jobs(self):
        from models.database import SegmentJob
        db = self.Session()
        try:
            return {j.jellyfin_item_id: (j.priority, j.state) for j in db.query(SegmentJob).all()}
        finally:
            db.close()

    def ids(self, eps):
        return {e["Id"] for e in eps}


class WhatIsReadAhead(_Env):
    def test_a_series_queues_next_up_its_partner_and_the_next_three_below_every_play(self):
        fake = _FakeJellyfin(self.specials + self.s1 + self.s2, next_up=self.s1[5])     # S01E06
        self.assertEqual(self.open(SERIES, fake), 5)
        self.assertEqual(set(self.jobs()), self.ids(self.s1[4:9]))
        self.assertEqual({p for p, _ in self.jobs().values()}, {self.S.READ_AHEAD})
        self.assertGreater(self.S.READ_AHEAD, self.S.SEASON)
        self.assertEqual(fake.asked_as, {USER}, "Jellyfin is asked as the person: only what they may watch")

    def test_nothing_watched_yet_starts_at_s01e01_not_a_special(self):
        fake = _FakeJellyfin(self.specials + self.s1 + self.s2)
        self.assertEqual(self.open(SERIES, fake), 4)
        self.assertEqual(set(self.jobs()), self.ids(self.s1[0:4]))

    def test_a_next_episode_without_a_file_queues_nothing_not_s01e01(self):
        self.s1[5]["LocationType"] = "Virtual"
        fake = _FakeJellyfin(self.specials + self.s1 + self.s2, next_up=self.s1[5])
        self.assertEqual(self.open(SERIES, fake), 0)
        self.assertEqual(self.jobs(), {})

    def test_a_season_queues_its_half_watched_episode(self):
        self.s1[0]["UserData"]["Played"] = self.s1[1]["UserData"]["Played"] = True
        self.s1[2]["UserData"]["PlaybackPositionTicks"] = 10_000
        fake = _FakeJellyfin(self.specials + self.s1 + self.s2)
        self.open(SEASON1, fake)
        self.assertEqual(set(self.jobs()), self.ids(self.s1[1:6]))

    def test_a_season_with_nothing_half_watched_queues_the_first_not_watched(self):
        self.s1[0]["UserData"]["Played"] = True
        fake = _FakeJellyfin(self.specials + self.s1 + self.s2)
        self.open(SEASON1, fake)
        self.assertEqual(set(self.jobs()), self.ids(self.s1[0:5]))

    def test_an_episode_queues_itself(self):
        fake = _FakeJellyfin(self.specials + self.s1 + self.s2)
        self.open(self.s1[9]["Id"], fake)
        self.assertEqual(set(self.jobs()), self.ids(self.s1[8:10]))

    def test_a_movie_or_missing_episodes_queue_nothing(self):
        fake = _FakeJellyfin(self.specials + self.s1)
        self.assertEqual(self.open("movie".ljust(32, "m"), fake), 0)
        for e in self.s1:
            e["LocationType"] = "Virtual"
        self.assertEqual(self.open(SEASON1, fake), 0)
        self.assertEqual(self.jobs(), {})


class Dedupe(_Env):
    def test_a_play_keeps_its_priority_and_a_done_episode_is_not_read_again(self):
        from models.database import SegmentJob
        db = self.Session()
        self.S.queue(db, self.s1[0]["Id"], self.S.WATCHING)
        db.add(SegmentJob(jellyfin_item_id=self.s1[1]["Id"], state="done", priority=self.S.SEASON))
        db.commit()
        db.close()
        self.open(SERIES, _FakeJellyfin(self.specials + self.s1))
        jobs = self.jobs()
        self.assertEqual(jobs[self.s1[0]["Id"]], (self.S.WATCHING, "queued"))
        self.assertEqual(jobs[self.s1[1]["Id"]], (self.S.SEASON, "done"))
        self.assertEqual(len(jobs), 4, "one job per episode")

    def test_a_play_raises_a_read_ahead_job(self):
        self.open(SERIES, _FakeJellyfin(self.specials + self.s1))
        db = self.Session()
        self.S.queue(db, self.s1[0]["Id"], self.S.WATCHING)
        db.close()
        self.assertEqual(self.jobs()[self.s1[0]["Id"]][0], self.S.WATCHING)


class NoBacklog(_Env):
    def test_the_same_person_and_title_opened_again_soon_queues_nothing(self):
        fake = _FakeJellyfin(self.specials + self.s1)
        self.assertEqual(self.open(SERIES, fake), 4)
        self.clear()                                    # so a 0 below is the limit, not "already waiting"
        self.assertEqual(self.open(SERIES, fake), 0)
        self.assertEqual(self.open(SERIES, fake, user="v" * 32), 4, "someone else opening it is theirs")

    def clear(self):
        from models.database import SegmentJob
        db = self.Session()
        db.query(SegmentJob).delete()
        db.commit()
        db.close()

    def test_a_title_that_failed_today_evicts_nobody(self):
        from models.database import SegmentJob
        db = self.Session()
        old = datetime.utcnow() - timedelta(minutes=30)
        for n in range(12):
            db.add(SegmentJob(jellyfin_item_id=f"old{n:02d}".ljust(32, "o"), state="queued",
                              priority=self.S.READ_AHEAD, queued_at=old + timedelta(seconds=n)))
        for e in self.s1[:4]:
            db.add(SegmentJob(jellyfin_item_id=e["Id"], state="failed", priority=self.S.SEASON,
                              finished_at=datetime.utcnow() - timedelta(hours=1)))
        db.commit()
        db.close()
        self.assertEqual(self.open(SERIES, _FakeJellyfin(self.specials + self.s1)), 0)
        self.assertEqual(sum(1 for k in self.jobs() if k.startswith("old")), 12)

    def test_opening_a_show_already_read_or_waiting_evicts_nobody(self):
        from models.database import SegmentJob
        db = self.Session()
        old = datetime.utcnow() - timedelta(minutes=30)
        for n in range(12):
            db.add(SegmentJob(jellyfin_item_id=f"old{n:02d}".ljust(32, "o"), state="queued",
                              priority=self.S.READ_AHEAD, queued_at=old + timedelta(seconds=n)))
        for e in self.s1[:4]:
            db.add(SegmentJob(jellyfin_item_id=e["Id"], state="done", priority=self.S.SEASON))
        db.commit()
        db.close()
        self.assertEqual(self.open(SERIES, _FakeJellyfin(self.specials + self.s1)), 0)
        self.assertEqual(sum(1 for k in self.jobs() if k.startswith("old")), 12)

    def test_the_trim_never_deletes_a_job_a_play_raised_meanwhile(self):
        from models.database import SegmentJob
        from sqlalchemy.orm import Query
        db = self.Session()
        old = datetime.utcnow() - timedelta(minutes=30)
        for n in range(13):
            db.add(SegmentJob(jellyfin_item_id=f"old{n:02d}".ljust(32, "o"), state="queued",
                              priority=self.S.READ_AHEAD, queued_at=old + timedelta(seconds=n)))
        db.commit()
        real_all = Query.all

        def all_then_play(q):
            rows = real_all(q)
            other = self.Session()                      # a play raises the oldest right after they were read
            other.query(SegmentJob).filter(SegmentJob.jellyfin_item_id == "old00".ljust(32, "o")).update(
                {"priority": self.S.WATCHING})
            other.commit()
            other.close()
            return rows
        with mock.patch.object(Query, "all", all_then_play):
            self.S._trim_read_ahead(db)
        db.close()
        self.assertEqual(self.jobs()["old00".ljust(32, "o")], (self.S.WATCHING, "queued"))

    def test_at_most_twelve_read_ahead_jobs_wait_the_oldest_go(self):
        from models.database import SegmentJob
        db = self.Session()
        old = datetime.utcnow() - timedelta(minutes=30)
        for n in range(20):
            db.add(SegmentJob(jellyfin_item_id=f"old{n:02d}".ljust(32, "o"), state="queued",
                              priority=self.S.READ_AHEAD, queued_at=old + timedelta(seconds=n)))
        db.add(SegmentJob(jellyfin_item_id="play".ljust(32, "p"), state="queued", priority=self.S.WATCHING,
                          queued_at=old - timedelta(hours=5)))
        db.commit()
        db.close()
        self.open(SERIES, _FakeJellyfin(self.specials + self.s1))
        jobs = self.jobs()
        waiting = [i for i, (p, s) in jobs.items() if p == self.S.READ_AHEAD and s == "queued"]
        self.assertEqual(len(waiting), self.S.READ_AHEAD_MAX_QUEUED)
        self.assertTrue(self.ids(self.s1[0:4]) <= set(waiting), "the page just opened is kept")
        self.assertIn("old19".ljust(32, "o"), waiting)
        self.assertNotIn("old00".ljust(32, "o"), jobs)
        self.assertIn("play".ljust(32, "p"), jobs, "a play's job is never dropped")

    def test_making_room_keeps_this_opens_own_waiting_episodes(self):
        from models.database import SegmentJob
        db = self.Session()
        old = datetime.utcnow() - timedelta(minutes=30)
        for n, e in enumerate(self.s1[:2]):             # the two oldest waiting are this show's
            db.add(SegmentJob(jellyfin_item_id=e["Id"], state="queued", priority=self.S.READ_AHEAD,
                              queued_at=old - timedelta(minutes=5 - n)))
        db.commit()
        own = {e["Id"]: db.query(SegmentJob).filter_by(jellyfin_item_id=e["Id"]).one().id for e in self.s1[:2]}
        for n in range(10):
            db.add(SegmentJob(jellyfin_item_id=f"old{n:02d}".ljust(32, "o"), state="queued",
                              priority=self.S.READ_AHEAD, queued_at=old + timedelta(seconds=n)))
        db.commit()
        db.close()
        self.assertEqual(self.open(SERIES, _FakeJellyfin(self.specials + self.s1)), 2)
        jobs = self.jobs()
        waiting = [i for i, (p, s) in jobs.items() if p == self.S.READ_AHEAD and s == "queued"]
        self.assertEqual(len(waiting), self.S.READ_AHEAD_MAX_QUEUED)
        db = self.Session()
        for iid, job_id in own.items():
            self.assertEqual(db.query(SegmentJob).filter_by(jellyfin_item_id=iid).one().id, job_id,
                             "kept, not deleted and queued again")
        db.close()

    def test_read_ahead_jobs_not_started_in_three_hours_go(self):
        from models.database import SegmentJob
        db = self.Session()
        db.add(SegmentJob(jellyfin_item_id="stale".ljust(32, "s"), state="queued", priority=self.S.READ_AHEAD,
                          queued_at=datetime.utcnow() - timedelta(hours=4)))
        db.commit()
        db.close()
        self.open(SERIES, _FakeJellyfin(self.specials + self.s1))
        self.assertNotIn("stale".ljust(32, "s"), self.jobs())


class Worker(_Env):
    """The worker: plays first, read-ahead only while nothing plays or records."""

    def add(self, iid, priority, minutes_ago=0):
        from models.database import SegmentJob
        db = self.Session()
        db.add(SegmentJob(jellyfin_item_id=iid, state="queued", priority=priority,
                          queued_at=datetime.utcnow() - timedelta(minutes=minutes_ago)))
        db.commit()
        db.close()

    def run_worker(self, fake_run_job, busy=False, until=None, timeout=5.0):
        started = []

        async def go():
            task = asyncio.ensure_future(self.S._worker())
            try:
                deadline = asyncio.get_event_loop().time() + timeout
                while not until(started) and asyncio.get_event_loop().time() < deadline:
                    await asyncio.sleep(0.02)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        async def recording(job_id, **kw):
            started.append(job_id)
            return await fake_run_job(job_id)

        with mock.patch.object(self.S, "run_job", recording), \
                mock.patch.object(self.S, "_provider_busy", lambda: busy), \
                mock.patch.object(self.S, "_requeue_cut", lambda: None, create=True), \
                mock.patch.object(self.S, "BUSY_POLL_S", 0.05):
            asyncio.run(go())
        return started

    def ids_of(self):
        from models.database import SegmentJob
        db = self.Session()
        try:
            return {j.id: j.jellyfin_item_id for j in db.query(SegmentJob).all()}
        finally:
            db.close()

    def test_the_page_opened_last_is_read_first_in_episode_order(self):
        older = _FakeJellyfin(self.specials + self.s1)
        self.open(SERIES, older)                                         # S01E01-04, opened first
        db = self.Session()
        from models.database import SegmentJob
        db.query(SegmentJob).update({"queued_at": datetime.utcnow() - timedelta(minutes=5)})
        db.commit()
        db.close()
        self.assertEqual(self.open(self.s2[0]["Id"], _FakeJellyfin(self.specials + self.s1 + self.s2)), 3)  # S02E01-03, just now
        names = self.ids_of()
        started = self.run_worker(self._done, until=lambda s: len(s) >= 4, timeout=2.0)
        self.assertEqual([names[i] for i in started[:4]],
                         [e["Id"] for e in self.s2] + [self.s1[0]["Id"]])

    def test_the_episode_they_would_play_is_read_first_even_when_its_neighbours_were_waiting(self):
        fake = _FakeJellyfin(self.specials + self.s1)
        self.open(self.s1[2]["Id"], fake)                                # E3's page: E2-E6 waiting
        db = self.Session()
        from models.database import SegmentJob
        db.query(SegmentJob).update({"queued_at": datetime.utcnow() - timedelta(minutes=5)})
        db.commit()
        db.close()
        self.open(self.s1[0]["Id"], fake)                                # then E1's page: E1 is the newest row
        names = self.ids_of()
        started = self.run_worker(self._done, until=lambda s: len(s) >= 4, timeout=2.0)
        self.assertEqual([names[i] for i in started[:4]], [e["Id"] for e in self.s1[:4]])

    def test_within_an_open_the_episode_they_would_play_goes_before_its_partner(self):
        fake = _FakeJellyfin(self.specials + self.s1, next_up=self.s1[2])     # Next Up E3
        self.open(SERIES, fake)
        names = self.ids_of()
        started = self.run_worker(self._done, until=lambda s: len(s) >= 5, timeout=2.0)
        self.assertEqual([names[i] for i in started[:5]],
                         [self.s1[2]["Id"], self.s1[1]["Id"]] + [e["Id"] for e in self.s1[3:6]])

    async def _done(self, job_id):
        from models.database import SegmentJob
        db = self.Session()
        j = db.get(SegmentJob, job_id)
        j.state = "done"
        db.commit()
        db.close()
        return []

    def test_a_play_job_goes_before_older_read_ahead_jobs(self):
        self.add("ahead".ljust(32, "a"), self.S.READ_AHEAD, minutes_ago=10)
        self.add("play".ljust(32, "p"), self.S.WATCHING)
        started = self.run_worker(self._done, until=lambda s: len(s) >= 2)
        names = self.ids_of()
        self.assertEqual([names[i] for i in started[:2]], ["play".ljust(32, "p"), "ahead".ljust(32, "a")])

    def test_read_ahead_waits_while_something_plays_or_records_a_play_does_not(self):
        self.add("ahead".ljust(32, "a"), self.S.READ_AHEAD, minutes_ago=10)
        self.add("play".ljust(32, "p"), self.S.WATCHING)
        started = self.run_worker(self._done, busy=True, until=lambda s: False, timeout=0.5)
        names = self.ids_of()
        self.assertEqual([names[i] for i in started], ["play".ljust(32, "p")])
        self.assertEqual(self.jobs()["ahead".ljust(32, "a")], (self.S.READ_AHEAD, "queued"))


class ReviewFixes(Worker):
    def test_a_play_queued_before_the_read_ahead_starts_goes_first(self):
        self.add("ahead".ljust(32, "a"), self.S.READ_AHEAD)
        db = self.Session()
        job_id = db.query(__import__("models.database", fromlist=["SegmentJob"]).SegmentJob).first().id
        db.close()
        self.add("play".ljust(32, "p"), self.S.WATCHING)
        ran = []

        async def fake(jid, **kw):
            ran.append(jid)
            return []

        async def go():
            self.S._wake = asyncio.Event()
            return await self.S._run_yielding(job_id)

        with mock.patch.object(self.S, "run_job", fake):
            self.assertIsNone(asyncio.run(go()))
        self.assertEqual(ran, [])

    def test_a_stale_read_ahead_job_is_dropped_by_the_worker_not_run(self):
        self.add("stale".ljust(32, "s"), self.S.READ_AHEAD, minutes_ago=200)
        self.add("play".ljust(32, "p"), self.S.WATCHING)
        started = self.run_worker(self._done, until=lambda s: len(s) >= 1, timeout=1.0)
        self.assertEqual(len(started), 1)
        self.assertNotIn("stale".ljust(32, "s"), self.jobs())


class ReadAheadEdges(_Env):
    def test_a_missing_episodes_page_queues_nothing(self):
        self.s1[9]["LocationType"] = "Virtual"
        fake = _FakeJellyfin(self.specials + self.s1)
        self.assertEqual(self.open(self.s1[9]["Id"], fake), 0)
        self.assertEqual(self.jobs(), {})

    def test_jellyfin_not_answering_lets_the_next_open_try_again(self):
        fake = _FakeJellyfin(self.specials + self.s1)
        db = self.Session()
        try:
            with mock.patch("requests.get", side_effect=ConnectionError("down")):
                with self.assertRaises(ConnectionError):
                    self.S.read_ahead(db, USER, SERIES)
        finally:
            db.close()
        self.assertEqual(self.open(SERIES, fake), 4)


class RunJobPutBack(_Env):
    """The real run_job: a play's job stops a read-ahead only during its read (read_ends)."""

    AHEAD, PLAY = "ahead".ljust(32, "a"), "play".ljust(32, "p")

    def setUp(self):
        super().setUp()
        self.told, self.reads = [], []
        self.chapters = []
        self.read_s = 30                # how long the read-ahead's read takes
        self.on_read = None             # called when the read-ahead's read starts

    def add(self, iid, priority):
        from models.database import SegmentJob
        db = self.Session()
        job = SegmentJob(jellyfin_item_id=iid, state="queued", priority=priority)
        db.add(job)
        db.commit()
        job_id = job.id
        db.close()
        return job_id

    def get(self, job_id):
        from models.database import SegmentJob
        db = self.Session()
        try:
            j = db.get(SegmentJob, job_id)
            return (j.state, j.attempts, j.priority) if j else None
        finally:
            db.close()

    def drive(self, coro_fn):
        import services.subtitles as sub
        from pathlib import Path
        S = self

        async def probe(*a, **k):
            return 1300.0, list(S.chapters), [{"codec_type": "audio", "index": 1}]

        async def read_ends(source, background, duration, me, *a, **k):
            S.reads.append(me)
            if me == S.AHEAD and S.on_read is not None:
                hook, S.on_read = S.on_read, None
                await asyncio.to_thread(hook)
                await asyncio.sleep(S.read_s)           # a long ffmpeg read, stopped by the play
            return b"", b"", 1000.0, []

        with mock.patch.object(sub, "jellyfin_items", lambda db, ids: [{"Id": ids[0], "Path": "/media/x.mkv",
                                                                         "MediaSources": [{"Path": "/media/x.mkv"}]}]), \
                mock.patch.object(sub, "local_path", lambda p, roots=None: Path("/media/x.mkv")), \
                mock.patch.object(self.S, "probe", probe), mock.patch.object(self.S, "read_ends", read_ends), \
                mock.patch.object(self.S, "tell_jellyfin", lambda db, ids: S.told.append(list(ids))):
            async def go():
                self.S._wake, self.S._loop = asyncio.Event(), asyncio.get_running_loop()
                return await asyncio.wait_for(coro_fn(), 5)
            try:
                return asyncio.run(go())
            finally:
                self.S._wake = self.S._loop = None

    def queue_play(self, iid, priority=None):
        def hook():
            db = self.Session()
            try:
                self.S.queue(db, iid, priority or self.S.WATCHING)
            finally:
                db.close()
        return hook

    def test_a_play_puts_the_read_back_without_losing_an_attempt_and_publishes_its_chapter_intro(self):
        self.chapters = [(0.0, 60.0, "Intro"), (60.0, 1300.0, "Episode")]
        job_id = self.add(self.AHEAD, self.S.READ_AHEAD)
        self.on_read = self.queue_play(self.PLAY)
        self.assertIsNone(self.drive(lambda: self.S._run_yielding(job_id)))
        self.assertEqual(self.get(job_id), ("queued", 0, self.S.READ_AHEAD))
        self.assertEqual(self.told, [[self.AHEAD]], "the intro chapters gave reaches Jellyfin now")

    def test_a_play_on_the_episode_being_read_lets_it_finish(self):
        job_id = self.add(self.AHEAD, self.S.READ_AHEAD)

        def hook():
            db = self.Session()
            try:
                self.S.queue(db, self.AHEAD, self.S.WATCHING)    # play pressed on this very episode,
                self.S.queue(db, self.PLAY, self.S.SEASON)       # which queues its neighbours too
            finally:
                db.close()
        self.on_read = hook
        self.read_s = 0.5
        self.assertEqual(self.drive(lambda: self.S._run_yielding(job_id)), [])
        self.assertEqual(self.get(job_id)[0], "done")

    def test_a_play_next_to_the_episode_being_read_still_goes_first(self):
        job_id = self.add(self.AHEAD, self.S.READ_AHEAD)

        def hook():
            db = self.Session()
            try:
                self.S.queue(db, self.PLAY, self.S.WATCHING)     # play pressed on the episode before,
                self.S.queue(db, self.AHEAD, self.S.SEASON)      # which raises the one being read to a neighbour
            finally:
                db.close()
        self.on_read = hook
        self.assertIsNone(self.drive(lambda: self.S._run_yielding(job_id)))
        self.assertEqual(self.get(job_id), ("queued", 0, self.S.SEASON))

    def test_a_deleted_job_is_skipped_not_an_error(self):
        job_id = self.add(self.AHEAD, self.S.READ_AHEAD)
        db = self.Session()
        db.query(__import__("models.database", fromlist=["SegmentJob"]).SegmentJob).delete()
        db.commit()
        db.close()
        self.assertEqual(self.drive(lambda: self.S.run_job(job_id, yielding=True)), [])
        self.assertEqual(self.reads, [])


class UnlessPlayStopsTheRead(_Env):
    """_unless_play: the read (ffmpeg) is stopped on every way out; a failed play check reads on."""

    def _run(self, reading, side_effect):
        S = self.S

        async def go():
            S._wake = asyncio.Event()
            asyncio.get_running_loop().call_later(0.05, S._wake.set)
            with mock.patch.object(S, "_play_waiting", side_effect=side_effect):
                return await asyncio.wait_for(S._unless_play(reading, 1), 5)
        try:
            return asyncio.run(go())
        finally:
            S._wake = None

    def test_a_database_hiccup_while_checking_for_a_play_reads_on(self):
        async def reading():
            await asyncio.sleep(0.2)
            return "read"
        self.assertEqual(self._run(reading(), RuntimeError("database is locked")), "read")

    def test_cancelled_from_outside_stops_the_read(self):
        stopped = []

        async def reading():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                stopped.append(True)
                raise

        async def go():
            self.S._wake = asyncio.Event()
            t = asyncio.ensure_future(self.S._unless_play(reading(), 1))
            await asyncio.sleep(0.05)
            t.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t
            self.assertEqual(stopped, [True])
        try:
            asyncio.run(go())
        finally:
            self.S._wake = None


class QueueRaces(_Env):
    def test_two_requests_inserting_the_same_episode_keep_the_plays_priority(self):
        from sqlalchemy.orm import Query
        from models.database import SegmentJob
        iid = "race".ljust(32, "r")
        other = self.Session()
        other.add(SegmentJob(jellyfin_item_id=iid, state="queued", priority=self.S.READ_AHEAD))
        other.commit()
        other.close()
        real_first, calls = Query.first, []

        def first(q):
            calls.append(1)
            return None if len(calls) == 1 else real_first(q)    # the page open's row wasn't there yet
        db = self.Session()
        with mock.patch.object(Query, "first", first):
            self.S.queue(db, iid, self.S.WATCHING)
        db.close()
        self.assertEqual(self.jobs()[iid], (self.S.WATCHING, "queued"))

    def test_a_failed_title_queued_again_by_read_ahead_is_retried_gently_not_dropped_as_stale(self):
        from models.database import SegmentJob
        iid = "failed".ljust(32, "f")
        week = datetime.utcnow() - timedelta(days=7)
        db = self.Session()
        db.add(SegmentJob(jellyfin_item_id=iid, state="failed", priority=self.S.SEASON, attempts=3,
                          queued_at=week, finished_at=week))
        db.commit()
        self.S.queue(db, iid, self.S.READ_AHEAD)
        self.S._trim_read_ahead(db)
        db.close()
        self.assertEqual(self.jobs()[iid], (self.S.READ_AHEAD, "queued"),
                         "a page open's retry waits for a quiet provider like any read-ahead")

    def test_the_tell_answers_503_when_jellyfin_does_not_so_the_plugin_tells_again(self):
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "routers" / "subtitles.py").read_text(encoding="utf-8")
        body = src[src.index("async def segments_opened("):]
        body = body[:body.index("\n@router")]
        self.assertIn("raise HTTPException(503", body)


class TentacleShowPage(unittest.TestCase):
    def test_the_tentacle_web_show_page_reads_ahead(self):
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "routers" / "library.py").read_text(encoding="utf-8")
        body = src[src.index("def get_item_detail("):]
        body = body[:body.index("\n@router")]
        self.assertRegex(body, r'if media_type == "series" and item\.jellyfin_item_id[^\n]*:\n(\s+from services import segments\n)?'
                                   r'\s+segments\.read_ahead_soon\(user\.jellyfin_user_id, item\.jellyfin_item_id\)')


class PluginTellsOpenedPages(unittest.TestCase):
    """Source-level: the repository has no C# test project."""

    def setUp(self):
        import re
        from pathlib import Path
        plugin = Path(__file__).resolve().parents[2] / "tentacle-plugin"
        code = (plugin / "Services" / "SegmentReadAheadFilter.cs").read_text(encoding="utf-8")
        self.src = re.sub(r"/{2}[^\n]*", "", code)          # comments out
        self.reg = (plugin / "PluginServiceRegistrator.cs").read_text(encoding="utf-8")

    def test_registered_as_a_filter(self):
        self.assertIn("Filters.AddService<SegmentReadAheadFilter>()", self.reg)

    def test_only_jellyfins_item_request_for_shows_seasons_and_episodes(self):
        self.assertIn('("UserLibrary", "GetItem")', self.src)
        self.assertIn('("UserLibrary", "GetItemLegacy")', self.src)
        self.assertRegex(self.src, r"BaseItemKind\.Series or BaseItemKind\.Season or BaseItemKind\.Episode")

    def test_after_jellyfin_answered_in_the_background_once_per_person_and_title(self):
        act = self.src[self.src.index("OnActionExecutionAsync("):]
        self.assertLess(act.index("await next()"), act.index("api/segments/opened/"), "the page never waits")
        self.assertIn("Task.Run(", act)
        self.assertIn("Due(userId, dto.Id", act)
        self.assertIn("TimeSpan.FromMinutes(30)", self.src)

    def test_a_failed_tell_is_forgotten_so_the_next_open_tells_again(self):
        act = self.src[self.src.index("OnActionExecutionAsync("):]
        self.assertGreaterEqual(act.count("Forget(userId, itemId)"), 2, "on a non-success answer and on an exception")
        self.assertIn("(int)resp.StatusCode >= 500", act, "a 4xx stays told: no POST on every request")

    def test_the_home_heros_trailer_lookup_is_no_page_open(self):
        self.assertIn('IsTrailerPeek(context.HttpContext.Request.Query["Fields"]', self.src)
        self.assertIn('"RemoteTrailers"', self.src)
        from pathlib import Path
        hero = Path(__file__).resolve().parents[2] / "tentacle-plugin" / "Inject" / "tentacle-mediabar.js"
        self.assertIn("Fields: 'RemoteTrailers'", hero.read_text(encoding="utf-8"), "the hero still asks this way")

    def test_a_server_api_key_is_nobody_opening_a_page(self):
        act = self.src[self.src.index("OnActionExecutionAsync("):]
        self.assertIn('"Jellyfin-IsApiKey"', act)
        self.assertIn("if (apiKey ||", act)


if __name__ == "__main__":
    unittest.main()
