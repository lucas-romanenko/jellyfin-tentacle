"""A show's download date without the Download webhook.

"Downloaded TV" sorts by downloaded_at. The webhook sets it for each imported
episode; the scan only filled an empty one, and with the day the show was
ADDED to Sonarr. So an import whose webhook never came (Tentacle was down or
updating, Sonarr's connection was off) left the show where it was. On a live
install 10 of 56 downloaded shows were too old: one said March, with episodes
imported in September. Films were right: the Radarr scan reads the file's own
date. The Sonarr scan now reads the newest import from Sonarr's history.

Run from the tentacle/ directory:  python tests/hermetic.py discover -s tests
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from hermetic import no_tmdb
from test_downloaded_at_ordering import _db

ADDED = "2026-03-31T17:26:00Z"
IMPORTED = datetime(2026, 9, 22, 14, 25)


class Answer:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class Sonarr:
    """Sonarr behind the real SonarrService: the scan's own calls."""
    def __init__(self, shows, history, episode_files=()):
        self.shows, self.history, self.episode_files = shows, history, list(episode_files)
        self.asked = []

    def get(self, url, params=None, timeout=None, **kw):
        path = url.split("/api/v3", 1)[1]
        if path == "/history/since":
            self.asked.append(params["date"])
            if isinstance(self.history, Exception):
                raise self.history
            return Answer(self.history)
        if path == "/series":
            return Answer(self.shows)
        if path == "/episodefile":
            return Answer(self.episode_files)
        return Answer([])


def show(sid=11, tmdb=7):
    return {"id": sid, "tmdbId": tmdb, "tvdbId": tmdb, "title": f"Show {tmdb}", "path": f"/tv/Show {tmdb}",
            "added": ADDED, "monitorNewItems": "none", "statistics": {"episodeFileCount": 3}}


def imported(when, sid=11, kind="downloadFolderImported"):
    return {"seriesId": sid, "eventType": kind, "date": when.strftime("%Y-%m-%dT%H:%M:%SZ")}


class DownloadDateFromHistory(unittest.TestCase):
    def setUp(self):
        no_tmdb(self)
        import services.sonarr as sonarr
        sonarr._imports_read_at.clear()
        self.addCleanup(sonarr._imports_read_at.clear)
        self.db = _db()

    def scan(self, fake):
        import services.sonarr as sonarr
        with mock.patch.object(sonarr.requests, "Session") as session, \
                mock.patch.object(sonarr, "emit_library_event", lambda *a, **k: None):
            session.return_value.get = fake.get
            session.return_value.headers = {}
            sonarr.scan_sonarr_library(self.db)
        self.db.commit()

    def add(self, downloaded_at, source="sonarr", **kw):
        from models.database import Series
        self.db.add(Series(tmdb_id=7, title="Show 7", source=source, sonarr_path="/tv/Show 7",
                           date_added=datetime(2026, 3, 31, 17, 26), downloaded_at=downloaded_at, **kw))
        self.db.commit()

    def date(self):
        from models.database import Series
        self.db.expire_all()
        return self.db.query(Series).filter_by(tmdb_id=7).one().downloaded_at

    def test_an_import_whose_webhook_never_came_moves_the_date(self):
        self.add(datetime(2026, 3, 31, 17, 26))
        older = IMPORTED - timedelta(days=9)
        self.scan(Sonarr([show()], [imported(older), imported(IMPORTED), imported(older)]))
        self.assertEqual(self.date(), IMPORTED)

    def test_a_show_seen_for_the_first_time_gets_its_import_not_the_day_it_was_added(self):
        self.scan(Sonarr([show()], [imported(IMPORTED)]))
        self.assertEqual(self.date(), IMPORTED)

    def test_a_later_date_stays(self):
        webhook = IMPORTED + timedelta(minutes=2)
        self.add(webhook)
        self.scan(Sonarr([show()], [imported(IMPORTED)]))
        self.assertEqual(self.date(), webhook)

    def test_another_shows_import_and_other_events_dont_count(self):
        before = datetime(2026, 3, 31, 17, 26)
        self.add(before)
        self.scan(Sonarr([show()], [imported(IMPORTED, sid=12), imported(IMPORTED, kind="grabbed")]))
        self.assertEqual(self.date(), before)

    def test_sonarr_not_answering_changes_nothing_and_the_year_is_read_next_time(self):
        before = datetime(2026, 3, 31, 17, 26)
        self.add(before)
        self.scan(Sonarr([show()], OSError("down")))
        self.assertEqual(self.date(), before)
        again = Sonarr([show()], [imported(IMPORTED)])
        self.scan(again)
        self.assertEqual(self.date(), IMPORTED)
        self.assertLess(datetime.strptime(again.asked[0], "%Y-%m-%dT%H:%M:%SZ"),
                        datetime.utcnow() - timedelta(days=360))

    def test_the_next_scan_reads_only_what_is_new(self):
        self.add(datetime(2026, 3, 31, 17, 26))
        fake = Sonarr([show()], [imported(IMPORTED)])
        self.scan(fake)
        self.scan(fake)
        self.assertGreater(datetime.strptime(fake.asked[1], "%Y-%m-%dT%H:%M:%SZ"),
                           datetime.utcnow() - timedelta(days=2))

    def test_a_vod_show_with_only_stream_files_gets_no_download_date(self):
        self.add(None, source="provider_1", strm_path="/media/vod/shows/Show 7")
        strm = {"path": "/media/vod/shows/Show 7/Season 01/S01E01.strm", "relativePath": "Season 01/S01E01.strm"}
        self.scan(Sonarr([show()], [imported(IMPORTED)], [strm] * 3))
        self.assertIsNone(self.date())


if __name__ == "__main__":
    unittest.main()
