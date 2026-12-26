"""A guide that shortens a game's slot after it was booked doesn't cut the
recording. Jellyfin moves a timer's end with the guide and keeps its padding:
seen 24 Oct, two basketball games' 2.5 h slots became 30 and 60 minutes on the
day of the game, and both recordings stopped in the last quarter.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import timedelta

import requests

import test_recording_rules as T
from services.recording_rules import book as B

NOW, at = T.NOW, T.at
m = lambda n: timedelta(minutes=n)  # noqa: E731


class Jellyfin(T.FakeJellyfin):
    """+ its timer edit (the paddings only, and only before it starts; 204
    either way) and its guide refresh (the end follows, the padding stays)."""
    down = False

    def post(self, path, body=None, **p):
        if path == "/LiveTv/Timers":
            return super().post(path, body, **p)
        if self.down:
            raise requests.ConnectionError("down")
        self.writes.append(("EDIT", body["PostPaddingSeconds"]))
        for t in self.timers:
            if path == f"/LiveTv/Timers/{t['Id']}" and t["Status"] == "New":
                t["PostPaddingSeconds"] = body["PostPaddingSeconds"]

    def guide(self, stop):
        for x in self.programmes + self.timers:
            x["EndDate"] = B._iso(stop)


class KeepsItsEnd(T.Booking):
    def setUp(self):
        super().setUp()
        self.jf = Jellyfin(self.jf.programmes)
        self.scan()
        self.booked_end = self.padded_end()

    def shorten(self, minutes):
        self.game.stop = self.game.start + m(minutes)
        self.jf.guide(self.game.stop)

    def padded_end(self):
        [t] = self.jf.timers
        return B._parse(t["EndDate"]) + timedelta(seconds=t["PostPaddingSeconds"])

    def edits(self):
        return [w[1] for w in self.jf.writes if w[0] == "EDIT"]

    def test_a_shorter_slot_keeps_the_booked_end(self):
        self.shorten(100)
        self.scan(NOW + m(30))
        self.assertEqual(self.booked_end, self.padded_end())
        self.shorten(95)                # and again, a little shorter
        self.scan(NOW + m(60))
        self.assertEqual(self.booked_end, self.padded_end())

    def test_nothing_is_written_when_nothing_changed(self):
        self.scan(NOW + m(30))
        self.shorten(149)               # a minute off is the same end
        self.scan(NOW + m(60))
        self.assertEqual([], self.edits())

    def test_one_edit_not_one_per_scan(self):
        self.shorten(100)
        for i in range(1, 5):
            self.scan(NOW + m(30 * i))
        self.assertEqual([3600 + 50 * 60], self.edits())

    def test_the_slot_back_at_its_length_gives_the_padding_back(self):
        self.shorten(100)
        self.scan(NOW + m(30))
        self.shorten(150)
        self.scan(NOW + m(60))
        self.assertEqual(self.booked_end, self.padded_end())
        self.assertEqual([3600 + 50 * 60, 3600], self.edits())

    def test_a_longer_slot_ends_later_as_before(self):
        self.shorten(180)
        self.scan(NOW + m(30))
        self.assertEqual(self.booked_end + m(30), self.padded_end())
        self.assertEqual([], self.edits())

    def test_a_padding_someone_set_is_theirs(self):
        self.jf.timers[0]["PostPaddingSeconds"] = 600
        self.shorten(100)
        self.scan(NOW + m(30))
        self.assertEqual([], self.edits())

    def test_a_recording_that_runs_is_left_alone(self):
        self.shorten(100)
        self.jf.timers[0]["Status"] = "InProgress"
        self.scan(self.game.start + m(10))
        self.assertEqual([], self.edits())

    def test_jellyfin_not_answering_is_tried_again(self):
        self.shorten(100)
        self.jf.down = True
        self.scan(NOW + m(30))
        self.jf.down = False
        self.scan(NOW + m(60))
        self.assertEqual(self.booked_end, self.padded_end())
        self.shorten(60)                # and a second change that fails once
        self.jf.down = True
        self.scan(NOW + m(90))
        self.jf.down = False
        self.scan(NOW + m(120))
        self.assertEqual(self.booked_end, self.padded_end())


# the inherited tests run in their own file
for _name in [n for n in dir(T.Booking) if n.startswith("test_")]:
    setattr(KeepsItsEnd, _name, None)


if __name__ == "__main__":
    unittest.main()
