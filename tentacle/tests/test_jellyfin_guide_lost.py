"""Jellyfin lost its guide while Tentacle was away: it gets it back at once (#1188).

Run from the tentacle/ directory:  python tests/hermetic.py test_jellyfin_guide_lost

A real Jellyfin 10.11.8 whose guide refresh can't read Tentacle's guide (an
update or restart at that moment) ends it with an empty guide and no timers.
Tentacle's guide was fine, but nothing asked Jellyfin to read it again until
the nightly or morning refresh, up to 19 hours later: every channel without
programmes, and a rule's games "not in Jellyfin's guide yet".

The fake Jellyfin is test_guide_top_up_reaches_jellyfin's, with that failure.
"""
import unittest
from datetime import timedelta
from unittest import mock

import requests

import models.database as mdb
import routers.livetv as livetv
import test_guide_top_up as T
import test_guide_top_up_reaches_jellyfin as R
from services import livetv_lineups as L

TUNER = "http://tentacle:8888" + L.ALL_TUNER_PATH
CHANNELS = 30


class LosingJellyfin(R.FakeJellyfin):
    """`away`: Tentacle doesn't answer. `other`: channels another guide source
    fills, whatever happens to Tentacle's."""

    def __init__(self, serve):
        super().__init__(serve)
        self.away, self.other, self.state, self.runs, self.asked = False, set(), "Idle", 0, 0

    def refresh(self):
        self.runs += 1
        if self.away:
            self.guide = None
        else:
            super().refresh()

    def get(self, url, params=None, **k):
        if url.endswith("/LiveTv/Programs"):
            self.asked += 1
            ids = params["channelIds"].split(",")
            have = ids if self.guide else [i for i in ids if i in self.other]
            return self._answer({"Items": [{"ChannelId": i} for i in have]})
        if url.endswith("/ScheduledTasks"):
            return self._answer([{"Key": "RefreshGuide", "Id": "t1", "State": self.state}])
        return super().get(url, **k)


class GuideLost(unittest.TestCase):
    def setUp(self):
        real = livetv.refresh_jellyfin_guide_after_sync
        T.GuideTopUp.setUp(self)
        for key, value in (("jellyfin_url", "http://jf.test"), ("jellyfin_api_key", "k"),
                           ("livetv_all_tuner_url", TUNER)):
            mdb.set_setting(self.db, key, value)
        self.server.refuse = False
        now = livetv.datetime.utcnow()
        for i in range(CHANNELS):
            self.db.add(mdb.LiveChannel(provider_id=self.pid, name=f"Channel {i}", stream_id=str(100 + i),
                                        epg_channel_id=f"x{i}", stream_url=f"http://192.0.2.10/live/{i}.ts",
                                        enabled=True))
            self.db.add(mdb.EPGProgram(channel_id=f"x{i}", title="On now", start=now - timedelta(hours=1),
                                       stop=now + timedelta(hours=40)))
        self.db.commit()
        self.jf = LosingJellyfin(lambda: "the guide")
        ask = requests.get

        def get(url, **k):
            return self.jf.get(url, **k) if url.startswith("http://jf.test") else ask(url, **k)
        self.scan = mock.Mock()
        for pt in (mock.patch.object(livetv, "refresh_jellyfin_guide_after_sync", real),
                   mock.patch.object(requests, "get", get), mock.patch.object(requests, "post", self.jf.post),
                   mock.patch.object(requests, "delete", self.jf.delete),
                   mock.patch("services.livetv_tuners.schedule_sync"),
                   mock.patch("services.recording_rules.book.request_scan", self.scan)):
            pt.start()
            self.addCleanup(pt.stop)
        self.jf.refresh()
        self.check()                # the guide is there: seen whole
        self.jf.runs = 0

    def check(self, hours_later=0):
        """The five-minute check; `hours_later`: since the last try."""
        if hours_later:
            import json
            seen = json.loads(mdb.get_setting(self.db, "jellyfin_guide_seen"))
            seen["at"] = (livetv.datetime.fromisoformat(seen["at"]) - timedelta(hours=hours_later)).isoformat()
            mdb.set_setting(self.db, "jellyfin_guide_seen", json.dumps(seen))
        livetv.run_guide_top_up()
        self.db.expire_all()

    def lose(self):
        self.jf.away = True
        self.jf.refresh()           # Jellyfin's own refresh, while Tentacle is being updated
        self.jf.away = False
        self.jf.runs = 0

    def test_the_guide_comes_back_at_the_next_check(self):
        self.lose()
        self.assertIsNone(self.jf.guide)
        self.check()
        self.assertEqual("the guide", self.jf.guide, "Jellyfin's guide stays empty until the next nightly refresh")
        self.scan.assert_called_with(delay=600)     # and the rules book their games again
        self.check()
        self.assertEqual(1, self.jf.runs)

    def test_a_few_channels_of_another_guide_dont_hide_it(self):
        url_ids = list(L.item_ids_for(TUNER, L.lineup(self.db)))
        self.jf.other = set(url_ids[:2])
        self.lose()
        self.check()
        self.assertEqual("the guide", self.jf.guide)

    def test_a_guide_that_is_there_is_left_alone(self):
        for _ in range(3):
            self.check()
        self.assertEqual(0, self.jf.runs)
        self.assertEqual(0, self.jf.made)

    def test_a_jellyfin_that_never_had_it_is_not_asked(self):
        mdb.set_setting(self.db, "jellyfin_guide_seen", "")
        self.lose()
        self.check()
        self.assertEqual(0, self.jf.runs)

    def test_a_refresh_that_runs_now_is_not_started_over(self):
        self.lose()
        self.jf.state = "Running"
        self.check()
        self.assertEqual(0, self.jf.runs)

    def test_another_source_still_down_is_tried_hours_apart_and_then_left(self):
        self.lose()
        self.jf.away = True         # every refresh still ends empty
        self.check()
        self.check()
        self.assertEqual(1, self.jf.runs, "asked again within minutes")
        for _ in range(10):
            self.check(hours_later=6)
        self.assertEqual(5, self.jf.runs)
        self.jf.away = False
        self.jf.refresh()           # the nightly one works; the next loss counts anew
        self.check()
        self.lose()
        self.check()
        self.assertEqual("the guide", self.jf.guide)

    def test_jellyfin_not_answering_ends_quietly(self):
        self.lose()
        with mock.patch.object(self.jf, "get", side_effect=requests.ConnectionError("no")):
            self.check()
        self.assertEqual(0, self.jf.runs)


if __name__ == "__main__":
    unittest.main()
