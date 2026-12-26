"""#1041: a team rule's game that no channel in the guide has is told to the
admins. Seen 21 Dec (v1.43.0): Capitals at Maple Leafs, 2 pm, on a streaming
service only in Canada; the Leafs' rule recorded, nothing was booked,
nobody was told. The team's schedule knew about the game.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from services.recording_rules import guide as G
from services.recording_rules import schedule as S

NOW = datetime(2026, 12, 21, 0, 0)              # 14 hours before the game
GAME = datetime(2026, 12, 21, 19, 0)            # 2 pm in Toronto


def airing(key, start, minutes, title):
    return G.Airing(pool_key=key, channel="Sportsnet", channel_raw="Sportsnet", number=int(key[1:]),
                    start=start, stop=start + timedelta(minutes=minutes), title=title, description="",
                    from_event=False, channel_id=int(key[1:]), provider_id=1)


def leafs_schedule(*games):
    return S.Schedule("nhl", "tor", list(games), True)


def caps(start=GAME, home=True):
    return S.Game(start, "wsh", "Washington Capitals", home)


class UnbookedGame(unittest.TestCase):
    def setUp(self):
        import models.database as mdb
        import test_recording_rules as T
        from services.recording_rules import book as B
        self.T, self.B, self.mdb = T, B, mdb
        self.db = T._db()
        self.addCleanup(self.db.close)
        self.db.add(mdb.TentacleUser(jellyfin_user_id="a1", display_name="Lucas", is_admin=True))
        self.db.add(mdb.TentacleUser(jellyfin_user_id="f1", display_name="Ann", is_admin=False))
        self.rule = mdb.RecordingRule(name="Maple Leafs", kind="team", league="nhl", team="tor",
                                      pre_padding_minutes=0, post_padding_minutes=0, playoff_extra_minutes=0,
                                      mode="record", active=True, pregame_next=False, skip_replays=True,
                                      home_away="both")
        self.db.add(self.rule)
        self.db.commit()
        self.schedule = leafs_schedule(caps())
        for target, name, value in ((B, "channel_ids", lambda db, entries=None: ({"c1": "jf1"}, {"jf1": "c1"})),
                                    (B, "notify", lambda: None),
                                    (S, "for_rules", lambda rules: {("nhl", "tor"): self.schedule})):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name in ("services.pushover.send", "routers.livetv.provider_stream_limit"):
            p = mock.patch(name, lambda *a, **k: 2)
            p.start()
            self.addCleanup(p.stop)
        self.jf = T.FakeJellyfin([])

    def scan(self, items, now=NOW):
        return self.B.scan(self.db, jf=self.jf, now=now, airings=items)

    def alerts(self):
        from services import admin_alerts
        return admin_alerts.active(self.db)

    def told(self, user="a1"):
        u = self.db.query(self.mdb.TentacleUser).filter_by(jellyfin_user_id=user).one()
        return [n.title for n in self.db.query(self.mdb.Notification).filter_by(user_id=u.id)
                .order_by(self.mdb.Notification.id)]

    def far_guide(self):
        """The guide reaches past the game, but no listing names it."""
        return [airing("c1", NOW + timedelta(hours=h), 60, "SportsCentre") for h in range(0, 30, 3)]

    def test_a_game_no_channel_has_is_told_to_the_admins_once(self):
        self.scan(self.far_guide())
        [alert] = self.alerts()
        self.assertEqual("recordings", alert.area)
        self.assertIn("No recording set for Maple Leafs vs Capitals", alert.title)
        self.assertIn("No channel in the guide has this game", alert.message)
        self.assertEqual([alert.title], self.told())
        self.scan(self.far_guide(), now=NOW + timedelta(minutes=30))
        self.assertEqual(1, len(self.told()), "once per game")

    def test_the_family_sees_nothing(self):
        from services import admin_alerts
        self.scan(self.far_guide())
        self.assertEqual([], self.told("f1"))
        self.assertEqual([], [m for m in admin_alerts.family_messages(self.db) if m.get("area") == "recordings"])

    def test_quiet_until_the_guide_reaches_the_game(self):
        self.scan([airing("c1", NOW + timedelta(hours=h), 60, "SportsCentre") for h in range(0, 18, 3)])
        self.assertEqual([], self.alerts())

    def test_a_booked_game_raises_nothing_and_a_late_booking_clears_it(self):
        listing = airing("c1", GAME, 180, "NHL Hockey: Washington Capitals at Toronto Maple Leafs")
        self.jf.programmes = [{"Id": "p1", "ChannelId": "jf1", "Name": listing.title,
                               "StartDate": "2026-12-21T19:00:00.0000000Z", "EndDate": "2026-12-21T22:00:00.0000000Z"}]
        self.scan(self.far_guide())
        self.assertEqual(1, len(self.alerts()))
        self.scan(self.far_guide() + [listing], now=NOW + timedelta(hours=1))
        self.assertEqual([], self.alerts())
        self.assertEqual("Fixed: " + self.told()[0], self.told()[-1])

    def test_quiet_for_a_rule_in_preview_and_for_an_away_game_of_a_home_rule(self):
        self.rule.mode = "preview"
        self.db.commit()
        self.scan(self.far_guide())
        self.assertEqual([], self.alerts())
        self.rule.mode, self.rule.home_away = "record", "home"
        self.db.commit()
        self.schedule = leafs_schedule(caps(home=False))
        self.scan(self.far_guide())
        self.assertEqual([], self.alerts())

    def test_a_game_further_than_a_day_away_waits(self):
        self.schedule = leafs_schedule(caps(NOW + timedelta(hours=26)))
        self.scan([airing("c1", NOW + timedelta(hours=h), 60, "SportsCentre") for h in range(0, 33, 3)])
        self.assertEqual([], self.alerts())

    def test_the_alert_goes_quietly_once_the_game_has_started(self):
        self.scan(self.far_guide())
        self.assertEqual(1, len(self.alerts()))
        self.scan(self.far_guide(), now=GAME + timedelta(minutes=5))
        self.assertEqual([], self.alerts())
        self.assertEqual(1, len(self.told()), "no 'Fixed' for a game nothing recorded")

    def test_the_last_rule_deleted_ends_its_alerts_quietly(self):
        self.scan(self.far_guide())
        self.db.delete(self.rule)
        self.db.commit()
        with mock.patch.object(self.B, "SessionLocal", lambda: self.db), mock.patch.object(self.db, "close"):
            self.assertIsNone(self.B.run_scan())
        self.assertEqual([], self.alerts())
        self.assertEqual(1, len(self.told()))


if __name__ == "__main__":
    unittest.main()
