"""A show listed without a year ("NICK - Rugrats") was matched by its name
alone: TMDB's answer is the best known show of that name, so the 2021 remake's
episodes were imported as the 1991 series. The provider's own TMDB id, which
the listing carries, says which one it is.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from web_stubs import _ensure_web_stubs
_ensure_web_stubs()
from nightly_harness import NightlyHarness, FakeTMDB  # noqa: E402
from services import sync  # noqa: E402

OLD, NEW = 3022, 124920


class NamesakeTMDB(FakeTMDB):
    shows = {}     # tmdb id -> (title, year, {season: episodes})
    best = {}      # searched name -> the id TMDB ranks first
    down = False
    asked = []

    def _show(self, tid):
        title, year, seasons = self.shows[tid]
        return {"tmdb_id": tid, "title": title, "year": year, "overview": "", "genres": [],
                "poster_path": None, "backdrop_path": None, "rating": None, "status": None,
                "seasons": [{"season_number": s, "episode_count": n} for s, n in seasons.items()]}

    def search_series(self, name, year=None, **kw):
        if name in self.best:
            return self._show(self.best[name])
        return super().search_series(name, year, **kw)

    def get_series_details(self, tid):
        NamesakeTMDB.asked.append(tid)
        return None if NamesakeTMDB.down or tid not in self.shows else self._show(tid)

    def _lookup_failed(self):
        return NamesakeTMDB.down


class ShowByProviderId(NightlyHarness):
    def setUp(self):
        super().setUp()
        sync.TMDBService = NamesakeTMDB      # tearDown puts the original back
        NamesakeTMDB.shows = {OLD: ("Rugrats", "1991", {1: 13, 2: 26}), NEW: ("Rugrats", "2021", {1: 4, 2: 3})}
        NamesakeTMDB.best = {"Rugrats": OLD}
        NamesakeTMDB.down = False
        NamesakeTMDB.asked = []
        self.add_category("s1", type_="series")
        self.catalogue_series("s1", [f"Show {i}" for i in range(100)])
        self.listings = []      # (label, series id, provider's tmdb id, {season: [episode ids]})
        plain_list, plain_info = self.client.get_series_list, self.client.get_series_info
        self.read = []

        def get_list(cat):
            return plain_list(cat) + [{"name": n, "series_id": sid, "tmdb": hint}
                                      for n, sid, hint, _ in self.listings]

        def get_info(sid):
            for _, i, _, seasons in self.listings:
                if i == sid:
                    self.read.append(sid)
                    return {"episodes": {str(s): [{"id": e, "episode_num": k + 1, "container_extension": "mkv"}
                                                  for k, e in enumerate(eps)] for s, eps in seasons.items()}}
            return plain_info(sid)

        self.client.get_series_list, self.client.get_series_info = get_list, get_info

    def files(self, tid):
        row = self.series_row(tid)
        return {p.name[-11:-5]: p.read_text().rsplit("/", 1)[1].split(".")[0]
                for p in Path(row.strm_path).rglob("*.strm")} if row else None

    REMAKE = ("NICK - Rugrats", 16418, str(NEW), {1: [71, 72, 73, 74]})

    def imported_by_name(self):
        """The library as the name-only matching left it."""
        name, sid, _, eps = self.REMAKE
        self.listings = [(name, sid, None, eps)]
        self.night()
        self.assertEqual(len(self.files(OLD)), 4)

    def test_a_new_listing_is_the_show_its_id_names(self):
        self.listings = [self.REMAKE]
        self.night()
        self.assertIsNone(self.series_row(OLD))
        self.assertEqual(self.series_row(NEW).year, "2021")
        self.assertEqual(self.files(NEW), {"S01E01": "71", "S01E02": "72", "S01E03": "73", "S01E04": "74"})

    def test_an_imported_listing_moves_and_the_wrong_show_goes(self):
        self.imported_by_name()
        before = datetime.utcnow() - timedelta(days=90)
        old = self.series_row(OLD)
        old.date_added = before
        folder = Path(old.strm_path)
        self.db.commit()
        self.listings = [self.REMAKE]
        self.night()
        self.assertEqual(len(self.files(NEW)), 4)
        self.assertEqual(self.series_row(NEW).date_added, before)   # nothing new in Recently Added
        self.assertIsNotNone(self.series_row(OLD), "removed by the prune's own two nights, not at once")
        for _ in range(2):
            self.night()
        self.assertIsNone(self.series_row(OLD))
        self.assertFalse(folder.exists())
        self.assertEqual(len(self.files(NEW)), 4)

    def test_it_moves_too_when_tmdb_now_finds_the_right_show_itself(self):
        # "an imported show keeps its row" (#796) is for a TMDB answer that changed;
        # here the provider's id says the row was wrong from the start
        self.imported_by_name()
        NamesakeTMDB.best = {"Rugrats": NEW}
        self.listings = [self.REMAKE]
        for _ in range(3):
            self.night()
        self.assertEqual(len(self.files(NEW)), 4)
        self.assertIsNone(self.series_row(OLD))

    def test_both_shows_listed_each_keeps_its_own_episodes(self):
        original = ("EN - Rugrats", 500, str(OLD), {1: [11, 12]})
        name, sid, _, eps = self.REMAKE
        self.listings = [(name, sid, None, eps), original]
        self.night()
        self.assertEqual(self.files(OLD)["S01E01"], "71")           # mixed: the remake's episodes came first
        self.listings = [self.REMAKE, original]
        for _ in range(3):
            self.night()
        self.assertEqual(self.files(OLD), {"S01E01": "11", "S01E02": "12"})
        self.assertEqual(sorted(self.files(NEW).values()), ["71", "72", "73", "74"])

    def test_a_parked_copy_beside_a_download_goes_and_the_download_stays(self):
        original = ("EN - Rugrats", 500, str(OLD), {1: [11]})
        name, sid, _, eps = self.REMAKE
        self.listings = [(name, sid, None, eps), original]
        self.night()
        strm = next(Path(self.series_row(OLD).strm_path).rglob("*S01E04.strm"))
        strm.with_suffix(".mkv").write_bytes(b"download")
        strm.rename(strm.with_name(strm.name + ".parked"))
        self.listings = [self.REMAKE, original]
        self.night()
        self.assertEqual([p.name for p in strm.parent.glob("*S01E04*")], [strm.with_suffix(".mkv").name])

    def test_nothing_is_removed_on_a_night_part_of_the_catalogue_went_unread(self):
        original = ("EN - Rugrats", 500, str(OLD), {1: [11, 12]})
        name, sid, _, eps = self.REMAKE
        self.listings = [(name, sid, None, eps), original]
        self.night()
        self.add_category("bad", type_="series")
        self.client.raise_for = {"bad"}
        plain = self.client.get_series_list

        def get_list(cat):
            if cat in self.client.raise_for:
                raise RuntimeError("provider timeout")
            return plain(cat) if cat == "s1" else []
        self.client.get_series_list = get_list
        self.listings = [self.REMAKE, original]
        self.night()
        self.assertEqual(len(self.files(OLD)), 4)
        self.client.raise_for = set()
        self.night()
        self.assertEqual(self.files(OLD), {"S01E01": "11", "S01E02": "12"})   # caught up

    def test_an_id_whose_show_lacks_these_episodes_is_ignored(self):
        self.listings = [("NICK - Rugrats", 16418, str(NEW), {1: list(range(1, 14))})]   # 13; the 2021 one has 4
        self.night()
        self.assertIsNone(self.series_row(NEW))
        self.assertEqual(len(self.files(OLD)), 13)

    def test_an_id_naming_a_show_of_another_title_is_ignored(self):
        NamesakeTMDB.shows[9] = ("Rugrats: Pre-School Daze", "2005", {1: 4})
        self.listings = [("NICK - Rugrats", 16418, "9", {1: [71]})]
        self.night()
        self.assertEqual(len(self.files(OLD)), 1)
        self.assertIsNone(self.series_row(9))

    def test_the_labels_year_beats_the_id(self):
        self.listings = [("NICK - Rugrats (1991)", 16418, str(NEW), {1: [71]})]
        self.night()
        self.assertIsNone(self.series_row(NEW))
        self.assertEqual(len(self.files(OLD)), 1)

    def test_a_new_show_waits_while_tmdb_cannot_be_asked(self):
        self.listings = [self.REMAKE]
        NamesakeTMDB.down = True
        self.night()
        self.assertIsNone(self.series_row(OLD))
        NamesakeTMDB.down = False
        self.night()
        self.assertEqual(len(self.files(NEW)), 4)

    def test_an_imported_show_stays_while_tmdb_cannot_be_asked(self):
        self.imported_by_name()
        self.listings = [self.REMAKE]
        NamesakeTMDB.down = True
        for _ in range(3):
            self.night()
        self.assertEqual(len(self.files(OLD)), 4)

    def test_no_extra_requests_once_settled(self):
        self.imported_by_name()
        self.listings = [self.REMAKE]
        for _ in range(3):
            self.night()
        self.read.clear()
        NamesakeTMDB.asked.clear()
        self.night()
        self.assertEqual(self.read, [16418])          # what the back-fill always reads
        self.assertEqual(NamesakeTMDB.asked, [])


if __name__ == "__main__":
    unittest.main()
