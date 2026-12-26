"""What each rule would record, and why not the rest. Pure: listings, rules
and the recordings already set in, decisions out; nothing is written.

One game, one recording. A team plays one game at a time, so a team rule's
listings that start within TEAM_WINDOW of each other are one game, whatever
each channel calls it (an event channel's "Penguins@Maple Leafs" and
Sportsnet's "NHL Hockey"); the best of them is recorded: a regular channel
before an event channel's slot, a "Live:" listing before one without. A
later listing of the same programme is a replay: skipped, unless the first
showing can't be recorded (no connection free), then it's the later showing.
A keyword rule groups listings by the programme itself (title and
description) the same way, and a later showing of a "Live:" programme it
recorded in the last MATCHUP_WINDOW is a replay too, once the first has
left the guide.

A rerun of a game is never recorded: a team rule's listing is checked
against the team's real schedule (schedule.py: an old game, or none of
theirs then) and a sports listing the guide marks as shown before is one
too; both go to the near misses with the reason.

The same game is never recorded twice, in every league, schedule or not:
once a team rule has recorded (or booked) the team against an opponent, the
same two teams again within MATCHUP_WINDOW is a rerun ("the Canadiens vs
the Blackhawks was recorded on Fri 23 Oct"). Not when it is the playoffs (a
series meets every other night), a "Live" listing, or a game the team's
schedule has then (Canada and Guatemala play twice in three days); never
in MLB, whose teams play series of three days running.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from services.recording_rules import leagues as LG
from services.recording_rules import match as M
from services.recording_rules import schedule as S

GAME_WINDOW = timedelta(minutes=45)       # the same programme on another channel starts this close
TEAM_WINDOW = timedelta(minutes=90)       # a team plays one game at a time (event slots' times are rough)
REPLAY_AFTER = timedelta(minutes=60)      # the same programme this much later is a replay
PREGAME_GAP = timedelta(minutes=15)       # the game follows its pregame show within this
SHOW_REPEAT = timedelta(hours=18)         # a show under SHOW_MINUTES again this soon after it recorded: a replay
SHOW_MINUTES = 90                         # shorter than any game (a daily show's next edition is a day later)
# ... but not a race weekend's or a meet's sessions: an hour each, one text
SESSION_WORDS = ("practice", "qualifying", "session", "sprint", "race", "heat", "heats", "stage", "round", "draw", "bout")
# ... nor the news: the evening and the late edition often have one text (folded;
# the guide's category "News" counts too)
NEWS_WORDS = ("news", "newscast", "newsroom", "bulletin", "headlines", "sportscentre", "sportscenter", "weather",
              "nouvelles", "infos", "journal", "telejournal", "zinios", "naujienos", "panorama",
              "nachrichten", "tagesschau", "noticias", "telediario")
MATCHUP_WINDOW = timedelta(days=4)        # the same two teams again this soon: a rerun (the CFL's
                                          # home-and-home is a week apart)
_SERIES_LEAGUES = ("mlb",)                # the same two teams days running: only the schedule decides
_OTHER_SERIES = ("F1 Academy", "Formula E", "Formula 2", "Formula 3", "F2", "F3", "Moto2", "Moto3", "MotoE")


@dataclass
class Rule:
    id: int
    name: str
    kind: str = "team"                  # team | keywords | series
    league: Optional[str] = None
    team: Optional[str] = None
    home_away: str = "both"
    terms: list = field(default_factory=list)
    excludes: list = field(default_factory=list)
    match_all: bool = False
    search_description: bool = False
    min_minutes: Optional[int] = None
    pre_padding_minutes: int = 5
    post_padding_minutes: int = 60
    playoff_extra_minutes: int = 0
    pregame_next: bool = True
    skip_replays: bool = True
    channels: set = field(default_factory=set)    # pool keys; empty = all
    priority: int = 0
    mode: str = "preview"


@dataclass
class Option:
    airing: object
    why: str
    home: Optional[bool] = None
    note: str = ""                       # why it isn't the first choice ("same game as ...")
    opponents: list = field(default_factory=list)   # team rules: the other teams it names (ids)


@dataclass
class Event:
    """One game (or programme) a rule wants: the airings that would do, best first."""
    rule: Rule
    options: list
    replay_of: Optional[Option] = None   # set: this is a later showing of an earlier event
    chosen: Optional[int] = 0            # index into options, None = nothing can be recorded
    state: str = "record"                # record | replay | waiting
    reason: str = ""
    outranked: bool = False              # waiting for a higher-priority rule's recording
    busy: list = field(default_factory=list)   # outranked: the windows in its way
    limit: int = 0                       # outranked: its provider's Streams at once
    off: bool = False                    # skipped by someone, or over: records nothing, takes no connection

    @property
    def best(self) -> Option:
        return self.options[self.chosen or 0]


@dataclass
class NearMiss:
    airing: object
    reason: str


@dataclass
class Recorded:
    """A game this rule recorded or booked (recording_bookings): a later
    showing of the same two teams is checked against it."""
    start: datetime
    title: str = ""
    sub_title: str = ""
    description: str = ""
    channel_raw: str = ""
    from_event: bool = False
    category: str = ""
    ok: bool = True                     # keyword rules: it surely recorded


@dataclass
class RulePlan:
    rule: Rule
    events: list
    near: list
    reruns: list = field(default_factory=list)    # NearMiss: listings left out as reruns


def min_minutes(rule: Rule) -> int:
    if rule.min_minutes is not None:
        return rule.min_minutes
    lg = LG.league(rule.league)
    return int((lg or {}).get("min_minutes") or (0 if rule.kind == "keywords" else 90))


def padding(rule: Rule, airing) -> tuple:
    """(pre, post) seconds; a playoff game gets the rule's extra time."""
    post = rule.post_padding_minutes
    if rule.playoff_extra_minutes and M.is_playoff(_listing(airing), LG.league(rule.league)):
        post += rule.playoff_extra_minutes
    return rule.pre_padding_minutes * 60, post * 60


