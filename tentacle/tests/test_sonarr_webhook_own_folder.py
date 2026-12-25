"""Sonarr's webhook tags Sonarr's folder of a show, not the VOD folder beside it.

Two folders of one show are two Jellyfin items with one TMDB id, and the
webhook took the first one listed: "Downloaded TV" went on the show of streams,
that one went into the Downloaded playlist, and the real one got nothing.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_sonarr_webhook_own_folder.py"
"""
import unittest
from datetime import datetime
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
import routers.sonarr as sonarr
import services.jellyfin as jfmod
from test_late_imports import no_thread
from tmp_dirs import temp_dir

VOD = {"Id": "vod", "Name": "Show", "Path": "/media/vod/shows/Show", "ProviderIds": {"Tmdb": "7"}, "Tags": []}
OWN = dict(VOD, Id="own", Path="/media/tv/Show (2020)")


class OwnFolder(unittest.TestCase):
    def webhook(self, *listing, path="/data/tv/Show (2020)"):
        no_thread(self)
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        Session = sessionmaker(bind=engine)
        db = Session()
        self.addCleanup(db.close)
        for k, v in (("jellyfin_url", "http://jf"), ("jellyfin_api_key", "k"), ("jellyfin_user_id", "u")):
            mdb.set_setting(db, k, v)
        db.add(mdb.Series(tmdb_id=7, title="Show", year="2020", source="sonarr", tags=["Downloaded TV"],
                          sonarr_path=path, downloaded_at=datetime(2026, 12, 21)))
        db.commit()
        tagged, adds = [], []

        class Jellyfin(jfmod.JellyfinService):
            def __init__(self, *a, **k):
                self.user_id = "u"

            def _fetch_all_items(self, media_type="Movie", **kw):
                return [dict(i) for i in listing]

            def get_item_by_id(self, item_id):
                return dict(next(i for i in listing if i["Id"] == item_id))

            def set_item_tags(self, item_id, tags):
                tagged.append((item_id, tags))
                return True

            def refresh_item_metadata(self, item_id):
                return False

        with mock.patch("models.database.SessionLocal", Session), \
                mock.patch("services.jellyfin.JellyfinService", Jellyfin), \
                mock.patch("services.smartlists._notify_jellyfin_plugin", lambda db: None), \
                mock.patch("services.smartlists.add_item_to_matching_playlists",
                           lambda db, item_id, *a, **k: adds.append(item_id) or {"added_to": 1}), \
                mock.patch.object(sonarr, "emit_library_event", lambda *a, **k: None), \
                mock.patch("time.sleep", lambda s: None):
            sonarr._after_scan(db, 7, "Show", "Download")
        self.assertEqual([i for i, _ in tagged], adds)
        return adds

    def test_sonarrs_folder_whichever_is_first(self):
        self.assertEqual(["own"], self.webhook(VOD, OWN))
        self.assertEqual(["own"], self.webhook(OWN, VOD))

    def test_a_windows_sonarr(self):
        self.assertEqual(["own"], self.webhook(VOD, OWN, path="D:\\TV\\Show (2020)"))

    def test_control_one_item_with_another_folder_name_is_as_before(self):
        self.assertEqual(["vod"], self.webhook(VOD))


if __name__ == "__main__":
    unittest.main()
