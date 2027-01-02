"""IMDb and Rotten Tomatoes scores instead of TMDB's.

Jellyfin's CommunityRating held TMDB's score (Tentacle's .nfo files wrote
TMDB's vote_average as <rating>), yet clients showed it as the community
score; Rotten Tomatoes was missing on films whose metadata predates OMDb.
Covers:

* new .nfo files: <rating> is the IMDb score, or 0 when there is none;
  never TMDB's, no <votes>;
* an existing .nfo: only its <rating> changes (votes dropped), the rest
  byte-identical; a file that isn't a movie/tvshow .nfo is left;
* the IMDb lookup: a batched answer, a title IMDb has no score for, a
  failed call that stores nothing; weekly again;
* the pass: wrong CommunityRating → .nfo + Default refresh, once a day at
  most while Jellyfin hasn't read it; right one → nothing; films with no
  Rotten Tomatoes get one fill-only refresh, not again for 30 days; shows
  never; a title Tentacle didn't write gets the score through ItemUpdate;
  caps per pass; the newest titles go first in every queue, so a title
  that just came in has its score one pass later, ahead of a backlog.
"""
import logging
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from services import ratings as R
from services.nfo import rating_line, set_nfo_rating, write_movie_nfo, write_series_nfo
from tests.tmp_dirs import temp_dir


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


NOW = datetime(2026, 12, 30, 12, 0)


class FakeJF:
    def __init__(self, items):
        self.items = items
        self.posts = []
        self.lists = 0

    def get(self, path, **params):
        assert path == "/Items"
        if "ids" in params:
            return {"Items": [dict(it, Genres=["Drama"]) for it in self.items if it["Id"] == params["ids"]]}
        self.lists += 1
        start, limit = int(params["StartIndex"]), int(params["Limit"])
        page = self.items[start:start + limit]
        # Without the count Jellyfin gives the page's own length as the total
        total = len(page) if params.get("EnableTotalRecordCount") == "false" else len(self.items)
        return {"Items": page, "TotalRecordCount": total}

    def post(self, path, body=None, **params):
        if body is not None:
            self.posts.append((path, body))
            for it in self.items:
                if path == f"/Items/{it['Id']}":
                    it["CommunityRating"] = body["CommunityRating"]
            return
        self.posts.append((path, params["MetadataRefreshMode"]))


class FakeSvc:
    """JellyfinService.set_item_community_rating stand-in."""
    def __init__(self, jf, ok=True, user_id="u1"):
        self.jf, self.ok, self.calls, self.user_id = jf, ok, [], user_id

    def set_item_community_rating(self, item_id, value):
        self.calls.append((item_id, value))
        for it in self.jf.items:
            if it["Id"] == item_id and self.ok:
                it["CommunityRating"] = value
        return self.ok


def _item(id_, type_="Movie", tmdb="1", imdb="tt0000001", community=None, critic=None, created=""):
    ids = {"Tmdb": tmdb}
    if imdb:
        ids["Imdb"] = imdb
    return {"Id": id_, "Type": type_, "Name": id_, "ProviderIds": ids,
            "CommunityRating": community, "CriticRating": critic, "DateCreated": created}


