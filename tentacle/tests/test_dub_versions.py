"""Other-language versions of provider films (#957, Rob; Lucas: "User can pick
languages they want").

Run from the tentacle/ directory:  python -m unittest discover -s tests

- A category's audio language is read from its name ("FR - ACTION",
  "|DE| KINO", "MARVEL MOVIES (MULTI)"); subtitled ones are no dub.
- Each person picks "Films in" on their own page; the household's versions
  are every language picked, minus what its own categories already are,
  plus MULTI. Nobody picked one: nothing is read, nothing is written.
- The sync writes "<title> - French.strm" beside the film's .strm, matched by
  the provider's TMDB id, as a link only (no stream is opened), and keeps
  the bare name for the household's version.
- Removed when nobody wants the language, when a complete read no longer
  lists it, and with the film's own file; an incomplete read removes nothing.
- The person's language goes to Jellyfin's audio preference (downloads) and
  to the plugin as the version to put first.
"""
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir


def _db(test):
    import models.database as mdb
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class Client:
    """A provider: listings by category id; any stream opened would show in `opened`."""

    def __init__(self, listings, fail=()):
        self.listings = listings
        self.fail = set(fail)
        self.read = []
        self.opened = []

    def get_vod_streams(self, category_id):
        self.read.append(category_id)
        if category_id in self.fail:
            raise ConnectionError("down")
        return [dict(s) for s in self.listings.get(category_id, [])]

    def movie_stream_url(self, stream_id, container="mp4"):
        return f"http://panel.test/movie/u/p/{stream_id}.{container}"


class CategoryLanguage(unittest.TestCase):
    def test_names(self):
        from services.dub_versions import category_language as cl
        self.assertEqual(
            [cl("FR - ACTION"), cl("|DE| KINO"), cl("[IT] FILM"), cl("TR: FILMLER"), cl("ES| ESTRENOS"),
             cl("MARVEL MOVIES (MULTI)"), cl("MULTI-AUDIO 4K"), cl("FRENCH MOVIES"), cl("CINE LATINO"),
             cl("NL - FILMS"), cl("EN - NETFLIX"), cl("Français 2024")],
            ["fre", "ger", "ita", "tur", "spa", "multi", "multi", "fre", "spa", "dut", "eng", "fre"])

    def test_a_language_word_beats_a_country_code_and_unclear_codes_say_nothing(self):
        from services.dub_versions import category_language as cl
        self.assertEqual([cl("IN | TAMIL MOVIES"), cl("IN | MOVIES"), cl("UK - FILMS"), cl("AR | PELICULAS")],
                         ["tam", None, None, None])

    def test_no_language_or_subtitles_only(self):
        from services.dub_versions import category_language as cl
        self.assertEqual([cl("NETFLIX MOVIES"), cl("4K UHD"), cl("VOSTFR"), cl("FR - VOSTFR"),
                          cl("MULTI SUBS"), cl("ENGLISH SUBTITLED"), cl(""), cl("ACTION - 2024")],
                         [None] * 8)


class Base(unittest.TestCase):
    def setUp(self):
        from models.database import Movie, Provider, ProviderCategory, TentacleUser
        self.db = _db(self)
        self.root = Path(temp_dir(self))
        self.p = Provider(name="P", server_url="http://panel.test", username="u", password="p", active=True)
        self.db.add(self.p)
        self.db.commit()
        for cid, name, white in (("1", "EN - MOVIES", True), ("10", "FR - ACTION", False),
                                 ("11", "FR - DRAME", False), ("20", "DE - KINO", False),
                                 ("30", "MARVEL (MULTI)", False), ("40", "FR - VOSTFR", False)):
            self.db.add(ProviderCategory(provider_id=self.p.id, category_id=cid, category_name=name,
                                         type="movie", whitelisted=white))
        self.heat = self._film(949, "Heat", "1995", 100)
        self.up = self._film(14160, "Up", "2009", 101)
        self.me = TentacleUser(jellyfin_user_id="a" * 32, display_name="Lucas")
        self.gran = TentacleUser(jellyfin_user_id="b" * 32, display_name="Gran")
        self.db.add_all([self.me, self.gran])
        self.db.commit()
        self.listings = {
            "10": [{"stream_id": 500, "name": "FR - Heat", "tmdb": "949", "container_extension": "mkv"},
                   {"stream_id": 900, "name": "FR - Inconnu", "tmdb": "1"}],
            "11": [{"stream_id": 499, "name": "FR - Heat (VF)", "tmdb": 949}],
            "20": [{"stream_id": 600, "name": "DE - Heat", "tmdb": "949"}],
            "30": [{"stream_id": 700, "name": "Up (2009) MULTI", "tmdb": "14160"},
                   {"stream_id": 100, "name": "Heat (same stream as ours)", "tmdb": "949"}],
            "40": [{"stream_id": 800, "name": "Heat VOSTFR", "tmdb": "949"}],
        }

    def _film(self, tmdb_id, title, year, stream):
        from models.database import Movie
        folder = self.root / f"{title} ({year})"
        folder.mkdir()
        strm = folder / f"{title} ({year}).strm"
        strm.write_text(f"http://panel.test/movie/u/p/{stream}.mp4")
        m = Movie(tmdb_id=tmdb_id, title=title, year=year, source=f"provider_{self.p.id}",
                  provider_id=self.p.id, strm_path=str(strm))
        self.db.add(m)
        self.db.commit()
        return m

    def pick(self, user, code):
        from services import watch_prefs
        watch_prefs.save_person(self.db, user, {"audio_language": code})

    def run_sync(self, fail=()):
        from services.dub_versions import sync_versions
        self.client = Client(self.listings, fail)
        return sync_versions(self.db, self.p, self.client)

    def files(self, film):
        return sorted(f.name for f in Path(film.strm_path).parent.iterdir())


