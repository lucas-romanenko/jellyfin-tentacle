"""The player's subtitle menu after the upgrade to per-person languages
(#1017, follow-up to #1004).

Run from the tentacle/ directory:  python -m unittest tests.test_subtitle_menu_until_chosen

- Until the person or the household (an admin, Server → People) chooses
  subtitle languages, the menu isn't cut: most people never set a subtitle
  language in Jellyfin, so the built-in English starting point hid every
  other track ("Off · English - Default · Lithuanian" became
  "Off · English").
- A title with no subtitle in the person's languages keeps the tracks it has
  (a film with only Lithuanian subtitles showed an empty menu).
"""
import re
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir

PLUGIN = Path(__file__).resolve().parents[2] / "tentacle-plugin" / "Services"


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


class MenuLanguages(unittest.TestCase):
    """`menu_languages` in /api/watch/prefs: what the plugin cuts the menu to."""

    def setUp(self):
        from services import watch_prefs
        self.W = watch_prefs
        self.db = _db(self)

    def test_nobody_chose_the_menu_is_left_as_jellyfin_lists_it(self):
        for who in (_user(self.db, "Admin"), _user(self.db, "Mia", kids="kids")):
            p = self.W.for_person(self.db, who)
            self.assertEqual(p["subtitle_languages"], ["eng"])      # the page still shows the starting point
            self.assertEqual(p["menu_languages"], [], who.display_name)

    def test_their_own_choice_cuts_it(self):
        me = _user(self.db, "Roman", subtitle_languages="eng,lit")
        self.assertEqual(self.W.for_person(self.db, me)["menu_languages"], ["eng", "lit"])

    def test_the_households_choice_cuts_it_for_its_people_only(self):
        grown, kid = _user(self.db, "Roman"), _user(self.db, "Mia", kids="kids")
        self.W.save_defaults(self.db, {"subtitle_languages": ["fre"]})
        self.assertEqual(self.W.for_person(self.db, grown)["menu_languages"], ["fre"])
        self.assertEqual(self.W.for_person(self.db, kid)["menu_languages"], [])
        self.W.save_defaults(self.db, {"subtitle_languages": ["eng"]}, kids=True)
        self.assertEqual(self.W.for_person(self.db, kid)["menu_languages"], ["eng"])

    def test_a_skip_choice_alone_does_not_cut_it(self):
        me = _user(self.db, "Roman", skip_intro="auto", subtitle_mode="always")
        self.W.save_defaults(self.db, {"skip_credits": "off"})
        self.assertEqual(self.W.for_person(self.db, me)["menu_languages"], [])

    def test_the_route_sends_it(self):
        from routers import subtitles
        me = _user(self.db, "Roman")
        self.assertEqual(subtitles._answer(self.db, me)["menu_languages"], [])


class PluginFilter(unittest.TestCase):
    """The plugin side (it has no test project): read from the source."""

    def setUp(self):
        self.menu = (PLUGIN / "SubtitleMenuFilter.cs").read_text(encoding="utf-8")
        self.prefs = (PLUGIN / "WatchPrefs.cs").read_text(encoding="utf-8")

    def test_the_cut_follows_menu_languages(self):
        parse = self.prefs[self.prefs.index("public static Prefs? Parse("):]
        self.assertIn('"menu_languages"', parse)
        # an older server without it: its subtitle_languages, as before
        self.assertIn('"subtitle_languages"', parse)

    def test_no_track_in_their_languages_keeps_the_tracks(self):
        body = self.menu[self.menu.index("public static int Filter("):self.menu.index("private static (string, bool, bool) KeyOf(")]
        nothing = re.search(r"if \(keep\.Count == 0\)\s*\{(.*?)\}", body, re.S)
        self.assertIsNotNone(nothing)
        self.assertRegex(nothing.group(1), r"return 0;", "a title with none of their languages is left as it is")
        self.assertNotIn("Languages.Normalize(s.Language).Length == 0", nothing.group(1))


if __name__ == "__main__":
    unittest.main()
