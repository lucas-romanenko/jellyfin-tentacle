"""Why a stream can't open (services/stream_problems, routers/vod.py).

Dec 2026: an IPTV account expired at 14:12; every film then answered with
the provider's "unavailable" clip, the relay retried 17 s per try and every
app spun and stopped with nothing said. Now an account known to be off is
refused at once, the reason is kept, and /api/stream/problem says it in
plain words (the family's without the provider's name).

Everything here is invented: a fake player_api answer, fake redirects to
the provider's clips, fake leases. No provider is ever asked.
"""
import asyncio
import json
import time
import unittest
from unittest import mock

from fastapi import HTTPException

from test_vod_proxy import PANEL, _Base, _file, _plain

import httpx


def _redirect(to):
    return httpx.Response(302, headers={"location": to}, request=httpx.Request("GET", PANEL))


def _ok_check(exp=None):
    return {"verdict": "ok", "expires": exp}


def _expired_check(day="2026-12-30"):
    return {"verdict": "fail", "step": "api", "kind": "expired", "code": None, "detail": day}


class _Problems(_Base):
    def setUp(self):
        super().setUp()
        from services import stream_problems
        self.sp = stream_problems
        stream_problems.reset()
        self.addCleanup(stream_problems.reset)
        self.checks = []
        self.check_answer = _ok_check()
        p1 = mock.patch("services.provider_health._check_api", self._fake_check)
        p2 = mock.patch("services.pushover.send", lambda *a, **k: True)
        for p in (p1, p2):
            p.start()
            self.addCleanup(p.stop)
        self.owner = f"vod:movie:{self.provider.id}:2141622"

    def _fake_check(self, provider, ua):
        self.checks.append(provider.id)
        return self.check_answer

    def _state(self, entry):
        from models.database import set_setting
        set_setting(self.db, "provider_health", json.dumps({str(self.provider.id): entry}))
        self.db.commit()

    def _past_expiry(self):
        self._state({"state": "ok", "expires": int(time.time()) - 3600})


class AnExpiredAccountIsRefusedAtOnce(_Problems):
    def test_known_expired_and_confirmed_refuses_without_a_provider_request(self):
        self._past_expiry()
        self.check_answer = _expired_check()
        script = {self.upstream: [_file(206, [b"AAAA"], start=0)]}
        with self.assertRaises(HTTPException) as cm:
            self._play(script, range_header="bytes=0-")
        self.assertEqual(503, cm.exception.status_code)
        self.assertEqual([], self.log, "no provider stream was opened")
        self.assertEqual([], self.slept, "no retries")
        self.assertEqual(0, self.livetv._stream_slots.active)
        n = self.sp.noted(self.owner)
        self.assertEqual("expired", n["reason"])
        self.assertEqual("2026-12-30", n["date"])
        # the confirming login is asked once, then cached
        with self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-")
        self.assertEqual(1, len(self.checks))

    def test_renewed_account_plays_although_the_saved_state_says_expired(self):
        self._past_expiry()
        self.check_answer = _ok_check(int(time.time()) + 86400 * 30)
        script = {self.upstream: [_file(206, [b"AAAA"], start=0)]}
        status, _, body = self._play(script, range_header="bytes=0-")
        self.assertEqual(b"AAAA", body)
        self.assertIsNone(self.sp.noted(self.owner))

    def test_no_check_at_all_while_the_account_is_fine(self):
        self._state({"state": "ok", "expires": int(time.time()) + 86400})
        script = {self.upstream: [_file(206, [b"AAAA"], start=0)]}
        self._play(script, range_header="bytes=0-")
        self.assertEqual([], self.checks)

    def test_the_providers_expired_clip_stops_at_once(self):
        self.check_answer = _expired_check()
        clip = f"{PANEL}/user_account_expired.ts"
        script = {self.upstream: [_redirect(clip)] * 5}
        with self.assertRaises(HTTPException) as cm:
            self._play(script, range_header="bytes=0-")
        self.assertEqual(503, cm.exception.status_code)
        self.assertEqual(1, len(self.log), "one try, no retries")
        self.assertEqual("expired", self.sp.noted(self.owner)["reason"])

    def test_an_unavailable_clip_from_an_ended_account_stops_at_once(self):
        """Knocked Up, Dec 30: the clip was black/unavailable, not the expired one."""
        self.check_answer = _expired_check()
        script = {self.upstream: [_redirect(f"{PANEL}/channel_unavailable.ts")] * 5}
        with self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-")
        self.assertEqual(1, len(self.log))
        self.assertEqual("expired", self.sp.noted(self.owner)["reason"])