class NfoRating(unittest.TestCase):
    def test_new_nfos_write_imdb_score_or_zero(self):
        d = temp_dir(self)
        meta = {"title": "Casino Royale", "year": "2006", "tmdb_id": 36557, "imdb_id": "tt0381061",
                "rating": 7.6, "vote_count": 10000}
        p = Path(d) / "m.nfo"
        write_movie_nfo(p, {**meta, "imdb_rating": 8.0}, [])
        text = p.read_text()
        self.assertIn("<rating>8.0</rating>", text)
        self.assertNotIn("7.6", text)
        self.assertNotIn("<votes>", text)
        q = Path(d) / "new.nfo"
        write_movie_nfo(q, meta, [])
        self.assertIn("<rating>0</rating>", q.read_text())
        s = Path(d) / "tvshow.nfo"
        write_series_nfo(s, {"title": "Bloods", "tmdb_id": 1, "rating": 6.1, "imdb_rating": 6.9}, [])
        self.assertIn("<rating>6.9</rating>", s.read_text())
        self.assertNotIn("6.1", s.read_text())

    def test_existing_nfo_changes_only_rating(self):
        d = temp_dir(self)
        p = Path(d) / "movie.nfo"
        before = ("<?xml version=\"1.0\"?>\n<movie>\n  <title>A &amp; B</title>\n  <rating>7.6</rating>\n"
                  "  <votes>123</votes>\n  <ratings>\n    <rating name=\"tmdb\"><value>7.6</value></rating>\n"
                  "  </ratings>\n  <plot>x</plot>\n</movie>\n")
        p.write_text(before)
        self.assertEqual(set_nfo_rating(p, 8.0), "written")
        after = p.read_text()
        self.assertEqual(after, before.replace("  <rating>7.6</rating>\n  <votes>123</votes>\n", "")
                         .replace("</movie>", rating_line(8.0).strip("\n") + "\n</movie>"))
        self.assertEqual(set_nfo_rating(p, 8.0), "same")
        other = Path(d) / "episode.nfo"
        other.write_text("<episodedetails><rating>5</rating></episodedetails>")
        self.assertEqual(set_nfo_rating(other, 8.0), "skipped")
        self.assertEqual(other.read_text(), "<episodedetails><rating>5</rating></episodedetails>")

    def test_ratings_block_keeps_its_votes(self):
        d = temp_dir(self)
        p = Path(d) / "movie.nfo"
        block = ("  <ratings>\n    <rating name=\"imdb\" max=\"10\" default=\"true\">\n"
                 "      <value>8.0</value>\n      <votes>500</votes>\n    </rating>\n  </ratings>\n")
        p.write_text("<movie>\n  <title>X</title>\n" + block + "</movie>\n")
        self.assertEqual(set_nfo_rating(p, 8.0), "written")
        self.assertIn(block, p.read_text())
        self.assertIn("<rating>8.0</rating>", p.read_text())

    def test_rewrite_keeps_score_next_to_a_ratings_block(self):
        from services.nfo import kept_rating
        d = temp_dir(self)
        p = Path(d) / "movie.nfo"
        p.write_text("<movie>\n  <ratings>\n    <rating name=\"imdb\">\n      <value>7.8</value>\n"
                     "      <votes>9</votes>\n    </rating>\n  </ratings>\n  <rating>7.8</rating>\n</movie>\n")
        self.assertEqual(kept_rating(p, {}), "7.8")

    def test_file_changed_while_editing_is_left_for_next_pass(self):
        from unittest import mock
        d = temp_dir(self)
        p = Path(d) / "movie.nfo"
        p.write_text("<movie>\n  <rating>7.6</rating>\n</movie>\n")
        real = Path.read_text
        calls = []
        def read(self_, *a, **k):
            calls.append(1)
            if len(calls) == 2:      # sync wrote new tags in between
                real_text = "<movie>\n  <rating>7.6</rating>\n  <tag>New</tag>\n</movie>\n"
                Path.write_text(self_, real_text)
            return real(self_, *a, **k)
        with mock.patch.object(Path, "read_text", read):
            self.assertEqual(set_nfo_rating(p, 8.0), "skipped")
        self.assertIn("<tag>New</tag>", p.read_text())

    def test_rating_values(self):
        self.assertEqual(rating_line(None).strip(), "<rating>0</rating>")
        self.assertEqual(rating_line(0).strip(), "<rating>0</rating>")
        self.assertEqual(rating_line(7.84).strip(), "<rating>7.8</rating>")
        self.assertEqual(rating_line(8).strip(), "<rating>8.0</rating>")
        self.assertEqual(rating_line("x").strip(), "<rating>0</rating>")


