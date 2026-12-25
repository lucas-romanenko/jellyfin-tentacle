"""One entry a panel got wrong must not cost the rest of the listing.

A null entry, an entry with no usable id, or a film called 1917 sent as a
number stopped the whole run: every category after it, and every show, stayed
unread, night after night. The real XtreamClient reads the answers here."""
import unittest
from unittest import mock

import nightly_harness as nh
from models.database import Movie, Series, set_setting
from services import sync

ODD = {
    "null entry": None, "text entry": "oops",
    "null id": {"name": "Odd (2010)", "ID": None},
    "no id": {"name": "Odd (2010)"},
    "text id": {"name": "Odd (2010)", "ID": "abc"},
}
NAMED = {"number": 1917, "null": None, "half an emoji": "Odd \ud83d (2010)"}


class OddListingEntries(nh.NightlyHarness):
    def setUp(self):
        super().setUp()
        sync.make_provider_client = self._saved["make_provider_client"]
        nh.FakeTMDB.ids = {"Good Film": 1, "Late Film": 2, "Good Show": 3, "Odd": 9}
        self.add_category("a"); self.add_category("b"); self.add_category("s", type_="series")
        self.answers = {
            "get_vod_streams&category_id=a": [{"name": "Good Film (2010)", "stream_id": 11}],
            "get_vod_streams&category_id=b": [{"name": "Late Film (2010)", "stream_id": 12}],
            "get_series&category_id=s": [{"name": "Good Show (2010)", "series_id": 21}],
        }
        self.episodes = [{"id": 31, "episode_num": 1, "container_extension": "mkv"}]
        for name, value in (("_get", lambda c, action, extra="": [dict(i) if isinstance(i, dict) else i
                                                                 for i in self.answers[action]]),
                            ("get_series_info", lambda c, sid: {"episodes": {"1": self.episodes}})):
            p = mock.patch.object(sync.XtreamClient, name, value)
            p.start(); self.addCleanup(p.stop)

    def relay(self, on):
        set_setting(self.db, "vod_base_url", "http://10.0.0.9:8888" if on else "")

    def sync(self):
        run = sync.sync_provider(self.provider, "full", self.db)
        self.db.expire_all()
        links = [f.read_text() for f in self.vod.rglob("*.strm")]
        self.assertFalse([x for x in links if "None" in x or x.endswith(".")], links)
        return run

    def assert_rest_imported(self, run):
        self.assertEqual(run.status, "completed", run.error_message)
        self.assertLessEqual({1, 2}, {m.tmdb_id for m in self.db.query(Movie)})
        self.assertIn(3, {s.tmdb_id for s in self.db.query(Series)})

    def test_an_entry_without_an_id_costs_only_itself(self):
        for relay in (False, True):
            for key, id_key in (("get_vod_streams&category_id=a", "stream_id"), ("get_series&category_id=s", "series_id")):
                for what, odd in ODD.items():
                    with self.subTest(what=what, listing=key, relay=relay):
                        self.relay(relay)
                        if isinstance(odd, dict):
                            odd = {(id_key if k == "ID" else k): v for k, v in odd.items()}
                        good = self.answers[key]
                        self.answers[key] = [odd, *good]
                        try:
                            self.assert_rest_imported(self.sync())
                        finally:
                            self.answers[key] = good
                            for M in (Movie, Series):
                                self.db.query(M).delete()
                            self.db.commit()

    def test_a_name_that_is_not_text(self):
        self.provider.require_tmdb_match = False
        self.db.commit()
        for what, name in NAMED.items():
            with self.subTest(what=what):
                self.answers["get_vod_streams&category_id=a"].insert(0, {"name": name, "stream_id": 5})
                self.assert_rest_imported(self.sync())

    def test_a_film_with_no_file_type_is_an_mp4(self):
        for odd in (None, "", "."):
            self.answers["get_vod_streams&category_id=a"][0]["container_extension"] = odd
            self.sync()
            self.assertTrue(next(self.vod.rglob("Good Film*.strm")).read_text().endswith("/11.mp4"))

    def test_an_episode_without_an_id_costs_only_itself(self):
        good = list(self.episodes)
        for relay in (False, True):
            for odd in ({"episode_num": 2}, {"id": None, "episode_num": 2}, {"id": "x", "episode_num": 2}):
                with self.subTest(odd=odd, relay=relay):
                    self.relay(relay)
                    self.episodes = [odd, *good]
                    self.assert_rest_imported(self.sync())
                    self.assertEqual(len(list(self.vod.rglob("Good Show*S01E*.strm"))), 1)

    def test_an_episode_that_lost_its_id_keeps_its_file(self):
        self.episodes.append({"id": 32, "episode_num": 2})
        self.sync()
        before = {f.name: f.read_text() for f in self.vod.rglob("*S01E*.strm")}
        self.assertEqual(len(before), 2)
        self.episodes[1] = {"id": None, "episode_num": 2}
        self.sync()
        self.assertEqual({f.name: f.read_text() for f in self.vod.rglob("*S01E*.strm")}, before)

    def test_a_category_of_only_odd_entries_counts_as_an_empty_answer(self):
        self.sync()
        self.answers["get_vod_streams&category_id=a"] = [None, {"name": "Good Film (2010)"}]
        for _ in range(2):
            nh.age_prune_marks(self.db)
            self.sync()
        self.assertIn(1, {m.tmdb_id for m in self.db.query(Movie)})

    def test_ids_a_link_can_carry(self):
        self.assertEqual([sync._panel_id(v) for v in (12, "12", " 12 ", 12.0, None, "", "x", True, 1.5, "²", -3)],
                         [12, "12", "12", 12, None, None, None, None, None, None, None])


if __name__ == "__main__":
    unittest.main()
