"""IMDb lists refresh again (#1045).

Since about 10 December graphql.imdb.com answers 403 to any request that does
not name the IMDb web client, and Radarr's list service (the fallback) answers
503 for every list. The same GraphQL address answers normally when the request
carries the header IMDb's own web pages send (x-imdb-client-name), so every
IMDb read sends it. Watchlist addresses (/user/ur…/watchlist) were only ever
read through the dead Radarr service; they are read from IMDb now too.

When IMDb still refuses (a private watchlist, a list that no longer exists),
the list card says why and that the previous titles were kept.

No network: requests.post/get are stubbed.
Run from tentacle/:  python -m unittest discover -s tests -p "test_imdb_client_header.py"
"""
import unittest
from unittest import mock

from test_imdb_partial_list import _ListCase, _Resp, _gql_page


def _watchlist_page(nodes, next_cursor=None):
    page = _gql_page(nodes, next_cursor)
    return {"data": {"predefinedList": {"id": "ls041873988",
                                        "items": page["data"]["list"]["items"]}}}


def _gql_error(code, path):
    return {"errors": [{"message": f"{code} exception code", "path": [path],
                        "extensions": {"code": code}}], "data": {path: None}}


class _RefusedCase(_ListCase):
    def setUp(self):
        super().setUp()
        from datetime import datetime
        self.lst.last_fetched = datetime(2026, 12, 10)   # the last good refresh
        self.db.commit()

    def _refused_fetch(self, post):
        """A refresh that reads nothing: Fetch answers 400 with the card's words."""
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            self._run_fetch(post, get=lambda *a, **k: _Resp(503, None))
        self.assertEqual(cm.exception.status_code, 400)
        self.db.refresh(self.lst)
        self.assertEqual(cm.exception.detail, self.lst.last_fetch_note)
        return self.lst.last_fetch_note or ""


class TestEveryIMDbRequestNamesTheWebClient(unittest.TestCase):
    def _posted_headers(self, url):
        from routers import lists
        seen = []

        def post(*a, **k):
            seen.append(k.get("headers") or {})
            return _Resp(200, _gql_page([("tt0000101", "Movie One", "movie")]))

        with mock.patch.object(lists.requests, "post", side_effect=post), \
             mock.patch.object(lists.requests, "get", return_value=_Resp(503, None)):
            lists.fetch_imdb_rss(url)
        self.assertTrue(seen, "no GraphQL request was made")
        return seen

    def test_list(self):
        for h in self._posted_headers("https://www.imdb.com/list/ls055592025/"):
            self.assertEqual(h.get("x-imdb-client-name"), "imdb-web-next")

    def test_chart(self):
        for h in self._posted_headers("https://www.imdb.com/chart/top/"):
            self.assertEqual(h.get("x-imdb-client-name"), "imdb-web-next")

    def test_watchlist(self):
        for h in self._posted_headers("https://www.imdb.com/user/ur62440355/watchlist"):
            self.assertEqual(h.get("x-imdb-client-name"), "imdb-web-next")


class TestWatchlistIsReadFromIMDb(_RefusedCase):
    def setUp(self):
        super().setUp()
        self.lst.url = "https://www.imdb.com/user/ur62440355/watchlist/"
        self.db.commit()

    def test_films_and_shows_come_back_and_the_list_is_complete(self):
        from models.database import Series
        page = _Resp(200, _watchlist_page([("tt0000101", "Movie One", "movie"),
                                           ("tt0000201", "Show One", "tvSeries")]))
        self._run_fetch(lambda *a, **k: page, get=lambda *a, **k: _Resp(503, None))
        self.assertEqual(self._stored(), {(101, "movie"), (201, "series")})
        self.assertFalse(self._tagged(Series, 202))
        self.db.refresh(self.lst)
        self.assertIsNone(self.lst.last_fetch_note)

    def test_the_query_names_the_user(self):
        from routers import lists
        bodies = []

        def post(*a, **k):
            bodies.append(k["json"]["query"])
            return _Resp(200, _watchlist_page([]))

        with mock.patch.object(lists.requests, "post", side_effect=post), \
             mock.patch.object(lists.requests, "get", return_value=_Resp(503, None)):
            lists.fetch_imdb_rss(self.lst.url)
        self.assertIn("WATCH_LIST", bodies[0])
        self.assertIn('"ur62440355"', bodies[0])

    def test_a_private_watchlist_says_so_and_keeps_the_titles(self):
        refused = _Resp(200, _gql_error("FORBIDDEN", "predefinedList"))
        note = self._refused_fetch(lambda *a, **k: refused)
        self.assertEqual(self._stored(),
                         {(101, "movie"), (102, "movie"), (201, "series"), (202, "series")})
        self.assertIn("private", note)
        self.assertIn("kept", note)


