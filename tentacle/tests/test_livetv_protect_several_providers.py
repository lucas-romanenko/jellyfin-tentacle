"""Recording protection with several providers: a recording that stops viewers
and films takes a slot on its own account only if that account has one.

Run from the tentacle/ directory:  python -m unittest tests.test_livetv_protect_several_providers

Protection stopped every viewer and film, on every provider (since #923 only
the recording's own account's), and used to hand
the recording a slot whenever it had stopped any -- also when the one it
stopped was on provider B and provider A, the recording's, was full with
another recording. A then carried two streams over its "Streams at once".
"""
import asyncio
import random
import unittest
from unittest import mock

A, B = 1, 2


class ProtectSeveralProviders(unittest.IsolatedAsyncioTestCase):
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
        self.slots = livetv._StreamSlots()

    def take(self, kind, owner, provider, wait=0.05, **kw):
        return self.slots.acquire_lease(2, wait, kind, owner, stream_key=owner,
                                        provider_id=provider, provider_limit=1, **kw)

    async def test_a_second_recording_does_not_overfill_its_own_account(self):
        first = await self.take("recording", "a1", A)
        viewer = await self.take("live", "b1", B, certain=False)
        self.assertIsNotNone(first)
        self.assertIsNotNone(viewer)
        self.slots.set_protect(True)
        second = await self.take("recording", "a2", A)
        self.assertEqual(1, self.slots.provider_active(A), "two recordings on an account that carries one")
        self.assertIsNone(second)
        self.assertFalse(first.preempted, "a recording inside its programme was stopped")

    async def test_the_account_counts_while_the_others_are_being_stopped(self):
        # The viewer is on A: protection stops only the recording's own
        # account's viewers (#923).
        viewer = await self.take("live", "a-viewer", A)
        going = asyncio.Event()

        async def slow_stop():
            going.set()
            await asyncio.sleep(0.05)
        viewer.on_preempt = slow_stop
        self.slots.set_protect(True)
        opening = asyncio.create_task(self.take("recording", "a1", A))
        await going.wait()
        self.assertEqual(1, self.slots.provider_active(A), "the slot taken is not on its account yet")
        self.assertIsNone(await self.take("recording", "a2", A, wait=0))
        self.assertIsNotNone(await opening)

    async def test_control_it_still_takes_the_slot_when_its_account_is_free(self):
        await self.take("live", "b1", B)
        await self.take("vod", "a-film", A)
        self.slots.set_protect(True)
        self.assertIsNotNone(await self.take("recording", "a1", A))
        # A's film is stopped; B's viewer, on another account, is left be (#923).
        self.assertEqual(["a1", "b1"], sorted(l.owner for l in self.slots.leases.values()))

    async def test_random_opens_never_overfill_an_account(self):
        for seed in range(300):
            rnd = random.Random(seed)
            self.slots = slots = self.lt._StreamSlots()
            slots.set_protect(rnd.random() < 0.7)

            async def pull(i):
                await asyncio.sleep(rnd.random() * 0.004)
                kind = rnd.choice(["recording", "recording", "live", "vod"])
                try:
                    lease = await self.take(kind, f"{kind}{i}", rnd.choice([A, B]), wait=0.002,
                                            certain=rnd.random() < 0.6)
                except self.lt.RecordingProtected:
                    return
                if lease is None:
                    return
                lease.on_preempt = lambda: asyncio.sleep(0.001)
                for _ in range(3):
                    for p in (A, B):
                        self.assertLessEqual(slots.provider_active(p), 1, f"seed {seed}")
                    await asyncio.sleep(0.001)
                slots.release_lease(lease)
            await asyncio.gather(*(pull(i) for i in range(8)))
            self.assertEqual({}, slots.leases, f"seed {seed}: a slot leaked")


if __name__ == "__main__":
    unittest.main()
