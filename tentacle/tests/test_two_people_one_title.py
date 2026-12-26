"""Two people ask for different seasons of one show while both wait for an
admin. Approving the first adds the show to Sonarr. Approving the second got
"already exists": nothing of the second request was monitored or searched, the
request read "approved" and the person was told "It's downloading now".

Run from the tentacle/ directory:  python -m unittest discover -s tests -p "test_two_people_one_title.py"
"""
import threading
import unittest
from unittest import mock

import requests
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from services import approvals, media_requests
from services import sonarr as sonarr_module
from test_family import Case

NOW, THERE = "It's downloading now", "It's already in the library."


class _Answer:
    def __init__(self, body, status=200):
        self.body, self.status_code, self.history, self.text = body, status, [], str(body)

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class FakeSonarr:
    """Sonarr's API as SonarrService's session: one show, seasons 0 to 3, two
    episodes each."""

    def __init__(self):
        self.series, self.searched, self.down, self.refuse, self.setting_up = None, [], False, False, 0
        self.headers, self.paths = {}, {}
        self.episodes = [{"id": s * 10 + e, "seasonNumber": s, "episodeNumber": e, "monitored": False,
                          "hasFile": False, "episodeFileId": 0} for s in range(4) for e in (1, 2)]

    def monitored(self):
        return [e["id"] for e in self.episodes if e["monitored"]]

    def get(self, url, params=None, timeout=None):
        if self.down:
            raise requests.ConnectionError("down")
        path = url.split("/api/v3")[1]
        if path == "/series/lookup":
            return _Answer([{"title": "Show", "tvdbId": 77, "tmdbId": 1399}])
        if path == "/series":
            return _Answer([dict(self.series)] if self.series else [])
        if path == "/series/5":
            if self.setting_up:
                self.setting_up -= 1
                return _Answer({**self.series, "addOptions": {"monitor": "none"}})
            return _Answer(dict(self.series))
        if path == "/episode":
            return _Answer([dict(e) for e in self.episodes])
        if path == "/episodefile":
            return _Answer([{"id": e["id"], "path": self.paths.get(e["id"], f"/tv/Show/{e['id']}.mkv")} for e in self.episodes if e["hasFile"]])
        raise AssertionError(path)

    def post(self, url, json=None, timeout=None, **kw):
        path = url.split("/api/v3")[1]
        if path == "/command":
            self.searched += json.get("episodeIds") or []
            return _Answer({}, 201)
        if self.series:
            return _Answer([{"errorCode": "SeriesExistsValidator", "errorMessage": "This series has already been added"}], 400)
        self.series = {"id": 5, "title": "Show", "tvdbId": 77, "tmdbId": 1399, "path": "/tv/Show",
                       "monitored": json["monitored"], "monitorNewItems": json["monitorNewItems"]}
        preset = json["addOptions"]["monitor"]
        for e in self.episodes:
            s, n = e["seasonNumber"], e["episodeNumber"]
            if s and (preset == "all" or preset == "firstSeason" and s == 1 or preset == "pilot" and (s, n) == (1, 1)
                      or preset == "lastSeason" and s == 3):
                e["monitored"] = True
                self.searched.append(e["id"])
        return _Answer(dict(self.series), 201)

    def put(self, url, json=None, timeout=None, **kw):
        if self.refuse:
            return _Answer({}, 500)
        if url.endswith("/episode/monitor"):
            for e in self.episodes:
                if e["id"] in json["episodeIds"]:
                    e["monitored"] = json["monitored"]
            return _Answer([], 202)
        self.series.update(json)
        return _Answer(dict(self.series), 202)


