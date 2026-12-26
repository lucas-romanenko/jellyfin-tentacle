"""A Trakt list is read to its end, not only its first page.

Trakt pages list items since 2026: asked without page and limit it answers with
the first 100 only (at most 250 per page when asked). Tentacle asked once,
without either, and took the 100 for the whole list: every refresh dropped the
rest from the list, its tag and its playlist, without a word.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_trakt_list_pages.py"
"""
import unittest
from unittest import mock

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
import routers.lists as lists

URL = "https://trakt.tv/users/someone/lists/big"


class Trakt:
    """api.trakt.tv as announced: no limit = 100 items, 250 at most."""

    def __init__(self, count, fail_page=None):
        self.count, self.fail_page, self.asked = count, fail_page, []

    def get(self, url, params=None, headers=None, timeout=None, **k):
        page, limit = int((params or {}).get("page", 1)), min(int((params or {}).get("limit", 100)), 250)
        self.asked.append(page)
        r = mock.Mock(status_code=200)
        if page == self.fail_page:
            r.raise_for_status.side_effect = requests.HTTPError("502 Server Error")
        rows = range(1, self.count + 1)[(page - 1) * limit:page * limit]
        r.json.return_value = [{"movie": {"title": f"Film {n}", "ids": {"tmdb": n}}} for n in rows]
        r.headers = {"X-Pagination-Page-Count": str(-(-self.count // limit)), "X-Pagination-Limit": str(limit)}
        return r


class TraktPages(unittest.TestCase):

    def setUp(self):
        engine = create_engine("sqlite://")
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        user = mdb.TentacleUser(jellyfin_user_id="u", display_name="U")
        self.db.add(user)
        self.db.flush()
        self.lst = mdb.ListSubscription(name="Big", type="trakt", url=URL, tag="Big", user_id=user.id)
        self.db.add(self.lst)
        self.db.flush()
        for n in range(1, 601):     # what an earlier refresh read
            self.db.add(mdb.ListItem(list_id=self.lst.id, tmdb_id=n, media_type="movie", title=f"Film {n}"))
        self.db.commit()

    def refresh(self, trakt):
        with mock.patch.object(lists, "is_safe_url", return_value=True), \
                mock.patch.object(lists.requests, "get", side_effect=trakt.get):
            items, _ = lists.refresh_list(self.lst, self.db, trakt_client_id="cid")
        self.db.commit()
        return items, self.db.query(mdb.ListItem).count()

    def test_a_list_longer_than_a_page_is_read_whole(self):
        trakt = Trakt(600)
        items, stored = self.refresh(trakt)
        self.assertEqual((600, 600), (len(items), stored))
        self.assertEqual([1, 2, 3], trakt.asked)
        self.assertIsNone(self.lst.last_fetch_note)

    def test_an_empty_page_before_the_last_is_not_the_end(self):
        trakt = Trakt(600)
        real = trakt.get
        for headers in ({"X-Pagination-Page-Count": "3"}, {}):       # an answer from a cache may carry none
            def get(url, params=None, **k):
                r = real(url, params=params, **k)
                if params["page"] == 2:
                    r.json.return_value, r.headers = [], headers
                return r
            with self.subTest(headers), mock.patch.object(trakt, "get", get):
                self.assertEqual(600, self.refresh(trakt)[1])
                self.assertIn("first 250", self.lst.last_fetch_note)

    def test_a_page_without_a_page_count_goes_on(self):
        trakt = Trakt(600)
        real = trakt.get

        def get(url, params=None, **k):
            r = real(url, params=params, **k)
            if params["page"] == 2:
                r.headers = {}
            return r
        with mock.patch.object(trakt, "get", get):
            self.assertEqual(600, len(self.refresh(trakt)[0]))

    def test_a_title_that_left_the_list_still_goes(self):
        self.assertEqual(260, self.refresh(Trakt(260))[1])

    def test_a_short_list_is_one_request(self):
        trakt = Trakt(40)
        self.assertEqual(40, self.refresh(trakt)[1])
        self.assertEqual([1], trakt.asked)

    def test_a_page_that_fails_keeps_the_rest(self):
        self.assertEqual(600, self.refresh(Trakt(600, fail_page=2))[1])
        self.assertIn("Only the first 250 items", self.lst.last_fetch_note)

    def test_trakt_down_keeps_everything(self):
        items, stored = self.refresh(Trakt(600, fail_page=1))
        self.assertIsNone(items)
        self.assertEqual(600, stored)


if __name__ == "__main__":
    unittest.main()
