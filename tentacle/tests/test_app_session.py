"""One sign-in (web app plan W4): a Jellyfin token the app holds -> a
Tentacle session cookie, so the settings pages open already signed in.

Run from the tentacle/ directory:  PYTHONPATH=tests python -m unittest tests.test_app_session
"""
import unittest
from unittest import mock

from fastapi import HTTPException, Request, Response
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from tmp_dirs import temp_dir

GOOD = "good-token"
ANN = {"Id": "a" * 32, "Name": "Ann", "PrimaryImageTag": None, "Policy": {"IsAdministrator": True}}


class _Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status
        self.ok = status < 400

    def json(self):
        return self.body


def request(content_type="application/json", proto=None):
    headers = [(b"content-type", content_type.encode())] if content_type else []
    if proto:
        headers.append((b"x-forwarded-proto", proto.encode()))
    return Request({"type": "http", "method": "POST", "path": "/api/auth/app-session",
                    "headers": headers, "query_string": b"", "scheme": "http",
                    "server": ("tentacle", 8888)})


class TokenSession(unittest.TestCase):
    def setUp(self):
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        mdb.set_setting(self.db, "jellyfin_url", "http://jf.lan:8096")
        mdb.set_setting(self.db, "session_secret", "s" * 64)
        self.db.commit()
        from routers import auth
        self.auth = auth
        self.profile = dict(ANN)
        self.calls = []

        def get(url, headers=None, **kw):
            self.calls.append((url, headers))
            assert url == "http://jf.lan:8096/Users/Me", url
            if headers.get("X-Emby-Token") == GOOD:
                return _Resp(self.profile)
            return _Resp({}, 401)
        for p in (mock.patch.object(auth.requests, "get", side_effect=get),
                  mock.patch.object(auth, "_build_playlists_for_new_user"),
                  mock.patch.object(auth, "migrate_orphaned_data_to_user")):
            p.start()
            self.addCleanup(p.stop)

    def exchange(self, token, req=None):
        response = Response()
        out = self.auth.app_session(self.auth.AppSessionRequest(token=token), response,
                                      req or request(), self.db)
        return out, response

    def refused(self, token, req=None):
        response = Response()
        with self.assertRaises(HTTPException) as e:
            self.auth.app_session(self.auth.AppSessionRequest(token=token), response,
                                    req or request(), self.db)
        self.assertNotIn("set-cookie", response.headers)
        return e.exception.status_code

    def test_a_good_token_gets_the_cookie_and_the_user(self):
        out, response = self.exchange(GOOD)
        self.assertEqual("Ann", out["display_name"])
        self.assertTrue(out["is_admin"])
        cookie = response.headers["set-cookie"]
        self.assertIn("tentacle_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn(GOOD, cookie)
        self.assertEqual(1, self.db.query(mdb.TentacleUser).count())

    def test_the_cookie_then_says_who_it_is(self):
        _, response = self.exchange(GOOD)
        value = response.headers["set-cookie"].split("tentacle_session=", 1)[1].split(";", 1)[0]
        req = Request({"type": "http", "method": "GET", "path": "/api/auth/me",
                       "headers": [(b"cookie", f"tentacle_session={value}".encode())],
                       "query_string": b"", "scheme": "http", "server": ("tentacle", 8888)})
        user = self.auth._user_from_cookie(req, self.db)
        self.assertEqual("Ann", user.display_name)

    def test_secure_behind_https(self):
        _, response = self.exchange(GOOD, request(proto="https"))
        self.assertIn("Secure", response.headers["set-cookie"])

    def test_a_bad_or_expired_token_is_401_and_no_cookie(self):
        self.assertEqual(401, self.refused("expired"))
        self.assertEqual(401, self.refused("   "))
        self.assertEqual(0, self.db.query(mdb.TentacleUser).count())

    def test_asked_fresh_every_time(self):
        self.exchange(GOOD)
        self.exchange(GOOD)
        self.assertEqual(2, len(self.calls))

    def test_a_disabled_account(self):
        self.profile["Policy"] = {"IsDisabled": True}
        self.assertEqual(401, self.refused(GOOD))

    def test_only_json(self):
        # A plain form from another site can't sign a browser in as someone else.
        self.assertEqual(415, self.refused(GOOD, request("application/x-www-form-urlencoded")))
        self.assertEqual(415, self.refused(GOOD, request("text/plain")))
        self.assertEqual(415, self.refused(GOOD, request(None)))

    def test_the_first_sign_in_must_be_an_admin(self):
        self.profile["Policy"] = {"IsAdministrator": False}
        self.assertEqual(403, self.refused(GOOD))

    def test_jellyfin_down(self):
        import requests
        with mock.patch.object(self.auth.requests, "get", side_effect=requests.ConnectionError()):
            self.assertEqual(502, self.refused(GOOD))


if __name__ == "__main__":
    unittest.main()