def _listing(a) -> M.Listing:
    return M.Listing(a.title, a.sub_title, a.description, a.category, a.channel_raw,
                     getattr(a, "other_titles", "") or "")


def _hit(rule: Rule, a):
    """(matched, why, home, near, opponents)."""
    lst = _listing(a)
    if rule.kind == "team":
        lg, tm = LG.league(rule.league), LG.team(rule.league, rule.team)
        if not lg or not tm:
            return False, "", None, "", []
        h = M.match_team(lst, lg, tm, LG.foreign_names(rule.league, rule.team))
        bad = M.any_of(lst.text(), rule.excludes) if h.matched else None
        if bad:
            # the rule's "Leave out" words ("Women's", "U-17", "Highlights")
            return False, "", None, f"{h.why}, but it says “{bad}”", []
        if h.matched and a.from_event and not h.game:
            # an event channel's slot is three hours whatever it is: "The
            # Rebuild: Inside the Montreal Canadiens" isn't a game
            return False, "", None, f"{h.why} on an event channel, but no {lg.get('name')} game in it", []
        return h.matched, h.why, h.home, h.near, h.teams[1:]
    if rule.kind == "series":
        lg = LG.league(rule.league) or {}
        others = [w for o in LG.leagues() if o.get("kind") == "series" and o["id"] != rule.league
                  for w in o.get("terms") or [] if w not in (lg.get("terms") or [])]
        h = M.match_keywords(lst, lg.get("terms") or [], list(_OTHER_SERIES) + others + rule.excludes,
                             False, False)
        return h.matched, h.why, None, h.near, []
    h = M.match_keywords(lst, rule.terms, rule.excludes, rule.match_all, rule.search_description)
    return h.matched, h.why, None, h.near, []


def _follows_pregame(rule: Rule, pre, nxt, shortest: int) -> bool:
    """The listing after a matching pregame show is the game: right after it,
    long enough, and (team rules) about the league."""
    if nxt is None or nxt.minutes < shortest:
        return False
    if not (timedelta(0) <= nxt.start - pre.stop <= PREGAME_GAP):
        return False
    if rule.kind != "team":
        return True
    lg = LG.league(rule.league) or {}
    around = _listing(nxt).text() + M.fold(nxt.category) + M.fold(nxt.channel_raw)
    return M.league_context(around, lg) is not None


