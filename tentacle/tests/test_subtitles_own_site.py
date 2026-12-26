"""Subtitles a title's file lacks come from OpenSubtitles.com, asked by
Tentacle itself: no Jellyfin subtitle plugin needed (26 Dec 2026).

Run from the tentacle/ directory:  python tests/hermetic.py tests.test_subtitles_own_site

- The site is asked by the title's ids: a film by its IMDb id ("tt" and
  leading zeros dropped), an episode by its show's id with season and
  episode; machine-translated subtitles are left out.
- A download that the day's allowance refuses rests the site until its
  reset time; meanwhile Jellyfin's plugin (where the install has one) is
  used, and an install without an app key keeps using it as before.
- Only what someone watches is fetched: their languages, with subtitles on;
  never the season ahead, a new download, or a person with subtitles off.
"""
import asyncio
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir

SRT = b"1\n00:00:01,000 --> 00:00:02,500\nHello there\n\n"


def _db(test):
    import models.database as mdb
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    mdb.set_setting(db, "jellyfin_url", "http://jf")
    mdb.set_setting(db, "jellyfin_api_key", "k")
    return db


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Resp:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code, self._body, self.content = status, body, content

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _with_key(test, key="test-app-key"):
    from services import opensubtitles as O
    p = mock.patch.object(O, "APP_KEY", key)
    p.start()
    test.addCleanup(p.stop)
    O._resting_until = 0.0
    O.forget_login()
    test.addCleanup(setattr, O, "_resting_until", 0.0)
    return O


FILM = {"Id": "a" * 32, "Type": "Movie", "Name": "Night of the Living Dead", "ProductionYear": 1968,
        "ProviderIds": {"Imdb": "tt0063350", "Tmdb": "10331"}}
EPISODE = {"Id": "b" * 32, "Type": "Episode", "Name": "Pilot", "SeriesId": "c" * 32,
           "ParentIndexNumber": 1, "IndexNumber": 2, "ProviderIds": {}}
SHOW = {"Id": "c" * 32, "Type": "Series", "ProviderIds": {"Imdb": "tt0012345"}}

SEARCH = {"data": [
    {"attributes": {"download_count": 900, "hearing_impaired": False, "files": [{"file_id": 111}]}},
    {"attributes": {"download_count": 9000, "machine_translated": True, "files": [{"file_id": 222}]}},
    {"attributes": {"download_count": 50, "hearing_impaired": True, "files": [{"file_id": 333}]}},
]}


class AskedByIds(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)
        self.O = _with_key(self)

    def test_a_film_by_its_imdb_id_and_no_machine_translations(self):
        with mock.patch("requests.get", return_value=_Resp(body=SEARCH)) as get:
            got = self.O.search(self.db, FILM, "eng")
        params = get.call_args.kwargs["params"]
        self.assertEqual(params, {"imdb_id": "63350", "languages": "en"})
        self.assertEqual(list(params), sorted(params), "the site wants its parameters sorted")
        self.assertEqual(get.call_args.kwargs["headers"]["Api-Key"], "test-app-key")
        self.assertTrue(get.call_args.kwargs["headers"]["User-Agent"].startswith("Tentacle v"))
        self.assertEqual([r["Id"] for r in got], ["os:111", "os:333"])
        self.assertEqual(got[1]["HearingImpaired"], True)

    def test_an_episode_by_its_shows_id_season_and_episode(self):
        with mock.patch("requests.get", return_value=_Resp(body={"data": []})) as get:
            self.O.search(self.db, EPISODE, "fre", SHOW)
        self.assertEqual(get.call_args.kwargs["params"],
                         {"episode_number": "2", "languages": "fr", "parent_imdb_id": "12345", "season_number": "1"})

    def test_an_episode_with_no_ids_is_not_asked_for_by_name(self):
        with mock.patch("requests.get") as get:
            self.assertEqual(self.O.search(self.db, EPISODE, "eng", {"ProviderIds": {}}), [])
        get.assert_not_called()

    def test_site_codes(self):
        self.assertEqual(self.O.site_code("eng"), "en")
        self.assertEqual(self.O.site_code("por"), "pt-pt")
        self.assertEqual(self.O.site_code("chi"), "zh-cn")