class Versions(Base):
    def test_nobody_picked_a_language_nothing_read_or_written(self):
        stats = self.run_sync()
        self.assertEqual(self.client.read, [])
        self.assertEqual(self.files(self.heat), ["Heat (1995).strm"])
        self.assertEqual(stats["written"], 0)

    def test_french_picked_writes_french_and_multi_beside_the_film(self):
        self.pick(self.gran, "fre")
        self.run_sync()
        self.assertEqual(sorted(self.client.read), ["10", "11", "30"])     # never DE, never subtitled
        self.assertEqual(self.files(self.heat), ["Heat (1995) - French.strm", "Heat (1995).strm"])
        self.assertEqual(self.files(self.up), ["Up (2009) - Multi-language.strm", "Up (2009).strm"])
        # The lowest stream of the language, as a link; the household's file untouched
        fr = Path(self.heat.strm_path).with_name("Heat (1995) - French.strm").read_text()
        self.assertEqual(fr, "http://panel.test/movie/u/p/499.mp4")
        self.assertEqual(Path(self.heat.strm_path).read_text(), "http://panel.test/movie/u/p/100.mp4")
        self.assertEqual(self.client.opened, [])

    def test_a_version_keeps_its_stream_while_listed(self):
        self.pick(self.gran, "fre")
        fr = Path(self.heat.strm_path).with_name("Heat (1995) - French.strm")
        fr.write_text("http://panel.test/movie/u/p/500.mkv")
        stats = self.run_sync()
        self.assertEqual(fr.read_text(), "http://panel.test/movie/u/p/500.mkv")
        self.assertEqual(stats["written"], 1)      # only Up's MULTI

    def test_the_households_own_language_gets_no_version(self):
        self.pick(self.me, "eng")                  # its chosen category is EN already
        self.run_sync()
        self.assertEqual(self.client.read, [])
        self.pick(self.gran, "ger")
        self.run_sync()
        self.assertEqual(self.files(self.heat), ["Heat (1995) - German.strm", "Heat (1995).strm"])

    def test_two_people_two_languages(self):
        self.pick(self.gran, "fre")
        self.pick(self.me, "ger")
        self.run_sync()
        self.assertEqual(self.files(self.heat), ["Heat (1995) - French.strm", "Heat (1995) - German.strm",
                                                 "Heat (1995).strm"])

    def test_nobody_wants_it_any_more_removed_without_reading(self):
        self.pick(self.gran, "fre")
        self.run_sync()
        self.pick(self.gran, "original")
        self.run_sync()
        self.assertEqual(self.client.read, [])
        self.assertEqual(self.files(self.heat), ["Heat (1995).strm"])
        self.assertEqual(self.files(self.up), ["Up (2009).strm"])

    def test_gone_from_a_complete_read_removed_kept_on_a_failed_one(self):
        self.pick(self.gran, "fre")
        self.run_sync()
        other = [{"stream_id": 901, "name": "FR - Autre", "tmdb": "2"}]
        self.listings["10"], self.listings["11"] = list(other), list(other)
        self.run_sync(fail={"30"})                 # one category down: nothing removed
        self.assertIn("Heat (1995) - French.strm", self.files(self.heat))
        self.assertIn("Up (2009) - Multi-language.strm", self.files(self.up))
        self.run_sync()                            # everything read: the French copy is gone
        self.assertEqual(self.files(self.heat), ["Heat (1995).strm"])
        self.assertIn("Up (2009) - Multi-language.strm", self.files(self.up))

    def test_an_empty_answer_removes_nothing(self):
        from models.database import ProviderCategory
        self.db.query(ProviderCategory).filter(ProviderCategory.category_id.in_(["10", "11"])).update(
            {"title_count": 120}, synchronize_session=False)
        self.db.commit()
        self.pick(self.gran, "fre")
        self.run_sync()
        self.listings["10"], self.listings["11"] = [], []
        self.run_sync()                            # FR categories answer []: kept
        self.assertIn("Heat (1995) - French.strm", self.files(self.heat))

    def test_nothing_ever_written_no_folder_is_listed(self):
        from services import dub_versions
        from unittest import mock
        with mock.patch.object(dub_versions, "version_files", side_effect=AssertionError("listed")):
            self.run_sync()

    def test_fix_it_in_place_still_possible_with_versions(self):
        from services.wrong_match import _folder_is_this_copys
        self.pick(self.gran, "fre")
        self.run_sync()
        self.assertIn("Heat (1995) - French.strm", self.files(self.heat))
        self.assertTrue(_folder_is_this_copys(self.db, self.heat))

    def test_film_without_its_own_file_loses_its_versions(self):
        self.pick(self.gran, "fre")
        self.run_sync()
        self.heat.strm_disabled = True             # kept as a download
        self.db.commit()
        self.run_sync()
        self.assertEqual(self.files(self.heat), ["Heat (1995).strm"])

    def test_deleting_the_film_deletes_its_versions(self):
        from services.media_files import delete_movie_files
        self.pick(self.gran, "fre")
        self.run_sync()
        folder = Path(self.heat.strm_path).parent
        delete_movie_files(self.heat.strm_path)
        self.assertFalse(folder.exists())

    def test_waiting_shows_the_film_counts(self):
        from services import dub_versions, sync
        from unittest import mock
        seen = []
        self.pick(self.gran, "fre")
        with mock.patch.object(sync, "_pause_between_categories",
                               side_effect=lambda c, db, cb, phase, cat, stats: seen.append(stats)):
            dub_versions.sync_versions(self.db, self.p, Client(self.listings), progress_stats={"new": 40})
        self.assertTrue(seen and all(s == {"new": 40} for s in seen))

    def test_dead_stream_remove_takes_versions_even_without_the_film_file(self):
        from services import stream_health
        from models.database import StreamHealth
        self.pick(self.gran, "fre")
        self.run_sync()
        strm = Path(self.heat.strm_path)
        strm.unlink()
        e = StreamHealth(media_type="movie", tmdb_id=949, title="Heat", strm_path=str(strm))
        self.db.add(e)
        self.db.commit()
        stream_health.remove_dead_stream(self.db, e.id)
        self.assertFalse((strm.parent / "Heat (1995) - French.strm").exists())

    def test_a_blocked_stream_never_comes_back_as_a_version(self):
        from models.database import BlockedStream
        self.db.add(BlockedStream(provider_id=self.p.id, media_type="movie", stream_key="499"))
        self.db.commit()
        self.pick(self.gran, "fre")
        self.run_sync()
        fr = Path(self.heat.strm_path).with_name("Heat (1995) - French.strm").read_text()
        self.assertEqual(fr, "http://panel.test/movie/u/p/500.mkv")

    def test_another_providers_version_goes(self):
        from models.database import Provider
        self.db.add(Provider(name="Other", server_url="http://other.test", username="x", password="y"))
        self.db.commit()
        self.pick(self.gran, "fre")
        old = Path(self.heat.strm_path).with_name("Heat (1995) - German.strm")
        old.write_text("http://other.test/movie/x/y/77.mp4")
        self.pick(self.me, "ger")
        self.run_sync(fail={"20"})                 # even on an incomplete read
        self.assertFalse(old.exists())

    def test_an_always_empty_category_doesnt_stop_the_cleanup(self):
        from models.database import ProviderCategory
        self.db.add(ProviderCategory(provider_id=self.p.id, category_id="12", category_name="FR - NOUVEAUTES",
                                     type="movie", whitelisted=False))
        self.db.commit()
        self.pick(self.gran, "fre")
        self.run_sync()
        self.listings["10"] = self.listings["11"] = [{"stream_id": 901, "name": "FR - Autre", "tmdb": "2"}]
        self.run_sync()
        self.assertNotIn("Heat (1995) - French.strm", self.files(self.heat))

    def test_categories_naming_no_language_count_as_the_households_own(self):
        from models.database import ProviderCategory
        self.db.query(ProviderCategory).filter(ProviderCategory.category_id == "1").update(
            {"category_name": "ACTION"}, synchronize_session=False)
        self.db.commit()
        self.pick(self.me, "eng")                  # the household's first subtitle language
        self.run_sync()
        self.assertEqual(self.client.read, [])

    def test_a_bad_catalogue_entry_is_skipped(self):
        self.listings["10"].insert(0, {"stream_id": None, "tmdb": "949"})
        self.listings["10"].insert(0, {"stream_id": "abc", "tmdb": "949"})
        self.pick(self.gran, "fre")
        self.run_sync()
        self.assertIn("Heat (1995) - French.strm", self.files(self.heat))

    def test_a_persons_own_file_without_a_stream_link_is_never_removed(self):
        mine = Path(self.heat.strm_path).with_name("Heat (1995) - Spanish.strm")
        mine.write_text("/media/extras/heat-spanish.mkv")
        from services.media_files import delete_movie_files
        delete_movie_files(self.heat.strm_path)
        self.assertTrue(mine.exists())

    def test_two_rows_on_one_file_are_left_alone(self):
        from models.database import Movie
        self.db.add(Movie(tmdb_id=1, title="Heat", year="1995", source=f"provider_{self.p.id}",
                          provider_id=self.p.id, strm_path=self.heat.strm_path))
        self.db.commit()
        self.pick(self.gran, "fre")
        stats = self.run_sync()
        self.assertEqual(self.files(self.heat), ["Heat (1995).strm"])
        self.assertEqual(stats["removed"], 0)

    def test_the_background_pass_stands_aside_for_live_tv(self):
        from services.dub_versions import sync_versions

        class Busy:
            def would_wait(self):
                return True

            def __call__(self):
                raise AssertionError("waited")
        self.pick(self.gran, "fre")
        c = Client(self.listings)
        c.job_pause = Busy()
        sync_versions(self.db, self.p, c, stand_aside=True)
        self.assertEqual(c.read, [])

    def test_an_older_address_of_this_provider_is_still_its_own(self):
        self.pick(self.gran, "fre")
        self.pick(self.me, "ger")
        old = Path(self.heat.strm_path).with_name("Heat (1995) - German.strm")
        old.write_text("http://old-panel.test/movie/u/p/600.mp4")
        self.run_sync(fail={"20"})
        self.assertTrue(old.exists())

    def test_a_copy_tagged_with_the_wrong_film_is_skipped(self):
        self.listings["11"] = [{"stream_id": 450, "name": "FR - Ronin (1998)", "tmdb": "949"}]
        self.listings["10"] = [{"stream_id": 460, "name": "FR - Le Casse (1995)", "tmdb": "949"}]
        self.pick(self.gran, "fre")
        self.run_sync()
        fr = Path(self.heat.strm_path).with_name("Heat (1995) - French.strm").read_text()
        self.assertEqual(fr, "http://panel.test/movie/u/p/460.mp4")   # translated title, right year

    def test_a_blocked_version_goes_even_on_an_incomplete_read(self):
        from models.database import BlockedStream
        self.pick(self.gran, "fre")
        self.run_sync()
        self.db.add(BlockedStream(provider_id=self.p.id, media_type="movie", stream_key="499"))
        self.db.commit()
        self.listings["10"] = []
        self.run_sync(fail={"10", "11"})
        self.assertNotIn("Heat (1995) - French.strm", self.files(self.heat))

    def test_a_short_title_inside_another_label_is_no_match(self):
        self.listings["30"] = [{"stream_id": 701, "name": "Pick Up Artist (1987)", "tmdb": "14160"}]
        self.pick(self.gran, "fre")
        self.run_sync()
        self.assertEqual(self.files(self.up), ["Up (2009).strm"])

    def test_an_empty_answer_from_a_category_that_listed_copies_removes_nothing(self):
        self.pick(self.gran, "fre")
        self.run_sync()
        self.listings["10"], self.listings["11"] = [], []
        self.run_sync()
        self.assertIn("Heat (1995) - French.strm", self.files(self.heat))

    def test_container_is_cleaned(self):
        self.listings["11"] = [{"stream_id": 499, "name": "FR - Heat", "tmdb": "949", "container_extension": ".mkv "}]
        self.pick(self.gran, "fre")
        self.run_sync()
        fr = Path(self.heat.strm_path).with_name("Heat (1995) - French.strm").read_text()
        self.assertEqual(fr, "http://panel.test/movie/u/p/499.mkv")

    def test_someone_elses_file_is_never_touched(self):
        self.pick(self.gran, "fre")
        other = Path(self.heat.strm_path).with_name("Heat (1995) - Directors Cut.strm")
        other.write_text("x")
        self.run_sync()
        self.listings["10"] = self.listings["11"] = [{"stream_id": 901, "name": "FR - Autre", "tmdb": "2"}]
        self.run_sync()
        self.assertNotIn("Heat (1995) - French.strm", self.files(self.heat))
        self.assertTrue(other.exists())


