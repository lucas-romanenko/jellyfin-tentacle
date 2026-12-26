"""Artwork in the household's language (#888).

The home banner showed a Chinese logo for a German film (The Birthday
Gift, TMDB 1789549) in an English household: Jellyfin's TMDB fetcher falls
back to any language and never looks again. Covers:

* the pick order: logo = household language, then the title's own, then
  no language, never another; backdrop = textless first; poster = household
  language first;
* the .nfo names the logo (clearlogo) and the picked backdrop/poster, from
  the one details request (images appended);
* the logo pass: a saved logo is recognised by its size among TMDB's; a
  foreign one is replaced, or removed when none fits; one Tentacle can't
  place is left; checked once per language, again while new;
* the household language: an admin's pick, else Jellyfin's server
  language, else English; Server → Settings sets it (admin only);
* invisible characters out of titles.
"""
import logging
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from services import artwork_check as C
from services import artwork_language as A
from services.tmdb import TMDBService, visible
from tests.tmp_dirs import temp_dir

# TMDB's logos for The Birthday Gift on 26 Dec 2026 (sizes as TMDB gives them)
GIFT_LOGOS = [
    {"iso_639_1": "he", "width": 3812, "height": 409, "file_path": "/he.png", "vote_average": 3.3},
    {"iso_639_1": "zh", "width": 2645, "height": 588, "file_path": "/zh.png", "vote_average": 0},
    {"iso_639_1": "de", "width": 4500, "height": 1181, "file_path": "/de.png", "vote_average": 0},
    {"iso_639_1": "en", "width": 609, "height": 46, "file_path": "/en.png", "vote_average": 0},
    {"iso_639_1": "cs", "width": 1798, "height": 188, "file_path": "/cs.png", "vote_average": 0},
]


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)
    A._current = A.DEFAULT
    A._jf_cache.update(lang="", at=0.0)


def _db(test):
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class PickOrder(unittest.TestCase):
    def test_household_language_first(self):
        self.assertEqual(A.pick_logo(GIFT_LOGOS, "en", "de")["file_path"], "/en.png")

    def test_the_films_own_language_next_never_a_third(self):
        no_en = [l for l in GIFT_LOGOS if l["iso_639_1"] != "en"]
        self.assertEqual(A.pick_logo(no_en, "en", "de")["file_path"], "/de.png")
        only_zh = [l for l in GIFT_LOGOS if l["iso_639_1"] == "zh"]
        self.assertIsNone(A.pick_logo(only_zh, "en", "de"))

    def test_a_logo_without_language_after_those(self):
        logos = [{"iso_639_1": None, "width": 10, "height": 5, "file_path": "/x.png"},
                 {"iso_639_1": "fr", "width": 10, "height": 6, "file_path": "/fr.png"}]
        self.assertEqual(A.pick_logo(logos, "en", "de")["file_path"], "/x.png")

    def test_svg_logos_are_skipped(self):
        logos = [{"iso_639_1": "en", "width": 10, "height": 5, "file_path": "/a.svg"}]
        self.assertIsNone(A.pick_logo(logos, "en", "en"))

    def test_votes_then_width_within_a_language(self):
        logos = [{"iso_639_1": "en", "width": 500, "height": 1, "file_path": "/small.png", "vote_average": 5},
                 {"iso_639_1": "en", "width": 900, "height": 1, "file_path": "/big.png", "vote_average": 5},
                 {"iso_639_1": "en", "width": 100, "height": 1, "file_path": "/liked.png", "vote_average": 6}]
        self.assertEqual(A.pick_logo(logos, "en", "en")["file_path"], "/liked.png")

    def test_backdrop_without_text_first_poster_in_the_language_first(self):
        imgs = [{"iso_639_1": "en", "width": 1, "file_path": "/en.jpg"},
                {"iso_639_1": None, "width": 1, "file_path": "/none.jpg"},
                {"iso_639_1": "he", "width": 9, "file_path": "/he.jpg"}]
        self.assertEqual(A.pick_backdrop(imgs, "en", "de")["file_path"], "/none.jpg")
        self.assertEqual(A.pick_poster(imgs, "en", "de")["file_path"], "/en.jpg")

    def test_language_codes_of_any_form(self):
        self.assertEqual(A._two("en-CA"), "en")
        self.assertEqual(A._two("fra"), "fr")
        self.assertEqual(A._two("ger"), "de")
        self.assertEqual(A._two(""), "")


