"""A provider with "Streams at once" = 1 and two rules that want two games
at once (#1074): the higher priority records, whichever the guide listed first."""
import unittest
from unittest import mock

import test_recording_rules as T
from test_recording_rules import B, airing, at, guide

LEAFS = ("Live: NHL Hockey", "From Scotiabank Arena in Toronto.")
RAPTORS = ("Live: NBA Basketball", "The Raptors visit the Celtics at TD Garden.")


def setUpModule():
    T.setUpModule()


class OneConnection(unittest.TestCase):
    rows = T.Booking.rows

    def setUp(self):
        from models.database import RecordingRule
        T.Booking.setUp(self)
        ids = {"c5": "jf5", "c2": "jf2"}
        for p in (mock.patch.object(B, "channel_ids", lambda db, entries=None: (ids, {v: k for k, v in ids.items()})),
                  mock.patch("routers.livetv.provider_stream_limit", lambda db, p: 1)):
            p.start()
            self.addCleanup(p.stop)
        self.rule.priority = 10
        self.raptors = RecordingRule(name="Raptors", kind="team", league="nba", team="tor", mode="record",
                                     active=True, skip_replays=True, pregame_next=True, pre_padding_minutes=5,
                                     post_padding_minutes=45)
        self.db.add(self.raptors)
        self.db.commit()

    def scan(self, now, *items):
        self.jf.programmes = [{"Id": f"p{a.pool_key}", "ChannelId": a.pool_key.replace("c", "jf"), "Name": a.title,
                               "StartDate": B._iso(a.start), "EndDate": B._iso(a.stop)} for a in items]
        B.scan(self.db, jf=self.jf, now=now, airings=guide(*items))
        return sorted(t["StartDate"][8:16] for t in self.jf.timers)

    def booking(self, rule_id):
        from models.database import RecordingBooking
        return self.db.query(RecordingBooking).filter(RecordingBooking.rule_id == rule_id).one()

    def test_a_better_rule_game_that_appears_later_takes_the_connection(self):
        raptors = airing("c2", "TSN", at(22, 30), 150, *RAPTORS)
        self.assertEqual(["24T22:30"], self.scan(at(10), raptors))
        self.assertEqual(["24T23:00"], self.scan(at(11), raptors, airing("c5", "Sportsnet", at(23), 150, *LEAFS)))
        row = self.booking(self.raptors.id)
        self.assertEqual("waiting", row.state)
        self.assertIsNone(row.jellyfin_timer_id)
        self.assertIn("in use", row.reason)
        # and it stays that way on the next scan
        self.assertEqual(["24T23:00"], self.scan(at(12), raptors, airing("c5", "Sportsnet", at(23), 150, *LEAFS)))

    def test_it_is_booked_again_when_the_better_game_leaves(self):
        raptors = airing("c2", "TSN", at(22, 30), 150, *RAPTORS)
        self.scan(at(10), raptors)
        self.scan(at(11), raptors, airing("c5", "Sportsnet", at(23), 150, *LEAFS))
        self.jf.timers.clear()      # the Leafs game is called off: its listing and timer go
        self.assertEqual(["24T22:30"], self.scan(at(12), raptors))
        self.assertEqual("booked", self.booking(self.raptors.id).state)

    def test_an_equal_rule_keeps_the_game_it_booked(self):
        self.rule.priority = 0
        self.db.commit()
        raptors = airing("c2", "TSN", at(23), 150, *RAPTORS)
        self.assertEqual(["24T23:00"], self.scan(at(10), raptors))
        # an earlier game of an equally good rule doesn't bump it: as before
        self.assertIn("24T23:00", self.scan(at(11), raptors, airing("c5", "Sportsnet", at(22, 30), 150, *LEAFS)))

    def test_a_recording_that_has_started_is_never_stopped(self):
        raptors = airing("c2", "TSN", at(22, 30), 150, *RAPTORS)
        self.scan(at(10), raptors)
        self.assertIn("24T22:30", self.scan(at(22, 40), raptors, airing("c5", "Sportsnet", at(23), 150, *LEAFS)))

    def leafs(self):
        return airing("c5", "Sportsnet", at(23), 150, *LEAFS)

    def skip_leafs(self, now):
        self.assertTrue(B.cancel(self.db, self.jf, self.booking(self.rule.id), "person", "Skipped", now,
                                 state="skipped"))
        self.db.commit()

    def test_skipping_the_better_game_gives_the_connection_back(self):
        raptors = airing("c2", "TSN", at(22, 30), 150, *RAPTORS)
        self.scan(at(10), raptors)
        self.assertEqual(["24T23:00"], self.scan(at(11), raptors, self.leafs()))
        self.skip_leafs(at(11, 5))
        self.assertEqual(["24T22:30"], self.scan(at(12), raptors, self.leafs()))
        self.assertEqual("skipped", self.booking(self.rule.id).state)

    def test_a_skipped_game_takes_no_connection_from_a_game_listed_later(self):
        self.scan(at(10), self.leafs())
        self.skip_leafs(at(10, 5))
        self.assertEqual(["24T22:30"], self.scan(at(11), airing("c2", "TSN", at(22, 30), 150, *RAPTORS), self.leafs()))

    def test_a_game_gives_way_only_once_the_better_one_is_set(self):
        raptors = airing("c2", "TSN", at(22, 30), 150, *RAPTORS)
        self.scan(at(10), raptors)
        # the Leafs game isn't in Jellyfin's guide yet
        B.scan(self.db, jf=self.jf, now=at(11), airings=guide(raptors, self.leafs()))
        self.assertEqual(["24T22:30"], [t["StartDate"][8:16] for t in self.jf.timers])
        self.assertEqual("booked", self.booking(self.raptors.id).state)
        self.assertEqual("waiting", self.booking(self.rule.id).state)
        # now it is: one scan sets it and cancels the other
        self.assertEqual(["24T23:00"], self.scan(at(12), raptors, self.leafs()))
        self.assertEqual("waiting", self.booking(self.raptors.id).state)

    def test_control_both_known_at_once(self):
        self.assertEqual(["24T23:00"], self.scan(at(10), airing("c2", "TSN", at(22, 30), 150, *RAPTORS),
                                                 airing("c5", "Sportsnet", at(23), 150, *LEAFS)))


if __name__ == "__main__":
    unittest.main()
