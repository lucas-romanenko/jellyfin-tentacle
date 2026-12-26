"""The player's subtitle menu lists only the person's languages, and nothing
outside them is read (26 Dec 2026; replaces #1017's uncut menu).

Run from the tentacle/ directory:  python -m unittest tests.test_subtitle_menu_only_theirs

Seen on the maintainer's install: nobody had chosen subtitle languages, so
`menu_languages` was [] and the plugin passed every track through (dozens of
languages). Tentacle reads only the household's languages, so picking any
other one left the player on "fetching" while Jellyfin read the whole provider
stream itself (a film on 25 Dec: 9 minutes).

- `subtitle_languages` is the person's languages (their own, else the
  household's, else the built-in English); `menu_languages` is the same once
  someone chose, [] while nobody did (older plugins then keep the uncut menu).
- A streamed title with none of them lists no subtitles (no foreign
  fallback); a file on disk keeps its tracks then (#1017).
- While nobody chose (only the built-in English, `menu_chosen` false), a
  file on disk with a short list (a few languages) keeps it (#1017).
- A streamed title with none of their languages lists none, untagged ones
  too (Tentacle never reads them), also while nobody chose.
- Older plugins get `menu_languages` [] while nobody chose (they read [] as
  "uncut", #1017); this plugin reads `menu_chosen` and cuts to
  `subtitle_languages`.
- A title Tentacle read answers Jellyfin at once, also after the household
  added a language (read again in the background, behind what people watch).
- A language added after a title was read is read when someone asks.
"""
import re
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "tentacle-plugin" / "Services"
LINE_COMMENT = re.compile(r"[/]{2}[^\n]*")


def _db(test):
    import models.database as mdb
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _user(db, name, kids=None, **prefs):
    from models.database import TentacleUser
    u = TentacleUser(jellyfin_user_id=name.lower() * 4, display_name=name, kids_level=kids, **prefs)
    db.add(u)
    db.commit()
    return u


def _code(path: Path) -> str:
    return LINE_COMMENT.sub("", path.read_text(encoding="utf-8"))


class MenuLanguages(unittest.TestCase):
    def setUp(self):
        from services import watch_prefs
        self.W = watch_prefs
        self.db = _db(self)

    def test_nobody_chose_the_menu_is_cut_to_the_starting_point(self):
        for who in (_user(self.db, "Admin"), _user(self.db, "Mia", kids="kids")):
            p = self.W.for_person(self.db, who)
            self.assertEqual(p["subtitle_languages"], ["eng"], who.display_name)
            self.assertFalse(p["menu_chosen"], who.display_name)
            self.assertEqual(p["menu_languages"], [], "older plugins: [] = uncut while nobody chose (#1017)")

    def test_their_own_choice_cuts_it(self):
        me = _user(self.db, "Roman", subtitle_languages="eng,lit")
        self.assertEqual(self.W.for_person(self.db, me)["menu_languages"], ["eng", "lit"])
        self.assertTrue(self.W.for_person(self.db, me)["menu_chosen"])

    def test_the_households_choice_for_those_who_never_chose(self):
        grown, kid = _user(self.db, "Roman"), _user(self.db, "Mia", kids="kids")
        self.W.save_defaults(self.db, {"subtitle_languages": ["fre"]})
        self.assertEqual(self.W.for_person(self.db, grown)["menu_languages"], ["fre"])
        self.assertTrue(self.W.for_person(self.db, grown)["menu_chosen"])
        self.assertEqual(self.W.for_person(self.db, kid)["subtitle_languages"], ["eng"])
        self.assertFalse(self.W.for_person(self.db, kid)["menu_chosen"])

    def test_the_menu_never_lists_a_language_the_household_does_not_read(self):
        from models.database import TentacleUser
        _user(self.db, "Roman", subtitle_languages="eng,fre")
        _user(self.db, "Mia", kids="kids")
        everyone = set(self.W.household_languages(self.db))
        for u in self.db.query(TentacleUser).all():
            p = self.W.for_person(self.db, u)
            self.assertLessEqual(set(p["menu_languages"]) | set(p["subtitle_languages"]), everyone)

    def test_the_route_sends_it(self):
        from routers import subtitles
        out = subtitles._answer(self.db, _user(self.db, "Roman", subtitle_languages="eng"))
        self.assertEqual(out["menu_languages"], ["eng"])
        self.assertTrue(out["menu_chosen"])


