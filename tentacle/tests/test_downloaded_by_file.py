"""A film or show with a real file counts as downloaded, also when Radarr/Sonarr doesn't list it (#1042).

"Downloaded Movies" / "Downloaded TV" only held titles Radarr/Sonarr list a
file for, so films copied in by hand, loose files and seasons Sonarr didn't
recognise were missing (on a live install 353 of 821 films on disk). The file
decides now, for the tag only: an item with a TMDB id and a real (not .strm)
file, in a Jellyfin library that already holds a tracked download, gets it.
No row, no download date: nothing that deletes or resolves sees these titles.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_downloaded_by_file.py"
"""
from datetime import datetime

from models.database import Movie, Series
from test_stale_download_tags import Server as _Server
from test_tag_push_rules import _Db

MOVIES, TV = "Downloaded Movies", "Downloaded TV"
LIBS = [{"Name": "Movies", "Locations": ["/media/movies"]},
        {"Name": "TV", "Locations": ["/media/tv/"]},
        {"Name": "Recordings", "Locations": ["/media/recordings"]},
        {"Name": "VOD", "Locations": ["/media/vod"]}]


class Server(_Server):
    def __init__(self):
        super().__init__()
        self.libraries = LIBS

    def film(self, item_id, tmdb, path, tags):
        super().film(item_id, tmdb, path, tags)

    def show(self, item_id, tmdb, files, tags, folder=None):
        super().show(item_id, tmdb, files, tags)
        self.paths[item_id] = folder

    def service(self):
        jf = super().service()
        get = jf._get

        def _get(path, params=None):
            if path == "/Library/VirtualFolders":
                return self.libraries
            item = get(path, params)
            if isinstance(item, dict) and item.get("Id") in self.paths:
                item["Path"] = self.paths[item["Id"]]
            return item
        jf._get = _get
        return jf


