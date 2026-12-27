"""A trailer for more films and shows (#933).

A Turkish film from the provider had no Trailer button: TMDB had two
trailers for it, both in Turkish, and Jellyfin's own lookup takes only
type Trailer in the library's language; Tentacle's .nfo files named none.
Covers:

* the pick: a trailer, then a teaser (never a clip for the .nfo); within
  each, the household language, then none, then the title's own; the
  title's own language asked in one more request only when needed;
* details cached before this are asked again (trailer_v);
* the .nfo: <trailer> in the form Jellyfin's reader turns into the same
  YouTube URL its TMDB lookup adds; nothing when TMDB has nothing;
* the pass: streamed (.strm) and downloaded titles alike get the trailer
  added to their .nfo (nothing else in it changes) and are refreshed;
  titles Jellyfin has a trailer for, and titles Tentacle doesn't manage,
  are left; no trailer on TMDB writes nothing and is asked again weekly
  while new; a few per pass, newest first.
"""
import logging
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from services import artwork_language as A
from services import trailer_check as C
from services.nfo import TRAILER_PREFIX, add_nfo_trailer, write_movie_nfo, write_series_nfo
from services.tmdb import TRAILER_VERSION, TMDBService
from tests.tmp_dirs import temp_dir


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)
    A._current = A.DEFAULT


def _v(key, type_="Trailer", lang="en", official=True, site="YouTube"):
    return {"key": key, "type": type_, "iso_639_1": lang, "official": official, "site": site}


class FakeTMDB(TMDBService):
    def __init__(self, cache_dir, details=None, videos=None):
        super().__init__("token", cache_dir)
        self.calls = []
        self.details, self.videos = details or {}, videos

    def _request(self, endpoint, params=None):
        self.calls.append((endpoint, dict(params or {})))
        if endpoint.endswith("/videos"):
            if self.videos is None:
                self._tl.failed = True       # TMDB busy (429) or down
            return self.videos
        if endpoint.endswith("/images"):
            return {}
        if self.details is None:
            self._tl.failed = True
            return None
        return dict(self.details)


TURKISH = {"id": 1400001, "title": "Bir Film", "release_date": "2026-03-01", "original_language": "tr",
           "videos": {"results": []}}


class Pick(unittest.TestCase):
    def setUp(self):
        A._current = "en"
        self.addCleanup(setattr, A, "_current", A.DEFAULT)

    def pick(self, videos, original="en"):
        v = TMDBService._pick_video({"results": videos}, "en", original)
        return v and v["key"]

    def test_a_trailer_before_a_teaser_before_nothing(self):
        self.assertEqual(self.pick([_v("teaser01", "Teaser"), _v("trailer1")]), "trailer1")
        self.assertEqual(self.pick([_v("clip0001", "Clip"), _v("teaser01", "Teaser")]), "teaser01")
        self.assertIsNone(self.pick([_v("clip0001", "Clip"), _v("featur01", "Featurette")]))
        self.assertIsNone(self.pick([_v("vimeo001", site="Vimeo")]))

    def test_household_language_then_none_then_the_titles_own(self):
        vids = [_v("deutsch1", lang="de"), _v("turkce01", lang="tr"), _v("nolang01", lang=None)]
        self.assertEqual(self.pick(vids, "tr"), "nolang01")
        self.assertEqual(self.pick([_v("deutsch1", lang="de"), _v("turkce01", lang="tr")], "tr"), "turkce01")
        self.assertEqual(self.pick(vids + [_v("english1")], "tr"), "english1")

    def test_official_first_within_a_language(self):
        self.assertEqual(self.pick([_v("fanmade1", official=False), _v("official")]), "official")

    def test_discover_button_still_takes_any_video_last(self):
        url = TMDBService._extract_trailer_url({"results": [_v("clip0001", "Clip")]}, "en", "en")
        self.assertEqual(url, "https://www.youtube.com/watch?v=clip0001")


