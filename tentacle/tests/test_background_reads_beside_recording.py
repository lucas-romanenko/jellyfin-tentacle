"""Tentacle's own background reads of a provider title (Skip
intro/credits fingerprints, services/segments.py; subtitles,
services/subtitles.py) next to a recording or a viewer.

Run from the tentacle/ directory:  python -m unittest tests.test_background_reads_beside_recording

An Xtream account that is over its real limit does not refuse the newcomer:
it 509s the connection that was ALREADY open (services/provider_activity.py).
So a background read must not open a provider connection while a recording, or the person's own episode, is being pulled
on that account -- whatever the configured ceiling (default 6) says.
"""
import asyncio
import unittest
from unittest import mock

import httpx

from test_offline_downloads import _DownloadBase, _download_request, _Held
from test_vod_proxy import _Client


class _FakeAccount:
    """The provider side: one real connection, newest wins. Counts how many
    times an already-open connection was cut by a newer one."""

    def __init__(self):
        self.open = []
        self.cut = []

    def connect(self, who):
        for other in self.open:
            self.cut.append((other, who))
        self.open = [who]


def _background(range_header=None):
    req = _download_request(range_header)
    req.scope["headers"] = [(k, v) for k, v in req.scope["headers"] if k != b"x-tentacle-offline"] + \
        [(b"x-tentacle-background", b"skip")]
    return req


class BackgroundReadsStandAside(_DownloadBase):
    def setUp(self):
        super().setUp()
        from models.database import set_setting
        # The default: no ceiling set (default 6), protection off.
        self.db.query(__import__("models.database", fromlist=["Setting"]).Setting) \
            .filter_by(key="livetv_max_concurrent_streams").delete()
        set_setting(self.db, "livetv_protect_recordings", "false")
        self.db.commit()

    def _start_background(self, account, holder_name):
        held = _Held([b"HEAD"])
        resp = httpx.Response(200, headers={"content-length": "1000", "content-type": "video/x-matroska"},
                              stream=held, request=httpx.Request("GET", self.upstream))
        script = {self.upstream: [resp]}
        log = self.log

        class Counting(_Client):
            async def send(s, request, stream=False):
                account.connect("background")
                return await _Client.send(s, request, stream)

        async def go():
            # The other connection is already open on the account.
            account.connect(holder_name)
            slots = self.livetv._stream_slots
            kind = "recording" if holder_name == "recording" else "vod"
            lease = await slots.acquire_lease(self.livetv.overall_stream_limit(self.db), 0.05, kind,
                                              holder_name, provider_id=self.provider.id,
                                              provider_limit=self.livetv.provider_stream_limit(self.db, self.provider))
            self.assertIsNotNone(lease)
            # A background read waits (its request open) while the account is
            # in use: short here, so the test sees it give up instead.
            with mock.patch("httpx.AsyncClient", lambda **kw: Counting(script, log, **kw)), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)), \
                    mock.patch.object(self.livetv, "_SLOT_WAIT_SECONDS", 0.05), \
                    mock.patch.object(self.vod, "DOWNLOAD_HOLD_SECONDS", 0.2), \
                    mock.patch.object(self.vod, "DOWNLOAD_RETRY_SECONDS", 0.05):
                try:
                    r = await self.vod.vod_stream("movie", self.token_file, _background(), self.db)
                    it = r.body_iterator
                    try:
                        await asyncio.wait_for(it.__anext__(), 0.3)
                    except (asyncio.TimeoutError, StopAsyncIteration):
                        pass
                    held.closed.set()
                    try:
                        await it.aclose()
                    except Exception:
                        pass
                except Exception:
                    pass                                 # refused: what we want
            slots.release_lease(lease)
        asyncio.run(go())

    def test_a_background_read_does_not_cut_a_running_recording(self):
        account = _FakeAccount()
        self._start_background(account, "recording")
        self.assertEqual([], account.cut,
                         "a Skip/subtitle background read opened a provider connection next to a running "
                         "recording: on a newest-wins account the recording gets 509")

    def test_a_background_read_does_not_cut_the_viewers_own_episode(self):
        account = _FakeAccount()
        self._start_background(account, "viewer")
        self.assertEqual([], account.cut,
                         "a background read opened a provider connection next to someone's playback "
                         "(on_play queues the next 6 episodes while the first one plays)")


class TwoBackgroundWorkersAtOnce(_DownloadBase):
    """services/segments.py and services/subtitles.py each run their own
    worker: two different titles read at the same time = two background
    provider connections at once."""

    def test_two_background_reads_on_one_account_are_not_granted_together(self):
        from models.database import Setting
        self.db.query(Setting).filter_by(key="livetv_max_concurrent_streams").delete()
        self.db.commit()

        async def go():
            slots = self.livetv._stream_slots
            lim = self.livetv.overall_stream_limit(self.db)
            plim = self.livetv.provider_stream_limit(self.db, self.provider)
            a = await slots.acquire_lease(lim, 0.05, "background", "movie:1:%d:1" % self.provider.id,
                                          provider_id=self.provider.id, provider_limit=plim)
            b = await slots.acquire_lease(lim, 0.05, "background", "movie:1:%d:2" % self.provider.id,
                                          provider_id=self.provider.id, provider_limit=plim)
            return a, b
        a, b = asyncio.run(go())
        self.assertIsNotNone(a)
        self.assertIsNone(b, "subtitles and skip-intro workers each held a provider connection at once")


