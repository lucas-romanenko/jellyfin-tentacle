"""Backup & restore: everything the file keeps of a home comes back, not
only its rows. The toolbar, card previews, "Continue Watching merged with
Next Up" and a row's sort were in the file, but a home that differed in those
alone read as "unchanged" and was left as it was (so "before restore" didn't
undo them either).

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import copy
import unittest

from test_setup_backup import Base, HOME_ANN, _db, _install
from services import backup as B

HOME = {**HOME_ANN, "toolbar": [{"id": "search", "enabled": True}, {"id": "genres", "enabled": False}],
        "card_previews": "local_only"}


class HomeSettings(Base):
    def setUp(self):
        super().setUp()
        self.db = _db()
        self.addCleanup(self.db.close)
        _, self.ann, _ = _install(self.db)
        self.write_home(self.db, self.ann, HOME)
        self.file = B.export(self.db, parts=["home_rows"], people=["Ann"])

    def restore_after(self, change, replace=("home_rows",)):
        now = copy.deepcopy(HOME)
        change(now)
        self.write_home(self.db, self.ann, now)
        rep = B.plan(self.db, self.file, replace=replace, apply=True)["parts"]["home_rows"]
        return rep, self.read_home(self.db, self.ann)

    def test_same_home_is_unchanged(self):
        rep, _ = self.restore_after(lambda h: None)
        self.assertEqual((rep["changed"], rep["unchanged"]), (0, 1))

    def test_each_setting_alone_comes_back(self):
        changes = {
            "toolbar": lambda h: h.update(toolbar=[{"id": "search", "enabled": False}]),
            "card_previews": lambda h: h.update(card_previews="off"),
            "merge_continue_watching": lambda h: h.update(merge_continue_watching=False),
        }
        for key, change in changes.items():
            with self.subTest(key):
                rep, home = self.restore_after(change)
                self.assertEqual(home.get(key), HOME[key])
                self.assertEqual(rep["changed"], 1)

    def test_the_spotlight_switched_off_comes_back(self):
        rep, home = self.restore_after(lambda h: h["hero"].update(enabled=False))
        self.assertTrue(home["hero"]["enabled"])

    def test_merge_leaves_their_own_settings(self):
        rep, home = self.restore_after(lambda h: h.update(card_previews="off"), replace=())
        self.assertEqual(home["card_previews"], "off")


if __name__ == "__main__":
    unittest.main()