class Prefs(Base):
    def test_films_in_starts_usual_and_is_theirs(self):
        from services import watch_prefs as W
        p = W.for_person(self.db, self.gran)
        self.assertEqual((p["audio_language"], p["audio_version"], p["own"]["audio_language"]),
                         ("original", "", False))
        p = W.save_person(self.db, self.gran, {"audio_language": "fra"})
        self.assertEqual((p["audio_language"], p["audio_version"], p["own"]["audio_language"]),
                         ("fre", "French", True))
        with self.assertRaises(ValueError):
            W.save_person(self.db, self.gran, {"audio_language": "klingon"})

    def test_household_starting_point(self):
        from services import dub_versions, watch_prefs as W
        W.save_defaults(self.db, {"audio_language": "spa"})
        self.assertEqual(W.for_person(self.db, self.me)["audio_language"], "spa")
        self.assertEqual(dub_versions.wanted_languages(self.db), {"spa"})

    def test_jellyfin_gets_the_audio_language_and_takes_back_only_its_own(self):
        from services import watch_prefs as W
        W.save_person(self.db, self.gran, {"audio_language": "fre"})
        conf, rec = W.jellyfin_audio({"AudioLanguagePreference": None}, W.for_person(self.db, self.gran), "")
        self.assertEqual(conf["AudioLanguagePreference"], "fre")
        W.save_person(self.db, self.gran, {"audio_language": "original"})
        conf, rec = W.jellyfin_audio(conf, W.for_person(self.db, self.gran), rec)
        self.assertEqual((conf["AudioLanguagePreference"], rec), (None, ""))

    def test_their_own_jellyfin_choice_comes_back(self):
        from services import watch_prefs as W
        W.save_person(self.db, self.gran, {"audio_language": "fre"})
        conf, rec = W.jellyfin_audio({"AudioLanguagePreference": "jpn"}, W.for_person(self.db, self.gran), "")
        self.assertEqual(conf["AudioLanguagePreference"], "fre")
        W.save_person(self.db, self.gran, {"audio_language": "ger"})
        conf, rec = W.jellyfin_audio(conf, W.for_person(self.db, self.gran), rec)
        self.assertEqual(conf["AudioLanguagePreference"], "ger")
        W.reset_person(self.db, self.gran)
        conf, rec = W.jellyfin_audio(conf, W.for_person(self.db, self.gran), rec)
        self.assertEqual((conf["AudioLanguagePreference"], rec), ("jpn", ""))
        # Never touched while they keep the usual version
        conf, rec = W.jellyfin_audio({"AudioLanguagePreference": "jpn"}, W.for_person(self.db, self.gran), "")
        self.assertEqual((conf["AudioLanguagePreference"], rec), ("jpn", ""))

    def test_already_theirs_is_not_claimed(self):
        from services import watch_prefs as W
        W.save_person(self.db, self.gran, {"audio_language": "fre"})
        conf, rec = W.jellyfin_audio({"AudioLanguagePreference": "fre"}, W.for_person(self.db, self.gran), "")
        self.assertEqual(rec, "")
        W.save_person(self.db, self.gran, {"audio_language": "original"})
        conf, _ = W.jellyfin_audio(conf, W.for_person(self.db, self.gran), rec)
        self.assertEqual(conf["AudioLanguagePreference"], "fre")

    def test_subtitles_when_the_sound_isnt_mine_keep_the_comparison(self):
        from services import watch_prefs as W
        W.save_person(self.db, self.gran, {"audio_language": "fre", "subtitle_mode": "foreign"})
        p = W.for_person(self.db, self.gran)
        conf = W.jellyfin_configuration({}, p, W.SUBTITLE_FIELDS)
        conf, written = W.jellyfin_audio(conf, p, "")
        self.assertEqual((conf["AudioLanguagePreference"], written), ("eng", ""))

    def test_route_accepts_films_in(self):
        from routers.subtitles import _Prefs, _set
        self.assertEqual(_set(_Prefs(audio_language="fre")), {"audio_language": "fre"})


if __name__ == "__main__":
    unittest.main()
