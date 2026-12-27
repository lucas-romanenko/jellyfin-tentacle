"""'Get a better copy' (#906, services/better_copy.py).

A film that plays from a provider stream and has no download can be asked
for as a download at a picked quality: an ordinary Radarr request (approvals
apply), the film goes on the prefer-download list and Radarr's entry gets the
"tentacle-keep" tag. Once Radarr has the file the pair is resolved as Keep
Downloaded whatever the duplicates rule's mode (also off), with the Deletion
Log reason "better-copy". Nothing found in 14 days: the asker is told once.
Radarr and Jellyfin are fakes; no provider is ever contacted.

Run from tentacle/:  python -m unittest tests.test_better_copy
"""
import json
import logging
import shutil
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from models.database import (
    Base, DeletionLog, Duplicate, MediaRequest, Movie, Notification, Setting, TentacleUser,
)
from tests.test_duplicates_rule import Arr, grab
from tmp_dirs import temp_dir


def setUpModule(): logging.disable(logging.CRITICAL)
def tearDownModule(): logging.disable(logging.NOTSET)


class FakeRadarrHttp:
    """Radarr's /movie, /tag and /command, as services.better_copy calls them."""

    def __init__(self, movie=None, tags=()):
        self.movie = movie
        self.tags = list(tags)
        self.calls = []

    def _resp(self, data):
        return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url.rsplit("/api/v3/", 1)[1]))
        if url.endswith("/tag"):
            return self._resp(self.tags)
        return self._resp([self.movie] if self.movie else [])

    def post(self, url, headers=None, json=None, timeout=None):
        path = url.rsplit("/api/v3/", 1)[1]
        self.calls.append(("POST", path, json))
        if path == "tag":
            t = {"id": 7, "label": json["label"]}
            self.tags.append(t)
            return self._resp(t)
        return self._resp({})

    def put(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("PUT", url.rsplit("/api/v3/", 1)[1], json))
        self.movie = json
        return self._resp(json)


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = temp_dir(self)
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        engine = create_engine(f"sqlite:///{tmp}/t.db", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for k, v in (("radarr_url", "http://radarr"), ("radarr_api_key", "r"),
                     ("provider_health", json.dumps({"1": {"state": "ok"}}))):
            self.db.add(Setting(key=k, value=v))
        self.admin = TentacleUser(jellyfin_user_id="a1", display_name="Lucas", is_admin=True,
                                  notifications_enabled=True)
        self.kid = TentacleUser(jellyfin_user_id="k1", display_name="Sam", is_admin=False,
                                request_mode="ask", notifications_enabled=True)
        self.db.add_all([self.admin, self.kid])
        self.db.commit()
        Arr.movies, Arr.series, Arr.files, Arr.history, Arr.calls = {}, {}, {}, {}, []
        mock.patch("services.radarr.RadarrService", Arr).start()
        mock.patch("services.duplicates_auto._Facts._read_played", lambda facts: set()).start()
        mock.patch("requests.Session.request", side_effect=AssertionError("network used")).start()
        self.addCleanup(mock.patch.stopall)

    def stream_film(self, tmdb_id=1, title="Heat"):
        vod = self.root / "vod" / title
        vod.mkdir(parents=True)
        strm = vod / f"{title}.strm"
        strm.write_text(f"http://tentacle/api/vod/movie/{tmdb_id}.mkv")
        (vod / f"{title}.nfo").write_text("<movie/>")
        self.db.add(Movie(tmdb_id=tmdb_id, title=title, source="provider_1", provider_id=1,
                          strm_path=str(strm), tags=["Netflix Movies"]))
        self.db.commit()
        return strm

    def download_lands(self, tmdb_id=1, title="Heat"):
        """What Radarr's import and Tentacle's scan leave: the file, and a pending pair."""
        dl = self.root / "movies" / title
        dl.mkdir(parents=True)
        mkv = dl / f"{title}.mkv"
        mkv.write_bytes(b"\0" * 8)
        Arr.movies[tmdb_id] = {"id": tmdb_id, "tmdbId": tmdb_id, "title": title, "path": str(dl)}
        Arr.files[("movie", tmdb_id)] = [{"id": tmdb_id * 100 + 1, "path": str(mkv)}]
        Arr.history[tmdb_id] = grab(f"nzb{tmdb_id}")
        row = self.db.query(Movie).filter_by(tmdb_id=tmdb_id).one()
        row.radarr_path = str(mkv)
        self.db.add(Duplicate(tmdb_id=tmdb_id, media_type="movie", resolution="pending",
                              sources=[{"source": "radarr", "path": str(mkv)},
                                       {"source": "provider_1", "path": row.strm_path}]))
        self.db.commit()
        return mkv

    def ask(self, user, tmdb_id=1, profile=None, http=None, added=True):
        from routers import lists
        from services.media_requests import RequestOutcome
        out = RequestOutcome()
        if added:
            out.added.append(tmdb_id)
            out.report.record("added")
        else:
            out.report.record("exists")
        http = http or FakeRadarrHttp(movie={"id": 50, "tmdbId": tmdb_id, "tags": [], "hasFile": False,
                                             "monitored": True, "qualityProfileId": 1})
        body = lists.AddMissingBody(tmdb_ids=[tmdb_id], better_copy=True, quality_profile_override=profile)
        with mock.patch("services.media_requests.request_movies", return_value=out) as req, \
                mock.patch("services.better_copy.requests", http):
            result = lists.add_to_radarr(body, db=self.db, user=user, request=None)
        return result, req, http


class Asking(_Base):
    def test_an_admin_asks_and_radarr_gets_it_tagged(self):
        from services import better_copy
        self.stream_film()
        result, req, http = self.ask(self.admin, profile=4)
        self.assertEqual(1, result["added"])
        self.assertEqual(4, req.call_args.kwargs["quality_profile_override"])
        self.db.expire_all()
        self.assertTrue(self.db.query(Movie).filter_by(tmdb_id=1).one().prefer_download)
        self.assertEqual("searching", better_copy.for_detail(self.db, 1)["state"])
        self.assertEqual("Lucas", better_copy.for_detail(self.db, 1)["by"])
        self.assertIn(("POST", "tag", {"label": "tentacle-keep"}), http.calls)
        self.assertEqual([7], http.movie["tags"])
        # Just added with search on: no second search.
        self.assertFalse([c for c in http.calls if c[1] == "command"])
        # Not offered twice while it is being looked for.
        self.assertFalse(better_copy.offerable(self.db, 1))

    def test_already_in_radarr_without_a_file_gets_the_profile_and_a_search(self):
        self.stream_film()
        http = FakeRadarrHttp(movie={"id": 50, "tmdbId": 1, "tags": [3], "hasFile": False,
                                     "monitored": False, "qualityProfileId": 1},
                              tags=[{"id": 9, "label": "tentacle-keep"}])
        self.ask(self.admin, profile=4, http=http, added=False)
        self.assertEqual((4, True, [3, 9]), (http.movie["qualityProfileId"], http.movie["monitored"],
                                             http.movie["tags"]))
        self.assertIn(("POST", "command", {"name": "MoviesSearch", "movieIds": [50]}), http.calls)

    def test_only_a_stream_without_a_download_is_offered(self):
        from services import better_copy
        self.db.add(Movie(tmdb_id=2, title="Downloaded", source="radarr", radarr_path="/m/x.mkv"))
        self.db.commit()
        self.assertFalse(better_copy.offerable(self.db, 2))
        self.assertFalse(better_copy.offerable(self.db, 3))   # not in the library
        with self.assertRaises(HTTPException) as e:
            self.ask(self.admin, tmdb_id=2)
        self.assertEqual(409, e.exception.status_code)

    def test_a_family_request_waits_and_starts_when_approved(self):
        from services import approvals, better_copy
        self.stream_film()
        with mock.patch("services.approvals._tell_admins_new"):
            result, req, _ = self.ask(self.kid, profile=4)
        self.assertEqual(1, result["pending"])
        req.assert_not_called()
        self.assertIsNone(better_copy.for_detail(self.db, 1))
        row = self.db.query(MediaRequest).one()
        self.assertTrue(json.loads(row.payload)["better_copy"])
        http = FakeRadarrHttp(movie={"id": 50, "tmdbId": 1, "tags": [], "hasFile": False})
        with mock.patch("services.approvals._replay", return_value={"added": 1}), \
                mock.patch("services.approvals._tell_owner"), mock.patch("services.approvals._answered"), \
                mock.patch("services.better_copy.requests", http):
            self.assertTrue(approvals.approve(self.db, row.id, self.admin)["ok"])
        st = better_copy.for_detail(self.db, 1)
        self.assertEqual(("searching", "Sam"), (st["state"], st["by"]))

    def test_radarr_failing_to_tag_doesnt_undo_the_request(self):
        from services import better_copy
        self.stream_film()
        broken = mock.Mock(get=mock.Mock(side_effect=OSError("down")))
        self.ask(self.admin, http=broken)
        self.assertEqual("searching", better_copy.for_detail(self.db, 1)["state"])


class WhenItLands(_Base):
    def test_the_download_replaces_the_stream_with_the_rule_off(self):
        from services import better_copy, duplicates_auto
        strm = self.stream_film()
        self.ask(self.admin)
        mkv = self.download_lands()
        self.assertEqual("off", duplicates_auto.mode(self.db))
        better_copy.run(self.db)
        self.db.expire_all()
        self.assertFalse(strm.exists())
        self.assertTrue(mkv.exists())
        self.assertEqual("keep_radarr", self.db.query(Duplicate).one().resolution)
        self.assertEqual("radarr", self.db.query(Movie).one().source)
        log = self.db.query(DeletionLog).one()
        self.assertEqual("better-copy", log.reason)
        self.assertIn("Lucas", log.detail)
        self.assertEqual("kept", better_copy.for_detail(self.db, 1)["state"])
        self.assertFalse(Arr.calls)   # nothing deleted in Radarr

    def test_the_15_minute_job_runs_it_whatever_the_rule(self):
        from services import duplicates_auto
        with mock.patch("models.database.SessionLocal", return_value=self.db), \
                mock.patch("services.better_copy.run") as run:
            duplicates_auto.run_scheduled()
        run.assert_called_once()

    def test_a_pair_nobody_asked_for_is_left_to_the_rule(self):
        from services import better_copy
        strm = self.stream_film()
        self.download_lands()
        self.assertEqual(0, better_copy.settle(self.db))
        self.assertTrue(strm.exists())
        self.assertEqual("pending", self.db.query(Duplicate).one().resolution)

    def test_not_while_radarr_has_no_real_file(self):
        from services import better_copy
        strm = self.stream_film()
        self.ask(self.admin)
        self.download_lands()
        Arr.files[("movie", 1)] = []
        self.assertEqual(0, better_copy.settle(self.db, 1))
        self.assertTrue(strm.exists())


class Review(_Base):
    """What the code review of the first version found."""

    def test_a_film_whose_pair_was_resolved_before_still_settles(self):
        from services import better_copy
        strm = self.stream_film()
        self.db.add(Duplicate(tmdb_id=1, media_type="movie", resolution="keep_vod", sources=[]))
        self.db.commit()
        self.ask(self.admin)
        mkv = self.download_lands()
        # The scan records no new pair for a film that had one.
        self.db.query(Duplicate).filter_by(resolution="pending").delete()
        self.db.commit()
        self.assertEqual(1, better_copy.settle(self.db))
        self.assertFalse(strm.exists())
        self.assertTrue(mkv.exists())
        self.assertEqual("kept", better_copy.for_detail(self.db, 1)["state"])

    def test_kept_on_the_duplicates_page_first_reads_kept(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin)
        self.download_lands()
        row = self.db.query(Movie).one()
        row.source = "radarr"
        self.db.query(Duplicate).one().resolution = "keep_radarr"
        self.db.commit()
        self.assertEqual(0, better_copy.settle(self.db))
        self.assertEqual("kept", better_copy.for_detail(self.db, 1)["state"])

    def test_a_cancelled_request_is_forgotten_and_can_be_made_again(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin)
        with mock.patch("services.better_copy.requests", FakeRadarrHttp(movie=None)):
            self.assertEqual(1, better_copy.forget_dropped(self.db))
        self.db.expire_all()
        self.assertIsNone(better_copy.for_detail(self.db, 1))
        self.assertFalse(self.db.query(Movie).one().prefer_download)
        self.assertTrue(better_copy.offerable(self.db, 1))
        self.assertEqual(0, better_copy.tell_not_found(self.db, datetime.utcnow() + timedelta(days=20)))

    def test_radarr_that_cant_be_asked_forgets_nothing(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin)
        with mock.patch("services.better_copy.requests", mock.Mock(get=mock.Mock(side_effect=OSError("down")))):
            self.assertEqual(0, better_copy.forget_dropped(self.db))
        self.assertEqual("searching", better_copy.for_detail(self.db, 1)["state"])

    def test_a_waiting_request_becomes_a_better_copy(self):
        from services import approvals
        self.stream_film()
        self.db.add(MediaRequest(user_id=self.kid.id, kind="movie", tmdb_id=1, title="Heat",
                                 payload=json.dumps({"tmdb_ids": [1]}), status="pending"))
        self.db.commit()
        result, req, _ = self.ask(self.kid, profile=4)
        self.assertEqual(1, result["pending"])
        row = self.db.query(MediaRequest).one()
        self.assertEqual((True, 4), (json.loads(row.payload)["better_copy"],
                                     json.loads(row.payload)["quality_profile_override"]))

    def test_default_switches_an_admins_existing_entry_to_the_default_profile(self):
        self.stream_film()
        mdb.set_setting(self.db, "radarr_quality_profile_id", "6")
        http = FakeRadarrHttp(movie={"id": 50, "tmdbId": 1, "tags": [], "hasFile": False,
                                     "monitored": True, "qualityProfileId": 1})
        self.ask(self.admin, profile=None, http=http, added=False)
        self.assertEqual(6, http.movie["qualityProfileId"])

    def test_a_family_pick_doesnt_change_someone_elses_entry_but_searches(self):
        from services import approvals, better_copy
        self.stream_film()
        http = FakeRadarrHttp(movie={"id": 50, "tmdbId": 1, "tags": [], "hasFile": False,
                                     "monitored": True, "qualityProfileId": 1})
        with mock.patch("services.better_copy.requests", http):
            better_copy.start(self.db, 1, self.kid, already_in_radarr=True, profile_id=4)
        self.assertEqual(1, http.movie["qualityProfileId"])
        self.assertIn(("POST", "command", {"name": "MoviesSearch", "movieIds": [50]}), http.calls)

    def test_a_radarr_update_that_failed_is_tried_again(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin, http=mock.Mock(get=mock.Mock(side_effect=OSError("down"))))
        http = FakeRadarrHttp(movie={"id": 50, "tmdbId": 1, "tags": [], "hasFile": False})
        with mock.patch("services.better_copy.requests", http):
            better_copy.run(self.db)
        self.assertEqual([7], http.movie["tags"])
        self.assertTrue(better_copy.state(self.db, 1)["radarr_ok"])

    def test_asking_again_after_told_still_puts_the_flag_back_on_cancel(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin)
        better_copy.tell_not_found(self.db, datetime.utcnow() + timedelta(days=20))
        self.assertEqual("told", better_copy.state(self.db, 1)["state"])
        self.ask(self.admin)   # asked a second time
        self.assertFalse(better_copy.state(self.db, 1)["prefer_before"])
        with mock.patch("services.better_copy.requests", FakeRadarrHttp(movie=None)):
            self.assertEqual(1, better_copy.forget_dropped(self.db))
        self.db.expire_all()
        self.assertFalse(self.db.query(Movie).one().prefer_download)

    def test_radarr_not_listing_the_film_yet_is_tried_again(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin, http=FakeRadarrHttp(movie=None))
        self.assertFalse(better_copy.state(self.db, 1)["radarr_ok"])
        http = FakeRadarrHttp(movie={"id": 50, "tmdbId": 1, "tags": [], "hasFile": False})
        with mock.patch("services.better_copy.requests", http):
            better_copy.run(self.db)
        self.assertEqual([7], http.movie["tags"])
        self.assertTrue(better_copy.state(self.db, 1)["radarr_ok"])

    def test_default_on_a_waiting_request_keeps_the_profile_picked_before(self):
        self.stream_film()
        self.db.add(MediaRequest(user_id=self.kid.id, kind="movie", tmdb_id=1, title="Heat",
                                 payload=json.dumps({"tmdb_ids": [1], "quality_profile_override": 4}),
                                 status="pending"))
        self.db.commit()
        self.ask(self.kid, profile=None)
        payload = json.loads(self.db.query(MediaRequest).one().payload)
        self.assertEqual((True, 4), (payload["better_copy"], payload["quality_profile_override"]))


class NothingFound(_Base):
    def test_the_asker_is_told_once_after_14_days(self):
        from services import better_copy
        self.stream_film()
        self.ask(self.admin)
        now = datetime.utcnow()
        self.assertEqual(0, better_copy.tell_not_found(self.db, now + timedelta(days=13)))
        self.assertEqual(1, better_copy.tell_not_found(self.db, now + timedelta(days=15)))
        self.assertEqual(0, better_copy.tell_not_found(self.db, now + timedelta(days=16)))
        n = self.db.query(Notification).one()
        self.assertEqual(self.admin.id, n.user_id)
        self.assertIn("No better copy of Heat", n.message)
        # Still searching as far as the page goes, and it still settles when it comes.
        self.assertEqual("searching", better_copy.for_detail(self.db, 1)["state"])
        strm = Path(self.db.query(Movie).one().strm_path)
        self.download_lands()
        self.assertEqual(1, better_copy.settle(self.db))
        self.assertFalse(strm.exists())


if __name__ == "__main__":
    unittest.main()
