"""#959: a second person who asks for a title someone already requested gets a
request of their own.

Requests were one row per title (uq_download_request on tmdb_id + media_type).
When B asked for a film A had asked for, Radarr said "already exists", nothing
was recorded for B, and B's Activity (filtered to their own requests) never
showed it; B wasn't told when it arrived either. Now each person who asks has
their own row: Radarr/Sonarr still get one add, both see it in Activity, both
are told when it's ready, and one family member's cancel drops only their own
interest while someone else still wants the title.

Run from the tentacle/ directory:  python -m unittest tests.test_shared_requests
"""
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
import routers.activity as activity
from services import media_requests
from services.arr_add import ADDED, EXISTS
from tmp_dirs import temp_dir


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = Path(temp_dir(self))
        engine = create_engine(f"sqlite:///{tmp}/t.db")
        mdb.Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for k, v in {"radarr_url": "http://r", "radarr_api_key": "k",
                     "sonarr_url": "http://s", "sonarr_api_key": "k"}.items():
            mdb.set_setting(self.db, k, v)
        self.admin = mdb.TentacleUser(jellyfin_user_id="a" * 32, display_name="Admin", is_admin=True)
        self.ann = mdb.TentacleUser(jellyfin_user_id="b" * 32, display_name="Ann", request_mode="direct")
        self.ben = mdb.TentacleUser(jellyfin_user_id="c" * 32, display_name="Ben", request_mode="direct")
        self.db.add_all([self.admin, self.ann, self.ben])
        self.db.commit()
        for p in (mock.patch.object(media_requests, "_choose_profile", return_value=(1, "HD (default)")),
                  mock.patch.object(media_requests, "_radarr_root", return_value=("/movies", "default")),
                  mock.patch.object(media_requests, "_bust_discover_cache")):
            p.start()
            self.addCleanup(p.stop)

    def requesters(self, tmdb_id, media_type="movie"):
        return sorted(uid for (uid,) in self.db.query(mdb.DownloadRequest.user_id).filter(
            mdb.DownloadRequest.tmdb_id == tmdb_id, mdb.DownloadRequest.media_type == media_type))

    def ask_movie(self, user, outcome, already_owned=None, join=True):
        with mock.patch.object(media_requests.arr_add, "add_movie_to_radarr",
                               return_value=(outcome, None)) as add:
            out = media_requests.request_movies(self.db, [603], user_id=user.id, via="test",
                                                already_owned=already_owned, join=join)
        return out, add


class SecondRequester(_Base):
    def test_the_second_person_gets_their_own_request_and_radarr_one_add_each_time(self):
        self.ask_movie(self.ann, ADDED)
        out, add = self.ask_movie(self.ben, EXISTS)
        self.assertEqual(1, add.call_count)
        self.assertEqual(1, out.report.already_exists)
        self.assertEqual(sorted([self.ann.id, self.ben.id]), self.requesters(603))

    def test_asking_twice_keeps_one_row_per_person(self):
        self.ask_movie(self.ann, ADDED)
        media_requests.record_download_request(self.db, 603, "movie", self.ann.id)
        self.assertEqual([self.ann.id], self.requesters(603))

    def test_a_title_nobody_asked_for_in_tentacle_is_not_taken_over(self):
        # Added in Radarr directly: Ben asking doesn't make it his (he'd get
        # cancel and delete rights over the admin's own add).
        self.ask_movie(self.ben, EXISTS)
        self.assertEqual([], self.requesters(603))

    def test_a_list_auto_add_never_joins(self):
        self.ask_movie(self.ann, ADDED)
        self.ask_movie(self.ben, EXISTS, join=False)
        self.assertEqual([self.ann.id], self.requesters(603))

    def test_asking_again_adds_no_second_history_row(self):
        self.ask_movie(self.ann, ADDED)
        self.ask_movie(self.ben, EXISTS)
        self.ask_movie(self.ben, EXISTS)
        self.ask_movie(self.ann, EXISTS)
        self.assertEqual(2, self.db.query(mdb.DownloadHistory).count())

    def test_a_show_asked_for_by_tvdb_id_sonarr_already_has(self):
        self.db.add(mdb.DownloadRequest(tmdb_id=1396, media_type="series", user_id=self.ann.id))
        self.db.commit()
        sonarr = mock.Mock(last_error=None)
        sonarr.add_series.return_value = {"alreadyExists": True}
        sonarr.get_all_series.return_value = [{"tvdbId": 81189, "tmdbId": 1396}]
        with mock.patch("services.sonarr.SonarrService", return_value=sonarr), \
                mock.patch.object(media_requests, "_sonarr_root_folders", return_value=[{"path": "/tv"}]):
            media_requests.request_series(self.db, tvdb_ids=[81189], user_id=self.ben.id, via="test", join=True)
        self.assertEqual(sorted([self.ann.id, self.ben.id]), self.requesters(1396, "series"))

    def test_a_film_already_downloaded_is_not_taken_over(self):
        self.ask_movie(self.ann, ADDED)
        self.ask_movie(self.ben, EXISTS, already_owned=lambda tid: True)
        self.assertEqual([self.ann.id], self.requesters(603))

    def test_a_vod_film_whose_radarr_file_is_on_disk_is_not_taken_over(self):
        self.ask_movie(self.ann, ADDED)
        self.db.add(mdb.Movie(tmdb_id=603, title="The Matrix", source="provider_1", radarr_path="/movies/m.mkv"))
        self.db.commit()
        self.ask_movie(self.ben, EXISTS)
        self.assertEqual([self.ann.id], self.requesters(603))

    def test_a_show_sonarr_already_has(self):
        self.db.add(mdb.DownloadRequest(tmdb_id=1399, media_type="series", user_id=self.ann.id))
        self.db.commit()
        sonarr = mock.Mock(last_error=None)
        sonarr.add_series.return_value = {"alreadyExists": True}
        with mock.patch("services.sonarr.SonarrService", return_value=sonarr), \
                mock.patch.object(media_requests, "_tmdb_service", return_value=None), \
                mock.patch.object(media_requests, "_sonarr_root_folders",
                                  return_value=[{"path": "/tv"}]):
            out = media_requests.request_series(self.db, tmdb_ids=[1399], user_id=self.ben.id, via="test",
                                                join=True)
        self.assertEqual(1, out.report.already_exists)
        self.assertEqual(sorted([self.ann.id, self.ben.id]), self.requesters(1399, "series"))


