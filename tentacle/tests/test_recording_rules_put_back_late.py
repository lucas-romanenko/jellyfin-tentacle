"""A game put back in its last half hour: its timer went between two scans, the
booking read "Stopped before its end", and its new time was never booked."""
import unittest
from datetime import timedelta
from unittest import mock

import test_recording_rules as T
from test_recording_rules import B, NOW, airing, at, guide


def setUpModule():
    T.setUpModule()


class PutBackInItsLastHalfHour(unittest.TestCase):
    scan = T.Booking.scan
    rows = T.Booking.rows

    def setUp(self):
        T.Booking.setUp(self)
        from routers import livetv
        patch = mock.patch.object(livetv._stream_slots, "pull_starts", {})
        self.pulls = patch.start()
        self.addCleanup(patch.stop)
        self.scan(now=at(22, 40))
        self.assertEqual("booked", self.rows()[0].state)

    def moved(self, minutes):
        new = at(23) + timedelta(minutes=minutes)
        self.jf.timers.clear()                                   # the guide refresh dropped it
        self.jf.programmes = [{"Id": "p2", "ChannelId": "jf5", "Name": "NHL Hockey", "StartDate": B._iso(new),
                               "EndDate": B._iso(new + timedelta(minutes=150))}]
        return airing("c5", "Sportsnet Ontario", new, 150, "Live: NHL Hockey", "From Scotiabank Arena in Toronto.")

    def test_its_new_time_is_booked(self):
        for minutes in (30, 120):
            with self.subTest(minutes=minutes):
                game = self.moved(minutes)
                self.scan(now=at(22, 56), items=[game])          # the padded start has passed
                self.assertEqual([B._iso(game.start)[:19]], [t["StartDate"][:19] for t in self.jf.timers])
                self.assertEqual([("booked", game.start)], [(r.state, r.start) for r in self.rows()])
            self.setUp()

    def test_a_timer_gone_with_the_listing_where_it_was_is_still_stopped(self):
        self.pulls["channel:5"] = [at(22, 55)]                   # it opened,
        self.jf.timers.clear()                                   # and was cancelled as it began
        self.scan(now=at(22, 56))
        self.assertEqual(("ended", "Stopped before its end in Jellyfin"),
                         (self.rows()[0].state, self.rows()[0].reason))
        self.assertEqual([], self.jf.timers)

    def test_one_that_was_recording_is_not_booked_again(self):
        self.jf.timers[0]["Status"] = "InProgress"
        self.scan(now=at(22, 56))
        self.assertEqual("recording", self.rows()[0].state)
        self.scan(now=at(23, 10), items=[self.moved(30)])
        self.assertEqual([], self.jf.timers)

    def test_no_guide_for_it_hides_nothing(self):
        self.pulls["channel:5"] = [at(22, 55)]
        self.jf.timers.clear()
        self.scan(now=at(22, 56), items=[airing("c6", "TSN", at(23), 60, "News")])
        self.assertEqual("Stopped before its end in Jellyfin", self.rows()[0].reason)


class PostponedWithNoSchedule(unittest.TestCase):
    def test_the_moved_game_is_booked_in_the_same_scan(self):
        # the old booking no longer counts as the game its new date would repeat
        T.Booking.setUp(self)
        self.rule.league = "cfl"
        self.db.commit()

        def game(start):
            self.jf.programmes = [{"Id": f"p{start}", "ChannelId": "jf5", "Name": "CFL Football",
                                   "StartDate": B._iso(start), "EndDate": B._iso(start + timedelta(minutes=180))}]
            return airing("c5", "TSN", start, 180, "CFL Football", "Toronto Argonauts at Hamilton Tiger-Cats")
        B.scan(self.db, jf=self.jf, now=NOW, airings=guide(game(at(23))))
        self.jf.timers.clear()
        B.scan(self.db, jf=self.jf, now=at(20, 30), airings=guide(game(at(23, 0, 25))))
        self.assertEqual(["2026-10-25T23:00:00"], [t["StartDate"][:19] for t in self.jf.timers])


if __name__ == "__main__":
    unittest.main()