class EmbeddedRoute(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)

    def _call(self, job_languages, household, have=(2, 3), state="done", want=""):
        import asyncio
        from unittest import mock
        from models.database import SubtitleFile, SubtitleJob
        from routers import subtitles as route
        self.db.add(SubtitleJob(jellyfin_item_id="a" * 32, state=state, languages=job_languages))
        d = temp_dir(self)
        for i in have:
            f = Path(d) / f"{i}.srt"
            f.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
            self.db.add(SubtitleFile(jellyfin_item_id="a" * 32, source="embedded", source_ref=str(i),
                                     path=str(f), language="eng"))
        self.db.commit()
        waited, queued = [], []

        async def wait_for(db, item_id, timeout):
            waited.append(item_id)
            return db.query(SubtitleJob).first()

        async def theirs(db, user, item_id):
            return item_id

        with mock.patch.object(route.subtitles, "wait_for", wait_for), \
                mock.patch.object(route.subtitles, "queue", lambda db, item_id, prio, **kw: queued.append(prio)), \
                mock.patch.object(route, "_theirs", theirs), \
                mock.patch.object(route.watch_prefs, "household_languages", lambda db: household):
            out = asyncio.run(route.embedded_tracks("a" * 32, wait=0, want=want, db=self.db, user=None))
        return out, waited, queued

    def test_a_read_title_answers_at_once(self):
        out, waited, queued = self._call("eng", ["eng"])
        self.assertEqual(out["tracks"], [2, 3])
        self.assertEqual((waited, queued), ([], []))

    def test_a_language_added_since_is_read_behind_the_answer(self):
        from routers import subtitles as route
        out, waited, queued = self._call("eng", ["eng", "fre"], want="2")
        self.assertEqual(out["tracks"], [2, 3])
        self.assertEqual(waited, [], "the picked track is here: no wait for a whole re-read")
        self.assertEqual(queued, [route.subtitles.WATCHING], "read in the background, not ahead of people waiting")

    def test_a_pick_in_a_language_added_since_is_waited_for(self):
        out, waited, queued = self._call("eng", ["eng", "fre"], want="5")
        self.assertEqual(waited, ["a" * 32], "else Jellyfin reads the whole provider stream for it")

    def test_a_failed_re_read_is_not_put_back_in_line_on_every_pick(self):
        out, waited, queued = self._call("eng", ["eng", "fre"], state="failed", want="2")
        self.assertEqual((waited, queued), ([], []))

    def test_copies_without_a_job_answer_and_never_crash(self):
        import asyncio
        from unittest import mock
        from models.database import SubtitleFile
        from routers import subtitles as route
        d = temp_dir(self)
        f = Path(d) / "2.srt"
        f.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        self.db.add(SubtitleFile(jellyfin_item_id="b" * 32, source="embedded", source_ref="2", path=str(f), language="eng"))
        self.db.commit()

        async def wait_for(db, item_id, timeout):
            return None

        async def theirs(db, user, item_id):
            return item_id
        with mock.patch.object(route.subtitles, "wait_for", wait_for), mock.patch.object(route, "_theirs", theirs), \
                mock.patch.object(route.watch_prefs, "household_languages", lambda db: ["eng"]):
            out = asyncio.run(route.embedded_tracks("b" * 32, wait=0, want="2,\u00b2", db=self.db, user=None))
        self.assertEqual(out["tracks"], [2])

    def test_want_is_in_files_numbering(self):
        src = _code(PLUGIN / "VodSubtitleExtractionPatch.cs")
        self.assertIn("AskedFor(sourceId, srts.Select(x => (x.Target!.Value.Index, x.Index)))", src,
                      "Wanted holds Jellyfin's index (files beside first); Tentacle's copies use the file's")

    def test_an_older_plugin_without_want_answers_a_read_title_at_once(self):
        from routers import subtitles as route
        out, waited, queued = self._call("eng", ["eng", "fre"])
        self.assertEqual((out["tracks"], waited, queued), ([2, 3], [], [route.subtitles.WATCHING]))

    def test_without_want_a_title_being_read_is_waited_for(self):
        out, waited, queued = self._call("eng", ["eng", "fre"], state="running")
        self.assertEqual(waited, ["a" * 32])

    def test_copies_answer_at_once_after_a_failed_re_read(self):
        out, waited, queued = self._call("eng", ["eng", "fre"], state="failed", want="2,3")
        self.assertEqual((out["tracks"], waited), ([2, 3], []))

    def test_copies_answer_at_once_while_a_re_read_runs(self):
        out, waited, queued = self._call("eng", ["eng", "fre"], state="queued", want="3")
        self.assertEqual((out["tracks"], waited, queued), ([2, 3], [], []))

    def test_a_pick_not_yet_copied_waits_while_a_re_read_runs(self):
        out, waited, queued = self._call("eng", ["eng", "fre"], state="running", want="3,5")
        self.assertEqual(waited, ["a" * 32])

    def test_a_title_never_read_is_waited_for(self):
        out, waited, queued = self._call(None, ["eng"], state="queued")
        self.assertEqual(waited, ["a" * 32])

    def test_a_title_still_reading_is_waited_for(self):
        out, waited, queued = self._call("eng", ["eng"], have=(), state="running")
        self.assertEqual(waited, ["a" * 32])