class ImdbLookup(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()

    def test_batched_answer_parsed(self):
        import routers.lists as L
        orig = L._imdb_gql
        sent = []
        L._imdb_gql = lambda q, v=None, timeout=20: sent.append(q) or {"data": {
            "tt1": {"ratingsSummary": {"aggregateRating": 7.8}},
            "tt2": {"ratingsSummary": {"aggregateRating": None}},
            "tt3": None}}
        try:
            out = R.fetch_imdb(["tt1", "tt2", "tt3", "tt4", "bad\"id"])
        finally:
            L._imdb_gql = orig
        self.assertEqual(out, {"tt1": 7.8, "tt2": None, "tt3": None})
        self.assertNotIn("bad", sent[0])

    def test_title_that_errored_is_unknown_not_scoreless(self):
        import routers.lists as L
        orig = L._imdb_gql
        L._imdb_gql = lambda q, v=None, timeout=20: {"data": {"tt1": None, "tt2": None},
                                         "errors": [{"message": "x", "path": ["tt1", "ratingsSummary"]}]}
        try:
            self.assertEqual(R.fetch_imdb(["tt1", "tt2"]), {"tt2": None})
        finally:
            L._imdb_gql = orig
            R._ERRORED.clear()

    def test_error_naming_no_title_leaves_nulls_unknown(self):
        import routers.lists as L
        orig = L._imdb_gql
        L._imdb_gql = lambda q, v=None, timeout=20: {
            "data": {"tt1": None, "tt2": {"ratingsSummary": {"aggregateRating": 7.1}}},
            "errors": [{"message": "Rate exceeded"}]}
        try:
            self.assertEqual(R.fetch_imdb(["tt1", "tt2"]), {"tt2": 7.1})
        finally:
            L._imdb_gql = orig

    def test_score_field_that_errored_is_unknown(self):
        import routers.lists as L
        orig = L._imdb_gql
        L._imdb_gql = lambda q, v=None, timeout=20: {
            "data": {"tt1": {"ratingsSummary": None}},
            "errors": [{"path": ["tt1", "ratingsSummary"]}]}
        try:
            self.assertEqual(R.fetch_imdb(["tt1"]), {})
        finally:
            L._imdb_gql = orig
            R._ERRORED.clear()

    def test_discover_row_linked_to_another_title_keeps_its_score(self):
        self.db.add(mdb.ImdbRating(imdb_id="tt5", rating=7.3, fetched_at=datetime.utcnow(),
                                   media_type="movie", tmdb_id=111))
        self.db.commit()
        got = R.detail_scores(self.db, "movie", 222, "tt5", fetch=lambda ids: self.fail("asked IMDb"))
        self.assertEqual(got["imdb_rating"], 7.3)

    def test_errored_id_asked_again_tomorrow_not_every_pass(self):
        import routers.lists as L
        orig = L._imdb_gql
        asked = []
        L._imdb_gql = lambda q, v=None, timeout=20: asked.append(q) or {
            "data": {"tt7": None}, "errors": [{"path": ["tt7"]}]}
        R._ERRORED.clear()
        try:
            R.refresh_scores(self.db, ["tt7"], datetime.utcnow(), pause=0)
            R.refresh_scores(self.db, ["tt7"], datetime.utcnow(), pause=0)
            self.assertEqual(len(asked), 1)
            R.refresh_scores(self.db, ["tt7"], datetime.utcnow() + timedelta(days=2), pause=0)
            self.assertEqual(len(asked), 2)
        finally:
            L._imdb_gql = orig
            R._ERRORED.clear()

    def test_id_stored_meanwhile_doesnt_stop_the_pass(self):
        other = sessionmaker(bind=self.db.get_bind())()
        def fetch(ids):
            other.add(mdb.ImdbRating(imdb_id="tt1", rating=5.0, fetched_at=NOW))
            other.commit()
            return {i: 7.0 for i in ids}
        self.assertEqual(R.refresh_scores(self.db, ["tt1", "tt2"], NOW, fetch=fetch, pause=0), 0)
        self.assertEqual(R.refresh_scores(self.db, ["tt2"], NOW, fetch=lambda ids: {i: 7.0 for i in ids},
                                          pause=0), 1)

    def test_failed_call_stores_nothing_and_weekly_refetch(self):
        def down(ids):
            raise requests.ConnectionError("down")
        self.assertEqual(R.refresh_scores(self.db, ["tt1"], NOW, fetch=down, pause=0), 0)
        self.assertEqual(self.db.query(mdb.ImdbRating).count(), 0)
        asked = []
        fetch = lambda ids: asked.extend(ids) or {i: 7.0 for i in ids}
        R.refresh_scores(self.db, ["tt1", "tt2"], NOW, fetch=fetch, pause=0)
        R.refresh_scores(self.db, ["tt1", "tt2"], NOW + timedelta(days=3), fetch=fetch, pause=0)
        self.assertEqual(asked, ["tt1", "tt2"])
        R.refresh_scores(self.db, ["tt1"], NOW + timedelta(days=8), fetch=fetch, pause=0)
        self.assertEqual(asked, ["tt1", "tt2", "tt1"])


class Pass(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.dir = Path(temp_dir(self))
        R._FAILED.clear()
        R._ERRORED.clear()
        R._WAITING.clear()
        self.addCleanup(R._ERRORED.clear)
        self.scores = {"tt1": 8.0, "tt2": 6.9, "tt3": None}

    def _nfo(self, name, tag="movie", rating="7.6"):
        p = self.dir / f"{name}.nfo"
        p.write_text(f"<{tag}>\n  <title>{name}</title>\n  <rating>{rating}</rating>\n</{tag}>\n")
        return p

    def _movie(self, tmdb, nfo):
        self.db.add(mdb.Movie(tmdb_id=tmdb, title=str(tmdb), source="radarr", nfo_path=str(nfo)))

    def _series(self, tmdb, nfo):
        self.db.add(mdb.Series(tmdb_id=tmdb, title=str(tmdb), source="sonarr", nfo_path=str(nfo)))

    def _run(self, jf, now=NOW, **kw):
        return R.run_pass(self.db, jf, now=now, fetch=lambda ids: {i: self.scores.get(i) for i in ids},
                          pause=0, **kw)

    def test_wrong_score_rewritten_and_refreshed_once_a_day(self):
        a = self._nfo("a")
        self._movie(1, a)
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=7.6, critic=94)])
        counts = self._run(jf)
        self.assertEqual(counts.get("written"), 1)
        self.assertIn("<rating>8.0</rating>", a.read_text())
        self.assertEqual(jf.posts, [("/Items/A/Refresh", "Default")])
        # Jellyfin hasn't read it yet: not again the same day
        self.assertIsNone(self._run(jf).get("again"))
        self.assertEqual(len(jf.posts), 1)
        # Jellyfin now says 8.0: nothing to do
        jf.items[0]["CommunityRating"] = 8.0
        self._run(jf, now=NOW + timedelta(days=2))
        self.assertEqual(len(jf.posts), 1)
        self.assertEqual(self.db.query(mdb.ImdbRating).filter_by(imdb_id="tt1").one().rt_score, 94)

    def test_lost_refresh_asked_again_next_day(self):
        a = self._nfo("a", rating="8.0")
        self._movie(1, a)
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=7.6, critic=94)])
        svc = FakeSvc(jf)
        # the .nfo says 8.0 and Jellyfin doesn't take it (locked metadata):
        # a day's wait, then set through ItemUpdate
        self.assertIsNone(self._run(jf, svc=svc).get("updated"))
        self.assertEqual(self._run(jf, now=NOW + timedelta(days=2), svc=svc).get("updated"), 1)
        self.assertEqual((jf.posts, svc.calls), ([], [("A", 8.0)]))

    def test_nfo_touched_by_other_writes_still_reaches_item_update(self):
        import os
        a = self._nfo("a", rating="8.0")
        self._movie(1, a)
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=7.6)])
        svc = FakeSvc(jf)
        self._run(jf, svc=svc)
        later = NOW + timedelta(days=2)
        t = (later - datetime(1970, 1, 1)).total_seconds()
        os.utime(a, (t, t))               # a tag update touched the file just now
        self.assertEqual(self._run(jf, now=later, svc=svc).get("updated"), 1)

    def test_copy_without_our_nfo_fixed_a_day_later(self):
        a = self._nfo("a")
        self._movie(1, a)
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=7.6),
                     _item("B4K", tmdb="1", imdb="tt1", community=7.6)])
        svc = FakeSvc(jf)
        self._run(jf, svc=svc)
        jf.items[0]["CommunityRating"] = 8.0      # Jellyfin read our .nfo; the 4K copy has none
        self.assertEqual(self._run(jf, svc=svc).get("updated"), None)
        self.assertEqual(self._run(jf, now=NOW + timedelta(days=2), svc=svc).get("updated"), 1)
        self.assertEqual(svc.calls, [("B4K", 8.0)])

    def test_no_imdb_score_or_id_writes_zero(self):
        a, b = self._nfo("a"), self._nfo("b")
        self._movie(1, a)
        self._movie(2, b)
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt3", community=6.5, critic=50),
                     _item("B", tmdb="2", imdb=None, community=6.5)])
        self._run(jf)
        self.assertIn("<rating>0</rating>", a.read_text())
        self.assertIn("<rating>0</rating>", b.read_text())
        # 0 is shown as 0 → nothing more to do
        for it in jf.items:
            it["CommunityRating"] = 0
        n = len(jf.posts)
        self._run(jf, now=NOW + timedelta(days=2))
        self.assertEqual(len(jf.posts), n)

    def test_missing_rotten_tomatoes_one_fill_only_refresh(self):
        a, s = self._nfo("a", rating="8.0"), self._nfo("tvshow", tag="tvshow", rating="6.9")
        self._movie(1, a)
        self._series(5, s)
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=8.0),
                     _item("S", type_="Series", tmdb="5", imdb="tt2", community=6.9)])
        counts = self._run(jf)
        self.assertEqual(counts.get("rt_asked"), 1)
        self.assertEqual(jf.posts, [("/Items/A/Refresh", "FullRefresh")])
        self._run(jf, now=NOW + timedelta(days=10))
        self.assertEqual(len(jf.posts), 1)
        self._run(jf, now=NOW + timedelta(days=31))
        self.assertEqual(len(jf.posts), 2)

    def test_id_imdb_only_errors_on_loses_the_tmdb_score(self):
        """A merged or removed IMDb id: no score, never TMDB's left labelled IMDb."""
        jf = FakeJF([_item("F", tmdb="99", imdb="tt4", community=6.4)])
        svc = FakeSvc(jf)
        def fetch(ids):
            R._ERRORED.update((i, NOW) for i in ids)
            return {}
        R.run_pass(self.db, jf, now=NOW, fetch=fetch, pause=0, svc=svc)
        self.assertEqual(svc.calls, [("F", 0.0)])

    def test_imdb_id_on_two_managed_titles_keeps_its_link(self):
        a, b = self._nfo("a"), self._nfo("b")
        self._movie(1, a)
        self._movie(2, b)
        self.db.add(mdb.ImdbRating(imdb_id="tt1", rating=8.0, fetched_at=NOW, media_type="movie", tmdb_id=1))
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=8.0, created="2024-01-01T00:00:00Z"),
                     _item("B", tmdb="2", imdb="tt1", community=8.0, created="2026-01-01T00:00:00Z")])
        self._run(jf)
        row = self.db.query(mdb.ImdbRating).filter_by(imdb_id="tt1").one()
        self.assertEqual((row.media_type, row.tmdb_id), ("movie", 1))

    def test_caps(self):
        nfos = [self._nfo(f"m{i}") for i in range(3)]
        for i, p in enumerate(nfos):
            self._movie(10 + i, p)
        self.db.commit()
        jf = FakeJF([_item(f"M{i}", tmdb=str(10 + i), imdb="tt1", community=7.0) for i in range(3)])
        counts = self._run(jf, apply_limit=2)
        self.assertEqual(counts.get("written"), 2)
        self.assertEqual(counts.get("apply_due"), 1)

    def test_title_tentacle_didnt_write_gets_score_through_item_update(self):
        jf = FakeJF([_item("F", tmdb="99", imdb="tt2", community=6.1, critic=80),
                     _item("G", tmdb="98", imdb=None, community=5.5)])
        svc = FakeSvc(jf)
        counts = self._run(jf, svc=svc)
        self.assertEqual(counts.get("updated"), 2)
        self.assertEqual(svc.calls, [("F", 6.9), ("G", 0.0)])
        self.assertEqual(jf.posts, [])      # never a raw POST: the service's cascade guard does it
        self._run(jf, now=NOW + timedelta(days=2), svc=svc)
        self.assertEqual(len(svc.calls), 2)     # it stays: nothing more to do

    def test_reads_jellyfin_as_the_user_like_the_clients(self):
        # Live, 1 Jan 2027: right after a refresh Jellyfin's no-user /Items
        # list still gave a show's old score from another in-memory copy
        # while every user-scoped call (what the clients ask) gave the new
        # one; read without the user, the pass would "fix" it every day
        class StaleWithoutUser(FakeJF):
            def get(self, path, **params):
                out = super().get(path, **params)
                if params.get("userId") != "u1":
                    out = dict(out, Items=[dict(i, CommunityRating=6.1) for i in out["Items"]])
                return out
        jf = StaleWithoutUser([_item("F", tmdb="99", imdb="tt2", community=6.9, critic=80)])
        svc = FakeSvc(jf)
        counts = self._run(jf, svc=svc)
        self.assertEqual(svc.calls, [])
        self.assertEqual(jf.posts, [])
        self.assertFalse(counts.get("updated") or counts.get("written"))

    def test_a_big_library_is_listed_in_a_few_requests(self):
        # Seen live, 2 Jan 2027: 27,000 titles, asked as a user, took 4 to 8 s
        # for every page of 2,000, and the pass runs every 5 minutes
        jf = FakeJF([_item(str(n), tmdb=str(n + 1)) for n in range(27000)])
        got = R.list_items(jf, "u1")
        self.assertEqual([it["Id"] for _, _, it in got], [str(n) for n in range(27000)])
        self.assertLessEqual(jf.lists, 2)

    def test_every_page_is_read(self):
        for count in (0, 9, 10, 11, 20, 25):
            with self.subTest(count=count), mock.patch.object(R, "PAGE", 10):
                jf = FakeJF([_item(str(n), tmdb=str(n + 1)) for n in range(count)])
                self.assertEqual(len(R.list_items(jf, "u1")), count)

    def test_no_admin_user_nothing_written(self):
        jf = FakeJF([_item("F", tmdb="99", imdb="tt2", community=6.1)])
        self.assertEqual(self._run(jf).get("no_user"), 1)
        self.assertEqual(jf.posts, [])

    def test_failing_title_waits_a_day_and_counts_against_the_cap(self):
        jf = FakeJF([_item(f"F{i}", tmdb=str(90 + i), imdb="tt2", community=6.1) for i in range(3)])
        svc = FakeSvc(jf, ok=False)
        self.assertEqual(self._run(jf, svc=svc, apply_limit=2).get("failed"), 2)
        self.assertEqual(len(svc.calls), 2)
        counts = self._run(jf, svc=svc, apply_limit=2)
        self.assertEqual((counts.get("failed_wait"), counts.get("failed")), (2, 1))
        self._run(jf, now=NOW + timedelta(days=2), svc=svc, apply_limit=5)
        self.assertEqual(len(svc.calls), 6)

    def test_managed_title_without_nfo_on_disk_goes_through_item_update(self):
        self._movie(1, self.dir / "gone.nfo")
        self.db.add(mdb.Movie(tmdb_id=2, title="2", source="radarr", nfo_path=None))
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=7.6),
                     _item("B", tmdb="2", imdb="tt2", community=6.0)])
        svc = FakeSvc(jf)
        counts = self._run(jf, svc=svc)
        self.assertEqual(counts.get("updated"), 2)
        self.assertEqual(sorted(svc.calls), [("A", 8.0), ("B", 6.9)])

    def test_newest_title_jumps_the_backlog(self):
        """A backlog of old titles and one that came in a minute ago: the new
        one is asked of IMDb first and fixed in the very next pass."""
        nfos = [self._nfo(f"old{i}") for i in range(3)] + [self._nfo("new")]
        for i, p in enumerate(nfos):
            self._movie(20 + i, p)
        self.db.commit()
        self.scores.update({f"tt9{i}": 7.0 for i in range(4)})
        old = [_item(f"O{i}", tmdb=str(20 + i), imdb=f"tt9{i}", community=6.0,
                     created=f"2024-01-0{i + 1}T00:00:00Z") for i in range(3)]
        new = _item("N", tmdb="23", imdb="tt93", community=None, created="2026-12-30T11:59:00Z")
        jf = FakeJF(old + [new])
        asked = []
        counts = R.run_pass(self.db, jf, now=NOW, pause=0, apply_limit=1, rt_limit=0,
                            fetch=lambda ids: asked.append(list(ids)) or {i: self.scores.get(i) for i in ids})
        self.assertEqual(asked[0][0], "tt93")
        self.assertEqual(counts.get("written"), 1)
        self.assertEqual(jf.posts, [("/Items/N/Refresh", "Default")])
        self.assertIn("<rating>7.0</rating>", nfos[3].read_text())




