"""A team's game shown again later the same night is not recorded twice."""
import unittest
from datetime import datetime, timedelta

from services.recording_rules import guide as G
from services.recording_rules import plan as P
from services.recording_rules import schedule as S

NOW = datetime(2026, 12, 13, 18, 0)
GAME = datetime(2026, 12, 14, 0, 0)          # 7 pm in Toronto
DESC = "From Scotiabank Arena in Toronto."


def airing(key, channel, start, minutes, title, description=""):
    return G.Airing(pool_key=key, channel=channel, channel_raw=channel, number=int(key[1:]),
                    start=start, stop=start + timedelta(minutes=minutes), title=title, description=description,
                    from_event=False, channel_id=int(key[1:]), provider_id=1)


def leafs():
    return P.Rule(id=6, name="Toronto Maple Leafs", kind="team", league="nhl", team="tor")


def schedule():
    return S.Schedule("nhl", "tor", [S.Game(GAME, "ana", "Anaheim Ducks", home=True),
                                     S.Game(GAME + timedelta(days=2), "min", "Minnesota Wild")], True)


class ReplaySameNight(unittest.TestCase):
    def items(self):
        items = [airing("c10", "Sportsnet Ontario", GAME, 150, "Live: NHL Hockey", DESC),
                 airing("c11", "Sportsnet One", GAME + timedelta(hours=4), 120, "NHL Hockey", DESC)]
        G.link_next(items)
        return items

    def test_only_the_live_game_is_booked(self):
        p = P.plan_rule(leafs(), self.items(), NOW, schedule())
        self.assertEqual(["c10"], [e.best.airing.pool_key for e in p.events])

    def test_the_replay_alone_after_the_game_was_recorded_is_not_booked(self):
        recorded = [P.Recorded(GAME, "Live: NHL Hockey", description=DESC, channel_raw="Sportsnet Ontario")]
        items = [airing("c11", "Sportsnet One", GAME + timedelta(hours=4), 120, "NHL Hockey", DESC)]
        G.link_next(items)
        p = P.plan_rule(leafs(), items, NOW, schedule(), recorded)
        self.assertEqual([], [e.best.airing.pool_key for e in p.events])

    def test_a_late_live_listing_still_records(self):
        items = [airing("c11", "Sportsnet One", GAME + timedelta(hours=2), 120, "Live: NHL Hockey", DESC)]
        G.link_next(items)
        p = P.plan_rule(leafs(), items, NOW, schedule())
        self.assertEqual(["c11"], [e.best.airing.pool_key for e in p.events])

    def test_a_listing_before_the_game_still_counts(self):
        items = [airing("c10", "Sportsnet Ontario", GAME - timedelta(minutes=30), 180, "NHL Hockey", DESC)]
        G.link_next(items)
        p = P.plan_rule(leafs(), items, NOW, schedule())
        self.assertEqual(["c10"], [e.best.airing.pool_key for e in p.events])

    def test_overtime_or_a_late_join_within_an_hour_counts(self):
        self.assertIsNone(S.verdict(schedule(), GAME + timedelta(minutes=45), []))

    def test_the_replay_says_which_game_it_repeats(self):
        why = S.verdict(schedule(), GAME + timedelta(hours=4), [])
        self.assertTrue(why.startswith("rerun: the Maple Leafs played the Ducks at "), why)
        self.assertIsNone(S.verdict(schedule(), GAME + timedelta(hours=4), [], live=True))

    def test_a_named_opponent_replay_is_not_confirmed_by_the_schedule(self):
        self.assertFalse(S.confirms(schedule(), GAME + timedelta(hours=4), {"ana"}))
        self.assertTrue(S.confirms(schedule(), GAME + timedelta(hours=4), {"ana"}, live=True))


if __name__ == "__main__":
    unittest.main()
