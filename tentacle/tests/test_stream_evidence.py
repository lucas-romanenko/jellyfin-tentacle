"""Possible wrong movies found without anyone playing them (#309).

The nightly runtime check sees only titles Jellyfin has probed (on first play:
0.1 % of one install's streamed films). The provider's own TMDB id and the
stream length the health sweep's catalogue answer carries already reach
Tentacle; these tests pin that they are kept (no request of their own, never
failing the sync), what counts as a contradiction, and that each check owns
its own flags.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from unittest import mock

from web_stubs import _ensure_web_stubs  # noqa: E402

_ensure_web_stubs()

import models.database as mdb  # noqa: E402
from models.database import MatchSuspect, Movie, StreamEvidence  # noqa: E402
from nightly_harness import NightlyHarness, FakeTMDB  # noqa: E402
from services import stream_evidence as se  # noqa: E402
from services import wrong_match  # noqa: E402


class TestReading(unittest.TestCase):
    def test_duration(self):
        self.assertEqual(7147, se.duration_seconds({"duration_secs": 7147}))
        self.assertEqual(7147, se.duration_seconds({"duration_secs": "7147"}))
        self.assertEqual(7147, se.duration_seconds({"duration": "01:59:07"}))
        self.assertIsNone(se.duration_seconds({"duration_secs": 0}))
        self.assertIsNone(se.duration_seconds({"duration_secs": 30}), "under a minute is no film length")
        self.assertIsNone(se.duration_seconds({}))
        self.assertIsNone(se.duration_seconds(None))
        self.assertIsNone(se.duration_seconds({"duration_secs": True}))

    def test_sequel_numbers(self):
        self.assertTrue(se.sequel_conflict("Film 2", "Film"))
        self.assertTrue(se.sequel_conflict("Film", "Film 2: The Return"))
        self.assertTrue(se.sequel_conflict("Film II", "Film 3"))
        self.assertFalse(se.sequel_conflict("Film 2", "Film II"))
        self.assertFalse(se.sequel_conflict("Apollo 13", "Apollo 13"))
        self.assertFalse(se.sequel_conflict("Film 2", "Other Film"), "only parts of the same series")
        self.assertFalse(se.sequel_conflict("9", "9"))

    def test_a_sequel_known_by_its_subtitle_is_no_conflict(self):
        """Review: these are correct matches."""
        for label, film in (("Avatar 2", "Avatar: The Way of Water"), ("Dune 2", "Dune: Part Two"),
                            ("Top Gun 2", "Top Gun: Maverick"), ("Avengers 4", "Avengers: Endgame"),
                            ("Joker 2", "Joker: Folie à Deux"),
                            ("Sicario 2: Day of the Soldado", "Sicario: Day of the Soldado")):
            self.assertFalse(se.sequel_conflict(label, film), (label, film))

    def test_the_stated_year_is_never_part_of_the_title(self):
        self.assertEqual(2019, se.stated_year("Film (2019)", "Film"))
        self.assertEqual(2019, se.stated_year("EN - Film - 2019", "Film"))
        self.assertIsNone(se.stated_year("Wonder Woman 1984", "Wonder Woman 1984"))
        self.assertIsNone(se.stated_year("Death Race 2000", "Death Race 2000"))
        self.assertIsNone(se.stated_year("Escape from New York 1997", "Escape from New York"))
        self.assertIsNone(se.stated_year("Wonder Woman (1984)", "Wonder Woman 1984"),
                          "the title's own digits, even in brackets")

    def test_same_title(self):
        self.assertTrue(se.same_title("The Decline", "Decline"))
        self.assertTrue(se.same_title("Fast & Furious", "Fast and Furious"))
        self.assertFalse(se.same_title("The Decline", "The Decline of Western Civilization"))

    def test_a_whole_minute_length_equal_to_a_tmdb_runtime_is_metadata(self):
        ev = StreamEvidence(provider_seconds=98 * 60)
        self.assertIsNone(se.provider_minutes(ev, copied_runtime=98))
        self.assertEqual(98, se.provider_minutes(ev, copied_runtime=None))
        self.assertEqual(119, se.provider_minutes(StreamEvidence(provider_seconds=119 * 60 + 7), 119))


class FakeDetailsTMDB:
    """TMDB details only; ``down`` answers like a 429 (None + failed)."""
    def __init__(self, films):
        self.films = films
        self.calls = []
        self.down = False
        self.cached = set()

    def get_movie_details(self, tmdb_id):
        self.calls.append(tmdb_id)
        return None if self.down else self.films.get(tmdb_id)

    def _lookup_failed(self):
        return self.down

    def _cache_lookup(self, key):
        return (int(key.split(":")[1]) in self.cached, None)


class _Base(NightlyHarness):
    def setUp(self):
        super().setUp()
        self.add_category("1", name="MOVIES")
        self.add_category("2", name="MORE")
        self.catalogue_movies("1", [f"Movie {i}" for i in range(60)])
        self.catalogue_movies("2", [f"Doc {i}" for i in range(60)], first_tmdb=3000)
        self.hints = {}   # stream id -> the provider's "tmdb" field
        real = self.client.get_vod_streams

        def with_hints(cat_id):
            out = real(cat_id)
            for s in out:
                if s["stream_id"] in self.hints:
                    s["tmdb"] = str(self.hints[s["stream_id"]])
            return out
        self.client.get_vod_streams = with_hints
        self.target = FakeTMDB.ids["Movie 9"]   # stream id == tmdb id in the harness
        self.other = 777001
        self.tmdb = FakeDetailsTMDB({self.other: {"tmdb_id": self.other, "title": "Movie 9", "year": "2011",
                                                  "runtime": 119},
                                     777002: {"tmdb_id": 777002, "title": "Something Else", "year": "2010",
                                              "runtime": 90}})

    def ev(self, tmdb_id):
        return self.db.query(StreamEvidence).filter(StreamEvidence.stream_key == str(tmdb_id)).first()

    def check(self, **kw):
        self.db.expire_all()
        return se.check_stream_evidence(self.db, tmdb=self.tmdb, **kw)

    def flag(self, tmdb_id):
        self.db.expire_all()
        return self.db.query(MatchSuspect).filter(MatchSuspect.tmdb_id == tmdb_id).first()

    def set_movie(self, tmdb_id, **kw):
        m = self.db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
        for k, v in kw.items():
            setattr(m, k, v)
        self.db.commit()

    def set_ev(self, tmdb_id, **kw):
        e = self.ev(tmdb_id)
        for k, v in kw.items():
            setattr(e, k, v)
        self.db.commit()


class TestKeptFromTheSync(_Base):
    def test_every_listed_stream_is_kept_with_its_label_and_the_panels_id(self):
        self.hints[self.target] = self.other
        self.night()
        self.assertEqual(120, self.db.query(StreamEvidence).count())
        e = self.ev(self.target)
        self.assertEqual(("Movie 9 (2010)", self.other, self.provider.id, "movie"),
                         (e.label, e.provider_tmdb_id, e.provider_id, e.media_type))
        self.assertIsNone(self.ev(FakeTMDB.ids["Movie 8"]).provider_tmdb_id)

    def test_a_stream_no_longer_listed_is_pruned(self):
        self.night()
        self.client.movies["1"] = [x for x in self.client.movies["1"] if x[1] != self.target]
        self.night()
        self.assertIsNone(self.ev(self.target))
        self.assertIsNotNone(self.ev(FakeTMDB.ids["Movie 8"]))

    def test_nothing_is_pruned_on_a_night_part_of_the_catalogue_was_unread(self):
        self.night()
        self.client.raise_for.add("2")
        self.client.movies["1"] = [x for x in self.client.movies["1"] if x[1] != self.target]
        self.night()
        self.assertIsNotNone(self.ev(self.target))
        self.assertIsNotNone(self.ev(3005), "the unread category's streams stay")

    def test_a_failure_keeping_it_never_fails_the_sync(self):
        with mock.patch.object(se, "StreamEvidence", side_effect=RuntimeError("boom")):
            self.night()
        self.assertIsNotNone(self.movie(self.target), "films still imported")
        self.assertEqual(0, self.db.query(StreamEvidence).count())

    def test_a_relabelled_stream_forgets_its_old_length(self):
        self.night()
        self.set_ev(self.target, provider_seconds=5000)
        self.client.movies["1"] = [("Movie 99" if sid == self.target else t, sid) for t, sid in self.client.movies["1"]]
        FakeTMDB.ids["Movie 99"] = 888999
        self.night()
        self.assertIsNone(self.ev(self.target).provider_seconds)


class TestListingAndSweepTogether(_Base):
    def test_a_listing_without_an_id_keeps_the_one_get_vod_info_gave(self):
        self.night()
        self.set_ev(self.target, provider_tmdb_id=555, provider_seconds=7147)
        self.night()
        e = self.ev(self.target)
        self.assertEqual((555, 7147), (e.provider_tmdb_id, e.provider_seconds))

    def test_the_first_listing_keeps_a_length_the_sweep_saved_before_it(self):
        se.record_vod_info(self.db, self.provider.id, str(self.target), {"duration_secs": 7147})
        self.night()
        e = self.ev(self.target)
        self.assertEqual(("Movie 9 (2010)", 7147), (e.label, e.provider_seconds))


class TestKeptFromTheHealthSweep(_Base):
    def test_the_catalogue_answer_it_already_gets_keeps_its_length(self):
        from services import stream_health
        self.night()
        self.provider.provider_type = "xtream"
        self.db.commit()
        client = mock.MagicMock()
        client.get_vod_info.return_value = {"info": {"duration_secs": 7147, "tmdb_id": "555"}, "movie_data": {}}
        with mock.patch("services.xtream_client.XtreamClient", return_value=client):
            alive = stream_health.check_stream(self.db, "movie", "movie", self.target,
                                               f"http://provider/movie/u/p/{self.target}.mp4", self.provider)
        self.assertTrue(alive)
        self.assertEqual(1, client.get_vod_info.call_count, "no request of its own")
        e = self.ev(self.target)
        self.db.refresh(e)
        self.assertEqual((7147, 555), (e.provider_seconds, e.provider_tmdb_id))

    def test_an_empty_answer_keeps_nothing(self):
        from services import stream_health
        self.night()
        self.provider.provider_type = "xtream"
        self.db.commit()
        client = mock.MagicMock()
        client.get_vod_info.return_value = {"info": []}
        with mock.patch("services.xtream_client.XtreamClient", return_value=client):
            self.assertFalse(stream_health.check_stream(self.db, "movie", "movie", self.target,
                                                        "http://provider/movie/u/p/1.mp4", self.provider))
        self.assertIsNone(self.ev(self.target).provider_seconds)


class TestWhatIsSuspect(_Base):
    def setUp(self):
        super().setUp()
        self.night()
        for m in self.db.query(Movie):
            m.year, m.runtime = "2010", 98
        self.db.commit()

    def test_nothing_contradicted_nothing_flagged(self):
        r = self.check()
        self.assertEqual(120, r["compared"])
        self.assertEqual(0, r["flagged"])
        self.assertEqual(0, self.db.query(MatchSuspect).count())
        self.assertEqual([], self.tmdb.calls, "TMDB only for streams whose provider id names another film")

    def test_the_providers_id_naming_the_labelled_film_flags_it_with_a_suggestion(self):
        self.set_ev(self.target, provider_tmdb_id=self.other)
        r = self.check()
        self.assertEqual(1, r["flagged"])
        f = self.flag(self.target)
        self.assertEqual(("evidence", self.other), (f.reason, f.suggested_tmdb_id))
        self.assertIn("Your provider says this stream is “Movie 9” (2011)", f.detail)

    def test_an_unrelated_provider_id_is_noise(self):
        self.set_ev(self.target, provider_tmdb_id=777002)
        self.assertEqual(0, self.check()["flagged"])

    def test_a_provider_film_years_away_from_the_label_is_noise(self):
        self.tmdb.films[self.other]["year"] = "1985"
        self.set_ev(self.target, provider_tmdb_id=self.other)
        self.assertEqual(0, self.check()["flagged"])

    def test_a_far_length_flags_it(self):
        self.set_ev(self.target, provider_seconds=119 * 60 + 7)
        self.check()
        f = self.flag(self.target)
        self.assertEqual((98, 119), (f.expected_minutes, f.actual_minutes))
        self.assertIn("Plays 119 min — this film is 98 min", f.detail)

    def test_a_shorter_cut_is_not_flagged(self):
        self.set_ev(self.target, provider_seconds=(98 - 11) * 60 + 5)
        self.assertEqual(0, self.check()["flagged"])

    def test_a_length_copied_from_the_providers_film_is_not_a_measurement(self):
        self.tmdb.films[self.other].update(title="Another", runtime=100)   # the id alone is no evidence here
        self.set_ev(self.target, provider_tmdb_id=self.other, provider_seconds=119 * 60)
        self.check()
        self.assertIsNotNone(self.flag(self.target), "whole minutes, but no TMDB runtime it copies")
        self.tmdb.films[self.other].update(title="Movie 9", runtime=119)
        self.check()
        f = self.flag(self.target)
        self.assertNotIn("Plays", f.detail, "119 whole minutes = the provider's film's runtime: metadata")
        self.assertIsNone(f.actual_minutes)

    def test_a_sequel_number_flags_it(self):
        self.set_movie(self.target, title="Film")
        self.set_ev(self.target, label="Film 2 (2010)")
        self.check()
        self.assertIn("Your provider calls it “Film 2”", self.flag(self.target).detail)

    def test_a_label_year_two_apart_flags_it(self):
        self.set_ev(self.target, label="Movie 9 (2007)")
        self.check()
        self.assertIn("label says 2007, this film is 2010", self.flag(self.target).detail)
        self.set_ev(self.target, label="Movie 9 (2009)")
        self.check()
        self.assertIsNone(self.flag(self.target), "one year apart is release-date noise; the flag goes")

    def test_a_year_in_the_title_is_not_a_release_year(self):
        self.set_movie(self.target, title="Death Race 2000", year="1975")
        self.set_ev(self.target, label="Death Race 2000")
        self.assertEqual(0, self.check()["flagged"])

    def test_a_length_copied_from_an_unrelated_provider_film_is_not_shown_as_played(self):
        """Review: the panel's id names another film (no title match) and its
        whole-minute length is that film's runtime: metadata, not a length."""
        self.tmdb.films[777002]["runtime"] = 110
        self.set_ev(self.target, provider_tmdb_id=777002, provider_seconds=110 * 60)
        self.assertEqual(0, self.check()["flagged"])

    def test_a_provider_labelling_with_other_years_everywhere_is_not_believed(self):
        for i in range(40):
            self.set_ev(FakeTMDB.ids[f"Movie {i}"], label=f"Movie {i} (2001)")
        r = self.check()
        self.assertEqual(0, r["flagged"])
        self.assertEqual([self.provider.id], r["years_ignored_for"])

    def test_tmdb_down_is_not_no_such_film_and_keeps_the_flag(self):
        self.set_ev(self.target, provider_tmdb_id=self.other)
        self.check()
        self.tmdb.down = True
        r = self.check()
        self.assertIsNotNone(self.flag(self.target), "an unanswered lookup never clears a flag")
        self.assertEqual(0, r["cleared"])

    def test_the_nightly_cap(self):
        self.set_ev(self.target, provider_tmdb_id=self.other)
        self.set_ev(FakeTMDB.ids["Movie 8"], provider_tmdb_id=777002)
        r = self.check(cap=1)
        self.assertEqual(1, r["tmdb_lookups"])
        self.assertEqual(1, len(self.tmdb.calls))

    def test_cached_details_do_not_count_against_the_cap(self):
        self.tmdb.cached = {self.other, 777002}
        self.set_ev(self.target, provider_tmdb_id=self.other)
        self.set_ev(FakeTMDB.ids["Movie 8"], provider_tmdb_id=777002)
        r = self.check(cap=0)
        self.assertEqual(0, r["tmdb_lookups"])
        self.assertIsNotNone(self.flag(self.target))

    def test_a_download_is_not_checked(self):
        self.set_ev(self.target, provider_seconds=200 * 60 + 1)
        self.set_movie(self.target, source="radarr")
        self.assertEqual(0, self.check()["flagged"])