class Rewrite(unittest.TestCase):
    def test_rewrite_keeps_imdb_score_not_tmdb(self):
        d = Path(temp_dir(self))
        p = d / "m.nfo"
        p.write_text("<movie>\n  <rating>7.6</rating>\n  <votes>10</votes>\n</movie>\n")   # TMDB era
        write_movie_nfo(p, {"title": "X", "rating": 7.6}, [])
        self.assertIn("<rating>0</rating>", p.read_text())
        set_nfo_rating(p, 8.0)
        write_movie_nfo(p, {"title": "X", "rating": 7.6}, ["tag"])
        self.assertIn("<rating>8.0</rating>", p.read_text())


class BothCopies(Pass):
    def test_downloaded_and_streamed_copy_both_fixed(self):
        own = self._nfo("own")
        (self.dir / "vod").mkdir()
        vod_nfo = self.dir / "vod" / "X.nfo"
        vod_nfo.write_text("<movie>\n  <rating>7.6</rating>\n</movie>\n")
        self.db.add(mdb.Movie(tmdb_id=1, title="X", source="provider_1", nfo_path=str(own),
                              strm_path=str(self.dir / "vod" / "X.strm")))
        self.db.commit()
        jf = FakeJF([_item("A", tmdb="1", imdb="tt1", community=7.6, critic=94),
                     _item("B", tmdb="1", imdb="tt1", community=7.6, critic=94)])
        self.assertEqual(self._run(jf).get("written"), 1)
        self.assertIn("<rating>8.0</rating>", own.read_text())
        self.assertIn("<rating>8.0</rating>", vod_nfo.read_text())
        self.assertEqual(len(jf.posts), 2)


