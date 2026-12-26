"""A download that arrived isn't "searching" any more.

Run from the tentacle/ directory:  python -m unittest discover -s tests

The Activity page keeps what Radarr/Sonarr still want for a minute. A download
that arrived while nobody had the page open changed nothing there: opened then,
it listed the episode that was just announced as ready under Searching.
"""
import time
import unittest
from unittest import mock

from routers import activity, radarr, sonarr


class Arrived(unittest.TestCase):
    def setUp(self):
        activity.invalidate_wanted_cache()
        self.addCleanup(activity.invalidate_wanted_cache)
        for app in ("radarr", "sonarr"):
            activity._wanted_parts[app].update(data={"searching": [app]}, ts=time.time())
        activity._unreleased_cache.update(data={"searching": ["both"]}, ts=time.time())

    def kept(self):
        return [app for app in ("radarr", "sonarr") if activity._wanted_parts[app]["data"] is not None]

    def sonarr(self, event, **more):
        with mock.patch.object(sonarr, "_check_webhook_auth"), mock.patch.object(sonarr, "_queue_webhook_event"):
            sonarr.sonarr_webhook({"eventType": event, "series": {"tmdbId": 42, "title": "A Show"},
                                   "episodes": [{"seasonNumber": 1, "episodeNumber": 1}], **more}, mock.Mock(), mock.Mock())

    def test_an_episode_that_arrived_re_reads_sonarrs_list_only(self):
        self.sonarr("Download")
        self.assertEqual(["radarr"], self.kept())
        self.assertIsNone(activity._fresh_wanted())

    def test_a_file_replaced_by_a_better_one_changes_nothing(self):
        self.sonarr("EpisodeFileDelete", deleteReason="upgrade")
        self.assertEqual(["radarr", "sonarr"], self.kept())

    def test_a_film_that_arrived_re_reads_radarrs_list_only(self):
        # no id: the webhook ends there, after the list was dropped
        with mock.patch.object(radarr, "_check_webhook_auth"):
            radarr.radarr_webhook({"eventType": "Download", "movie": {"title": "A Film"}}, mock.Mock(), mock.Mock())
        self.assertEqual(["sonarr"], self.kept())


if __name__ == "__main__":
    unittest.main()