class DownloadedByFile(_Db):
    def setUp(self):
        super().setUp()
        self.server = Server()
        # A tracked download in each library: Movies and TV hold downloads
        self.row(Movie, 1, downloaded_at=datetime(2026, 12, 1), tags=[MOVIES], source="radarr")
        self.server.film("tracked", 1, "/media/movies/Tracked (2020)/Tracked.mkv", [MOVIES])
        self.row(Series, 2, downloaded_at=datetime(2026, 12, 1), tags=[TV], source="sonarr")
        self.server.show("tracked-show", 2, ["/media/tv/Tracked/S01E01.mkv"], [TV],
                         folder="/media/tv/Tracked")

    def row(self, model, tmdb, **kw):
        self.db.add(model(tmdb_id=tmdb, title="x", **{"source": "provider_1", "tags": [], **kw}))
        self.db.commit()

    def test_a_loose_film_on_disk_gets_the_tag(self):
        self.server.film("loose", 949, "/media/movies/Heat.1995.mkv", ["heist"])
        self.push()
        self.assertEqual(["heist", MOVIES], self.server.tags("loose"))
        self.assertEqual(0, self.push()["written"], "a second run writes nothing")
        self.assertIsNone(self.db.query(Movie).filter(Movie.tmdb_id == 949).first(),
                          "only the tag: no row that anything could delete or resolve")

    def test_a_show_with_one_real_episode_gets_it(self):
        self.server.show("bones", 1911, ["/media/tv/Bones/1.strm", "/media/tv/Bones/2.mkv"], [],
                         folder="/media/tv/Bones")
        self.push()
        self.assertEqual([TV], self.server.tags("bones"))

    def test_streams_stay_out(self):
        self.server.film("strm", 949, "/media/movies/Heat (1995)/Heat.STRM", [])
        self.server.show("bones", 1911, ["/media/tv/Bones/1.strm"], [], folder="/media/tv/Bones")
        self.push()
        self.assertEqual([], self.server.tags("strm"))
        self.assertEqual([], self.server.tags("bones"))

    def test_a_library_without_a_tracked_download_stays_out(self):
        self.server.film("rec", 949, "/media/recordings/Heat/Heat.ts", [])
        self.server.film("vod", 950, "/media/vod/Other.mkv", [])
        self.server.film("sibling", 951, "/media/movies-old/Other.mkv", [])
        self.push()
        for item in ("rec", "vod", "sibling"):
            self.assertEqual([], self.server.tags(item), item)

    def test_no_tmdb_id_stays_out(self):
        self.server.film("nameless", None, "/media/movies/Home video.mkv", [])
        self.push()
        self.assertEqual([], self.server.tags("nameless"))

    def test_unknown_changes_nothing(self):
        self.server.film("no-path", 949, None, [])
        self.server.show("silent", 1911, None, [], folder="/media/tv/Silent")
        self.server.show("empty", 1912, [], [], folder="/media/tv/Empty")
        self.push()
        for item in ("no-path", "silent", "empty"):
            self.assertEqual([], self.server.tags(item), item)

    def test_a_listing_cut_short_or_no_libraries_changes_nothing(self):
        self.server.film("loose", 949, "/media/movies/Heat.mkv", [])
        self.server.libraries = None
        self.push()
        self.assertEqual([], self.server.tags("loose"))
        self.server.libraries = LIBS
        self.server.complete = False
        self.push()
        self.assertEqual([], self.server.tags("loose"))

    def test_the_tag_push_doesnt_take_it_off_a_real_file_again(self):
        """A row that isn't downloaded, whose one item is a real file: the push
        took Tentacle's tags it lacks off, so the two passes would flip it each run."""
        self.row(Movie, 949, tags=["Netflix Movies"])
        self.server.film("loose", 949, "/media/movies/Heat.mkv", ["Netflix Movies", MOVIES])
        self.assertEqual(0, self.push()["written"])
        self.assertEqual(["Netflix Movies", MOVIES], self.server.tags("loose"))

    def test_a_stream_still_loses_it(self):
        """#1038 still holds next to this."""
        self.row(Movie, 949)
        self.server.film("strm", 949, "/media/vod/Heat (1995)/Heat.strm", [MOVIES])
        self.push()
        self.assertEqual([], self.server.tags("strm"))


class PickerSaysWhatThePlaylistHolds(_Db):
    def test_count_and_wording(self):
        from models.database import set_setting
        from routers.smartlists import _compute_auto_playlists
        self.db.add(Movie(tmdb_id=1, title="x", source="radarr", tags=[MOVIES]))
        self.db.commit()
        by_key = {p["key"]: p for p in _compute_auto_playlists(self.db)}
        self.assertEqual(1, by_key["builtin:downloaded_movies"]["item_count"], "before the first pass")
        set_setting(self.db, "downloaded_on_disk_movies", "221")
        set_setting(self.db, "downloaded_on_disk_tv", "72")
        by_key = {p["key"]: p for p in _compute_auto_playlists(self.db)}
        self.assertEqual(221, by_key["builtin:downloaded_movies"]["item_count"])
        self.assertEqual(72, by_key["builtin:downloaded_tv"]["item_count"])
        self.assertNotIn("Radarr", by_key["builtin:downloaded_movies"]["origin"])

    def test_the_pass_saves_the_count(self):
        from models.database import get_setting
        server = Server()
        self.db.add(Movie(tmdb_id=1, title="x", source="radarr", tags=[MOVIES],
                          downloaded_at=datetime(2026, 12, 1)))
        self.db.commit()
        server.film("tracked", 1, "/media/movies/T/T.mkv", [MOVIES])
        server.film("loose", 949, "/media/movies/Heat.mkv", [])
        server.film("strm", 950, "/media/movies/X.strm", [MOVIES])
        from services.jellyfin import sync_owned_tags
        sync_owned_tags(self.db, server.service())
        self.assertEqual("2", get_setting(self.db, "downloaded_on_disk_movies"))


if __name__ == "__main__":
    import unittest
    unittest.main()
