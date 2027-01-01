"""The Tentacle web app at the server's one address (services/web_app.py).

Run from the tentacle/ directory:  python -m unittest tests.test_web_app

- With a web app build in the folder: / is the app (with the line that sends
  old dashboard links on), its files are served, /config.json names the
  public Jellyfin address and nothing secret, the dashboard is at /settings/,
  old paths redirect there, Flutter's own service worker is never served and
  nothing outside the folder can be read.
- Without the folder every path is the dashboard, as before.
- sw.js keeps the app's and the dashboard's page apart.
"""
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import web_app
from tmp_dirs import temp_dir

DASHBOARD = "<html><body>dashboard</body></html>"
APP_INDEX = "<!DOCTYPE html>\n<html>\n<head>\n<title>Tentacle</title>\n</head><body>app</body></html>"
SETTINGS = {
    "jellyfin_url": "http://jellyfin:8096",
    "jellyfin_public_url": "https://watch.example.com/",
    "jellyfin_api_key": "secret-key-123",
}


def _client(settings=None):
    app = FastAPI()
    values = dict(SETTINGS if settings is None else settings)

    @app.get("/{full_path:path}")
    async def frontend(full_path: str):
        return web_app.respond(full_path, lambda: DASHBOARD, settings=lambda k: values.get(k, ""))

    return TestClient(app, follow_redirects=False)


class WithBuild(unittest.TestCase):
    def setUp(self):
        self.root = Path(temp_dir(self)) / "webapp"
        (self.root / "assets").mkdir(parents=True)
        (self.root / "index.html").write_text(APP_INDEX)
        (self.root / "main.dart.wasm").write_bytes(b"\0asm")
        (self.root / "main.dart.js").write_text("// js")
        (self.root / "flutter_service_worker.js").write_text("// worker")
        (self.root / "assets" / "logo.svg").write_text("<svg/>")
        (self.root / "config.json").write_text('{"forcedServerUrl": "http://stale"}')
        (self.root.parent / "secret.txt").write_text("outside")
        p = mock.patch.dict(os.environ, {"TENTACLE_WEB_APP_DIR": str(self.root)})
        p.start()
        self.addCleanup(p.stop)
        self.c = _client()

    def test_root_is_the_app_with_the_old_links_line(self):
        r = self.c.get("/")
        self.assertEqual(200, r.status_code)
        self.assertIn("<body>app</body>", r.text)
        self.assertIn("location.replace('/settings/'+h)", r.text)
        self.assertIn("register('/sw.js'", r.text)
        self.assertLess(r.text.index("location.replace"), r.text.index("<title>"),
                        "the old-link line runs before anything else loads")
        self.assertIn("no-store", r.headers["cache-control"])

    def test_app_files_are_served_with_their_types(self):
        r = self.c.get("/main.dart.wasm")
        self.assertEqual((200, "application/wasm"), (r.status_code, r.headers["content-type"]))
        self.assertTrue(self.c.get("/main.dart.js").headers["content-type"].startswith("text/javascript"))
        self.assertEqual("<svg/>", self.c.get("/assets/logo.svg").text)

    def test_config_names_the_public_jellyfin_and_no_secret(self):
        r = self.c.get("/config.json")
        self.assertEqual(200, r.status_code)
        body = r.json()
        self.assertEqual("https://watch.example.com", body["forcedServerUrl"])
        self.assertTrue(body["pluginMode"])
        self.assertEqual("/settings/", body["tentacleSettings"])
        self.assertNotIn("secret-key-123", r.text)
        self.assertNotIn("stale", r.text, "the build's own config.json is not what is served")

    def test_config_falls_back_to_the_jellyfin_address(self):
        c = _client({"jellyfin_url": "http://jellyfin:8096/"})
        self.assertEqual("http://jellyfin:8096", c.get("/config.json").json()["forcedServerUrl"])
        self.assertNotIn("forcedServerUrl", _client({}).get("/config.json").json())

    def test_dashboard_is_at_settings(self):
        self.assertEqual(DASHBOARD, self.c.get("/settings/").text)
        self.assertEqual(DASHBOARD, self.c.get("/settings/anything").text)
        r = self.c.get("/settings")
        self.assertEqual((307, "/settings/"), (r.status_code, r.headers["location"]))

    def test_old_paths_redirect_to_the_dashboard(self):
        for path in ("/login", "/requests", "/some/old/page"):
            r = self.c.get(path)
            self.assertEqual((307, "/settings/"), (r.status_code, r.headers["location"]), path)

    def test_flutter_service_worker_is_never_served(self):
        r = self.c.get("/flutter_service_worker.js")
        self.assertEqual(307, r.status_code)
        self.assertNotIn("worker", r.text)

    def test_nothing_outside_the_build(self):
        for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt"):
            r = self.c.get(path)
            self.assertNotIn("outside", r.text, path)
        self.assertIsNone(web_app.app_file(self.root, "../secret.txt"))
        self.assertIsNone(web_app.app_file(self.root, "assets"))


class WithoutBuild(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"TENTACLE_WEB_APP_DIR": str(Path(temp_dir(self)) / "none")})
        p.start()
        self.addCleanup(p.stop)
        self.c = _client()

    def test_every_path_is_the_dashboard(self):
        for path in ("/", "/settings/", "/login", "/config.json", "/main.dart.wasm"):
            r = self.c.get(path)
            self.assertEqual((200, DASHBOARD), (r.status_code, r.text), path)
        self.assertIsNone(web_app.folder())


class ServiceWorker(unittest.TestCase):
    def test_pages_are_cached_apart_and_app_files_network_first(self):
        sw = (Path(__file__).resolve().parents[1] / "static" / "sw.js").read_text()
        self.assertIn("shellKey(url.pathname)", sw)
        self.assertIn("for (const page of ['/', '/settings/'])", sw)
        app_file = re.search(r"const APP_FILE = (/.*/);", sw).group(1)
        self.assertIn("wasm", app_file)
        self.assertNotIn("c.put('/', copy)", sw, "a /settings/ visit must not overwrite the app's page")


if __name__ == "__main__":
    unittest.main()
