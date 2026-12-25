"""What a rule keeps ("Keep forever", "Keep the last N") stays kept once the
recording is finished. Jellyfin resets a finished recording's DateCreated to
its last write, the end of its padded window: one second past it, the booking
wasn't found, the recording had no rule, and the limit deleted it."""
import unittest
from datetime import timedelta

from models.database import RecordingBooking, RecordingRule
from services import recording_space as RS
import test_recording_space as S


class KeptAfterItsEnd(S.Base):
    def recorded(self, seconds_late, name="Live: NHL Hockey"):
        rule = RecordingRule(name="Leafs", kind="team", league="nhl", team="tor", mode="record", keep_forever=True)
        self.db.add(rule)
        self.db.flush()
        start = self.days_ago(9)
        stop = start + timedelta(minutes=150)
        self.db.add(RecordingBooking(rule_id=rule.id, pool_key="c5", start=start, stop=stop, title="Live: NHL Hockey",
                                     state="ended", pre_padding_seconds=900, post_padding_seconds=5400))
        self.db.commit()
        iid = self.jf.add(90, name, stop + timedelta(minutes=90, seconds=seconds_late), gb=9)
        self.five()
        self.limit(6)
        return iid

    def test_a_file_closed_at_its_padded_end_give_or_take_seconds(self):
        for late in (-1, 0, 1, 40):
            with self.subTest(late=late):
                self.setUp()
                iid = self.recorded(late)
                self.run_pass()
                self.assertNotIn(iid, self.jf.deleted)

    def test_renamed_later_it_is_still_the_rules(self):
        iid = self.recorded(0)
        self.limit(None)
        self.run_pass()                                    # found, and remembered
        self.jf.items[iid]["Name"] = "Leafs beat the Habs"
        self.limit(6)
        self.run_pass()
        self.assertNotIn(iid, self.jf.deleted)

    def test_control_no_booking_no_keep(self):
        iid = self.recorded(3 * 3600)
        self.run_pass()
        self.assertIn(iid, self.jf.deleted)

    def test_a_rule_that_no_longer_keeps_lets_go(self):
        iid = self.recorded(0)
        self.limit(None)
        self.run_pass()
        self.db.query(RecordingRule).update({"keep_forever": False})
        self.db.commit()
        self.limit(6)
        self.run_pass()
        self.assertIn(iid, self.jf.deleted)


if __name__ == "__main__":
    unittest.main()
