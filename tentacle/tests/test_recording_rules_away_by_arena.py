"""An away game whose listing names only the arena ("Live: NHL Hockey", "From
Lenovo Center in Raleigh, N.C."): the team's schedule says it plays there
then, so it is the team's game, also when no event channel names it."""
import unittest
from datetime import datetime, timedelta

from test_recording_rules_schedule import airing
from services.recording_rules import guide as G
from services.recording_rules import plan as P
from services.recording_rules import schedule as S

NOW = datetime(2026, 12, 5, 15, 0)
GAME = datetime(2026, 12, 6, 0, 0)


def leafs(**kw):
    return P.Rule(id=6, name="Leafs", kind="team", league="nhl", team="tor", **kw)


def schedule():
    return S.Schedule("nhl", "tor", [
        S.Game(datetime(2026, 12, 4, 0, 0), "fla", "Panthers", True),
        S.Game(GAME, "car", "Hurricanes", False),
        S.Game(datetime(2026, 12, 10, 0, 30), "dal", "Stars", False)], True)


def plan(rule, *items, s=None):
    items = list(items)
    G.link_next(items)
    p = P.plan_rule(rule, items, NOW, s)
    return [(e.state, e.best.airing.pool_key, e.best.why) for e in p.events]


ARENA = ("Live: NHL Hockey", "From Lenovo Center in Raleigh, N.C.")


class AwayByArena(unittest.TestCase):
    def test_the_schedule_makes_it_the_teams_game(self):
        got = plan(leafs(), airing("c5", "Sportsnet Ontario", GAME, 150, *ARENA), s=schedule())
        self.assertEqual([("record", "c5")], [g[:2] for g in got])

    def test_control_with_an_event_slot_it_was_found_already(self):
        got = plan(leafs(), airing("c5", "Sportsnet Ontario", GAME, 150, *ARENA),
                   airing("c9", "NHL | 02", GAME, 180, "Maple Leafs @ Hurricanes", "From the channel name", event=True),
                   s=schedule())
        self.assertEqual([("record", "c5")], [g[:2] for g in got])

    def other(self, start, title, description, **rule):
        return plan(leafs(**rule), airing("c5", "Sportsnet Ontario", start, 150, title, description), s=schedule())

    def test_another_game_in_that_arena_another_night_is_not(self):
        self.assertEqual([], self.other(GAME + timedelta(days=2), *ARENA))

    def test_a_game_in_another_arena_at_that_time_is_not(self):
        self.assertEqual([], self.other(GAME, "Live: NHL Hockey", "From TD Garden in Boston."))

    def test_the_replay_later_that_night_is_not(self):
        self.assertEqual([], self.other(GAME + timedelta(hours=4), "NHL Hockey", ARENA[1]))

    def test_another_sport_or_league_in_that_arena_is_not(self):
        self.assertEqual([], self.other(GAME, "Live: College Basketball", "From Lenovo Center in Raleigh, N.C."))
        self.assertEqual([], self.other(GAME, "Live: AHL Hockey", "From Lenovo Center in Raleigh, N.C."))

    def test_home_games_only_and_left_out_words_are_kept(self):
        self.assertEqual([], self.other(GAME, *ARENA, home_away="home"))
        self.assertEqual([], self.other(GAME, *ARENA, excludes=["Raleigh"]))
        self.assertEqual(1, len(self.other(GAME, *ARENA, home_away="away")))

    def test_too_short_or_on_another_channel_is_not(self):
        self.assertEqual([], plan(leafs(), airing("c5", "Sportsnet", GAME, 30, *ARENA), s=schedule()))
        self.assertEqual([], plan(leafs(channels={"c7"}), airing("c5", "Sportsnet", GAME, 150, *ARENA), s=schedule()))

    def test_without_a_schedule_it_plans_as_before(self):
        self.assertEqual([], plan(leafs(), airing("c5", "Sportsnet Ontario", GAME, 150, *ARENA)))

    def test_one_game_one_recording(self):
        got = plan(leafs(), airing("c5", "Sportsnet Ontario", GAME, 150, *ARENA),
                   airing("c6", "Sportsnet East", GAME, 150, *ARENA),
                   airing("c9", "NHL | 02", GAME + timedelta(minutes=30), 180, "Maple Leafs @ Hurricanes",
                          "From the channel name", event=True), s=schedule())
        self.assertEqual([("record", "c5")], [g[:2] for g in got])


if __name__ == "__main__":
    unittest.main()