class PagesScores(unittest.TestCase):
    """Tentacle's own pages: IMDb and Rotten Tomatoes only, None when unknown."""
    def setUp(self):
        engine = create_engine("sqlite://")
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.db.add_all([
            mdb.ImdbRating(imdb_id="tt1", media_type="movie", tmdb_id=1, rating=8.0, rt_score=94,
                           fetched_at=datetime.utcnow()),
            mdb.ImdbRating(imdb_id="tt2", media_type="series", tmdb_id=1, rating=7.1, rt_score=50,
                           fetched_at=datetime.utcnow()),
            mdb.ImdbRating(imdb_id="tt3", media_type="movie", tmdb_id=3, rating=0.0,
                           fetched_at=datetime.utcnow()),
        ])
        self.db.commit()

    def test_attach_scores_by_kind_hides_zero(self):
        items = [{"tmdb_id": 1, "media_type": "movie"}, {"tmdb_id": 1, "media_type": "series"},
                 {"tmdb_id": 3, "media_type": "movie"}, {"tmdb_id": 9}]
        R.attach_scores(self.db, items)
        self.assertEqual([(i["imdb_rating"], i["rt_score"]) for i in items],
                         [(8.0, 94), (7.1, None), (None, None), (None, None)])
        self.assertEqual(R.scores_for(self.db, "movie", 1), {"imdb_rating": 8.0, "rt_score": 94})

    def test_discover_and_search_cards_get_scores_channels_dont(self):
        from routers.discover import _attach_scores
        items = [{"media_type": "channel", "title": "CBC"}, {"tmdb_id": 1, "media_type": "movie"},
                 {"tmdb_id": 7, "media_type": "series"}]
        _attach_scores(self.db, items)
        self.assertNotIn("imdb_rating", items[0])
        self.assertEqual(items[1]["imdb_rating"], 8.0)
        self.assertIsNone(items[2]["imdb_rating"])

    def test_discover_detail_asks_imdb_once(self):
        asked = []
        fetch = lambda ids: asked.extend(ids) or {i: 6.5 for i in ids}
        self.assertEqual(R.detail_scores(self.db, "movie", 5, "tt5", fetch=fetch)["imdb_rating"], 6.5)
        self.assertEqual(R.detail_scores(self.db, "movie", 5, "tt5", fetch=fetch)["imdb_rating"], 6.5)
        self.assertEqual(asked, ["tt5"])
        self.assertEqual(R.detail_scores(self.db, "movie", 1, "tt1", fetch=fetch)["imdb_rating"], 8.0)
        self.assertEqual(asked, ["tt5"])

    def test_discover_detail_refetched_after_a_week(self):
        row = self.db.query(mdb.ImdbRating).filter_by(imdb_id="tt1").one()
        row.fetched_at = datetime.utcnow() - timedelta(days=8)
        self.db.commit()
        out = R.detail_scores(self.db, "movie", 1, "tt1", fetch=lambda ids: {i: 7.6 for i in ids})
        self.assertEqual(out["imdb_rating"], 7.6)
        self.assertEqual(self.db.query(mdb.ImdbRating).filter_by(imdb_id="tt1").one().rating, 7.6)

    def test_discover_detail_imdb_down_or_no_id(self):
        R._DETAIL_TRIED.clear()
        calls = []
        def down(ids):
            calls.append(ids)
            raise requests.ConnectionError("down")
        self.assertEqual(R.detail_scores(self.db, "movie", 6, "tt6", fetch=down),
                         {"imdb_rating": None, "rt_score": None})
        self.assertEqual(R.detail_scores(self.db, "movie", 6, None, fetch=down),
                         {"imdb_rating": None, "rt_score": None})
        R.detail_scores(self.db, "movie", 6, "tt6", fetch=down)
        self.assertEqual(len(calls), 1)      # failed a moment ago: not waited on again

    def test_radarr_lookup_scores(self):
        from routers.discover import _arr_scores
        m = {"ratings": {"imdb": {"value": 8.04}, "tmdb": {"value": 7.6},
                         "rottenTomatoes": {"value": 94}}}
        self.assertEqual(_arr_scores(m, "movie"), {"imdb_rating": 8.0, "rt_score": 94})
        self.assertEqual(_arr_scores({"ratings": {"imdb": {"value": 0}}}, "movie"),
                         {"imdb_rating": None, "rt_score": None})
        self.assertEqual(_arr_scores({"ratings": {"value": 8.5}}, "series"),
                         {"imdb_rating": None, "rt_score": None})

    def test_tag_rule_rating_is_imdb(self):
        from services import tagger
        row = mdb.Movie(tmdb_id=1, title="X", source="radarr", rating=6.0)
        self.db.add(row)
        self.db.commit()
        self.assertEqual(tagger.rule_metadata(row, "movie")["rating"], 8.0)
        # no IMDb score known yet: the TMDB score the rule used before
        self.assertEqual(tagger.rule_metadata(mdb.Movie(tmdb_id=1, rating=6.0), "movie")["rating"], 6.0)
        self.assertIsNone(tagger.imdb_score(self.db, "movie", 3, 5.5))     # asked, IMDb has none
        self.assertEqual(tagger.imdb_score(self.db, "movie", 9, 7.2), 7.2)     # not asked yet

    def test_attach_scores_keeps_a_lookups_own(self):
        items = [{"tmdb_id": 42, "media_type": "movie", "imdb_rating": 7.9, "rt_score": 91},
                 {"tmdb_id": 1, "media_type": "movie", "imdb_rating": None}]
        R.attach_scores(self.db, items)
        self.assertEqual([(i["imdb_rating"], i["rt_score"]) for i in items], [(7.9, 91), (8.0, 94)])


