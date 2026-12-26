"""A list refreshed while TMDB doesn't answer.

Letterboxd and Trakt give no posters, so a refresh asks TMDB for each title.
Without an answer the title was stored again with no poster, and Discover's
"From My Lists" shows only titles with one: the row emptied until a later
refresh. Radarr's list service (IMDb's fallback) gives films without saying so;
untyped, a film that isn't in the library tagged the show with its TMDB number.

Run from the tentacle/ directory:  python -m unittest discover -s tests -p "test_list_refresh_tmdb_down.py"
"""
import unittest
from unittest import mock

import models.database as mdb
from routers import discover, lists
from test_family import Case


class TmdbDown(Case):
    def setUp(self):
        super().setUp()
        self.tmdb = mock.Mock()
        self.tmdb.lookup_failed.return_value = True
        self.tmdb.get_movie_details.return_value = self.tmdb.get_series_details.return_value = None
        for p in (mock.patch.object(lists, "list_url_is_allowed", return_value=True),
                  mock.patch.object(discover, "_get_jellyfin_tmdb_items", return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def make(self, kind, url="https://letterboxd.com/ann/list/best/"):
        lst = mdb.ListSubscription(user_id=self.ann.id, name="Best", type=kind, url=url, tag="Best", active=True)
        self.db.add(lst)
        self.db.commit()
        return lst

    def from_my_lists(self):
        return sorted((i["title"], i["year"], i["poster_path"]) for i in discover._get_missing_from_lists(
            self.db, {"movie": set(), "series": set()}, "all", self.ann))

    def test_from_my_lists_keeps_its_titles(self):
        for kind, fetch in (("letterboxd", "fetch_letterboxd_rss"), ("trakt", "fetch_trakt_list")):
            with self.subTest(kind):
                self.db.query(mdb.ListSubscription).delete()
                self.db.query(mdb.ListItem).delete()
                lst = self.make(kind)
                for n in (1, 2):
                    self.db.add(mdb.ListItem(list_id=lst.id, tmdb_id=n, media_type="movie", title=f"Film {n}",
                                             year="1999", poster_path=f"/{n}.jpg"))
                self.db.commit()
                before = self.from_my_lists()
                self.assertEqual(2, len(before))
                read = [{"tmdb_id": n, "title": f"Film {n}", "media_type": "movie"} for n in (1, 2, 3)]
                with mock.patch.object(lists, fetch, return_value=lists.ListFetch(read)):
                    lists.refresh_list(lst, self.db, tmdb=self.tmdb)
                self.assertEqual(before, self.from_my_lists())     # the new one waits for its poster
                self.assertEqual(3, self.db.query(mdb.ListItem).count())

    def test_a_poster_tmdb_gives_replaces_the_old_one_and_a_title_that_left_goes(self):
        lst = self.make("letterboxd")
        for n in (1, 2):
            self.db.add(mdb.ListItem(list_id=lst.id, tmdb_id=n, media_type="movie", title="F", poster_path="/old.jpg"))
        self.db.commit()
        self.tmdb.get_movie_details.return_value = {"title": "Film 1", "year": 2001, "poster_path": "/new.jpg"}
        with mock.patch.object(lists, "fetch_letterboxd_rss",
                               return_value=[{"tmdb_id": 1, "title": "Film 1", "media_type": "movie"}]):
            lists.refresh_list(lst, self.db, tmdb=self.tmdb)
        self.assertEqual([(1, "/new.jpg")], [(i.tmdb_id, i.poster_path) for i in self.db.query(mdb.ListItem)])

    def test_radarrs_service_only_tags_films(self):
        lst = self.make("imdb_rss", "https://www.imdb.com/list/ls055592025/")
        self.db.add_all([mdb.Series(tmdb_id=603, title="Some Show", source="sonarr", tags=[]),
                         mdb.Movie(tmdb_id=604, title="Reloaded", source="radarr", tags=[])])
        self.db.commit()
        answer = mock.Mock()
        answer.json.return_value = [{"ImdbId": "tt0133093", "TmdbId": 603, "Title": "The Matrix", "Year": 1999},
                                    {"ImdbId": "tt0234215", "TmdbId": 604, "Title": "Reloaded", "Year": 2003}]
        with mock.patch.object(lists, "_fetch_imdb_graphql_list", return_value=lists.ListFetch([])), \
                mock.patch.object(lists.requests, "get", return_value=answer):
            lists.refresh_list(lst, self.db, tmdb=self.tmdb)
        self.assertEqual([], self.db.query(mdb.Series).one().tags)
        self.assertEqual(["Best"], self.db.query(mdb.Movie).one().tags)


if __name__ == "__main__":
    unittest.main()
