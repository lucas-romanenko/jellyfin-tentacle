"""Recording protection holds only the account that records (#923).

Run from the tentacle/ directory:  python -m unittest tests.test_livetv_protect_scope

Protection is for an account that carries one heavy connection and cuts the
recording when a second one opens. It used to look at every lease whatever
its provider: a recording on provider A refused films and channels on
provider B, stopped B's viewers, and held B's syncs and buttons, although
B's account was untouched. Now it reaches the recording's account: the same
(server host, username) when known, else the same provider row. A pull that
names no provider still counts as on every account. The provider card's
"Streams at once" also says when protection holds it to one.
"""
import asyncio
import json
import shutil
import types
import unittest
from unittest import mock

from tmp_dirs import temp_dir

A, B, A2 = 1, 2, 3          # A2: another provider row on A's account
ACC_A, ACC_B = ("a.test", "u"), ("b.test", "u")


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
        self.slots = livetv._StreamSlots()

    def take(self, kind, owner, provider, account, **kw):
        return self.slots.acquire_lease(0, 0.02, kind, owner, stream_key=owner,
                                        provider_id=provider, account=account, **kw)

    async def recording_on_a(self):
        self.slots.set_protect(True)
        rec = await self.take("recording", "rec-a", A, ACC_A)
        self.assertIsNotNone(rec)
        return rec

    async def test_another_accounts_film_and_channel_open(self):
        await self.recording_on_a()
        self.assertTrue(self.slots.recording_active())
        self.assertFalse(self.slots.recording_active(B, ACC_B))
        self.assertIsNotNone(await self.take("vod", "film-b", B, ACC_B))
        self.assertIsNotNone(await self.take("live", "ch-b", B, ACC_B))
        self.assertEqual(0, self.slots.protected_refusals)

    async def test_the_recordings_own_account_is_still_refused(self):
        await self.recording_on_a()
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("vod", "film-a", A, ACC_A)
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("live", "ch-a", A, ACC_A)

    async def test_another_row_on_the_same_account_is_refused(self):
        await self.recording_on_a()
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("vod", "film-a2", A2, ACC_A)

    async def test_a_switch_to_a_backup_address_keeps_the_recording_protected(self):
        # "Use this one" (or an edited address) while it records: the
        # recording runs on at the host it opened with, new pulls name the new one
        await self.recording_on_a()
        for kind in ("vod", "live"):
            with self.assertRaises(self.lt.RecordingProtected):
                await self.take(kind, f"{kind}-a", A, ("backup.a.test", "u"))

    async def test_a_pull_naming_no_provider_is_refused_as_before(self):
        await self.recording_on_a()
        with self.assertRaises(self.lt.RecordingProtected):
            await self.take("vod", "film-x", None, None)

    async def test_a_recording_stops_only_its_own_accounts_viewers(self):
        film_a = await self.take("vod", "film-a", A, ACC_A)
        viewer_b = await self.take("live", "ch-b", B, ACC_B)
        film_b = await self.take("vod", "film-b", B, ACC_B)
        await self.recording_on_a()
        self.assertTrue(film_a.preempted)
        self.assertFalse(viewer_b.preempted, "provider B's viewer was stopped for a recording on A")
        self.assertFalse(film_b.preempted, "provider B's film was stopped for a recording on A")

    async def test_turning_protection_on_stops_only_the_recordings_account(self):
        rec = await self.take("recording", "rec-a", A, ACC_A)
        viewer_a = await self.take("live", "ch-a", A2, ACC_A)
        viewer_b = await self.take("live", "ch-b", B, ACC_B)
        self.assertIsNotNone(rec)
        self.slots.set_protect(True)
        await asyncio.gather(*list(self.slots._enforcing))
        self.assertTrue(viewer_a.preempted)
        self.assertFalse(viewer_b.preempted)