def _home_of(rule: Rule, a) -> Optional[bool]:
    """Home or away for a listing that doesn't name the team (the game after
    its pregame): another team's arena in it means away."""
    lg, tm = LG.league(rule.league), LG.team(rule.league, rule.team)
    if not lg or not tm:
        return None
    text = _listing(a).text()
    if M.any_of(text, tm.get("venue") or []):
        return True
    if any(M.any_of(text, t.get("venue") or []) for t in lg.get("teams") or [] if t["id"] != tm["id"]):
        return False
    return None


def _plays_at(rule: Rule, a, lg: dict, schedule: S.Schedule) -> Optional[dict]:
    """The team whose arena this listing of the league is from, when the
    rule's team plays there at that time; None otherwise."""
    away = {g.opponent for g in schedule.games if g.home is False and abs(a.start - g.start) <= TEAM_WINDOW}
    if not away:
        return None
    lst = _listing(a)
    text = lst.text()
    around = text + M.fold(a.category) + M.fold(a.channel_raw)
    host = M.venue_team(text, lg)
    if host is None or host["id"] not in away or M.league_context(around, lg) is None:
        return None
    if M.excluded(lst, lg) or M.other_league(around, lg) or M.any_of(text, rule.excludes):
        return None
    return host


def _rank(o: Option):
    a = o.airing
    return (a.from_event, not M.is_live_title(a.title), a.start, a.number)


def rerun(rule: Rule, o: Option, schedule: Optional[S.Schedule]) -> Optional[str]:
    """Why this listing is a rerun, or None: the team's schedule says it's no
    game of theirs then, or (team and series rules) the guide marks it as
    shown before."""
    if not rule.skip_replays or rule.kind == "keywords":
        return None
    a = o.airing
    if rule.kind == "team":
        why = S.verdict(schedule, a.start, o.opponents, M.is_live_title(a.title))
        if why:
            return why
    if a.previously_shown and not M.is_live_title(a.title):
        return "rerun: the guide marks it as shown before"
    return None


