"""Not while someone is watching it (#1242).

"Get a better copy" and the duplicates rule resolve pairs on their own. When
they deleted the .strm of a film someone was watching, the picture kept
playing, Jellyfin's scan removed the item, and every position report after
that failed (FOREIGN KEY constraint failed): the user's place was lost.

Now a pair whose film, or any episode of whose show, is a Jellyfin session's
NowPlayingItem (paused too) waits for a later run; sessions that can't be
read: wait as well; a session that never closes holds it a day at most. A
person's Keep Downloaded / Keep VOD on the Duplicates page is not affected.
Jellyfin, Radarr and Sonarr are fakes; no provider is contacted.

Run from tentacle/:  python -m unittest tests.test_duplicates_playing
"""
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from models.database import DeletionLog, Duplicate, Setting
from tests import test_better_copy as bc
from tests import test_duplicates_rule as rule
from tests.test_better_copy import setUpModule, tearDownModule  # noqa: F401  (quiet logs)


class FakeJellyfinHttp:
    """Jellyfin's /Sessions and /Items, as requests.Session.request sees them."""

    def __init__(self, sessions=None, items=(), fail=False):
        self.sessions = sessions if sessions is not None else []
        self.items = {i["Id"]: i for i in items}
        self.fail = fail
        self.calls = []

    def __call__(self, method, url, params=None, **kw):
        path = url.split("://", 1)[1].split("/", 1)[1]
        self.calls.append((method, path))
        if path == "Sessions":
            if self.fail:
                return SimpleNamespace(status_code=500, json=lambda: {},
                                       raise_for_status=mock.Mock(side_effect=OSError("500")))
            data = self.sessions
        elif path == "Items":
            ids = (params or {}).get("Ids", "").split(",")
            data = {"Items": [self.items[i] for i in ids if i in self.items]}
        else:
            raise AssertionError(f"unexpected Jellyfin call {method} {path}")
        return SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)


def watching(item_id, **extra):
    return {"Id": "s1", "UserName": "Sam", "NowPlayingItem": {"Id": item_id, **extra}}


class ReadingSessions(unittest.TestCase):
    def jf(self, http):
        return SimpleNamespace(url="http://jf", session=SimpleNamespace(
            get=lambda url, params=None, timeout=None: http("GET", url, params=params)))

    def test_a_film_by_its_tmdb_id_and_an_episode_by_its_shows(self):
        from services.duplicates_auto import playing_titles
        http = FakeJellyfinHttp(
            sessions=[watching("m1"), watching("e1", SeriesId="sh1", Type="Episode"), {"Id": "idle"}],
            items=[{"Id": "m1", "Type": "Movie", "ProviderIds": {"Tmdb": "1"}},
                   {"Id": "e1", "Type": "Episode", "ProviderIds": {"Tmdb": "999"}},
                   {"Id": "sh1", "Type": "Series", "ProviderIds": {"Tmdb": "5"}}])
        self.assertEqual({("movie", 1), ("series", 5)}, playing_titles(self.jf(http)))

    def test_nobody_watching_reads_only_the_sessions(self):
        from services.duplicates_auto import playing_titles
        http = FakeJellyfinHttp(sessions=[{"Id": "idle"}])
        self.assertEqual(set(), playing_titles(self.jf(http)))
        self.assertEqual([("GET", "Sessions")], http.calls)

    def test_sessions_that_cant_be_read_raise(self):
        from services.duplicates_auto import playing_titles
        with self.assertRaises(Exception):
            playing_titles(self.jf(FakeJellyfinHttp(fail=True)))


