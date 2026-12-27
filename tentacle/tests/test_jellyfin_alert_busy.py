"""A Jellyfin that is only busy is not "Jellyfin can't be reached".

The admin alert check (services/admin_alerts._seen_jellyfin, every 10 min) asked
Jellyfin once. During Jellyfin's nightly trickplay job one answer took longer than
30 s: the admins got "Nobody can watch anything until Jellyfin is back", the family
"Tentacle is having trouble right now", and "Fixed" at the next check, while it
recorded and played the whole time (21 times in 54 nights on one install). A read
timeout now counts from the second check in a row; a Jellyfin that refuses the
connection is still told at once.

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_jellyfin_alert_busy.py
"""
import unittest
from unittest import mock

import requests

SLOW = requests.ReadTimeout("Read timed out. (read timeout=30)")
REFUSED = requests.ConnectionError("Connection refused")


class JellyfinBusyOrDown(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        import models.database as mdb
        from tmp_dirs import temp_dir
        engine = create_engine(f"sqlite:///{Path(temp_dir(self))}/t.db")
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        from services import admin_alerts as A, livetv_tuners as T
        self.A = A
        self.jf = mock.Mock()
        for p in (mock.patch.object(A, "CHECKS", (A._seen_jellyfin,)),
                  mock.patch.object(A, "_jellyfin_timed_out", False, create=True),
                  mock.patch.object(T, "jellyfin_for", lambda db: self.jf)):
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(A, "_tell_admins")
        self.tell = p.start()
        self.addCleanup(p.stop)

    def _checks(self, *answers):
        """One check per answer (an exception, or None: it answered); the titles told."""
        for a in answers:
            self.jf.get.side_effect = a
            self.jf.get.return_value = {}
            self.A.check(self.db)
        return [c.args[1] for c in self.tell.call_args_list]

    def test_one_slow_answer_tells_nobody(self):
        self.assertEqual([], self._checks(None, SLOW, None))
        self.assertEqual([], self.A.family_messages(self.db))

    def test_slow_now_and_then_tells_nobody(self):
        self.assertEqual([], self._checks(SLOW, None, SLOW, None, SLOW, None))

    def test_two_slow_checks_in_a_row_are_told_once(self):
        self.assertEqual(["Jellyfin can't be reached"], self._checks(SLOW, SLOW, SLOW))

    def test_a_refused_connection_is_told_at_once(self):
        self.assertEqual(["Jellyfin can't be reached"], self._checks(REFUSED))

    def test_slow_then_refused_is_told(self):
        self.assertEqual(["Jellyfin can't be reached"], self._checks(SLOW, REFUSED))

    def test_a_host_that_takes_no_connection_is_told_at_once(self):
        self.assertEqual(["Jellyfin can't be reached"], self._checks(requests.ConnectTimeout("timed out")))

    def test_slow_while_down_doesnt_say_fixed(self):
        self.assertEqual(["Jellyfin can't be reached"], self._checks(REFUSED, SLOW, REFUSED))

    def test_back_again_is_told(self):
        self.assertEqual(["Jellyfin can't be reached", "Fixed: Jellyfin can't be reached"],
                         self._checks(REFUSED, SLOW, None))


if __name__ == "__main__":
    unittest.main()