def plan_rule(rule: Rule, airings: list, now: datetime, schedule: Optional[S.Schedule] = None,
              recorded: tuple = ()) -> RulePlan:
    """`schedule`: the team's real games (team rules), None when unknown.
    `recorded`: what the rule recorded or booked lately (Recorded)."""
    shortest = min_minutes(rule)
    found: dict = {}
    games = []      # (airing, opponents named, home) of team listings that name a game
    near = []
    for a in airings:
        if a.stop <= now or (rule.channels and a.pool_key not in rule.channels):
            continue
        ok, why, home, miss, opponents = _hit(rule, a)
        if not ok:
            if miss and a.minutes >= shortest:
                near.append(NearMiss(a, miss))
            continue
        if a.minutes < shortest:
            nxt = a.next
            if rule.pregame_next and M.is_pregame(a.title) and _follows_pregame(rule, a, nxt, shortest):
                key = (nxt.pool_key, nxt.start)
                if key not in found:
                    found[key] = Option(nxt, f"follows “{M.strip_prefix(a.title)}”", _home_of(rule, nxt))
            else:
                near.append(NearMiss(a, f"{why}, but only {int(round(a.minutes))} min: too short to be "
                                        + ("the game" if rule.kind != "keywords" else "it")))
            continue
        found[(a.pool_key, a.start)] = Option(a, why, home, opponents=list(opponents))
        if opponents:
            games.append((a, opponents, home))

    # The same game on channels that don't name the team: an event channel
    # says "Canadiens at Blackhawks", Sportsnet lists "NHL Hockey: From the
    # United Center in Chicago." at the same time. That is the game too
    # (and usually the better recording: a regular channel).
    if rule.kind == "team" and games:
        lg = LG.league(rule.league) or {}
        for a in airings:
            if (a.pool_key, a.start) in found or a.stop <= now or a.minutes < shortest:
                continue
            if rule.channels and a.pool_key not in rule.channels:
                continue
            text = _listing(a).text()
            if M.league_context(text + M.fold(a.category) + M.fold(a.channel_raw), lg) is None:
                continue
            host = M.venue_team(text, lg)
            for g, opponents, home in games:
                if abs(a.start - g.start) > TEAM_WINDOW:
                    continue
                if host is not None and host["id"] in [rule.team, *opponents]:
                    name = host.get("short") or host["name"]
                    found[(a.pool_key, a.start)] = Option(
                        a, f"same time as “{M.strip_prefix(g.title)}”, from the {name}' arena",
                        host["id"] == rule.team, opponents=list(opponents))
                    break

    # An away game whose listing names only the arena ("Live: NHL Hockey",
    # "From Lenovo Center in Raleigh.") when no other listing names the team:
    # the team's schedule has it playing in that arena then.
    if rule.kind == "team" and schedule is not None:
        lg = LG.league(rule.league) or {}
        for a in airings:
            if (a.pool_key, a.start) in found or a.stop <= now or a.minutes < shortest:
                continue
            if rule.channels and a.pool_key not in rule.channels:
                continue
            host = _plays_at(rule, a, lg, schedule)
            if host is not None:
                found[(a.pool_key, a.start)] = Option(
                    a, f"the schedule: at the {host.get('short') or host['name']} then", False,
                    opponents=[host["id"]])

    options, reruns = [], []
    for o in sorted(found.values(), key=lambda o: (o.airing.start, o.airing.number)):
        why_not = rerun(rule, o, schedule)
        if why_not:
            reruns.append(NearMiss(o.airing, why_not))
            continue
        if rule.kind == "team" and rule.home_away in ("home", "away") and o.home is not None:
            if o.home != (rule.home_away == "home"):
                near.append(NearMiss(o.airing, "an away game" if rule.home_away == "home" else "a home game"))
                continue
        options.append(o)

    # Group: one game at a time for a team; one programme for words.
    groups: list = []
    for o in options:
        a = o.airing
        ident = M.identity(a.title, a.description)
        g = None
        for cand in groups:
            first = cand[0].airing
            window = TEAM_WINDOW if rule.kind in ("team", "series") else GAME_WINDOW
            if abs(a.start - first.start) <= window and (
                    rule.kind in ("team", "series") or any(M.identity(x.airing.title, x.airing.description) == ident
                                               for x in cand)):
                g = cand
                break
        if g is None:
            groups.append([o])
        else:
            g.append(o)

    events = []
    for g in groups:
        g.sort(key=_rank)
        best = g[0]
        for other in g[1:]:
            other.note = f"same {'game' if rule.kind != 'keywords' else 'programme'} as {best.airing.channel}"
        ev = Event(rule, g)
        # A replay: the same programme as an earlier event's, starting later.
        # Not a "Live" listing that starts once the earlier one is over: a
        # tournament's games in one arena have one title and description
        # ("Live: IIHF World Junior Championship", "From Rogers Place"), and
        # the second was booked only when the first had left the guide, up to
        # half an hour into it.
        for prev in events:
            if prev.replay_of is not None:
                continue
            p_ids = {M.identity(x.airing.title, x.airing.description) for x in prev.options}
            if any(M.identity(x.airing.title, x.airing.description) in p_ids for x in g) \
                    and best.airing.start - prev.best.airing.start >= REPLAY_AFTER \
                    and not (M.is_live_title(best.airing.title) and best.airing.start >= prev.best.airing.stop) \
                    and not (M.is_live_title(best.airing.title) and not any(M.is_live_title(x.airing.title)
                                                                            for x in prev.options)):
                ev.replay_of = prev.best
                break
        if ev.replay_of is not None:
            a = ev.replay_of.airing
            ev.state = "replay" if rule.skip_replays else "record"
            ev.reason = f"a replay of {a.start:%H:%M} UTC on {a.channel}" if rule.skip_replays else ""
        events.append(ev)
    if rule.kind == "team" and rule.skip_replays and schedule is not None:
        events = _over_before_the_game(rule, events, schedule, reruns)
    if rule.kind == "team" and rule.skip_replays and rule.league not in _SERIES_LEAGUES:
        events = _same_matchup(rule, events, recorded, schedule, now, reruns)
    if rule.kind == "keywords" and rule.skip_replays and recorded:
        events = _replays_of_recorded(events, recorded, reruns)
    if rule.kind == "keywords" and rule.skip_replays:
        events = _keyword_matchup(events, recorded, reruns)
    return RulePlan(rule, events, (reruns + near)[:40], reruns)


