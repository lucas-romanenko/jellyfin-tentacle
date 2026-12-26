"""Yesterday's game shown again a few hours before today's is not recorded.

The guide's replay names only the arena ("NHL Hockey", "From Scotiabank Arena
in Toronto."), and a listing up to 4 hours before a game counts as that game.
"""
import unittest
from datetime import datetime, timedelta

from services.recording_rules import guide as G
from services.recording_rules import plan as P
from services.recording_rules import schedule as S

NOW = datetime(2026, 12, 13, 12, 0)
GAME = datetime(2026, 12, 13, 19, 0)         # 2 pm in Toronto
HOME = "From Scotiabank Arena in Toronto."
AWAY = "From Canadian Tire Centre in Ottawa."


def airing(key, start, minutes, title, description="", event=False):
    return G.Airing(pool_key=key, channel=key, channel_raw=key, number=int(key[1:]), start=start,
                    stop=start + timedelta(minutes=minutes), title=title, description=description,
                    from_event=event, channel_id=int(key[1:]), provider_id=1)


def schedule(home=False):
    return S.Schedule("nhl", "tor", [S.Game(GAME - timedelta(hours=19), "mtl", "Canadiens", home=True),
                                     S.Game(GAME, "ott", "Senators", home=home),
                                     S.Game(GAME + timedelta(days=2), "min", "Wild")], True)


class ReplayBeforeTheGame(unittest.TestCase):
    def booked(self, *items, sched=None, recorded=(), **rule):
        items = list(items)
        G.link_next(items)
        r = P.Rule(id=6, name="Toronto Maple Leafs", kind="team", league="nhl", team="tor", **rule)
        self.plan = P.plan_rule(r, items, NOW, sched or schedule(), recorded)
        return [e.best.airing.pool_key for e in self.plan.events if e.state == "record"]

    def replay(self, title="NHL Hockey", hours=3.5, minutes=150, desc=HOME, event=False):
        return airing("c14", GAME - timedelta(hours=hours), minutes, title, desc, event)

    def game(self, title="Live: NHL Hockey"):
        return airing("c11", GAME, 150, title, AWAY)

    def test_last_nights_game_shown_again_is_not_booked(self):
        self.assertEqual(["c11"], self.booked(self.replay(), self.game()))
        self.assertIn("rerun: the Maple Leafs play at ", self.plan.reruns[0].reason)

    def test_nor_in_a_guide_that_never_writes_live(self):
        self.assertEqual(["c11"], self.booked(self.replay(), self.game("NHL Hockey")))

    def test_nor_after_the_first_showing_was_recorded(self):
        first = P.Recorded(GAME - timedelta(hours=19), "Live: NHL Hockey", description=HOME, channel_raw="c14")
        self.assertEqual(["c11"], self.booked(self.replay(), self.game(), recorded=[first]))

    # what must stay as it is
    def test_the_only_listing_of_the_day_still_records(self):
        self.assertEqual(["c14"], self.booked(self.replay()))

    def test_a_live_listing_still_records(self):
        self.assertEqual(["c14", "c11"], self.booked(self.replay("Live: NHL Hockey"), self.game()))

    def test_an_early_slot_that_reaches_the_game_still_records(self):
        self.assertIn("c14", self.booked(self.replay(hours=2, minutes=240), self.game()))

    def test_a_show_right_up_to_the_game_still_records(self):
        self.assertIn("c14", self.booked(self.replay(hours=2, minutes=120), self.game()))

    def test_an_event_channels_slot_is_left_alone(self):
        slot = self.replay("Maple Leafs at Senators", desc="From the channel name", event=True)
        self.assertIn("c14", self.booked(slot, self.game()))

    def test_the_first_game_of_a_doubleheader_still_records(self):
        two = schedule()
        two.games.insert(1, S.Game(GAME - timedelta(hours=3.5), "ott", "Senators", home=False))
        self.assertEqual(["c14", "c11"], self.booked(self.replay(desc=AWAY), self.game(), sched=two))

    def test_a_rule_that_wants_replays_keeps_them(self):
        self.assertEqual(["c14", "c11"], self.booked(self.replay(), self.game(), skip_replays=False))


if __name__ == "__main__":
    unittest.main()