class FakeTMDB(TMDBService):
    def __init__(self, cache_dir, details=None, images=None):
        super().__init__("token", cache_dir)
        self.calls = []
        self.details, self.images = details or {}, images

    def _request(self, endpoint, params=None):
        self.calls.append((endpoint, dict(params or {})))
        if endpoint.endswith("/images"):
            return self.images
        return dict(self.details)


GIFT_DETAILS = {
    "id": 1789549, "title": "The Birthday​ Gift​", "release_date": "2026-01-01",
    "original_language": "de", "poster_path": "/tmdb-poster.jpg", "backdrop_path": "/tmdb-bd.jpg",
    "images": {"logos": [l for l in GIFT_LOGOS if l["iso_639_1"] in ("en",)],
               "backdrops": [{"iso_639_1": None, "width": 3840, "file_path": "/textless.jpg"},
                             {"iso_639_1": "en", "width": 2731, "file_path": "/en-bd.jpg"}],
               "posters": [{"iso_639_1": "en", "width": 500, "file_path": "/en-poster.jpg"}]},
}


class DetailsAndNfo(unittest.TestCase):
    def setUp(self):
        A._current = "en"
        self.addCleanup(setattr, A, "_current", A.DEFAULT)

    def test_one_request_with_the_images_in_the_language(self):
        t = FakeTMDB(temp_dir(self), details=GIFT_DETAILS)
        d = t.get_movie_details(1789549)
        self.assertEqual(len(t.calls), 1)
        endpoint, params = t.calls[0]
        self.assertIn("images", params["append_to_response"])
        self.assertEqual(params["include_image_language"], "en,null")
        self.assertEqual(d["logo_path"], "/en.png")
        self.assertEqual(d["backdrop_path"], "/textless.jpg")
        self.assertEqual(d["poster_path"], "/en-poster.jpg")
        self.assertEqual(d["title"], "The Birthday Gift")

    def test_tmdb_defaults_stay_when_no_image_fits(self):
        t = FakeTMDB(temp_dir(self), details={**GIFT_DETAILS, "images": {}})
        d = t.get_movie_details(1789549)
        self.assertEqual((d["poster_path"], d["backdrop_path"], d["logo_path"]),
                         ("/tmdb-poster.jpg", "/tmdb-bd.jpg", None))

    def test_another_household_language_asks_again(self):
        t = FakeTMDB(temp_dir(self), details=GIFT_DETAILS)
        t.get_movie_details(1789549)
        t.get_movie_details(1789549)
        self.assertEqual(len(t.calls), 1)            # cached
        A._current = "fr"
        t.get_movie_details(1789549)
        self.assertEqual(t.calls[1][1]["include_image_language"], "fr,null")

    def test_the_films_own_language_asked_when_no_logo_in_the_household_one(self):
        # A German film with German and Chinese logos only: one more request
        # for the German ones; the .nfo names the German logo, never zh
        details = {**GIFT_DETAILS, "images": {"logos": [GIFT_LOGOS[1]]}}
        t = FakeTMDB(temp_dir(self), details=details, images={"logos": [GIFT_LOGOS[2]]})
        d = t.get_movie_details(1789549)
        self.assertEqual(t.calls[1], ("movie/1789549/images", {"include_image_language": "de"}))
        self.assertEqual(d["logo_path"], "/de.png")
        # Not asked when the household language has one, or the film is in it
        t2 = FakeTMDB(temp_dir(self), details=GIFT_DETAILS)
        t2.get_movie_details(1789549)
        self.assertEqual(len(t2.calls), 1)

    def test_details_kept_by_a_search_or_from_before_get_their_pictures(self):
        t = FakeTMDB(temp_dir(self), details=GIFT_DETAILS)
        old = {"tmdb_id": 1789549, "title": "Gift", "media_type": "movie", "poster_path": "/old.jpg"}
        t._cache_set("movie_search:gift:2026", old)       # cached before #888: no art_lang
        t._cache_set("movie_details:1789549", old)
        d = t.search_movie("Gift", "2026")
        self.assertEqual(d["logo_path"], "/en.png")
        self.assertEqual(len(t.calls), 1)
        t.calls.clear()
        self.assertEqual(t.search_movie("Gift", "2026")["logo_path"], "/en.png")
        self.assertEqual(t.calls, [])                    # fresh now: from the cache

    def test_series_too(self):
        show = {"id": 5, "name": "Show⁠", "first_air_date": "2020-01-01", "original_language": "en",
                "images": {"logos": [{"iso_639_1": "en", "width": 3, "height": 1, "file_path": "/s.png"}]}}
        d = FakeTMDB(temp_dir(self), details=show).get_series_details(5)
        self.assertEqual((d["logo_path"], d["title"]), ("/s.png", "Show"))

    def test_the_nfo_names_the_logo(self):
        from services.nfo import write_movie_nfo, write_series_nfo
        d = Path(temp_dir(self))
        meta = {"title": "Gift", "tmdb_id": 1, "poster_path": "/p.jpg", "backdrop_path": "/b.jpg", "logo_path": "/en.png"}
        write_movie_nfo(d / "m.nfo", meta, [])
        write_series_nfo(d / "tvshow.nfo", meta, [])
        for f in ("m.nfo", "tvshow.nfo"):
            self.assertIn('<thumb aspect="clearlogo">https://image.tmdb.org/t/p/original/en.png</thumb>',
                          (d / f).read_text())
        write_movie_nfo(d / "n.nfo", {**meta, "logo_path": None}, [])
        self.assertNotIn("clearlogo", (d / "n.nfo").read_text())