class DayAllowance(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)
        self.O = _with_key(self)

    def test_a_download_gives_the_file_behind_the_link(self):
        with mock.patch("requests.post", return_value=_Resp(body={"link": "https://dl/x.srt", "remaining": 4})) as post, \
                mock.patch("requests.get", return_value=_Resp(content=SRT)):
            self.assertEqual(self.O.download(self.db, "os:111"), SRT)
        self.assertEqual(post.call_args.kwargs["json"], {"file_id": 111})
        self.assertNotIn("Authorization", post.call_args.kwargs["headers"])     # no account: the app key's allowance
        self.assertTrue(self.O.available())

    def test_used_up_rests_the_site_until_its_reset(self):
        body = {"message": "You have downloaded your allowed 5 subtitles", "remaining": 0,
                "reset_time_utc": "2099-01-01T00:00:00.000Z"}
        with mock.patch("requests.post", return_value=_Resp(406, body)):
            with self.assertRaises(self.O.Unavailable):
                self.O.download(self.db, "os:111")
        self.assertFalse(self.O.available())
        with mock.patch("requests.post") as post:
            with self.assertRaises(self.O.Unavailable):
                self.O.download(self.db, "os:111")
        post.assert_not_called()

    def test_an_account_signs_in_once_and_downloads_on_its_allowance(self):
        from models.database import set_setting
        set_setting(self.db, "opensubtitles_username", "someone")
        set_setting(self.db, "opensubtitles_password", "pw")
        posts = [_Resp(body={"token": "T", "base_url": "vip-api.opensubtitles.com"}),
                 _Resp(body={"link": "https://dl/x.srt", "remaining": 9}),
                 _Resp(body={"link": "https://dl/y.srt", "remaining": 8})]
        with mock.patch("requests.post", side_effect=posts) as post, \
                mock.patch("requests.get", return_value=_Resp(content=SRT)):
            self.O.download(self.db, "os:1")
            self.O.download(self.db, "os:2")
        self.assertEqual(post.call_count, 3, "signed in once")
        self.assertTrue(post.call_args.args[0].startswith("https://vip-api.opensubtitles.com/"))
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer T")


class JellyfinsPluginStillWorks(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)
        self.root = Path(temp_dir(self))
        self.film = self.root / "Film (1968).mkv"
        self.film.write_bytes(b"\0")
        os.environ["DATA_DIR"] = temp_dir(self)
        self.addCleanup(os.environ.pop, "DATA_DIR", None)

    def test_without_an_app_key_jellyfins_plugin_is_asked_as_before(self):
        from services import opensubtitles as O
        from services import subtitle_fetch as F
        with mock.patch.object(O, "APP_KEY", ""), \
                mock.patch.object(F, "_jellyfin_search", return_value=[{"Id": "jf1", "Format": "srt",
                                                                        "ProviderName": "Open Subtitles"}]) as jf, \
                mock.patch.object(F, "_download", return_value=SRT), mock.patch("services.sync.chown_path"):
            got = _run(F.fetch(self.db, FILM, self.film, "eng"))
        jf.assert_called_once()
        self.assertEqual(got, "English from Open Subtitles")
        self.assertTrue((self.root / "Film (1968).en.srt").exists())

    def test_the_day_used_up_falls_back_to_jellyfins_plugin(self):
        from services import subtitle_fetch as F
        O = _with_key(self)

        def download(db, ref):
            if ref.startswith("os:"):
                O._rest_until("2099-01-01T00:00:00Z")
                raise O.Unavailable("today's downloads are used up")
            return SRT
        with mock.patch.object(O, "search", return_value=[{"Id": "os:1", "Format": "srt", "ProviderName": O.NAME}]), \
                mock.patch.object(F, "_jellyfin_search", return_value=[{"Id": "jf1", "Format": "srt",
                                                                        "ProviderName": "Open Subtitles"}]), \
                mock.patch.object(F, "_download", side_effect=download), mock.patch("services.sync.chown_path"):
            got = _run(F.fetch(self.db, FILM, self.film, "eng"))
        self.assertEqual(got, "English from Open Subtitles")
        self.assertTrue(F.resting())

    def test_its_own_site_says_where_the_subtitle_came_from(self):
        from services import subtitle_fetch as F
        O = _with_key(self)
        with mock.patch.object(O, "search", return_value=[{"Id": "os:1", "Format": "srt", "ProviderName": O.NAME}]), \
                mock.patch.object(F, "_jellyfin_search") as jf, \
                mock.patch.object(O, "download", return_value=SRT), mock.patch("services.sync.chown_path"):
            got = _run(F.fetch(self.db, FILM, self.film, "eng"))
        jf.assert_not_called()
        self.assertEqual(got, "English from OpenSubtitles.com")


