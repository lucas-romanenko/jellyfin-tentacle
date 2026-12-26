"""A "Record now" on a channel the provider answers with its placeholder is
never given the "nothing on right now" picture.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Which channels Jellyfin records is asked at most every 5 s, and every 5 s
while anything streams, so a timer made a moment ago isn't in that answer: the
recording's own tuner open looked like a viewer's. Its 503 (which Jellyfin
tries again a minute later, ten times) became a picture with sound: Jellyfin
took it for the channel, kept 30 s of it as the recording and never asked again.
"""
import asyncio
from unittest.mock import patch

import routers.livetv as livetv
from test_livetv_nothing_on import SLATE, _Db

RECORDED = 8


class RecordNow(_Db):
    """Jellyfin's timers are the only thing faked: the answer is cached as in production."""

    def setUp(self):
        super().setUp()
        real = self.real_lookup
        p = patch.object(livetv, "_recording_channel_ids", real)
        p.start()
        self.addCleanup(p.stop)
        from models.database import LiveChannel, set_setting
        ch = self.db.get(LiveChannel, RECORDED)
        ch.stream_id = "800"
        set_setting(self.db, "jellyfin_url", "http://jf.test")
        set_setting(self.db, "jellyfin_api_key", "k")
        self.db.commit()
        before = dict(livetv._recording_cache)
        self.addCleanup(lambda: (livetv._recording_cache.clear(), livetv._recording_cache.update(before)))
        self.timers = set()
        self.asked = 0

        def jellyfin(url, key, m3u_ids=None):
            self.asked += 1
            return set(self.timers)
        p = patch.object(livetv, "_recording_stream_ids_from_jellyfin", jellyfin)
        p.start()
        self.addCleanup(p.stop)

    real_lookup = staticmethod(livetv._recording_channel_ids)

    def number(self):
        from models.database import LiveChannel
        return livetv.guide_number(self.db.get(LiveChannel, RECORDED), livetv._offsets(self.db))

    async def answered_just_now(self):
        """Something else streams: Jellyfin answered a second ago, "nothing is recording"."""
        livetv._recording_cache.update(at=asyncio.get_running_loop().time() - 1, sids=set(), pending=None,
                                       failures=0, retry_at=-1e9, answer_issued_at=asyncio.get_running_loop().time() - 1)

    async def placeholder(self, *a, **kw):
        await livetv._refuse_placeholder(RECORDED, "black.ts")

    async def test_the_recording_is_refused_so_jellyfin_tries_again(self):
        await self.answered_just_now()
        self.timers = {self.number()}
        with patch.object(livetv, "_stream_proxy_inner", self.placeholder):
            with self.assertRaises(livetv._PlaceholderRefusal):
                await livetv.stream_proxy(RECORDED, db=self.db)
        self.assertEqual([], self.pictures)
        self.assertEqual(0, self.slots.active)

    async def test_a_viewer_still_gets_the_picture(self):
        await self.answered_just_now()
        with patch.object(livetv, "_stream_proxy_inner", self.placeholder):
            response = await livetv.stream_proxy(RECORDED, db=self.db)
            self.assertEqual(SLATE * 3, await self.body(response))
        self.assertEqual([("Sportsnet PPV", "has no live event at the moment")], self.pictures)
        self.assertLessEqual(self.asked, 1, "at most one question more, only when a picture is about to be shown")

    async def test_jellyfin_not_answering_keeps_the_last_answer(self):
        await self.answered_just_now()
        with patch.object(livetv, "_stream_proxy_inner", self.placeholder), \
                patch.object(livetv, "_recording_stream_ids_from_jellyfin", side_effect=OSError("down")):
            response = await livetv.stream_proxy(RECORDED, db=self.db)
            self.assertEqual(SLATE * 3, await self.body(response))