class Decide(unittest.TestCase):
    def test_the_birthday_gift(self):
        # Jellyfin saved the Chinese logo (2645 x 588): the English one is set
        self.assertEqual(C.decide({"Width": 2645, "Height": 588}, GIFT_LOGOS, "en", "de")[:2], ("set", "en"))

    def test_a_logo_in_the_language_is_kept(self):
        self.assertEqual(C.decide({"Width": 609, "Height": 46}, GIFT_LOGOS, "en", "de")[:2], ("kept", "en"))

    def test_the_films_own_language_is_kept_while_nothing_better(self):
        no_en = [l for l in GIFT_LOGOS if l["iso_639_1"] != "en"]
        self.assertEqual(C.decide({"Width": 4500, "Height": 1181}, no_en, "en", "de")[:2], ("kept", "de"))
        # ... and swapped for the household's once there is one
        self.assertEqual(C.decide({"Width": 4500, "Height": 1181}, GIFT_LOGOS, "en", "de")[:2], ("set", "en"))

    def test_a_foreign_logo_with_nothing_better_is_removed(self):
        only = [l for l in GIFT_LOGOS if l["iso_639_1"] in ("zh", "he")]
        self.assertEqual(C.decide({"Width": 2645, "Height": 588}, only, "en", "de")[:2], ("removed", None))

    def test_a_logo_tentacle_cannot_place_is_left(self):
        self.assertEqual(C.decide({"Width": 1, "Height": 1}, GIFT_LOGOS, "en", "de")[:2], ("left", "other"))

    def test_a_size_shared_by_a_fitting_and_a_foreign_logo_is_not_trusted(self):
        logos = [{"iso_639_1": "en", "width": 800, "height": 310, "file_path": "/en.png"},
                 {"iso_639_1": "zh", "width": 800, "height": 310, "file_path": "/zh.png"}]
        self.assertEqual(C.decide({"Width": 800, "Height": 310}, logos, "en", "fr")[:2], ("set", "en"))

    def test_an_unmeasured_logo_gets_the_wanted_one(self):
        self.assertEqual(C.decide({"Width": 0, "Height": None}, GIFT_LOGOS, "en", "de")[:2], ("set", "en"))
        self.assertEqual(C.decide({"Width": 0}, [], "en", "de")[:2], ("left", "other"))

    def test_no_logo_gets_one(self):
        self.assertEqual(C.decide(None, GIFT_LOGOS, "en", "de")[:2], ("set", "en"))
        self.assertEqual(C.decide(None, [], "en", "de")[:2], ("kept", None))


class FakeJF:
    def __init__(self, items, images):
        self.items, self.images = items, images
        self.posts, self.deletes = [], []

    def get(self, path, **params):
        if path == "/Items":
            start = params.get("StartIndex", 0)
            return {"Items": self.items[start:start + params["Limit"]], "TotalRecordCount": len(self.items)}
        if path == "/System/Configuration":
            return {"PreferredMetadataLanguage": "en"}
        iid = path.split("/")[2]
        return self.images.get(iid, [])

    def post(self, path, body=None, **params):
        self.posts.append((path, params))

    def delete(self, path, **params):
        self.deletes.append(path)


def _item(iid, tmdb, kind="Movie", created="2026-12-20T10:00:00", logo=True, name="Gift"):
    return {"Id": iid, "Name": name, "Type": kind, "ProviderIds": {"Tmdb": str(tmdb)}, "DateCreated": created,
            "ImageTags": {"Logo": "x"} if logo else {}}


