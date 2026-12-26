"""A team rule's game that nothing records: the admins are told (#1041).

A team rule means "record every game", but it can only book what a guide
listing names. Seen 21 Dec: Capitals at Maple Leafs was on a streaming
service only in Canada, no channel in the guide had it, the rule booked
nothing and nobody knew until after the game. The team's schedule
(schedule.py) already knew about it.

After each scan (book.scan), for every rule that records a team with a
schedule source: a game starting within AHEAD, where the guide already
reaches past its start, with no booking row of that rule within GAME_NEAR
of it (booked, recording, covered, waiting, skipped, failed: anything but a
preview counts as "a channel has it") raises an admin alert. Admins only
(area "recordings", in admin_alerts.ADMIN_AREAS: no family line). Once per
game; it clears by itself when a booking appears ("It's booked now."), and
quietly when the game has started or the rule stopped recording.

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
    """How far the guide goes on the rule's channels (all channels when it has none)."""
    stops = [a.stop for a in items if not rule.channels or a.pool_key in rule.channels]
    return max(stops) if stops else None


def missing(rules: list, games: dict, taken: dict, items: list, now: datetime) -> list:
    """[(rule, game)]: games of rules that record with nothing booked near them.
    `games`: (league, team) → Schedule or None; `taken`: rule id → [start of
    each booking row that isn't a preview]. Pure."""
    out = []
    for r in rules:
        if r.kind != "team" or r.mode != "record":
            continue
        s = games.get((r.league, r.team))
        if s is None or not s.games:
            continue
        reach = _reach(r, items)
        if reach is None:
            continue
        starts = taken.get(r.id, ())
        for g in s.games:
            if not (now < g.start <= now + AHEAD) or not _wanted(r, g):
                continue
            if reach <= g.start + S.GAME_LATE:
                continue        # the guide doesn't have that time yet
            if any(abs(b - g.start) <= S.GAME_NEAR for b in starts):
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
    now (telling the admins), or whose game started or rule stopped recording
    (quietly)."""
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
    raised = sum(A.raise_alert(db, k, AREA, t, MESSAGE) for k, t in seen.items())
    cleared = 0
    for row in db.query(AdminAlert).filter(AdminAlert.active == True,  # noqa: E712
                                           AdminAlert.key.startswith(PREFIX)).all():
        if row.key in seen:
            continue
        try:
            rule_id, at = row.key[len(PREFIX):].split(":", 1)
            start, rule_id = datetime.strptime(at, "%Y-%m-%dT%H:%M"), int(rule_id)
        except ValueError:
            start, rule_id = now, None
        if rule_id in ids and start > now and any(abs(b - start) <= S.GAME_NEAR for b in taken.get(rule_id, ())):
            cleared += A.clear_alert(db, row.key, "It's booked now.", push=False)
        else:   # the game started, or the rule is off / in preview / gone: nothing to tell
            cleared += A.clear_alert(db, row.key, tell=False)
    return {"raised": raised, "cleared": cleared}