class ActivityShowsIt(_Base):
    def activity(self, user):
        item = {"media_type": "movie", "tmdb_id": 603, "title": "The Matrix", "year": "1999"}
        wanted = {"unreleased": [], "searching": [dict(item)], "_searching_all": [dict(item)]}
        with mock.patch.object(activity, "_build_downloads", return_value=[]), \
                mock.patch.object(activity, "_watch_arr_searches"), \
                mock.patch.object(activity, "_get_wanted", return_value=wanted), \
                mock.patch.object(activity, "_get_recently_downloaded", return_value=[]), \
                mock.patch.object(activity, "_enrich_posters"), \
                mock.patch("services.arr_insight.coming_up", return_value=[]), \
                mock.patch("services.arr_insight.cached_line", return_value=""), \
                mock.patch("services.watch_links.linker") as linker:
            linker.return_value.attach.side_effect = lambda x: x
            return activity.get_activity(request=mock.Mock(), db=self.db, user=user)

    def test_both_requesters_see_it_searching_and_the_admin_sees_both_names(self):
        self.ask_movie(self.ann, ADDED)
        self.ask_movie(self.ben, EXISTS)
        for who in (self.ann, self.ben):
            self.assertEqual([603], [x["tmdb_id"] for x in self.activity(who)["searching"]], who.display_name)
        card = self.activity(self.admin)["searching"][0]
        self.assertEqual("Ann, Ben", card["requested_by"])
        self.assertEqual("Ann, Ben", card["for"])


class ReadyNotifications(_Base):
    def test_every_requester_is_told_and_the_admin_once(self):
        self.ask_movie(self.ann, ADDED)
        self.ask_movie(self.ben, EXISTS)
        with mock.patch.object(mdb, "sees_others_downloads", return_value=True):
            told = mdb.notify_requesters(self.db, 603, "movie", "The Matrix", "The Matrix is ready")
        self.assertEqual({self.ann.id, self.ben.id}, told)
        got = sorted(n.user_id for n in self.db.query(mdb.Notification).all())
        self.assertEqual(sorted([self.admin.id, self.ann.id, self.ben.id]), got)


