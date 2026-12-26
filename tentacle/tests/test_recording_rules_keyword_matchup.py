"""#917 (option 1): a keyword rule with "Skip replays" never records the same
game twice, even when the channel renames the competition between the live
showing and the replays: "EuroCup: Team A - Team B" on Wednesday, live, then
"European Cup: Team A - Team B" on Thursday and Friday. A title that reads
as a game ("<competition>: <team> - <team>", "... vs ...", "... at ...")
is compared by its two teams (accents and case folded, the competition
ignored); the same two teams again within MATCHUP_WINDOW is a replay.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta

from services.recording_rules import guide as G
from services.recording_rules import match as M
from services.recording_rules import plan as P

NOW = datetime(2026, 12, 9, 12, 0)
WED = datetime(2026, 12, 9, 16, 50)


def airing(key, start, title, description="Basketball.", minutes=120):
    return G.Airing(pool_key=key, channel=f"Sport {key[1:]}", channel_raw=f"Sport {key[1:]}", number=int(key[1:]),
                    start=start, stop=start + timedelta(minutes=minutes), title=title, description=description,
                    from_event=False, channel_id=int(key[1:]), provider_id=1)


def guide(*items):
    items = list(items)
    G.link_next(items)
    return items


def cup(**kw):
    return P.Rule(id=4, name="Cup", kind="keywords", terms=["EuroCup", "European Cup"], **kw)


def kept(p):
    return [e.best.airing.pool_key for e in p.events if e.state != "replay"]


class GameKey(unittest.TestCase):
    def test_titles_that_read_as_games(self):
        a = M.game_key("EuroCup: Team A - Team B")
        self.assertIsNotNone(a)
        self.assertTrue(M.same_game(a, M.game_key("European Cup: Team A - Team B")))
        self.assertTrue(M.same_game(a, M.game_key("Live: EUROCUP | TEAM A – TEAM B")))
        self.assertTrue(M.same_game(M.game_key("LKL: Žalgiris - Rytas"), M.game_key("LKL: Zalgiris - Rytas")))
        # "at" names the home team second: the same game as "home - away"
        self.assertTrue(M.same_game(a, M.game_key("Basketball: Team B at Team A")))
        self.assertTrue(M.same_game(a, M.game_key("Team B @ Team A")))
        # "vs" says nothing about home
        self.assertTrue(M.same_game(a, M.game_key("Team B vs. Team A")))

    def test_the_return_game_is_another_game(self):
        # home-and-home: the same two teams, the other one at home
        self.assertFalse(M.same_game(M.game_key("AHL: Marlies at Senators"), M.game_key("AHL: Senators at Marlies")))
        self.assertFalse(M.same_game(M.game_key("EuroCup: Team A - Team B"), M.game_key("EuroCup: Team B - Team A")))

    def test_titles_that_arent_games(self):
        for t in ("IIHF World Junior Countdown Show", "SportsCentre - Morning Edition", "Hockey Night at the Rink",
                  "NBA: Inside the NBA", "EuroCup: Team A - ", "Wednesday - ", "Tonight: A - B - C",
                  "Magazine: Best of the week - highlights of every game this season so far",
                  "Tennis: Wimbledon - Highlights", "F1: Grand Prix - Practice", "TSN: SportsCentre - Morning Edition"):
            self.assertIsNone(M.game_key(t), t)


class KeywordMatchup(unittest.TestCase):
    def test_renamed_replays_in_the_guide_are_skipped(self):
        # Rob's channel: each game live, then 1-3 times over the next 2 days
        items = guide(airing("c1", WED, "Live: EuroCup: Team A - Team B"),
                      airing("c1", datetime(2026, 12, 10, 10, 30), "European Cup: Team A - Team B"),
                      airing("c1", datetime(2026, 12, 11, 21, 45), "European Cup: Team A - Team B"))
        p = P.plan_rule(cup(), items, NOW)
        self.assertEqual(["c1"], kept(p))
        replays = [e for e in p.events if e.state == "replay"]
        self.assertEqual(2, len(replays))
        self.assertTrue(all("replay" in e.reason for e in replays), [e.reason for e in replays])

    def test_a_replay_is_the_second_chance(self):
        # the live one can't get the connection: its renamed replay records
        thu = datetime(2026, 12, 10, 10, 30)
        items = guide(airing("c1", WED, "Live: EuroCup: Team A - Team B"),
                      airing("c1", thu, "European Cup: Team A - Team B"))
        busy = P.Window(1, "c9", WED - timedelta(hours=1), WED + timedelta(hours=4), "Other game", priority=9)
        p = P.plan_rule(cup(), items, NOW)
        self.assertEqual("replay", p.events[1].state)
        P.fit([p], [busy], lambda pid: 1)
        rec = [e.best.airing.start for e in p.events if e.state == "record" and e.chosen is not None]
        self.assertEqual([thu], rec)

    def test_after_it_was_recorded_the_renamed_replay_is_skipped(self):
        done = [P.Recorded(datetime(2026, 12, 8, 16, 50), "Live: EuroCup: Team A - Team B", description="Basketball.",
                           channel_raw="Sport 2")]
        items = guide(airing("c2", datetime(2026, 12, 9, 13, 30), "European Cup: Team A - Team B"))
        p = P.plan_rule(cup(), items, NOW, None, done)
        self.assertEqual([], kept(p))
        self.assertIn("Team A - Team B", p.reruns[0].reason)

    def test_a_missed_first_showing_keeps_its_replay(self):
        done = [P.Recorded(datetime(2026, 12, 8, 16, 50), "Live: EuroCup: Team A - Team B", ok=False)]
        items = guide(airing("c2", datetime(2026, 12, 9, 13, 30), "European Cup: Team A - Team B"))
        self.assertEqual(["c2"], kept(P.plan_rule(cup(), items, NOW, None, done)))

    def test_what_still_records(self):
        done = [P.Recorded(datetime(2026, 12, 8, 16, 50), "Live: EuroCup: Team A - Team B")]
        for title, start in (("European Cup: Team A - Team C", datetime(2026, 12, 9, 13, 30)),     # other teams
                             ("European Cup: Team B - Team A", datetime(2026, 12, 9, 13, 30)),     # the return game
                             ("European Cup: Team A - Team B", datetime(2026, 12, 13, 18, 0)),     # 5 days on
                             ("Live: European Cup: Team A - Team B", datetime(2026, 12, 9, 13, 30)),
                             ("EuroCup Playoffs: Team A - Team B", datetime(2026, 12, 9, 13, 30)),
                             ("EuroCup Finals: Team A - Team B", datetime(2026, 12, 9, 13, 30))):
            items = guide(airing("c2", start, title))
            self.assertEqual(["c2"], kept(P.plan_rule(cup(), items, NOW, None, done)), title)
        items = guide(airing("c2", datetime(2026, 12, 9, 13, 30), "European Cup: Team A - Team B"))
        self.assertEqual(["c2"], kept(P.plan_rule(cup(skip_replays=False), items, NOW, None, done)))

    def test_a_booked_listing_isnt_undone(self):
        done = [P.Recorded(datetime(2026, 12, 8, 16, 50), "Live: EuroCup: Team A - Team B"),
                P.Recorded(datetime(2026, 12, 9, 13, 30), "European Cup: Team A - Team B", ok=False)]   # booked
        items = guide(airing("c2", datetime(2026, 12, 9, 13, 35), "European Cup: Team A - Team B"))
        self.assertEqual(["c2"], kept(P.plan_rule(cup(), items, NOW, None, done)))

    def test_the_next_game_of_a_series_records(self):
        sox = P.Rule(id=5, name="Red Sox", kind="keywords", terms=["Red Sox"])
        fri, sat, sun = (datetime(2026, 12, 11, 23, 0), datetime(2026, 12, 12, 23, 0),
                         datetime(2026, 12, 13, 17, 0))
        # each game its own description
        items = guide(*(airing(f"c{i + 1}", t, "MLB: Yankees at Red Sox", f"Game {i + 1} of 3.")
                        for i, t in enumerate((fri, sat, sun))))
        self.assertEqual(["c1", "c2", "c3"], kept(P.plan_rule(sox, items, NOW)))
        # one description for every game: it says nothing
        # (renamed, so only the teams match: the same title and description
        # is the older same-programme rule's)
        items = guide(airing("c1", fri, "MLB: Yankees at Red Sox", "MLB Baseball."),
                      airing("c2", sat, "MLB Baseball: Yankees at Red Sox", "MLB Baseball."),
                      airing("c3", sun + timedelta(days=1), "MLB: Red Sox at Orioles", "MLB Baseball."))
        self.assertEqual(["c1", "c2", "c3"], kept(P.plan_rule(sox, items, NOW)))

    def test_same_teams_another_description_records(self):
        done = [P.Recorded(datetime(2026, 12, 8, 16, 50), "Live: EuroCup: Team A - Team B", description="Round 5.")]
        items = guide(airing("c2", datetime(2026, 12, 9, 13, 30), "European Cup: Team A - Team B", "Round 6."))
        self.assertEqual(["c2"], kept(P.plan_rule(cup(), items, NOW, None, done)))

    def test_the_same_title_again_is_left_to_the_same_programme_rule(self):
        # a Test's days, a tournament's rounds: same title, same description;
        # the teams never make those replays of a recording
        r = P.Rule(id=6, name="England", kind="keywords", terms=["England"])
        done = [P.Recorded(datetime(2026, 12, 8, 10, 0), "Cricket: England v India",
                           description="Live coverage of the first Test from Lord's.")]
        items = guide(airing("c1", datetime(2026, 12, 9, 10, 0), "Cricket: England v India",
                             "Live coverage of the first Test from Lord's.", minutes=480))
        self.assertEqual(["c1"], kept(P.plan_rule(r, items, NOW, None, done)))

    def test_a_renamed_replays_own_replay_is_still_a_second_chance(self):
        thu, fri = datetime(2026, 12, 10, 10, 30), datetime(2026, 12, 11, 21, 45)
        items = guide(airing("c1", WED, "Live: EuroCup: Team A - Team B"),
                      airing("c1", thu, "European Cup: Team A - Team B"),
                      airing("c1", fri, "European Cup: Team A - Team B"))
        busy = [P.Window(1, "c9", WED - timedelta(hours=1), WED + timedelta(hours=4), "x", priority=9),
                P.Window(1, "c9", thu - timedelta(hours=1), thu + timedelta(hours=4), "y", priority=9)]
        p = P.plan_rule(cup(), items, NOW)
        P.fit([p], busy, lambda pid: 1)
        rec = [e.best.airing.start for e in p.events if e.state == "record" and e.chosen is not None]
        self.assertEqual([fri], rec)

    def test_an_event_slot_never_makes_the_regular_listing_a_replay(self):
        slot = airing("c1", datetime(2026, 12, 11, 18, 0), "EuroCup: Team A - Team B")
        slot.from_event = True
        items = guide(slot, airing("c2", datetime(2026, 12, 12, 18, 0), "European Cup: Team A - Team B"))
        self.assertIn("c2", kept(P.plan_rule(cup(), items, NOW)))

    def test_a_renamed_playoff_game_records(self):
        done = [P.Recorded(datetime(2026, 12, 8, 16, 50), "EuroCup Playoffs: Team A - Team B",
                           description="Basketball.")]
        items = guide(airing("c2", datetime(2026, 12, 10, 16, 50), "European Cup: Team A - Team B"))
        self.assertEqual(["c2"], kept(P.plan_rule(cup(), items, NOW, None, done)))

    def test_without_live_or_shown_before_it_records(self):
        # the teams and a description aren't enough on their own: "The
        # Yankees visit Fenway Park." is every game of the series
        sox = P.Rule(id=5, name="Red Sox", kind="keywords", terms=["Red Sox"])
        items = guide(airing("c1", datetime(2026, 12, 11, 23, 0), "MLB: Yankees at Red Sox", "The Yankees visit Fenway Park."),
                      airing("c2", datetime(2026, 12, 12, 23, 0), "MLB Baseball: Yankees at Red Sox",
                             "The Yankees visit Fenway Park."))
        self.assertEqual(["c1", "c2"], kept(P.plan_rule(sox, items, NOW)))
        # the guide marks the later one as shown before: a replay
        items[1].previously_shown = True
        self.assertEqual(["c1"], kept(P.plan_rule(sox, items, NOW)))

    def test_a_series_with_one_description_records_every_game(self):
        y = P.Rule(id=9, name="Yankees", kind="keywords", terms=["Yankees"])
        about = "The New York Yankees visit the Boston Red Sox at Fenway Park."
        items = guide(airing("c1", datetime(2026, 12, 11, 23, 10), "Live: MLB Baseball: Yankees at Red Sox", about),
                      airing("c2", datetime(2026, 12, 12, 20, 15), "MLB on FOX: Yankees at Red Sox", about),
                      airing("c3", datetime(2026, 12, 13, 17, 35), "Sunday Night Baseball: Yankees at Red Sox", about),
                      # the first channel marks its live games: the next one says "Live:" too
                      airing("c1", datetime(2026, 12, 14, 23, 10), "Live: MLB: Yankees at Red Sox", about))
        self.assertEqual(["c1", "c2", "c3", "c1"], kept(P.plan_rule(y, items, NOW)))

    def test_the_same_game_at_the_same_time_under_two_names_records_once(self):
        items = guide(airing("c1", WED, "Live: EuroCup: Team A - Team B"),
                      airing("c3", WED, "European Cup: Team A - Team B"))
        p = P.plan_rule(cup(), items, NOW)
        self.assertEqual(["c1"], kept(p))
        self.assertIn("the same game as", [e for e in p.events if e.state == "replay"][0].reason)

    def test_a_tournament_at_a_venue_isnt_a_game(self):
        self.assertIsNone(M.game_key("Golf: The Masters at Augusta"))
        r = P.Rule(id=8, name="Masters", kind="keywords", terms=["Masters"])
        items = guide(airing("c1", datetime(2026, 12, 10, 14, 0), "Live: Golf: The Masters at Augusta", "Coverage."),
                      airing("c2", datetime(2026, 12, 11, 14, 0), "PGA Golf: The Masters at Augusta", "Coverage."))
        self.assertEqual(["c1", "c2"], kept(P.plan_rule(r, items, NOW)))

    def test_team_rules_are_untouched(self):
        # a team rule has its own matchup check (leagues.json)
        r = P.Rule(id=7, name="Leafs", kind="team", league="nhl", team="tor")
        items = guide(airing("c1", WED, "NHL Hockey: Toronto Maple Leafs at Montreal Canadiens", "From Bell Centre."))
        self.assertEqual(1, len(P.plan_rule(r, items, NOW).events))


if __name__ == "__main__":
    unittest.main()
