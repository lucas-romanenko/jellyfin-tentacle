"""A team rule's game that nothing records: the admins are told (#1041).

A team rule means "record every game", but it can only book what a guide
listing names. Seen 21 Dec: Capitals at Maple Leafs was on a streaming
service only in Canada, no channel in the guide had it, the rule booked
nothing and nobody knew until after the game. The team's schedule
(schedule.py) already knew about it.

After each scan (book.scan), for every rule that records a team with a
schedule source: a game starting within AHEAD, where most channels' guide
already reaches past its start (_reach), with no booking row of that rule
for it (within GAME_NEAR, and no other game nearer to it: a double-header's
first game isn't the second's; booked, recording, covered, waiting, skipped,
failed: anything but a preview counts as "a channel has it") raises an admin
alert. Admins only
(area "recordings", in admin_alerts.ADMIN_AREAS: no family line). Once per
game, also when the guide goes away and comes back meanwhile; it clears by
itself when a booking appears ("It's booked now."), and quietly when the game
has started or left the schedule, or the rule stopped recording.

Rules in preview, keyword rules and leagues without a schedule stay quiet.
What gets booked doesn't change.
"""
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from services.recording_rules import schedule as S

logger = logging.getLogger(__name__)

AHEAD = timedelta(hours=24)
PREFIX = "recgame:"
AREA = "recordings"


def _key(rule_id: int, start: datetime) -> str:
    return f"{PREFIX}{rule_id}:{start:%Y-%m-%dT%H:%M}"


def _wanted(rule, g: S.Game) -> bool:
    """The rule's home/away choice: an away game of a "home" rule isn't missing."""
    if rule.home_away == "home":
        return g.home is not False
    if rule.home_away == "away":
        return g.home is not True
    return True


def _reach(rule, items: list) -> Optional[datetime]:
    """How far the guide goes on most of the rule's channels (all channels when
    it has none). Not the furthest one: a few channels' guides often run hours
    longer than the rest. And not an event channel's slot: that is made from the
    channel's name, and says nothing about how far the guide goes."""
    last: dict = {}
    for a in items:
        if not a.from_event and (not rule.channels or a.pool_key in rule.channels):
            last[a.pool_key] = max(a.stop, last.get(a.pool_key, a.stop))
    stops = sorted(last.values())
    return stops[(len(stops) - 1) // 2] if stops else None


def _has_booking(g: S.Game, s: S.Schedule, starts) -> bool:
    """One of the rule's bookings (their starts) is this game's."""
    return any(abs(b - g.start) <= S.GAME_NEAR
               and all(abs(b - g.start) <= abs(b - o.start) for o in s.games) for b in starts)


def _ahead(rule, s: Optional[S.Schedule], now: datetime) -> list:
    """The rule's games starting within AHEAD."""
    return [g for g in (s.games if s is not None else ()) if now < g.start <= now + AHEAD and _wanted(rule, g)]


def missing(rules: list, games: dict, taken: dict, items: list, now: datetime) -> list:
    """[(rule, game)]: games of rules that record with nothing booked near them.
    `games`: (league, team) → Schedule or None; `taken`: rule id → [start of
    each booking row that isn't a preview]. Pure."""
    out = []
    for r in rules:
        if r.kind != "team" or r.mode != "record":
            continue
        s = games.get((r.league, r.team))
        ahead = _ahead(r, s, now)
        reach = _reach(r, items) if ahead else None
        if reach is None:
            continue
        for g in ahead:
            if reach <= g.start + S.GAME_LATE:
                continue        # the guide doesn't have that time yet
            if _has_booking(g, s, taken.get(r.id, ())):
                continue
            out.append((r, g))
    return out


def _when(start: datetime, now: datetime) -> str:
    """ "today 2 pm", "tomorrow 7:30 pm", where the server is."""
    from datetime import timezone
    local = lambda dt: dt.replace(tzinfo=timezone.utc).astimezone().date()  # noqa: E731
    day = "today" if local(start) == local(now) else "tomorrow" if (local(start) - local(now)).days == 1 \
        else S._day(start)
    return f"{day} {S._time(start)}"


def _title(rule, g: S.Game, now: datetime) -> str:
    me = S._short(rule.league, rule.team, rule.name)
    them = S._short(rule.league, g.opponent, g.opponent_name) or "their opponent"
    return f"No recording set for {me} vs {them}, {_when(g.start, now)}"


MESSAGE = ("No channel in the guide has this game. It may be on a streaming service only, "
           "or on a channel that isn't switched on.")


def check(db: Session, rules: list, games: dict, items: list, now: datetime) -> dict:
    """Raise an alert per game nothing records; clear the ones that are booked
    now (telling the admins), or whose game started or left the schedule, or
    whose rule stopped recording (quietly)."""
    from models.database import AdminAlert, RecordingBooking
    from services import admin_alerts as A
    ids = [r.id for r in rules if r.kind == "team" and r.mode == "record"]
    taken: dict = {}
    if ids:
        for rule_id, start in db.query(RecordingBooking.rule_id, RecordingBooking.start).filter(
                RecordingBooking.rule_id.in_(ids), RecordingBooking.state != "preview",
                RecordingBooking.start >= now - S.GAME_NEAR,
                RecordingBooking.start <= now + AHEAD + S.GAME_NEAR).all():
            taken.setdefault(rule_id, []).append(start)
    seen = {}
    for r, g in missing(rules, games, taken, items, now):
        seen[_key(r.id, g.start)] = _title(r, g, now)
    booked, open_ = set(), set()        # games ahead with a booking; and without one
    for r in rules:
        if r.id in ids:
            sched = games.get((r.league, r.team))
            for g in _ahead(r, sched, now):
                (booked if _has_booking(g, sched, taken.get(r.id, ())) else open_).add(_key(r.id, g.start))
    raised = sum(A.raise_alert(db, k, AREA, t, MESSAGE) for k, t in seen.items())
    cleared = 0
    for row in db.query(AdminAlert).filter(AdminAlert.active == True,  # noqa: E712
                                           AdminAlert.key.startswith(PREFIX)).all():
        if row.key in seen or row.key in open_:
            continue        # (still nothing records it: a guide that shrank or went away doesn't end it)
        if row.key in booked:
            cleared += A.clear_alert(db, row.key, "It's booked now.", push=False)
        else:   # the game started or moved, or the rule is off / in preview / gone: nothing to tell
            cleared += A.clear_alert(db, row.key, tell=False)
    return {"raised": raised, "cleared": cleared}