class Pass(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)
        self.db.add(mdb.Movie(tmdb_id=1789549, title="Gift", source="provider_1"))
        self.db.commit()
        mdb.set_setting(self.db, A.SETTING, "en")
        self.now = datetime(2026, 12, 26, 12, 0)
        self.tmdb = FakeTMDB(temp_dir(self), details={"id": 1789549, "title": "Gift", "original_language": "de"},
                             images={"logos": GIFT_LOGOS})
        self.addCleanup(setattr, A, "_current", A.DEFAULT)

    def test_replaces_the_foreign_logo_once(self):
        jf = FakeJF([_item("a" * 32, 1789549), _item("b" * 32, 999)],     # 999: not Tentacle's
                    {"a" * 32: [{"ImageType": "Logo", "Width": 2645, "Height": 588}]})
        counts = C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(counts.get("set"), 1)
        path, params = jf.posts[0]
        self.assertEqual(path, f"/Items/{'a' * 32}/RemoteImages/Download")
        self.assertEqual((params["Type"], params["ImageUrl"]), ("Logo", "https://image.tmdb.org/t/p/original/en.png"))
        row = self.db.query(mdb.ArtworkCheck).one()
        self.assertEqual((row.language, row.logo_language, row.action), ("en", "en", "set"))
        # Done for this language: the next pass does nothing
        jf.posts.clear()
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=30)).get("set"), None)
        self.assertEqual(jf.posts, [])
        # A new household language checks it again
        mdb.set_setting(self.db, A.SETTING, "fr")
        jf.images["a" * 32] = [{"ImageType": "Logo", "Width": 609, "Height": 46}]
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now).get("set"), 1)
        self.assertEqual(jf.posts[-1][1]["ImageUrl"], "https://image.tmdb.org/t/p/original/de.png")

    def test_a_title_locked_in_jellyfin_keeps_its_logo(self):
        foreign = [{"ImageType": "Logo", "Width": 2645, "Height": 588}]
        for has_logo in (True, False):
            item = {**_item("a" * 32, 1789549, logo=has_logo), "LockData": True}
            jf = FakeJF([item], {"a" * 32: foreign if has_logo else []})
            with mock.patch.object(jf, "get", wraps=jf.get) as asked:
                C.run_pass(self.db, jf, self.tmdb, now=self.now)
            self.assertEqual(([], []), (jf.posts, jf.deletes))
            self.assertIn("Settings", asked.call_args_list[0].kwargs["Fields"], "Jellyfin only says LockData then")
        # Unlocked: checked like any other
        jf = FakeJF([_item("a" * 32, 1789549)], {"a" * 32: foreign})
        self.assertEqual(1, C.run_pass(self.db, jf, self.tmdb, now=self.now).get("set"))

    def test_rechecked_while_new_until_the_language_turns_up(self):
        no_en = [l for l in GIFT_LOGOS if l["iso_639_1"] != "en"]
        self.tmdb.images = {"logos": no_en}
        jf = FakeJF([_item("a" * 32, 1789549)], {"a" * 32: [{"ImageType": "Logo", "Width": 2645, "Height": 588}]})
        C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(jf.posts[0][1]["ImageUrl"], "https://image.tmdb.org/t/p/original/de.png")
        jf.images["a" * 32] = [{"ImageType": "Logo", "Width": 4500, "Height": 1181}]
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=1)).get("kept"), None)
        self.tmdb.images = {"logos": GIFT_LOGOS}       # an English logo was uploaded
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=8)).get("set"), 1)
        # An old title isn't asked again
        row = self.db.query(mdb.ArtworkCheck).one()
        row.logo_language, row.action = "de", "kept"
        self.db.commit()
        jf.items = [_item("a" * 32, 1789549, created="2025-01-01T00:00:00")]
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=30)), {"due": 0})

    def test_a_removed_logo_jellyfin_brings_back_is_checked_again(self):
        self.tmdb.images = {"logos": [l for l in GIFT_LOGOS if l["iso_639_1"] == "zh"]}
        jf = FakeJF([_item("a" * 32, 1789549, created="2025-01-01T00:00:00")],
                    {"a" * 32: [{"ImageType": "Logo", "Width": 2645, "Height": 588}]})
        C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(jf.deletes, [f"/Items/{'a' * 32}/Images/Logo"])
        jf.items = [_item("a" * 32, 1789549, created="2025-01-01T00:00:00", logo=False)]
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=1)), {"due": 0})
        jf.items = [_item("a" * 32, 1789549, created="2025-01-01T00:00:00", logo=True)]
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=2)).get("removed"), 1)

    def test_tmdb_down_leaves_it_for_the_next_pass(self):
        self.tmdb.images = None
        jf = FakeJF([_item("a" * 32, 1789549)], {})
        C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(self.db.query(mdb.ArtworkCheck).count(), 0)

    def test_a_title_that_keeps_failing_waits_a_day(self):
        class Gone(FakeTMDB):
            def _request(self, endpoint, params=None):
                self._tl.status = 404
                return None
        tmdb = Gone(temp_dir(self))
        jf = FakeJF([_item("a" * 32, 1789549)], {})
        C.run_pass(self.db, jf, tmdb, now=self.now)
        row = self.db.query(mdb.ArtworkCheck).one()
        self.assertEqual(row.action, "failed")
        self.assertEqual(C.run_pass(self.db, jf, tmdb, now=self.now + timedelta(hours=2)), {"due": 0})
        jf.images = {"a" * 32: [{"ImageType": "Logo", "Width": 609, "Height": 46}]}
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=2)).get("kept"), 1)

    def test_jellyfin_failing_mid_title_waits_a_day(self):
        class Broken(FakeJF):
            def post(self, path, body=None, **params):
                import requests
                raise requests.HTTPError("500")
        jf = Broken([_item("a" * 32, 1789549)], {})
        C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(self.db.query(mdb.ArtworkCheck).one().action, "failed")

    def test_a_few_per_pass_newest_first(self):
        for i in range(1, 6):
            self.db.add(mdb.Movie(tmdb_id=i, title=f"M{i}", source="provider_1"))
        self.db.commit()
        items = [_item(f"{i:032x}", i, created=f"2026-12-0{i}T00:00:00", logo=False) for i in range(1, 6)]
        jf = FakeJF(items, {})
        counts = C.run_pass(self.db, jf, self.tmdb, now=self.now, limit=2)
        self.assertEqual(counts["due"], 3)
        self.assertEqual(sorted(r.tmdb_id for r in self.db.query(mdb.ArtworkCheck)), [4, 5])