def _one_show(a) -> bool:
    """Too short to be a game, and no session or news edition: the same title
    and description again the same day is the same programme."""
    text = _listing(a).text() + M.fold(a.category)
    return 0 < a.minutes < SHOW_MINUTES and not M.any_of(text, SESSION_WORDS + NEWS_WORDS)


def _replays_of_recorded(events: list, recorded: tuple, reruns: list) -> list:
    """A keyword rule's events left once a replay of a programme it recorded
    is taken out (to `reruns`), for a first showing that has left the guide
    (#917). A listing without "Live:" is a replay when the rule's last
    booking of the same programme (title without "Live:", and description)
    REPLAY_AFTER to MATCHUP_WINDOW before it surely recorded, and a "Live:"
    showing of it is among those bookings. The last one decides: a game
    that stopped early, waited or failed gets its replay as the second
    chance (a tournament's games share one title and description), and once
    that replay has recorded, the next is a replay again. A listing with no
    description ("NHL Hockey") or a guide that never writes "Live:" can't
    tell a replay from the next game, so those still record; and a listing
    the rule booked already (a second chance) isn't undone. A show too short
    to be a game needs no "Live:" within SHOW_REPEAT of the recording: a
    one-hour preview show is on every two hours for days, and each showing
    was recorded once the one before had left the guide."""
    out = set()
    for ev in events if recorded else ():
        if ev.state == "replay" or any(M.is_live_title(o.airing.title) for o in ev.options):
            continue
        ids = {M.identity(o.airing.title, o.airing.description) for o in ev.options
               if M.fold(o.airing.description).strip()}
        if not ids:
            continue
        mine = [r for r in recorded if M.identity(r.title, r.description) in ids]
        if any(abs(r.start - o.airing.start) <= GAME_WINDOW for r in mine for o in ev.options):
            continue    # booked already, maybe moved a little since
        start = ev.best.airing.start
        last = [r for r in mine if REPLAY_AFTER <= start - r.start <= MATCHUP_WINDOW]
        prev = max(last, key=lambda r: r.start) if last else None
        short = (all(_one_show(o.airing) for o in ev.options)
                 and prev is not None and start - prev.start <= SHOW_REPEAT)
        if prev is not None and prev.ok and (short or any(M.is_live_title(r.title) for r in last)):
            where = f" on {prev.channel_raw}" if prev.channel_raw else ""
            why = f"a replay of {prev.start:%a} {prev.start.day} {prev.start:%b %H:%M} UTC{where}"
            reruns.extend(NearMiss(o.airing, why) for o in ev.options)
            out.add(id(ev))
    return [e for e in events if id(e) not in out]


def _chan(a) -> str:
    """A listing's or a recording's channel name."""
    return getattr(a, "channel", None) or getattr(a, "channel_raw", "") or ""


