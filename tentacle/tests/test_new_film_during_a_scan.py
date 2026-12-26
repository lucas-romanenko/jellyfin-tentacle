"""A film imported while Jellyfin scans its library is told to Jellyfin by its folder.

An import during a scan asks for no scan of its own (#961): one follows the
running one. On a large library a scan takes half an hour, Jellyfin watches no
folders while it runs, and it may have passed the film's folder already: the
film was listed after that scan or the one after it. Jellyfin reads a path it
is told (/Library/Media/Updated) a minute later, during a scan too.
"""
import unittest
from unittest import mock

import services.jellyfin as jellyfin
from services.jellyfin import JellyfinService, jellyfin_folder

FILM = "/data/media/movies/Heat (1995)/Heat (1995) 1080p.mkv"


class TheFolderAsJellyfinSeesIt(unittest.TestCase):

    def test_another_mount_of_the_same_disk(self):
        self.assertEqual("/media/movies/Heat (1995)", jellyfin_folder(FILM, ["/media/vod-movies", "/media/movies"]))

    def test_the_same_path_in_both(self):
        self.assertEqual("/data/media/movies/Heat (1995)", jellyfin_folder(FILM, ["/data/media/movies/", "/mnt/movies"]))

    def test_the_library_is_a_folder_higher(self):
        self.assertEqual("/media/movies/Heat (1995)", jellyfin_folder(FILM, ["/media"]))

    def test_windows_on_either_side(self):
        self.assertEqual("/media/Movies/Heat (1995)", jellyfin_folder("D:\\Movies\\Heat (1995)\\Heat.mkv", ["/media/Movies"]))
        self.assertEqual("E:\\Movies\\Heat (1995)", jellyfin_folder("/data/Movies/Heat (1995)/Heat.mkv", ["E:\\Movies"]))

    def test_nothing_in_common_or_two_that_fit(self):
        self.assertIsNone(jellyfin_folder(FILM, ["/mnt/films"]))
        self.assertIsNone(jellyfin_folder(FILM, ["/a/movies", "/b/movies"]))
        for nothing in (None, "", "Heat.mkv", "/Heat.mkv"):
            self.assertIsNone(jellyfin_folder(nothing, ["/media/movies"]))
        self.assertIsNone(jellyfin_folder(FILM, []))


class WhatJellyfinIsTold(unittest.TestCase):

    def service(self, libraries):
        jf = JellyfinService("http://jf", "k", "u")
        self.told = []
        jf._get = lambda path, params=None, **k: libraries if path == "/Library/VirtualFolders" else None
        jf._post = lambda path, body=None, **k: self.told.append((path, body)) or True
        return jf

    def test_the_folder_in_the_film_library_only(self):
        jf = self.service([{"CollectionType": "tvshows", "Locations": ["/tv/media/movies"]},
                           {"CollectionType": "movies", "Locations": ["/media/vod-movies", "/media/movies"]}])
        self.assertTrue(jf.notify_film_folder(FILM))
        self.assertEqual([("/Library/Media/Updated",
                           {"Updates": [{"Path": "/media/movies/Heat (1995)", "UpdateType": "Created"}]})], self.told)

    def test_nothing_when_no_library_fits_or_jellyfin_does_not_answer(self):
        for libraries in ([{"CollectionType": "movies", "Locations": ["/films"]}], [], None):
            self.assertFalse(self.service(libraries).notify_film_folder(FILM))
            self.assertEqual([], self.told)


class TheWebhook(unittest.TestCase):

    def run_it(self, event, stats, notify=None):
        """radarr_webhook's pass for one film, up to its lists."""
        import tempfile
        from pathlib import Path
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from models.database import Base, Movie
        from routers import radarr
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = create_engine(f"sqlite:///{Path(tmp.name) / 't.db'}")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        db.add(Movie(tmdb_id=949, title="Heat", source="radarr", radarr_path=FILM, tags=[]))
        db.commit()
        db.close()
        told = []
        payload = {"eventType": event, "isUpgrade": False, "movie": {"tmdbId": 949, "title": "Heat"}}
        started = []
        with mock.patch("models.database.SessionLocal", Session), \
                mock.patch.object(radarr, "scan_radarr_library", lambda db: stats), \
                mock.patch.object(radarr, "_check_webhook_auth", lambda *a: None), \
                mock.patch.object(jellyfin.JellyfinService, "notify_film_folder",
                                  lambda s, p: told.append(p) or (notify() if notify else True)), \
                mock.patch("threading.Thread", lambda target=None, args=(), kwargs=None, **k:
                           started.append((target, args, kwargs or {})) or mock.Mock()):
            db = Session()
            radarr.radarr_webhook(payload, mock.Mock(), db)
            db.close()
            for target, args, kwargs in started:
                target(*args, **kwargs)
        return told

    def test_told_when_the_scan_has_to_wait(self):
        self.assertEqual([FILM], self.run_it("Download", {"new": 1, "jellyfin_scan_waits": True}))

    def test_not_told_when_its_own_scan_started(self):
        self.assertEqual([], self.run_it("Download", {"new": 1}))
        self.assertEqual([], self.run_it("Download", None))

    def test_a_failure_does_not_stop_the_import(self):
        def broken():
            raise RuntimeError("no answer")
        self.assertEqual([FILM], self.run_it("Download", {"jellyfin_scan_waits": True}, broken))


if __name__ == "__main__":
    unittest.main()
