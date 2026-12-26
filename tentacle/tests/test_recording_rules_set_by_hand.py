"""A game someone set to record in Jellyfin is not booked a second time.

Run from the tentacle/ directory:  python -m unittest discover -s tests

A timer someone else made counted as the game's recording only on the channel
the rule would pick, at the listing's start. A game on two channels, recorded
by hand on the other one, was recorded twice; so was one set by hand with a
quarter of an hour in front (a timer made while the guide is empty has no
programme, only a channel and times). On an account with one connection the
two cut each other.
"""
import unittest
from datetime import timedelta
from unittest import mock

import test_recording_rules as T
from test_recording_rules import B, airing, at


def setUpModule():
    T.setUpModule()


class SetByHand(unittest.TestCase):
    scan = T.Booking.scan
    rows = T.Booking.rows

    def setUp(self):
        T.Booking.setUp(self)
        ids = {"c5": "jf5", "c6": "jf6"}
        pt = mock.patch.object(B, "channel_ids", lambda db, entries=None: (ids, {v: k for k, v in ids.items()}))
        pt.start()
        self.addCleanup(pt.stop)
        self.other = airing("c6", "Sportsnet East", at(23), 150, "Live: NHL Hockey",
                            "From Scotiabank Arena in Toronto.")
        self.jf.programmes.append(dict(self.jf.programmes[0], Id="p6", ChannelId="jf6"))
        self.both = [self.game, self.other]

    def by_hand(self, channel, start, end, **k):
        self.jf.timers.append(dict({"Id": "mine", "ChannelId": channel, "Status": "New", "ProgramId": None,
                                    "StartDate": start.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"),
                                    "EndDate": end.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")}, **k))

    def assertOnlyTheirs(self):
        self.assertEqual(["mine"], [t["Id"] for t in self.jf.timers], "a second recording of the game")
        self.assertEqual(["covered"], [b.state for b in self.rows()])

    def test_the_rule_alone_books_one_channel(self):
        self.scan(items=self.both)
        self.assertEqual(1, len(self.jf.timers))

    def test_on_either_channel(self):
        end = at(23) + timedelta(minutes=150)
        for channel in ("jf5", "jf6"):
            with self.subTest(channel):
                self.jf.timers.clear()
                self.by_hand(channel, at(23), end)
                self.scan(items=self.both)
                self.assertOnlyTheirs()
                self.scan(items=self.both, now=T.NOW + timedelta(minutes=30))
                self.assertOnlyTheirs()

    def test_by_hand_with_time_around_it(self):
        self.by_hand("jf6", at(22, 45), at(23) + timedelta(minutes=240))
        self.scan(items=self.both)
        self.assertOnlyTheirs()

    def test_cancelled_by_hand_the_rule_books_it(self):
        self.by_hand("jf6", at(22, 45), at(23) + timedelta(minutes=240))
        self.scan(items=self.both)
        self.jf.timers.clear()
        self.scan(items=self.both, now=T.NOW + timedelta(minutes=30))
        self.assertEqual(1, len(self.jf.timers))
        self.assertEqual(["booked"], [b.state for b in self.rows()])

    def test_a_timer_that_misses_the_end_doesnt_count(self):
        self.by_hand("jf6", at(22), at(23, 30))
        self.scan(items=self.both)
        self.assertEqual(2, len(self.jf.timers))

    def test_another_programme_that_runs_into_the_game_doesnt_count(self):
        self.by_hand("jf6", at(21), at(23) + timedelta(minutes=180), ProgramId="film")
        self.scan(items=self.both)
        self.assertEqual(2, len(self.jf.timers))


if __name__ == "__main__":
    unittest.main()