class PropertyBackgroundNeverBesideAnother(_DownloadBase):
    """1,000 seeded runs of random opens/closes (recordings, viewers, films,
    background reads) on one account at the default settings (no ceiling set =
    default, protection off). Invariant: a background lease is never held
    while another pull on the same account is held."""

    def test_property(self):
        import random
        from models.database import Setting
        self.db.query(Setting).filter_by(key="livetv_max_concurrent_streams").delete()
        self.db.commit()
        lim = self.livetv.overall_stream_limit(self.db)
        plim = self.livetv.provider_stream_limit(self.db, self.provider)
        violations = []

        async def run(seed):
            rng = random.Random(seed)
            slots = self.livetv._StreamSlots()
            self.livetv._stream_slots = slots
            held = []
            for step in range(30):
                if held and rng.random() < 0.4:
                    slots.release_lease(held.pop(rng.randrange(len(held))))
                    continue
                kind = rng.choice(["recording", "live", "vod", "background", "background"])
                lease = await slots.acquire_lease(lim, 0.0, kind, f"{kind}-{seed}-{step}",
                                                  provider_id=self.provider.id, provider_limit=plim)
                if lease is not None:
                    held.append(lease)
                live = [l for l in slots.leases.values() if not l.preempted]
                if any(l.kind == "background" for l in live) and len(live) > 1:
                    return (seed, step, sorted(l.kind for l in live))
            return None

        async def go():
            for seed in range(1000):
                v = await run(seed)
                if v:
                    violations.append(v)
        asyncio.run(go())
        self.assertEqual([], violations[:3], f"{len(violations)}/1000 seeds held a background read next to "
                                             f"another pull on a newest-wins account")



class UnattendedReadsKeepToTheAccount(_DownloadBase):
    """#996: the broker's side of it, for both unattended kinds."""

    def setUp(self):
        super().setUp()
        from models.database import Setting
        self.db.query(Setting).filter_by(key="livetv_max_concurrent_streams").delete()     # the default, 6
        self.db.commit()

    def _limits(self):
        return self.livetv.overall_stream_limit(self.db), self.livetv.provider_stream_limit(self.db, self.provider)

    def test_a_recording_stops_a_running_save_offline_first(self):
        lim, plim = self._limits()
        stopped = []

        async def go():
            slots = self.livetv._StreamSlots()
            dl = await slots.acquire_lease(lim, 0.0, "download", "dl", provider_id=self.provider.id, provider_limit=plim)
            self.assertIsNotNone(dl)

            async def close():
                stopped.append(len([l for l in slots.leases.values() if l.kind == "recording"]))
            dl.on_preempt = close
            rec = await slots.acquire_lease(lim, 0.0, "recording", "rec", provider_id=self.provider.id, provider_limit=plim)
            self.assertIsNotNone(rec)
            self.assertTrue(dl.preempted)
            self.assertEqual(["recording"], [l.kind for l in slots.leases.values()])
        asyncio.run(go())
        self.assertEqual([1], stopped, "the download's connection is closed before the recording's opens")

    def test_a_waiting_background_read_gets_the_account_when_it_is_free(self):
        lim, plim = self._limits()

        async def go():
            slots = self.livetv._StreamSlots()
            viewer = await slots.acquire_lease(lim, 0.0, "vod", "v", provider_id=self.provider.id, provider_limit=plim)
            waiting = asyncio.ensure_future(slots.acquire_lease(lim, 2.0, "background", "b",
                                                                provider_id=self.provider.id, provider_limit=plim))
            await asyncio.sleep(0.05)
            self.assertFalse(waiting.done())
            slots.release_lease(viewer)
            return await waiting
        self.assertIsNotNone(asyncio.run(go()))

    def test_the_panels_max_connections_is_kept_when_it_says_more(self):
        lim, plim = self._limits()

        async def go():
            slots = self.livetv._StreamSlots()
            pid = self.provider.id
            v = await slots.acquire_lease(lim, 0.0, "vod", "v", provider_id=pid, provider_limit=plim)
            b = await slots.acquire_lease(lim, 0.0, "background", "b", provider_id=pid, provider_limit=plim,
                                          account_max=2)
            self.assertIsNotNone(b, "max_connections 2: one background read beside one viewer")
            b2 = await slots.acquire_lease(lim, 0.0, "background", "b2", provider_id=pid, provider_limit=plim,
                                           account_max=2)
            self.assertIsNone(b2)
            live = await slots.acquire_lease(lim, 0.0, "live", "l", provider_id=pid, provider_limit=plim)
            self.assertIsNotNone(live)
            self.assertTrue(b.preempted, "a third pull: the background read stands aside")
            self.assertFalse(v.preempted)
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