def _keyword_matchup(events: list, recorded: tuple, reruns: list) -> list:
    """A keyword rule's games once a renamed replay is found (#917): a title
    that reads as a game (M.game_key) with the same two teams and the same
    description as one the rule recorded, or as an earlier event of this
    plan, TEAM_WINDOW to MATCHUP_WINDOW before it; the competition's name
    may differ ("EuroCup" live, "European Cup" in the replays). A later
    event of this plan becomes that event's replay (its second chance when
    the first gets no connection); one of a past recording goes to `reruns`.
    Only a renamed title: the same title and description is the
    same-programme rule's above, and the teams alone never make a replay
    (the next game of a series, a doubleheader, a weekend pair or a Test's
    next day has them too), so the description must match, and be one only
    this game has (one that other
    games in the rule's listings share, "MLB Baseball.", says nothing). Not
    a "Live" listing, a series (SERIES_WORDS in either title), the return
    game (the other team at home), a listing the rule booked already, after
    a first showing that didn't record (ok=False: its replay is the second
    chance), or an event channel's slot making a regular channel's listing
    a replay (a slot's date is a guess)."""
    def info(listings) -> tuple:
        key = next((k for k in (M.game_key(a.title) for a in listings) if k), None)
        descs = {M.fold(a.description).strip() for a in listings} - {""}
        return key, descs

    walk = []           # (start, key, descs, listings, Recorded or None, event or None)
    for r in recorded:
        k, d = info([r])
        if k:
            walk.append((r.start, k, d, [r], r, None))
    for ev in events:
        if ev.state != "replay":
            listings = [o.airing for o in ev.options]
            k, d = info(listings)
            if k:
                walk.append((ev.best.airing.start, k, d, listings, None, ev))
    teams_of: dict = {}     # description -> the games (teams) it is used for
    for _, k, d, _, _, _ in walk:
        for x in d:
            teams_of.setdefault(x, set()).add(M.teams(k))
    walk.sort(key=lambda w: (w[0], w[5] is not None))

    def series(listings) -> bool:
        return any(M.any_of(M.fold(f"{a.title} {a.sub_title or ''}"), M.SERIES_WORDS) for a in listings)

    games, out = [], set()
    for start, k, d, listings, r, ev in walk:
        if ev is None:
            if r.ok:
                games.append((start, k, d, listings, r, None))
            continue
        own = {x for x in d if len(teams_of.get(x, ())) == 1}
        regular = any(not a.from_event for a in listings)
        booked = any(M.same_game(k, M.game_key(x.title)) and abs(x.start - start) <= GAME_WINDOW
                     and _chan(x) in {_chan(a) for a in listings} for x in recorded)
        names = {M.fold(M.strip_prefix(a.title)) for a in listings}
        before = [g for g in games if TEAM_WINDOW < start - g[0] <= MATCHUP_WINDOW and M.same_game(g[1], k)
                  and own & g[2] and not (regular and all(a.from_event for a in g[3]))
                  and not series(g[3]) and not names & {M.fold(M.strip_prefix(a.title)) for a in g[3]}]
        # A replay, not the next game: the guide marks this one as shown
        # before, or the channel that showed the earlier one as "Live:" shows
        # this one without it (a channel that writes "Live:" writes it on its
        # next live game too)
        shown = any(getattr(a, "previously_shown", None) for a in listings)
        here = {_chan(a) for a in listings} - {""}
        before = [g for g in before if shown or any(M.is_live_title(a.title) and _chan(a) in here for a in g[3])]
        if before and not series(listings) and not booked and not any(M.is_live_title(a.title) for a in listings):
            g_start, _, _, _, g_rec, g_ev = before[-1]
            if g_ev is not None:
                a = g_ev.best.airing
                why = f"a replay of “{M.strip_prefix(a.title)}”, {a.start:%H:%M} UTC on {a.channel}"
                for later in events:        # its own replays are the game's now (fit's second chances)
                    if later.replay_of is ev.best:
                        later.replay_of, later.reason = g_ev.best, why if later.state == "replay" else later.reason
                ev.replay_of, ev.state, ev.reason = g_ev.best, "replay", why
            else:
                why = (f"a replay of “{M.strip_prefix(g_rec.title)}”, "
                       f"{g_start:%a} {g_start.day} {g_start:%b %H:%M} UTC")
                reruns.extend(NearMiss(o.airing, why) for o in ev.options)
                out.add(id(ev))
                for later in events:        # its own replays: of the same recording
                    if later.replay_of is ev.best and later.state == "replay":
                        later.reason = why
            continue
        games.append((start, k, d, listings, None, ev))
    return [e for e in events if id(e) not in out]


def _exempt(rule: Rule, listings: list) -> bool:
    """A playoff game (a series meets every other night) or a "Live" listing."""
    lg = LG.league(rule.league)
    return any(M.is_live_title(a.title) or M.is_playoff(_listing(a), lg) for a in listings)