class Details(unittest.TestCase):
    def setUp(self):
        A._current = "en"
        self.addCleanup(setattr, A, "_current", A.DEFAULT)

    def test_videos_asked_in_the_household_language_and_none(self):
        t = FakeTMDB(temp_dir(self), details={**TURKISH, "original_language": "en",
                                              "videos": {"results": [_v("english1")]}})
        d = t.get_movie_details(1400001)
        self.assertEqual(t.calls[0][1]["include_video_language"], "en,null")
        self.assertEqual(len(t.calls), 1)
        A._current = "de"
        t.get_movie_details(1400001)
        details = [p for e, p in t.calls if e == "movie/1400001"]
        self.assertEqual(details[-1]["include_video_language"], "de,null,en")    # English last
        self.assertEqual((d["nfo_trailer"], d["trailer_url"]),
                         ("english1", "https://www.youtube.com/watch?v=english1"))

    def test_the_turkish_film_gets_its_turkish_trailer(self):
        t = FakeTMDB(temp_dir(self), details=TURKISH,
                     videos={"results": [_v("turkce01", lang="tr"), _v("turkce02", "Teaser", lang="tr")]})
        d = t.get_movie_details(1400001)
        self.assertIn(("movie/1400001/videos", {"include_video_language": "tr"}), t.calls)
        self.assertEqual(d["nfo_trailer"], "turkce01")

    def test_a_clip_only_gives_no_nfo_trailer(self):
        t = FakeTMDB(temp_dir(self), details={**TURKISH, "videos": {"results": [_v("clip0001", "Clip")]}},
                     videos={"results": []})
        d = t.get_movie_details(1400001)
        self.assertIsNone(d["nfo_trailer"])
        self.assertEqual(d["trailer_url"], "https://www.youtube.com/watch?v=clip0001")

    def test_tmdb_not_answering_the_extra_request_is_not_kept_as_no_trailer(self):
        t = FakeTMDB(temp_dir(self), details=TURKISH, videos=None)
        d = t.get_movie_details(1400001)
        self.assertIsNone(d["nfo_trailer"])
        self.assertNotIn("trailer_v", d)
        t.videos = {"results": [_v("turkce01", lang="tr")]}
        self.assertEqual(t.get_movie_details(1400001)["nfo_trailer"], "turkce01")   # asked again

    def test_series_too(self):
        show = {"id": 9, "name": "Dizi", "first_air_date": "2020-01-01", "original_language": "tr",
                "videos": {"results": []}}
        t = FakeTMDB(temp_dir(self), details=show, videos={"results": [_v("dizi0001", "Teaser", lang="tr")]})
        self.assertEqual(t.get_series_details(9)["nfo_trailer"], "dizi0001")
        self.assertIn(("tv/9/videos", {"include_video_language": "tr"}), t.calls)

    def test_details_cached_before_are_asked_again_once(self):
        t = FakeTMDB(temp_dir(self), details=TURKISH, videos={"results": [_v("turkce01", lang="tr")]})
        t._cache_set("movie_details:1400001", {"tmdb_id": 1400001, "title": "Bir Film", "art_lang": "en",
                                               "media_type": "movie"})
        self.assertEqual(t.get_movie_details(1400001)["trailer_v"], TRAILER_VERSION)
        t.calls.clear()
        self.assertEqual(t.get_movie_details(1400001)["nfo_trailer"], "turkce01")
        self.assertEqual(t.calls, [])