class BackgroundWork(unittest.TestCase):
    """Work on one provider waits only for a recording on its account; work
    that names none waits for any."""

    def setUp(self):
        import models.database as mdb
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from routers import livetv
        import services.provider_activity as pa
        self.pa = pa
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        mdb.set_setting(self.db, "livetv_protect_recordings", "true")
        self.a = mdb.Provider(name="a", server_url="http://a.test", username="u", password="p")
        self.a2 = mdb.Provider(name="a copy", server_url="http://www.a.test:8080", username="u", password="p")
        self.b = mdb.Provider(name="b", server_url="http://b.test", username="u", password="p")
        self.db.add_all([self.a, self.a2, self.b])
        self.db.commit()
        slots = livetv._StreamSlots()
        rec = livetv._Lease.__new__(livetv._Lease)
        for k, v in dict(id=1, kind="recording", preempted=False, provider_id=self.a.id,
                         account=livetv._account_key(self.a), owner="rec").items():
            setattr(rec, k, v)
        slots.leases[1] = rec
        p = mock.patch.object(livetv, "_stream_slots", slots)
        p.start()
        self.addCleanup(p.stop)

    def test_scoped_to_the_account(self):
        self.assertTrue(self.pa.recording_protected(self.db))
        self.assertTrue(self.pa.recording_protected(self.db, self.a))
        self.assertTrue(self.pa.recording_protected(self.db, self.a2))
        self.assertFalse(self.pa.recording_protected(self.db, self.b))

    def test_a_sync_waits_after_a_switch_to_a_backup_address(self):
        self.a.server_url = "http://backup.a.test"
        self.db.commit()
        self.assertTrue(self.pa.recording_protected(self.db, self.a))
        self.assertFalse(self.pa.recording_protected(self.db, self.b))

    def test_a_button_on_another_provider_is_not_refused(self):
        from fastapi import HTTPException
        self.pa.refuse_while_recording(self.db, "Testing the provider", self.b)
        with self.assertRaises(HTTPException):
            self.pa.refuse_while_recording(self.db, "Testing the provider", self.a)

    def test_a_sync_of_another_provider_does_not_wait(self):
        pause = self.pa.JobPause(self.db, "sync")
        pause.limit = 0
        pause.provider = self.b
        with mock.patch.object(self.pa.time, "sleep", side_effect=AssertionError("waited")):
            self.assertTrue(pause())


class ProviderCard(unittest.TestCase):
    def test_list_says_whether_protection_is_on(self):
        import models.database as mdb
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from routers import providers
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        db = sessionmaker(bind=engine)()
        self.addCleanup(db.close)
        db.add(mdb.Provider(name="a", server_url="http://a.test", username="u", password="p"))
        db.commit()
        self.assertFalse(providers.list_providers(db)[0]["protect_recordings"])
        mdb.set_setting(db, "livetv_protect_recordings", "true")
        db.commit()
        self.assertTrue(providers.list_providers(db)[0]["protect_recordings"])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_streams_at_once_hint_names_protection(self):
        from dashboard_js import functions, render
        ESC = functions("pages.js", ["escapeAttr", "escapeJS"]) + functions("app.js", ["escHtml"])
        src = ESC + "const srcState = {open: {}};\n" + functions("sources.js", ["_liveLimitsRow"])

        def hint(**p):
            p = {"id": 1, "name": "a", **p}
            return " ".join(h for hs in render(src, "", "written.row = [_liveLimitsRow(%s)]"
                                                % json.dumps(p)).values() for h in hs)
        self.assertIn("Recording protection is on", hint(protect_recordings=True, live_max_streams=3))
        self.assertIn("Recording protection is on", hint(protect_recordings=True, live_max_streams=None))
        self.assertNotIn("Recording protection", hint(protect_recordings=True, live_max_streams=1))
        self.assertNotIn("Recording protection", hint(protect_recordings=False, live_max_streams=3))

if __name__ == "__main__":
    unittest.main()
