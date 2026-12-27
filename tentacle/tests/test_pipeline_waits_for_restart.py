"""Jellyfin restarting while the nightly job gets to it: the library scan and
the tag push both answered 503 within a second and waited for the next night.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_pipeline_waits_for_restart.py"
"""
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import requests

import services.jellyfin as jfmod
from test_nightly_after_scan import _Db


class _Jellyfin(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append(self.path)
        code = self.server.codes.pop(0) if len(self.server.codes) > 1 else self.server.codes[0]
        self.send_response(code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class WaitsOnlyForARestart(unittest.TestCase):
    def wait(self, codes, url=None):
        """(answer, seconds slept, requests) with a real server giving these codes, the last one for ever"""
        server = HTTPServer(("127.0.0.1", 0), _Jellyfin)
        server.codes, server.asked = list(codes), []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        slept = []
        jf = jfmod.JellyfinService(url or f"http://127.0.0.1:{server.server_port}", "k")
        with mock.patch("time.sleep", slept.append):
            return jf.wait_while_restarting(max_wait=60), sum(slept), len(server.asked)

    def test_503_until_it_has_started(self):
        self.assertEqual((True, 30, 4), self.wait([503, 503, 503, 200]))

    def test_nothing_listens_and_it_never_comes_back(self):
        # Port 9 (discard): refused
        self.assertEqual((False, 60, 0), self.wait([200], url="http://127.0.0.1:9"))

    def test_no_wait_when_it_answers(self):
        for code in (200, 401, 403, 500):
            self.assertEqual((True, 0, 1), self.wait([code]), code)

    def test_no_wait_for_a_slow_one(self):
        jf = jfmod.JellyfinService("http://jf", "k")
        with mock.patch.object(jf.session, "get", side_effect=requests.ReadTimeout("slow")), \
                mock.patch("time.sleep", side_effect=AssertionError("waited")):
            self.assertTrue(jf.wait_while_restarting())


class ThePipeline(_Db):
    def run_it(self, away_for):
        """Steps that reached a Jellyfin away for this many seconds."""
        clock, reached = [0], []

        def up(name):
            def f(*a, **k):
                if clock[0] < away_for:
                    raise requests.HTTPError("503 Server Error: Service Unavailable")
                reached.append(name)
                return 0
            return f

        def get(_session, url, **k):
            r = requests.Response()
            r.status_code = 503 if clock[0] < away_for else 200
            return r

        def sleep(s):
            clock[0] += s
        with mock.patch("requests.Session.get", get), mock.patch("time.sleep", sleep), \
                mock.patch.object(jfmod.JellyfinService, "wait_for_library_scan", up("scan")), \
                mock.patch.object(jfmod.JellyfinService, "library_scan_running", return_value=False), \
                mock.patch.object(jfmod, "push_tags_to_jellyfin", up("tags")):
            jfmod.run_full_jellyfin_pipeline(self.db, refresh_playlists=False)
        return reached, clock[0]

    def test_a_restart_of_35_seconds_costs_40_seconds_not_a_night(self):
        self.assertEqual((["scan", "tags"], 40), self.run_it(away_for=35))

    def test_no_wait_when_jellyfin_is_there(self):
        self.assertEqual((["scan", "tags"], 0), self.run_it(away_for=0))

    def test_a_jellyfin_that_stays_away_does_not_hold_the_job_for_ever(self):
        self.assertEqual(([], 300), self.run_it(away_for=10 ** 6))


if __name__ == "__main__":
    unittest.main()