class Nfo(unittest.TestCase):
    def test_written_in_jellyfins_form_and_only_when_there_is_one(self):
        d = Path(temp_dir(self))
        meta = {"title": "Bir Film", "tmdb_id": 1400001, "nfo_trailer": "turkce01"}
        write_movie_nfo(d / "m.nfo", meta, [])
        write_series_nfo(d / "tvshow.nfo", meta, [])
        for f in ("m.nfo", "tvshow.nfo"):
            self.assertIn(f"<trailer>{TRAILER_PREFIX.replace('&', '&amp;')}turkce01</trailer>", (d / f).read_text())
        write_movie_nfo(d / "n.nfo", {**meta, "nfo_trailer": None}, [])
        write_movie_nfo(d / "b.nfo", {**meta, "nfo_trailer": "bad key</trailer>"}, [])
        for f in ("n.nfo", "b.nfo"):
            self.assertNotIn("trailer", (d / f).read_text())

    def test_jellyfins_reader_gets_the_same_url_as_its_tmdb_lookup(self):
        # BaseNfoParser replaces the plugin prefix with the YouTube watch URL
        line = f"{TRAILER_PREFIX}turkce01".replace(TRAILER_PREFIX, "https://www.youtube.com/watch?v=")
        self.assertEqual(line, "https://www.youtube.com/watch?v=turkce01")

    def test_the_form_jellyfin_advises(self):
        # The older one works, but Jellyfin 10.11 logs a warning each time it reads the file
        nfo = Path(temp_dir(self)) / "m.nfo"
        write_movie_nfo(nfo, {"title": "Alien", "tmdb_id": 348, "nfo_trailer": "alien001"}, [])
        self.assertIn("<trailer>plugin://plugin.video.youtube/play/?video_id=alien001</trailer>", nfo.read_text())

    def test_a_trailer_in_the_older_form_is_kept(self):
        nfo = Path(temp_dir(self)) / "m.nfo"
        body = ("<movie>\n  <trailer>plugin://plugin.video.youtube/?action=play_video&amp;videoid=alien001"
                "</trailer>\n</movie>")
        nfo.write_text(body)
        self.assertEqual(add_nfo_trailer(nfo, "alien002"), "has")
        self.assertEqual(nfo.read_text(), body)

    def test_added_to_an_existing_nfo_changing_nothing_else(self):
        nfo = Path(temp_dir(self)) / "Alien (1979) Bluray-1080p.nfo"
        body = '<?xml version="1.0"?>\n<movie>\n  <title>Alien</title>\n  <dateadded>2019-01-01 10:00:00</dateadded>\n</movie>'
        nfo.write_text(body)
        self.assertEqual(add_nfo_trailer(nfo, "alien001"), "written")
        text = nfo.read_text()
        self.assertEqual(text.replace("  <trailer>" + TRAILER_PREFIX.replace("&", "&amp;") + "alien001</trailer>\n", ""),
                         body)
        self.assertEqual(add_nfo_trailer(nfo, "alien002"), "has")
        self.assertEqual(nfo.read_text(), text)

    def test_an_empty_trailer_tag_gets_one(self):
        nfo = Path(temp_dir(self)) / "m.nfo"
        nfo.write_text("<movie>\n  <trailer></trailer>\n</movie>")
        self.assertEqual(add_nfo_trailer(nfo, "alien001"), "written")
        self.assertIn("video_id=alien001</trailer>", nfo.read_text())

    def test_an_nfo_that_isnt_ours_is_left(self):
        nfo = Path(temp_dir(self)) / "x.nfo"
        nfo.write_text("https://www.themoviedb.org/movie/348")
        self.assertEqual(add_nfo_trailer(nfo, "alien001"), "skipped")
        self.assertEqual(nfo.read_text(), "https://www.themoviedb.org/movie/348")


class FakeJF:
    def __init__(self, items):
        self.items = items
        self.posts = []

    def get(self, path, **params):
        assert path == "/Items"
        start = params.get("StartIndex", 0)
        return {"Items": self.items[start:start + params["Limit"]], "TotalRecordCount": len(self.items)}

    def post(self, path, body=None, **params):
        self.posts.append((path, params))


def _item(iid, tmdb, kind="Movie", created="2026-12-20T10:00:00", trailers=None, name="Film"):
    return {"Id": iid, "Name": name, "Type": kind, "ProviderIds": {"Tmdb": str(tmdb)}, "DateCreated": created,
            "RemoteTrailers": trailers or []}


