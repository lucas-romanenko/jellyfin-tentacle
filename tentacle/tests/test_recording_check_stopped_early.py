"""A recording whose file stopped long before its end (#1268).

Rob, 2 Jan 2027 (v1.45.0): a 4 h 15 min booking (padding included) of a
World Juniors game; the file stopped growing after 14 minutes (#1266 was
why). Jellyfin kept its timer running to the padded end, so the booking
became "Recorded" and the clock check "ok" (duration 874.5 s for a wall of
847.5 s: right for a 14 minute file). Nobody was told, and the game counted
as recorded, so its replay wasn't booked.

Now, once each of a booking's files is checked, the last one's end is held
against the programme's stop (not the padded one: a channel that goes dark
after the game isn't a fault). A recording split in two is two files with
the same start; together they can be whole.

Run from the tentacle/ directory:  python tests/hermetic.py test_recording_check_stopped_early
"""
import unittest
from datetime import datetime, timedelta

from services import recording_check as RC
from services.recording_rules import book as B
from test_recording_check import Base

START = datetime(2026, 12, 29, 1, 30)             # the programme (UTC), 2 h 30 min
STOP = START + timedelta(hours=2, minutes=30)
PADDED_END = STOP + timedelta(seconds=5400)
NOW = PADDED_END + timedelta(minutes=30)
TITLE = "World Junior Championship"
A, B2 = "a" * 32, "b" * 32


class StoppedEarly(Base):
    def setUp(self):
        super().setUp()
        from models.database import RecordingRule
        self.rule = RecordingRule(name="Juniors", kind="keywords", mode="record")
        self.db.add(self.rule)
        self.db.commit()

    def book(self, reason=B.RECORDED_REASON, start=START, stop=STOP):
        from models.database import RecordingBooking
        b = RecordingBooking(rule_id=self.rule.id, pool_key="tsn1", channel_name="TSN 1", start=start, stop=stop,
                             title=TITLE, state="ended", reason=reason, why="", pre_padding_seconds=900,
                             post_padding_seconds=5400)
        self.db.add(b)
        self.db.commit()
        return b

    def file(self, iid, wall, state="ok", closed=PADDED_END):
        # Jellyfin resets DateCreated as the timer ends (#900): the padded end, not when the file stopped
        self.jf.add(iid, TITLE, closed, minutes=int(wall // 60))
        self.jf.answers[iid] = (200, {"state": state, "duration": wall + 27, "wall": wall})

    def reason(self, b):
        self.db.refresh(b)
        return b.reason

    def stopped(self):
        return [m for e, m in self.activity() if e == "livetv_recording_stopped_early"]

    def test_a_file_that_stopped_after_14_minutes_is_not_recorded(self):
        b = self.book()
        self.file(A, 847.5)
        out = self.run_pass(now=NOW)
        self.assertEqual("ok", self.row(A).state)              # its clock is fine: the check stays what it was
        self.assertEqual("Stopped after 14 min of 2 h 30 min", self.reason(b))
        self.assertEqual(1, out["stopped_early"])
        msg, = self.stopped()
        self.assertIn(f"“{TITLE}” on TSN 1", msg)
        self.assertIn("14 min of 2 h 30 min", msg)

    def test_a_live_title_is_known_by_its_file_name(self):
        # Seen live, 31 Dec 2026: no colon in a file name, so Jellyfin's item for "Live: X" is "Live  X"
        b = self.book()
        b.title = "Live: 2027 IIHF World Junior Championship"
        self.db.commit()
        self.jf.add(A, "Live  2027 IIHF World Junior Championship", PADDED_END, minutes=14)
        self.jf.answers[A] = (200, {"state": "ok", "duration": 874.5, "wall": 847.5})
        self.run_pass(now=NOW)
        self.assertEqual("Stopped after 14 min of 2 h 30 min", self.reason(b))

    def test_it_no_longer_counts_as_recorded_so_its_replay_is_booked(self):
        b = self.book()
        self.file(A, 847.5)
        self.run_pass(now=NOW)
        self.db.refresh(b)
        self.assertFalse(B.surely_recorded(b))
        (r,), = B.recorded(self.db, [B.rule_of(self.rule, [], [])], NOW).values()
        self.assertFalse(r.ok)

    def test_a_whole_recording_stays_recorded(self):
        b = self.book()
        self.file(A, 2.5 * 3600 + 900 + 5400)
        self.run_pass(now=NOW)
        self.assertEqual(B.RECORDED_REASON, self.reason(b))
        self.assertEqual([], self.stopped())

    def test_a_channel_that_went_dark_after_the_programme_is_not_a_fault(self):
        # Rob's second case: stopped 59 min before the padded end, after the programme
        b = self.book()
        self.file(A, (PADDED_END - START).total_seconds() - 59 * 60)
        self.run_pass(now=NOW)
        self.assertEqual(B.RECORDED_REASON, self.reason(b))

    def test_a_few_minutes_short_of_the_stop_is_left_alone(self):
        b = self.book()
        self.file(A, (STOP - START).total_seconds() - 5 * 60)
        self.run_pass(now=NOW)
        self.assertEqual(B.RECORDED_REASON, self.reason(b))

    def test_two_parts_the_second_reaching_the_end_are_recorded(self):
        b = self.book()
        self.file(A, 847.5, closed=START + timedelta(minutes=14))
        self.file(B2, (PADDED_END - START).total_seconds())
        self.run_pass(now=NOW)
        self.assertEqual({"ok"}, {self.row(A).state, self.row(B2).state})
        self.assertEqual(B.RECORDED_REASON, self.reason(b))
        self.assertEqual([], self.stopped())

    def test_two_parts_both_short_stopped_early(self):
        b = self.book()
        self.file(A, 847.5, closed=START + timedelta(minutes=14))
        self.file(B2, 3600)
        self.run_pass(now=NOW)
        self.assertEqual("Stopped after 1 h 00 min of 2 h 30 min", self.reason(b))
        msg, = self.stopped()
        self.assertIn("(2 parts)", msg)

    def test_not_judged_while_a_part_is_unchecked(self):
        b = self.book()
        self.file(A, 847.5, closed=START + timedelta(minutes=14))
        self.file(B2, (PADDED_END - START).total_seconds())
        self.run_pass(now=NOW, limit=1)                       # only the newer part this pass
        self.run_pass(now=NOW + timedelta(minutes=15), limit=1)
        self.assertEqual(B.RECORDED_REASON, self.reason(b))
        self.assertEqual([], self.stopped())

    def test_a_recording_stopped_by_hand_keeps_its_reason(self):
        b = self.book(reason=B.STOPPED_EARLY)
        self.file(A, 847.5)
        self.run_pass(now=NOW)
        self.assertEqual(B.STOPPED_EARLY, self.reason(b))
        self.assertEqual([], self.stopped())

    def test_no_window_to_go_by_says_nothing(self):
        b = self.book()
        self.file(A, 847.5, state="no_window")
        self.run_pass(now=NOW)
        self.assertEqual(B.RECORDED_REASON, self.reason(b))

    def test_told_once(self):
        b = self.book()
        self.file(A, 847.5)
        self.run_pass(now=NOW)
        self.run_pass(now=NOW + timedelta(hours=7))
        self.assertEqual(1, len(self.stopped()))
        self.assertTrue(self.reason(b).startswith("Stopped after"))


if __name__ == "__main__":
    unittest.main()