class HouseholdLanguage(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)
        A._jf_cache.update(lang="", at=0.0)
        self.addCleanup(A._jf_cache.update, lang="", at=0.0)
        self.addCleanup(setattr, A, "_current", A.DEFAULT)

    def test_follows_jellyfin_until_an_admin_picks(self):
        class JF:
            def get(self, path, **p):
                return {"PreferredMetadataLanguage": "fr"}
        with mock.patch("services.livetv_tuners.jellyfin_for", return_value=JF()):
            self.assertEqual(A.refresh(self.db), "fr")
            self.assertEqual(A.current(), "fr")
            mdb.set_setting(self.db, A.SETTING, "de")
            self.assertEqual(A.refresh(self.db), "de")

    def test_jellyfin_not_answering_is_not_asked_on_every_call(self):
        calls = []

        class Down:
            def get(self, path, **p):
                calls.append(path)
                raise OSError("timed out")
        with mock.patch("services.livetv_tuners.jellyfin_for", return_value=Down()):
            self.assertEqual(A.content_language(self.db), "en")
            self.assertEqual(A.content_language(self.db), "en")
        self.assertEqual(len(calls), 1)

    def test_start_uses_the_admins_pick_at_once(self):
        mdb.set_setting(self.db, A.SETTING, "es")
        A.start(self.db)
        self.assertEqual(A.current(), "es")

    def test_english_without_jellyfin(self):
        with mock.patch("services.livetv_tuners.jellyfin_for", return_value=None):
            self.assertEqual(A.content_language(self.db), "en")

    def test_settings_route_is_admin_only_and_checks_the_code(self):
        from fastapi import HTTPException
        from routers import settings as S
        from routers.auth import require_admin
        self.assertIn(require_admin, [d.dependency for d in S.router.dependencies])
        with mock.patch("services.livetv_tuners.jellyfin_for", return_value=None):
            out = S.set_artwork_language(S.ArtworkLanguage(language="fr"), db=self.db)
            self.assertEqual((out["language"], out["effective"]), ("fr", "fr"))
            self.assertEqual(A.current(), "fr")
            self.assertIn({"code": "de", "name": "German", "own": "Deutsch"}, out["choices"])
            with self.assertRaises(HTTPException):
                S.set_artwork_language(S.ArtworkLanguage(language="xx"), db=self.db)
            out = S.set_artwork_language(S.ArtworkLanguage(language=""), db=self.db)
            self.assertEqual((out["language"], out["effective"]), ("", "en"))


class Invisible(unittest.TestCase):
    def test_titles(self):
        from services.cleaner import clean_title
        self.assertEqual(visible("The Birthday​ Gift​"), "The Birthday Gift")
        self.assertEqual(clean_title("EN - The Birthday​ Gift​ (2026)")[0], "The Birthday Gift")


if __name__ == "__main__":
    unittest.main()
