"""A download Jellyfin lists only after the webhook gave up still gets its tags
and playlists, without waiting for the nightly sync.

The webhook looks for a new download in Jellyfin for 2.5 minutes. On a large
library Jellyfin's scan takes much longer (live: 25 to 33 minutes, 21,000
films), and 8 of 10 films imported over two days were logged "Skipping
playlist update (not in Jellyfin yet)" and reached "Downloaded Movies" with the
nightly sync, all at once. When the film was VOD too, the last look took the
.strm's item for the download and tagged that one "Downloaded Movies".

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_late_imports.py"
"""
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import test_radarr_upgrade_replaced_item as base
from test_radarr_upgrade_replaced_item import NEW, OLD, TMDB, VOD, FakeJellyfin
from tmp_dirs import temp_dir

import models.database as mdb  # noqa: E402
import routers.sonarr as sonarr  # noqa: E402
import services.jellyfin as jfmod  # noqa: E402
from services import late_imports  # noqa: E402

OTHER = dict(NEW, Id="other", Name="Else", Path="/media/movies/Else (1999)/Else.mkv",
             ProductionYear=1999, ProviderIds={"Tmdb": "5"})


def no_thread(test):
    """Titles are queued, but the test does the looking."""
    late_imports.reset()
    test.addCleanup(late_imports.reset)
    p = mock.patch.object(late_imports, "_worker", object())
    p.start()
    test.addCleanup(p.stop)


class RadarrDownload(base._Pass):

    def setUp(self):
        super().setUp()
        no_thread(self)
        self.owned = []

        def set_owned(jf, item_id, desired, owned, add_only=False):
            self.owned.append((item_id, list(desired), add_only))
            return "written"
        p = mock.patch.object(FakeJellyfin, "set_item_owned_tags", set_owned, create=True)
        p.start()
        self.addCleanup(p.stop)

    def look(self, *listing):
        FakeJellyfin.listings, FakeJellyfin._listed = [list(listing)], 0
        return late_imports.look_once()

    def test_film_listed_after_the_webhook_gave_up_is_finished(self):
        FakeJellyfin.listings = [[OTHER]]
        self.download(upgrade=False)
        self.assertEqual([], self.playlist_adds)
        self.assertEqual(0, self.look(OTHER), "still scanning: keep waiting")
        self.assertEqual(1, self.look(OTHER, NEW))
        self.assertEqual(["new"], self.playlist_adds)
        self.assertEqual([("new", ["Downloaded Movies"], True)], self.owned)
        self.assertEqual("new", self.row())
        self.assertEqual(0, self.look(OTHER, NEW), "done once")
        self.assertEqual(["new"], self.playlist_adds)

    def test_the_stream_of_the_same_film_is_not_the_download(self):
        FakeJellyfin.listings = [[VOD]]
        self.download(upgrade=False)
        self.assertEqual([], self.playlist_adds)
        self.assertNotIn(("tags", "vod"), FakeJellyfin.writes)
        self.assertEqual(0, self.look(VOD))
        self.assertEqual(1, self.look(VOD, NEW))
        self.assertEqual(["new"], self.playlist_adds)

    def test_found_at_once_nothing_waits(self):
        FakeJellyfin.listings = [[NEW]]
        self.download(upgrade=False)
        self.assertEqual({}, late_imports._waiting)

    def test_deleted_while_it_waited_is_dropped(self):
        FakeJellyfin.listings = [[OTHER]]
        self.download(upgrade=False)
        db = self.Session()
        db.query(mdb.Movie).delete()
        db.commit()
        db.close()
        self.assertEqual(1, self.look(NEW))
        self.assertEqual([], self.playlist_adds)
        self.assertEqual({}, late_imports._waiting)

    def test_a_refused_write_is_tried_again(self):
        FakeJellyfin.listings = [[OTHER]]
        self.download(upgrade=False)
        with mock.patch.object(FakeJellyfin, "set_item_owned_tags", lambda *a, **k: "post_failed", create=True):
            self.assertEqual(0, self.look(NEW))
        self.assertEqual([], self.playlist_adds)
        self.assertEqual(1, self.look(NEW))
        self.assertEqual(["new"], self.playlist_adds)


class SonarrDownload(unittest.TestCase):

    def test_new_show_listed_later_is_finished(self):
        no_thread(self)
        engine = create_engine(f"sqlite:///{Path(temp_dir(self))}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        Session = sessionmaker(bind=engine)
        db = Session()
        self.addCleanup(db.close)
        for k, v in (("jellyfin_url", "http://jf"), ("jellyfin_api_key", "k"), ("jellyfin_user_id", "u")):
            mdb.set_setting(db, k, v)
        db.add(mdb.Series(tmdb_id=7, title="Show", year="2020", source="sonarr", tags=["Downloaded TV"],
                          sonarr_path="/data/tv/Show (2020)", downloaded_at=datetime(2026, 12, 21)))
        db.commit()
        vod = {"Id": "vod", "Name": "Show", "Path": "/media/vod/shows/Show", "ProviderIds": {"Tmdb": "7"}}
        real = dict(vod, Id="real", Path="/media/tv/Show (2020)")
        listing, adds = [], []

        class Jellyfin(jfmod.JellyfinService):
            def __init__(self, *a, **k):
                self.user_id = "u"

            def _fetch_all_items(self, media_type="Movie", **kw):
                return list(listing)

            def set_item_owned_tags(self, *a, **k):
                return "written"

            def get_item_by_id(self, item_id):
                return dict(real, Id=item_id)

            def scan_library_without_cancelling(self):
                return True

        with mock.patch("models.database.SessionLocal", Session), \
                mock.patch("services.jellyfin.JellyfinService", Jellyfin), \
                mock.patch("services.smartlists._notify_jellyfin_plugin", lambda db: None), \
                mock.patch("services.smartlists.add_item_to_matching_playlists",
                           lambda db, item_id, *a, **k: adds.append(item_id) or {"added_to": 1}), \
                mock.patch.object(sonarr, "emit_library_event", lambda *a, **k: None), \
                mock.patch("time.sleep", lambda s: None):
            self.assertFalse(sonarr._after_scan(db, 7, "Show", "Download"))
            self.assertEqual(0, late_imports.look_once())
            listing[:] = [vod, real]
            self.assertEqual(1, late_imports.look_once())
        self.assertEqual(["real"], adds, "the download folder's item, not the VOD one")


class TheWorker(unittest.TestCase):

    def setUp(self):
        late_imports.reset()
        self.addCleanup(late_imports.reset)

    def run_worker(self, look, **limits):
        with mock.patch.multiple(late_imports, LOOK_EVERY_SECONDS=0.01, look_once=look, **limits):
            late_imports.wait_for("movie", 1, "Film")
            for t in threading.enumerate():
                if t.name == "late-imports":
                    t.join(5)
                    self.assertFalse(t.is_alive())
        self.assertIsNone(late_imports._worker)

    def test_an_error_does_not_end_the_looking(self):
        calls = []

        def look():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("Jellyfin is busy")
            late_imports.reset()
        self.run_worker(look)
        self.assertEqual(3, len(calls))

    def test_gives_up_after_the_limit(self):
        self.run_worker(lambda: 0, LOOK_MAX_SECONDS=0.05)
        self.assertEqual({}, late_imports._waiting)


if __name__ == "__main__":
    unittest.main()
