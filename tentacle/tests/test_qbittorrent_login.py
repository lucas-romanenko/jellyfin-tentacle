"""qBittorrent's answer to a login (services/qbittorrent.py).

Up to 5.1 it answers 200 "Ok." or 200 "Fails."; from 5.2 on an accepted
login is an empty 204 and a refused one a 401. qBittorrent is a fake.

Run from tentacle/:  python -m unittest tests.test_qbittorrent_login
"""
import unittest
from unittest import mock

import requests

from services import qbittorrent

SETTINGS = {"qbittorrent_url": "http://qbit.test:8080", "qbittorrent_username": "admin",
            "qbittorrent_password": "secret"}


def answer(status, body=b""):
    r = requests.Response()
    r.status_code, r._content, r.url = status, body, "http://qbit.test:8080/"
    return r


class Login(unittest.TestCase):
    def read(self, login):
        torrents = answer(200, b'[{"hash": "ABC"}]')
        with mock.patch("models.database.get_setting", lambda db, key, default=None: SETTINGS.get(key, default)), \
                mock.patch.object(requests.Session, "post", return_value=login), \
                mock.patch.object(requests.Session, "get", return_value=torrents):
            return qbittorrent.torrent_hashes(None)

    def test_accepted_up_to_5_1(self):
        self.assertEqual(self.read(answer(200, b"Ok.")), {"abc"})

    def test_accepted_from_5_2(self):
        self.assertEqual(self.read(answer(204)), {"abc"})

    def test_refused_up_to_5_1(self):
        with self.assertRaises(RuntimeError):
            self.read(answer(200, b"Fails."))

    def test_refused_from_5_2(self):
        with self.assertRaises(requests.HTTPError):
            self.read(answer(401, b"Unauthorized"))

    def test_another_page_in_front_is_not_a_login(self):
        with self.assertRaises(RuntimeError):
            self.read(answer(200, b"<html>Sign in</html>"))


if __name__ == "__main__":
    unittest.main()
