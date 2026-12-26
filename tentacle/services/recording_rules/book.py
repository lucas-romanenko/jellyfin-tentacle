"""Turns the plan into Jellyfin recordings, and keeps recording_bookings
true to what Jellyfin has.

Jellyfin stays the recorder: a rule that records gets ordinary one-off
timers, made exactly as Jellyfin's own Record button makes them
(GET /LiveTv/Timers/Defaults?programId=, then POST /LiveTv/Timers) with the
rule's padding. Only timers Tentacle made (their ids are in
recording_bookings) are ever cancelled, and only before they start. Timers
people set themselves count for connections and duplicates ("covered") and
are never touched. A rule in preview writes nothing to Jellyfin.

One scan at a time (_lock). It runs every SCAN_MINUTES, a few seconds after
a rule changes, and after the guide is refreshed.
"""
import logging
import threading
from datetime import datetime, timedelta
from typing import Optional

import requests
from sqlalchemy.orm import Session

from models.database import (Provider, RecordingBooking, RecordingBookingEvent, RecordingRule,
                             RecordingRuleChannel, RecordingRuleTerm, SessionLocal, TentacleUser)
from services.recording_rules import guide as G
from services.recording_rules import plan as P

logger = logging.getLogger(__name__)

SCAN_MINUTES = 30
TOLERANCE = timedelta(seconds=120)      # the same start, written another way or a minute off
ACTIVE = ("booked", "recording", "covered")
_lock = threading.Lock()
_timer: Optional[threading.Timer] = None
_timer_lock = threading.Lock()
_last: dict = {"at": None, "summary": None, "error": None}


# ── Rules from the database ─────────────────────────────────────────────────

def rule_of(row: RecordingRule, terms: list, channels: list) -> P.Rule:
    return P.Rule(
        id=row.id, name=row.name, kind=row.kind or "team", league=row.league, team=row.team,
        home_away=row.home_away or "both",
        terms=[t.term for t in terms if not t.exclude], excludes=[t.term for t in terms if t.exclude],
        match_all=bool(row.match_all), search_description=bool(row.search_description),
        min_minutes=row.min_minutes, pre_padding_minutes=int(row.pre_padding_minutes or 0),
        post_padding_minutes=int(row.post_padding_minutes or 0),
        playoff_extra_minutes=int(row.playoff_extra_minutes or 0),
        pregame_next=bool(row.pregame_next), skip_replays=bool(row.skip_replays),
        channels={c.pool_key for c in channels}, priority=int(row.priority or 0), mode=row.mode or "preview")


def load_rules(db: Session, only_active: bool = True) -> list:
    q = db.query(RecordingRule)
    if only_active:
        q = q.filter(RecordingRule.active == True)  # noqa: E712
    rows = q.order_by(RecordingRule.id).all()
    ids = [r.id for r in rows]
    terms, chans = {}, {}
    if ids:
        for t in db.query(RecordingRuleTerm).filter(RecordingRuleTerm.rule_id.in_(ids)).all():
            terms.setdefault(t.rule_id, []).append(t)
        for c in db.query(RecordingRuleChannel).filter(RecordingRuleChannel.rule_id.in_(ids)).all():
            chans.setdefault(c.rule_id, []).append(c)
    return [rule_of(r, terms.get(r.id, []), chans.get(r.id, [])) for r in rows]


# What a rule recorded or booked (a later showing of the same game is a
# rerun): booked, recording, ended and covered (someone's own timer records
# it); a rule in preview, what it would have recorded. Not skipped (someone
# said no), waiting, failed or lost: nothing records those.
RECORDED = ("booked", "recording", "ended", "covered")


STOPPED_EARLY = "Stopped before its end in Jellyfin"
RECORDED_REASON = "Recorded"
NOT_SEEN = "Ended; Tentacle didn't see it record"
SET_THERE = "Recorded by Jellyfin (set there)"


def surely_recorded(b: RecordingBooking) -> bool:
    """Seen recording (or Jellyfin's own timer): not ended early, not ended
    unseen."""
    return b.state in ("booked", "recording", "covered") or (
        b.state == "ended" and b.reason in (RECORDED_REASON, SET_THERE))


def recorded(db: Session, rules: list, now: datetime) -> dict:
    """rule id → [plan.Recorded]: a team rule's games since MATCHUP_WINDOW
    ago; a keyword rule's bookings then (#917: a later showing of a "Live:"
    programme it recorded is a replay once the first has left the guide),
    each with `ok` (it surely recorded; a row that stopped early, waited or
    was skipped makes its replay the second chance)."""
    mine = {r.id: r for r in rules if r.kind in ("team", "keywords")}
    if not mine:
        return {}
    since = now - P.MATCHUP_WINDOW - P.TEAM_WINDOW
    out: dict = {}
    for b in db.query(RecordingBooking).filter(RecordingBooking.rule_id.in_(list(mine)),
                                               RecordingBooking.start >= since).order_by(RecordingBooking.start):
        rule = mine[b.rule_id]
        if rule.kind == "keywords":
            if b.state == "preview":
                continue    # its row goes once the listing leaves the guide
            # skipped: someone said no to the programme, its replay too
            ok = b.start <= now and (surely_recorded(b) or b.state == "skipped")
        elif b.state in RECORDED or (b.state == "preview" and rule.mode != "record"):
            ok = True
        else:
            continue
        out.setdefault(b.rule_id, []).append(P.Recorded(
            b.start, b.title or "", b.sub_title or "", b.description or "", b.channel_name or "",
            bool(b.from_event), ok=ok))
    return out