class PluginSide(unittest.TestCase):
    """The plugin has no test project: read from the source."""

    def test_no_track_in_their_languages_lists_none_on_streamed_titles_only(self):
        menu = _code(PLUGIN / "SubtitleMenuFilter.cs")
        body = menu[menu.index("public static int Filter("):menu.index("private static (string, bool, bool) KeyOf(")]
        self.assertRegex(body, r"var vod = VodNoVideoCopyFilter\.IsTentacleVodUrl\(source\.Path\);(?s:.*)if \(keep\.Count == 0 && !vod\)\s*\{\s*return 0;",
                         "a file on disk keeps its tracks when none are theirs (#1017); a streamed title lists none")
        self.assertNotRegex(body, r"if \(keep\.Count == 0\)\s*\{\s*return 0;", "no fallback to every track on streamed titles")
        self.assertNotIn("keep.AddRange", body, "untagged tracks are never read by Tentacle: not offered on streams")
        self.assertRegex(body, r"if \(keep\.Count == 0\)\s*\{\s*foreach \(var s in subs\.Where\(s => s\.IsExternal\)\)",
                         "a streamed title with none of theirs keeps the files beside it (they don't read the stream)")
        self.assertRegex(body, r"if \(!chosen && !vod && [^\n]*<= ShortList\)\s*\{\s*return 0;",
                         "nobody chose: a short list on a file on disk is left as it is (#1017)")
        prefs = _code(PLUGIN / "WatchPrefs.cs")
        self.assertIn('"menu_chosen"', prefs)
        self.assertIn("Filter(source, prefs.Languages, prefs.Chosen)", menu)

    def test_plugin_parses_menu_chosen_and_older_servers(self):
        prefs = _code(PLUGIN / "WatchPrefs.cs")
        self.assertIn('var hasChosen = root.TryGetProperty("menu_chosen", out var chosen);', prefs)
        self.assertIn('if (!hasChosen && root.TryGetProperty("menu_languages"', prefs,
                      "menu_languages only from an older server (no menu_chosen)")

    def test_jellyfin_is_never_told_to_skip_its_read(self):
        src = _code(PLUGIN / "VodSubtitleExtractionPatch.cs")
        self.assertNotIn("HasNone", src)

    def test_web_player_says_when_a_title_has_none(self):
        js = (ROOT / "tentacle-plugin" / "Inject" / "tentacle-subs.js").read_text(encoding="utf-8")
        self.assertIn("subtitles for this title.", js)
        self.assertIn("state === 'failed'", js)
        self.assertIn("!m.IsExternal", js, "a file beside the title never gets the 'couldn't be read' note")
        self.assertIn("item && S.prefs && item.Id !== S.checked", js, "checked only once prefs are here")
        self.assertIn("S.checkAt = Date.now() + 60000", js, "while Tentacle reads, looked at again once a minute")
        self.assertIn("if (!S.again) { S.again = true;", js, "looked at once more before saying there are none")
        self.assertIn("{ S.again = false; if (S.checked === id)", js, "the second look comes after Tentacle finished")
        self.assertIn("item.Type !== 'Movie' && item.Type !== 'Episode'", js, "never the note on a Live TV channel")
        self.assertIn("else if (S.last) { S.checked = null; S.checkAt = 0; S.last = null; }", js, "leaving the player clears the check")
        self.assertIn("p.menu_languages && p.menu_languages.length ?", js, "[] from a server means: their subtitle_languages")
        self.assertIn("stream(id, S.source, index)", js, "the playing version's track")
        self.assertIn("st.state === 'queued' || st.state === 'running'", js, "'none' only once Tentacle is done")
        self.assertNotIn("couldn’t be read. Try again later.", js)


if __name__ == "__main__":
    unittest.main()
