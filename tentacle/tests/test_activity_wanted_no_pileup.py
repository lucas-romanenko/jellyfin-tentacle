"""A slow Radarr/Sonarr read must not make /api/activity polls hold the
database pool until every route fails (#1020).

Run from the tentacle/ directory:  python -m unittest discover -s tests

Seen on a live install during an upstream DNS outage: one request refreshed
the wanted lists under _wanted_lock while every other poll waited on that lock,
each holding the pooled connection its sign-in check had already taken. At 1-2
polls a second the 30-connection pool ran out and every route (sign-in included)
failed with "QueuePool limit ... reached" for minutes. A poll now waits a short
while for the read in flight, then answers with the lists it last had.
"""
import os
import threading
import time
import unittest
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import routers.activity as activity
from tmp_dirs import temp_dir


class WantedReadDoesNotHoldThePool(unittest.TestCase):
    def setUp(self):
        activity._unreleased_cache.update(data=None, ts=0, gen=0)
        activity._unreleased_cache.pop("last", None)
        self.addCleanup(activity._unreleased_cache.update, data=None, ts=0, gen=0)
        self.addCleanup(activity._unreleased_cache.pop, "last", None)
        path = os.path.join(temp_dir(self), "t.db")
        # Two connections, as the live pool's 30 are two at a time here.
        engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False},
                               pool_size=1, max_overflow=1, pool_timeout=1)
        self.addCleanup(engine.dispose)
        self.Session = sessionmaker(bind=engine)
        self.delay = 3.0

        def fetch(db):
            time.sleep(self.delay)          # Radarr/Sonarr answering slowly
            return {"unreleased": [], "searching": [{"n": 1}]}
        p = mock.patch.object(activity, "_fetch_wanted", side_effect=fetch)
        p.start()
        self.addCleanup(p.stop)
        w = mock.patch.object(activity, "_WANTED_WAIT", 0.3, create=True)
        w.start()
        self.addCleanup(w.stop)

    def _slow_read_in_flight(self):
        """Another request's slow read, holding the lock; joined before the
        next test so the lock is free again."""
        t = threading.Thread(target=self._poll, args=([],))
        t.start()
        self.addCleanup(t.join)
        time.sleep(0.1)

    def _poll(self, out):
        """What one /api/activity request does with the pool: sign-in reads
        the database first (its session keeps the connection), then the lists."""
        db = self.Session()
        try:
            db.execute(text("select 1"))
            out.append(activity._get_wanted(db))
        finally:
            db.close()

    def test_polls_waiting_for_a_slow_read_leave_a_connection_for_other_routes(self):
        out = []
        first = threading.Thread(target=self._poll, args=(out,))
        first.start()
        time.sleep(0.1)
        second = threading.Thread(target=self._poll, args=(out,))
        second.start()
        time.sleep(0.1)
        # Any other route (here: a sign-in check) needs a connection now.
        db = self.Session()
        try:
            started = time.monotonic()
            db.execute(text("select 1"))     # timed out while both polls held theirs
            waited = time.monotonic() - started
        finally:
            db.close()
            first.join()
            second.join()
        self.assertLess(waited, 1.0)
        self.assertEqual(2, len(out))

    def test_a_poll_that_stops_waiting_gets_the_lists_it_last_had(self):
        self.delay = 0
        out = []
        self._poll(out)                       # lists read once
        activity.invalidate_wanted_cache()    # e.g. a search started
        self.delay = 3.0
        self._slow_read_in_flight()
        started = time.monotonic()
        self._poll(out)
        self.assertLess(time.monotonic() - started, 1.0, "it didn't wait for the slow read")
        self.assertEqual([{"n": 1}], out[-1]["searching"])

    def test_with_nothing_read_yet_a_poll_that_stops_waiting_gets_empty_lists(self):
        self._slow_read_in_flight()
        out = []
        self._poll(out)
        self.assertEqual({"unreleased": [], "searching": []}, out[-1])


if __name__ == "__main__":
    unittest.main()