class TestWhoOwnsTheFlags(_Base):
    def setUp(self):
        super().setUp()
        self.night()
        for m in self.db.query(Movie):
            m.year, m.runtime = "2010", 98
        self.db.commit()
        self.set_ev(self.target, provider_tmdb_id=self.other)

    def runtime_check(self, probed):
        mdb.set_setting(self.db, "jellyfin_url", "http://jf")
        mdb.set_setting(self.db, "jellyfin_api_key", "k")
        items = [{"Id": f"jf-{t}", "ProviderIds": {"Tmdb": str(t)}, "Path": "/x.strm",
                  "MediaSources": [{"Path": "/x.strm", "RunTimeTicks": int(mins * 600_000_000),
                                    "MediaStreams": [{"Type": "Video"}, {"Type": "Audio"}]}]}
                 for t, mins in probed.items()]
        jf = mock.MagicMock()
        jf.return_value.query_movies_with_media_sources.return_value = items
        with mock.patch("services.jellyfin.JellyfinService", jf):
            return wrong_match.check_runtime_mismatches(self.db)

    def test_an_evidence_flag_survives_the_runtime_check(self):
        self.check()
        self.runtime_check({})
        self.assertEqual("evidence", self.flag(self.target).reason)

    def test_a_runtime_flag_survives_the_evidence_check(self):
        other = FakeTMDB.ids["Movie 3"]
        self.runtime_check({other: 150})
        self.assertIsNone(self.flag(other).reason)
        self.check()
        self.assertIsNotNone(self.flag(other), "the evidence check clears only its own flags")
        self.assertIsNone(self.flag(other).reason)

    def test_a_played_length_that_confirms_it_takes_the_flag_over(self):
        self.check()
        self.runtime_check({self.target: 150})
        self.assertIsNone(self.flag(self.target).reason)
        self.set_ev(self.target, provider_tmdb_id=None)
        self.check()
        self.assertIsNotNone(self.flag(self.target), "the played length still says so")

    def test_its_fine_stays_fine(self):
        self.check()
        f = self.flag(self.target)
        f.dismissed = True
        self.db.commit()
        self.check()
        self.assertTrue(self.flag(self.target).dismissed)
        self.assertEqual(1, self.db.query(MatchSuspect).count())

    def test_a_film_not_compared_tonight_keeps_its_flag(self):
        """Review: an unreadable .strm (a mount hiccup) is no all-clear; the
        flag stays, so the admins are not told about it again tomorrow."""
        self.check()
        with mock.patch("services.wrong_match.stream_key_from_strm", return_value=None):
            self.assertEqual(0, self.check()["cleared"])
        self.assertIsNotNone(self.flag(self.target))
        self.assertEqual(0, self.check()["flagged"], "not new again")

    def test_one_check_at_a_time(self):
        se._run_lock.acquire()
        try:
            self.assertEqual({"busy": True, "flagged": 0}, se.check_stream_evidence(self.db, tmdb=self.tmdb, wait=False))
        finally:
            se._run_lock.release()

    def test_a_film_fixed_with_fix_it_is_not_flagged_again(self):
        """Review: after Fix it the label names the old film by definition."""
        mdb_ = __import__("models.database", fromlist=["MatchOverride"])
        self.db.add(mdb_.MatchOverride(provider_id=self.provider.id, media_type="movie",
                                       stream_key=str(self.target), tmdb_id=self.target))
        self.db.commit()
        self.assertEqual(0, self.check()["flagged"])
        self.assertIsNone(self.flag(self.target))

    def test_a_played_length_that_matches_clears_a_length_flag(self):
        """Review: the panel's length was wrong; Jellyfin measured the film's."""
        self.set_ev(self.target, provider_tmdb_id=None, provider_seconds=119 * 60 + 7)
        self.check()
        self.assertIn("Plays 119", self.flag(self.target).detail)
        self.runtime_check({self.target: 98})
        self.assertEqual("evidence", self.flag(self.target).reason, "the runtime check leaves it to its owner")
        self.check()
        self.assertIsNone(self.flag(self.target), "the played length speaks for the length now")

    def test_tmdb_down_keeps_the_providers_reason_and_suggestion(self):
        self.set_ev(self.target, provider_seconds=119 * 60 + 7)
        self.check()
        self.assertEqual(self.other, self.flag(self.target).suggested_tmdb_id)
        self.tmdb.down = True
        self.check()
        f = self.flag(self.target)
        self.assertEqual(self.other, f.suggested_tmdb_id)
        self.assertIn("Your provider says this stream is", f.detail)
        self.assertIn("Plays 119", f.detail)

    def test_ignored_years_keep_an_existing_flag(self):
        self.set_ev(self.target, provider_tmdb_id=None, label="Movie 9 (2001)")
        self.check()
        self.assertIsNotNone(self.flag(self.target))
        for i in range(40):
            self.set_ev(FakeTMDB.ids[f"Movie {i}"], label=f"Movie {i} (2001)")
        r = self.check()
        self.assertEqual(0, r["cleared"])
        self.assertIsNotNone(self.flag(self.target), "kept, so it is never told again as new")

    def test_a_flag_whose_contradiction_is_gone_is_cleared(self):
        self.check()
        self.set_ev(self.target, provider_tmdb_id=None)
        self.assertEqual(1, self.check()["cleared"])
        self.assertIsNone(self.flag(self.target))


