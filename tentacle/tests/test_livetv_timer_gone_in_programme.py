"""A guide that moves a running programme doesn't take the recording's rank.

Run from the tentacle/ directory:  python -m unittest discover -s tests

A programme's id in Jellyfin 10.11 is its channel and start. When the guide
moves one that is on, the next guide refresh deletes the timer
(RefreshTimers) while the recording runs on to the end it began with (seen on
a real 10.11.8: the timer gone, /LiveTv/Recordings?IsInProgress=true still
lists the recording with its timer's id). To Tentacle the recording became a
viewer: an outage longer than the viewer's budget ended it for good, at the
connection limit another recording took its stream, and its booking read
"Stopped before its end", which freed its place in the plan. After the
programme's end the timer was held already (#977).
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from unittest import mock

import test_recording_rules as T
from models.database import RecordingRule, RecordingRuleTerm
from routers import livetv
from test_recording_rules import airing, at


def setUpModule():
    T.setUpModule()


def _fmt(d):
    return d.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def game(tid="t1", channel=7):
    now = datetime.utcnow()
    return {"Id": tid, "Status": "InProgress", "ExternalChannelId": f"hdhr_{channel}",
            "StartDate": _fmt(now - timedelta(minutes=30)), "EndDate": _fmt(now + timedelta(hours=2)),
            "PostPaddingSeconds": 5400}


class TheLookup(unittest.TestCase):
    def setUp(self):
        for d in (livetv._fired_timers, livetv._fired_starts, livetv._fired_channels):
            d.clear()
            self.addCleanup(d.clear)

    def ask(self, timers, active=()):
        """What is recorded, when Jellyfin has these timers and these running recordings."""
        self.active = mock.Mock(side_effect=active if isinstance(active, Exception) else None,
                                return_value=set(active) if not isinstance(active, Exception) else None)
        with mock.patch.object(livetv, "_jellyfin_timers", lambda u, k: {"Items": timers}), \
                mock.patch.object(livetv, "_jellyfin_active_timer_ids", self.active, create=True):
            return livetv._recording_stream_ids_from_jellyfin("http://jf.test", "k")

    def test_the_guide_moved_it_and_jellyfin_records_on(self):
        self.ask([game()])
        answer = self.ask([], active={"t1"})
        self.assertEqual({"7"}, answer)
        self.assertEqual("programme", answer.phases["7"][0], "it gives way to nobody")
        self.assertEqual({"7"}, self.ask([], active={"t1"}), "and it stays so")

    def test_a_person_cancelled_it(self):
        self.ask([game()])
        self.assertEqual(set(), self.ask([], active=()))
        self.assertEqual({}, livetv._fired_timers)

    def test_jellyfin_doesnt_say(self):
        self.ask([game()])
        self.assertEqual({"7"}, self.ask([], active=RuntimeError("Jellyfin answered HTTP 500")))

    def test_jellyfin_is_asked_only_when_a_timer_is_gone(self):
        self.ask([game()])
        self.active.assert_not_called()
        self.ask([game()])
        self.active.assert_not_called()
        self.ask([], active={"t1"})
        self.active.assert_called_once()

    def test_at_the_limit_another_recording_doesnt_take_its_stream(self):
        async def run():
            slots = livetv._StreamSlots()
            running = await slots.acquire_lease(0, 0, "recording", "channel:7", stream_key="7", provider_id=1,
                                                provider_limit=1)
            self.ask([game()])
            answer = self.ask([], active={"t1"})
            slots.sync_recordings(answer, phases=answer.phases)
            other = await slots.acquire_lease(0, 0, "recording", "channel:8", stream_key="8", provider_id=1,
                                              provider_limit=1)
            self.assertFalse(running.preempted, "the running game was stopped for another recording")
            self.assertIsNone(other)
        with mock.patch.object(livetv, "_preempt_checker", mock.AsyncMock()):
            asyncio.run(run())


class WhatJellyfinIsAsked(unittest.TestCase):
    def test_as_an_administrator_with_the_timers_ids(self):
        livetv._active_viewer.clear()
        self.addCleanup(livetv._active_viewer.clear)
        asked = []

        def get(url, params=None, **k):
            asked.append((url, params))
            r = mock.MagicMock()
            r.__enter__.return_value = r
            r.json.return_value = (
                [{"Id": "kid", "Policy": {"IsAdministrator": False}}, {"Id": "boss", "Policy": {"IsAdministrator": True}}]
                if url.endswith("/Users") else {"Items": [{"Name": "Game", "TimerId": "t1"}, {"Name": "No id"}]})
            return r
        with mock.patch("requests.get", get):
            self.assertEqual({"t1"}, livetv._jellyfin_active_timer_ids("http://jf.test/", "k"))
            livetv._jellyfin_active_timer_ids("http://jf.test/", "k")
        self.assertEqual(["http://jf.test/Users"] + ["http://jf.test/LiveTv/Recordings"] * 2, [u for u, _ in asked])
        self.assertEqual(("boss", "true"), (asked[1][1]["UserId"], asked[1][1]["IsInProgress"]))


class TheBooking(unittest.TestCase):
    scan = T.Booking.scan
    rows = T.Booking.rows

    def setUp(self):
        T.Booking.setUp(self)
        self.slots = livetv._stream_slots
        for name, value in (("leases", {}), ("pull_starts", {})):
            self.addCleanup(setattr, self.slots, name, getattr(self.slots, name))
            setattr(self.slots, name, value)
        self.scan()
        self.jf.timers[0]["Status"] = "InProgress"
        self.scan(now=at(23, 5))
        self.assertEqual("recording", self.rows()[0].state)
        self.moved = airing("c5", "Sportsnet Ontario", at(23, 10), 150, "Live: NHL Hockey",
                            "From Scotiabank Arena in Toronto.")
        self.jf.timers.clear()          # the guide moved the running game by 10 minutes

    def pull(self, kind):
        self.slots.leases[1] = mock.Mock(owner="channel:5", kind=kind, preempted=False)

    def test_it_is_still_recording_and_recorded_in_the_end(self):
        self.pull("recording")
        self.scan(now=at(23, 40), items=[self.moved])
        self.assertEqual(("recording", "Recording now"), (self.rows()[0].state, self.rows()[0].reason))
        self.assertEqual([], self.jf.timers, "not booked a second time")
        self.slots.leases.clear()
        self.scan(now=at(2, 31, 25), items=[airing("c9", "Other", at(3, 0, 25), 60, "News")])
        self.assertEqual(("ended", "Recorded"), (self.rows()[0].state, self.rows()[0].reason))

    def test_a_person_stopped_it_and_somebody_watches_the_channel(self):
        self.pull("live")
        self.scan(now=at(23, 40), items=[self.moved])
        self.assertEqual(("ended", "Stopped before its end in Jellyfin"),
                         (self.rows()[0].state, self.rows()[0].reason))

    def test_with_one_stream_no_other_game_is_booked_over_it(self):
        self.pull("recording")
        self.db.add(RecordingRule(id=9, name="Curling", kind="keywords", mode="record", active=True, skip_replays=True,
                                  pregame_next=False, pre_padding_minutes=5, post_padding_minutes=10, priority=0))
        self.db.add(RecordingRuleTerm(rule_id=9, term="Curling"))
        self.db.commit()
        curling = airing("c6", "TSN 1", at(0, 30, 25), 60, "Curling")
        ids = {"c5": "jf5", "c6": "jf6"}
        self.jf.programmes.append({"Id": "p6", "ChannelId": "jf6", "Name": "Curling",
                                   "StartDate": "2026-10-25T00:30:00.0Z", "EndDate": "2026-10-25T01:30:00.0Z"})
        with mock.patch.object(T.B, "channel_ids", lambda db, entries=None: (ids, {v: k for k, v in ids.items()})), \
                mock.patch("routers.livetv.provider_stream_limit", lambda db, p: 1):
            self.scan(now=at(23, 40), items=[self.moved, curling])
        self.assertEqual([], self.jf.timers, "booked, it would take the running game's only stream")


if __name__ == "__main__":
    unittest.main()
