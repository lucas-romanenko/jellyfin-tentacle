"""A new episode of a show Jellyfin has already is in Jellyfin before it goes into the playlists.

Jellyfin finds the show at once, so the webhook asked it to read the show's
folder and wrote the first playlist a tenth of a second later: Jellyfin adds the
episodes it has, not the new one, and says nothing. That list stayed without
the episode until the nightly sync, and on a busy Jellyfin "ready to watch"
came before there was anything to watch.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_new_episode_before_playlists.py"
"""
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
import routers.sonarr as sonarr
import services.jellyfin as jfmod
from services import late_imports
from test_late_imports import no_thread
from tmp_dirs import temp_dir

FILE = "Season 01/Show - S01E09 - Part 9.mkv"
EPISODE = {"seasonNumber": 1, "episodeNumber": 9, "title": "Part 9"}
READY = "Show - S01E09 has completed and is ready to watch"


class NewEpisode(unittest.TestCase):

    def setUp(self):
        no_thread(self)
        engine = create_engine(f"sqlite:///{Path(temp_dir(self))}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.Session = sessionmaker(bind=engine)
        db = self.Session()
        self.addCleanup(db.close)
        for k, v in (("jellyfin_url", "http://jf"), ("jellyfin_api_key", "k"), ("jellyfin_user_id", "u")):
            mdb.set_setting(db, k, v)
        user = mdb.TentacleUser(jellyfin_user_id="u1", display_name="requester")
        db.add_all([user, mdb.Series(tmdb_id=7, title="Show", year="2020", source="sonarr", tags=["Downloaded TV"],
                                     sonarr_path="/data/tv/Show (2020)", downloaded_at=datetime(2026, 12, 21))])
        db.flush()
        db.add(mdb.DownloadRequest(tmdb_id=7, media_type="series", user_id=user.id))
        db.commit()
        # Jellyfin: the show with eight episodes; the ninth `reads_after` s after the refresh
        self.now, self.refreshed, self.reads_after, self.asked = 0, None, 5, 0
        self.lists = []     # episodes Jellyfin added, per playlist write
        test, show = self, {"Id": "s1", "Name": "Show", "Path": "/media/tv/Show (2020)",
                            "ProviderIds": {"Tmdb": "7"}, "Tags": [], "ImageTags": {"Primary": "x"}}

        def has():
            there = [f"/media/tv/Show (2020)/Season 01/Show - S01E0{n} - Part {n}.mkv" for n in range(1, 9)]
            if test.refreshed is not None and test.now >= test.refreshed + test.reads_after:
                there.append(f"/media/tv/Show (2020)/{FILE}")
            return there

        class Jellyfin(jfmod.JellyfinService):
            def __init__(self, *a, **k):
                self.user_id = "u"

            def _get(self, path, params=None):
                if path == "/Shows/s1/Episodes":
                    test.asked += 1
                    return {"Items": [{"Id": p, "Path": p} for p in has()] if params["season"] == 1 else []}
                if (params or {}).get("ParentId"):
                    return {"Items": [{"Id": "e1"}]}
                return {"Items": [dict(show)], "TotalRecordCount": 1}

            def get_item_by_id(self, item_id):
                return dict(show)

            def set_item_tags(self, *a):
                return True

            def set_item_owned_tags(self, *a, **k):
                return "written"

            def refresh_item_metadata(self, item_id):
                if test.refreshed is None:
                    test.refreshed = test.now
                return True

        def sleep(s):
            self.now += s
        for target, value in (
                ("models.database.SessionLocal", self.Session),
                ("services.jellyfin.JellyfinService", Jellyfin),
                ("services.smartlists._notify_jellyfin_plugin", lambda db: None),
                ("services.smartlists.add_item_to_matching_playlists",
                 lambda db, item_id, *a, **k: self.lists.append(len(has())) or {"added_to": 1}),
                ("routers.sonarr.scan_sonarr_library", lambda db, follow_up=None: follow_up() or {}),
                ("routers.sonarr.emit_library_event", lambda *a, **k: None),
                ("routers.sonarr._check_webhook_auth", lambda *a, **k: None),
                ("time.sleep", sleep)):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def webhook(self, **more):
        payload = {"eventType": "Download", "series": {"tmdbId": 7, "title": "Show"},
                   "episodes": [EPISODE], "episodeFile": {"relativePath": FILE}, **more}
        with mock.patch.object(sonarr, "WEBHOOK_QUIET_SECONDS", 0):
            db = self.Session()
            try:
                sonarr.sonarr_webhook({k: v for k, v in payload.items() if v is not None}, None, db)
            finally:
                db.close()
            worker = sonarr._webhook_state["worker"]
            if worker:
                worker.join(20)

    def said(self):
        db = self.Session()
        try:
            return [n.message for n in db.query(mdb.Notification)]
        finally:
            db.close()

    def test_the_list_gets_the_new_episode(self):
        self.webhook()
        self.assertEqual([9], self.lists)
        self.assertEqual([READY], self.said())
        self.assertLessEqual(self.now, 6, "goes on as soon as it is there")

    def test_a_busy_jellyfin_told_when_it_is_there(self):
        self.reads_after = 60
        self.webhook()
        self.assertEqual([], self.said())
        self.now += 120
        self.assertEqual(1, late_imports.look_once())
        self.assertEqual(9, self.lists[-1])
        self.assertEqual([READY], self.said())

    def test_the_files_of_a_whole_download(self):
        self.webhook(episodeFile=None, episodeFiles=[{"path": "D:\\TV\\Show (2020)\\" + FILE.replace("/", "\\")}])
        self.assertEqual([9], self.lists)

    def test_control_an_upgrade_or_no_file_name_waits_for_nothing(self):
        self.webhook(isUpgrade=True)
        self.webhook(episodeFile=None)
        self.assertEqual((0, 0), (self.asked, self.now))
        self.assertEqual([READY], self.said())


if __name__ == "__main__":
    unittest.main()
