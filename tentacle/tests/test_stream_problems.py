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

from test_vod_proxy import PANEL, _Base, _Client, _file, _plain, _request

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


class AccountCheckManners(_Problems):
    """Review, Dec 30: the play's login check follows provider_health's
    manners (#709) and never turns one answer into an alert."""

    def test_no_login_next_to_another_stream(self):
        self.check_answer = _expired_check()
        from models.database import set_setting
        set_setting(self.db, "livetv_max_concurrent_streams", "2")
        self.db.commit()

        async def hold():
            await self.livetv._stream_slots.acquire_lease(3, 0.01, "live", "channel:7",
                                                          provider_id=self.provider.id)
        script = {self.upstream: [_redirect(f"{PANEL}/channel_unavailable.ts")] * 50}
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 0.5), self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-", before=hold)
        self.assertEqual([], self.checks, "no login while someone watches Live TV")
        self.assertEqual("unavailable", self.sp.noted(self.owner)["reason"])

    def test_a_refusing_check_is_not_recorded_and_sends_no_alert(self):
        self.check_answer = _expired_check()
        sent = []
        from services import provider_health as ph
        with mock.patch("services.pushover.send", lambda *a, **k: sent.append(a) or True), \
                mock.patch.object(ph, "record", side_effect=AssertionError("recorded")):
            self.assertEqual("expired", self.sp.account_block(self.db, self.provider, force=True)["reason"])
        self.assertEqual([], sent)
        self.assertNotEqual("failing", (ph.load_state(self.db).get(str(self.provider.id)) or {}).get("state"))

    def test_a_renewal_plays_once_the_short_block_is_over(self):
        self.check_answer = _expired_check()
        self.assertTrue(self.sp.account_block(self.db, self.provider, force=True))
        self.check_answer = _ok_check()
        self.assertTrue(self.sp.account_block(self.db, self.provider, force=True), "cached")
        with mock.patch.object(self.sp, "_mono", lambda: time.monotonic() + self.sp.BLOCK_SECONDS + 1):
            self.assertIsNone(self.sp.account_block(self.db, self.provider, force=True))

    def test_a_good_open_drops_the_cached_block(self):
        self.check_answer = _expired_check()
        self.assertTrue(self.sp.account_block(self.db, self.provider, force=True))
        self.sp.clear(self.owner)
        self.check_answer = _ok_check()
        self.assertIsNone(self.sp.account_block(self.db, self.provider, force=True))

    def test_an_old_expiry_alone_lets_the_play_try_when_no_check_decides(self):
        self._past_expiry()
        self.check_answer = {"verdict": "busy"}
        script = {self.upstream: [_file(206, [b"AAAA"], start=0)]}
        status, _, body = self._play(script, range_header="bytes=0-")
        self.assertEqual(b"AAAA", body)


class ReviewRoundTwo(_Problems):
    """Review, Dec 30, second round."""

    def _head(self, script):
        async def go():
            with mock.patch("httpx.AsyncClient", lambda **kw: _Client(script, self.log, **kw)), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)):
                return await self.vod.vod_head("movie", self.token_file, _request(method="HEAD"), self.db)
        return asyncio.run(go())

    def test_a_renewal_plays_next_to_another_stream_although_the_saved_state_is_old(self):
        from datetime import datetime, timedelta
        old = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()
        self._state({"state": "failing", "case": "account", "kind": "expired", "expired_on": "2026-12-30",
                     "checked_at": old})
        from models.database import set_setting
        set_setting(self.db, "livetv_max_concurrent_streams", "2")
        self.db.commit()

        async def hold():
            await self.livetv._stream_slots.acquire_lease(3, 0.01, "live", "channel:7",
                                                          provider_id=self.provider.id)
        status, _, body = self._play({self.upstream: [_file(206, [b"AAAA"], start=0)]},
                                     range_header="bytes=0-", before=hold)
        self.assertEqual(b"AAAA", body)
        self.assertEqual([], self.checks)

    def test_a_fresh_saved_failure_still_refuses_next_to_another_stream(self):
        from datetime import datetime
        self._state({"state": "failing", "case": "account", "kind": "expired", "expired_on": "2026-12-30",
                     "checked_at": datetime.now().astimezone().isoformat()})
        with mock.patch.object(self.sp, "_others_streaming", lambda *a: True):
            self.assertEqual("expired", self.sp.account_block(self.db, self.provider)["reason"])
        self.assertEqual([], self.checks)

    def test_a_head_that_finds_the_connection_full_asks_no_login(self):
        clip = f"{PANEL}/user_connections_exhausted.mp4"
        with self.assertRaises(HTTPException) as cm:
            self._head({self.upstream: [_redirect(clip)] * 3})
        self.assertEqual(503, cm.exception.status_code)
        self.assertEqual([], self.checks)
        self.assertEqual("busy", self.sp.noted(self.owner)["reason"])

    def test_a_head_with_the_expired_clip_says_expired(self):
        self.check_answer = {"verdict": "busy"}
        with self.assertRaises(HTTPException):
            self._head({self.upstream: [_redirect(f"{PANEL}/user_account_expired.ts")] * 3})
        self.assertEqual("expired", self.sp.noted(self.owner)["reason"])

    def test_a_full_connection_with_only_this_play_names_nobody(self):
        script = {self.upstream: [_redirect(f"{PANEL}/user_connections_exhausted.mp4")] * 50}
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 0.5), self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-")
        n = self.sp.noted(self.owner)
        self.assertEqual(("busy", ""), (n["reason"], n.get("by")))
        self.assertNotIn(" by ", self.sp.wording(n)["text"])

    def test_an_expired_clip_after_another_clip_is_final(self):
        script = {self.upstream: [_redirect(f"{PANEL}/black.ts"), _redirect(f"{PANEL}/user_account_expired.ts")]
                  + [_redirect(f"{PANEL}/black.ts")] * 50}
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 30), self.assertRaises(HTTPException):
            self._play(script, range_header="bytes=0-")
        self.assertEqual(2, len(self.log), "stops at the expired clip")
        self.assertEqual("expired", self.sp.noted(self.owner)["reason"])

    def test_the_item_is_read_as_the_caller(self):
        from models.database import set_setting
        set_setting(self.db, "jellyfin_url", "http://jf.test")
        set_setting(self.db, "jellyfin_api_key", "k")
        self.db.commit()
        asked = []

        class R:
            def raise_for_status(self): pass
            def json(self): return {"Items": []}
        with mock.patch("requests.get", lambda url, **kw: asked.append(url) or R()):
            self.assertIsNone(self.sp.explain(self.db, "a" * 32, user_id="u-1"))
        self.assertEqual(["http://jf.test/Users/u1/Items"], asked)


