"""New ad breaks and intros reach Jellyfin even when it doesn't answer at
that moment (restarting, busy, a plugin without the route yet): it was told
once and the answer wasn't looked at, so Skip never showed for them."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from models.database import Base, set_setting
from services import segments as S


class Answer:
    def __init__(self, status):
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


class ToldAgain(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        self.db = self.Session()
        set_setting(self.db, "jellyfin_url", "http://jf")
        set_setting(self.db, "jellyfin_api_key", "k")
        self.answers, self.told, self.asked = [], [], []
        for p in (mock.patch("requests.post", self.post), mock.patch.object(S, "SessionLocal", self.Session)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.db.close)

    def post(self, url, params=None, headers=None, timeout=None):
        ids = params["itemIds"].split(",")
        self.asked.append(ids)
        a = self.answers.pop(0) if self.answers else Answer(200)
        if isinstance(a, BaseException):
            raise a
        if a.status_code < 400:
            self.told += ids
        return a

    def test_told_at_once_and_not_twice(self):
        S.tell_jellyfin(self.db, ["a", "b"])
        S.retell_job()
        self.assertEqual(self.asked, [["a", "b"]])

    def test_no_answer_is_told_again(self):
        for bad in (requests.ReadTimeout(), requests.ConnectionError(), Answer(503), Answer(404), Answer(401)):
            with self.subTest(bad=bad):
                self.told.clear()
                self.answers = [bad]
                S.tell_jellyfin(self.db, ["a"])
                self.assertEqual(self.told, [])
                S.retell_job()
                self.assertEqual(self.told, ["a"])

    def test_it_waits_through_a_restart_of_tentacle(self):
        """The moment Tentacle stops: after the breaks are saved, before Jellyfin answered."""
        self.answers = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            S.tell_jellyfin(self.db, ["a"])
        self.db.close()
        S.retell_job()
        self.assertEqual(self.told, ["a"])

    def test_the_next_find_takes_the_waiting_ones_along(self):
        self.answers = [Answer(503)]
        S.tell_jellyfin(self.db, ["a"])
        S.tell_jellyfin(self.db, ["b"])
        self.assertEqual(sorted(self.told), ["a", "b"])
        S.retell_job()
        self.assertEqual(len(self.asked), 2)

    def test_a_long_list_goes_in_parts_and_keeps_only_the_rest(self):
        ids = [f"i{n}" for n in range(S.TELL_AT_ONCE * 2 + 5)]
        self.answers = [Answer(200), requests.ReadTimeout()]
        S.tell_jellyfin(self.db, ids)
        self.assertEqual(self.told, ids[:S.TELL_AT_ONCE])
        S.retell_job()
        self.assertEqual(self.told, ids)

    def test_nothing_waiting_asks_nothing(self):
        S.retell_job()
        S.tell_jellyfin(self.db, [])
        self.assertEqual(self.asked, [])

    def test_a_list_that_cannot_be_read_starts_over(self):
        for bad in ("", "{", "3", json.dumps({"a": 1}), json.dumps([1, None])):
            set_setting(self.db, S.UNTOLD, bad)
            S.tell_jellyfin(self.db, ["a"])
        self.assertEqual(self.told, ["a"] * 5)

    def test_the_list_stays_bounded(self):
        self.answers = [Answer(404)] * 3
        S.tell_jellyfin(self.db, [f"i{n}" for n in range(S.UNTOLD_MAX + 50)])
        self.assertEqual(len(S._untold(self.db)), S.UNTOLD_MAX)

    def test_without_a_jellyfin_nothing_is_kept(self):
        set_setting(self.db, "jellyfin_url", "")
        S.tell_jellyfin(self.db, ["a"])
        self.assertEqual((self.asked, S._untold(self.db)), ([], []))


if __name__ == "__main__":
    unittest.main()