class TestAListIMDbCannotFind(_RefusedCase):
    def test_the_note_says_not_found_and_kept(self):
        gone = _Resp(200, {"errors": [{"message": "RESOURCE_NOT_FOUND exception code",
                                       "path": ["list", "items"],
                                       "extensions": {"code": "RESOURCE_NOT_FOUND"}}],
                           "data": {"list": {"items": None}}})
        note = self._refused_fetch(lambda *a, **k: gone)
        self.assertEqual(len(self._stored()), 4)
        self.assertIn("could not find", note)
        self.assertIn("kept", note)


class TestNothingAnswers(_RefusedCase):
    def test_the_note_says_the_titles_were_kept(self):
        note = self._refused_fetch(lambda *a, **k: _Resp(403, None))
        self.assertEqual(len(self._stored()), 4)
        self.assertIn("HTTP 403", note)
        self.assertIn("kept", note)


class TestPagingCursor(unittest.TestCase):
    def test_the_cursor_is_a_variable_not_query_text(self):
        from routers import lists
        calls = []
        pages = iter([_gql_page([("tt0000101", "A", "movie")], next_cursor='ab"c\\'),
                      _gql_page([("tt0000102", "B", "movie")])])

        def post(*a, **k):
            calls.append(k["json"])
            return _Resp(200, next(pages))

        with mock.patch.object(lists.requests, "post", side_effect=post):
            got = lists.fetch_imdb_rss("https://www.imdb.com/list/ls055592025/")
        self.assertEqual(len(got), 2)
        self.assertFalse(got.partial)
        self.assertEqual(calls[1]["variables"], {"after": 'ab"c\\'})
        self.assertNotIn('ab"c', calls[1]["query"])
        # IMDb types the cursor as ID: a String variable is refused with 400.
        self.assertIn("$after: ID", calls[1]["query"])


class TestARefusalOfTheWholeRequestIsNotAPrivateList(unittest.TestCase):
    def test_forbidden_without_the_list_path_falls_back(self):
        from routers import lists
        whole = {"errors": [{"message": "FORBIDDEN", "extensions": {"code": "FORBIDDEN"}}],
                 "data": None}
        with mock.patch.object(lists.requests, "post", return_value=_Resp(200, whole)), \
             mock.patch.object(lists.requests, "get", return_value=_Resp(503, None)):
            got = lists.fetch_imdb_rss("https://www.imdb.com/list/ls055592025/")
        self.assertNotIn("private", got.note)
        self.assertIn("Radarr", got.note)


class TestRatingsPages(_ListCase):
    def test_a_ratings_page_is_not_read_as_the_watchlist(self):
        from routers import lists
        with mock.patch.object(lists.requests, "post") as post, \
             mock.patch.object(lists.requests, "get") as get:
            got = lists.fetch_imdb_rss("https://www.imdb.com/user/ur62440355/ratings")
        post.assert_not_called()
        get.assert_not_called()
        self.assertEqual(len(got), 0)
        self.assertIn("watchlists", got.note)

    def test_adding_one_is_refused_with_the_reason(self):
        from fastapi import HTTPException
        from routers import lists
        body = lists.ListCreate(name="My ratings", type="imdb_rss", tag="My ratings",
                                url="https://www.imdb.com/user/ur62440355/ratings")
        with self.assertRaises(HTTPException) as cm:
            lists.create_list(body, db=self.db, user=self.user)
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("watchlists", cm.exception.detail)


if __name__ == "__main__":
    unittest.main()
