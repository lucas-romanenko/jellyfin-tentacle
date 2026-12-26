"""#956: Add to Radarr/Sonarr with "Add to my favourites too".

The wish is kept per person and the favourite is set in Jellyfin, as that
person, the first time the title is there: from a download or a provider
stream alike. Rows go when the favourite is set or nothing is coming.

Run from the tentacle/ directory:  python -m unittest tests.test_pending_favourites
"""
import json
import unittest
from unittest import mock

from web_stubs import _ensure_web_stubs

_ensure_web_stubs()

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from tmp_dirs import temp_dir  # noqa: E402


class _FakeJellyfin:
    def __init__(self):
        self.posts = []

    def post(self, path, **params):
        self.posts.append((path, params))
        return {}


class _Base(unittest.TestCase):
    def setUp(self):
        import models.database as mdb
        from models.database import TentacleUser
        from services import download_readiness
        download_readiness.reset()
        d = temp_dir(self)
        engine = create_engine(f"sqlite:///{d}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        self.adult = TentacleUser(id=1, jellyfin_user_id="a" * 32, display_name="Adult", is_admin=False)
        self.kid = TentacleUser(id=2, jellyfin_user_id="b" * 32, display_name="Kid", is_admin=False,
                                kids_level=1)
        self.db.add_all([self.adult, self.kid])
        self.db.commit()

        from services import pending_favourites as pf
        self.pf = pf
        self.jf = _FakeJellyfin()
        self.maps = {"movie": {}, "series": {}}
        self.arr = {"movie": set(), "series": set()}
        self.visible = set()
        for target, fn in (
            ("services.pending_favourites._jellyfin_map", lambda kind: self.maps[kind]),
            ("services.pending_favourites._arr_ids", lambda: self.arr),
            ("services.family.jellyfin", lambda db: self.jf),
            ("services.family.visible_titles", lambda db, user: self.visible),
            ("services.person_access.library_limited", lambda db, user: False),
        ):
            p = mock.patch(target, fn)
            p.start()
            self.addCleanup(p.stop)

    def request(self, user, kind, tmdb_id):
        from models.database import DownloadRequest
        self.db.add(DownloadRequest(tmdb_id=tmdb_id, media_type=kind, user_id=user.id))
        self.db.commit()

    def rows(self):
        from models.database import PendingFavourite
        return [(r.user_id, r.media_type, r.tmdb_id) for r in self.db.query(PendingFavourite)]

    def favs(self):
        return [(path, params.get("userId")) for path, params in self.jf.posts]


class TestSettle(_Base):
    def test_waits_until_the_title_is_in_jellyfin_then_sets_it(self):
        self.request(self.adult, "movie", 10)
        self.pf.want(self.db, self.adult.id, "movie", [10])
        out = self.pf.settle(self.db)
        self.assertEqual(out, {"set": 0, "dropped": 0, "waiting": 1})
        self.assertEqual(self.favs(), [])

        self.maps["movie"][10] = "abc123"     # the download (or stream) arrived
        out = self.pf.settle(self.db)
        self.assertEqual(out["set"], 1)
        self.assertEqual(self.favs(), [("/UserFavoriteItems/abc123", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")])
        self.assertEqual(self.rows(), [])

    def test_already_in_jellyfin_is_set_at_once(self):
        # A stream Tentacle has: the add's own settle sets it, no request needed
        self.maps["series"][20] = "ser-ies-1"
        self.pf.want(self.db, self.adult.id, "series", [20])
        self.assertEqual(self.pf.settle(self.db)["set"], 1)
        self.assertEqual(self.favs()[0][0], "/UserFavoriteItems/series1")

    def test_stored_item_id_from_a_download_counts(self):
        from models.database import Movie
        self.db.add(Movie(tmdb_id=30, title="M", source="radarr", jellyfin_item_id="stored1"))
        self.db.commit()
        self.pf.want(self.db, self.adult.id, "movie", [30])
        self.assertEqual(self.pf.settle(self.db)["set"], 1)
        self.assertEqual(self.favs()[0][0], "/UserFavoriteItems/stored1")

    def test_only_the_person_who_asked_gets_it(self):
        self.maps["movie"][10] = "x1"
        self.request(self.kid, "movie", 10)   # the kid asked too, without the box
        self.pf.want(self.db, self.adult.id, "movie", [10])
        self.pf.settle(self.db)
        self.assertEqual([u for _, u in self.favs()], ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"])

    def test_kid_gets_it_only_where_jellyfin_lets_them_open_it(self):
        self.maps["movie"][10] = "x1"
        self.request(self.kid, "movie", 10)
        self.pf.want(self.db, self.kid.id, "movie", [10])
        self.assertEqual(self.pf.settle(self.db)["waiting"], 1)
        self.assertEqual(self.favs(), [])
        self.visible = {("movie", 10)}
        self.assertEqual(self.pf.settle(self.db)["set"], 1)

    def test_cancelled_request_drops_the_wish(self):
        from models.database import DownloadRequest
        self.request(self.adult, "movie", 10)
        self.pf.want(self.db, self.adult.id, "movie", [10])
        self.pf.settle(self.db)
        self.db.query(DownloadRequest).delete()   # Stop looking
        self.db.commit()
        out = self.pf.settle(self.db)
        self.assertEqual(out["dropped"], 1)
        self.assertEqual(self.rows(), [])

    def test_request_waiting_for_an_admin_keeps_it_and_a_no_drops_it(self):
        from models.database import MediaRequest
        req = MediaRequest(user_id=self.adult.id, kind="movie", tmdb_id=10, title="M",
                           payload=json.dumps({"tmdb_ids": [10], "favourite": True}))
        self.db.add(req)
        self.db.commit()
        self.pf.want(self.db, self.adult.id, "movie", [10])
        self.assertEqual(self.pf.settle(self.db)["waiting"], 1)
        req.status = "declined"
        self.db.commit()
        self.assertEqual(self.pf.settle(self.db)["dropped"], 1)

    def test_in_radarr_without_a_tentacle_request_keeps_waiting(self):
        self.arr["movie"] = {10}
        self.pf.want(self.db, self.adult.id, "movie", [10])
        self.assertEqual(self.pf.settle(self.db)["waiting"], 1)

    def test_held_back_while_being_got_ready(self):
        from services import download_readiness
        self.maps["movie"][10] = "x1"
        self.request(self.adult, "movie", 10)
        self.pf.want(self.db, self.adult.id, "movie", [10])
        tok = download_readiness.begin("movie", 10, "M")
        self.assertEqual(self.pf.settle(self.db)["set"], 0)
        with mock.patch("services.pending_favourites.settle_soon") as soon:
            download_readiness.end(tok, True)
        soon.assert_called_once()   # "ready to watch" sets it
        self.assertEqual(self.pf.settle(self.db)["set"], 1)

    def test_cancelled_while_someone_elses_copy_is_coming_drops_it(self):
        from models.database import DownloadRequest
        self.request(self.adult, "movie", 10)
        self.request(self.kid, "movie", 10)
        self.arr["movie"] = {10}               # Radarr keeps it for the kid
        self.pf.want(self.db, self.adult.id, "movie", [10])
        self.db.query(DownloadRequest).filter(DownloadRequest.user_id == self.adult.id).delete()
        self.db.commit()
        self.assertEqual(self.pf.settle(self.db)["dropped"], 1)
        self.maps["movie"][10] = "x1"          # the kid's copy arrives
        self.pf.settle(self.db)
        self.assertEqual(self.favs(), [])

    def test_a_wish_too_old_is_let_go(self):
        from datetime import datetime, timedelta
        from models.database import PendingFavourite
        self.request(self.kid, "movie", 10)
        self.maps["movie"][10] = "x1"          # there, but the kid may never open it
        self.pf.want(self.db, self.kid.id, "movie", [10])
        row = self.db.query(PendingFavourite).one()
        row.created_at = datetime.utcnow() - timedelta(days=self.pf.MAX_AGE_DAYS + 1)
        self.db.commit()
        self.assertEqual(self.pf.settle(self.db)["dropped"], 1)

    def test_a_call_during_a_pass_gets_its_own_pass(self):
        calls = []

        def once(db):
            calls.append(1)
            if len(calls) == 1:
                self.pf.settle(db)             # lands while the first pass holds the lock
            return {"set": 0, "dropped": 0, "waiting": 0}
        with mock.patch.object(self.pf, "_settle_once", once):
            self.pf.settle(self.db)
        self.assertEqual(len(calls), 2)

    def test_want_twice_keeps_one_row(self):
        self.pf.want(self.db, self.adult.id, "movie", [10])
        self.pf.want(self.db, self.adult.id, "movie", [10, "x", 0])
        self.assertEqual(self.rows(), [(1, "movie", 10)])

    def test_nothing_waiting_touches_nothing(self):
        with mock.patch("services.pending_favourites._jellyfin_map") as m:
            self.assertEqual(self.pf.settle(self.db), {"set": 0, "dropped": 0, "waiting": 0})
        m.assert_not_called()


class TestAddRoute(_Base):
    def test_a_request_that_was_not_sent_keeps_no_wish(self):
        import routers.lists as lists
        body = lists.AddMissingBody(tmdb_ids=[10], favourite=True)
        for resp in ({"added": 0, "failed": 1, "detail": "Not sent"}, {"pending": 0, "failed": 1}):
            out = lists._favourite_too(self.db, self.adult, "movie", body, resp)
            self.assertNotIn("favourite", out)
        self.assertEqual(self.rows(), [])

    def test_box_ticked_keeps_the_wish_and_says_so(self):
        import routers.lists as lists
        body = lists.AddMissingBody(tmdb_ids=[10], favourite=True)
        with mock.patch("services.pending_favourites.settle_soon") as soon:
            resp = lists._favourite_too(self.db, self.adult, "movie", body, {"added": 1})
        self.assertTrue(resp["favourite"])
        self.assertEqual(self.rows(), [(1, "movie", 10)])
        soon.assert_called_once()

    def test_box_not_ticked_changes_nothing(self):
        import routers.lists as lists
        body = lists.AddMissingBody(tmdb_ids=[10])
        resp = lists._favourite_too(self.db, self.adult, "movie", body, {"added": 1})
        self.assertEqual(resp, {"added": 1})
        self.assertEqual(self.rows(), [])

    def test_family_request_held_for_an_admin_keeps_the_wish(self):
        import routers.lists as lists
        from services import approvals
        body = lists.AddMissingBody(tmdb_ids=[10], favourite=True)
        with mock.patch.object(approvals, "needs_approval", lambda u: True), \
             mock.patch.object(approvals, "hold", lambda *a, **k: {"pending": 1, "detail": "Sent"}), \
             mock.patch("services.pending_favourites.settle_soon"):
            resp = lists.add_to_radarr(body, self.db, self.adult, None)
        self.assertEqual(resp.get("pending"), 1)
        self.assertEqual(self.rows(), [(1, "movie", 10)])


if __name__ == "__main__":
    unittest.main()
