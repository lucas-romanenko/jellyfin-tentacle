"""Commercials in recordings: each person's choice (#875).

Run from the tentacle/ directory:  python tests/hermetic.py tests.test_skip_ads_choice

- Everyone starts with a Skip commercial button (grown-ups and kids); the
  household's starting point (Server → People) and a person's own choice
  (their Subtitles & skipping page) work like the intro and credits ones.
- Only button / auto / off are taken.
- Jellyfin Web gets it as its Commercial segment action, the offline player
  gets the recording's ad breaks and the choice for them.
"""
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir


def _db(test):
    import models.database as mdb
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _user(db, name, kids=None):
    from models.database import TentacleUser
    u = TentacleUser(jellyfin_user_id=name.lower().ljust(32, "0")[:32], display_name=name, kids_level=kids)
    db.add(u)
    db.commit()
    return u


class SkipAdsChoice(unittest.TestCase):
    def setUp(self):
        from services import watch_prefs
        self.W = watch_prefs
        self.db = _db(self)

    def test_everyone_starts_with_the_button(self):
        self.assertEqual(self.W.for_person(self.db, _user(self.db, "Roman"))["skip_ads"], "button")
        self.assertEqual(self.W.for_person(self.db, _user(self.db, "Mia", kids="kids"))["skip_ads"], "button")

    def test_household_starting_point_then_own_choice_then_reset(self):
        me, kid = _user(self.db, "Roman"), _user(self.db, "Mia", kids="kids")
        self.W.save_defaults(self.db, {"skip_ads": "auto"})
        self.assertEqual(self.W.for_person(self.db, me)["skip_ads"], "auto")
        self.assertEqual(self.W.for_person(self.db, kid)["skip_ads"], "button")     # grown-ups' isn't theirs
        p = self.W.save_person(self.db, me, {"skip_ads": "off"})
        self.assertEqual((p["skip_ads"], p["own"]["skip_ads"]), ("off", True))
        self.assertEqual(self.W.reset_person(self.db, me)["skip_ads"], "auto")

    def test_only_the_three_answers(self):
        with self.assertRaises(ValueError):
            self.W.validate({"skip_ads": "always"})
        self.assertEqual(self.W.validate({"skip_ads": "off"}), {"skip_ads": "off"})


class ReachesThePlayers(unittest.TestCase):
    def test_jellyfin_web_gets_the_commercial_action(self):
        js = Path("../tentacle-plugin/Inject/tentacle-subs.js").read_text(encoding="utf-8")
        self.assertIn("-segmentTypeAction__Commercial', ACTION[p.skip_ads]", js)

    def test_the_offline_player_gets_ad_breaks_and_the_choice(self):
        src = Path("routers/offline.py").read_text(encoding="utf-8")
        self.assertIn("ad_breaks.for_item(db, item_id)", src)
        self.assertIn('"Commercial": prefs["skip_ads"]', src)

    def test_the_pages_offer_it(self):
        html = Path("static/index.html").read_text(encoding="utf-8")
        js = Path("static/js/watching.js").read_text(encoding="utf-8")
        self.assertIn("wchSave({skip_ads: this.value})", html)
        self.assertIn("sel(who, 'skip_ads', p.skip_ads)", js)


if __name__ == "__main__":
    unittest.main()
