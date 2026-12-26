"""A guide top-up that works reaches Jellyfin at once.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Jellyfin 10.11 keeps the XMLTV file it downloaded for an hour
(XmlTvListingsProvider, one file per listing provider id): its Refresh Guide
task reads that copy again. The nightly job refreshes Jellyfin's guide even
when the provider's download failed, and the retries come 5, 15 and 30 minutes
later: the first one that worked changed Tentacle's guide and not Jellyfin's,
and nothing asked Jellyfin again for hours. A recording rule can't book what
Jellyfin's guide doesn't have.

The fake Jellyfin does what a real 10.11.8 did: same provider id within the
hour, no new download.
"""
import json
import unittest
from datetime import timedelta
from unittest import mock

import requests

import models.database as mdb
import routers.livetv as livetv
import test_guide_top_up as T

GUIDE = "http://tentacle:8888/api/live/xmltv.xml"


class FakeJellyfin:
    """`serve()`: what Tentacle's guide says now. `clock`: minutes."""

    def __init__(self, serve):
        self.serve, self.clock, self.made = serve, 0, 0
        self.providers = [{"Id": "lp0", "Type": "xmltv", "Path": GUIDE}]
        self.files = {}         # provider id -> (downloaded at, guide)
        self.guide = None       # what people and recording rules see

    def _answer(self, body=None, code=200):
        r = requests.Response()
        r.status_code, r._content = code, json.dumps(body).encode()
        return r

    def refresh(self):
        for p in self.providers:
            at, _ = self.files.get(p["Id"], (None, None))
            if at is None or self.clock - at >= 60:
                self.files[p["Id"]] = (self.clock, self.serve())
            self.guide = self.files[p["Id"]][1]

    def get(self, url, **k):
        if url.endswith("/System/Configuration/livetv"):
            return self._answer({"ListingProviders": [dict(p) for p in self.providers]})
        if url.endswith("/LiveTv/ListingProviders/Lineups"):
            return self._answer([])
        if url.endswith("/ScheduledTasks"):
            return self._answer([{"Key": "RefreshGuide", "Id": "t1"}])
        raise AssertionError(url)

    def post(self, url, json=None, **k):
        if url.endswith("/LiveTv/ListingProviders"):
            self.made += 1
            self.providers.append(dict(json, Id=f"lp{self.made}"))
            return self._answer(self.providers[-1])
        if "/ScheduledTasks/Running/" in url:
            self.refresh()
            return self._answer(code=204)
        raise AssertionError(url)

    def delete(self, url, params=None, **k):
        self.providers = [p for p in self.providers if p["Id"] != params["Id"]]
        return self._answer(code=204)


class TopUpReachesJellyfin(unittest.TestCase):
    def setUp(self):
        real = livetv.refresh_jellyfin_guide_after_sync
        T.GuideTopUp.setUp(self)
        for key, value in (("jellyfin_url", "http://jf.test"), ("jellyfin_api_key", "k")):
            mdb.set_setting(self.db, key, value)
        self.db.commit()
        self.jf = FakeJellyfin(lambda: self.guide_end())
        ask = requests.get

        def get(url, **k):      # the provider's guide download is a real request
            return self.jf.get(url, **k) if url.startswith("http://jf.test") else ask(url, **k)
        for pt in (mock.patch.object(livetv, "refresh_jellyfin_guide_after_sync", real),
                   mock.patch.object(requests, "get", get), mock.patch.object(requests, "post", self.jf.post),
                   mock.patch.object(requests, "delete", self.jf.delete),
                   mock.patch("services.livetv_tuners.schedule_sync"),
                   mock.patch("services.recording_rules.book.request_scan")):
            pt.start()
            self.addCleanup(pt.stop)
        self.store_guide_ending(livetv.datetime.utcnow() + timedelta(hours=1))

    guide_end = T.GuideTopUp.guide_end
    store_guide_ending = T.GuideTopUp.store_guide_ending
    nightly_download = T.GuideTopUp.nightly_download
    age_last_attempt = T.GuideTopUp.age_last_attempt

    def failed_night(self):
        """The nightly job: the download is refused, Jellyfin's guide refreshed all the same."""
        self.assertFalse(self.nightly_download())
        self.assertTrue(livetv.refresh_jellyfin_guide_after_sync(self.db))
        self.server.refuse = False

    def test_a_retry_minutes_after_the_nightly_refresh(self):
        self.failed_night()
        old = self.jf.guide
        self.jf.clock += 5
        self.age_last_attempt(timedelta(minutes=5))
        livetv.run_guide_top_up()
        self.assertGreater(self.guide_end(), old, "Tentacle has the new guide")
        self.assertEqual(self.guide_end(), self.jf.guide, "Jellyfin still shows the guide of before the retry")
        self.assertEqual(1, len(self.jf.providers), "one guide source, as before")

    def test_a_retry_more_than_an_hour_later(self):
        self.failed_night()
        self.jf.clock += 65
        self.age_last_attempt(timedelta(minutes=65))
        livetv.run_guide_top_up()
        self.assertEqual(self.guide_end(), self.jf.guide)

    def test_a_retry_that_fails_leaves_jellyfin_alone(self):
        self.failed_night()
        self.server.refuse = True
        made = self.jf.made
        self.age_last_attempt(timedelta(minutes=5))
        livetv.run_guide_top_up()
        self.assertEqual(made, self.jf.made)

    def book(self, minutes, pre=5):
        now = livetv.datetime.utcnow()
        self.db.add(mdb.RecordingBooking(pool_key="c1", start=now + timedelta(minutes=minutes),
                                         stop=now + timedelta(minutes=minutes + 60), state="booked",
                                         pre_padding_seconds=pre * 60))
        self.db.commit()

    def test_it_waits_while_a_booked_recording_is_about_to_start(self):
        # a new guide that moves its game costs the timer, and the rule books
        # it again only 10 minutes after the refresh
        self.failed_night()
        self.age_last_attempt(timedelta(minutes=5))
        self.book(minutes=18)       # its padding starts in 13
        before = self.jf.made
        livetv.run_guide_top_up()
        self.assertEqual(before, self.jf.made)
        self.db.query(mdb.RecordingBooking).update({"start": livetv.datetime.utcnow() - timedelta(minutes=1)})
        self.db.commit()            # it records now: no reason to wait
        livetv.run_guide_top_up()
        self.assertEqual(self.guide_end(), self.jf.guide)

    def test_a_recording_later_on_holds_nothing(self):
        self.failed_night()
        self.age_last_attempt(timedelta(minutes=5))
        self.book(minutes=30)
        livetv.run_guide_top_up()
        self.assertEqual(self.guide_end(), self.jf.guide)


if __name__ == "__main__":
    unittest.main()