def _over_before_the_game(rule: Rule, events: list, schedule: S.Schedule, reruns: list) -> list:
    """The events left once a replay earlier on a game day is taken out (to
    `reruns`). A listing up to GAME_NEAR before a game counts as that game
    (S.verdict: a pregame, an early slot), also yesterday's game shown again
    in the afternoon: "NHL Hockey", "From Scotiabank Arena in Toronto." at
    10:30 before a 2 pm game. It is a replay when it isn't marked live, is
    over before that game starts, and the game has its own listing. An event
    channel's slot (its time is a guess) is left as it is."""
    def early(ev: Event) -> Optional[S.Game]:
        listings = [o.airing for o in ev.options]
        if any(a.from_event or M.is_live_title(a.title) for a in listings):
            return None
        first, last = min(a.start for a in listings), max(a.stop for a in listings)
        near = [g for g in schedule.games if first - S.GAME_LATE <= g.start <= first + S.GAME_NEAR]
        if not near or near[0].start <= last:
            return None
        return near[0] if any(o is not ev and abs(o.best.airing.start - near[0].start) <= TEAM_WINDOW
                              for o in events) else None

    out = []
    for ev in events:
        g = early(ev) if ev.state != "replay" else None
        if g is None:
            out.append(ev)
            continue
        why = f"rerun: {S._the(rule.league, rule.team)} play at {S._time(g.start)}, after this one ends"
        reruns.extend(NearMiss(o.airing, why) for o in ev.options)
    return out


def _same_matchup(rule: Rule, events: list, recorded: tuple, schedule: Optional[S.Schedule],
                  now: datetime, reruns: list) -> list:
    """The events left once a game whose two teams met in one recorded or
    booked within MATCHUP_WINDOW before it is taken out (to `reruns`, with
    the reason). Past recordings and this plan's games are walked in order,
    so a rerun never counts as the game a later one repeats. An event
    channel's slot only says a time (its date is the guide's guess: a
    Saturday game named on Friday lands on Friday), so one never makes a
    regular channel's listing a rerun."""
    walk = []           # (start, opponents, listings, event or None)
    for r in recorded:
        ok, _, _, _, opponents = _hit(rule, r)
        if ok and opponents:
            walk.append((r.start, set(opponents), [r], None))
    for ev in events:
        if ev.state != "replay":
            opponents = {t for o in ev.options for t in o.opponents}
            if opponents:
                walk.append((ev.best.airing.start, opponents, [o.airing for o in ev.options], ev))
    walk.sort(key=lambda w: (w[0], w[3] is not None))
    games, out = [], set()      # games: (start, opponents, on a regular channel) that count
    for start, opponents, listings, ev in walk:
        regular = any(not a.from_event for a in listings)
        before = [g for g in games if TEAM_WINDOW < start - g[0] <= MATCHUP_WINDOW and g[1] & opponents
                  and (g[2] or not regular)]
        if before and not _exempt(rule, listings) and not S.confirms(schedule, start, opponents,
                                                                       any(M.is_live_title(a.title) for a in listings)):
            if ev is not None:
                g_start, g_opp, _ = before[-1]
                me, them = S._the(rule.league, rule.team), S._the(rule.league, sorted(g_opp & opponents)[0])
                done = "was recorded" if g_start < now else "is set to record"
                why = f"rerun: {me} vs {them} {done} on {S._day(g_start)}"
                reruns.extend(NearMiss(o.airing, why) for o in ev.options)
                out.add(id(ev))
            continue
        games.append((start, opponents, regular))
    return [e for e in events if id(e) not in out]


# ── Connections ─────────────────────────────────────────────────────────────

@dataclass
class Window:
    """A recording that holds a provider connection: padded start to padded
    end. `end` is its programme's end: in its after-padding it gives the
    connection to a recording whose programme starts (#300)."""
    provider_id: Optional[int]
    pool_key: str
    start: datetime
    stop: datetime
    title: str
    priority: Optional[int] = None      # the rule's, for a rule's recording (None: set elsewhere)
    event: Optional["Event"] = None     # the game itself (None: set elsewhere)
    end: Optional[datetime] = None      # the programme's end (None: the padded end)