class PageLabels(unittest.TestCase):
    def test_labels_and_hide_rule(self):
        import sys
        sys.path.insert(0, str(Path(__file__).parent))
        from dashboard_js import HAVE_NODE, functions, render
        if not HAVE_NODE:
            self.skipTest("node is not installed")
        src = functions("pages.js", ["escapeAttr", "scoreParts", "detailMetaLine", "cardScoresLine"])
        out = render(src, "", "written.x = [detailMetaLine('2006', 144, {imdb_rating: 8, rt_score: 94}),"
                              " detailMetaLine('2006', 0, {imdb_rating: 0, rt_score: null}),"
                              " detailMetaLine('2006', 0, {rt_score: 50}),"
                              " cardScoresLine({imdb_rating: 7.84}), cardScoresLine({rating: 7.6})]")["x"]
        self.assertEqual(out[:3], ["2006 · 144m · IMDb 8.0 · Rotten Tomatoes 94%", "2006",
                                   "2006 · Rotten Tomatoes 50%"])
        self.assertIn(">IMDb 7.8<", out[3])
        self.assertEqual(out[4], "")


class JellyfinWebScores(unittest.TestCase):
    """The plugin's TentacleScores and MDBList badges: IMDb and Rotten Tomatoes only."""

    def test_scores_and_hide_rule(self):
        from tests.inject_js import ESC_DOM, HAVE_NODE, INJECT, node
        if not HAVE_NODE:
            self.skipTest("node is not installed")
        src = (INJECT / "tentacle-mdblist.js").read_text()
        out = node(ESC_DOM + "var window = {}; var setTimeout = function () {};\n" + src + """
console.log(JSON.stringify([
  TentacleScores.text({Type: 'Movie', CommunityRating: 8, CriticRating: 94}),
  TentacleScores.text({Type: 'Series', CommunityRating: 0, CriticRating: 50}),
  TentacleScores.text({Type: 'Movie', CommunityRating: 7.84}),
  TentacleScores.text({Type: 'Movie'}),
  TentacleScores.text({Type: 'Episode', CommunityRating: 7.6, CriticRating: 80}),
  TentacleScores.text({Type: 'Season', CommunityRating: 7.6}),
  MdbList.buildRatingsHtml([{source: 'tmdb', value: 76}, {source: 'trakt', value: 80},
                            {source: 'imdb', value: 8.0}, {source: 'tomatoes', value: 94}], 'compact')
]));""")
        self.assertEqual(out[:6], ["IMDb 8.0 · Rotten Tomatoes 94%", "Rotten Tomatoes 50%", "IMDb 7.8", "", "", ""])
        self.assertIn('alt="IMDb"', out[6])
        self.assertIn('alt="Rotten Tomatoes"', out[6])
        self.assertNotIn("TMDb", out[6])
        self.assertNotIn("Trakt", out[6])

    def test_jellyfin_webs_own_star_and_tomato_are_hidden(self):
        from tests.inject_js import INJECT
        css = (INJECT / "tentacle-mdblist.css").read_text()
        self.assertRegex(css, r"\.starRatingContainer,\s*\.mediaInfoCriticRating\s*\{\s*display:\s*none")