class BetterCopy(bc._Base):
    """The case reported: the download lands while the stream is on the TV."""

    def setUp(self):
        super().setUp()
        self.strm = self.stream_film()
        self.ask(self.admin)
        self.mkv = self.download_lands()

    def jellyfin(self, http):
        for k, v in (("jellyfin_url", "http://jf"), ("jellyfin_api_key", "k")):
            self.db.add(Setting(key=k, value=v))
        self.db.commit()
        mock.patch("requests.Session.request", http).start()

    def playing(self, titles):
        return mock.patch("services.duplicates_auto._Facts._read_playing", lambda facts: set(titles))

    def resolution(self):
        self.db.expire_all()
        return self.db.query(Duplicate).one().resolution

    def test_the_stream_stays_while_its_film_plays(self):
        from services import better_copy
        self.jellyfin(FakeJellyfinHttp(sessions=[watching("strm-item")],
                                       items=[{"Id": "strm-item", "Type": "Movie", "ProviderIds": {"Tmdb": "1"}}]))
        better_copy.run(self.db)
        self.assertTrue(self.strm.exists())
        self.assertEqual("pending", self.resolution())
        self.assertEqual(0, self.db.query(DeletionLog).count())
        self.assertEqual("searching", better_copy.state(self.db, 1)["state"])

    def test_sessions_that_cant_be_read_delete_nothing(self):
        from services import better_copy
        self.jellyfin(FakeJellyfinHttp(fail=True))
        self.assertEqual(0, better_copy.settle(self.db))
        self.assertTrue(self.strm.exists())
        self.assertEqual("pending", self.resolution())

    def test_once_nobody_watches_the_next_run_takes_it(self):
        from services import better_copy
        with self.playing({("movie", 1)}):
            self.assertEqual(0, better_copy.settle(self.db))
        self.assertTrue(self.strm.exists())
        with self.playing(set()):
            self.assertEqual(1, better_copy.settle(self.db))
        self.assertFalse(self.strm.exists())
        self.assertTrue(self.mkv.exists())
        self.assertEqual("keep_radarr", self.resolution())
        self.assertEqual(0, self.db.query(Setting).filter(Setting.key.like("duplicates_playing:%")).count())

    def test_another_film_playing_doesnt_hold_it(self):
        from services import better_copy
        with self.playing({("movie", 2), ("series", 1)}):
            self.assertEqual(1, better_copy.settle(self.db))
        self.assertFalse(self.strm.exists())

    def test_a_session_that_never_closes_holds_it_a_day_at_most(self):
        from services import better_copy, duplicates_auto
        with self.playing({("movie", 1)}):
            self.assertEqual(0, better_copy.settle(self.db))
            dup = self.db.query(Duplicate).one()
            key = f"duplicates_playing:{dup.id}"
            first = datetime.fromisoformat(self.db.query(Setting).filter_by(key=key).one().value)
            self.db.query(Setting).filter_by(key=key).one().value = (first - timedelta(hours=23)).isoformat()
            self.db.commit()
            self.assertEqual(0, better_copy.settle(self.db))
            self.db.query(Setting).filter_by(key=key).one().value = (
                first - duplicates_auto.PLAYING_HOLD_MAX).isoformat()
            self.db.commit()
            self.assertEqual(1, better_copy.settle(self.db))
        self.assertFalse(self.strm.exists())

    def test_the_duplicates_page_still_resolves_at_once(self):
        from routers.duplicates import _resolve
        with self.playing({("movie", 1)}):
            _resolve(self.db.query(Duplicate).one(), "keep_radarr", self.db)
        self.assertFalse(self.strm.exists())


class Rule(rule._Base):
    def playing(self, titles):
        return mock.patch("services.duplicates_auto._Facts._read_playing", lambda facts: set(titles))

    def test_download_first_waits_while_the_film_plays(self):
        self.set("duplicates_rule", "download")
        strm, mkv = self.film(1, "Heat")
        with self.playing({("movie", 1)}):
            out = self.run_rule()
        d = self.decision(out, 1)
        self.assertEqual("skip", d["action"])
        self.assertIn("watching", d["why"])
        self.assertTrue(strm.exists())
        self.assertEqual("pending", self.dup(1).resolution)
        with self.playing(set()):
            self.run_rule()
        self.assertFalse(strm.exists())

    def test_any_episode_of_a_show_holds_the_show(self):
        self.set("duplicates_rule", "download")
        season, _ = self.show(6, "Tides")
        with self.playing({("series", 6)}):
            self.run_rule()
        self.assertEqual(3, len(list(season.glob("*.strm"))))
        self.assertEqual("pending", self.dup(6).resolution)

    def test_stream_first_doesnt_delete_a_download_being_watched(self):
        self.set("duplicates_rule", "stream")
        strm, mkv = self.film(1, "Heat")
        self.played = {"heat.mkv"}
        with self.playing({("movie", 1)}):
            out = self.run_rule()
        self.assertEqual("skip", self.decision(out, 1)["action"])
        self.assertEqual([], rule.Arr.calls)
        self.assertEqual("pending", self.dup(1).resolution)

    def test_a_held_pair_doesnt_count_towards_the_cap(self):
        self.set("duplicates_rule", "download")
        self.set("duplicates_rule_cap", "1")
        self.film(1, "Heat")
        strm2, _ = self.film(2, "Ronin")
        with self.playing({("movie", 1)}):
            out = self.run_rule()
        self.assertEqual("done", out["state"])
        self.assertFalse(strm2.exists())

    def test_a_hold_mark_goes_when_the_pair_is_resolved_by_hand(self):
        from routers.duplicates import _resolve
        self.set("duplicates_rule", "download")
        self.film(1, "Heat")
        with self.playing({("movie", 1)}):
            self.run_rule()
        self.assertEqual(1, self.db.query(Setting).filter(Setting.key.like("duplicates_playing:%")).count())
        _resolve(self.dup(1), "keep_radarr", self.db)
        with self.playing(set()):
            self.run_rule()
        self.assertEqual(0, self.db.query(Setting).filter(Setting.key.like("duplicates_playing:%")).count())


if __name__ == "__main__":
    unittest.main()