def _in_use(windows: list, provider_id, start: datetime, stop: datetime, pool_key: str,
            end: Optional[datetime] = None) -> list:
    """Other channels this provider is recording during [start, stop) (two
    recordings of one channel share one stream). `end`: this one's programme
    end. Two recordings clash only when each starts (padding included)
    before the other's programme ends: one in its after-padding is stopped
    for one opening then (#300, livetv's phases). Not earlier: while a
    programme runs the newcomer's opens are refused, and Jellyfin drops a
    timer after about ten refused tries."""
    seen, out = set(), []
    for w in windows:
        if w.provider_id != provider_id or w.pool_key == pool_key or w.pool_key in seen:
            continue
        if w.start < (end or stop) and start < (w.end or w.stop):
            seen.add(w.pool_key)
            out.append(w)
    return out


def fit(plans: list, held: list, limit_of) -> list:
    """Choose, for each event, the first airing a connection is free for:
    rules by priority, then earliest first. `held`: the windows recordings
    made elsewhere take (Jellyfin's Record button, series). `limit_of(provider
    id)`: Streams at once (0 = no limit). A first showing that can't get a
    connection is replaced by its replay; failing that the event waits, with
    the reason. Sets event.chosen / state / reason in place; returns every
    window taken (held ones included)."""
    windows = list(held)
    events = [e for p in plans for e in p.events]
    events.sort(key=lambda e: (-e.rule.priority, e.best.airing.start))
    replays: dict = {}
    for e in events:
        if e.replay_of is not None:
            replays.setdefault(id(e.replay_of), []).append(e)
    decided = set()
    for e in events:
        if e.state == "replay" or e.off or id(e) in decided:
            continue   # a skipped replay, not recorded any more, or decided with its first showing below
        choice = _first_fitting(e, windows, limit_of)
        if choice is not None:
            e.chosen, e.outranked = choice, False
            windows.append(_window(e, e.options[choice]))
            if e.state == "waiting":
                e.state = "record"
            continue
        busy = _in_use(windows, e.best.airing.provider_id, *_padded(e, e.best), e.best.airing.pool_key,
                       e.best.airing.stop)
        e.chosen, e.state = None, "waiting"
        e.busy, e.limit = busy, limit_of(e.best.airing.provider_id)
        e.reason = _busy_reason(e.limit, busy)
        # a better rule's game has the connection: a timer this rule set
        # earlier gives way (book._give_way), or the first to start would win
        e.outranked = any(w.priority is not None and w.priority > e.rule.priority for w in busy)
        # its later showing, when there is one
        for r in replays.get(id(e.best), ()):
            if r.rule is not e.rule:
                continue
            c = _first_fitting(r, windows, limit_of)
            if c is not None:
                r.chosen, r.state = c, "record"
                r.reason = "the first showing can't get a connection"
                windows.append(_window(r, r.options[c]))
                decided.add(id(r))
                break
    return windows


def _padded(e: Event, o: Option) -> tuple:
    pre, post = padding(e.rule, o.airing)
    return o.airing.start - timedelta(seconds=pre), o.airing.stop + timedelta(seconds=post)


def _window(e: Event, o: Option) -> Window:
    s, t = _padded(e, o)
    return Window(o.airing.provider_id, o.airing.pool_key, s, t, o.airing.title, e.rule.priority, e,
                  o.airing.stop)


def _first_fitting(e: Event, windows: list, limit_of) -> Optional[int]:
    for i, o in enumerate(e.options):
        limit = limit_of(o.airing.provider_id)
        if not limit or o.airing.provider_id is None:
            return i
        s, t = _padded(e, o)
        if len(_in_use(windows, o.airing.provider_id, s, t, o.airing.pool_key, o.airing.stop)) < limit:
            return i
    return None


def _busy_reason(limit: int, busy: list) -> str:
    names = ", ".join(f"{M.strip_prefix(w.title)} {w.start:%H:%M}–{w.stop:%H:%M} UTC" for w in busy[:3])
    conn = "connection" if limit == 1 else f"{limit} connections"
    return f"Waiting: the provider's {conn} {'is' if limit == 1 else 'are'} in use then ({names})"