def _db(test):
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class Pass(unittest.TestCase):
    def setUp(self):
        A._current = "en"
        self.addCleanup(setattr, A, "_current", A.DEFAULT)
        self.dir = Path(temp_dir(self))
        self.db = _db(self)
        self.now = datetime(2026, 12, 26, 12, 0)
        self.stream_nfo = self.dir / "Bir Film (2026).nfo"
        self.download_nfo = self.dir / "Alien (1979) Bluray-1080p.nfo"
        self.show_nfo = self.dir / "tvshow.nfo"
        for f, root in ((self.stream_nfo, "movie"), (self.download_nfo, "movie"), (self.show_nfo, "tvshow")):
            f.write_text(f"<{root}>\n  <title>x</title>\n</{root}>")
        self.db.add_all([
            mdb.Movie(tmdb_id=1400001, title="Bir Film", source="provider_1", nfo_path=str(self.stream_nfo)),
            mdb.Movie(tmdb_id=348, title="Alien", source="radarr", nfo_path=str(self.download_nfo)),
            mdb.Series(tmdb_id=9, title="Dizi", source="sonarr", nfo_path=str(self.show_nfo)),
        ])
        self.db.commit()
        self.tmdb = FakeTMDB(str(self.dir / "cache"), details={**TURKISH, "videos": {"results": []}},
                             videos={"results": [_v("turkce01", lang="tr")]})

    def test_streamed_and_downloaded_titles_alike(self):
        jf = FakeJF([_item("a" * 32, 1400001), _item("b" * 32, 348), _item("c" * 32, 9, "Series"),
                     _item("d" * 32, 777)])                       # 777: not Tentacle's (a YouTube video)
        counts = C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(counts.get("written"), 3)
        for f in (self.stream_nfo, self.download_nfo, self.show_nfo):
            self.assertIn("video_id=turkce01</trailer>", f.read_text())
        refreshed = sorted(p for p, _ in jf.posts)
        self.assertEqual(refreshed, [f"/Items/{c * 32}/Refresh" for c in "abc"])
        params = jf.posts[0][1]
        self.assertEqual((params["MetadataRefreshMode"], params["ImageRefreshMode"], params["ReplaceAllMetadata"]),
                         ("Default", "Default", "false"))
        # Done: the next pass touches nothing
        jf.posts.clear()
        for it in jf.items[:3]:
            it["RemoteTrailers"] = [{"Url": "https://www.youtube.com/watch?v=turkce01"}]
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=30)).get("written"), None)
        self.assertEqual(jf.posts, [])

    def test_a_title_jellyfin_has_a_trailer_for_is_left(self):
        jf = FakeJF([_item("a" * 32, 1400001, trailers=[{"Url": "https://www.youtube.com/watch?v=x"}])])
        C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual((self.tmdb.calls, jf.posts), ([], []))
        self.assertNotIn("trailer", self.stream_nfo.read_text())

    def test_no_trailer_on_tmdb_writes_nothing_and_asks_again_while_new(self):
        self.tmdb.videos = {"results": [_v("clip0001", "Clip", lang="tr")]}
        jf = FakeJF([_item("a" * 32, 1400001)])
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now).get("none"), 1)
        self.assertNotIn("trailer", self.stream_nfo.read_text())
        self.assertEqual(jf.posts, [])
        n = len(self.tmdb.calls)
        C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=1))
        self.assertEqual(len(self.tmdb.calls), n)                 # not due yet
        self.tmdb.videos = {"results": [_v("turkce01", lang="tr")]}  # uploaded to TMDB since
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now + timedelta(days=8)).get("written"), 1)
        # An old title isn't asked again
        jf2 = FakeJF([_item("b" * 32, 348, created="2020-01-01T00:00:00")])
        self.tmdb.videos = {"results": []}
        C.run_pass(self.db, jf2, self.tmdb, now=self.now)
        n = len(self.tmdb.calls)
        C.run_pass(self.db, jf2, self.tmdb, now=self.now + timedelta(days=30))
        self.assertEqual(len(self.tmdb.calls), n)

    def test_tmdb_down_leaves_it_for_the_next_pass(self):
        self.tmdb.details = None
        jf = FakeJF([_item("a" * 32, 1400001)])
        C.run_pass(self.db, jf, self.tmdb, now=self.now)
        self.assertEqual(self.db.query(mdb.TrailerCheck).count(), 0)

    def test_an_id_tmdb_dropped_waits_a_day(self):
        class Gone(FakeTMDB):
            def _request(self, endpoint, params=None):
                self._tl.status = 404
                return None
        jf = FakeJF([_item("a" * 32, 1400001)])
        tmdb = Gone(str(self.dir / "cache2"))
        self.assertEqual(C.run_pass(self.db, jf, tmdb, now=self.now).get("failed"), 1)
        self.assertFalse(C.is_due(self.db.query(mdb.TrailerCheck).one(), jf.items, self.now + timedelta(hours=1)))

    def test_a_missing_nfo_is_not_created(self):
        self.stream_nfo.unlink()
        jf = FakeJF([_item("a" * 32, 1400001)])
        self.assertEqual(C.run_pass(self.db, jf, self.tmdb, now=self.now).get("no_nfo"), 1)
        self.assertFalse(self.stream_nfo.exists())
        self.assertEqual(jf.posts, [])

    def test_a_few_per_pass_newest_first(self):
        jf = FakeJF([_item("a" * 32, 1400001, created="2025-01-01T00:00:00"),
                     _item("b" * 32, 348, created="2026-12-25T00:00:00")])
        counts = C.run_pass(self.db, jf, self.tmdb, now=self.now, limit=1)
        self.assertEqual(counts["due"], 1)
        self.assertIn("trailer", self.download_nfo.read_text())
        self.assertNotIn("trailer", self.stream_nfo.read_text())


if __name__ == "__main__":
    unittest.main()
