"""A new episode of a show Tentacle already has doesn't wait for the tag check
of every other show.

Run from the tentacle/ directory:  python -m unittest tests.test_sonarr_new_episode_before_tag_check

The scan a Download webhook runs ends by listing every series in Jellyfin to
compare tags. Only then came the show's own part: the refresh that makes
Jellyfin find the episode, the playlists, the notification. On a live install
with 5,600 series a scan takes 3 to 6 s, but 33 s once while Jellyfin was slow,
and somebody was waiting for that episode.
"""
import logging
import threading
import unittest
from unittest import mock

import models.database as mdb
import routers.sonarr as router
import services.sonarr as svc
from services import download_readiness
import test_arr_scan_tag_push_after_library_scan as base


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class NewEpisode(unittest.TestCase):
    setUpDb = base.RadarrScanTagPush.setUp

    def setUp(self):
        self.setUpDb()
        self.jf = base.FakeJellyfin(base.jf_items("Series", "Show", 2000, 2000, (0, 1, 2)))
        self.log = []
        real_get, real_post = self.jf.get, self.jf.post

        def get(url, params=None, **kw):
            if (params or {}).get("IncludeItemTypes") == "Series" and "listed" not in self.log[-1:]:
                self.log.append("listed")
            return real_get(url, params=params, **kw)

        def post(url, **kw):
            if url.endswith("/Library/Refresh"):
                self.log.append("library scan")
            return real_post(url, **kw)
        self.jf.get, self.jf.post = get, post
        download_readiness.reset()
        self.addCleanup(download_readiness.reset)
        for p in (mock.patch.object(svc, "SonarrService", base.Sonarr),
                  mock.patch.object(svc, "emit_library_event", lambda *a, **k: None),
                  mock.patch("services.jellyfin.JellyfinService", base.jellyfin_class(self.jf)),
                  mock.patch.object(router, "_after_scan", self.after_scan),
                  mock.patch("models.database.SessionLocal", lambda: self.db),
                  mock.patch.object(self.db, "close")):
            p.start()
            self.addCleanup(p.stop)

    def after_scan(self, db, tmdb_id, title, event_type, first_episode=None, episode_count=1, notify=True):
        free = []
        t = threading.Thread(target=lambda: free.append(svc._scan_lock.acquire(timeout=1) and
                                                        (svc._scan_lock.release() or True)))
        t.start()
        t.join()
        self.assertEqual([True], free, "a scan started by hand doesn't wait for this")
        self.log.append(f"{title} done")
        return True

    def known(self, *indexes):
        for i in indexes:
            self.db.add(mdb.Series(tmdb_id=2000 + i, title=f"Show {i}", year=str(2000 + i),
                                   source="sonarr", sonarr_path=f"/tv/Show {i}"))
        self.db.commit()

    def batch(self, *events):
        with router._webhook_lock:
            for i, kind in events:
                router._webhook_pending[2000 + i] = {
                    "tmdb_id": 2000 + i, "title": f"Show {i}", "event_type": kind, "episodes": [{}],
                    "notify": True, "readiness": [download_readiness.begin("series", 2000 + i, f"Show {i}", "", "sonarr")]}
        with mock.patch.object(router, "WEBHOOK_QUIET_SECONDS", 0):
            router._drain_webhook_batches()

    def test_a_known_show_is_done_before_every_show_is_listed(self):
        self.known(0, 1, 2)
        self.batch((1, "Download"), (2, "Download"))
        self.assertEqual(["Show 1 done", "Show 2 done", "listed"], self.log)
        self.assertEqual({"i0", "i1", "i2"}, set(self.jf.writes), "every show's tags were still checked")

    def test_it_stops_being_shown_as_importing_when_its_own_part_is_done(self):
        self.known(0, 1, 2)
        seen = []
        check = svc._push_series_tags
        with mock.patch.object(svc, "_push_series_tags",
                               lambda db, stats: (seen.append(download_readiness.in_flight()), check(db, stats))):
            self.batch((1, "Download"))
        self.assertEqual([[]], seen)

    def test_a_new_show_waits_for_the_library_scan_to_be_asked_for(self):
        self.known(0, 1)
        self.batch((2, "Download"), (1, "Download"))
        self.assertEqual(["listed", "library scan", "Show 2 done", "Show 1 done"], self.log)

    def test_a_deleted_file_only_gets_the_scan(self):
        self.known(0, 1, 2)
        self.batch((1, "EpisodeFileDelete"))
        self.assertEqual(["listed"], self.log)
        self.assertEqual([], download_readiness.in_flight())

    def test_sonarr_not_answering(self):
        self.known(1)
        with mock.patch.object(base.Sonarr, "get_all_series", lambda s: []):
            self.batch((1, "Download"))
        self.assertEqual(["Show 1 done"], self.log)

    def test_a_scan_without_a_follow_up(self):
        self.known(0, 1, 2)
        stats = svc.scan_sonarr_library(self.db)
        self.assertEqual((3, 0, 0), (stats["jf_tags_pushed"], stats["jf_tags_failed"], stats["jf_tags_not_found"]))


if __name__ == "__main__":
    unittest.main()
