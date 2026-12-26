"""Tentacle talks to Jellyfin 12 without legacy authorization (#1013).

Jellyfin 12 turns legacy authorization off by default. Measured on a fresh
12.4 with an admin's token (GET /System/Info):

    Authorization: MediaBrowser Token="<t>"   200   (10.11: 200)
    X-Emby-Token: <t>                         401   (10.11: 200)
    ?api_key=<t>                              401   (10.11: 200)
    ?ApiKey=<t>                               200   (10.11: 200)

So every call Tentacle makes to Jellyfin sends the Authorization header (or
?ApiKey= where only a URL can carry it). Tentacle's OWN routes still take
?api_key= from the plugin and the TV app: that is Tentacle's API, not Jellyfin's.

A real (loopback) HTTP server plays Jellyfin 12 so what goes over the wire is
what is asserted.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import json
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from services.jellyfin import JellyfinService
from services.jellyfin_auth import jf_auth_value, jf_headers

TOKEN = "0123456789abcdef0123456789abcdef"
REPO = Path(__file__).resolve().parents[2]


class Jellyfin12:
    """Jellyfin 12.4 with its default settings: legacy authorization off."""

    def __init__(self):
        self.seen = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                url = urlparse(self.path)
                q = {k.lower() if k == "ApiKey" else k: v[0] for k, v in parse_qs(url.query).items()}
                auth = self.headers.get("Authorization") or ""
                m = re.search(r'Token="([^"]*)"', auth) if auth.startswith("MediaBrowser ") else None
                token = (m.group(1) if m else None) or q.get("apikey")
                fake.seen.append((self.command, url.path, dict(self.headers)))
                ok = token == TOKEN
                body = json.dumps({"Id": "abcd-ef", "Name": "admin", "Policy": {"IsAdministrator": True},
                                   "ServerName": "jf12", "Version": "12.4.0"}).encode() if ok else b""
                self.send_response(200 if ok else 401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = _answer

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestTalksToJellyfin12(unittest.TestCase):
    def setUp(self):
        self.jf = Jellyfin12()
        self.addCleanup(self.jf.close)

    def test_the_header_is_the_one_jellyfin_12_takes(self):
        self.assertEqual(f'MediaBrowser Token="{TOKEN}"', jf_headers(TOKEN)["Authorization"])
        self.assertEqual(f'MediaBrowser Token="{TOKEN}"', jf_auth_value(TOKEN))
        self.assertEqual({}, jf_headers(""))
        self.assertEqual({}, jf_headers(None))

    def test_jellyfin_service_is_let_in(self):
        svc = JellyfinService(self.jf.url, TOKEN)
        self.assertEqual("jf12", (svc._get("/System/Info") or {}).get("ServerName"))
        self.assertIn("Authorization", self.jf.seen[-1][2])

    def test_a_plugin_callers_token_is_verified(self):
        from routers import auth

        class DB:
            pass

        orig = auth.get_setting
        auth.get_setting = lambda db, k, d=None: self.jf.url if k == "jellyfin_url" else d
        self.addCleanup(setattr, auth, "get_setting", orig)
        auth._token_cache.pop(TOKEN, None)
        self.addCleanup(auth._token_cache.pop, TOKEN, None)
        self.addCleanup(auth._token_profiles.pop, "abcdef", None)
        self.assertEqual("abcdef", auth._resolve_token_user(DB(), TOKEN))


class TestNoLegacyAuthTowardJellyfin(unittest.TestCase):
    """Nothing in the server or the plugin's web code sends only the legacy forms to Jellyfin
    (services/jellyfin_auth.py adds X-Emby-Token next to Authorization, on purpose)."""

    def test_server_never_sends_x_emby_token(self):
        hits = []
        for p in (REPO / "tentacle").rglob("*.py"):
            if "tests" in p.parts or p.name == "jellyfin_auth.py":
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if "X-Emby-Token" in line and not line.lstrip().startswith("#"):
                    hits.append(f"{p.relative_to(REPO)}:{n}")
        self.assertEqual([], hits)

    def test_plugin_web_code_never_sends_legacy_forms_to_jellyfin(self):
        hits = []
        for p in list((REPO / "tentacle-plugin").rglob("*.js")) + list((REPO / "tentacle-plugin").rglob("*.html")):
            if {"bin", "obj"} & set(p.parts):
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                # Jellyfin's own routes start with a capital (/Items, /Videos, ...);
                # Tentacle's own are /api/... and keep ?api_key=.
                if re.search(r"""['"]X-Emby-Token['"]\s*:""", line) or (
                        re.search(r"""['"]/[A-Z][A-Za-z]+/""", line) and re.search(r"[?&]api_key=", line)
                        and "/api/" not in line):
                    hits.append(f"{p.relative_to(REPO)}:{n}")
        self.assertEqual([], hits)


if __name__ == "__main__":
    unittest.main()