class CancelDropsOnlyYourInterest(_Base):
    def setUp(self):
        super().setUp()
        self.radarr = mock.Mock()
        self.radarr.get_movie_by_tmdb.return_value = {"id": 11, "tmdbId": 603, "title": "The Matrix",
                                                      "path": "/data/movies/The Matrix (1999)"}
        self.radarr.delete_movie_by_id.return_value = True
        for p in (mock.patch("services.radarr.RadarrService", return_value=self.radarr),
                  mock.patch.object(activity, "invalidate_wanted_cache"),
                  mock.patch.object(activity, "_get_wanted", return_value={"unreleased": [], "searching": []})):
            p.start()
            self.addCleanup(p.stop)
        self.ask_movie(self.ann, ADDED)
        self.ask_movie(self.ben, EXISTS)

    def remove(self, user):
        return activity.remove_from_arr(activity.ArrTitle(media_type="movie", tmdb_id=603),
                                        request=mock.Mock(), db=self.db, user=user)

    def test_ben_cancels_ann_keeps_it(self):
        r = self.remove(self.ben)
        self.radarr.delete_movie_by_id.assert_not_called()
        self.assertFalse(r["files_deleted"])
        self.assertIn("Ann", r["message"])
        self.assertEqual([self.ann.id], self.requesters(603))

    def test_the_last_requester_cancels_and_radarr_drops_it(self):
        self.remove(self.ben)
        self.remove(self.ann)
        self.radarr.delete_movie_by_id.assert_called_once()
        self.assertEqual([], self.requesters(603))

    def test_an_admin_remove_still_removes_it_for_everyone(self):
        self.remove(self.admin)
        self.radarr.delete_movie_by_id.assert_called_once()
        self.assertEqual([], self.requesters(603))

    def test_someone_who_never_asked_still_cannot(self):
        stranger = mdb.TentacleUser(jellyfin_user_id="d" * 32, display_name="Cy")
        self.db.add(stranger)
        self.db.commit()
        with self.assertRaises(HTTPException) as e:
            self.remove(stranger)
        self.assertEqual(403, e.exception.status_code)

    def test_ben_cannot_delete_a_downloaded_film_ann_asked_for_too(self):
        from routers import library
        self.db.add(mdb.Movie(tmdb_id=603, title="The Matrix", source="radarr"))
        self.db.commit()
        with mock.patch.object(library, "get_user_from_request", return_value=self.ben), \
                self.assertRaises(HTTPException) as e:
            library.delete_download(603, "movie", request=mock.Mock(), db=self.db)
        self.assertEqual(409, e.exception.status_code)
        self.assertIn("Ann", e.exception.detail)
        self.radarr.delete_movie_by_id.assert_not_called()
        self.assertEqual(1, self.db.query(mdb.Movie).count())
        self.assertEqual(sorted([self.ann.id, self.ben.id]), self.requesters(603))

    def test_cancelling_a_downloaded_show_from_activity_drops_only_bens_interest(self):
        self.db.add(mdb.Series(tmdb_id=1399, title="Game of Thrones", source="sonarr"))
        self.db.add_all([mdb.DownloadRequest(tmdb_id=1399, media_type="series", user_id=u.id)
                         for u in (self.ann, self.ben)])
        self.db.commit()
        r = activity.remove_from_arr(activity.ArrTitle(media_type="series", tmdb_id=1399, delete_downloaded=True),
                                     request=mock.Mock(), db=self.db, user=self.ben)
        self.assertTrue(r["kept_for_others"])
        self.assertEqual(1, self.db.query(mdb.Series).count())
        self.assertEqual([self.ann.id], self.requesters(1399, "series"))


class ChangesForEveryone(CancelDropsOnlyYourInterest):
    def test_ben_cannot_replace_or_pick_a_release_for_ann_too(self):
        from routers import library
        with self.assertRaises(HTTPException) as e:
            library.replace_copy("movie", 603, library.ReplaceCopyBody(), db=self.db, user=self.ben)
        self.assertEqual(409, e.exception.status_code)
        with self.assertRaises(HTTPException) as e:
            activity.grab_release(activity.ArrTitle(media_type="movie", tmdb_id=603, guid="g", indexer_id=1),
                                  db=self.db, user=self.ben)
        self.assertEqual(409, e.exception.status_code)
        self.assertIn("Ann", e.exception.detail)

    def test_the_names_fall_back_when_the_other_person_is_gone(self):
        self.db.query(mdb.TentacleUser).filter(mdb.TentacleUser.id == self.ann.id).delete()
        self.db.commit()
        r = self.remove(self.ben)
        self.assertIn("Someone else", r["message"])

    def test_after_dropping_out_bens_history_reads_removed(self):
        from services import download_history as H
        self.remove(self.ben)
        mine = [i for i in H.listing(self.db)["items"] if i["person"] == "Ben"]
        self.assertNotEqual("downloading", mine[0]["status"])


class Migration(unittest.TestCase):
    def test_the_old_one_per_title_key_is_rebuilt_and_rows_kept(self):
        tmp = Path(temp_dir(self))
        path = tmp / "old.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE download_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "tmdb_id INTEGER NOT NULL, media_type VARCHAR NOT NULL, user_id INTEGER NOT NULL, "
                    "created_at DATETIME, CONSTRAINT uq_download_request UNIQUE (tmdb_id, media_type))")
        con.execute("INSERT INTO download_requests (tmdb_id, media_type, user_id) VALUES (603, 'movie', 2)")
        # Ben (3) asked too, before the fix: only his history row was kept.
        con.execute("CREATE TABLE download_history (id INTEGER PRIMARY KEY, user_id INTEGER, tmdb_id INTEGER, "
                    "media_type VARCHAR, asked_at DATETIME)")
        con.executemany("INSERT INTO download_history (user_id, tmdb_id, media_type) VALUES (?, ?, ?)",
                        [(2, 603, "movie"), (3, 603, "movie"), (3, 77, "movie")])
        con.commit()
        mdb._migrate_download_requests_key(con)
        self.assertEqual([(2,), (3,)], con.execute(
            "SELECT user_id FROM download_requests ORDER BY user_id").fetchall(), "77 has no standing request")
        con.execute("DELETE FROM download_requests WHERE user_id = 3")
        con.execute("INSERT INTO download_requests (tmdb_id, media_type, user_id) VALUES (603, 'movie', 3)")
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("INSERT INTO download_requests (tmdb_id, media_type, user_id) VALUES (603, 'movie', 3)")
        self.assertEqual([(2,), (3,)], con.execute(
            "SELECT user_id FROM download_requests ORDER BY user_id").fetchall())
        con.close()


if __name__ == "__main__":
    unittest.main()
