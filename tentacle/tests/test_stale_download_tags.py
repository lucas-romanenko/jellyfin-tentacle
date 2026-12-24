"""A title that is only a stream loses a "Downloaded ..." tag left on it.

One show in two folders ("Bones" and "Bones (2005)"), or a film as a stream and
a file, is two Jellyfin items with one TMDB id, and the tag push only ever adds
to those (#180). When the download went, its tag stayed on the stream for good:
on a live library 33 show folders and 2 films with nothing but .strm files were
listed under Downloaded TV / Downloaded Movies.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_stale_download_tags.py"
"""
from datetime import datetime

from models.database import Movie, Series
from test_tag_push_rules import FakeServer, _Db

MOVIES, TV = "Downloaded Movies", "Downloaded TV"


class Server(FakeServer):
    """Also lists paths, and each show's episodes."""

    def __init__(self):
        super().__init__()
        self.paths, self.episodes, self.complete = {}, {}, True

    def film(self, item_id, tmdb, path, tags):
        self.add("Movie", item_id, tmdb, "Heat", 1995, tags)
        self.paths[item_id] = path

    def show(self, item_id, tmdb, files, tags):
        self.add("Series", item_id, tmdb, "Bones", 2005, tags)
        self.episodes[item_id] = files

    def service(self):
        jf = super().service()
        listing, get = jf._fetch_all_items, jf._get
        jf._fetch_all_items_checked = lambda media_type="Movie", **k: (
            [dict(i, Path=self.paths.get(i["Id"])) for i in listing(media_type)], self.complete)

        def _get(path, params=None):
            if path == "/Items" and (params or {}).get("ParentId"):
                files = self.episodes[params["ParentId"]]
                if files is None:
                    return None     # Jellyfin didn't answer
                return {"Items": [{"Path": f} for f in files], "TotalRecordCount": len(files)}
            return get(path, params)
        jf._get = _get
        return jf


class StaleDownloadTags(_Db):
    def setUp(self):
        super().setUp()
        self.server = Server()

    def row(self, model, tmdb, **kw):
        self.db.add(model(tmdb_id=tmdb, title="x", **{"source": "provider_1", "tags": [], **kw}))
        self.db.commit()

    def test_the_stream_loses_it_and_the_file_keeps_it(self):
        self.row(Movie, 949)
        self.server.film("strm", 949, "/media/vod/movies/Heat (1995)/Heat (1995).strm", [MOVIES, "heist"])
        self.server.film("mkv", 949, "/media/movies/Heat (1995)/Heat.mkv", [MOVIES])
        self.assertEqual(1, self.push()["written"])
        self.assertEqual(["heist"], self.server.tags("strm"))
        self.assertEqual([MOVIES], self.server.tags("mkv"))
        self.assertEqual(0, self.push()["written"], "a second run writes nothing")

    def test_a_show_of_streams_loses_it_in_both_folders(self):
        self.row(Series, 1911)
        self.server.show("a", 1911, ["/s/Bones/1.strm", "/s/Bones/2.strm"], [TV, "fbi"])
        self.server.show("b", 1911, ["/s/Bones (2005)/1.STRM"], [TV])
        self.push()
        self.assertEqual(["fbi"], self.server.tags("a"))
        self.assertEqual([], self.server.tags("b"))

    def test_one_real_episode_keeps_it(self):
        self.row(Series, 1911)
        self.server.show("a", 1911, ["/s/Bones/1.strm", "/s/Bones/2.mkv"], [TV])
        self.server.show("b", 1911, ["/s/Bones (2005)/1.strm"], ["fbi"])
        self.push()
        self.assertEqual([TV], self.server.tags("a"))

    def test_unknown_changes_nothing(self):
        self.row(Series, 1911)
        self.server.show("silent", 1911, None, [TV])
        self.server.show("empty", 1911, [], [TV])
        self.server.show("no-path", 1911, [None], [TV])
        self.push()
        for item in ("silent", "empty", "no-path"):
            self.assertEqual([TV], self.server.tags(item), item)

    def test_a_listing_cut_short_changes_nothing(self):
        self.row(Movie, 949)
        self.server.film("a", 949, "/v/Heat.strm", [MOVIES])
        self.server.film("b", 949, "/v2/Heat.strm", [MOVIES])
        self.server.complete = False
        self.push()
        self.assertEqual([MOVIES], self.server.tags("a"))

    def test_a_row_that_is_downloaded_keeps_it(self):
        self.row(Movie, 949, downloaded_at=datetime(2026, 12, 21), tags=[MOVIES])
        self.server.film("a", 949, "/v/Heat.strm", [MOVIES])
        self.server.film("b", 949, "/m/Heat.mkv", [MOVIES])
        self.push()
        self.assertEqual([MOVIES], self.server.tags("a"))


if __name__ == "__main__":
    import unittest
    unittest.main()
