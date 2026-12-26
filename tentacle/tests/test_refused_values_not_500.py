"""A value a route refuses gets a 4xx, whatever the value: NaN, half an emoji,
a null in a list, an address that can't be parsed, a secret with an accent.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest

from tests.test_bad_input_not_500 import _App

JSON = {"Content-Type": "application/json"}


class TestRefusedValues(_App):
    def _post(self, path, raw, method="POST"):
        return self.c.request(method, path, content=raw, headers=JSON)

    def _set(self, **kv):
        import models.database as mdb
        gen = self.app.dependency_overrides[mdb.get_db]()
        db = next(gen)
        for k, v in kv.items():
            mdb.set_setting(db, k, v)
        db.commit()
        gen.close()

    def test_nan_and_half_an_emoji_are_a_422(self):
        for value in ("NaN", "Infinity", '["\\ud800"]'):
            with self.subTest(value=value):
                r = self._post("/api/auth/login", '{"username": %s, "password": "x"}' % value)
                self.assertEqual(422, r.status_code)
                self.assertEqual(["body", "username"], r.json()["detail"][0]["loc"])

    def test_control_an_ordinary_422_says_the_same(self):
        d = self._post("/api/auth/login", '{"username": 5, "password": "x"}').json()["detail"]
        self.assertEqual([("string_type", "Input should be a valid string")], [(e["type"], e["msg"]) for e in d])

    def test_half_an_emoji_in_free_form_settings(self):
        r = self._post("/api/settings", '{"settings": {"timezone": "\\ud800"}}')
        self.assertIn(r.status_code, (400, 422), r.text)

    def test_junk_in_a_list(self):
        from routers.music import music_user
        self.app.dependency_overrides[music_user] = lambda: None      # music is off in this app
        for path, raw in (("/api/lists/add-to-sonarr", '{"tmdb_ids": [{}]}'),
                          ("/api/lists/add-to-radarr", '{"tmdb_ids": [null]}'),
                          ("/api/youtube/channels", '{"url": "https://youtube.com/@x", "people": [1]}'),
                          ("/api/music/imports/1/request", '{"mbids": [{}]}')):
            with self.subTest(path=path):
                self.assertEqual(422, self._post(path, raw).status_code)

    def test_an_address_that_cant_be_parsed(self):
        self.assertEqual(400, self.c.get("/api/discover/image-proxy/" + "0" * 32,
                                         params={"url": "http://[::1"}).status_code)
        for path, raw in (("/api/settings/test-webhook", '{"url": "http://[::1"}'),
                          ("/api/youtube/setup", '{"enabled": true, "base_url": "http://[::1"}')):
            with self.subTest(path=path):
                self.assertEqual(400, self._post(path, raw).status_code)

    def test_a_person_id_that_is_no_number(self):
        for path in ("/api/family/people/nan", "/api/family/people/nan/access"):
            self.assertLess(self._post(path, "{}", "PUT").status_code, 500)

    def test_a_secret_with_an_accent(self):
        self._set(webhook_secret="clé", internal_secret="k" * 32)
        for arr in ("radarr", "sonarr"):
            with self.subTest(arr=arr):
                def hook(**q):
                    return self.c.post(f"/api/{arr}/webhook", params=q, json={"eventType": "Test"}).status_code
                self.assertEqual(200, hook(secret="clé"))
                self.assertEqual(401, hook(secret="cle"))
                self.assertEqual(401, hook(secret="ü"))
                self.assertEqual(401, hook())


if __name__ == "__main__":
    unittest.main()