class TestFixIt(_Base):
    def setUp(self):
        super().setUp()
        self.night()
        self.set_movie(self.target, year="2010", runtime=98)
        self.set_ev(self.target, provider_tmdb_id=self.other, provider_seconds=119 * 60 + 7)
        self.check()

    def test_the_suggested_film_comes_first_with_the_providers_length(self):
        fake = mock.MagicMock()
        fake.get_movie_details.side_effect = lambda i: self.tmdb.films.get(i)
        fake._request.return_value = {"results": [{"id": 4242, "title": "Movie 9 Again", "release_date": "2012-01-01",
                                                   "popularity": 50}]}
        fake._lookup_failed.return_value = False
        fake._similarity.return_value = 0.5
        with mock.patch.object(wrong_match, "_tmdb", lambda db: fake), \
                mock.patch.object(wrong_match, "probe_info", return_value={"minutes": None, "audio_languages": []}):
            r = wrong_match.suggest_matches(self.db, self.target)
        self.assertEqual(119, r["actual_minutes"], "not played yet: the provider's length is the clue")
        self.assertEqual(self.other, r["candidates"][0]["tmdb_id"])
        self.assertTrue(r["candidates"][0]["suggested"])
        self.assertFalse(r["candidates"][1]["suggested"])


class TestTellingTheAdmins(unittest.TestCase):
    def test_once_in_jellyfin_no_push(self):
        db = mock.MagicMock()
        with mock.patch("services.admin_alerts._tell_admins") as tell, \
                mock.patch("models.database.log_activity") as log:
            wrong_match.tell_admins_new_suspects(db, 2)
        tell.assert_called_once_with(db, "Possible wrong movies",
                                     "2 films may be the wrong one: Server → Health → Possible wrong movies",
                                     push=False)
        log.assert_called_once()
        self.assertEqual("1 film may be the wrong one: Server → Health → Possible wrong movies",
                         wrong_match.suspects_message(1))


if __name__ == "__main__":
    unittest.main()
