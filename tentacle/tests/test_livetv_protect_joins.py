"""Recording protection holds an account only for a recording that needs it (#948).

Run from the tentacle/ directory:  python -m unittest tests.test_livetv_protect_joins

Since the raw-TS replay join (#368) a viewer next to a recording on a
"newest wins" account mostly costs nothing: each cut is re-dialled and the
provider's replay joined where it stopped. How well a channel's re-dials
join is its own (ten of 19 busy channels 97-100 %, six 24-69 %), and HLS
has no join at all. Protection now refuses and stops viewers and films only
for a recording on HLS or on a channel whose recent re-dials are not known
to join. Unknown holds, as before.
"""
import unittest
from unittest import mock

A = 1
ACC_A = ("a.test", "u")
GOOD, BAD, NEW = 101, 102, 103


class JoinRecord(unittest.TestCase):
    def setUp(self):
        from routers import livetv
        self.lt = livetv
        p = mock.patch.dict(livetv._redial_record, {}, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_unknown_and_too_few_do_not_count_as_joining(self):
        self.assertFalse(self.lt._redials_join(NEW))
        self.assertFalse(self.lt._redials_join(None))
        for _ in range(self.lt._JOIN_MIN_SAMPLES - 1):
            self.lt.note_redial(GOOD, True)
        self.assertFalse(self.lt._redials_join(GOOD))
        self.lt.note_redial(GOOD, True)
        self.assertTrue(self.lt._redials_join(GOOD))

    def test_share_of_the_last_window(self):
        for _ in range(18):
            self.lt.note_redial(BAD, True)
        for _ in range(2):
            self.lt.note_redial(BAD, False)
        self.assertTrue(self.lt._redials_join(BAD))       # 18 of 20 = 90 %
        self.lt.note_redial(BAD, False)                    # 17 of 20
        self.assertFalse(self.lt._redials_join(BAD))
        for _ in range(20):                                # only the last 20 count
            self.lt.note_redial(BAD, True)
        self.assertTrue(self.lt._redials_join(BAD))

    def test_hls_forgets(self):
        for _ in range(20):
            self.lt.note_redial(GOOD, True)
        self.lt.forget_redials(GOOD)
        self.assertFalse(self.lt._redials_join(GOOD))

    def test_splicer_counts_a_join_and_a_miss(self):
        health = self.lt._new_health()
        sp = self.lt._ReplaySplicer(GOOD, health)
        sp._hold = bytearray(b"\x47" + b"\x00" * 187)
        sp._release("test")
        self.assertEqual([False], list(self.lt._redial_record[GOOD]))


class Slots(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from routers import livetv
        self.lt = livetv
        for name, value in (("_preempt_checker", mock.AsyncMock()),
                            ("_recording_answer_is_current", lambda since=None: True)):
            p = mock.patch.object(livetv, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(livetv._recording_cache, {"answer_issued_at": float("inf")})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(livetv._redial_record, {}, clear=True)
        p.start()
        self.addCleanup(p.stop)
        for _ in range(20):
            livetv._redial_record.setdefault(GOOD, livetv.deque(maxlen=livetv._JOIN_WINDOW)).append(True)
            livetv._redial_record.setdefault(BAD, livetv.deque(maxlen=livetv._JOIN_WINDOW)).append(False)
        self.slots = livetv._StreamSlots()
        self.slots.set_protect(True)
        # note_redial enforces on the module's slots: point it at these
        p = mock.patch.object(livetv, "_stream_slots", self.slots)
        p.start()
        self.addCleanup(p.stop)

    def take(self, kind, owner, channel=None):
        return self.slots.acquire_lease(0, 0.02, kind, owner, stream_key=owner,
                                        provider_id=A, account=ACC_A, channel_id=channel)

    async def test_recording_on_a_joining_channel_lets_viewers_and_films_open(self):
        rec = await self.take("recording", "rec", GOOD)
        self.assertEqual(GOOD, rec.channel_id)
        self.assertTrue(self.slots.recording_active(A, ACC_A))
        self.assertFalse(self.slots.holds(A, ACC_A))
        self.assertIsNotNone(await self.take("live", "viewer", 5))
        self.assertIsNotNone(await self.take("vod", "film"))
        self.assertEqual(0, self.slots.protected_refusals)

    async def test_recording_on_a_joining_channel_stops_nobody_when_it_opens(self):
        viewer = await self.take("live", "viewer", 5)
        await self.take("recording", "rec", GOOD)
        self.assertFalse(viewer.preempted)
        self.assertEqual(0, self.slots.protected_preemptions)

    async def test_channel_that_does_not_join_still_holds(self):
        viewer = await self.take("live", "viewer", 5)
        await self.take("recording", "rec", BAD)
        self.assertTrue(viewer.preempted)
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("live", "viewer2", 6)
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("vod", "film")

    async def test_unknown_channel_holds_as_before(self):
        await self.take("recording", "rec", NEW)
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("live", "viewer", 5)
        await self.take("recording", "rec2")         # no channel named: holds too
        self.assertTrue(self.slots.holds(A, ACC_A))

    async def test_channel_that_stops_joining_takes_the_account_back(self):
        await self.take("recording", "rec", GOOD)
        viewer = await self.take("live", "viewer", 5)
        for _ in range(3):
            self.lt.note_redial(GOOD, False)              # 17 of 20
        for t in list(self.slots._enforcing):
            await t
        self.assertTrue(viewer.preempted)
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("vod", "film")

    async def test_slate_names_only_recordings_that_hold(self):
        await self.take("recording", "rec-good", GOOD)
        self.assertEqual([], self.lt._protecting_recordings(mock.Mock(get=lambda *a: None), A, ACC_A))
        await self.take("recording", "rec-bad", BAD)
        self.assertEqual(1, len(self.lt._protecting_recordings(mock.Mock(get=lambda *a: None), A, ACC_A)))

    async def test_a_joining_recording_opens_beside_one_that_holds(self):
        await self.take("recording", "rec-bad", BAD)
        rec = await self.take("recording", "rec-good", GOOD)
        self.assertIsNotNone(rec)
        self.assertEqual(0, self.slots.protected_refusals)

    async def test_downloads_and_background_reads_still_wait_for_a_joining_recording(self):
        await self.take("recording", "rec", GOOD)
        for kind in ("download", "background"):
            with self.assertRaises(self.lt.RecordingProtected):
                await self.take(kind, kind)

    async def test_a_joining_recording_stops_a_running_download_only(self):
        dl = await self.take("download", "dl")
        viewer = await self.take("live", "viewer", 5)
        await self.take("recording", "rec", GOOD)
        self.assertTrue(dl.preempted)
        self.assertFalse(viewer.preempted)

    async def test_channel_id_is_on_the_lease_when_granted(self):
        seen = []
        real = self.slots._grant

        def grant(*a, **kw):
            lease = real(*a, **kw)
            seen.append(lease.channel_id)
            return lease
        with mock.patch.object(self.slots, "_grant", grant):
            await self.take("recording", "rec", GOOD)
        self.assertEqual([GOOD], seen)

    async def test_fallback_to_hls_takes_the_account_back(self):
        await self.take("recording", "rec", GOOD)
        film = await self.take("vod", "film")
        self.lt.forget_redials(GOOD)                       # this open went to HLS
        for t in list(self.slots._enforcing):
            await t
        self.assertTrue(film.preempted)
        self.assertTrue(self.slots.holds(A, ACC_A))

    async def test_protection_off_is_unchanged(self):
        self.slots.set_protect(False)
        await self.take("recording", "rec", BAD)
        self.assertIsNotNone(await self.take("live", "viewer", 5))


if __name__ == "__main__":
    unittest.main()
