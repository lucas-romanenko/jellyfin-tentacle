"""The nightly job works from a library Jellyfin has finished reading.

Its scan runs for about 25 minutes on a large library, and the job looked two
minutes in: a download not reached yet waited for the next night, and the
clean-up deleted it (with its request) as "no longer in Jellyfin".

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_nightly_after_scan.py"
"""
import inspect
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
import services.jellyfin as jfmod
from models.database import DownloadRequest, Movie, Series


class _Db(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for k, v in (("jellyfin_url", "http://jf"), ("jellyfin_api_key", "k")):
            self.db.add(mdb.Setting(key=k, value=v))
        self.db.add(mdb.TentacleUser(jellyfin_user_id="u1", display_name="A"))
        self.db.add(mdb.TentacleUser(jellyfin_user_id="u2", display_name="B"))
        self.db.commit()


class CleanUpLeavesNewDownloads(_Db):
    def sweep(self, age, source="radarr"):
        now = datetime.utcnow()
        model, req = (Movie, "movie") if source == "radarr" else (Series, "series")
        self.db.add(model(tmdb_id=1, title="Listed", source=source, downloaded_at=now))
        self.db.add(model(tmdb_id=2, title="Not listed", source=source,
                          downloaded_at=age and now - age))
        self.db.add(DownloadRequest(tmdb_id=2, media_type=req, user_id=1))
        self.db.commit()
        listed = [{"Id": "a", "ProviderIds": {"Tmdb": "1"}, "Path": "/m/Listed (2000)/a.mkv"}]
        with mock.patch.object(jfmod.JellyfinService, "_fetch_all_items_checked",
                               lambda *a, **k: (listed, True)):
            jfmod.sweep_orphaned_downloads(self.db)
        return (self.db.query(model).filter_by(tmdb_id=2).count(),
                self.db.query(DownloadRequest).count())

    def test_a_film_imported_an_hour_ago_and_its_request_stay(self):
        self.assertEqual((1, 1), self.sweep(timedelta(hours=1)))

    def test_a_show_too(self):
        self.assertEqual((1, 1), self.sweep(timedelta(hours=1), "sonarr"))

    def test_control_an_older_one_still_goes(self):
        self.assertEqual((0, 0), self.sweep(timedelta(hours=30)))

    def test_control_one_without_a_date_still_goes(self):
        self.assertEqual((0, 0), self.sweep(None))


class SecondLook(_Db):
    def finish(self, busy, fail=None):
        """busy: how many polls find Jellyfin scanning."""
        from services import after_scan
        self.did, self.slept, clock = [], [], [0]

        def do(name, answer=0):
            def f(*a, **k):
                self.did.append((name, k["user_id"]) if "user_id" in k else name)
                if name == fail:
                    raise RuntimeError(name)
                return answer
            return f

        def running(_jf):
            return ["Scan"] if len(self.slept) < busy else []

        def sleep(s):
            self.slept.append(s)
            clock[0] += s
        with mock.patch.object(jfmod.JellyfinService, "running_library_tasks", running), \
                mock.patch.object(jfmod, "push_tags_to_jellyfin", do("tags")), \
                mock.patch.object(jfmod, "sweep_orphaned_downloads", do("sweep")), \
                mock.patch("services.smartlists.refresh_smartlist_playlists", do("lists")), \
                mock.patch("services.smartlists._notify_jellyfin_plugin", do("notify")), \
                mock.patch.object(after_scan, "time", mock.Mock(sleep=sleep, monotonic=lambda: clock[0])):
            return after_scan.finish(self.db)

    ALL = ["tags", "sweep", ("lists", 1), ("lists", 2), "notify"]

    def test_everything_after_the_scan_in_order(self):
        self.assertTrue(self.finish(busy=50))
        self.assertEqual(50, len(self.slept))
        self.assertEqual(self.ALL, self.did)

    def test_a_failed_step_does_not_stop_the_rest(self):
        self.finish(busy=0, fail="tags")
        self.assertEqual(self.ALL, self.did)

    def test_a_scan_that_never_ends_leaves_everything_alone(self):
        self.assertFalse(self.finish(busy=10**6))
        self.assertEqual([], self.did)


class PipelineSaysWhetherTheScanStillRuns(_Db):
    def test_flag(self):
        for running in (True, False):
            with mock.patch.object(jfmod.JellyfinService, "wait_while_restarting", return_value=True), \
                    mock.patch.object(jfmod.JellyfinService, "wait_for_library_scan", return_value=True), \
                    mock.patch.object(jfmod.JellyfinService, "library_scan_running", return_value=running), \
                    mock.patch.object(jfmod, "push_tags_to_jellyfin", return_value=0):
                stats = jfmod.run_full_jellyfin_pipeline(self.db, refresh_playlists=False)
            self.assertIs(running, stats["scan_still_running"])

    def test_the_job_uses_it(self):
        import main
        src = inspect.getsource(main._run_scheduled_sync)
        self.assertIn('0 if pipeline_stats.get("scan_still_running") else sweep_orphaned_downloads(db)', src)
        self.assertLess(src.index("sync_playlist_artwork(db)"), src.index("after_scan.finish(db)"))


if __name__ == "__main__":
    unittest.main()
