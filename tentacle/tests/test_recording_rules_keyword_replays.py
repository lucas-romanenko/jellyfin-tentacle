"""#917: a keyword rule with "Skip replays" recorded every replay once the
first showing had left the guide. The plan already calls a later showing of
the same programme (title without "Live:", and description) a replay while
both are in the guide; once the first has ended and gone, the next scan saw
a new programme and booked it (eight weeks of an "IIHF" rule: 39 replays out
of 65 recordings). Now a listing without "Live:" whose title and
description match a "Live:" one the rule recorded 1 h to 4 days before is a
replay. Nothing changes for a listing with no description, a guide that never
writes "Live:", a live listing, or with Skip replays off.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from services.recording_rules import guide as G
from services.recording_rules import plan as P

NOW = datetime(2026, 12, 9, 12, 0)
SHOW = "IIHF World Junior Countdown Show"
ABOUT = "A look ahead to the tournament."


def airing(key, start, title, description=ABOUT, minutes=120):
    return G.Airing(pool_key=key, channel=f"TSN {key[1:]}", channel_raw=f"TSN {key[1:]}", number=int(key[1:]),
                    start=start, stop=start + timedelta(minutes=minutes), title=title, description=description,
                    from_event=False, channel_id=int(key[1:]), provider_id=1)


def guide(*items):
    items = list(items)
    G.link_next(items)
    return items


def iihf(**kw):
    return P.Rule(id=3, name="IIHF", kind="keywords", terms=["IIHF"], **kw)


LIVE_AT = datetime(2026, 12, 8, 23, 0)     # recorded yesterday, gone from the guide


def recorded_live(**kw):
    return P.Recorded(LIVE_AT, f"Live: {SHOW}", description=ABOUT, channel_raw="TSN 2", **kw)


def kept(p):
    return [e.best.airing.pool_key for e in p.events if e.state != "replay"]


class KeywordReplayOfARecording(unittest.TestCase):
    def test_a_replay_of_what_was_recorded_is_skipped(self):
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 0), SHOW))
        p = P.plan_rule(iihf(), items, NOW, None, [recorded_live()])
        self.assertEqual([], kept(p))
        self.assertEqual(["c5"], [n.airing.pool_key for n in p.reruns])
        self.assertIn("replay", p.reruns[0].reason)
        self.assertIn("TSN 2", p.reruns[0].reason)

    def test_no_description_records(self):
        # "NHL Hockey" with nothing else can't tell tonight's game from a replay
        done = [P.Recorded(LIVE_AT, "Live: NHL Hockey", description="")]
        items = guide(airing("c5", datetime(2026, 12, 9, 23, 0), "NHL Hockey", ""))
        self.assertEqual(["c5"], kept(P.plan_rule(P.Rule(id=4, name="NHL", kind="keywords", terms=["NHL"]),
                                                  items, NOW, None, done)))

    def test_a_recording_without_live_doesnt_make_replays(self):
        # a guide that never writes "Live:": the next game may share the text
        done = [P.Recorded(LIVE_AT, SHOW, description=ABOUT)]
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 0), SHOW))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(), items, NOW, None, done)))

    def test_a_tournament_game_that_stopped_early_gets_its_replay(self):
        # games in one arena share a title and description: the last one
        # decides (B stopped early: its replay is its second chance)
        title, about = "Live: IIHF World Junior Championship", "From Rogers Place."
        done = [P.Recorded(datetime(2026, 12, 7, 19, 0), title, description=about),
                P.Recorded(datetime(2026, 12, 8, 19, 0), title, description=about, ok=False)]
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 0), "IIHF World Junior Championship", about))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(), items, NOW, None, done)))

    def test_after_the_second_chance_recorded_the_next_replay_is_skipped(self):
        done = [P.Recorded(LIVE_AT, f"Live: {SHOW}", description=ABOUT, ok=False),          # stopped early
                P.Recorded(LIVE_AT + timedelta(hours=6), SHOW, description=ABOUT)]           # its replay, recorded
        items = guide(airing("c5", LIVE_AT + timedelta(hours=30), SHOW))
        self.assertEqual([], kept(P.plan_rule(iihf(), items, NOW, None, done)))

    def test_a_replay_booked_already_and_moved_a_little_is_kept(self):
        done = [P.Recorded(LIVE_AT, f"Live: {SHOW}", description=ABOUT, ok=False),
                P.Recorded(datetime(2026, 12, 9, 14, 0), SHOW, description=ABOUT, ok=False)]  # booked, to come
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 5), SHOW))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(), items, NOW, None, done)))

    def test_without_skip_replays_it_records(self):
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 0), SHOW))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(skip_replays=False), items, NOW, None, [recorded_live()])))

    def test_a_live_listing_records(self):
        items = guide(airing("c2", datetime(2026, 12, 9, 23, 0), f"Live: {SHOW}"))
        self.assertEqual(["c2"], kept(P.plan_rule(iihf(), items, NOW, None, [recorded_live()])))

    def test_another_description_records(self):
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 0), SHOW, "Day two: Canada and Sweden."))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(), items, NOW, None, [recorded_live()])))

    def test_longer_than_four_days_later_records(self):
        items = guide(airing("c5", LIVE_AT + P.MATCHUP_WINDOW + timedelta(hours=1), SHOW))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(), items, NOW, None, [recorded_live()])))

    def test_the_recording_itself_is_not_its_own_replay(self):
        # the booking of the listing being planned is in what was recorded too
        start = datetime(2026, 12, 9, 14, 0)
        items = guide(airing("c5", start, SHOW))
        self.assertEqual(["c5"], kept(P.plan_rule(iihf(), items, NOW, None,
                                                  [P.Recorded(start, SHOW, description=ABOUT)])))


class History(unittest.TestCase):
    """What a keyword rule recorded comes from recording_bookings too."""

    def setUp(self):
        import test_recording_rules as T
        from models.database import RecordingRule, RecordingRuleTerm
        self.T = T
        self.db = T._db()
        self.addCleanup(self.db.close)
        self.rule = RecordingRule(name="IIHF", kind="keywords", pre_padding_minutes=5, post_padding_minutes=60,
                                  playoff_extra_minutes=0, mode="record", active=True, pregame_next=True,
                                  skip_replays=True)
        self.db.add(self.rule)
        self.db.commit()
        self.db.add(RecordingRuleTerm(rule_id=self.rule.id, term="IIHF", exclude=False))
        self.db.commit()

    def booking(self, state, start, title=f"Live: {SHOW}", key="c2", **kw):
        from models.database import RecordingBooking
        b = RecordingBooking(rule_id=self.rule.id, pool_key=key, start=start, stop=start + timedelta(hours=2),
                             state=state, title=title, description=ABOUT, channel_name="TSN 2", created_at=NOW,
                             attempts=0, pre_padding_seconds=300, post_padding_seconds=3600, **kw)
        self.db.add(b)
        self.db.commit()
        return b

    def test_which_bookings_count(self):
        from services.recording_rules import book as B
        self.booking("ended", datetime(2026, 12, 8, 0, 0), reason="Recorded")
        self.booking("ended", datetime(2026, 12, 8, 4, 0), reason="Stopped before its end in Jellyfin")
        self.booking("skipped", datetime(2026, 12, 8, 8, 0))
        self.booking("ended", datetime(2026, 12, 8, 2, 0), reason="Ended; Tentacle didn't see it record")
        self.booking("preview", datetime(2026, 12, 8, 6, 0))
        self.booking("booked", datetime(2026, 12, 9, 14, 0))     # still to come: it may move
        self.booking("ended", datetime(2026, 12, 1, 0, 0), reason="Recorded")    # longer ago than four days
        rule = B.load_rules(self.db)[0]
        got = [(r.start.hour, r.ok) for r in B.recorded(self.db, [rule], NOW).get(rule.id, [])]
        # stopped early or not seen recording make the replay the second
        # chance; skipped (someone said no) counts as decided; no previews
        self.assertEqual([(0, True), (2, False), (4, False), (8, True), (14, False)], got)

    def test_a_replay_booked_already_is_kept(self):
        from models.database import RecordingBooking
        from services.recording_rules import book as B
        self.booking("ended", LIVE_AT, reason="Recorded")
        slot = datetime(2026, 12, 9, 14, 0)
        self.booking("booked", slot, SHOW, key="c5", jellyfin_timer_id="t9")
        jf = self.T.FakeJellyfin([])
        jf.timers.append({"Id": "t9", "ProgramId": "p9", "ChannelId": "jf5", "Status": "New",
                          "StartDate": "2026-12-09T14:00:00.0000000Z", "EndDate": "2026-12-09T16:00:00.0000000Z"})
        items = guide(airing("c5", slot, SHOW))
        for name, value in (("channel_ids", lambda db, entries=None: ({"c5": "jf5"}, {"jf5": "c5"})),
                            ("notify", lambda: None)):
            pt = mock.patch.object(B, name, value)
            pt.start()
            self.addCleanup(pt.stop)
        with mock.patch("routers.livetv.provider_stream_limit", lambda db, p: 1):
            summary = B.scan(self.db, jf=jf, now=NOW, airings=items)
        # booked as the second chance (or before #917): never undone by it
        self.assertEqual(0, summary["cancelled"])
        self.assertEqual([], jf.writes)
        self.assertEqual(["ended", "booked"], [b.state for b in self.db.query(RecordingBooking)
                                               .order_by(RecordingBooking.start).all()])

    def test_a_missed_showing_is_kept_as_not_recorded(self):
        # a tournament game that waited for a connection: its row stays (as
        # not recorded) once it has left the guide, so its replay is its
        # second chance and not a replay of the day before's game
        from models.database import RecordingBooking
        from services.recording_rules import book as B
        self.booking("waiting", LIVE_AT, reason="Waiting: the provider's connection is in use then")
        for name, value in (("channel_ids", lambda db, entries=None: ({}, {})), ("notify", lambda: None)):
            pt = mock.patch.object(B, name, value)
            pt.start()
            self.addCleanup(pt.stop)
        with mock.patch("routers.livetv.provider_stream_limit", lambda db, p: 1):
            B.scan(self.db, jf=self.T.FakeJellyfin([]), now=NOW, airings=[])
        row = self.db.query(RecordingBooking).one()
        self.assertEqual("failed", row.state)
        self.assertEqual("Not recorded: the provider's connection is in use then", row.reason)
        rule = B.load_rules(self.db)[0]
        self.assertEqual([False], [r.ok for r in B.recorded(self.db, [rule], NOW)[rule.id]])

    def test_a_new_replay_isnt_booked(self):
        from models.database import RecordingBooking
        from services.recording_rules import book as B
        self.booking("ended", LIVE_AT, reason="Recorded")
        items = guide(airing("c5", datetime(2026, 12, 9, 14, 0), SHOW))
        rule = B.load_rules(self.db)[0]
        p = P.plan_rule(rule, items, NOW, None, B.recorded(self.db, [rule], NOW).get(rule.id, ()))
        self.assertEqual([], kept(p))


if __name__ == "__main__":
    unittest.main()
