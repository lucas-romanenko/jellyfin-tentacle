"""An upgrade's first start cut short (a kill, a power cut, "docker restart"
because it seemed slow) or held up by another program's lock is finished by
the next start: the new tables have all their indexes, the unique ones too,
and rows that were there before have a new column's default.

SQLAlchemy's create_all() makes a table and then its indexes one at a time,
and skips a table that is there: an index not made yet was never made.
ALTER TABLE ADD COLUMN and the UPDATE that fills it were two commits.

The real start-up (create_tables) runs in a child process, because
models.database binds its engine to DATA_DIR at import.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import unittest

from tmp_dirs import temp_dir

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = """
    import logging; logging.disable(logging.CRITICAL)
    import os, signal, sqlite3, sys
    die_before = sys.argv[1]
    real = sqlite3.connect
    def watch(statement):
        if die_before and die_before in " ".join(statement.split()):
            os.kill(os.getpid(), signal.SIGKILL)
    def connect(*a, **k):
        c = real(*a, **k); c.set_trace_callback(watch); return c
    sqlite3.connect = sqlite3.dbapi2.connect = connect
    import models.database as mdb
    mdb.create_tables()
"""


class Interrupted(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir(self)
        self.path = os.path.join(self.dir, "tentacle.db")

    def start(self, die_before=""):
        return subprocess.run([sys.executable, "-c", textwrap.dedent(CHILD), die_before], cwd=APP, timeout=120,
                              env={**os.environ, "DATA_DIR": self.dir}, capture_output=True, text=True).returncode

    def sql(self, q, *a):
        c = sqlite3.connect(self.path)
        try:
            rows = c.execute(q, a).fetchall()
            c.commit()
            return rows
        finally:
            c.close()

    def indexes(self):
        return {r[0] for r in self.sql("SELECT name FROM sqlite_master WHERE type = 'index'")}

    def test_a_start_nobody_cut_has_every_index(self):
        self.assertEqual(self.start(), 0)
        self.assertIn("ix_subtitle_jobs_jellyfin_item_id", self.indexes())

    def test_killed_between_a_table_and_its_index(self):
        self.assertEqual(self.start(), 0)
        whole = self.indexes()
        for t in ("subtitle_jobs", "media_segments", "download_history"):
            self.sql(f"DROP TABLE {t}")          # as v1.43.0 left it
        self.assertEqual(self.start("CREATE UNIQUE INDEX ix_subtitle_jobs_jellyfin_item_id"), -9)
        self.assertEqual(self.start(), 0)
        self.assertEqual(whole - self.indexes(), set())
        self.sql("INSERT INTO subtitle_jobs (jellyfin_item_id, state, priority) VALUES ('a', 'queued', 1)")
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql("INSERT INTO subtitle_jobs (jellyfin_item_id, state, priority) VALUES ('a', 'queued', 1)")

    def test_doubles_in_the_way_of_a_unique_index_dont_stop_the_start(self):
        self.assertEqual(self.start(), 0)
        self.sql("DROP INDEX ix_subtitle_jobs_jellyfin_item_id")
        self.sql("DROP INDEX ix_media_segments_jellyfin_item_id")
        for _ in range(2):
            self.sql("INSERT INTO subtitle_jobs (jellyfin_item_id, state, priority) VALUES ('a', 'queued', 1)")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.sql("SELECT count(*) FROM subtitle_jobs"), [(2,)])
        self.assertIn("ix_media_segments_jellyfin_item_id", self.indexes())     # the others are still made

    def older(self):
        """A database without two columns, with a person in it."""
        self.assertEqual(self.start(), 0)
        self.sql("INSERT INTO tentacle_users (jellyfin_user_id, display_name) VALUES ('a', 'Ann')")
        self.sql("ALTER TABLE tentacle_users DROP COLUMN show_others_downloads")
        self.sql("ALTER TABLE tentacle_users DROP COLUMN welcomed_at")

    def test_killed_between_a_new_column_and_its_default(self):
        for die in ("UPDATE tentacle_users SET show_others_downloads", "UPDATE tentacle_users SET welcomed_at"):
            with self.subTest(die):
                if os.path.exists(self.path):
                    os.remove(self.path)
                self.older()
                self.assertEqual(self.start(die), -9)
                self.assertEqual(self.start(), 0)
                others, welcomed = self.sql("SELECT show_others_downloads, welcomed_at FROM tentacle_users")[0]
                self.assertEqual(others, 1)            # None reads as "off"
                self.assertIsNotNone(welcomed)         # None shows the welcome to everyone already here


if __name__ == "__main__":
    unittest.main()
