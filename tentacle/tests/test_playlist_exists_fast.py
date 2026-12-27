"""Does this playlist still exist? Jellyfin's item endpoint works out the
watched state of every entry (13-14 s for 21,893 episodes), which timed out
while Jellyfin was busy; the playlist then wasn't refreshed."""
import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests

from services.jellyfin import JellyfinService

UID, PID = "a" * 32, "b9ac0b2bf2546a2cdbd62b14b8386ab1"


class Answer:
    def __init__(self, status=200, data=None):
        self.status_code, self._data = status, data

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


class Jellyfin:
    """The two endpoints; each an Answer or an exception to raise."""
    def __init__(self, listing, item):
        self.listing, self.item, self.asked = listing, item, []

    def get(self, url, params=None, timeout=None):
        kind = "listing" if url.endswith("/Items") else "item"
        self.asked.append((kind, params or {}))
        a = self.listing if kind == "listing" else self.item
        if isinstance(a, Exception):
            raise a
        return a


SLOW = requests.ReadTimeout("Read timed out")
NAMED = Answer(data={"Items": [{"Id": PID, "Name": "Kids Shows"}], "TotalRecordCount": 1})
EMPTY = Answer(data={"Items": [], "TotalRecordCount": 1})     # as Jellyfin answers for a hidden one


class Exists(unittest.TestCase):
    def ask(self, listing, item, user=UID, pid=PID):
        jf = JellyfinService.__new__(JellyfinService)
        jf.url, jf.user_id = "http://jf", user
        jf.session = self.fake = Jellyfin(listing, item)
        return jf.item_exists(pid)

    def test_a_big_playlist_is_found_without_its_watched_state(self):
        self.assertIs(self.ask(NAMED, SLOW), True)
        self.assertEqual([k for k, _ in self.fake.asked], ["listing"])
        self.assertEqual(self.fake.asked[0][1]["EnableUserData"], "false")
        self.assertEqual(self.fake.asked[0][1]["UserId"], UID)

    def test_an_id_with_dashes_is_the_same_playlist(self):
        self.assertIs(self.ask(NAMED, SLOW, pid="b9ac0b2b-f254-6a2c-dbd6-2b14b8386ab1"), True)

    def test_gone_only_on_jellyfins_404(self):
        self.assertIs(self.ask(EMPTY, Answer(404)), False)
        self.assertEqual([k for k, _ in self.fake.asked], ["listing", "item"])

    def test_an_empty_listing_alone_is_not_gone(self):
        self.assertIs(self.ask(EMPTY, Answer(200, {"Id": PID})), True)
        self.assertIsNone(self.ask(EMPTY, SLOW))
        self.assertIsNone(self.ask(EMPTY, Answer(503)))

    def test_a_failed_listing_is_not_an_answer(self):
        for bad in (SLOW, Answer(500), Answer(400), Answer(data=None), Answer(data=[])):
            self.assertIs(self.ask(bad, Answer(200, {"Id": PID})), True)
            self.assertIs(self.ask(bad, Answer(404)), False)
            self.assertIsNone(self.ask(bad, SLOW))

    def test_another_item_in_the_answer_is_not_this_one(self):
        self.assertIs(self.ask(Answer(data={"Items": [{"Id": "c" * 32}]}), Answer(404)), False)

    def test_without_a_user_as_before(self):
        self.assertIs(self.ask(SLOW, Answer(200, {"Id": PID}), user=None), True)
        self.assertEqual([k for k, _ in self.fake.asked], ["item"])


if __name__ == "__main__":
    unittest.main()
