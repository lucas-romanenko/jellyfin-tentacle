"""#908: each running download in Activity shows its speed (12 KB/s, 7.1 MB/s).

Run from the tentacle/ directory:  python -m unittest discover -s tests

The speed is Radarr/Sonarr's own size left / time left from the queue Activity
already reads (no extra call, no download-client setting). It shows only while
a download is running: queued, paused, stuck and importing cards have none.
"""
import unittest
from unittest import mock

import models.database as mdb
import routers.activity as activity
from tmp_dirs import temp_dir

MB = 1048576


class SpeedText(unittest.TestCase):
    def test_bytes_per_second_like_the_sizes(self):
        self.assertEqual(activity._download_speed(3800 * MB, "00:09:00"), "7.0 MB/s")
        self.assertEqual(activity._download_speed(12 * 1024 * 60, "00:01:00"), "12 KB/s")
        self.assertEqual(activity._download_speed(30 * MB * 100, "00:01:40"), "30 MB/s")
        self.assertEqual(activity._download_speed(20 * 1073741824, "00:00:10"), "2.0 GB/s")
        self.assertEqual(activity._download_speed(100, "00:01:40"), "1 B/s")

    def test_just_under_a_unit_reads_as_the_next_unit(self):
        self.assertEqual(activity._download_speed(1023.7 * 1024 * 10, "00:00:10"), "1.0 MB/s")
        self.assertEqual(activity._download_speed((10 * MB - 1) * 10, "00:00:10"), "10 MB/s")
        self.assertEqual(activity._download_speed((1024 * MB - 1) * 10, "00:00:10"), "1.0 GB/s")

    def test_the_last_seconds_show_none(self):
        # whole seconds from the client: 15 MB at 10 MB/s reads "00:00:01"
        self.assertEqual(activity._download_speed(15 * MB, "00:00:01"), "")
        self.assertEqual(activity._download_speed(50 * MB, "00:00:05"), "10 MB/s")

    def test_days_in_the_time_left(self):
        # 1 day 2 h = 93,600 s
        self.assertEqual(activity._download_speed(93600 * MB, "1.02:00:00"), "1.0 MB/s")

    def test_fractions_of_a_second(self):
        self.assertEqual(activity._download_speed(21 * MB, "00:00:10.5000000"), "2.0 MB/s")

    def test_nothing_to_go_on_means_no_speed(self):
        for left, timeleft in [(0, "00:10:00"), (None, "00:10:00"), (MB, ""), (MB, None),
                               (MB, "00:00:00"), (MB, "garbage"), (50 * MB, "-00:00:05"), ("x", "00:01:00")]:
            self.assertEqual(activity._download_speed(left, timeleft), "", (left, timeleft))


class OnTheCards(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db",
                               connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for k, v in {"radarr_url": "http://arr:7878", "radarr_api_key": "k",
                     "sonarr_url": "http://arr:8989", "sonarr_api_key": "k"}.items():
            mdb.set_setting(self.db, k, v)
        for target, value in [("_trigger_refresh_throttled", lambda *a: None),
                              ("_fetch_tmdb_poster", lambda *a: None)]:
            p = mock.patch.object(activity, target, value)
            p.start()
            self.addCleanup(p.stop)

    def build(self, radarr, sonarr=()):
        with mock.patch.object(activity, "_fetch_radarr_queue", lambda *a: list(radarr)), \
             mock.patch.object(activity, "_fetch_sonarr_queue", lambda *a: list(sonarr)):
            return {d["title"]: d for d in activity._build_downloads(self.db)}

    @staticmethod
    def movie(title, **kw):
        item = {"id": hash(title) % 1000, "downloadId": title, "movie": {"title": title, "tmdbId": 1},
                "size": 4000 * MB, "sizeleft": 3800 * MB, "timeleft": "00:09:00",
                "status": "downloading", "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading"}
        item.update(kw)
        return item

    def test_a_running_download_has_its_speed(self):
        cards = self.build([self.movie("Running")])
        self.assertEqual(cards["Running"]["status"], "downloading")
        self.assertEqual(cards["Running"]["speed"], "7.0 MB/s")

    def test_waiting_paused_or_stuck_downloads_have_none(self):
        cards = self.build([
            # SABnzbd gives a time left to the items behind the running one too
            self.movie("Queued", status="queued"),
            self.movie("Paused", status="paused"),
            self.movie("Stuck", status="warning", errorMessage="The download is stalled with no connections"),
            self.movie("Importing", trackedDownloadState="importPending", sizeleft=0, timeleft="00:00:00"),
        ])
        for title, card in cards.items():
            self.assertNotEqual(card["status"], "downloading", title)
            self.assertEqual(card["speed"], "", title)

    def test_an_episode_of_a_season_pack_shows_the_pack_speed(self):
        ep = {"id": 7, "downloadId": "pack", "series": {"title": "Show", "tmdbId": 2},
              "episode": {"seasonNumber": 1, "episodeNumber": 3},
              "size": 10000 * MB, "sizeleft": 600 * MB, "timeleft": "00:01:40",
              "status": "downloading", "trackedDownloadStatus": "ok",
              "trackedDownloadState": "downloading"}
        cards = self.build([], [ep])
        self.assertEqual(cards["Show"]["speed"], "6.0 MB/s")


if __name__ == "__main__":
    unittest.main()
