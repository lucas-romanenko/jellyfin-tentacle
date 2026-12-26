"""Activity's "Recently downloaded" goes by when the download arrived.

It went by when the title first entered the library, and only for titles that
came from Radarr or Sonarr in the first place. A new episode of a show from
last week, or a film that was a stream first, left "Searching", was shown as
importing, and then was nowhere on the page.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_recently_downloaded_by_download.py"
"""
import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from routers import activity
from services import download_readiness
from tmp_dirs import temp_dir


def ago(**kw):
    return datetime.utcnow() - timedelta(**kw)


class RecentlyDownloaded(unittest.TestCase):

    def setUp(self):
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        download_readiness.reset()
        self.addCleanup(download_readiness.reset)

    def add(self, model, **kw):
        self.db.add(model(tmdb_id=7, title="Title", year="2020", jellyfin_item_id="j", **kw))
        self.db.commit()

    def listed(self):
        return [(r["media_type"], r["hours_remaining"]) for r in activity._get_recently_downloaded(self.db)]

    def test_a_new_episode_of_a_show_from_last_week(self):
        self.add(mdb.Series, source="sonarr", date_added=ago(days=7), downloaded_at=ago(hours=1),
                 last_downloaded_episode="S01E02 · Two")
        self.assertEqual([("series", 23)], self.listed())
        self.assertEqual("S01E02 · Two", activity._get_recently_downloaded(self.db)[0]["episode"])

    def test_a_title_that_was_a_stream_first(self):
        self.add(mdb.Movie, source="provider_1", date_added=ago(days=90), downloaded_at=ago(hours=1))
        self.add(mdb.Series, source="provider_1", date_added=ago(days=90), downloaded_at=ago(hours=2))
        self.assertEqual([("series", 22), ("movie", 23)], self.listed())

    def test_it_joins_when_it_is_ready_to_watch(self):
        self.add(mdb.Series, source="sonarr", date_added=ago(days=7), downloaded_at=ago(minutes=1))
        token = download_readiness.begin("series", 7, "Title", "S01E02", "sonarr")
        self.assertEqual([], self.listed())
        download_readiness.end(token, True)
        self.assertEqual([("series", 24)], self.listed())

    def test_control_streams_and_older_downloads_are_not_listed(self):
        self.add(mdb.Movie, source="provider_1", date_added=ago(hours=1))
        self.add(mdb.Series, source="sonarr", date_added=ago(days=7), downloaded_at=ago(hours=25))
        self.assertEqual([], self.listed())

    def test_control_a_new_download_as_before(self):
        self.add(mdb.Movie, source="radarr", date_added=ago(hours=1), downloaded_at=ago(hours=1))
        self.add(mdb.Series, source="sonarr", date_added=ago(hours=3))
        self.assertEqual([("series", 21), ("movie", 23)], self.listed())


if __name__ == "__main__":
    unittest.main()