class OnlyWhatSomeoneWatches(unittest.TestCase):
    def setUp(self):
        from services import subtitles as S
        self.S = S
        self.db = _db(self)
        self.root = Path(temp_dir(self))
        self.film = self.root / "Film (1968).mkv"
        self.film.write_bytes(b"\0")
        os.environ["DATA_DIR"] = temp_dir(self)
        self.addCleanup(os.environ.pop, "DATA_DIR", None)

    def _user(self, mode, langs="eng"):
        from models.database import TentacleUser
        u = TentacleUser(jellyfin_user_id=mode.ljust(32, "0")[:32], display_name=mode, subtitle_languages=langs,
                         subtitle_mode=mode)
        self.db.add(u)
        self.db.commit()
        return u

    def test_who_wants_what(self):
        english_sound = dict(FILM, MediaStreams=[{"Type": "Audio", "Language": "eng", "IsDefault": True}])
        french_sound = dict(FILM, MediaStreams=[{"Type": "Audio", "Language": "fre"}])
        self.assertEqual(self.S.wanted_languages(self.db, self._user("off"), FILM), [])
        self.assertEqual(self.S.wanted_languages(self.db, self._user("always", "eng,spa"), english_sound), ["eng", "spa"])
        foreign = self._user("foreign")
        self.assertEqual(self.S.wanted_languages(self.db, foreign, english_sound), [])
        self.assertEqual(self.S.wanted_languages(self.db, foreign, french_sound), ["eng"])
        self.assertEqual(self.S.wanted_languages(self.db, None, FILM), [])

    def _do(self, job):
        item = dict(FILM, Path=str(self.film), MediaSources=[{"Path": str(self.film)}])
        fetch = mock.AsyncMock(return_value=None)

        async def probe(source, background):
            return [], {"duration": "60"}

        async def extract(source, background, picks, work, raw, item_id=""):
            if raw is not None:
                raw.write_bytes(b"\0" * 10)
            return {}
        with mock.patch.object(self.S, "jellyfin_items", return_value=[item]), \
                mock.patch.object(self.S, "probe", probe), mock.patch.object(self.S, "extract", extract), \
                mock.patch("services.subtitle_sync.save_speech"), \
                mock.patch("services.subtitle_fetch.fetch", fetch), mock.patch.object(self.S, "tell_jellyfin"):
            _run(self.S._do(self.db, job))
        return [c.args[3] for c in fetch.call_args_list]

    def test_a_title_nobody_watches_is_read_but_nothing_is_fetched(self):
        self._user("always", "eng,fre")
        job = self.S.queue(self.db, FILM["Id"], self.S.SEASON)
        self.assertEqual(self._do(job), [], "the season ahead / a new download spent the site's allowance")

    def test_the_watchers_languages_are_fetched_once(self):
        self._user("always", "eng,fre")
        job = self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["eng"])
        self.assertEqual(self._do(job), ["eng"])
        job.state = "done"
        self.db.commit()
        again = self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["eng"])
        self.assertEqual(again.state, "done", "asked the site again on every play")
        more = self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["fre"])
        self.assertEqual(more.state, "queued")
        self.assertEqual(self._do(more), ["fre"])

    def test_a_language_the_file_has_is_not_fetched_nor_queued_again(self):
        self._user("always")
        (self.root / "Film (1968).en.srt").write_bytes(SRT)     # Bazarr's, or one read out of the file
        job = self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["eng"])
        self.assertEqual(self._do(job), [])
        job.state = "done"
        self.db.commit()
        self.assertEqual(self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["eng"]).state, "done")

    def test_a_language_not_asked_for_because_the_day_was_used_up_is_asked_next_time(self):
        from services import opensubtitles as O
        _with_key(self)
        self._user("always")
        job = self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["eng"])
        O._resting_until = time.time() + 3600
        self.assertEqual(self._do(job), ["eng"])
        self.assertFalse(job.fetched)
        job.state = "done"
        self.db.commit()
        self.assertEqual(self.S.queue(self.db, FILM["Id"], self.S.WATCHING, wanted=["eng"]).state, "queued")

    def test_playing_queues_only_the_played_title_with_their_languages(self):
        u = self._user("always", "eng")
        ep = dict(EPISODE, SeasonId="s", MediaStreams=[])
        nxt = dict(EPISODE, Id="d" * 32, IndexNumber=3)
        with mock.patch.object(self.S, "jellyfin_items", return_value=[ep]), \
                mock.patch("requests.get", return_value=_Resp(body={"Items": [ep, nxt]})), \
                mock.patch("services.segments.on_play"):
            self.S.on_play(self.db, ep["Id"], u)
        from models.database import SubtitleJob
        jobs = {j.jellyfin_item_id: j.wanted for j in self.db.query(SubtitleJob).all()}
        self.assertEqual(jobs, {"b" * 32: "eng", "d" * 32: None})


class AdminSettings(unittest.TestCase):
    def test_the_account_password_is_a_secret(self):
        from routers.settings import PASSWORD_KEYS, SENSITIVE_KEYS
        self.assertIn("opensubtitles_password", SENSITIVE_KEYS)
        self.assertIn("opensubtitles_password", PASSWORD_KEYS)

    def test_the_settings_page_has_it_under_server(self):
        html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()
        services = html[html.index('id="section-services"'):html.index('id="section-schedule"')]
        self.assertIn('id="opensubtitles_username"', services)
        self.assertIn('id="opensubtitles_password"', services)
        self.assertIn("Subtitles provided by OpenSubtitles.com", html)


if __name__ == "__main__":
    unittest.main()
