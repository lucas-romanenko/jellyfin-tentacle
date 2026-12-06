"""Subtitles got ready ahead of time (#983), on a household that already used
Jellyfin's own subtitle settings, records Live TV, and has kids.

Run from the tentacle/ directory:  python -m unittest tests.test_subtitles_household

- A person's subtitle language and mode already set in Jellyfin aren't
  replaced by Tentacle's built-in starting point (English, off) when an admin
  saves the household's skip choices, or when the person changes only a skip
  button.
- A Live TV recording that is still being written isn't read for subtitles
  (offline.check already refuses it as STILL_RECORDING); neither is a live
  channel.
- A person asks about, or spends the subtitle site's quota on, only titles
  they can see.
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir


def _db(test):
    import models.database as mdb
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    mdb.set_setting(db, "jellyfin_url", "http://jf")
    mdb.set_setting(db, "jellyfin_api_key", "k")
    return db


def _user(db, name, kids=None, **prefs):
    from models.database import TentacleUser
    u = TentacleUser(jellyfin_user_id=name.lower().ljust(32, "0")[:32], display_name=name, kids_level=kids, **prefs)
    db.add(u)
    db.commit()
    return u


class _R:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class TheirJellyfinChoiceStays(unittest.TestCase):
    """Before this release people set subtitles in Jellyfin itself. On the
    upgrade nobody has a Tentacle choice, so for_person() gives the built-in
    English/off, and sync_to_jellyfin() writes that over what they had."""

    THEIRS = {"SubtitleLanguagePreference": "lit", "SubtitleMode": "Default", "AudioLanguagePreference": ""}

    def setUp(self):
        from services import watch_prefs
        self.W = watch_prefs
        self.db = _db(self)
        self.posted = []

    def _jellyfin(self):
        def get(url, **k):
            return _R({"Configuration": dict(self.THEIRS)})

        def post(url, json=None, **k):
            self.posted.append(json)
            return _R({})
        return mock.patch("requests.get", get), mock.patch("requests.post", post)

    def _kept(self):
        for conf in self.posted:
            self.assertEqual(("lit", "Default"), (conf.get("SubtitleLanguagePreference"), conf.get("SubtitleMode")),
                             "their Jellyfin subtitle language/mode was replaced by Tentacle's built-in English/off")

    def test_an_admin_saving_the_household_skip_choice_keeps_everyones_subtitles(self):
        _user(self.db, "Grandma")
        g, p = self._jellyfin()
        with g, p:
            self.W.save_defaults(self.db, {"skip_intro": "auto"})
            self.W.sync_everyone(self.db)
        self._kept()

    def test_changing_only_a_skip_button_keeps_their_subtitles(self):
        me = _user(self.db, "Dad")
        g, p = self._jellyfin()
        with g, p:
            self.W.save_person(self.db, me, {"skip_credits": "off"})
            self.W.sync_to_jellyfin(self.db, me)
        self._kept()


class NotARecordingStillBeingWritten(unittest.TestCase):
    # As Jellyfin 10.11 lists a recording being written, even to
    # IncludeItemTypes=Movie,Episode (seen on a live install).
    REC = {"Id": "r" * 32, "Type": "Recording", "Name": "Game: A - B", "Status": "InProgress",
           "Path": "/media/recordings/Game A - B/Game A - B 2026_01_01_19_00_00.ts",
           "MediaSources": [{"Path": "/media/recordings/Game A - B/Game A - B 2026_01_01_19_00_00.ts"}]}
    CHANNEL = {"Id": "c" * 32, "Type": "TvChannel", "Name": "Sport 1", "MediaSources": [{"Path": "http://t/live/1"}]}

    def setUp(self):
        from services import subtitles
        self.S = subtitles
        self.db = _db(self)
        self.addCleanup(setattr, subtitles, "_wake", subtitles._wake)

    def _get(self, items):
        def get(url, params=None, **k):
            if "Configuration/livetv" in url:
                return _R({"RecordingPath": "/media/recordings", "MovieRecordingPath": "", "SeriesRecordingPath": ""})
            if url.endswith("/LiveTv/Recordings") or "/LiveTv/Timers" in url:
                return _R({"Items": []})
            ids = (params or {}).get("Ids")
            if ids:
                return _R({"Items": [i for i in items if i["Id"] in ids.split(",")]})
            return _R({"Items": items})
        return mock.patch("requests.get", get)

    def _jobs(self):
        from models.database import SubtitleJob
        return [j.jellyfin_item_id for j in self.db.query(SubtitleJob).all()]

    def test_a_new_recording_is_not_queued_while_it_records(self):
        from models.database import set_setting
        set_setting(self.db, self.S.ADDED_KEY, (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
        item = dict(self.REC, DateCreated=datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.0000000Z"))
        with self._get([item]):
            self.S.queue_added(self.db)
        self.assertEqual([], self._jobs(),
                         "a recording still being written was queued for a whole-file read (its subtitles would be "
                         "those of the part written so far, and the job is then 'done' for good)")

    def test_watching_a_recording_while_it_records_does_not_queue_it(self):
        with self._get([self.REC]):
            self.S.on_play(self.db, self.REC["Id"])
        self.assertEqual([], self._jobs())

    def test_a_live_channel_is_not_queued(self):
        with self._get([self.CHANNEL]):
            self.S.on_play(self.db, self.CHANNEL["Id"])
        self.assertEqual([], self._jobs(), "a live channel was queued (it has no file: 3 failed attempts)")


class OnlyTitlesTheyCanSee(unittest.TestCase):
    """Every /api/subtitles/* route takes any signed-in person and any item
    id. Jellyfin, asked as this kid, doesn't know the title."""

    def setUp(self):
        from routers import subtitles as R
        from services import subtitles as S
        self.R, self.S = R, S
        self.db = _db(self)
        self.kid = _user(self.db, "Kid", kids=1)
        self.item = "f" * 32

    def _nothing_for_them(self):
        return mock.patch("requests.get", lambda url, **k: _R({"Items": [], "TotalRecordCount": 0}))

    def test_get_another_spends_no_quota_on_a_title_they_cannot_see(self):
        spent = mock.AsyncMock(return_value="done")
        with self._nothing_for_them(), mock.patch.object(self.S, "get_another", spent):
            try:
                asyncio.run(self.R.another(self.item, self.R._Another(language="eng"), self.db, self.kid))
            except Exception:
                pass
        self.assertFalse(spent.await_count, "a subtitle download was spent on a title the kid can't see")

    def test_asking_for_its_tracks_does_not_put_it_first_in_line(self):
        from models.database import SubtitleJob
        with self._nothing_for_them():
            try:
                asyncio.run(self.R.embedded_tracks(self.item, 0, self.db, self.kid))
            except Exception:
                pass
        self.assertEqual(0, self.db.query(SubtitleJob).count(),
                         "a title the kid can't see was put first in the subtitle line")


class AroundTheirChoice(unittest.TestCase):
    """What the fix for the above keeps working (#1004)."""

    def setUp(self):
        from services import watch_prefs
        self.W = watch_prefs
        self.db = _db(self)
        self.posted = []

    def _jellyfin(self, conf):
        def post(url, json=None, **k):
            self.posted.append(json)
            return _R({})
        return (mock.patch("requests.get", lambda url, **k: _R({"Configuration": dict(conf)})),
                mock.patch("requests.post", post))

    def test_their_jellyfin_language_becomes_theirs_here_and_is_read_out_of_files(self):
        gran = _user(self.db, "Grandma")
        g, p = self._jellyfin({"SubtitleLanguagePreference": "lit", "SubtitleMode": "Always"})
        with g, p:
            self.W.sync_to_jellyfin(self.db, gran)
        prefs = self.W.for_person(self.db, gran)
        self.assertEqual((["lit"], "always", True), (prefs["subtitle_languages"], prefs["subtitle_mode"],
                                                     prefs["own"]["subtitle_languages"]))
        self.assertIn("lit", self.W.household_languages(self.db))
        self.assertEqual([], self.posted)       # nothing to change in Jellyfin

    def test_what_tentacle_itself_wrote_before_is_not_taken_as_their_choice(self):
        dad = _user(self.db, "Dad")
        g, p = self._jellyfin({"SubtitleLanguagePreference": "eng", "SubtitleMode": "None"})
        with g, p:
            self.W.sync_to_jellyfin(self.db, dad)
        self.assertFalse(any(self.W.for_person(self.db, dad)["own"].values()))

    def test_a_household_language_the_admin_picks_reaches_those_who_follow_it(self):
        _user(self.db, "Grandma")
        g, p = self._jellyfin({"SubtitleLanguagePreference": "lit", "SubtitleMode": "Default"})
        with g, p:
            self.W.save_defaults(self.db, {"subtitle_languages": ["fre"]})
            self.W.sync_everyone(self.db)
        self.assertEqual([("fre", "Default")], [(c["SubtitleLanguagePreference"], c["SubtitleMode"]) for c in self.posted])

    def test_back_to_the_households_is_not_taken_back_from_jellyfin(self):
        gran = _user(self.db, "Grandma", subtitle_languages="lit")
        self.W.reset_person(self.db, gran)
        g, p = self._jellyfin({"SubtitleLanguagePreference": "lit", "SubtitleMode": "Default"})
        with g, p:
            self.W.sync_to_jellyfin(self.db, gran, reset=True)
        self.assertEqual(["eng"], self.W.for_person(self.db, gran)["subtitle_languages"])
        self.assertEqual([("eng", "OnlyForced")], [(c["SubtitleLanguagePreference"], c["SubtitleMode"]) for c in self.posted])

    def test_their_own_off_keeps_forced_tracks(self):
        me = _user(self.db, "Dad", subtitle_mode="off")
        g, p = self._jellyfin({"SubtitleLanguagePreference": "", "SubtitleMode": "Always"})
        with g, p:
            self.W.sync_to_jellyfin(self.db, me)
        self.assertEqual("OnlyForced", self.posted[0]["SubtitleMode"])


class ARecordingOnceItHasFinished(NotARecordingStillBeingWritten):
    def test_a_recording_is_read_once_it_has_finished(self):
        from models.database import set_setting
        set_setting(self.db, self.S.ADDED_KEY, (datetime.utcnow() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
        item = dict(self.REC, DateCreated=(datetime.utcnow() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z"))
        with self._get([item]):
            self.S.queue_added(self.db)
        self.assertEqual([], self._jobs())
        done = dict(item, Status="Completed")
        with self._get([done]):
            self.S.queue_added(self.db)
        self.assertEqual([self.REC["Id"]], self._jobs())


class TitlesTheyCanSee(unittest.TestCase):
    def setUp(self):
        from routers import subtitles as R
        from services import subtitles as S
        self.R, self.S = R, S
        self.addCleanup(S._seen.clear)
        S._seen.clear()
        self.db = _db(self)
        self.me = _user(self.db, "Dad")
        self.item = "e" * 32

    def test_their_own_title_is_answered_and_jellyfin_is_asked_once(self):
        asked = []

        def get(url, params=None, **k):
            asked.append(params)
            return _R({"Items": [{"Id": self.item}]})
        with mock.patch("requests.get", get):
            for _ in range(3):
                out = asyncio.run(self.R.status(self.item, self.db, self.me))
        self.assertEqual("none", out["state"])
        self.assertEqual(1, len(asked))
        self.assertEqual(self.me.jellyfin_user_id, asked[0]["userId"])

    def test_a_title_they_cannot_see_is_404(self):
        from fastapi import HTTPException
        with mock.patch("requests.get", lambda url, **k: _R({"Items": []})):
            with self.assertRaises(HTTPException) as e:
                asyncio.run(self.R.status(self.item, self.db, self.me))
        self.assertEqual(404, e.exception.status_code)


if __name__ == "__main__":
    unittest.main()
