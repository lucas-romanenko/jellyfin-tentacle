"""Skip intro, subtitles and Save offline stand aside (#996, #999): the
guards no test held yet (found by mutation testing: each test fails when
its guard is taken out).

Run from the tentacle/ directory:  python -m unittest tests.test_unattended_reads_guards

The broker (routers/livetv.py):
- An unattended pull that took another's slot keeps to its cap too: a
  viewer opening later stops it.
- With no limits at all (overall 0, provider 0) a background read still
  doesn't open beside a recording.
- A pull that takes a slot on another account still stops the unattended
  pull in its way on its own account.
- A Save offline takes the slot of a background read on its own account,
  not the newer one on another account.
- A newcomer that goes away while the reads in its way are being stopped
  gives its slot back.
The relay (routers/vod.py):
- Save offline keeps to the panel's max_connections when it gives one.
- A background read waits while the account is in use, and gets it when free.
- A waiting background read stops when its client went away (ffmpeg
  seeking or giving up closes it).
Timeouts: a background read's wait isn't a failed attempt.
"""
import asyncio
import unittest
from unittest import mock

import httpx
from starlette.requests import Request

from test_offline_downloads import _DownloadBase, _download_request, _Held
from test_vod_proxy import _Client


def _background(disconnected=False):
    req = _download_request()
    req.scope["headers"] = [(k, v) for k, v in req.scope["headers"] if k != b"x-tentacle-offline"] + \
        [(b"x-tentacle-background", b"skip")]
    if disconnected:
        async def receive():
            return {"type": "http.disconnect"}
        req = Request(req.scope, receive)
    return req


class TheBroker(unittest.TestCase):
    def setUp(self):
        import routers.livetv as livetv
        self.livetv = livetv

    def _acq(self, slots, kind, owner, pid=1, limit=6, plim=6, wait=0.0, account_max=None):
        return slots.acquire_lease(limit, wait, kind, owner, provider_id=pid, provider_limit=plim,
                                   account_max=account_max)

    def test_a_save_offline_that_took_a_background_reads_slot_still_stands_aside(self):
        async def go():
            slots = self.livetv._StreamSlots()
            b = await self._acq(slots, "background", "b")
            dl = await self._acq(slots, "download", "dl")
            self.assertIsNotNone(dl)
            self.assertTrue(b.preempted)
            v = await self._acq(slots, "vod", "v")
            self.assertIsNotNone(v)
            self.assertTrue(dl.preempted, "a viewer opened beside a Save offline (cap 1): newest wins, the viewer 509s")
        asyncio.run(go())

    def test_with_no_limits_a_background_read_does_not_open_beside_a_recording(self):
        async def go():
            slots = self.livetv._StreamSlots()
            rec = await self._acq(slots, "recording", "rec", limit=0, plim=0)
            self.assertIsNotNone(rec)
            return await self._acq(slots, "background", "b", limit=0, plim=0)
        self.assertIsNone(asyncio.run(go()), "limits off (0): the background read opened beside the recording")

    def test_a_pull_that_takes_a_slot_on_another_account_still_stops_the_one_in_its_way(self):
        async def go():
            slots = self.livetv._StreamSlots()
            dl = await self._acq(slots, "download", "dl", pid=1, limit=2)
            await asyncio.sleep(0.01)
            b2 = await self._acq(slots, "background", "b2", pid=2, limit=2)
            self.assertIsNotNone(dl)
            self.assertIsNotNone(b2)
            v = await self._acq(slots, "vod", "v", pid=1, limit=2)
            self.assertIsNotNone(v)
            self.assertTrue(b2.preempted)
            self.assertTrue(dl.preempted, "the viewer opened on account 1 beside its Save offline")
        asyncio.run(go())

    def test_a_save_offline_takes_the_background_slot_on_its_own_account(self):
        async def go():
            slots = self.livetv._StreamSlots()
            b1 = await self._acq(slots, "background", "b1", pid=1)
            await asyncio.sleep(0.01)
            b2 = await self._acq(slots, "background", "b2", pid=2)
            dl = await self._acq(slots, "download", "dl", pid=1)
            self.assertIsNotNone(dl, "a Save offline waited behind a Skip read on its own account")
            self.assertTrue(b1.preempted)
            self.assertFalse(b2.preempted)
        asyncio.run(go())

    def test_a_newcomer_that_goes_away_meanwhile_gives_its_slot_back(self):
        async def go():
            slots = self.livetv._StreamSlots()
            b = await self._acq(slots, "background", "b")

            async def slow_close():
                await asyncio.sleep(1.0)
            b.on_preempt = slow_close
            v = asyncio.ensure_future(self._acq(slots, "vod", "v"))
            await asyncio.sleep(0.05)
            v.cancel()
            try:
                await v
            except asyncio.CancelledError:
                pass
            return [l.owner for l in slots.leases.values()]
        self.assertEqual([], asyncio.run(go()), "the newcomer's slot stayed held after it went away")


