"""A keyword rule can ask for the guide's "Live:" mark: "IIHF" and "Live", every
word needed, is the live games without their replays. The mark was taken off the
title before the words were looked for, so such a rule recorded nothing.

Run from the tentacle/ directory:  python -m unittest tests.test_recording_rules_word_live
"""
import unittest

from services.recording_rules import match as M

WJ = "2027 IIHF World Junior Championship"
ARENA = "From Rogers Place in Edmonton, Alberta."


def hit(title, terms, excludes=(), every=True, description=ARENA):
    return M.match_keywords(M.Listing(title, "", description), list(terms), list(excludes), every, True)


class WordLive(unittest.TestCase):
    def test_live_and_a_name_is_the_live_game_only(self):
        self.assertTrue(hit("Live: " + WJ, ["IIHF", "Live"]).matched)
        replay = hit(WJ, ["IIHF", "Live"])
        self.assertFalse(replay.matched)
        self.assertIn("not every word", replay.near)

    def test_a_title_copied_from_the_guide(self):
        self.assertTrue(hit("Live: " + WJ, ["Live: " + WJ]).matched)
        self.assertFalse(hit(WJ, ["Live: " + WJ]).matched)

    def test_leave_out_live_keeps_the_replays(self):
        self.assertFalse(hit("Live: " + WJ, ["IIHF"], ["Live"]).matched)
        self.assertTrue(hit(WJ, ["IIHF"], ["Live"]).matched)

    def test_french_mark(self):
        self.assertTrue(hit("En direct : Hockey LNH", ["Hockey LNH", "En direct"]).matched)

    def test_rules_without_the_word_take_both_as_before(self):
        for title in ("Live: " + WJ, WJ):
            h = hit(title, ["IIHF"], every=False)
            self.assertTrue(h.matched)
            self.assertEqual("“IIHF”", h.why)

    def test_other_marks_are_still_no_part_of_the_name(self):
        self.assertFalse(hit("New: Hockey Tonight", ["New"], every=False).matched)
        self.assertFalse(hit("Replay: Hockey Tonight", ["Replay"], every=False).matched)


if __name__ == "__main__":
    unittest.main()