class ReviewRoundThree(_Problems):
    def test_a_block_found_by_a_play_refuses_the_next_ones_at_once(self):
        """The saved state still says ok; the forced check's block stands
        for the other callers (another title, Live TV, the why lookup)."""
        self._state({"state": "ok", "expires": int(time.time()) + 86400})
        self.check_answer = _expired_check()
        self.assertEqual("expired", self.sp.account_block(self.db, self.provider, force=True)["reason"])
        self.assertEqual("expired", self.sp.account_block(self.db, self.provider)["reason"])
        self.assertEqual(1, len(self.checks))

    def test_no_login_while_the_nightly_sync_runs(self):
        self.check_answer = _expired_check()
        with mock.patch("routers.sync.nightly_running", lambda: True):
            self.assertIsNone(self.sp.account_block(self.db, self.provider, force=True, own=self.owner))
        self.assertEqual([], self.checks)

    def test_no_login_next_to_another_jellyfin_play(self):
        self.check_answer = _expired_check()
        with mock.patch.object(self.sp, "_jellyfin_plays", lambda db: 2):
            self.assertIsNone(self.sp.account_block(self.db, self.provider, force=True, own=self.owner))
        self.assertEqual([], self.checks)
        with mock.patch.object(self.sp, "_jellyfin_plays", lambda db: 1):
            self.assertEqual("expired",
                             self.sp.account_block(self.db, self.provider, force=True, own=self.owner)["reason"])
        self.assertEqual(1, len(self.checks), "the failing play alone is not someone else")


class WhichSources(_Problems):
    def _expire(self):
        self._past_expiry()
        self.check_answer = _expired_check()

    def test_a_library_file_beside_the_stream_means_no_problem(self):
        self._expire()
        for local in ("/media/movies/Knocked Up (2007)/Knocked Up.mkv", "/media/movies/x/x.strm"):
            problem, _ = self.sp.problem_for_paths(self.db, [self.url, local])
            self.assertIsNone(problem, local)
        self.assertEqual("expired", self.sp.problem_for_paths(self.db, [self.url])[0]["reason"])

    def test_two_accounts_on_one_host_are_told_apart_by_login(self):
        from models.database import Provider
        other = Provider(name="Q", server_url=PANEL, username="q", password="w", provider_type="xtream")
        self.db.add(other)
        self.db.commit()
        _, p = self.sp._provider_for_path(self.db, f"{PANEL}/movie/q/w/5.mkv")
        self.assertEqual(other.id, p.id)
        _, p = self.sp._provider_for_path(self.db, f"{PANEL}/movie/u/p/5.mkv")
        self.assertEqual(self.provider.id, p.id)
        _, p = self.sp._provider_for_path(self.db, f"{PANEL}/movie/z/z/5.mkv")
        self.assertIsNone(p, "no guess")

    def test_an_api_only_failure_says_nothing(self):
        self._state({"state": "failing", "case": "other", "kind": "not_json"})
        self.assertIsNone(self.sp.problem_for_paths(self.db, [self.url])[0])
        self._state({"state": "failing", "case": "down", "kind": "timeout"})
        self.assertEqual("unreachable", self.sp.problem_for_paths(self.db, [self.url])[0]["reason"])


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
        with mock.patch("services.stream_problems._item_paths", lambda db, i, u="": [self.url]):
            got = self._ask("a1b2c3")["problem"]
            self.assertEqual("expired", got["reason"])
            self.assertIn("Dec 30", got["text"])
            self.assertNotIn("P ", got["title"])
            self.assertIn("P account", self._ask("a1b2c3", admin=True)["problem"]["title"])

    def test_noted_reason_wins(self):
        self.sp.note(self.owner, "busy", self.provider.id, by="recording")
        with mock.patch("services.stream_problems._item_paths", lambda db, i, u="": [self.url]):
            self.assertEqual("busy", self._ask("a1b2c3")["problem"]["reason"])

    def test_nothing_known_is_null(self):
        with mock.patch("services.stream_problems._item_paths", lambda db, i, u="": [self.url]):
            self.assertIsNone(self._ask("a1b2c3")["problem"])
        with mock.patch("services.stream_problems._item_paths", lambda db, i, u="": None):
            self.assertIsNone(self._ask("ffff")["problem"])
        self.assertIsNone(self._ask("../etc")["problem"])

    def test_needs_a_signed_in_user(self):
        from routers.auth import get_user_from_request
        route = next(r for r in self.vod.router.routes if getattr(r, "path", "") == "/api/stream/problem")
        deps = [d.call for d in route.dependant.dependencies]
        self.assertIn(get_user_from_request, deps)


if __name__ == "__main__":
    unittest.main()