class ServiceItemUpdate(unittest.TestCase):
    """set_item_community_rating: the whole single item read, the update
    through _post_item_update (the guard that keeps a series' episode ratings)."""
    def test_full_item_through_cascade_guard(self):
        from unittest import mock
        from services.jellyfin import JellyfinService
        svc = JellyfinService("http://jf", "k", "u")
        full = {"Id": "S", "Type": "Series", "Name": "S", "ForcedSortName": "S 01",
                "OfficialRating": "TV-14", "CommunityRating": 6.1, "Tags": ["x"]}
        with mock.patch.object(svc, "get_item_strict", return_value=full) as get, \
                mock.patch.object(svc, "_post_item_update", return_value=True) as post:
            self.assertTrue(svc.set_item_community_rating("S", 6.9))
        get.assert_called_once_with("S")
        item, body, _ = post.call_args[0]
        self.assertIs(item, full)
        self.assertEqual((body["CommunityRating"], body["ForcedSortName"], body["Tags"]), (6.9, "S 01", ["x"]))
        with mock.patch.object(svc, "get_item_strict", return_value=None), \
                mock.patch.object(svc, "_post_item_update") as post:
            self.assertFalse(svc.set_item_community_rating("S", 6.9))
        post.assert_not_called()


class ShowImdbId(unittest.TestCase):
    """A Discover show not in the library has its IMDb id (TMDB's
    external_ids), so its modal can ask IMDb for the score."""

    def test_series_details_carry_imdb_id(self):
        from services.tmdb import TMDBService
        asked = []

        class Fake(TMDBService):
            def _request(self, endpoint, params=None):
                asked.append(dict(params or {}))
                return {"id": 1399, "name": "Show", "external_ids": {"imdb_id": "tt0944947"}}

        got = Fake("token", temp_dir(self)).get_series_details(1399)
        self.assertEqual(got["imdb_id"], "tt0944947")
        self.assertIn("external_ids", asked[0]["append_to_response"])
