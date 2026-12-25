"""The limit never deletes what is being recorded, also when what is kept
already fills it. While it records, Jellyfin's DateCreated is the server's
local time stamped as UTC (#931): west of UTC that is hours before the timer
began, so neither the booking nor the timer was matched."""
import unittest
from datetime import timedelta

import test_recording_space as S
from test_recording_space import NOW


class RunningNow(S.Base):
    def one(self, offset_hours, timer_name="Live: NHL Hockey"):
        self.setUp()
        fav = self.jf.add(1, "Kept", self.days_ago(5), gb=20)
        self.jf.fav = {"u1": {fav}}
        began = NOW - timedelta(hours=1)
        run = self.jf.add(2, "Live: NHL Hockey", began + timedelta(hours=offset_hours), gb=3)
        iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        self.jf.timers = [{"Id": "t1", "Name": timer_name, "Status": "InProgress", "PrePaddingSeconds": 900,
                           "PostPaddingSeconds": 5400, "StartDate": iso(began + timedelta(minutes=15)),
                           "EndDate": iso(NOW + timedelta(hours=2))}]
        self.limit(10)
        self.run_pass()
        return run in self.jf.deleted

    def test_a_server_in_utc(self):
        self.assertFalse(self.one(0))

    def test_a_server_west_of_utc(self):
        self.assertFalse(self.one(-5))

    def test_the_guide_renamed_it_meanwhile(self):
        self.assertFalse(self.one(0, "Live: NHL Hockey: Leafs at Habs"))

    def test_control_an_older_one_of_the_same_name_can_still_go(self):
        self.setUp()
        old = self.jf.add(1, "Live: NHL Hockey", self.days_ago(3), gb=20)
        iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        self.jf.timers = [{"Id": "t1", "Name": "Live: NHL Hockey", "Status": "InProgress", "PrePaddingSeconds": 900,
                           "PostPaddingSeconds": 5400, "StartDate": iso(NOW), "EndDate": iso(NOW + timedelta(hours=2))}]
        self.limit(10)
        self.run_pass()
        self.assertIn(old, self.jf.deleted)


if __name__ == "__main__":
    unittest.main()