class TheRelay(_DownloadBase):
    def setUp(self):
        super().setUp()
        from models.database import Setting
        self.db.query(Setting).filter_by(key="livetv_max_concurrent_streams").delete()     # the default
        self.db.commit()

    def _lims(self):
        return self.livetv.overall_stream_limit(self.db), self.livetv.provider_stream_limit(self.db, self.provider)

    async def _viewer(self):
        lim, plim = self._lims()
        return await self.livetv._stream_slots.acquire_lease(lim, 0.0, "vod", "someone watching",
                                                              provider_id=self.provider.id, provider_limit=plim)

    def _held(self, n=1):
        helds, resps = [], []
        for _ in range(n):
            held = _Held([b"HEAD"])
            helds.append(held)
            resps.append(httpx.Response(200, headers={"content-length": "1000", "content-type": "video/x-matroska"},
                                        stream=held, request=httpx.Request("GET", self.upstream)))
        return helds, {self.upstream: resps}

    def _patches(self, script, **vod):
        ps = [mock.patch("httpx.AsyncClient", lambda **kw: _Client(script, self.log, **kw)),
              mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True))]
        ps += [mock.patch.object(self.vod, k, v) for k, v in vod.items()]
        return ps

    async def _close(self, resp, helds):
        for h in helds:
            h.closed.set()
        try:
            await resp.body_iterator.aclose()
        except Exception:
            pass

    def test_save_offline_keeps_to_the_panels_max_connections(self):
        self.provider.max_connections = 2
        self.db.commit()
        helds, script = self._held()

        async def go():
            v = await self._viewer()
            ps = self._patches(script)
            for p in ps:
                p.start()
            try:
                resp = await self.vod.vod_stream("movie", self.token_file, _download_request(), self.db)
                await self._close(resp, helds)
                return resp.status_code
            finally:
                for p in ps:
                    p.stop()
                self.livetv._stream_slots.release_lease(v)
        self.assertEqual(200, asyncio.run(go()), "max_connections 2: a Save offline beside one viewer")

    def test_a_background_read_waits_and_gets_the_account_when_it_is_free(self):
        helds, script = self._held()

        async def go():
            v = await self._viewer()
            ps = self._patches(script, DOWNLOAD_HOLD_SECONDS=10.0)
            for p in ps:
                p.start()
            try:
                read = asyncio.ensure_future(self.vod.vod_stream("movie", self.token_file, _background(), self.db))
                await asyncio.sleep(0.3)
                self.assertFalse(read.done(), "a background read was refused while someone watched (ffmpeg fails it)")
                self.livetv._stream_slots.release_lease(v)
                resp = await asyncio.wait_for(read, 2)
                await self._close(resp, helds)
                return resp.status_code
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual(200, asyncio.run(go()))

    def test_a_waiting_background_read_stops_when_its_client_went_away(self):
        async def go():
            v = await self._viewer()
            ps = self._patches({}, DOWNLOAD_HOLD_SECONDS=10.0)
            for p in ps:
                p.start()
            try:
                from fastapi import HTTPException
                with self.assertRaises(HTTPException):
                    await asyncio.wait_for(self.vod.vod_stream("movie", self.token_file,
                                                               _background(disconnected=True), self.db), 2)
            finally:
                for p in ps:
                    p.stop()
                self.livetv._stream_slots.release_lease(v)
        asyncio.run(go())


class TheWaitIsNotAFailedRead(unittest.TestCase):
    def test_read_timeouts_include_the_wait_on_background_reads_only(self):
        from services import subtitles as S
        self.assertEqual(600 + S.BACKGROUND_WAIT_SECONDS, S.read_timeout(600, True))
        self.assertEqual(600, S.read_timeout(600, False))

    def test_ffmpeg_waits_on_the_relay_as_long(self):
        from services import subtitles as S
        args = S._input_args("http://127.0.0.1:8888/api/vod/movie/x", True)
        self.assertGreaterEqual(int(args[args.index("-rw_timeout") + 1]) / 1_000_000, S.BACKGROUND_WAIT_SECONDS)

    def test_skip_intros_reads_are_background_reads_with_the_longer_timeout(self):
        from services import segments as Seg
        from services import subtitles as S
        seen, timeouts = [], []

        async def ffmpeg(cmd, background=False):
            seen.append(background)
            for i, a in enumerate(cmd):
                if a == "raw":
                    __import__("pathlib").Path(cmd[i + 1]).write_bytes(b"\0" * 8)
            return ""
        import os
        from tmp_dirs import temp_dir
        with mock.patch.dict(os.environ, {"DATA_DIR": temp_dir(self)}), mock.patch.object(Seg, "_ffmpeg", ffmpeg):
            asyncio.run(Seg.read_ends("http://127.0.0.1:8888/api/vod/movie/x", True, 1500.0, "c" * 32))
        self.assertEqual([True, True], seen)

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"", b""

            def kill(self):
                pass

        async def spawn(*a, **k):
            return _Proc()
        real_wait_for = asyncio.wait_for

        async def wait_for(aw, timeout):
            timeouts.append(timeout)
            return await real_wait_for(aw, timeout)
        with mock.patch("asyncio.create_subprocess_exec", spawn), mock.patch("asyncio.wait_for", wait_for):
            asyncio.run(Seg._ffmpeg(["ffmpeg"], True))
        self.assertEqual([Seg.READ_TIMEOUT_SECONDS + S.BACKGROUND_WAIT_SECONDS], timeouts)


if __name__ == "__main__":
    unittest.main()