class OtherReasons(_Problems):
    def test_unavailable_clip_with_a_fine_account(self):
        script = {self.upstream: [_redirect(f"{PANEL}/black.ts")] * 50}
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 0.5), \
                self.assertLogs("routers.vod", "WARNING") as logs, self.assertRaises(HTTPException) as cm:
            self._play(script, range_header="bytes=0-")
        self.assertEqual(503, cm.exception.status_code)
        n = self.sp.noted(self.owner)
        self.assertEqual("unavailable", n["reason"])
        self.assertEqual("black", n["clip"])
        self.assertIn('"black" clip', "\n".join(logs.output))
        self.assertEqual(1, len(self.checks), "one login check for the clip")

    def test_connections_exhausted_clip_is_busy(self):
        script = {self.upstream: [_redirect(f"{PANEL}/user_connections_exhausted.mp4")] * 50}
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 0.5), self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-")
        self.assertEqual("busy", self.sp.noted(self.owner)["reason"])

    def test_slot_held_by_a_recording_is_busy_by_a_recording(self):
        async def hold():
            await self.livetv._stream_slots.acquire_lease(1, 0.01, "recording", "channel:1",
                                                          provider_id=self.provider.id)
        with self.assertRaises(HTTPException):
            self._play({self.upstream: [_file(206, [b"AAAA"], start=0)]}, before=hold)
        n = self.sp.noted(self.owner)
        self.assertEqual(("busy", "recording"), (n["reason"], n["by"]))
        self.assertIn("a recording", self.sp.wording(n)["text"])

    def test_provider_not_answering_is_unreachable(self):
        script = {self.upstream: [_plain(509)] * 50}
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 0.5), self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-")
        self.assertEqual("unreachable", self.sp.noted(self.owner)["reason"])

    def test_a_good_open_clears_the_reason(self):
        self.sp.note(self.owner, "unreachable", self.provider.id)
        self._play({self.upstream: [_file(206, [b"AAAA"], start=0)]}, range_header="bytes=0-")
        self.assertIsNone(self.sp.noted(self.owner))


class Words(unittest.TestCase):
    def test_family_words_never_name_the_provider_or_say_renew(self):
        from services.stream_problems import wording
        for problem in ({"reason": "expired", "date": "2026-12-30"}, {"reason": "account", "detail": "disabled"},
                        {"reason": "unavailable", "clip": "black"}, {"reason": "busy", "by": "live"},
                        {"reason": "unreachable"}):
            fam = wording(problem, admin=False, provider_name="Acme IPTV")
            self.assertEqual(problem["reason"], fam["reason"])
            for text in (fam["title"], fam["text"]):
                self.assertNotIn("Acme", text)
                self.assertNotIn("enew", text)
                self.assertNotIn("Server", text)
            adm = wording(problem, admin=True, provider_name="Acme IPTV")
            self.assertIn("Acme IPTV", adm["title"] + adm["text"])
        self.assertIn("Dec 30", wording({"reason": "expired", "date": "2026-12-30"})["text"])
        self.assertIn("Renew", wording({"reason": "expired"}, admin=True, provider_name="Acme")["text"])


class TheRoute(_Problems):
    def _ask(self, item, admin=False):
        from types import SimpleNamespace
        return asyncio.run(self.vod.stream_problem(item, SimpleNamespace(is_admin=admin), self.db))

    def test_reason_for_an_item(self):
        self._past_expiry()
        self.check_answer = _expired_check()
        with mock.patch("services.stream_problems._item_paths", lambda db, i: [self.url]):
            got = self._ask("a1b2c3")["problem"]
            self.assertEqual("expired", got["reason"])
            self.assertIn("Dec 30", got["text"])
            self.assertNotIn("P ", got["title"])
            self.assertIn("P account", self._ask("a1b2c3", admin=True)["problem"]["title"])

    def test_noted_reason_wins(self):
        self.sp.note(self.owner, "busy", self.provider.id, by="recording")
        with mock.patch("services.stream_problems._item_paths", lambda db, i: [self.url]):
            self.assertEqual("busy", self._ask("a1b2c3")["problem"]["reason"])

    def test_nothing_known_is_null(self):
        with mock.patch("services.stream_problems._item_paths", lambda db, i: [self.url]):
            self.assertIsNone(self._ask("a1b2c3")["problem"])
        with mock.patch("services.stream_problems._item_paths", lambda db, i: None):
            self.assertIsNone(self._ask("ffff")["problem"])
        self.assertIsNone(self._ask("../etc")["problem"])

    def test_needs_a_signed_in_user(self):
        from routers.auth import get_user_from_request
        route = next(r for r in self.vod.router.routes if getattr(r, "path", "") == "/api/stream/problem")
        deps = [d.call for d in route.dependant.dependencies]
        self.assertIn(get_user_from_request, deps)


if __name__ == "__main__":
    unittest.main()
