"""Activity's "Not found yet" (#907): release checks kept across restarts,
backed off while they say the same, and a title nobody has uploaded for days
marked as such (services/arr_insight.py, routers/activity.py).

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import models.database as mdb
import routers.activity as activity
from services import arr_insight
from tmp_dirs import temp_dir

H = 3600


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class _Resp:
    def __init__(self, data):
        self._data, self.status_code, self.text = data, 200, "x"

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def rel(title, rejections=()):
    return {"title": title, "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
            "size": 1, "seeders": 5, "leechers": 1, "protocol": "torrent", "indexer": "Idx",
            "languages": [], "age": 1, "rejected": bool(rejections), "temporarilyRejected": False,
            "rejections": list(rejections), "guid": f"g-{title}", "indexerId": 1}


class _Base(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db")
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for k, v in {"radarr_url": "http://r:7878", "radarr_api_key": "k"}.items():
            mdb.set_setting(self.db, k, v)
        arr_insight._checks.clear()
        arr_insight._auto_failed.clear()
        self.addCleanup(arr_insight._checks.clear)
        arr_insight._hidden.clear()       # forget() from other modules' tests
        self.addCleanup(arr_insight._hidden.clear)
        self.releases = []
        self.searches = 0

        def get(url, headers=None, params=None, timeout=None):
            self.searches += 1
            return _Resp(self.releases)
        for p in (mock.patch.object(arr_insight.requests, "get", side_effect=get),
                  mock.patch.object(activity, "_find_arr_record",
                                    side_effect=lambda db, t, strict=False: (None, {"id": 5, "title": "Rare"}))):
            p.start()
            self.addCleanup(p.stop)
        self.clock = datetime(2026, 12, 1, 12, 0, 0)

    def at(self, hours):
        """Run with the clock this many hours after the start."""
        now = self.clock + timedelta(hours=hours)

        class _Dt(datetime):
            @classmethod
            def utcnow(cls):
                return now
        return mock.patch.object(arr_insight, "datetime", _Dt)

    def row(self):
        return self.db.query(mdb.ReleaseCheck).filter_by(key=arr_insight.title_key("movie", 100)).first()

    def check_at(self, hours, listed=True):
        """A check at this hour; listed: the title was in the searching list
        all along (the 10-minute run marks it)."""
        arr_insight._checks.clear()      # a restart, or the in-memory check run out
        for h in range(int(getattr(self, "seen", 0)), int(hours) + 1, 12) if listed else ():
            with self.at(h):
                arr_insight.mark_present(self.db, [{"media_type": "movie", "tmdb_id": 100}])
            self.seen = h
        with self.at(hours):
            arr_insight.check(self.db, "movie", 100)


class TestHistory(_Base):
    def test_kept_in_the_database(self):
        self.check_at(0)
        r = self.row()
        self.assertEqual(("none", 1, 1), (r.state, r.checks, r.same))
        self.assertEqual(self.clock, r.empty_since)
        self.check_at(13)
        r = self.row()
        self.assertEqual((2, 2), (r.checks, r.same))
        self.assertEqual(self.clock, r.empty_since, "the wait counts from the first empty check")

    def test_a_release_seen_ends_the_empty_run(self):
        self.check_at(0)
        self.releases = [rel("a", ["720p is not wanted in profile"])]
        self.check_at(13)
        r = self.row()
        self.assertEqual(("rejected", 1), (r.state, r.same))
        self.assertIsNone(r.empty_since)
        self.assertIsNotNone(r.last_seen)

    def test_card_line_survives_a_restart(self):
        self.check_at(0)
        arr_insight._checks.clear()
        self.assertIsNone(arr_insight.cached_line("movie", 100))
        with self.at(1):
            line = arr_insight.history_line(self.row())
        self.assertEqual("No releases found", line["short"])

    def test_an_old_history_starts_again(self):
        self.check_at(0)
        self.check_at(13)
        self.check_at(24 * 40)
        r = self.row()
        self.assertEqual((1, 1), (r.checks, r.same))


class TestReviewFixes(_Base):
    def _auto(self, hours, items):
        wanted = {"searching": items[:1], "_searching_all": items}
        arr_insight._checks.clear()
        with self.at(hours), \
                mock.patch("models.database.SessionLocal", return_value=self.db), \
                mock.patch.object(activity, "_get_wanted", return_value=wanted), \
                mock.patch.object(self.db, "close"):
            arr_insight.run_auto_checks()

    def item(self, tmdb=100):
        return {"media_type": "movie", "tmdb_id": tmdb, "title": str(tmdb),
                "waiting_since": _iso(self.clock - timedelta(hours=3))}

    def test_a_title_back_after_leaving_the_list_starts_afresh(self):
        for h in (0, 13, 37, 85):
            self.check_at(h)
        # Downloaded at 90 h (gone from the list), deleted and requested again
        # five days later: no "Not found yet", checked again at once.
        with self.at(86 + 24 * 5):
            self.assertIsNone(arr_insight.not_found(self.row()))
            self.assertTrue(arr_insight._due(self.row(), arr_insight.datetime.utcnow()))
        self.check_at(86 + 24 * 5, listed=False)
        self.assertEqual((1, 1), (self.row().checks, self.row().same))

    def test_the_run_that_sees_it_again_starts_afresh_too(self):
        """As it really goes: the run every 10 minutes marks what is listed
        before anything else looks at the history."""
        for h in range(0, 24 * 4, 1):
            self._auto(h, [self.item()])
        self.assertGreater(self.row().same, 2)
        for h in range(24 * 4, 24 * 6, 1):      # downloaded: only another title is listed
            self._auto(h, [self.item(7)])
        back, before = 24 * 6, self.searches
        self._auto(back, [self.item()])
        self.assertEqual(before + 1, self.searches, "a new request waited out the old one's back-off")
        self.assertEqual((1, 1), (self.row().checks, self.row().same))
        with self.at(back + 1):
            self.assertIsNone(arr_insight.not_found(self.row()), "asked for an hour ago, and 'Not found yet'")

    def test_a_title_still_listed_keeps_its_history(self):
        self._auto(0, [self.item()])
        for h in range(1, 24 * 4, 1):       # listed every hour, checked on its schedule
            self._auto(h, [self.item()])
        with self.at(24 * 4):
            self.assertIsNotNone(arr_insight.not_found(self.row()))

    def test_every_searching_title_is_checked_not_only_the_first_page(self):
        items = [self.item(t) for t in range(1, 26)]
        for run in range(15):
            self._auto(run / 6, items)
        checked = {r.tmdb_id for r in self.db.query(mdb.ReleaseCheck).all()}
        self.assertIn(25, checked)

    def test_search_again_hides_the_kept_line_until_the_next_check(self):
        with self.at(0):
            arr_insight.check(self.db, "movie", 100)
        with self.at(1):
            arr_insight.forget("movie", 100)
            self.assertIsNone(arr_insight.history_line(self.row()))
        self.check_at(13)
        with self.at(14):
            self.assertIsNotNone(arr_insight.history_line(self.row()))
        self.assertEqual(2, self.row().same, "the back-off count stays")

    def test_a_show_that_turns_up_searches_only_that_episode(self):
        k = arr_insight.title_key("series", 7)
        arr_insight._checks[k] = {"at": 0, "data": {}, "ids": {"seriesId": 3, "episodeId": 42}}
        got = []
        with mock.patch.object(activity, "ask_arr_search",
                               side_effect=lambda db, t, strict=False, episode_ids=None:
                               got.append(episode_ids) or (True, "Show", "1 episode")):
            arr_insight._turned_up(self.db, {"media_type": "series", "tmdb_id": 7}, k)
        self.assertEqual([[42]], got)


class TestBackoff(_Base):
    def test_the_same_answer_waits_longer_each_time(self):
        waits = []
        for n in range(1, 7):
            r = mdb.ReleaseCheck(state="none", same=n)
            waits.append(arr_insight.next_check_in(r) / H)
        self.assertEqual([12, 24, 48, 96, 168, 168], waits)

    def test_a_usable_or_delayed_answer_keeps_twelve_hours(self):
        for state in ("usable", "delayed"):
            self.assertEqual(12 * H, arr_insight.next_check_in(mdb.ReleaseCheck(state=state, same=6)))

    def _auto(self, hours, waiting_since_hours=-3):
        wanted = {"searching": [{"media_type": "movie", "tmdb_id": 100, "title": "Rare",
                                 "waiting_since": _iso(self.clock + timedelta(hours=waiting_since_hours))}]}
        arr_insight._checks.clear()
        with self.at(hours), \
                mock.patch("models.database.SessionLocal", return_value=self.db), \
                mock.patch.object(activity, "_get_wanted", return_value=wanted), \
                mock.patch.object(self.db, "close"):
            arr_insight.run_auto_checks()

    def test_auto_checks_back_off_across_restarts(self):
        # Every 10 minutes for 30 days, with the in-memory checks gone each
        # time (as after a restart): only the back-off schedule searches.
        for minutes in range(0, 30 * 24 * 60, 10):
            self._auto(minutes / 60)
        self.assertLessEqual(self.searches, 9, "12 h, 1 d, 2, 4, then weekly")
        self.assertGreaterEqual(self.searches, 6)

    def test_a_title_that_turns_up_is_searched_for_download(self):
        self._auto(0)
        self.releases = [rel("a")]
        asked = []
        with mock.patch.object(activity, "ask_arr_search",
                               side_effect=lambda db, t, strict=False, episode_ids=None:
                               asked.append(t.tmdb_id) or (True, "Rare", "movie")):
            self._auto(13)
        self.assertEqual([100], asked)
        with mock.patch.object(activity, "ask_arr_search") as again:
            self._auto(40)
            again.assert_not_called()   # usable again: not a new arrival


class TestNotFound(_Base):
    def test_not_before_three_days(self):
        self.check_at(0)
        self.check_at(13)
        with self.at(60):
            self.assertIsNone(arr_insight.not_found(self.row()))

    def test_three_days_of_nothing(self):
        self.check_at(0)
        self.check_at(13)
        self.check_at(37)
        self.check_at(85)
        with self.at(86):
            nf = arr_insight.not_found(self.row())
        self.assertEqual(4, nf["checks"])
        self.assertEqual(3, nf["days"])
        self.assertEqual("Searched 4 times over 3 days. Nobody has uploaded it yet.", nf["line"])

    def test_rejected_releases_are_not_not_found(self):
        self.releases = [rel("a", ["720p is not wanted in profile"])]
        for h in (0, 13, 37, 85):
            self.check_at(h)
        with self.at(90):
            self.assertIsNone(arr_insight.not_found(self.row()))

    def test_one_check_is_not_enough(self):
        self.check_at(0)
        with self.at(24 * 5):
            self.assertIsNone(arr_insight.not_found(self.row()))

    def test_a_show_names_its_episode(self):
        r = mdb.ReleaseCheck(state="none", same=3, scope="S02E03",
                             empty_since=self.clock, last_checked=self.clock + timedelta(days=4))
        nf = arr_insight.not_found(r, now=self.clock + timedelta(days=4))
        self.assertIn("Nobody has uploaded S02E03 yet", nf["line"])

    def test_cancelling_drops_the_history(self):
        self.check_at(0)
        arr_insight.drop_history(self.db, "movie", 100)
        self.assertIsNone(self.row())


class TestActivityMarksIt(_Base):
    def test_flagged_inside_searching(self):
        for h in (0, 13, 37, 85):
            self.check_at(h)
        arr_insight._checks.clear()
        item = {"media_type": "movie", "tmdb_id": 100, "title": "Rare", "waiting_since": _iso(self.clock)}
        other = {"media_type": "movie", "tmdb_id": 101, "title": "New", "waiting_since": _iso(self.clock)}
        user = mdb.TentacleUser(jellyfin_user_id="a", display_name="A", is_admin=True)
        self.db.add(user)
        self.db.commit()
        wanted = {"searching": [item, other], "unreleased": []}
        with self.at(86), \
                mock.patch.object(activity, "_build_downloads", return_value=[]), \
                mock.patch.object(activity, "_get_wanted", return_value=wanted), \
                mock.patch.object(activity, "_watch_arr_searches"), \
                mock.patch.object(activity, "_get_recently_downloaded", return_value=[]), \
                mock.patch.object(activity, "datetime", self._dt(86)), \
                mock.patch.object(arr_insight, "coming_up", return_value=[]):
            out = activity.get_activity(mock.MagicMock(), db=self.db, user=user)
        by_id = {x["tmdb_id"]: x for x in out["searching"]}
        self.assertEqual(2, len(by_id), "still listed under Searching for older clients")
        self.assertIn("Nobody has uploaded it yet", by_id[100]["not_found"]["line"])
        self.assertEqual("No releases found", by_id[100]["check"]["short"], "the card line after a restart")
        self.assertNotIn("not_found", by_id[101])

    def _dt(self, hours):
        now = self.clock + timedelta(hours=hours)

        class _Dt(datetime):
            @classmethod
            def utcnow(cls):
                return now
        return _Dt


if __name__ == "__main__":
    unittest.main()
