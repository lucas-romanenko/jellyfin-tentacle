"""Save offline waits for a free provider connection instead of failing.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Most accounts carry one download at a time (#996). Two copies are made at
once, so the second episode of a show was refused by the relay (503) while
the first was read, and "couldn't get this one ready" was its answer: of six
episodes saved in one tap, three. The same for any title asked for while
someone watched or a recording ran.

- Every episode of a show gets ready, one after the other.
- A title asked for while someone watches starts when they stop.
- One that fails for another reason fails at once; waiting has an end.
"""
import asyncio
import re
import time
import unittest
from pathlib import Path
from unittest import mock

from dashboard_js import HAVE_NODE, node
from test_offline_downloads import _DownloadBase, _download_request
from test_offline_spool_guards import _Spool
from test_vod_proxy import _Client

PLAN = {"video": "copy", "audio": "aac", "duration": 60.0, "phone": False}


class _Account(_Spool):
    """The makings' two steps (a look inside, ffmpeg) against the real broker,
    on an account that carries `carries` connections: refused as the relay
    refuses them."""
    carries = 1

    def setUp(self):
        super().setUp()
        from routers import livetv, vod
        self.livetv, self.vod = livetv, vod
        slots = mock.patch.object(livetv, "_stream_slots", livetv._StreamSlots())
        slots.start()
        self.addCleanup(slots.stop)
        for name, value in (("WAIT_FREE_LOOK_S", 0.01), ("WAIT_FREE_TRY_S", 5)):
            p = mock.patch.object(self.C, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("probe", self.look), ("_ffmpeg", self.ffmpeg), ("plan", lambda *a: dict(PLAN)),
                            ("output_estimate", lambda *a: 1000), ("_room_for", lambda *a, **k: True)):
            p = mock.patch.object(self.C, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.tries, self.most, self.broken = [], 0, set()

    async def read(self, item, seconds):
        """A download through the relay (routers/vod.py _download): True when it got a connection."""
        self.tries.append(item)
        args = (6, 1, 0, False, self.carries, None)
        lease = await self.livetv._stream_slots.acquire_lease(
            6, 0.03, "download", f"vod:movie:1:{item}", provider_id=1, provider_limit=0, account_max=self.carries)
        if lease is None:
            getattr(self.vod, "_note_download_refused", lambda a: None)(args)
            return False
        self.most = max(self.most, self.livetv._stream_slots.provider_active(1))
        await asyncio.sleep(seconds)
        self.livetv._stream_slots.release_lease(lease)
        return item not in self.broken

    async def look(self, url, token, item):
        if not await self.read(item, 0.01):
            raise self.C.FamilyError(self.C.BROKE, 502)
        return {"format": {}}

    async def ffmpeg(self, job, *a):
        if await self.read(job.item_id, 0.1):
            job.reached = PLAN["duration"]
            job.done, job.size, job.finished = True, 1000, time.time()
        else:
            job.error, job.finished = self.C.BROKE, time.time()

    async def make(self, *jobs):
        await asyncio.wait_for(asyncio.gather(
            *(self.C._make(j, frozenset(), "http://jellyfin/x", "k", "Roman") for j in jobs)), 20)

    async def watch(self, kind="vod"):
        lease = await self.livetv._stream_slots.acquire_lease(6, 0.1, kind, "someone", provider_id=1)
        self.assertIsNotNone(lease)
        return lease


class AShowSavedInOneTap(_Account):
    def test_every_episode_gets_ready(self):
        jobs = [self._job(n, 1000) for n in range(1, 7)]
        asyncio.run(self.make(*jobs))
        self.assertEqual([(True, "")] * 6, [(j.done, j.error) for j in jobs])
        self.assertEqual(1, self.most, "more than the account carries at once")

    def test_the_time_the_others_take_is_not_held_against_the_one_that_waits(self):
        jobs = [self._job(n, 1000) for n in range(1, 7)]
        with mock.patch.object(self.C, "WAIT_FREE_S", 0.15, create=True), \
                mock.patch.object(self.vod, "downloading", lambda: True, create=True):
            asyncio.run(self.make(*jobs))
        self.assertEqual([True] * 6, [j.done for j in jobs])


class TheConnectionTakenBetweenTwoReads(_Account):
    """ffmpeg read the index at the end of an MP4, and another copy took the
    connection before it was back at the start: it ends at 0 s, without an error."""

    def make_refused(self, times):
        left = [times]

        async def ffmpeg(job, *a):
            job.broke_off = False
            if left[0]:
                left[0] -= 1
                lease = await self.watch("download")            # the other copy
                self.assertFalse(await self.read(job.item_id, 0))
                self.livetv._stream_slots.release_lease(lease)
                job.reached, job.broke_off = 0.0, True
                job.short = self.C._ends_short(job, PLAN)
                return
            await self.ffmpeg(job)
        job = self._job(1, 1000)
        with mock.patch.object(self.C, "_ffmpeg", ffmpeg):
            asyncio.run(self.make(job))
        return job

    def test_twice_in_a_row_it_is_made_when_there_is_one(self):
        job = self.make_refused(2)
        self.assertEqual((True, "", PLAN["duration"], False), (job.done, job.error, job.reached, job.waiting))

    def test_more_often_than_a_making_is_tried(self):
        self.assertTrue(self.make_refused(self.C.STALL_RESTARTS + 3).done)


class AskedForWhileTheAccountIsInUse(_Account):
    def asked_while(self, kind):
        from services.offline_saves import _answer

        async def go():
            lease = await self.watch(kind)
            job = self._job(1, 1000)
            making = asyncio.ensure_future(self.make(job))
            await asyncio.sleep(0.4)
            before = (job.done, job.error, list(self.tries), lease.preempted)
            self.assertTrue(_answer("x", None, job)["waiting"], "the page can't say what it waits for")
            self.livetv._stream_slots.release_lease(lease)
            await asyncio.sleep(0.08)
            self.assertFalse(job.done or job.waiting, "being made, and still said to wait")
            await making
            return job, before
        return asyncio.run(go())

    def test_it_starts_when_they_stop_watching(self):
        job, before = self.asked_while("vod")
        self.assertEqual((False, "", False), (before[0], before[1], before[3]))
        self.assertEqual(1, len(before[2]), "it kept asking Jellyfin while nothing had changed")
        self.assertEqual((True, ""), (job.done, job.error))

    def test_the_same_for_a_recording(self):
        job, before = self.asked_while("recording")
        self.assertFalse(before[3], "the recording lost its connection")
        self.assertTrue(job.done)

    def test_after_hours_of_it_the_page_says_it_did_not_work(self):
        async def go():
            await self.watch()
            job = self._job(1, 1000)
            await self.make(job)
            return job
        with mock.patch.object(self.C, "WAIT_FREE_S", 0.2, create=True), \
                mock.patch.object(self.C, "WAIT_FREE_TRY_S", 0.05, create=True):
            job = asyncio.run(go())
        self.assertEqual((False, self.C.BROKE), (job.done, job.error))
        self.assertGreater(len(self.tries), 1, "it never waited")

    def test_removed_while_it_waits_it_stops(self):
        async def go():
            await self.watch()
            job = self._job(1, 1000)
            job.task = asyncio.ensure_future(self.C._make(job, frozenset(), "http://jellyfin/x", "k", "Roman"))
            await asyncio.sleep(0.15)
            self.assertFalse(job.task.done(), "it didn't wait")
            self.C.stop(job)
            await asyncio.wait([job.task], timeout=2)
            return job.task.cancelled()
        self.assertTrue(asyncio.run(go()))


class AFileOfOursMeanwhile(_Account):
    """A recording, or a film on the server itself, needs no provider
    connection: titles that wait for one don't hold it up."""

    def meanwhile(self, picture):
        plan = {**PLAN, "video": picture}

        async def look(url, token, item):
            return {"format": {}} if item == ours.item_id else await self.look(url, token, item)

        async def ffmpeg(job, *a):
            if job is not ours:
                return await self.ffmpeg(job)
            job.done, job.size, job.finished, job.reached = True, 1000, time.time(), 60.0

        async def go():
            lease = await self.watch(self.kind)
            making = asyncio.ensure_future(self.make(*theirs))
            await asyncio.sleep(0.3)
            self.assertTrue(theirs[0].waiting and theirs[1].waiting)
            try:
                await asyncio.wait_for(self.make(ours), 1.5)
            except asyncio.TimeoutError:
                pass
            got = ours.done
            self.livetv._stream_slots.release_lease(lease)
            await making
            return got
        theirs, ours = [self._job(n, 1000) for n in range(1, 5)], self._job(9, 1000)
        from services import multiview

        async def encoder():
            return "x264"
        with mock.patch.object(self.C, "probe", look), mock.patch.object(self.C, "_ffmpeg", ffmpeg), \
                mock.patch.object(self.C, "plan", lambda *a: dict(plan)), \
                mock.patch.object(multiview, "encoder", encoder):
            got = asyncio.run(go())
        self.assertEqual([(True, "")] * 4, [(j.done, j.error) for j in theirs], "the titles that waited")
        self.assertLessEqual(self.most, 1)
        self.assertEqual([[]] * 5, [getattr(j, "turns", []) for j in [*theirs, ours]])
        self.assertEqual(self.C.MAX_JOBS, self.C._semaphore()._value, "a place got lost")
        return got

    kind = "recording"

    def test_it_gets_ready_while_the_others_wait(self):
        self.assertTrue(self.meanwhile("copy"), "it waited for a connection it doesn't need")

    def test_the_same_when_its_picture_is_converted(self):
        self.assertTrue(self.meanwhile("encode"))

    def test_removed_while_it_waits_no_place_is_lost(self):
        async def go():
            await self.watch()
            job = self._job(1, 1000)
            job.task = asyncio.ensure_future(self.C._make(job, frozenset(), "http://jellyfin/x", "k", "Roman"))
            await asyncio.sleep(0.15)
            job.task.cancel()
            await asyncio.wait([job.task], timeout=2)
            return self.C._semaphore()._value
        self.assertEqual(self.C.MAX_JOBS, asyncio.run(go()))


class BrokenForAnotherReason(_Account):
    def test_it_fails_at_once(self):
        job = self._job(1, 1000)
        self.broken.add(job.item_id)
        asyncio.run(self.make(job))
        self.assertEqual((False, self.C.BROKE), (job.done, job.error))
        self.assertEqual(1, len(self.tries))


class WhatTheRelaySays(_DownloadBase):
    """routers/vod.py: which refusals are for want of a connection, and when there is one again."""

    def ask(self, during=None):
        from fastapi import HTTPException

        async def go():
            if during is not None:
                await during()
            with mock.patch("httpx.AsyncClient", lambda **kw: _Client({}, self.log, **kw)), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)):
                with self.assertRaises(HTTPException) as cm:
                    await self.vod.vod_stream("movie", self.token_file, _download_request(), self.db)
            return cm.exception.status_code
        return asyncio.run(go())

    def test_refused_for_want_of_a_connection_is_noted(self):
        async def watching():
            await self.livetv._stream_slots.acquire_lease(1, 0.1, "vod", "someone watching")
        t0 = time.monotonic()
        self.assertEqual(503, self.ask(watching))
        self.assertTrue(self.vod.download_refused_since(t0))
        self.assertFalse(self.vod.download_refused_since(time.monotonic() + 1))
        self.assertFalse(self.vod.download_has_room())
        self.livetv._stream_slots.leases.clear()
        self.assertTrue(self.vod.download_has_room())

    def room(self, *running, carries=1, own_limit=0, protect=False):
        async def go():
            slots = self.livetv._stream_slots
            slots.leases.clear()
            for kind, provider in running:
                slots._grant(kind, f"{kind}:{provider}", None, provider)
            slots.protect = protect
            self.vod._note_download_refused((3, 1, own_limit, protect, carries, None))
            return self.vod.download_has_room()
        try:
            return asyncio.run(go())
        finally:
            self.livetv._stream_slots.protect = False

    def test_when_there_is_room(self):
        self.assertTrue(self.room())
        self.assertFalse(self.room(("vod", 1)))
        self.assertFalse(self.room(("download", 1)))
        self.assertTrue(self.room(("background", 1)), "a background read gives way to a download")
        self.assertTrue(self.room(("vod", 2)), "another provider's connection")
        self.assertTrue(self.room(("vod", 1), carries=2))
        self.assertFalse(self.room(("vod", 1), carries=2, own_limit=1))
        self.assertFalse(self.room(("vod", 2), ("live", 2), ("live", 2)), "the overall limit")
        self.assertFalse(self.room(("recording", 1), protect=True, carries=2), "a protected recording")
        self.assertTrue(self.room(("recording", 2), protect=True), "one on another account (#923)")
        self.assertTrue(self.room(("recording", 2)))


@unittest.skipUnless(HAVE_NODE, "needs node")
class WhatThePageSays(unittest.TestCase):
    def test_a_title_that_waits_says_so(self):
        src = (Path(__file__).resolve().parents[1] / "static" / "js" / "offline.js").read_text(encoding="utf-8")
        parts = [re.search(r"^function %s\(.*?^}" % f, src, re.S | re.M).group(0)
                 for f in ("_offServerState", "_offServerWords")]
        said = node("\n".join(parts) + "\nconsole.log(JSON.stringify([{waiting: true}, {waiting: false}, "
                    "{fraction: 0.4}].map(a => _offServerWords(_offServerState({state: 'preparing', ...a})))));")
        self.assertIn("connection to your provider is in use", said[0])
        self.assertEqual(["Getting ready on the server", "Getting ready on the server · 40%"], said[1:])


if __name__ == "__main__":
    unittest.main()