class SecondSeason(Case):
    def setUp(self):
        super().setUp()
        for k, v in {"sonarr_url": "http://s", "sonarr_api_key": "k"}.items():
            mdb.set_setting(self.db, k, v)
        self.sonarr = FakeSonarr()
        getattr(sonarr_module, "_searched", {}).clear()
        for p in (mock.patch.object(sonarr_module.requests, "Session", return_value=self.sonarr),
                  mock.patch.object(media_requests, "_choose_profile", return_value=(1, "HD (default)")),
                  mock.patch.object(media_requests, "_sonarr_root_folders", return_value=[{"path": "/tv"}]),
                  mock.patch.object(media_requests, "_tmdb_service", return_value=None),
                  mock.patch.object(media_requests, "coming_out", return_value=None),
                  mock.patch.object(media_requests, "_bust_discover_cache"),
                  mock.patch.object(approvals, "_details", return_value={"title": "Show"}),
                  mock.patch("services.sonarr.time.sleep")):
            p.start()
            self.addCleanup(p.stop)

    def ask(self, who, monitor=None, picks=(), **ids):
        body = {"tmdb_ids": [1399], "tvdb_ids": [], "monitor": monitor,
                "selected_episodes": [{"season": s, "episode": e} for s, e in picks] or None, **ids}
        approvals.hold(self.db, who, "series", body, tmdb_ids=body["tmdb_ids"], tvdb_ids=body["tvdb_ids"])
        return self.db.query(mdb.MediaRequest).order_by(mdb.MediaRequest.id.desc()).first()

    def approve(self, row):
        return approvals.approve(self.db, row.id, self.admin)

    def said(self, who):
        return [n.message for n in self.db.query(mdb.Notification).filter(mdb.Notification.user_id == who.id)]

    def test_a_show_without_episodes_yet(self):
        """Announced only: Sonarr has the show, and no episode of it."""
        self.sonarr.episodes = []
        ann, ben = self.ask(self.ann, "all"), self.ask(self.ben, "all")
        self.assertTrue(self.approve(ann)["ok"])
        waits = []
        with mock.patch("services.arr_add.time.sleep", waits.append):
            out = self.approve(ben)
        self.assertEqual((True, "approved"), (out["ok"], out["status"]), out["detail"])
        self.assertLess(sum(waits), 10, "the admin's tap waited for episodes that don't exist")
        self.assertEqual(2, self.db.query(mdb.DownloadRequest).count(), "Ben isn't told of the first episode")

    def test_each_persons_pick_downloads(self):
        ann, ben = self.ask(self.ann, "none", [(1, 1), (1, 2)]), self.ask(self.ben, "none", [(2, 1), (1, 2)])
        self.approve(ann)
        self.assertEqual([11, 12], self.sonarr.searched)
        self.assertTrue(self.approve(ben)["ok"])
        self.assertEqual([11, 12, 21], self.sonarr.monitored())
        self.assertEqual([11, 12, 21], self.sonarr.searched)     # 12 was asked for already
        self.assertEqual(1, len(self.said(self.ben)))
        # Sonarr doesn't look on its own for picked episodes (Pick Episodes
        # leaves the show unmonitored): asked for again later, 12 is searched again.
        getattr(sonarr_module, "_searched", {}).clear()
        self.approve(self.ask(self.ben, "none", [(1, 2)]))
        self.assertEqual([11, 12, 21, 12], self.sonarr.searched)

    def test_the_named_choices(self):
        for choice, more in (("lastSeason", [31, 32]), ("all", [21, 22, 31, 32]), ("firstSeason", []), ("pilot", [])):
            with self.subTest(choice):
                self.sonarr.__init__()
                self.approve(self.ask(self.ann, "firstSeason"))
                self.approve(self.ask(self.ben, choice))
                self.assertEqual([11, 12] + more, self.sonarr.monitored())
                self.assertEqual([11, 12] + more, self.sonarr.searched)
                # New seasons only for who asked for the whole show
                self.assertEqual("all" if choice == "all" else "none", self.sonarr.series["monitorNewItems"])

    def test_after_the_first_one_is_downloaded(self):
        ann, ben = self.ask(self.ann, "firstSeason"), self.ask(self.ben, "none", [(1, 1), (3, 1)])
        self.approve(ann)
        self.db.add(mdb.Series(tmdb_id=1399, title="Show", source="sonarr"))
        self.db.commit()
        for e in self.sonarr.episodes:
            if e["seasonNumber"] == 1:
                e.update(hasFile=True, episodeFileId=e["id"], monitored=False)
        self.sonarr.searched.clear()
        self.assertTrue(self.approve(ben)["ok"])
        self.assertEqual([31], self.sonarr.searched)      # not the one that is there
        self.assertEqual([31], self.sonarr.monitored())

    def test_sonarr_still_setting_the_show_up_is_waited_for(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        self.sonarr.setting_up = 2
        self.approve(self.ask(self.ben, "lastSeason"))
        self.assertEqual(0, self.sonarr.setting_up)
        self.assertEqual([11, 12, 31, 32], self.sonarr.monitored())

    def test_a_refusal_keeps_the_request_for_another_try(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        row = self.ask(self.ben, "lastSeason")
        self.sonarr.refuse = True
        self.assertFalse(self.approve(row)["ok"])
        self.assertEqual("failed", row.status)
        self.assertEqual([], self.said(self.ben))
        self.sonarr.refuse = False
        self.assertTrue(self.approve(row)["ok"])
        self.assertEqual([11, 12, 31, 32], self.sonarr.monitored())

    def test_a_show_added_in_sonarr_directly_stays_the_admins(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        self.db.query(mdb.DownloadRequest).delete()
        self.db.commit()
        self.approve(self.ask(self.ben, "lastSeason"))
        self.assertEqual([11, 12, 31, 32], self.sonarr.monitored())
        self.assertEqual(0, self.db.query(mdb.DownloadRequest).count())
        self.assertEqual(1, self.db.query(mdb.DownloadHistory).filter_by(user_id=self.ben.id).count())

    def test_a_show_known_by_its_tvdb_id_only(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        self.approve(self.ask(self.ben, "none", [(2, 2)], tmdb_ids=[], tvdb_ids=[77]))
        self.assertEqual([11, 12, 22], self.sonarr.monitored())

    def have(self, *ids, path="/tv/Show/{}.mkv"):
        for e in self.sonarr.episodes:
            if e["id"] in ids:
                e.update(hasFile=True, episodeFileId=e["id"])
                self.sonarr.paths[e["id"]] = path.format(e["id"])

    def askers(self):
        return sorted(uid for (uid,) in self.db.query(mdb.DownloadRequest.user_id))

    def test_a_show_paused_in_sonarr(self):
        # Its episodes are ticked, but Sonarr looks for none of them. A search
        # by episode does (ReleaseSearchService.EpisodeSearch, monitoredOnly false).
        self.approve(self.ask(self.ann, "firstSeason"))
        self.sonarr.series["monitored"] = False
        self.have(11)
        self.sonarr.searched.clear()
        self.assertTrue(self.approve(self.ask(self.ben, "firstSeason"))["ok"])
        self.assertEqual([12], self.sonarr.searched)
        self.approve(self.ask(self.ann, "none", [(2, 1)]))
        self.assertEqual([12, 21], self.sonarr.searched)
        self.assertFalse(self.sonarr.series["monitored"])     # what the admin paused stays paused
        self.assertTrue(all(NOW in m for m in self.said(self.ben)))

    def test_already_in_the_library_only_when_every_episode_asked_for_is(self):
        self.approve(self.ask(self.ann, "all"))
        self.db.add(mdb.Series(tmdb_id=1399, title="Show", source="sonarr"))    # known since its first episode
        self.db.commit()
        for ids, choice, says in (((), "firstSeason", NOW), ((11,), "firstSeason", NOW), ((11,), "pilot", THERE),
                                  ((11, 12), "firstSeason", THERE), ((11, 12), "all", NOW)):
            with self.subTest(downloaded=ids, choice=choice):
                self.db.query(mdb.Notification).delete()
                self.db.query(mdb.DownloadRequest).filter_by(user_id=self.ben.id).delete()
                self.have(*ids)
                self.approve(self.ask(self.ben, choice))
                self.assertIn(says, self.said(self.ben)[0])
                # Promised a message: then they are one of those who get it
                self.assertEqual(says == NOW, self.ben.id in self.askers())
        self.assertEqual([11, 12, 21, 22, 31, 32], self.sonarr.searched)     # by the add itself, once each

    def test_a_stream_beside_the_show_is_no_download(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        self.have(21, 22, path="/vod/Show/{}.strm")
        self.approve(self.ask(self.ben, "none", [(2, 1)]))
        self.assertEqual([11, 12, 21], self.sonarr.searched)
        self.assertIn(NOW, self.said(self.ben)[0])

    def test_whichever_is_approved_first(self):
        first, last = self.ask(self.ann, "firstSeason"), self.ask(self.ben, "lastSeason")
        self.approve(last)
        self.assertEqual([31, 32], self.sonarr.monitored())
        self.approve(first)
        self.assertEqual([11, 12, 31, 32], self.sonarr.monitored())
        self.assertEqual([31, 32, 11, 12], self.sonarr.searched)

    def test_everyone_is_answered_in_the_same_second(self):
        rows = [self.ask(self.ann, "firstSeason").id, self.ask(self.ben, "lastSeason").id]
        again, failed, admin = [], [], self.admin.id
        go = threading.Barrier(6)

        def press(rid):      # two admins and a double tap, each with a session of their own
            db = sessionmaker(bind=self.db.get_bind())()
            try:
                go.wait()
                approvals.approve(db, rid, db.get(mdb.TentacleUser, admin))
            except approvals.NotPending:
                again.append(rid)
            except Exception as e:
                failed.append(repr(e))
            finally:
                db.close()

        threads = [threading.Thread(target=press, args=(rid,)) for rid in rows * 3]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], failed)
        self.assertEqual(4, len(again))
        self.assertEqual([11, 12, 31, 32], self.sonarr.monitored())
        self.assertEqual([11, 12, 31, 32], sorted(self.sonarr.searched))      # each once
        self.db.expire_all()
        self.assertEqual([1, 1], [len(self.said(p)) for p in (self.ann, self.ben)])

    def test_a_message_is_promised_only_to_who_gets_one(self):
        # Added in Sonarr by the admin: nobody in Tentacle is a requester, so
        # "ready to watch" goes to nobody.
        self.sonarr.post("http://s/api/v3/series", json={"monitored": True, "monitorNewItems": "all",
                                                         "addOptions": {"monitor": "firstSeason"}})
        self.approve(self.ask(self.ben, "firstSeason"))     # nothing new
        self.have(11)
        self.db.add(mdb.Series(tmdb_id=1399, title="Show", source="sonarr"))
        self.db.commit()
        self.approve(self.ask(self.ben, "firstSeason"))     # in the library, one of two still missing
        self.approve(self.ask(self.ben, "lastSeason"))      # something new
        self.assertEqual([], self.askers())
        self.assertEqual(["Lucas said yes. It's downloading now; it'll be in the library when it's ready."] * 3,
                         self.said(self.ben))

    def test_a_film_added_in_radarr_itself_promises_no_message(self):
        with mock.patch.object(media_requests, "_connection", return_value=("http://r", "k")), \
                mock.patch.object(media_requests, "_radarr_root", return_value=("/films", "default")), \
                mock.patch.object(media_requests.arr_add, "add_movie_to_radarr",
                                  return_value=(media_requests.EXISTS, None)):
            for asked, promise in ((False, "it'll be in the library"), (True, "you'll get a message")):
                if asked:
                    media_requests.record_download_request(self.db, 9, "movie", self.ann.id)
                approvals.hold(self.db, self.ben, "movie", {"tmdb_ids": [9]}, tmdb_ids=[9])
                self.approve(self.db.query(mdb.MediaRequest).order_by(mdb.MediaRequest.id.desc()).first())
                self.assertIn(promise, self.said(self.ben)[-1])

    def test_control_the_same_wish_twice(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        self.assertTrue(self.approve(self.ask(self.ben, "firstSeason"))["ok"])
        self.assertEqual([11, 12], self.sonarr.searched)

    def test_control_adding_without_an_approval_leaves_an_existing_show_alone(self):
        self.approve(self.ask(self.ann, "firstSeason"))
        out = media_requests.request_series(self.db, tmdb_ids=[1399], user_id=self.ben.id, via="test")
        self.assertEqual((0, 1), (out.report.added, out.report.already_exists))
        self.assertEqual([11, 12], self.sonarr.monitored())


if __name__ == "__main__":
    unittest.main()
