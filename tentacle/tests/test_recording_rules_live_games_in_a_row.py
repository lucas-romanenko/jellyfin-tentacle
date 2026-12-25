"""Two live games in a row with one title and description (a tournament in one
arena): the second counted as a replay of the first, and was booked only once
the first had left the guide, up to half an hour into the game."""
import unittest

import test_recording_rules as T
from test_recording_rules import P, NOW, airing, at, guide

WJ = "Live: 2027 IIHF World Junior Championship"
ARENA = "From Rogers Place in Edmonton, Alberta."


def setUpModule():
    T.setUpModule()


def rule():
    return P.Rule(id=3, name="IIHF", kind="keywords", terms=["IIHF"])


def states(*items):
    return [(e.state, e.best.airing.start) for e in P.plan_rule(rule(), guide(*items), NOW).events]


class LiveGamesInARow(unittest.TestCase):
    def test_the_second_live_game_is_its_own(self):
        self.assertEqual([("record", at(21)), ("record", at(23, 30))],
                         states(airing("c1", "TSN 1", at(21), 150, WJ, ARENA),
                                airing("c1", "TSN 1", at(23, 30), 150, WJ, ARENA)))

    def test_a_later_showing_that_isnt_live_is_still_a_replay(self):
        self.assertEqual(["record", "replay"],
                         [s for s, _ in states(airing("c1", "TSN 1", at(21), 150, WJ, ARENA),
                                               airing("c2", "TSN 2", at(23, 30), 150, WJ[6:], ARENA))])

    def test_a_live_listing_joined_while_the_first_is_on_is_the_same_show(self):
        self.assertEqual(["record", "replay"],
                         [s for s, _ in states(airing("c1", "TSN 1", at(21), 150, WJ, ARENA),
                                               airing("c2", "TSN 2", at(22, 15), 75, WJ, ARENA))])


if __name__ == "__main__":
    unittest.main()