# ── Jellyfin ────────────────────────────────────────────────────────────────

def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse(value) -> Optional[datetime]:
    try:
        return datetime.strptime((value or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return None


def _same_start(a: Optional[datetime], b: Optional[datetime]) -> bool:
    return a is not None and b is not None and abs(a - b) <= TOLERANCE


def channel_ids(db: Session, entries: Optional[list] = None) -> tuple:
    """(pool key -> Jellyfin channel item id, Jellyfin id -> pool key) for the
    lineup tuner, old keys (aliases) included in the reverse map."""
    from services import livetv_lineups as L
    from services import livetv_tuners as T
    url = T.all_tuner_url(db)
    if not url:
        return {}, {}
    entries = L.lineup(db) if entries is None else entries
    back = L.item_ids_for(url, entries)
    try:
        back.update({k: v for k, v in L.alias_item_ids_for(url, L.final_aliases(db, entries)).items()
                     if k not in back})
    except Exception as e:
        logger.debug(f"[Recordings] aliases: {e}")
    fwd = {}
    for jid, key in back.items():
        fwd.setdefault(key, jid)
    for jid, key in L.item_ids_for(url, entries).items():
        fwd[key] = jid
    return fwd, back


def _timers(jf) -> list:
    return (jf.get("/LiveTv/Timers") or {}).get("Items") or []


def _held(timers: list, ours: set, key_of: dict, provider_of: dict, now: datetime) -> list:
    """Connection windows of recordings Tentacle didn't make."""
    out = []
    for t in timers:
        if t.get("Id") in ours or t.get("Status") not in ("New", "InProgress"):
            continue
        key = key_of.get((t.get("ChannelId") or "").replace("-", ""))
        start, stop = _parse(t.get("StartDate")), _parse(t.get("EndDate"))
        if not key or start is None or stop is None:
            continue
        s = start - timedelta(seconds=float(t.get("PrePaddingSeconds") or 0))
        e = stop + timedelta(seconds=float(t.get("PostPaddingSeconds") or 0))
        if e > now:
            out.append(P.Window(provider_of.get(key), key, s, e, t.get("Name") or "", end=stop))
    return out


# ── The scan ────────────────────────────────────────────────────────────────

def scan(db: Session, jf=None, now: Optional[datetime] = None, airings: Optional[list] = None) -> dict:
    """Plan every active rule and bring recording_bookings (and, for rules
    that record, Jellyfin) in line. Returns counts."""
    from services import livetv_tuners as T
    now = now or datetime.utcnow()
    airings_given = airings is not None
    with _lock:
        rules = load_rules(db)
        jf = jf if jf is not None else T.jellyfin_for(db)
        items = G.airings(db, now) if airings is None else airings
        fwd, back = channel_ids(db) if jf is not None else ({}, {})
        timers, timers_known = [], False
        if jf is not None:
            try:
                timers, timers_known = _timers(jf), True
            except requests.RequestException as e:
                logger.info(f"[Recordings] Jellyfin's recordings not read: {e}")
        summary = {"rules": len(rules), "listings": len(items), "booked": 0, "preview": 0, "waiting": 0,
                   "covered": 0, "cancelled": 0, "changed": False}
        if timers_known:
            # before the plan: a booking whose timer went with its moved listing
            # must not count as the recording its new listing would repeat
            _reconcile(db, timers, now, summary, items)
        provider_of = {a.pool_key: a.provider_id for a in items}
        ours = {b.jellyfin_timer_id for b in db.query(RecordingBooking.jellyfin_timer_id)
                .filter(RecordingBooking.jellyfin_timer_id.isnot(None)).all()}
        held = _held(timers, ours, back, provider_of, now)
        limits: dict = {}

        def limit_of(pid):
            if pid not in limits:
                from routers.livetv import provider_stream_limit
                limits[pid] = provider_stream_limit(db, db.get(Provider, pid) if pid else None)
            return limits[pid]

        from services.recording_rules import schedule as S
        games = S.for_rules(rules)
        done = recorded(db, rules, now)
        plans = [P.plan_rule(r, items, now, games.get((r.league, r.team)), done.get(r.id, ()))
                 for r in rules]
        _set_aside(db, plans)
        fit_plans(plans, held, limit_of)
        # Rules gone, off or back in preview: their own upcoming timers are
        # cancelled first (history kept), then the plan is written.
        if jf is not None and timers_known:
            _cancel_orphans(db, jf, {r.id for r in rules if r.mode == "record"}, now, summary)
        for p in plans:
            try:
                _apply(db, p, jf, timers if timers_known else None, fwd, back, now, summary)
            except Exception as e:   # one rule's failure never starves the others
                db.rollback()
                logger.exception(f"[Recordings] rule {p.rule.id} ({p.rule.name}): {e}")
        if jf is not None and timers_known:
            _give_way(db, plans, jf, now, summary)
            _keep_end(db, jf, timers, now, summary)
        db.commit()
        if jf is not None and timers_known:
            try:    # a team rule's game nothing records: the admins are told (#1041)
                from services.recording_rules import unbooked
                unbooked.check(db, rules, games, items, now)
            except Exception as e:
                db.rollback()
                logger.warning(f"[Recordings] unbooked games not checked: {e}")
        _last.update(at=now, summary=summary, error=None)
        if not airings_given:
            again = next_change(db, now)
            if _due_not_open(db, now):      # Jellyfin gives up soon: see _reconcile
                again = min(again or now + RETRIES_OVER, now + RETRIES_OVER)
            _look_again_at(again, now)
        if summary["changed"]:
            notify()
        return summary


def fit_plans(plans: list, held: list, limit_of) -> None:
    """Connections: rules that record first (together, by priority); then
    each rule in preview on its own against what is really booked, so
    previews show what would happen if switched on without blocking each
    other or a rule that records."""
    taken = P.fit([p for p in plans if p.rule.mode == "record"], held, limit_of)
    for p in plans:
        if p.rule.mode != "record":
            P.fit([p], taken, limit_of)


def _covering(timers: Optional[list], jid: Optional[str], start: datetime, ours: set,
              stop: Optional[datetime] = None) -> Optional[dict]:
    """A timer someone else set on this channel at this start, or one made by
    hand (no programme) that spans it."""
    for t in timers or []:
        if t.get("Id") in ours or t.get("Status") not in ("New", "InProgress"):
            continue
        if jid is None or (t.get("ChannelId") or "").replace("-", "") != jid:
            continue
        begins, ends = _parse(t.get("StartDate")), _parse(t.get("EndDate"))
        if _same_start(begins, start):
            return t
        if not t.get("ProgramId") and stop and begins and ends and begins <= start and stop - TOLERANCE <= ends:
            return t
    return None


def _apply(db: Session, p: P.RulePlan, jf, timers, fwd: dict, back: dict, now: datetime, summary: dict) -> None:
    rule = p.rule
    existing = {(b.pool_key, b.start): b for b in
                db.query(RecordingBooking).filter(RecordingBooking.rule_id == rule.id).all()}
    ours = {b.jellyfin_timer_id for b in existing.values() if b.jellyfin_timer_id}
    keep = set()
    for ev in p.events:
        if ev.state == "replay":
            continue
        # A booking this rule already has for the same game stays the one: the
        # same listing, or another listing of it (a team plays one game at a
        # time; words: the same programme at about the same time). Seen live:
        # once the booked channel's listing had ended (the recording still in
        # its padding), the game's event-channel slot was booked as well.
        # One exception: a slot still to come gives way to a regular
        # channel's listing of the game (_slot_gives_way).
        held = _held_booking(rule, ev, existing)
        opt = ev.options[ev.chosen] if ev.chosen is not None else ev.best
        gives_way = held is not None and _slot_gives_way(rule, ev, opt, held, jf, timers, now)
        if held is not None:
            keep.add((held.pool_key, held.start))
            if not gives_way:       # (a better rule's game may take its connection: _give_way)
                continue
        # Someone set this game to record in Jellyfin, maybe on another of the
        # channels that show it: that is the recording, never a second one.
        opt = next((o for o in [opt] + ev.options
                    if _covering(timers, fwd.get(o.airing.pool_key), o.airing.start, ours, o.airing.stop)), opt)
        a = opt.airing
        if a.from_event and _stale_slot(a, existing):
            continue
        key = (a.pool_key, a.start)
        keep.add(key)
        row = existing.get(key)
        if row is None:
            row = RecordingBooking(rule_id=rule.id, pool_key=a.pool_key, start=a.start, stop=a.stop,
                                   created_at=now, attempts=0)
            db.add(row)
            existing[key] = row
        pre, post = P.padding(rule, a)
        before = (row.state, row.reason, row.stop, row.title, row.channel_name)
        row.stop, row.channel_name, row.title = a.stop, a.channel, a.title
        row.sub_title, row.description, row.from_event = a.sub_title or None, a.description or None, a.from_event
        row.why = (opt.why + (f" ({ev.reason})" if ev.reason and ev.state == "record" else ""))[:250]
        row.pre_padding_seconds, row.post_padding_seconds = pre, post
        row.jellyfin_channel_id = fwd.get(a.pool_key)
        if rule.mode != "record":
            row.state = "preview"
            row.reason = ev.reason if ev.state == "waiting" else "Preview: would record this"
            summary["preview"] += 1
        elif ev.state == "waiting":
            row.state, row.reason = "waiting", ev.reason
            summary["waiting"] += 1
        elif a.from_event and a.start - now > EVENT_SLOT_AHEAD:
            row.state = "waiting"
            row.reason = (f"An event channel's slot names only a time: booked from {EVENT_SLOT_AHEAD_HOURS} "
                          f"hours before it, when its date is sure")
            summary["waiting"] += 1
        else:
            cover = _covering(timers, row.jellyfin_channel_id, a.start, ours, a.stop)
            if cover is not None:
                row.state, row.reason = "covered", "Already set to record in Jellyfin"
                summary["covered"] += 1
            elif jf is not None and timers is not None and (row.next_attempt_at is None or row.next_attempt_at <= now):
                _book(db, jf, row, rule, now, summary)
        if gives_way and row.state in ("booked", "covered"):
            # The regular channel has it now: only then is the slot's timer
            # cancelled. Never two timers for one game: when the slot's can't
            # be cancelled, the new one is taken back and the slot stays.
            why = f"{a.channel} has the game in its guide: recorded there, not on the event channel's slot"
            if cancel(db, jf, held, "scan", why, now):
                keep.discard((held.pool_key, held.start))
                existing.pop((held.pool_key, held.start), None)
                summary["cancelled"] += 1
            elif row.state == "booked" and cancel(db, jf, row, "scan", "the event channel's slot couldn't be "
                                                                      "cancelled: it stays the recording", now):
                keep.discard(key)
                existing.pop(key, None)
                summary["booked"] -= 1
                continue
            summary["changed"] = True
        row.updated_at = now
        if before != (row.state, row.reason, row.stop, row.title, row.channel_name):
            summary["changed"] = True
    # A booked listing the team's schedule now says is a rerun (booked before
    # the schedule was known): its timer is cancelled and the row goes.
    for n in p.reruns:
        key = (n.airing.pool_key, n.airing.start)
        row = existing.get(key)
        if row is not None and key not in keep and row.state == "booked" and jf is not None:
            if cancel(db, jf, row, "scan", n.reason, now):
                existing.pop(key, None)
                summary["cancelled"] += 1
                summary["changed"] = True
    # What the plan no longer wants: a preview or waiting row goes; a booked
    # one stays (a guide that lost the listing must never cancel a recording:
    # Jellyfin itself drops a one-off whose programme left its guide).
    for key, row in list(existing.items()):
        if key in keep:
            continue
        if rule.kind == "keywords" and row.state in ("waiting", "failed", "lost") and row.stop <= now:
            # (#917) kept as not recorded: a replay of a programme the rule
            # last missed is its second chance, not a replay of an earlier one
            # with the same title and description (a tournament's games)
            if row.state != "failed" or not (row.reason or "").startswith("Not recorded"):
                cause = (row.reason or "no connection was free").split(";")[0].removeprefix("Waiting: ")
                row.state, row.reason = "failed", f"Not recorded: {cause}"[:250]
                summary["changed"] = True
            continue
        if row.state in ("preview", "waiting", "failed", "lost") and row.stop > now - timedelta(hours=1):
            db.delete(row)
            summary["changed"] = True
    db.flush()


# Event and pay-per-view channels name a time without a date ("NHL | 01 -
# 8pm Canadiens at Blackhawks"); the guide puts it at the next such time. A
# slot still named after a game that has been played moves to the next day,
# and a Sunday game named on Friday lands on Saturday. So a slot is booked
# only this close to its start, and never when it repeats one this rule had
# a day earlier (seen 24 Oct: tomorrow 8pm "Canadiens at Blackhawks").
EVENT_SLOT_AHEAD_HOURS = 6
EVENT_SLOT_AHEAD = timedelta(hours=EVENT_SLOT_AHEAD_HOURS)


def _stale_slot(a, existing: dict) -> bool:
    """The same event channel, the same name, about a day after a booking of
    it: the slot's name outlived its event."""
    day = timedelta(hours=24)
    for b in existing.values():
        if b.pool_key == a.pool_key and (b.title or "") == (a.title or "") \
                and abs((a.start - b.start) - day) <= timedelta(hours=2) and b.state != "waiting" \
                and not (b.state == "failed" and (b.reason or "").startswith("Not recorded")):
            return True
    return False


def _slot_gives_way(rule: P.Rule, ev: P.Event, opt, held: RecordingBooking, jf, timers,
                    now: datetime) -> bool:
    """A game booked on an event channel's slot moves to a regular channel's
    listing of it that the guide has brought since, while the slot's
    recording is still to come. The plan puts a regular channel first (its
    name says what it carries; a slot's name is only what the provider means
    to put there), but a booking held on to the first choice: seen 12 Dec,
    the guide of the provider's regular channels had run out when the slot
    "Golden Knights @ Maple Leafs" was booked, and the slot carried another
    game for the first half hour. Only a booking Tentacle made gives way,
    before its padding starts: never a recording that runs, a showing
    skipped or a timer someone set."""
    if rule.mode != "record" or ev.state != "record" or opt is None or opt.airing.from_event:
        return False
    if not held.from_event or held.state != "booked" or not held.jellyfin_timer_id:
        return False
    if jf is None or timers is None:
        return False
    starts = held.start - timedelta(seconds=held.pre_padding_seconds or 0)
    return starts - TOLERANCE > now


def _bookings(db: Session, rule_id: int) -> dict:
    return {(b.pool_key, b.start): b for b in
            db.query(RecordingBooking).filter(RecordingBooking.rule_id == rule_id).all()}


def _set_aside(db: Session, plans: list) -> None:
    """A game someone skipped, or whose recording is over (stopped in
    Jellyfin), is still in the guide, but _apply won't book it again: it
    takes no connection from another rule's game."""
    for p in plans:
        if p.rule.mode != "record":
            continue
        existing = _bookings(db, p.rule.id)
        for ev in p.events:
            b = _held_booking(p.rule, ev, existing) if ev.state != "replay" else None
            ev.off = b is not None and b.state in ("skipped", "ended")


def _give_way(db: Session, plans: list, jf, now: datetime, summary: dict) -> None:
    """A game a rule booked whose connection a higher-priority rule's game
    has taken since (#1074: the Leafs game listed after the Raptors game was
    booked). Both timers would stay, and the one that starts first keeps the
    connection, so the booking's timer is cancelled and it shows as waiting.
    Only once the better game is set in Jellyfin (every rule has made its
    bookings by now): one that Jellyfin's guide doesn't have or that it
    refused would leave neither recorded. Only Tentacle's own timer, before
    it starts (cancel() checks that)."""
    for p in plans:
        events = [e for e in p.events if e.state == "waiting" and e.outranked] if p.rule.mode == "record" else []
        existing = _bookings(db, p.rule.id) if events else {}
        for ev in events:
            held = _held_booking(p.rule, ev, existing)
            if held is None or held.state != "booked" or not held.jellyfin_timer_id:
                continue
            if sum(_is_set(db, w) for w in ev.busy) < ev.limit:
                continue
            if cancel(db, jf, held, "scan", ev.reason, now, state="waiting"):
                held.updated_at = now
                summary["waiting"] += 1
                summary["changed"] = True


def _keep_end(db: Session, jf, timers: list, now: datetime, summary: dict) -> None:
    """A booked recording never ends earlier than it did when it was booked.
    Jellyfin moves a timer's end with the guide and keeps its padding, so a
    guide that shortens a game's slot after the booking cuts the game's end
    (seen 24 Oct: two basketball games' 2.5 h slots became 30 and 60 minutes on
    the day, both recordings stopped in the last quarter). The after-padding of
    Tentacle's own timer gets the missing time, before the recording starts
    (Jellyfin takes no change later), and goes back when the guide does. A
    padding someone changed in Jellyfin is left as it is."""
    by_id = {t.get("Id"): t for t in timers if t.get("Status") == "New"}
    for row in db.query(RecordingBooking).filter(RecordingBooking.state == "booked").all():
        t = by_id.get(row.jellyfin_timer_id) if row.jellyfin_timer_id else None
        end = _parse(t.get("EndDate")) if t else None
        if end is None or row.start - timedelta(seconds=row.pre_padding_seconds or 0) <= now:
            continue
        has, rule_s = int(t.get("PostPaddingSeconds") or 0), row.post_padding_seconds or 0
        missing = row.stop - end
        want = rule_s + (int(missing.total_seconds()) if missing > TOLERANCE else 0)
        if want == has or (has != rule_s and has != _last_padding(db, row)):
            continue
        try:
            jf.post(f"/LiveTv/Timers/{row.jellyfin_timer_id}",
                    dict(t, PostPaddingSeconds=want, IsPostPaddingRequired=True))
        except requests.RequestException as e:
            journal(db, row, "jellyfin", "refused", str(e)[:200], _status(e))
            continue
        journal(db, row, "scan", "padding", f"{want} s after the end: the guide ends it at {_iso(end)}, "
                                            f"booked to {_iso(row.stop)}")
        summary["changed"] = True


def _last_padding(db: Session, row: RecordingBooking) -> Optional[int]:
    """The after-padding Tentacle last gave this booking's timer (_keep_end)."""
    ev = (db.query(RecordingBookingEvent).filter(RecordingBookingEvent.booking_id == row.id,
                                                 RecordingBookingEvent.action == "padding")
          .order_by(RecordingBookingEvent.id.desc()).first())
    head = (ev.detail or "").split(" ", 1)[0] if ev is not None else ""
    return int(head) if head.isdigit() else None


def _is_set(db: Session, w: P.Window) -> bool:
    """The recording that takes this window is set in Jellyfin."""
    if w.event is None:
        return True         # not a rule's: it was read from Jellyfin's timers
    b = _held_booking(w.event.rule, w.event, _bookings(db, w.event.rule.id))
    return b is not None and b.state in ACTIVE


def _held_booking(rule: P.Rule, ev: P.Event, existing: dict) -> Optional[RecordingBooking]:
    from services.recording_rules import match as M
    for o in ev.options:
        b = existing.get((o.airing.pool_key, o.airing.start))
        if b is not None and b.state in ACTIVE + ("skipped", "ended"):
            return b
    same_game = rule.kind in ("team", "series")
    window = P.TEAM_WINDOW if same_game else P.GAME_WINDOW
    idents = {M.identity(o.airing.title, o.airing.description) for o in ev.options}
    for b in existing.values():
        if b.state not in ACTIVE + ("skipped", "ended"):
            continue
        if any(abs(b.start - o.airing.start) <= window for o in ev.options) and (
                same_game or M.identity(b.title, b.description) in idents):
            return b
    return None


def journal(db: Session, row: Optional[RecordingBooking], actor: str, action: str, detail: str = "",
            status: Optional[int] = None) -> RecordingBookingEvent:
    ev = RecordingBookingEvent(booking_id=row.id if row is not None else None, at=datetime.utcnow(),
                               actor=actor, action=action, detail=(detail or "")[:500], http_status=status)
    db.add(ev)
    db.commit()     # before the write it describes
    return ev


def _book(db: Session, jf, row: RecordingBooking, rule: P.Rule, now: datetime, summary: dict) -> None:
    """One Jellyfin timer for this airing, made like the Record button makes it."""
    jid = row.jellyfin_channel_id
    if not jid:
        row.state, row.reason = "waiting", "This channel isn't in Jellyfin's guide yet"
        return
    try:
        progs = (jf.get("/LiveTv/Programs", channelIds=jid, minStartDate=_iso(row.start - TOLERANCE),
                        maxStartDate=_iso(row.start + TOLERANCE), limit=5) or {}).get("Items") or []
    except requests.RequestException as e:
        row.state, row.reason = "waiting", f"Jellyfin's guide couldn't be read ({_status(e) or 'no answer'})"
        return
    prog = next((x for x in progs if _same_start(_parse(x.get("StartDate")), row.start)), None)
    if prog is None:
        row.state, row.reason = "waiting", "Not in Jellyfin's guide yet: booked after its next guide refresh"
        return
    try:
        timer = jf.get("/LiveTv/Timers/Defaults", programId=prog["Id"]) or {}
    except requests.RequestException as e:
        if _status(e) != 500:
            row.state, row.reason = "waiting", f"Jellyfin didn't answer ({_status(e) or 'no answer'})"
            return
        # 10.11 answers 500 for a programme that is already on: the timer by hand
        timer = {"ChannelId": prog.get("ChannelId") or jid, "ProgramId": prog["Id"], "Name": prog.get("Name"),
                 "Overview": prog.get("Overview"), "StartDate": prog.get("StartDate"), "EndDate": prog.get("EndDate"),
                 "ServiceName": "Emby", "KeepUntil": "UntilDeleted"}
    timer.update({"PrePaddingSeconds": row.pre_padding_seconds or 0, "PostPaddingSeconds": row.post_padding_seconds or 0,
                  "IsPrePaddingRequired": True, "IsPostPaddingRequired": True, "Priority": rule.priority})
    if row.id is None:
        db.flush()
    journal(db, row, "scan", "book", f"{row.title} on {row.channel_name} at {_iso(row.start)}")
    row.attempts = (row.attempts or 0) + 1
    try:
        jf.post("/LiveTv/Timers", timer)
    except requests.RequestException as e:
        code = _status(e)
        journal(db, row, "jellyfin", "refused", str(e)[:200], code)
        if code == 400:
            # 10.11: a timer for this programme already exists (someone's own)
            row.state, row.reason = "covered", "Already set to record in Jellyfin"
            return
        row.state = "failed"
        row.reason = f"Jellyfin refused it ({code or 'no answer'}); trying again later"
        row.next_attempt_at = now + timedelta(minutes=min(240, 10 * 2 ** min(row.attempts, 5)))
        return
    # POST returns no body: the new timer's id is looked up.
    tid = None
    try:
        for t in _timers(jf):
            if t.get("ProgramId") == prog["Id"] or (
                    (t.get("ChannelId") or "").replace("-", "") == jid and _same_start(_parse(t.get("StartDate")), row.start)):
                tid = t.get("Id")
                break
    except requests.RequestException:
        pass
    row.jellyfin_timer_id, row.jellyfin_program_id = tid, prog["Id"]
    row.state, row.reason, row.next_attempt_at = "booked", "Set to record in Jellyfin", None
    summary["booked"] += 1
    summary["changed"] = True
    journal(db, row, "jellyfin", "booked", f"timer {tid}", 204)


def _status(e) -> Optional[int]:
    r = getattr(e, "response", None)
    return getattr(r, "status_code", None)


def _moved_away(row: RecordingBooking, items: list) -> bool:
    """The guide lists this booking's programme at another time on its channel,
    and no longer at the booked one: the game was moved."""
    from services.recording_rules import match as M
    title = M.fold(M.strip_prefix(row.title))
    starts = [a.start for a in items if a.pool_key == row.pool_key and M.fold(M.strip_prefix(a.title)) == title]
    return bool(starts) and not any(_same_start(s, row.start) for s in starts)


def _reconcile(db: Session, timers: list, now: datetime, summary: dict, items: list = ()) -> None:
    """Each booking with a Jellyfin timer: recording now, still set, ended,
    or gone before its start (lost: booked again by the scan). `items`: the
    guide's listings, to tell a moved game from a recording that stopped."""
    by_id = {t.get("Id"): t for t in timers}
    rows = db.query(RecordingBooking).filter(RecordingBooking.state.in_(("booked", "recording", "covered"))).all()
    for row in rows:
        pre = timedelta(seconds=row.pre_padding_seconds or 0)
        post = timedelta(seconds=row.post_padding_seconds or 0)
        before = row.state
        if row.state == "covered":
            if row.stop + post <= now:
                row.state, row.reason = "ended", SET_THERE
            elif _covering(timers, row.jellyfin_channel_id, row.start, set(), row.stop) is None:
                row.state, row.reason = "waiting", "The recording set in Jellyfin was cancelled"
            continue
        t = by_id.get(row.jellyfin_timer_id) if row.jellyfin_timer_id else None
        if t is None and row.jellyfin_channel_id:
            # Moved by a lineup change, or re-made by Jellyfin: same channel, same start.
            t = next((x for x in timers if (x.get("ChannelId") or "").replace("-", "") == row.jellyfin_channel_id
                      and _same_start(_parse(x.get("StartDate")), row.start)
                      and x.get("Id") not in {r.jellyfin_timer_id for r in rows if r is not row}), None)
            if t is not None and row.jellyfin_timer_id != t.get("Id"):
                journal(db, row, "scan", "adopt", f"timer {row.jellyfin_timer_id} is now {t.get('Id')}")
                row.jellyfin_timer_id = t.get("Id")
        if t is not None:
            if t.get("Status") == "InProgress":
                row.state, row.reason = "recording", "Recording now"
            elif t.get("Status") == "New" and row.start - pre <= now and (
                    row.state == "recording" or _pulled(db, row, pre)):
                # Jellyfin can call a running timer "New" (#1035): its channel
                # pulled says it runs, kept on the row (the pull list is lost
                # on a restart)
                row.state, row.reason = "recording", "Recording now"
            elif t.get("Status") == "New":
                row.state = "booked"
                if row.reason != "Set to record in Jellyfin":
                    row.reason = "Set to record in Jellyfin"
            if row.state != before:
                row.updated_at = now
                summary["changed"] = True
            continue
        if row.stop + post <= now:
            # Seen recording (by a scan, or its channel pulled) or not: a
            # booking that went from booked to ended and whose channel surely
            # never opened
            # (Jellyfin unreachable throughout, then its timer gone) may have
            # recorded nothing, and a keyword rule's replay of it still records.
            seen = before == "recording" or _pull_seen(db, row, pre) is not False
            row.state, row.reason = "ended", (RECORDED_REASON if seen else NOT_SEEN)
        elif row.start - pre > now or (row.state == "booked" and not _pulled(db, row, pre) and _moved_away(row, items)):
            # (the second: a game put back in its last half hour. Its timer went
            # between two scans, nothing was recorded, and "ended" would have
            # kept its new time from being booked.)
            journal(db, row, "scan", "lost", f"timer {row.jellyfin_timer_id} is gone before its start")
            row.state, row.reason, row.jellyfin_timer_id = "lost", "Its Jellyfin recording went away; booking it again", None
        elif row.stop > now and row.state == "booked" and _never_opened(db, row, pre):
            # Jellyfin opens a failed recording again every minute, ten times,
            # then deletes its timer: with 15 minutes of pre-padding that is
            # before the programme starts, and an event channel often shows
            # the provider's placeholder until just before it. Nothing of it
            # was recorded, and it is still on (or to come).
            journal(db, row, "scan", "lost", f"timer {row.jellyfin_timer_id} is gone and the channel never opened")
            row.state, row.reason, row.jellyfin_timer_id = "lost", "The channel didn't open; booking it again", None
        elif row.stop > now and row.state == "recording" and _records_on(db, row):
            # A guide refresh deletes the timer of a programme the guide has
            # moved, also while it is on; Jellyfin records on to the end it
            # began with. "Stopped" would also free its connection for
            # another game in the plan.
            continue
        elif row.stop <= now and (row.state == "recording" or _pulled(db, row, pre)):
            # (its channel pulled: kept as "recording", the pull list is lost
            # on a restart before the padded end)
            row.state, row.reason = "recording", "Recording now"
            # A guide refresh deletes the timer once its programme has left the
            # guide (Jellyfin's RefreshTimers), while the recording runs on
            # through its post-padding: "Recorded" at the padded end. Jellyfin
            # may still have called the timer "New" (#1035): then Tentacle's own
            # pull of the channel in the window says it ran.
            if row.state != before:
                row.updated_at = now
                summary["changed"] = True
            continue
        else:
            row.state, row.reason = "ended", STOPPED_EARLY
        if row.state != before:
            row.updated_at = now
            summary["changed"] = True
    # "lost" rows are booked again by _apply (they're like new).
    for row in db.query(RecordingBooking).filter(RecordingBooking.state == "lost").all():
        row.state = "waiting"


# Jellyfin's ten tries of a recording that doesn't open, a minute apart.
RETRIES_OVER = timedelta(minutes=10)
# A pull that began this long before the padded start still counts as the recording's.
PULL_SLACK = timedelta(minutes=10)


def _channel_ids_of(db: Session, pool_key: str) -> list:
    """The channels a pool key plays: its own ("c5"), or a network's ("n18",
    a place's "n18@city"), whose stream is one of its members'."""
    key = str(pool_key or "").split("@", 1)[0]
    if not key[1:].isdigit():
        return []
    if key[:1] == "c":
        return [int(key[1:])]
    if key[:1] == "n":
        from services import livetv_catalog
        return list((livetv_catalog._network_members(db).get(int(key[1:])) or {}).get("members") or [])
    return []


def _pull_seen(db: Session, row: RecordingBooking, pre: timedelta) -> Optional[bool]:
    """Whether Tentacle pulled this booking's channel during its window (or
    does now); None when it can't tell."""
    try:
        from routers.livetv import _stream_slots
        ids = _channel_ids_of(db, row.pool_key)
        if not ids:
            return None
        return any(_stream_slots.pulled(f"channel:{i}", row.start - pre - PULL_SLACK) for i in ids)
    except Exception as e:   # never stop the scan over it
        logger.debug(f"[Recordings] pull check: {e}")
        return None


def _pulled(db: Session, row: RecordingBooking, pre: timedelta) -> bool:
    return _pull_seen(db, row, pre) is True


def _records_on(db: Session, row: RecordingBooking) -> bool:
    """Tentacle's running pull of its channel is a recording: Jellyfin still
    lists it as running (livetv._recording_stream_ids_from_jellyfin)."""
    try:
        from routers.livetv import _stream_slots
        return any(_stream_slots.recording_now(f"channel:{i}") for i in _channel_ids_of(db, row.pool_key))
    except Exception as e:   # never stop the scan over it
        logger.debug(f"[Recordings] running pull check: {e}")
        return False


def _never_opened(db: Session, row: RecordingBooking, pre: timedelta) -> bool:
    """Its channel hasn't opened in its window: every try was refused."""
    return _pull_seen(db, row, pre) is False


def _due_not_open(db: Session, now: datetime) -> bool:
    """A booked recording should be running and its channel hasn't opened."""
    for b in db.query(RecordingBooking).filter(RecordingBooking.state == "booked").all():
        pre = timedelta(seconds=b.pre_padding_seconds or 0)
        if b.start - pre <= now < b.stop and _never_opened(db, b, pre):
            return True
    return False


def _cancel_orphans(db: Session, jf, recording_rule_ids: set, now: datetime, summary: dict) -> None:
    """Upcoming timers of rules that were deleted, paused or put back in
    preview: cancelled by id (never one that has started)."""
    rows = db.query(RecordingBooking).filter(RecordingBooking.state == "booked").all()
    for row in rows:
        if row.rule_id in recording_rule_ids:
            continue
        cancel(db, jf, row, "scan", "the rule no longer records", now)
        summary["cancelled"] += 1
        summary["changed"] = True


def cancel(db: Session, jf, row: RecordingBooking, actor: str, why: str, now: Optional[datetime] = None,
           state: Optional[str] = None) -> bool:
    """Cancel this booking's own Jellyfin timer, if it hasn't started.
    Returns False when it is recording (left alone)."""
    now = now or datetime.utcnow()
    started = row.state == "recording" or row.start - timedelta(seconds=row.pre_padding_seconds or 0) <= now
    if row.jellyfin_timer_id and not started and jf is not None:
        journal(db, row, actor, "cancel", why)
        try:
            jf.delete(f"/LiveTv/Timers/{row.jellyfin_timer_id}")
        except requests.RequestException as e:
            if _status(e) != 404:
                journal(db, row, "jellyfin", "refused", str(e)[:200], _status(e))
                return False
        row.jellyfin_timer_id = None
    elif started and row.state in ("booked", "recording"):
        return False
    if state:
        row.state, row.reason = state, why
    elif row.rule_id is None or row.state == "booked":
        db.delete(row)
    return True


# ── Running it ──────────────────────────────────────────────────────────────

def run_scan() -> Optional[dict]:
    """The scheduled scan (own session). Does nothing without rules."""
    db = SessionLocal()
    try:
        if db.query(RecordingRule).filter(RecordingRule.active == True).count() == 0 and \
                db.query(RecordingBooking).filter(RecordingBooking.state.in_(("booked", "recording", "covered", "preview", "waiting"))).count() == 0:  # noqa: E712
            from services.recording_rules import unbooked
            unbooked.check(db, [], {}, [], datetime.utcnow())     # no rules: their game alerts end quietly
            return None
        return scan(db)
    except Exception as e:
        logger.exception(f"[Recordings] scan failed: {e}")
        _last.update(at=datetime.utcnow(), error=str(e)[:300])
        return None
    finally:
        db.close()


def next_change(db: Session, now: datetime) -> Optional[datetime]:
    """When a booking next starts recording or ends (padding included):
    Upcoming should say so then, not at the next half-hourly scan."""
    times = []
    for b in db.query(RecordingBooking).filter(RecordingBooking.state.in_(("booked", "recording"))).all():
        start = b.start - timedelta(seconds=b.pre_padding_seconds or 0)
        end = b.stop + timedelta(seconds=b.post_padding_seconds or 0)
        times += [t for t in (start, end) if t > now]
    return min(times) if times else None


def _look_again_at(when: Optional[datetime], now: datetime) -> None:
    """A scan a minute after `when`, if that is before the next regular one
    (Jellyfin marks a timer InProgress once it has opened the stream)."""
    if when is None:
        return
    delay = (when - now).total_seconds() + 60
    if 0 < delay < SCAN_MINUTES * 60:
        request_scan(delay=delay)


def request_scan(delay: float = 3.0) -> None:
    """A scan in a few seconds (rules changed, the guide was refreshed);
    several requests in a row make one scan."""
    global _timer
    with _timer_lock:
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, run_scan)
        _timer.daemon = True
        _timer.start()


def last_scan() -> dict:
    return {"at": _last["at"].isoformat() + "Z" if _last["at"] else None,
            "summary": _last["summary"], "error": _last["error"]}


def notify() -> None:
    """Every open screen (dashboards, Jellyfin Web's Tentacle pages, the TV
    app) re-reads its recordings: they are the household's."""
    from services import live_updates
    db = SessionLocal()
    try:
        ids = [u.id for u in db.query(TentacleUser.id).all()]
    finally:
        db.close()
    live_updates.changed("recordings", everyone=True, user_ids=ids, clients=True)
