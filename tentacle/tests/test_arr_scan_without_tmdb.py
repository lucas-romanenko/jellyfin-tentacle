"""A library scan goes on when TMDB can't be reached.

A Sonarr or Radarr webhook scans the library first and then gives the
download its date, tags, playlists and notification. The scan asks TMDB for
details of any title that lacks some (a show made for no known streaming
service is asked about at every scan, kept for 7 days), and one connection
error ended all of it: the new episode was nowhere, and nothing tried again.
A timeout or a 5xx was already survived.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime
from unittest import mock

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from tmp_dirs import temp_dir

OTHER = {"id": 1, "tmdbId": 3763, "tvdbId": 1, "title": "No Service", "year": 1991, "path": "/tv/No Service",
         "statistics": {"episodeFileCount": 3}}
MINE = {"id": 2, "tmdbId": 310890, "tvdbId": 2, "title": "My Show", "year": 2026, "path": "/tv/My Show",
        "statistics": {"episodeFileCount": 10}}
FRESH = {"id": 3, "tmdbId": 555, "tvdbId": 3, "title": "New Show", "year": 2026, "path": "/tv/New Show",
         "statistics": {"episodeFileCount": 1}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)
        engine = create_engine(f"sqlite:///{self.tmp}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.maker = sessionmaker(bind=engine)
        self.db = self.maker()
        self.addCleanup(self.db.close)
        for k, v in (("sonarr_url", "http://sonarr"), ("sonarr_api_key", "k"), ("radarr_url", "http://radarr"),
                     ("radarr_api_key", "k"), ("data_dir", self.tmp)):
            mdb.set_setting(self.db, k, v)
        self.asked = []

        def get(session, url, **kw):
            if "themoviedb" not in url:
                raise AssertionError(url)
            self.asked.append(url)
            raise requests.ConnectionError("Name or service not known")
        for p in (mock.patch.object(requests.Session, "get", get),
                  mock.patch("services.tmdb.get_tmdb_token", lambda db: "token")):
            p.start()
            self.addCleanup(p.stop)


class SonarrScan(Base):
    def scan(self, shows, **kw):
        from services import sonarr
        with mock.patch.object(sonarr.SonarrService, "get_all_series", lambda s: shows), \
             mock.patch.object(sonarr, "_import_dates", lambda *a: {}), \
             mock.patch.object(sonarr, "_push_series_tags", lambda db, stats: None), \
             mock.patch.object(sonarr, "_dismiss_strm_only_duplicates", lambda *a: 0):
            return sonarr.scan_sonarr_library(self.db, **kw)

    def add(self, *shows):
        for s in shows:
            self.db.add(mdb.Series(tmdb_id=s["tmdbId"], title=s["title"], source="sonarr", sonarr_path=s["path"],
                                   poster_path="/p.jpg", tags=[], date_added=datetime(2026, 1, 1),
                                   source_tag=None if s is OTHER else "Netflix"))
        self.db.commit()

    def test_a_known_show_gets_its_follow_up_when_another_shows_lookup_fails(self):
        self.add(OTHER, MINE)
        ran = []
        stats = self.scan([OTHER, MINE], follow_up=lambda: ran.append(1))
        self.assertEqual([1], ran)
        self.assertEqual(0, stats["new"])

    def test_a_new_show_is_recorded_now_and_its_details_are_asked_for_again(self):
        self.assertEqual(1, self.scan([FRESH])["new"])
        row = self.db.query(mdb.Series).filter_by(tmdb_id=555).one()
        self.assertEqual("New Show", row.title)
        self.assertIsNone(row.poster_path)
        n = len(self.asked)
        self.scan([FRESH])
        self.assertGreater(len(self.asked), n)

    def test_unreachable_is_found_out_once_per_scan(self):
        self.scan([dict(FRESH, id=i, tmdbId=600 + i, title=f"Show {i}") for i in range(20)])
        self.assertEqual(1, len(self.asked))
        self.assertEqual(20, self.db.query(mdb.Series).count())

    def test_a_show_only_tmdb_can_name_keeps_its_row(self):
        # Sonarr lists it without a TMDB id: "couldn't ask" isn't "no such show" (#795)
        self.add(MINE, OTHER)
        self.scan([dict(OTHER, tmdbId=0), MINE])
        self.assertEqual({3763, 310890}, {r.tmdb_id for r in self.db.query(mdb.Series)})


class RadarrScan(Base):
    def test_a_known_film_gets_its_date_when_another_films_lookup_fails(self):
        from services import radarr
        film = lambda i: {"id": i, "tmdbId": i, "title": f"Film {i}", "year": 2020, "hasFile": True, "path": f"/m/{i}",
                          "movieFile": {"path": f"/m/{i}/f.mkv", "dateAdded": "2026-12-25T10:00:00Z"}}
        for i, tag in ((1, None), (2, "Netflix")):
            self.db.add(mdb.Movie(tmdb_id=i, title=f"Film {i}", source="radarr", radarr_path=f"/m/{i}/f.mkv",
                                  poster_path="/p.jpg", tags=[], source_tag=tag, date_added=datetime(2026, 1, 1)))
        self.db.commit()
        with mock.patch.object(radarr.RadarrService, "get_all_movies", lambda s: [film(1), film(2), film(3)]):
            stats = radarr.scan_radarr_library(self.db)
        self.assertEqual(1, stats["new"])
        self.assertEqual({datetime(2026, 12, 25, 10)}, {m.downloaded_at for m in self.db.query(mdb.Movie)})
        self.assertEqual(1, len(self.asked))


if __name__ == "__main__":
    unittest.main()
