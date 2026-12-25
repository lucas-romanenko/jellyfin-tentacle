"""A booked game whose channel doesn't open until just before it starts.

Run from the tentacle/ directory:  python -m unittest tests.test_recording_rules_channel_not_open_yet

Jellyfin 10.11.8 (RecordingsManager.RecordStream) opens a failed recording
again every 60 s, ten times, then deletes its timer. An event channel shows
the provider's placeholder until shortly before its game, and Tentacle refuses
that (#140), so with 15 minutes of pre-padding the tries can be used up before
the game starts. Seen live: 23:45 to 23:53 refused nine times, the tenth
opened; one more was left. The booking then said "ended" and stayed so.

Also: a refused open was remembered as a pull (#1035), so such a game could
read "Recorded"; and a network's booking ("n18") never found its pull.
"""
import unittest
from datetime import timedelta
from unittest import mock

import test_livetv_protect_review as PR
import test_recording_rules as T
from test_recording_rules import B, airing, at


def setUpModule():
    T.setUpModule()


class _Base(unittest.TestCase):
    scan, rows = T.Booking.scan, T.Booking.rows

    def setUp(self):
        T.Booking.setUp(self)
        from routers import livetv
        self.slots = livetv._stream_slots
        saved = self.slots.pull_starts
        self.slots.pull_starts = {}
        self.addCleanup(setattr, self.slots, "pull_starts", saved)
        self.rule.pre_padding_minutes = 15      # 22:45; the game is 23:00 to 01:30
        self.db.commit()

    def state(self):
        b = self.rows()[0]
        return b.state, b.reason


class GivenUpBeforeTheGame(_Base):
    def test_booked_again_when_jellyfin_gave_up_before_the_start(self):
        self.scan()
        self.jf.timers.clear()                  # 22:55: the eleventh try failed too
        self.scan(now=at(22, 57))
        self.assertEqual("booked", self.state()[0])
        self.assertEqual(1, len(self.jf.timers), "nothing records this game any more")

    def test_booked_again_while_the_game_is_on(self):
        self.scan()
        self.jf.timers.clear()
        self.scan(now=at(23, 20))
        self.assertEqual(("booked", 1), (self.state()[0], len(self.jf.timers)))

    def test_not_after_the_game(self):
        self.scan()
        self.jf.timers.clear()
        self.scan(now=at(1, 40, 25))
        self.assertEqual(("ended", "Stopped before its end in Jellyfin"), self.state())
        self.assertEqual([], self.jf.timers)

    def test_control_one_that_did_open_and_was_cancelled_stays_stopped(self):
        self.scan()
        self.slots.pull_starts["channel:5"] = [at(22, 45)]
        self.jf.timers.clear()
        self.scan(now=at(23, 20))
        self.assertEqual(("ended", "Stopped before its end in Jellyfin"), self.state())
        self.assertEqual([], self.jf.timers)

    def test_control_a_showing_someone_cancelled_is_not_booked_again(self):
        self.scan()
        self.rows()[0].state = "skipped"        # what the plugin reports for a cancel in Jellyfin
        self.db.commit()
        self.jf.timers.clear()
        self.scan(now=at(22, 57))
        self.assertEqual(("skipped", 0), (self.state()[0], len(self.jf.timers)))

    def test_it_looks_again_before_the_game_not_half_an_hour_later(self):
        asked = []
        self.scan()
        with mock.patch.object(B, "request_scan", lambda delay=3.0: asked.append(delay)), \
                mock.patch.object(B.G, "airings", lambda db, now: T.guide(self.game)):
            B.scan(self.db, jf=self.jf, now=at(22, 46))
            self.assertEqual([11 * 60], asked)                      # 22:57
            asked.clear()
            self.slots.pull_starts["channel:5"] = [at(22, 46)]      # it opened
            B.scan(self.db, jf=self.jf, now=at(22, 57))
            self.assertEqual([], asked)


class NetworkBookings(_Base):
    def setUp(self):
        super().setUp()
        self.game = airing("n18", "TSN 4", at(23), 150, "Live: NHL Hockey", "From Scotiabank Arena in Toronto.")
        for p in (mock.patch.object(B, "channel_ids", lambda db, entries=None: ({"n18": "jf5"}, {"jf5": "n18"})),
                  mock.patch("services.livetv_catalog._network_members", lambda db: {18: {"members": [40, 41]}})):
            p.start()
            self.addCleanup(p.stop)

    def test_its_pull_is_found_through_the_networks_channels(self):
        self.scan()
        self.slots.pull_starts["channel:41"] = [at(22, 45)]
        self.jf.timers.clear()
        self.scan(now=at(1, 45, 25))
        self.scan(now=at(2, 31, 25))
        self.assertEqual(("ended", "Recorded"), self.state())

    def test_booked_again_when_none_of_them_opened(self):
        self.scan()
        self.jf.timers.clear()
        self.scan(now=at(22, 57))
        self.assertEqual(("booked", 1), (self.state()[0], len(self.jf.timers)))


class ARefusedOpenIsNoPull(PR._Base):
    """Through stream_proxy itself."""

    async def _open(self, inner):
        from datetime import datetime
        lt, since = self.livetv, datetime.utcnow() - timedelta(seconds=1)

        async def recording(*a, **k):
            return {self.a.id}

        async def allowed(*a, **k):
            return True, ""
        with mock.patch.object(lt, "_recording_channel_ids", recording), \
                mock.patch.object(lt, "check_url", allowed), mock.patch.object(lt, "_stream_proxy_inner", inner):
            try:
                resp = await lt.stream_proxy(self.a.id, self.db)
                async for _ in resp.body_iterator:
                    pass
            except PR.HTTPException as e:
                self.assertEqual(503, e.status_code)
        self.assertEqual({}, lt._stream_slots.leases)
        return lt._stream_slots.pulled(f"channel:{self.a.id}", since)

    async def test_the_placeholder_is_not_a_pull(self):
        async def inner(*a, **k):
            raise self.livetv._PlaceholderRefusal("Channel unavailable: the provider served a placeholder")
        self.assertFalse(await self._open(inner), "a refused open counts as if the game had been recorded")

    async def test_control_a_stream_that_opened_is(self):
        async def inner(cid, ua, url, release, *a, **k):
            async def body():
                try:
                    yield b"G" + b"x" * 187
                finally:
                    release()
            return self.livetv.StreamingResponse(body())
        self.assertTrue(await self._open(inner))


if __name__ == "__main__":
    unittest.main()
