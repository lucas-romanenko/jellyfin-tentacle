"""#1041 follow-up: "the guide reaches the game" means most channels, and one
message per game.

The alert read the furthest channel's guide. A few channels run hours longer
than the rest (one live install: 188 of 223 channels end before 11:00, one goes
on to 16:00), and an event channel's slot is made from its name: "NHL | 02 - 10pm
Ducks at Kings" is tomorrow's the moment today's has been played. The admins
were told about a game whose listings simply weren't there yet, and it was
booked after the next refresh.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import test_recording_rules_unbooked_game as U
from services import livetv_events as E
from services.recording_rules import guide as G
from services.recording_rules import schedule as S

NOW, GAME = U.NOW, U.GAME           # the game is 19 hours ahead
hours = lambda n: timedelta(hours=n)  # noqa: E731


class HowFarTheGuideGoes(U.UnbookedGame):
    def guide(self, to, channels=10, first=1):
        return [U.airing(f"c{c}", NOW + hours(h), 180, "SportsCentre")
                for c in range(first, first + channels) for h in range(0, to, 3)]

    def test_a_few_channels_running_longer_are_not_the_guide(self):
        self.scan(self.guide(12) + self.guide(30, channels=2, first=20))
        self.assertEqual([], self.alerts())

    def test_an_event_channels_slot_is_not_the_guide(self):
        # 3 hours after tonight's 7 pm game its slot reads as tomorrow's 7 pm
        now = datetime(2026, 12, 21, 3, 30)
        ev = E.parse("NHL | 02 - 7pm Ducks at Kings", "NHL PPV", now.replace(tzinfo=timezone.utc),
                     ZoneInfo("America/Toronto"))
        utc = lambda t: t.astimezone(timezone.utc).replace(tzinfo=None)  # noqa: E731
        slot = G.Airing(pool_key="c30", channel=ev["title"], channel_raw="NHL PPV", number=30, start=utc(ev["start"]),
                        stop=utc(ev["stop"]), title=ev["title"], from_event=True, channel_id=30, provider_id=1)
        self.assertGreater(slot.stop, GAME + S.GAME_LATE)
        self.scan(self.guide(12) + [slot], now=now)
        self.assertEqual([], self.alerts())

    def test_most_channels_reach_it_and_a_few_end_early(self):
        self.scan(self.guide(30) + self.guide(6, channels=4, first=20))
        self.assertEqual(1, len(self.alerts()))

    def test_only_the_rules_own_channels_count(self):
        from models.database import RecordingRuleChannel
        self.db.add(RecordingRuleChannel(rule_id=self.rule.id, pool_key="c20"))
        self.db.commit()
        self.scan(self.guide(12) + self.guide(30, channels=1, first=20))
        self.assertEqual(1, len(self.alerts()))

    def test_one_message_per_game_when_the_guide_goes_away_and_comes_back(self):
        self.scan(self.guide(30))
        self.scan([], now=NOW + hours(1))
        self.scan(self.guide(12), now=NOW + hours(2))
        self.assertEqual(1, len(self.alerts()), "still nothing records it")
        self.scan(self.guide(30), now=NOW + hours(3))
        self.assertEqual(1, len(self.told()))

    def test_a_game_off_the_schedule_ends_its_alert_quietly(self):
        self.scan(self.guide(30))
        self.schedule = U.leafs_schedule(U.caps(GAME + hours(48)))
        self.scan(self.guide(30), now=NOW + hours(1))
        self.assertEqual([], self.alerts())
        self.assertEqual(1, len(self.told()))

    def test_the_second_game_of_a_double_header(self):
        second = GAME + timedelta(hours=3, minutes=30)
        self.schedule = U.leafs_schedule(U.caps(), U.caps(second))
        self.jf.programmes = [{"Id": "p1", "ChannelId": "jf1", "Name": "x", "StartDate": "2026-12-21T19:00:00.0000000Z",
                               "EndDate": "2026-12-21T22:00:00.0000000Z"}]
        self.scan(self.guide(30, first=2) + [
            U.airing("c1", GAME, 180, "NHL Hockey: Washington Capitals at Toronto Maple Leafs")])
        self.assertEqual(["No recording set for Maple Leafs vs Capitals, " +
                          _when(second)], [a.title for a in self.alerts()])


def _when(start):
    from services.recording_rules import unbooked
    return unbooked._when(start, NOW)


# the inherited tests run in their own file
for _name in [n for n in dir(U.UnbookedGame) if n.startswith("test_")]:
    setattr(HowFarTheGuideGoes, _name, None)


if __name__ == "__main__":
    unittest.main()
