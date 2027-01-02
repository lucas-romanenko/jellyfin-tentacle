"""The recording-pictures pass: every PASS_MINUTES on the scheduler, a few
finished recordings at a time, one at a time.

For each recording in the library that holds Jellyfin's recordings folder:

- still recording, or ended less than SETTLE ago (Jellyfin is still
  reading it): later;
- it has a picture Tentacle didn't set: never touched (state theirs);
- it has none: Tentacle makes one in two shapes, a 2:3 poster as Primary
  (poster cards) and a 16:9 picture as Thumb (wide cards), and keeps the
  tags Jellyfin gave them (state set). The first that works:
    a. a game: the matchup card (cards.py; the booking or the title says
       the league and teams), with both teams' logos when logos.py has
       them (fetched here, a few per pass, kept in its cache);
       a league's event: the league card
    b. a show or film: TMDB's backdrop and poster on a strict title match
       (the VOD threshold, the year when the title has one)
    c. the guide's own picture for the programme, when it is 16:9
    d. the best of a few frames from the recording (frames.py), never while
       Jellyfin records or is about to, and never for a game no card is
       drawn for (the guide says sport and the title names two sides or a
       competition: what.could_show_score): a frame could show the score
       (#1148), so it gets the title card; a frame Tentacle set for one
       before is replaced by the title card, a few per pass
    e. a title card;
  a picture with no poster of its own (a frame, the guide's) is put on a
  poster with the title (cards.poster_from_wide);
- a picture Tentacle set that is no longer there, or no longer the one it
  set: a person changed or removed it (state left), never set again.

While it records (the live pass, every LIVE_MINUTES, one Jellyfin call
when nothing records): a recording in progress gets its picture within a
minute or two, the same order without the finished file: a. to c., else a
frame once FRAME_AFTER of the programme is written (frames.py, from the
part written so far), else the title card. A frame or a title card is
taken again from the growing file every FRAME_EVERY (FRAME_RETRY while no
frame could be had), while it is still Tentacle's. How much is written
comes from the file's own timestamps (Jellyfin's DateCreated of one in
progress is its NFO's local time). When it finishes, Jellyfin (10.11.8)
keeps the item and its id, now a Movie, with the pictures. A card, TMDB's
or the guide's picture stays; a frame or a title card is made again from
the finished file by the pass above, when it is due (while_recording 2).
Should a Jellyfin make a new item of the file instead, the picture moves
to it at once (a copy kept on disk while it records, matched by path).

Pictures drawn by an older layout (primary_shape not POSTER: empty = the
16:9 as both, before posters; "poster" = before the safe area kept the
bottom clear for progress bars) are drawn again a few per pass, while they
are still Tentacle's: the poster, and the 16:9 card when Tentacle drew it.
Matchup cards drawn without logos (before logos existed, or before a team's
logo could be had) are drawn again with them, both shapes, the same way.
A matchup card of one team (the listing named only one) is looked at again
every TEAMS_RECHECK and drawn again with both once the team's schedule
names the other (what.py; the scheduler's passes read schedules, cached
by recording_rules/schedule.py, never one request per recording).

Backdrop and Logo (#905), so a recording's details page looks like a
film's: a recording whose pictures are Tentacle's gets its 16:9 picture as
the Backdrop too (a card, TMDB's backdrop, the guide's picture or a frame;
never a title card, which only says the title again), and on a TMDB match
the title's logo (TMDB's pick in the household's artwork language, #888)
as its Logo. Each has its own state, by the same rules: set only where
there is none, never over one Tentacle didn't set (theirs), never again
once a person changed or removed it (left); a Backdrop follows the 16:9
picture when Tentacle sets a new one (a redraw, the title card instead of
a game's frame: then it goes), while it is still Tentacle's. A title
folder gets its own 16:9 picture as its Backdrop (no Logo). A few per
pass (older recordings catch up that way), never while it records.

A title folder of several recordings gets the newest recording's picture,
or for games the league card, and follows the newest while the picture is
still Tentacle's.

Off removes Tentacle's own pictures (only where Jellyfin still has the very
picture Tentacle set). A library that saves pictures next to the media is
left alone: the recordings folder is never written to.
"""
import base64
import hashlib
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from sqlalchemy.orm import Session

from models.database import (EPGProgram, LiveChannel, RecordingArtwork, RecordingBooking, RecordingRule,
                             SessionLocal, get_setting, set_setting)
from services.recording_art import cards as C
from services.recording_art import frames as F
from services.recording_art import logos as L
from services.recording_art import what as W
from services.recording_rules import match as M
from services.recording_rules import schedule as S
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)

SETTING = "recording_art_enabled"
PASS_MINUTES = 10
SETTLE = timedelta(minutes=10)      # after a recording ends: Jellyfin has read it by then
PER_PASS = 4                        # recordings given a picture per pass
POSTERS_PER_PASS = 8                # older pictures given their poster per pass
POSTER = "poster-safe"               # primary_shape of the current layout; bump it to redraw
                                    # (empty: #827's 16:9 as both; "poster": #839's, text under progress bars)
CARD_SOURCES = ("matchup", "league", "title")   # Tentacle drew the 16:9 picture too
MAX_ATTEMPTS = 4
LIVE_MINUTES = 1
FRAME_AFTER = timedelta(minutes=4)      # of the programme written before a frame is taken while it records
FRAME_EVERY = timedelta(minutes=15)     # a frame taken again from the growing file
FRAME_RETRY = timedelta(minutes=5)      # a title card while it records: a frame tried again
KEPT_SOURCES = ("matchup", "league", "tmdb", "guide")   # pictures made while recording that stay when it ends
FOLLOW_CHECKS = 30                      # live passes a finished recording's new item is looked for
VIEWER_AGE = timedelta(hours=1)
# Jellyfin resets a finished recording's DateCreated to its last write: the end
# of its padded window, give or take seconds. A second past it is still that booking's.
CLOSED_LATE = timedelta(minutes=5)
_FILE_NAME = re.compile(r"(.+?) (\d{4}(?:_\d\d){5})(?: - \d+)?\.\w+$")  # Jellyfin's name of a recording's file
PRE_PADDING = timedelta(minutes=45)     # a file begins at most this long before its programme
SAME_START = timedelta(minutes=2)
TEAMS_RECHECK = timedelta(hours=6)      # a one-team matchup card: its schedule asked again this much later
RETRY_AFTER = timedelta(hours=1)
ICON_BYTES = 8 * 1024 * 1024
FIELDS = "Path,DateCreated,Overview,Genres,MediaSources,ParentId,ChannelInfo,ProviderIds"
_lock = threading.Lock()
_timer: Optional[threading.Timer] = None
_timer_lock = threading.Lock()
_last: dict = {"at": None, "summary": None, "blocked": None, "error": None}
_viewer: dict = {"id": None, "at": None}
_teams_checked: dict = {}               # item id → when its one-team card was last looked at (None: never again)
# (league id, team id) → schedule.Schedule or None: how the passes read teams'
# schedules (the scheduler's passes: schedule.schedule; tests: a fake; None: not read)
schedule_of = None


class Defer(Exception):
    """Not now (a frame is needed and Jellyfin records): the next pass."""


# ── Jellyfin ────────────────────────────────────────────────────────────────

class Jellyfin:
    """The calls the pass makes, with Tentacle's key in a header (never in a URL)."""

    def __init__(self, url: str, key: str):
        self.url = url.rstrip("/")
        self.headers = jf_headers(key)

    def get(self, path: str, **params):
        r = requests.get(self.url + path, headers=self.headers, params=params or None, timeout=30)
        r.raise_for_status()
        return r.json() if r.content else None

    def post(self, path: str, timeout: float = 30, **params) -> tuple:
        """(status, JSON body or {}) of a POST; a refusal is an answer, not an error."""
        r = requests.post(self.url + path, headers=self.headers, params=params or None, timeout=timeout)
        try:
            body = r.json() if r.content else {}
        except ValueError:
            body = {}
        return r.status_code, body if isinstance(body, dict) else {}

    def upload(self, item_id: str, kind: str, data: bytes, content_type: str = "image/jpeg") -> None:
        # Jellyfin takes the picture base64-encoded in the body
        r = requests.post(f"{self.url}/Items/{item_id}/Images/{kind}", data=base64.b64encode(data),
                          headers={**self.headers, "Content-Type": content_type}, timeout=60)
        r.raise_for_status()

    def remove(self, item_id: str, kind: str, index: Optional[int] = None) -> None:
        at = f"/{int(index)}" if index is not None else ""
        r = requests.delete(f"{self.url}/Items/{item_id}/Images/{kind}{at}", headers=self.headers, timeout=30)
        if r.status_code != 404:
            r.raise_for_status()

    def delete_item(self, item_id: str) -> None:
        """The item and its files (the recordings space limit)."""
        r = requests.delete(f"{self.url}/Items/{item_id}", headers=self.headers, timeout=60)
        r.raise_for_status()

    def image(self, item_id: str, kind: str = "Primary") -> bytes:
        r = requests.get(f"{self.url}/Items/{item_id}/Images/{kind}", headers=self.headers, timeout=30)
        r.raise_for_status()
        return r.content

    def _file(self, item_id: str, start: int, length: int):
        return requests.get(f"{self.url}/Items/{item_id}/File",
                            headers={**self.headers, "Range": f"bytes={start}-{start + length - 1}"},
                            stream=True, timeout=F.READ_TIMEOUT)

    def file_size(self, item_id: str) -> int:
        """The size of a recording's file now (one still recording grows)."""
        with self._file(item_id, 0, 1) as r:
            r.raise_for_status()
            total = (r.headers.get("Content-Range") or "").rpartition("/")[2]
            if r.status_code != 206 or not total.isdigit():
                raise RuntimeError("Jellyfin didn't say how long the file is")
            return int(total)

    def read_file(self, item_id: str, start: int, length: int) -> bytes:
        """`length` bytes (or up to the end) of a recording's file from
        `start`: one still recording, whose stream ignores Range."""
        with self._file(item_id, start, length) as r:
            r.raise_for_status()
            if r.status_code != 206:
                raise RuntimeError("Jellyfin didn't send a part of the file")
            out = bytearray()
            for block in r.iter_content(256 * 1024):
                out += block
                if len(out) >= length:
                    break
            return bytes(out[:length])

    def read(self, item_id: str, start: int, length: int) -> bytes:
        """`length` bytes of the recording from `start`, through Jellyfin's stream."""
        with requests.get(f"{self.url}/Videos/{item_id}/stream", params={"static": "true"},
                          headers={**self.headers, "Range": f"bytes={start}-{start + length - 1}"},
                          stream=True, timeout=F.READ_TIMEOUT) as r:
            r.raise_for_status()
            if r.status_code != 206 and start > 0:
                raise RuntimeError("Jellyfin didn't send a part of the file")
            out = bytearray()
            for block in r.iter_content(256 * 1024):
                out += block
                if len(out) >= length:
                    break
            return bytes(out[:length])


def jellyfin_for(db: Session) -> Optional[Jellyfin]:
    url = (get_setting(db, "jellyfin_url", "") or "").strip()
    key = (get_setting(db, "jellyfin_api_key", "") or "").strip()
    return Jellyfin(url, key) if url and key else None


def _id(value) -> str:
    return (value or "").replace("-", "")


def _parse(value) -> Optional[datetime]:
    try:
        return datetime.strptime((value or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return None


def _tags(item: dict) -> tuple:
    tags = item.get("ImageTags") or {}
    return tags.get("Primary"), tags.get("Thumb")


def recordings_libraries(jf, any_library: bool = False) -> tuple:
    """([libraries holding Jellyfin's recordings folder that Tentacle may
    give pictures], why there are none or some are left out). `any_library`:
    every such library, also one saving pictures next to the media (the
    after-recording check writes no pictures)."""
    cfg = jf.get("/System/Configuration/livetv") or {}
    paths = [p for p in [cfg.get("RecordingPath"), cfg.get("MovieRecordingPath"), cfg.get("SeriesRecordingPath")]
             + list(cfg.get("MediaLocationsCreated") or []) if p]
    paths = {p.rstrip("/\\") for p in paths}
    ok, local = [], []
    for lib in jf.get("/Library/VirtualFolders") or []:
        locs = [(loc or "").rstrip("/\\") for loc in lib.get("Locations") or []]
        if not any(p == loc or p.startswith(loc + "/") or loc.startswith(p + "/") for p in paths for loc in locs
                   if loc):
            continue
        entry = {"id": _id(lib.get("ItemId")), "name": lib.get("Name"), "roots": set(locs) | paths}
        (local if (lib.get("LibraryOptions") or {}).get("SaveLocalMetadata") else ok).append(entry)
    if any_library:
        return ok + local, None
    why = None
    if local:
        # an item in two libraries over one folder may be saved by either:
        # any of them saving next to the media rules the folder out
        ok = []
        names = ", ".join(f"“{lib['name'] or 'Recordings'}”" for lib in local)
        why = (f"Jellyfin's {names} library saves pictures next to the recordings (“Save artwork into "
               f"media folders”), and Tentacle never writes into the recordings folder. To get pictures, "
               f"turn that off for this library in Jellyfin (Dashboard → Libraries).")
    elif not ok:
        why = "Jellyfin has no library with its recordings folder yet: it adds one with the first recording."
    return ok, why


def _children(jf, lib_id: str, folders: bool) -> list:
    params = {"ParentId": lib_id, "Recursive": "true", "Fields": FIELDS, "EnableImages": "true",
              "EnableUserData": "false"}
    if folders:
        params.update({"IsFolder": "true"})
    else:
        params.update({"IsFolder": "false", "MediaTypes": "Video"})
    return (jf.get("/Items", **params) or {}).get("Items") or []


def _item(jf, item_id: str) -> Optional[dict]:
    items = (jf.get("/Items", Ids=item_id, Fields=FIELDS, EnableImages="true", EnableUserData="false")
             or {}).get("Items") or []
    return items[0] if items else None


# ── What a recording is ─────────────────────────────────────────────────────

def _file_title(path: Optional[str]) -> str:
    """The title in the name Jellyfin gave the file ("NHL Hockey
    2026_12_26_19_00_00 - 1.ts"), or "": it stays when the item is renamed."""
    m = _FILE_NAME.match(re.split(r"[\\/]", path or "")[-1])
    return m.group(1).replace("_", " ") if m else ""


def _file_start(path: Optional[str], created: Optional[datetime]) -> tuple:
    """(when the programme starts, `created`), naive UTC. The start is in the
    name Jellyfin gave the file: the timer's, in the server's local time.
    DateCreated can't say it: Jellyfin resets it as the recording stops.
    None without such a name, or when `created` (from the file's begin to a
    day later) doesn't fit it, as with a Jellyfin in another time zone.
    Jellyfin can hand out the DateCreated of a recording it just began as
    local time marked UTC: when only that reading fits, `created` is put right."""
    m = _FILE_NAME.match(re.split(r"[\\/]", path or "")[-1])
    if not m or created is None:
        return None, created
    try:
        start = _local_to_utc(datetime.strptime(m.group(2), "%Y_%m_%d_%H_%M_%S"))
        if start - PRE_PADDING <= created <= start + timedelta(days=1):
            return start, created
        meant = _local_to_utc(created)
        if abs(meant - start) <= PRE_PADDING:
            return start, meant
    except (ValueError, OverflowError, OSError):
        pass
    return None, created


def _local_to_utc(when: datetime) -> datetime:
    return when.astimezone(timezone.utc).replace(tzinfo=None)


def _booking_of(db: Session, name: str, created: datetime, live: bool = False,
                path: Optional[str] = None, start: Optional[datetime] = None) -> Optional[RecordingBooking]:
    """The rule's booking this recording came from: the same title (the
    item's, or the one in its file's name: `path`), and `created` inside its
    padded window. `live`: it records now and `created` is when it began; its
    booking may still say booked (the bookings are checked every few minutes,
    the first picture is made within one). Not for a finished one: the next
    game of the same title is booked too. A finished one's `created` is
    mostly when it was closed (Jellyfin resets it as the recording stops):
    the end of its window, give or take seconds, where the next one of the
    same title may record already. So the window that ends there, else the
    one that begins or ends nearest. `start` (_file_start()): of those whose
    window has `created`, the one that starts then."""
    want = {M.fold(M.strip_prefix(name))} | ({M.fold(_file_title(path))} if _file_title(path) else set())
    states = ("ended", "recording", "booked") if live else ("ended", "recording")
    rows = db.query(RecordingBooking).filter(RecordingBooking.state.in_(states),
                                             RecordingBooking.start >= created - timedelta(days=1),
                                             RecordingBooking.start <= created + timedelta(days=1)).all()
    best = None
    for b in rows:
        if want.isdisjoint((M.fold(M.strip_prefix(b.title)), M.fold(b.title))):   # "Live: X" is "Live  X" in a file name
            continue
        lo = b.start - timedelta(seconds=b.pre_padding_seconds or 0)
        hi = b.stop + timedelta(seconds=b.post_padding_seconds or 0)
        if not lo - timedelta(minutes=15) <= created <= hi + (timedelta() if live else CLOSED_LATE):
            continue
        if start is not None and abs(b.start - start) <= SAME_START:
            return b
        if live:
            far = (0, abs(b.start - created))
        elif abs(hi - created) <= CLOSED_LATE:
            far = (0, abs(hi - created))
        else:
            far = (1, min(abs(lo - created), abs(hi - created)))
        if best is None or far < best[0]:
            best = (far, b)
    return best[1] if best else None


def _programme_of(db: Session, name: str, created: datetime) -> Optional[EPGProgram]:
    """The guide's programme: the same title, starting within the usual
    pre-padding after Jellyfin started the file (`created`: that, or the
    programme's start from the file's name)."""
    want = M.fold(M.strip_prefix(name))
    rows = db.query(EPGProgram).filter(EPGProgram.start >= created - timedelta(minutes=2),
                                       EPGProgram.start <= created + timedelta(minutes=45)).all()
    rows = [p for p in rows if M.fold(M.strip_prefix(p.title)) == want]
    return min(rows, key=lambda p: abs(p.start - created)) if rows else None


def context(db: Session, item: dict, created: Optional[datetime] = None) -> dict:
    """Everything known about a recording: Jellyfin's item, Tentacle's
    booking, the guide's programme. `created`: when it began recording,
    when known better than DateCreated (one still recording)."""
    live = created is not None
    name = item.get("Name") or ""
    created = created or _parse(item.get("DateCreated"))
    known = created is not None
    start, created = _file_start(item.get("Path"), created)
    created = created or datetime.utcnow()
    ticks = item.get("RunTimeTicks") or 0
    sources = item.get("MediaSources") or [{}]
    ctx = {"name": name, "description": item.get("Overview") or "", "sub_title": item.get("EpisodeTitle") or "",
           "channel": item.get("ChannelName") or "", "category": "", "genres": item.get("Genres") or [],
           "created": created, "created_known": known, "duration": ticks / 10_000_000 if ticks else 0.0,
           "size": int(sources[0].get("Size") or 0), "container": (item.get("Container") or sources[0].get("Container")
                                                                   or "").lower(),
           "start": None, "stop": None, "icon_url": None, "booking": None, "booking_state": None,
           "booking_id": None}
    b = _booking_of(db, name, created, live=live, path=item.get("Path"), start=start)
    if b is not None:
        rule = db.get(RecordingRule, b.rule_id) if b.rule_id else None
        ctx.update(start=b.start, stop=b.stop, channel=b.channel_name or ctx["channel"],
                   sub_title=b.sub_title or ctx["sub_title"], description=b.description or ctx["description"],
                   booking_state=b.state, booking_id=b.id)
        if rule is not None:
            ctx["booking"] = {"kind": rule.kind, "league": rule.league, "team": rule.team, "why": b.why or ""}
    p = None
    if b is not None:
        p = db.query(EPGProgram).filter(EPGProgram.start == b.start).all()
        p = next((x for x in p if M.fold(M.strip_prefix(x.title)) == M.fold(M.strip_prefix(b.title))), None)
    if p is None:
        p = _programme_of(db, name, start or created)
    if b is None and start is not None:
        ctx["start"] = start
    if p is not None:
        ctx.update(start=ctx["start"] or p.start, stop=ctx["stop"] or p.stop, category=p.category or "",
                   icon_url=p.icon_url, sub_title=ctx["sub_title"] or p.sub_title or "",
                   description=ctx["description"] or p.description or "")
        if not ctx["channel"]:
            ch = db.query(LiveChannel).filter(LiveChannel.epg_channel_id == p.channel_id).first()
            ctx["channel"] = ch.guide_name if ch is not None else ""
    return ctx


def subject_of(ctx: dict) -> W.Subject:
    # the game's time for the schedule: never "now" standing in for an unknown DateCreated
    start = ctx.get("start") or (ctx.get("created") if ctx.get("created_known", True) else None)
    return W.identify(ctx["name"], ctx["sub_title"], ctx["description"], ctx["channel"], ctx["category"],
                      ctx["genres"], booking=ctx["booking"], start=start, schedule_of=schedule_of)


def _read_schedules() -> None:
    """The scheduler's passes read teams' schedules (cached on disk)."""
    global schedule_of
    if schedule_of is None:
        schedule_of = S.schedule


# ── The pictures, first that works ──────────────────────────────────────────

def _tmdb_match(subject: W.Subject, tmdb, errors: Optional[list] = None) -> Optional[dict]:
    """TMDB's show or film, on a strict match only. Raises nothing: TMDB
    down or no match is None (`errors`: gets the error when TMDB was down)."""
    if tmdb is None or not subject.title:
        return None
    year = str(subject.year) if subject.year else None
    order = ("search_movie", "search_series") if subject.film else ("search_series", "search_movie")
    for how in order:
        try:
            found = getattr(tmdb, how)(subject.title, year, strict=True)
        except Exception as e:
            logger.info(f"[Recording art] TMDB not asked about “{subject.title}”: {e}")
            if errors is not None:
                errors.append(e)
            return None
        if found:
            return found
    return None


def _tmdb_image(subject: W.Subject, path: Optional[str], size: str) -> Optional[bytes]:
    from services.tmdb import TMDB_IMAGE_BASE
    if not path:
        return None
    try:
        r = requests.get(f"{TMDB_IMAGE_BASE}/{size}{path}", timeout=20)
        if r.status_code == 404:
            return b""     # gone for good: not a picture (None: not read, try again)
        r.raise_for_status()
        return r.content
    except Exception as e:
        logger.info(f"[Recording art] TMDB's picture for “{subject.title}” not read: {e}")
        return None


def _tmdb_pictures(subject: W.Subject, tmdb) -> tuple:
    """(TMDB's backdrop as 16:9, its poster as 2:3 or None) for a show or
    film, or (None, None): no match, no backdrop, TMDB down."""
    found = _tmdb_match(subject, tmdb)
    if not found:
        return None, None
    data = _tmdb_image(subject, found.get("backdrop_path"), "w1280")
    wide = C.to_16x9(data) if data else None
    if not wide:
        return None, None    # matched, but TMDB has no backdrop
    data = _tmdb_image(subject, found.get("poster_path"), "w780")
    return wide, (C.to_2x3(data) if data else None)


def _guide_picture(url: Optional[str]) -> Optional[bytes]:
    """The guide's programme picture, when it is about 16:9."""
    from services.ssrf import is_safe_url
    if not url or not is_safe_url(url):
        return None
    try:
        with requests.get(url, timeout=15, stream=True, allow_redirects=False) as r:
            if r.status_code != 200:
                return None
            data = bytearray()
            for block in r.iter_content(256 * 1024):
                data += block
                if len(data) > ICON_BYTES:
                    return None
    except Exception as e:
        logger.debug(f"[Recording art] guide picture not read: {e}")
        return None
    return C.to_16x9(bytes(data), only_if_wide=True)


def _frame(jf, item_id: str, ctx: dict, busy: bool, grabber=None) -> tuple:
    """(the best frame as a 16:9 JPEG or None, notes). Raises Defer while
    Jellyfin records (or is about to)."""
    if ctx["container"] not in F.TS_CONTAINERS or not ctx["size"] or not ctx["duration"]:
        return None, ["not an MPEG-TS recording"]
    if busy:
        raise Defer("Jellyfin is recording")
    pre = (ctx["start"] - ctx["created"]).total_seconds() if ctx["start"] else 0.0
    length = (ctx["stop"] - ctx["start"]).total_seconds() if ctx["start"] and ctx["stop"] else None
    at = F.offsets(ctx["duration"], pre, length)
    try:
        best, notes = F.best_frame(lambda s, n: jf.read(item_id, s, n), ctx["size"], ctx["duration"], at,
                                   grabber=grabber or F.grab)
    except F.FramesFailed as e:
        return None, [str(e)]
    return (C.to_16x9(best.data) if best else None), notes


def live_context(db: Session, jf, item: dict, now: datetime, probe=None) -> dict:
    """context() of a recording still recording, with how much its file
    holds: `file_size` (0: unreadable), `written` seconds (its timestamps;
    else the clock since DateCreated) and `created` = now - written."""
    iid = _id(item.get("Id"))
    size, written = 0, None
    try:
        size = jf.file_size(iid)
        written = F.written_seconds(lambda s, n: jf.read_file(iid, s, n), size, probe or F.pts_of)
    except Exception as e:
        logger.info(f"[Recording art] “{item.get('Name')}”: the growing file not read: {e}")
    if written is None:
        created = _parse(item.get("DateCreated"))
        since = (now - created).total_seconds() if created else -1
        written = since if 0 <= since <= F.MAX_WRITTEN else 0.0
    ctx = context(db, item, created=now - timedelta(seconds=written))
    ctx.update(file_size=size, written=written)
    return ctx


def _live_frame(jf, item_id: str, ctx: dict, now: datetime, grabber=None) -> tuple:
    """(the best frame of what a recording still recording has written so
    far (live_context), as a 16:9 JPEG, or None; notes). None until
    FRAME_AFTER of the programme is written. Never from after the
    programme: the padding past its end is what came on next, often the
    game a pregame show leads to, with its score."""
    if ctx["container"] not in F.TS_CONTAINERS:
        return None, ["not an MPEG-TS recording"]
    if not ctx.get("file_size"):
        return None, ["the file not read"]
    written = ctx["written"]
    pre = max(0.0, (ctx["start"] - ctx["created"]).total_seconds()) if ctx["start"] else 0.0
    of_it = min(written, (ctx["stop"] - ctx["created"]).total_seconds()) if ctx["stop"] else written
    if of_it - pre < FRAME_AFTER.total_seconds():
        return None, [f"{max(0.0, of_it - pre) / 60:.0f} min of it recorded so far"]
    at = F.live_offsets(of_it, pre)
    try:
        best, notes = F.best_frame(lambda s, n: jf.read_file(item_id, s, n), ctx["file_size"], written, at,
                                   grabber=grabber or F.grab)
    except F.FramesFailed as e:
        return None, [str(e)]
    except Exception as e:
        return None, [f"the file not read ({type(e).__name__})"]
    return (C.to_16x9(best.data) if best else None), notes


def team_logos(subject: W.Subject) -> Optional[list]:
    """A game's teams' logos from the cache, or None unless all are there."""
    if subject.kind != "game" or not subject.teams:
        return None
    pics = [L.logo(subject.league, t) for t in subject.teams[:2]]
    return pics if all(p is not None for p in pics) else None


def fetch_logos(db: Session, subject: W.Subject, budget: Optional[list]) -> None:
    """Fetches the logos a game's card still needs into the cache, while
    `budget` ([fetches left this pass]) lasts; None: no fetching."""
    if budget is None or subject.kind != "game" or not subject.teams:
        return
    try:
        L.fetch_missing(subject.league, subject.teams[:2], budget,
                        logodev_token=(get_setting(db, "logodev_api_key", "") or "").strip() or None)
    except Exception as e:
        logger.info(f"[Recording art] team logos: {type(e).__name__}: {e}")


def _cards(subject: W.Subject, ctx: dict) -> Optional[tuple]:
    """(16:9, poster, source) for a game, a league's event or nothing else
    known (the title card); None for anything else."""
    when, channel = ctx["start"] or ctx["created"], ctx["channel"]
    if subject.kind == "game" and subject.teams:
        logos = team_logos(subject)
        return (C.matchup_card(subject.league, subject.teams, subject.at, when, channel, logos=logos),
                C.matchup_poster(subject.league, subject.teams, subject.at, when, channel, logos=logos), "matchup")
    if subject.kind in ("game", "event"):
        return (C.league_card(subject.league, subject.title, when, channel),
                C.league_poster(subject.league, subject.title, when, channel), "league")
    return None


def _title_cards(subject: W.Subject, ctx: dict) -> tuple:
    when, channel = ctx["start"] or ctx["created"], ctx["channel"]
    title = subject.title or ctx["name"]
    return C.title_card(title, when, channel), C.title_poster(title, when, channel)


def _poster_of_wide(wide: bytes, subject: W.Subject, ctx: dict) -> Optional[bytes]:
    return C.poster_from_wide(wide, subject.title or ctx["name"], ctx["start"] or ctx["created"], ctx["channel"])


NO_FRAME = "a game: the title card, as a frame could show the score"


def no_frame(subject: W.Subject, ctx: dict) -> bool:
    """A game no card is drawn for: never a frame of it (#1148)."""
    return W.could_show_score(subject, ctx["name"], ctx["sub_title"], ctx["category"], ctx["genres"])


def make_picture(jf, item_id: str, ctx: dict, subject: W.Subject, tmdb=None, busy: bool = False,
                 grabber=None, live_at: Optional[datetime] = None) -> tuple:
    """(16:9 JPEG, 2:3 JPEG, source, what it shows): the first source that
    works. `live_at`: it still records (the frame from what is written by then)."""
    cards = _cards(subject, ctx)
    if cards:
        return cards[0], cards[1], cards[2], subject.describe()
    wide, poster = _tmdb_pictures(subject, tmdb)
    if wide:
        return wide, poster or _poster_of_wide(wide, subject, ctx), "tmdb", subject.describe()
    wide = _guide_picture(ctx["icon_url"])
    if wide:
        return wide, _poster_of_wide(wide, subject, ctx), "guide", "the guide's picture"
    if no_frame(subject, ctx):
        wide, poster = _title_cards(subject, ctx)
        return wide, poster, "title", NO_FRAME
    if live_at is not None and "written" in ctx:
        wide, notes = _live_frame(jf, item_id, ctx, live_at, grabber)
    else:
        wide, notes = _frame(jf, item_id, ctx, busy, grabber)
    if wide:
        return wide, _poster_of_wide(wide, subject, ctx), "frame", "; ".join(notes)[:250]
    wide, poster = _title_cards(subject, ctx)
    return wide, poster, "title", ("no frame: " + "; ".join(notes))[:250] if notes else subject.title


def redraw(jf, item_id: str, ctx: dict, subject: W.Subject, source: Optional[str], tmdb=None) -> tuple:
    """(poster, 16:9 or None, the source it now is) for a recording whose pictures an older layout
    drew: both drawn again for a card (a game whose card can't be made
    again gets the title card), else the poster only (`make_poster`)."""
    if source in CARD_SOURCES:
        cards = _cards(subject, ctx) if source != "title" else None
        wide, poster = cards[:2] if cards else _title_cards(subject, ctx)
        return poster, wide, (source if cards else "title")
    return make_poster(jf, item_id, ctx, subject, source, tmdb=tmdb), None, source


def make_poster(jf, item_id: str, ctx: dict, subject: W.Subject, source: Optional[str], tmdb=None) -> Optional[bytes]:
    """The poster for a recording whose 16:9 picture Tentacle set before
    posters existed: drawn again for a card, TMDB's for a TMDB match, else
    the 16:9 picture (its Thumb) on a poster."""
    cards = _cards(subject, ctx)
    if source in ("matchup", "league") and cards:
        return cards[1]
    if source == "title":
        return _title_cards(subject, ctx)[1]
    if source == "tmdb":
        found = _tmdb_match(subject, tmdb)
        data = _tmdb_image(subject, (found or {}).get("poster_path"), "w780")
        poster = C.to_2x3(data) if data else None
        if poster:
            return poster
    return _poster_of_wide(jf.image(item_id, "Thumb"), subject, ctx)


# ── The pass ────────────────────────────────────────────────────────────────

def enabled(db: Session) -> bool:
    return (get_setting(db, SETTING, "true") or "true").strip().lower() not in ("false", "0", "off", "no")


def _busy(jf, now: datetime) -> tuple:
    """(Jellyfin records now or within 20 min, [(folded name, recording start)] of what records now)."""
    from routers.recordings import busy_from_timers
    from routers.livetv import _parse_timer_date, _timer_seconds
    timers = (jf.get("/LiveTv/Timers") or {}).get("Items") or []
    b = busy_from_timers(timers, now)
    now_on = []
    for t in timers:
        start = _parse_timer_date(t.get("StartDate"))
        end = _parse_timer_date(t.get("EndDate"))
        if start is None or t.get("Status") not in ("InProgress", "New"):
            continue
        s = start - timedelta(seconds=_timer_seconds(t.get("PrePaddingSeconds")))
        e = (end or start) + timedelta(seconds=_timer_seconds(t.get("PostPaddingSeconds")))
        if t.get("Status") == "InProgress" or s <= now <= e:
            now_on.append((M.fold(M.strip_prefix(t.get("Name"))), s))
    return bool(b["recording"] or b["starting_soon"]), now_on


def _finished(item: dict, ctx: dict, now: datetime, now_on: list) -> bool:
    if ctx["booking_state"] == "recording":
        return False
    name = M.fold(M.strip_prefix(item.get("Name")))
    if any(n == name and ctx["created"] >= s - timedelta(minutes=2) for n, s in now_on):
        return False
    if not ctx["duration"]:
        return ctx["created"] + timedelta(hours=24) <= now   # never probed: a day later
    return ctx["created"] + timedelta(seconds=ctx["duration"]) + SETTLE <= now


def _set(jf, item_id: str, wide: bytes, poster: Optional[bytes]) -> tuple:
    """Primary the poster (the 16:9 picture when there is none), Thumb the 16:9."""
    jf.upload(item_id, "Primary", poster or wide)
    jf.upload(item_id, "Thumb", wide)
    after = _item(jf, item_id) or {}
    return _tags(after)


def _row(db: Session, rows: dict, item: dict, kind: str) -> RecordingArtwork:
    iid = _id(item.get("Id"))
    row = rows.get(iid)
    if row is None:
        row = RecordingArtwork(item_id=iid, kind=kind, name=(item.get("Name") or "")[:200], attempts=0)
        db.add(row)
        rows[iid] = row
    return row


def _still_ours(row: RecordingArtwork, item: dict) -> bool:
    return _tags(item) == (row.primary_tag, row.thumb_tag)


def _still_ours_by_id(jf, row: RecordingArtwork) -> bool:
    if jf is None:
        return False
    fresh = _item(jf, row.item_id)
    return fresh is not None and _still_ours(row, fresh)


def reconcile(db: Session, rows: dict, items: dict, jf=None) -> int:
    """Pictures Tentacle set that a person changed or removed since: left
    for good. Rows of items that are gone are dropped. Returns how many
    changed. After a picture is replaced, Jellyfin's library listing can
    keep the old tags for a while (a read by id has the new ones), so a
    listing that differs is asked again by id (`jf`) before it counts."""
    n = 0
    for iid, row in list(rows.items()):
        item = items.get(iid)
        if row.while_recording == 1:
            continue    # the live pass's (follow_finished)
        if item is None:
            _forget(row)
            db.delete(row)
            rows.pop(iid)
            n += 1
        elif row.state == "set" and not _still_ours(row, item) and not _still_ours_by_id(jf, row):
            row.state, row.updated_at = "left", datetime.utcnow()
            row.detail = "changed or removed in Jellyfin: left as it is"
            n += 1
    return n


def give_picture(db: Session, jf, item: dict, row: RecordingArtwork, tmdb=None, busy: bool = False,
                 grabber=None, ctx: Optional[dict] = None, logo_budget: Optional[list] = None,
                 live_at: Optional[datetime] = None) -> str:
    """One recording: make its picture and set it. Returns the row's state.
    `live_at`: it still records (while_recording)."""
    iid = _id(item.get("Id"))
    ctx = ctx or context(db, item)
    subject = subject_of(ctx)
    fetch_logos(db, subject, logo_budget)
    wide, poster, source, detail = make_picture(jf, iid, ctx, subject, tmdb=tmdb, busy=busy, grabber=grabber,
                                                live_at=live_at)
    # someone (or Jellyfin's own frame grab) may have set one meanwhile
    fresh = _item(jf, iid)
    if fresh is None:
        return "gone"
    if any(_tags(fresh)):
        row.state, row.detail = "theirs", "had a picture Tentacle didn't set"
        return row.state
    primary, thumb = _set(jf, iid, wide, poster)
    row.state, row.source, row.detail = "set", source, (detail or "")[:250]
    row.primary_tag, row.thumb_tag = primary, thumb
    row.primary_shape = POSTER if poster else None
    row.team_logos = 1 if source == "matchup" and team_logos(subject) else None
    row.made_from = subject.league["id"] if subject.league and subject.kind in ("game", "event") else None
    row.while_recording = 1 if live_at is not None else None
    row.updated_at = live_at or datetime.utcnow()
    if live_at is not None:
        row.path = item.get("Path")
        _keep(row, wide, poster)
    logger.info(f"[Recording art] “{item.get('Name')}”{' (recording)' if live_at else ''}: {source} "
                f"({subject.describe()})")
    return row.state


def refresh_frame(db: Session, jf, item: dict, row: RecordingArtwork, now: datetime, grabber=None,
                  probe=None) -> bool:
    """A recording still recording whose picture is a frame or a title
    card Tentacle set: a frame from what it has written by now, both
    shapes, while both pictures are still Tentacle's. True when set."""
    iid = _id(item.get("Id"))
    plain = context(db, item)
    if no_frame(subject_of(plain), plain):
        row.updated_at = now
        return _title_instead(jf, item, row, plain, now)
    ctx = live_context(db, jf, item, now, probe)
    subject = subject_of(ctx)
    wide, notes = _live_frame(jf, iid, ctx, now, grabber)
    row.updated_at = now     # tried: the next in FRAME_RETRY / FRAME_EVERY
    if not wide:
        if row.source == "title":
            row.detail = ("no frame yet: " + "; ".join(notes))[:250]
        return False
    poster = _poster_of_wide(wide, subject, ctx)
    fresh = _item(jf, iid)
    if fresh is None or not _still_ours(row, fresh):
        return False    # a person changed it meanwhile: the next pass leaves it
    row.primary_tag, row.thumb_tag = _set(jf, iid, wide, poster)
    row.source, row.detail = "frame", "; ".join(notes)[:250]
    row.primary_shape = POSTER if poster else None
    _keep(row, wide, poster)
    logger.info(f"[Recording art] “{item.get('Name')}” (recording): frame")
    return True


def _title_instead(jf, item: dict, row: RecordingArtwork, ctx: dict, now: datetime) -> bool:
    """A game whose picture Tentacle set is a frame (taken before #1148, or
    before the guide said it is a game): the title card instead, while
    both pictures are still Tentacle's. Never reads the recording. True
    when set."""
    if row.source != "frame":
        return False
    iid = _id(item.get("Id"))
    fresh = _item(jf, iid)
    if fresh is None or not _still_ours(row, fresh):
        return False
    wide, poster = _title_cards(subject_of(ctx), ctx)
    row.primary_tag, row.thumb_tag = _set(jf, iid, wide, poster)
    row.source, row.detail = "title", NO_FRAME
    row.primary_shape = POSTER if poster else None
    if row.while_recording == 1:
        _keep(row, wide, poster)
    logger.info(f"[Recording art] “{item.get('Name')}”: a game, the title card instead of a frame")
    return True


def _kept_path(row: RecordingArtwork, kind: str) -> str:
    key = hashlib.sha1((row.path or row.item_id).encode()).hexdigest()[:20]
    return os.path.join(os.getenv("DATA_DIR", "/data"), "recording_art_live", f"{key}-{kind}.jpg")


def _keep(row: RecordingArtwork, wide: bytes, poster: Optional[bytes]) -> None:
    """A copy of the pictures set while it records, for the finished item."""
    try:
        os.makedirs(os.path.dirname(_kept_path(row, "wide")), exist_ok=True)
        for kind, data in (("wide", wide), ("poster", poster)):
            if data:
                with open(_kept_path(row, kind), "wb") as f:
                    f.write(data)
            elif os.path.exists(_kept_path(row, kind)):
                os.remove(_kept_path(row, kind))
    except OSError as e:
        logger.info(f"[Recording art] the picture of “{row.name}” not kept: {e}")


def _kept(row: RecordingArtwork) -> tuple:
    out = []
    for kind in ("wide", "poster"):
        try:
            with open(_kept_path(row, kind), "rb") as f:
                out.append(f.read())
        except OSError:
            out.append(None)
    return tuple(out)


def _forget(row: RecordingArtwork) -> None:
    if not row.path:
        return
    for kind in ("wide", "poster"):
        try:
            os.remove(_kept_path(row, kind))
        except OSError:
            pass


def follow_finished(db: Session, jf, rows: list, videos: dict, now: datetime) -> int:
    """Rows of recordings that were recording and aren't any more: the
    finished item (the same file; Jellyfin gives it another id) gets the
    picture set while it recorded, at once, and the row becomes its. A
    card, TMDB's or the guide's picture is final; a frame or a title card
    is made again from the finished file later (while_recording 2). The
    same item finished in place: the same. No new item after
    FOLLOW_CHECKS passes, or it has a picture of its own: the row goes.
    Returns how many moved."""
    by_path = {(v.get("Path") or ""): v for v in videos.values() if v.get("Path")}
    known = {r.item_id for r in db.query(RecordingArtwork.item_id).all()}
    n = 0
    for row in rows:
        after = 2 if row.source not in KEPT_SOURCES else None
        if row.item_id in videos:
            row.while_recording = after     # finished in place: take_over() when due
            _forget(row)
            continue
        new = by_path.get(row.path or "")
        if new is None:
            row.attempts = (row.attempts or 0) + 1
            if row.attempts >= FOLLOW_CHECKS:
                logger.info(f"[Recording art] “{row.name}”: no finished item found, its row dropped")
                _forget(row)
                db.delete(row)
            continue
        nid = _id(new.get("Id"))
        wide, poster = _kept(row)
        if nid in known or any(_tags(new)) or not wide:
            _forget(row)
            db.delete(row)    # its own picture, or the pass above makes one
            continue
        primary, thumb = _set(jf, nid, wide, poster)
        row.item_id, row.name = nid, (new.get("Name") or row.name or "")[:200]
        row.backdrop_tag = row.backdrop_from = row.backdrop_state = None
        row.logo_tag = row.logo_state = row.logo_lang = None
        row.primary_tag, row.thumb_tag, row.attempts = primary, thumb, 0
        row.while_recording, row.updated_at = after, now
        _forget(row)
        n += 1
        logger.info(f"[Recording art] “{row.name}” finished: its picture moved to the finished item")
    return n


def take_over(db: Session, jf, item: dict, row: RecordingArtwork, tmdb=None, busy: bool = False,
              grabber=None, logo_budget: Optional[list] = None) -> str:
    """A finished recording whose picture Tentacle set while it recorded
    (and is still Tentacle's): a card, TMDB's or the guide's picture stays;
    a frame or a title card is made again from the finished file, in
    place of the one set while recording. Returns the row's state. Raises
    Defer (a frame is needed and Jellyfin records): later, the picture
    from while it recorded stays meanwhile."""
    if row.source in KEPT_SOURCES:
        row.while_recording = None
        _forget(row)
        return row.state
    iid = _id(item.get("Id"))
    ctx = context(db, item)
    subject = subject_of(ctx)
    fetch_logos(db, subject, logo_budget)
    wide, poster, source, detail = make_picture(jf, iid, ctx, subject, tmdb=tmdb, busy=busy, grabber=grabber)
    fresh = _item(jf, iid)
    if fresh is None:
        return "gone"
    if not _still_ours(row, fresh):
        return row.state    # reconcile() marks it left
    row.primary_tag, row.thumb_tag = _set(jf, iid, wide, poster)
    row.source, row.detail = source, (detail or "")[:250]
    row.primary_shape = POSTER if poster else None
    row.team_logos = 1 if source == "matchup" and team_logos(subject) else None
    row.made_from = subject.league["id"] if subject.league and subject.kind in ("game", "event") else None
    row.while_recording, row.updated_at = None, datetime.utcnow()
    _forget(row)
    logger.info(f"[Recording art] “{item.get('Name')}” finished: {source} ({subject.describe()})")
    return row.state


def _pictures_of(jf, item: dict, title: Optional[str]) -> tuple:
    """(16:9, poster) from a recording's own pictures, for its title folder:
    its Thumb (else its Primary) as the 16:9, its Primary as the poster
    when that is one, else the 16:9 on a poster."""
    iid = _id(item.get("Id"))
    primary, thumb = _tags(_item(jf, iid) or item)    # this pass may just have set them
    primary_data = jf.image(iid, "Primary") if primary else None
    wide = C.to_16x9(jf.image(iid, "Thumb") if thumb else primary_data)
    if not wide:
        return None, None
    poster = C.to_2x3(primary_data) if primary_data else None
    return wide, poster or C.poster_from_wide(wide, W.clean_title(title or item.get("Name"))[0], None, None)


def upgrade_posters(db: Session, jf, items: dict, rows: dict, tmdb=None, limit: int = POSTERS_PER_PASS) -> int:
    """Recordings whose pictures an older layout drew (primary_shape not
    POSTER): the Primary becomes the current poster, and a 16:9 card
    Tentacle drew is drawn again, while both are still the pictures
    Tentacle set. Returns how many."""
    n = 0
    for iid, row in rows.items():
        if n >= limit:
            break
        item = items.get(iid)
        if row.kind != "recording" or row.state != "set" or row.primary_shape == POSTER or item is None \
                or not _still_ours(row, item) or not row.thumb_tag:
            continue
        try:
            ctx = context(db, item)
            subject = subject_of(ctx)
            poster, wide, source = redraw(jf, iid, ctx, subject, row.source, tmdb=tmdb)
            if not poster:
                continue
            fresh = _item(jf, iid)
            if fresh is None or not _still_ours(row, fresh):
                continue    # a person changed it meanwhile: reconcile() leaves it
            jf.upload(iid, "Primary", poster)
            if wide:
                jf.upload(iid, "Thumb", wide)
            primary, thumb = _tags(_item(jf, iid) or {})
            row.primary_tag, row.thumb_tag = primary, thumb
            row.primary_shape, row.updated_at = POSTER, datetime.utcnow()
            if source == "title" and row.source != "title":
                row.source, row.detail = "title", "the card couldn't be drawn again: the title card"
            if row.source == "matchup" and wide:
                row.team_logos = 1 if team_logos(subject) else None
                row.detail = subject.describe()[:250]
            n += 1
        except Exception as e:
            logger.warning(f"[Recording art] poster for “{item.get('Name')}”: {e}")
        db.commit()
    return n


def upgrade_games(db: Session, jf, items: dict, rows: dict, limit: int = POSTERS_PER_PASS) -> int:
    """Finished recordings of games whose picture is a frame Tentacle set
    (before #1148): the title card instead, a few per pass, while both
    pictures are still Tentacle's. Returns how many."""
    n = 0
    for iid, row in rows.items():
        if n >= limit:
            break
        item = items.get(iid)
        if row.kind != "recording" or row.state != "set" or row.source != "frame" or row.while_recording == 1 \
                or item is None or not _still_ours(row, item):
            continue
        try:
            ctx = context(db, item)
            if no_frame(subject_of(ctx), ctx) and _title_instead(jf, item, row, ctx, datetime.utcnow()):
                row.updated_at = datetime.utcnow()
                n += 1
        except Exception as e:
            logger.warning(f"[Recording art] title card for “{item.get('Name')}”: {e}")
        db.commit()
    return n


def upgrade_logos(db: Session, jf, items: dict, rows: dict, budget: Optional[list] = None,
                  limit: int = POSTERS_PER_PASS) -> int:
    """Matchup cards Tentacle drew without logos: drawn again with both
    teams' logos (both shapes) once logos.py has them, while both pictures
    are still the ones Tentacle set. Returns how many."""
    n = 0
    for iid, row in rows.items():
        if n >= limit:
            break
        item = items.get(iid)
        if row.kind != "recording" or row.state != "set" or row.source != "matchup" or row.team_logos \
                or item is None or not _still_ours(row, item):
            continue
        try:
            ctx = context(db, item)
            subject = subject_of(ctx)
            fetch_logos(db, subject, budget)
            if team_logos(subject) is None:
                continue
            wide, poster, _source = _cards(subject, ctx)
            fresh = _item(jf, iid)
            if fresh is None or not _still_ours(row, fresh):
                continue    # a person changed it meanwhile: reconcile() leaves it
            primary, thumb = _set(jf, iid, wide, poster)
            row.primary_tag, row.thumb_tag = primary, thumb
            row.primary_shape, row.team_logos, row.updated_at = POSTER, 1, datetime.utcnow()
            row.detail = subject.describe()[:250]
            n += 1
            logger.info(f"[Recording art] “{item.get('Name')}”: matchup drawn again with logos")
        except Exception as e:
            logger.warning(f"[Recording art] logos for “{item.get('Name')}”: {e}")
        db.commit()
    return n


def _one_team(row: RecordingArtwork) -> bool:
    """A matchup card that shows one team (its detail is what it shows:
    "NHL: Philadelphia Flyers", against "NHL: A vs B" / "NHL: A @ B")."""
    d = row.detail or ""
    return row.source == "matchup" and ":" in d and " vs " not in d and " @ " not in d


def upgrade_teams(db: Session, jf, items: dict, rows: dict, now: datetime, budget: Optional[list] = None,
                  limit: int = POSTERS_PER_PASS) -> int:
    """Matchup cards of one team: drawn again with both (both shapes) once
    the team's schedule names the other, while both pictures are still the
    ones Tentacle set; each looked at every TEAMS_RECHECK. Returns how many."""
    n = 0
    if schedule_of is None:
        return n
    for iid, row in rows.items():
        if n >= limit:
            break
        item = items.get(iid)
        if row.kind != "recording" or row.state != "set" or row.while_recording or not _one_team(row) \
                or item is None or not _still_ours(row, item):
            continue
        if iid in _teams_checked:
            last = _teams_checked[iid]
            if last is None or last + TEAMS_RECHECK > now:
                continue
        _teams_checked[iid] = now
        try:
            # the team the card shows is the one: the listing read again can name
            # another (two same-named recordings at once share a booking lookup)
            shown = W.shown_team(row.detail)
            if shown is None or not S.supported(shown.league["id"]):
                _teams_checked[iid] = None   # no schedule will ever say: never again
                continue
            ctx = context(db, item)
            subject = subject_of(ctx)
            if subject.kind != "game" or len(subject.teams) != 2 or subject.league["id"] != shown.league["id"] \
                    or shown.teams[0]["id"] not in {t["id"] for t in subject.teams}:
                start = ctx.get("start") or (ctx["created"] if ctx.get("created_known", True) else None)
                shown.title = subject.title
                subject = W.with_opponent(shown, ctx["description"], start, schedule_of)
            if len(subject.teams) != 2:
                continue
            fetch_logos(db, subject, budget)
            wide, poster, _source = _cards(subject, ctx)
            fresh = _item(jf, iid)
            if fresh is None or not _still_ours(row, fresh):
                continue    # a person changed it meanwhile: reconcile() leaves it
            primary, thumb = _set(jf, iid, wide, poster)
            row.primary_tag, row.thumb_tag = primary, thumb
            row.primary_shape, row.updated_at = POSTER, datetime.utcnow()
            row.team_logos = 1 if team_logos(subject) else None
            row.detail = subject.describe()[:250]
            _teams_checked.pop(iid, None)
            n += 1
            logger.info(f"[Recording art] “{item.get('Name')}”: matchup drawn again with both teams "
                        f"({subject.describe()})")
        except Exception as e:
            logger.warning(f"[Recording art] teams for “{item.get('Name')}”: {e}")
        db.commit()
    return n


def _folders(db: Session, jf, folders: list, videos: list, rows: dict, roots: set = frozenset()) -> int:
    """Title folders of several recordings: the newest recording's picture,
    or the league card when they are games. Returns pictures set. The
    recordings folder itself (`roots`) is the library's, never a title's."""
    by_parent: dict = {}
    for v in videos:
        by_parent.setdefault(_id(v.get("ParentId")), []).append(v)
    n = redrawn = 0
    for f in folders:
        fid = _id(f.get("Id"))
        if (f.get("Path") or "").rstrip("/\\") in roots or f.get("Type") in ("CollectionFolder", "UserRootFolder"):
            continue
        kids = by_parent.get(fid) or []
        if not kids:
            continue
        newest = max(kids, key=lambda v: v.get("DateCreated") or "")
        nrow = rows.get(_id(newest.get("Id")))
        row = rows.get(fid)
        if row is not None and row.state == "off" and any(_tags(f)) and any(_tags(_item(jf, fid) or {})):
            row.state = "theirs"    # set while it was off (by a person; the listing can keep removed tags): never touched
            continue
        if row is not None and row.state in ("left", "theirs"):
            continue
        if row is None and any(_tags(f)):
            _row(db, rows, f, "folder").state = "theirs"
            continue
        if row is not None and row.state == "set" and not _still_ours(row, f):
            continue    # reconcile() marks it left
        # the newest's picture now (this pass may just have set it)
        picture = nrow.primary_tag if nrow is not None and nrow.state == "set" else _tags(newest)[0]
        if nrow is not None and nrow.state == "set" and nrow.made_from:
            want = f"league:{nrow.made_from}"
        elif picture:
            want = f"child:{_id(newest.get('Id'))}:{picture}"
        else:
            continue    # the newest has no picture yet
        if row is not None and row.state == "set" and row.made_from == want:
            if row.primary_shape == POSTER or redrawn >= POSTERS_PER_PASS:
                continue
            redrawn += 1    # an older layout's: drawn again, a few per pass
        try:
            if want.startswith("league:"):
                from services.recording_rules import leagues as LG
                lg = LG.league(nrow.made_from)
                ctx = context(db, newest)
                title = W.clean_title(f.get("Name"))[0]
                wide = C.league_card(lg, title, None, ctx["channel"]) if lg else None
                poster = C.league_poster(lg, title, None, ctx["channel"]) if lg else None
            else:
                wide, poster = _pictures_of(jf, newest, f.get("Name"))
            if not wide:
                continue
            row = _row(db, rows, f, "folder")
            primary, thumb = _set(jf, fid, wide, poster)
            row.primary_shape = POSTER if poster else None
            row.state, row.source, row.made_from = "set", want.split(":")[0], want
            row.primary_tag, row.thumb_tag, row.updated_at = primary, thumb, datetime.utcnow()
            row.detail = "the league card" if want.startswith("league:") else f"the picture of “{newest.get('Name')}”"
            n += 1
        except Exception as e:
            logger.warning(f"[Recording art] folder “{f.get('Name')}”: {e}")
        db.commit()
    return n


# ── Backdrop and Logo (#905) ────────────────────────────────────────────────

BACKDROP_SOURCES = ("matchup", "league", "tmdb", "guide", "frame")   # a title card only says the title again
LOGO_SIZE = "w500"


def _backdrops(item: Optional[dict]) -> list:
    return list((item or {}).get("BackdropImageTags") or [])


def _logo(item: Optional[dict]) -> Optional[str]:
    return ((item or {}).get("ImageTags") or {}).get("Logo")


def wants_backdrop(row: RecordingArtwork, rows: dict, game_frame=None) -> bool:
    """Its 16:9 picture as the details page's background: a recording's
    from a card, TMDB, the guide or a frame; a folder's unless it is the
    newest recording's title card, or its frame of a game (`game_frame`:
    the child's id → it is one, #1148)."""
    if row.kind == "folder":
        if row.source == "league":
            return True
        child = rows.get((row.made_from or "").split(":")[1]) if (row.made_from or "").startswith("child:") else None
        if child is None or child.state != "set":
            return True     # the newest's own picture (a person's): as it is
        if child.source == "frame" and game_frame is not None:
            return not game_frame(child.item_id)
        return child.source in BACKDROP_SOURCES
    return row.source in BACKDROP_SOURCES


def _clear_backdrop(row: RecordingArtwork, state: Optional[str] = None) -> None:
    row.backdrop_tag = row.backdrop_from = None
    row.backdrop_state = state


def _sent(data: bytes) -> str:
    """What a picture sent is known by until its answer is in: its size
    (Jellyfin stores an upload as sent and lists each file's Size)."""
    return f"size:{len(data)}"


def _settle(jf, iid: str, kind: str, sent: Optional[str], tag: Optional[str]) -> tuple:
    """(tag, state) of a picture sent: Tentacle's is the file of that kind
    with the size it sent (Jellyfin keeps uploads as sent); none of that
    kind = it didn't land (set again); only others = theirs. (sent,
    "pending") while Jellyfin can't be asked."""
    if not tag:
        return None, None
    try:
        infos = jf.get(f"/Items/{iid}/Images") or []
    except Exception:
        return sent, "pending"
    mine = next((i for i in infos if i.get("ImageType") == kind and sent == f"size:{i.get('Size')}"), None)
    if mine is not None:
        return mine.get("ImageTag") or tag, "set"
    return (None, "theirs") if any(i.get("ImageType") == kind for i in infos) else (None, None)


def _settle_backdrop(jf, row: RecordingArtwork, tags: list) -> None:
    tag, state = _settle(jf, row.item_id, "Backdrop", row.backdrop_tag, tags[0] if tags else None)
    if state == "pending":
        return
    if state is None:
        _clear_backdrop(row)     # it didn't land: set again
    elif state == "theirs":
        _clear_backdrop(row, "theirs")
    else:
        row.backdrop_tag, row.backdrop_state = tag, "set"


def _settle_logo(jf, row: RecordingArtwork, tag: Optional[str]) -> None:
    sent, _bar, old = (row.logo_tag or "").partition("|")    # "size:N|<old tag>": sent over Tentacle's own
    if old and tag == old:
        row.logo_tag, row.logo_state, row.logo_lang = old, "set", None    # didn't land: the old one, picked again
        return
    tag, state = _settle(jf, row.item_id, "Logo", sent, tag)
    if state == "pending":
        return
    row.logo_tag, row.logo_state = tag, state
    if state != "set":
        row.logo_lang = None


REFUSED = (400, 413, 415, 422)


def _refused(e: Exception) -> bool:
    """Jellyfin refused the picture itself (400, 413, 415, 422): nothing
    saved. Anything else (a 5xx after the file was written, a proxy's 408
    or 429) is settled next pass, as a lost answer."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    return status in REFUSED


_refusals: dict = {}     # (item id, "Backdrop" | "Logo") → uploads Jellyfin refused (3: given up)
REFUSALS = 3


def _save(db: Optional[Session]) -> None:
    """What is about to happen is on record first: a lost answer or a
    restart midway is never read back as a person's doing."""
    if db is not None:
        db.commit()


def _refusal(row: RecordingArtwork, kind: str) -> bool:
    """One more refused upload; True once it is given up."""
    key = (row.item_id, kind)
    _refusals[key] = _refusals.get(key, 0) + 1
    if _refusals[key] < REFUSALS:
        return False
    _refusals.pop(key, None)
    return True


def _game_frame(db: Optional[Session], item: Optional[dict]) -> bool:
    """A recording whose frame could show the score (#1148)."""
    if db is None or item is None:
        return False
    ctx = context(db, item)
    return no_frame(subject_of(ctx), ctx)


def _sync_backdrop(jf, item: dict, row: RecordingArtwork, rows: dict, db: Optional[Session] = None,
                   items: Optional[dict] = None) -> int:
    """The Backdrop of one item whose pictures are Tentacle's. Returns writes.
    Jellyfin appends a Backdrop uploaded without an index, so one is only
    ever uploaded into an item with none (a replace removes Tentacle's own
    first, and only when it is the item's one Backdrop). States on record
    before each write: pending (an upload), removing (a delete)."""
    if row.backdrop_state in ("left", "theirs", "refused"):
        return 0
    want = wants_backdrop(row, rows, lambda cid: _game_frame(db, (items or {}).get(cid)))
    if not row.backdrop_tag and not want and row.backdrop_state not in ("pending", "removing"):
        return 0
    if row.backdrop_tag and want and row.backdrop_state == "set" and row.backdrop_from == row.thumb_tag \
            and row.backdrop_tag in _backdrops(item):
        return 0    # up to date (the listing says so; anything else is asked by id)
    if want and row.source == "frame" and db is not None and row.backdrop_from != row.thumb_tag:
        want = not _game_frame(db, item)    # an older frame of a game: could show the score (#1148)
        if not want and not row.backdrop_tag:
            return 0
    iid = row.item_id
    fresh = _item(jf, iid)
    if fresh is None:
        return 0
    tags = _backdrops(fresh)
    if row.backdrop_state == "pending":
        _settle_backdrop(jf, row, tags)
        return 0     # the next pass goes on from what it is now
    if row.backdrop_state == "removing":
        if row.backdrop_tag not in tags:
            _clear_backdrop(row)        # Tentacle's delete went through, its answer lost
            return 0
        row.backdrop_state = "set"      # it didn't: as before
    if row.backdrop_tag:
        if row.backdrop_tag not in tags:
            _clear_backdrop(row, "left")    # a person removed or changed it: theirs from now on
            return 0
        if not want:
            row.backdrop_state = "removing"
            _save(db)
            jf.remove(iid, "Backdrop", tags.index(row.backdrop_tag))
            _clear_backdrop(row)
            logger.info(f"[Recording art] “{item.get('Name')}”: its background removed (its picture no longer is one)")
            return 1
        if row.backdrop_from == row.thumb_tag:
            return 0
        if len(tags) != 1:
            row.backdrop_from = row.thumb_tag    # someone added one of their own: ours stays as it is
            return 0
        data = jf.image(iid, "Thumb")          # before the old one goes: a failed read changes nothing
        row.backdrop_state = "removing"
        _save(db)
        jf.remove(iid, "Backdrop", 0)
        _clear_backdrop(row)
        writes = 2
    else:
        if tags:
            row.backdrop_state = "theirs"
            return 0
        data = jf.image(iid, "Thumb")
        writes = 1
    # should the answer be lost (or Tentacle restart), the next pass looks at what is there
    row.backdrop_state, row.backdrop_from, row.backdrop_tag = "pending", row.thumb_tag, _sent(data)
    _save(db)
    try:
        jf.upload(iid, "Backdrop", data)
    except requests.HTTPError as e:
        if _refused(e):
            _clear_backdrop(row, "refused" if _refusal(row, "Backdrop") else None)
        raise
    _refusals.pop((iid, "Backdrop"), None)
    after = _backdrops(_item(jf, iid))
    if not after:
        return writes    # not listed yet: settled next pass
    _settle_backdrop(jf, row, after)    # its own by size (another may have come meanwhile)
    if row.backdrop_state == "set":
        logger.info(f"[Recording art] “{item.get('Name')}”: background set")
    return writes


def _logo_png(data: Optional[bytes]) -> Optional[bytes]:
    """TMDB's logo as a PNG (transparency kept), or None: not a picture."""
    if not data:
        return None
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
        out = io.BytesIO()
        img.convert("RGBA").save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


def _art_language(db: Session) -> Optional[str]:
    """The household's artwork language (#888), worked out again now, or
    None while it is only the fallback (no admin pick, Jellyfin's not read
    yet, e.g. Tentacle started before Jellyfin): logos aren't picked again
    over a language that isn't known."""
    from services import artwork_language as A
    lang = A.refresh(db)
    return lang if (A.chosen(db) or A.jellyfin_language(db)) else None


def _other_language(had: Optional[str], lang: Optional[str]) -> bool:
    """A known language now that the logo wasn't picked in (one picked while
    the language wasn't known, `had` None, is picked again once it is)."""
    return lang is not None and had != lang


_logo_misses: dict = {}     # item id → TMDB logo downloads that weren't a picture (3: given up)
_stale: dict = {}           # item id → TMDB answers still in the old language (3: given up in this one)
_failing: dict = {}         # item id → passes its background or logo failed with an error (3: skipped)


def _sync_logo(db: Session, jf, item: dict, row: RecordingArtwork, tmdb, lang: Optional[str] = None,
               pass_state: Optional[dict] = None) -> int:
    """The Logo of a recording whose pictures came from a TMDB match, in the
    household's artwork language (#888): TMDB's pick, with the language
    TMDB picked it in (`logo_lang`); picked again when the household's
    changes, the old one replaced only once a new one is in hand. Returns
    writes, and 1 for a TMDB question that wrote nothing (the pass's budget
    counts those too); after TMDB fails once, not asked again this pass."""
    pass_state = pass_state if pass_state is not None else {}
    if row.kind != "recording" or row.logo_state in ("left", "theirs"):
        return 0
    want = row.source == "tmdb"
    iid = row.item_id
    if row.logo_state in ("pending", "removing"):
        fresh = _item(jf, iid)
        if fresh is None:
            return 0
        if row.logo_state == "pending":
            _settle_logo(jf, row, _logo(fresh))
        elif _logo(fresh) != row.logo_tag:
            row.logo_tag = row.logo_state = row.logo_lang = None    # Tentacle's delete went through
        else:
            row.logo_state = "set"                                   # it didn't: as before
        if row.logo_state != "set":
            return 0
    if row.logo_state == "none":
        if not want or not _other_language(row.logo_lang, lang):
            return 0
        row.logo_state = None      # another artwork language: TMDB is asked again
    replace = False
    if row.logo_tag:
        if want and _logo(item) == row.logo_tag and not _other_language(row.logo_lang, lang):
            return 0
        fresh = _item(jf, iid)
        if fresh is None:
            return 0
        if _logo(fresh) != row.logo_tag:
            row.logo_tag, row.logo_state = None, "left"
            return 0
        if not want:
            row.logo_state = "removing"     # no longer a TMDB match
            _save(db)
            jf.remove(iid, "Logo")
            row.logo_tag = row.logo_state = row.logo_lang = None
            return 1
        if not _other_language(row.logo_lang, lang):
            return 0
        replace = True                       # another language: replaced once the new one is in hand
    else:
        if not want:
            return 0
        if _logo(item) and _logo(_item(jf, iid)):     # the listing can keep a removed one's tag a while
            row.logo_state = "theirs"
            return 0
    if tmdb is None or not getattr(tmdb, "enabled", True) or pass_state.get("tmdb_down"):
        return 0
    subject = subject_of(context(db, item))
    errors: list = []
    found = _tmdb_match(subject, tmdb, errors)
    if errors or getattr(getattr(tmdb, "_tl", None), "failed", False) is True:
        pass_state["tmdb_down"] = True    # TMDB down (also: its details request failed and an older answer came): the next pass
        return 1
    if found and lang and found.get("art_lang") != lang:
        # its answer from before the language changed (its details couldn't
        # be read now): this one later, given up in this language after 3
        _stale[iid] = _stale.get(iid, 0) + 1
        if _stale[iid] >= 3:
            _stale.pop(iid, None)
            if replace:
                row.logo_lang = lang
            else:
                row.logo_state, row.logo_lang = "none", lang
        return 1
    _stale.pop(iid, None)
    if not found or not found.get("logo_path"):
        # no match any more, or no logo in this language: asked again in
        # another; one Tentacle set before stays (better than none)
        if replace:
            row.logo_lang = lang
        else:
            row.logo_state, row.logo_lang = "none", lang
        return 1
    data = _tmdb_image(subject, found["logo_path"], LOGO_SIZE)
    if data is None:
        pass_state["tmdb_down"] = True
        return 1    # not read (TMDB busy, a timeout): the next pass
    png = _logo_png(data)
    if not png:
        _logo_misses[iid] = _logo_misses.get(iid, 0) + 1    # gone (404), cut off, an error page: tried again
        if _logo_misses[iid] >= 3:
            _logo_misses.pop(iid, None)
            if replace:
                row.logo_lang = lang
            else:
                row.logo_state, row.logo_lang = "none", lang
        return 1
    _logo_misses.pop(iid, None)
    fresh = _item(jf, iid)
    if fresh is None:
        return 1
    if replace and _logo(fresh) != row.logo_tag:
        row.logo_tag, row.logo_state = None, "left"
        return 1
    if not replace and _logo(fresh):
        row.logo_state = "theirs"
        return 1
    # a Logo sent replaces the one there (one per item): Tentacle's own, or none
    picked = found.get("art_lang") or lang
    row.logo_state, row.logo_lang = "pending", picked
    row.logo_tag = _sent(png) + (f"|{row.logo_tag}" if replace else "")
    _save(db)
    try:
        jf.upload(iid, "Logo", png, content_type="image/png")
    except requests.HTTPError as e:
        if _refused(e):
            given_up = _refusal(row, "Logo")
            if replace:
                row.logo_state, row.logo_tag = "set", _logo(fresh)
                row.logo_lang = lang if given_up else None
            else:
                row.logo_tag = None
                row.logo_state, row.logo_lang = ("none", lang) if given_up else (None, None)
        raise
    _refusals.pop((iid, "Logo"), None)
    after = _item(jf, iid)
    if after is None or not _logo(after) or _logo(after) == _logo(fresh):
        return 1     # not listed yet: settled next pass
    _settle_logo(jf, row, _logo(after))
    if row.logo_state == "set":
        logger.info(f"[Recording art] “{item.get('Name')}”: TMDB's logo set")
    return 1


def sync_details_art(db: Session, jf, items: dict, rows: dict, tmdb=None, limit: int = POSTERS_PER_PASS,
                     lang: Optional[str] = None) -> dict:
    """Backdrop and Logo for recordings and title folders whose pictures are
    Tentacle's, newest first, about `limit` writes and TMDB questions per
    pass. Returns {"backdrops": set, "title_logos": set} this pass."""
    n = 0
    done = {"backdrops": 0, "title_logos": 0}
    pass_state: dict = {}
    errors = 0
    todo = [(row, items[iid]) for iid, row in rows.items()
            if iid in items and row.state == "set" and row.while_recording != 1 and row.thumb_tag
            and _failing.get(iid, 0) < 3]     # failing again and again: no longer in the way (until a restart)
    todo.sort(key=lambda ri: ri[1].get("DateCreated") or "", reverse=True)
    for d in (_logo_misses, _stale, _failing):
        for key in [k for k in d if k not in items]:
            d.pop(key, None)     # items gone
    for key in [k for k in _refusals if k[0] not in items]:
        _refusals.pop(key, None)
    for row, item in todo:
        if n >= limit or errors >= 2:
            break
        had = (row.backdrop_tag, row.logo_tag)
        failed_before = errors
        try:
            n += _sync_backdrop(jf, item, row, rows, db, items)
        except Exception as e:
            n += 1     # counts against the budget; a second error ends this pass's part
            errors += 1
            _failing[row.item_id] = _failing.get(row.item_id, 0) + 1
            logger.warning(f"[Recording art] background for “{item.get('Name')}”: {e}")
        db.commit()
        if errors >= 2:
            break
        if n >= limit:
            done["backdrops"] += 1 if row.backdrop_state == "set" and row.backdrop_tag != had[0] else 0
            break
        try:
            n += _sync_logo(db, jf, item, row, tmdb, lang, pass_state)
        except Exception as e:
            n += 1
            errors += 1
            _failing[row.item_id] = _failing.get(row.item_id, 0) + 1
            logger.warning(f"[Recording art] logo for “{item.get('Name')}”: {e}")
        db.commit()
        if errors == failed_before:
            _failing.pop(row.item_id, None)     # went through: only failures in a row count
        done["backdrops"] += 1 if row.backdrop_state == "set" and row.backdrop_tag != had[0] else 0
        done["title_logos"] += 1 if row.logo_state == "set" and row.logo_tag != had[1] else 0
    return done


def _remove_row(db: Session, jf, row: RecordingArtwork) -> int:
    """Off for one row (remove_all). Returns pictures removed."""
    n = 0
    item = _item(jf, row.item_id)
    if item is not None and row.backdrop_state == "pending":
        _settle_backdrop(jf, row, _backdrops(item))     # sent, its answer lost
    if item is not None and row.logo_state == "pending":
        _settle_logo(jf, row, _logo(item))
    if item is not None and "pending" in (row.backdrop_state, row.logo_state):
        return 0     # Jellyfin can't say yet whose it is: the next pass
    if item is not None and row.backdrop_tag:
        if row.backdrop_tag in _backdrops(item):
            row.backdrop_state = "removing"
            db.commit()      # on record first: never read back as a person's
            jf.remove(row.item_id, "Backdrop", _backdrops(item).index(row.backdrop_tag))
            _clear_backdrop(row)
            db.commit()
            n += 1
        elif row.backdrop_state == "removing":
            _clear_backdrop(row)             # Tentacle's own delete went through
        else:
            row.backdrop_state = "left"      # a person removed or changed it
    if item is not None and row.logo_tag:
        if _logo(item) == row.logo_tag:
            row.logo_state = "removing"
            db.commit()
            jf.remove(row.item_id, "Logo")
            row.logo_tag = row.logo_state = row.logo_lang = None
            db.commit()
            n += 1
        elif row.logo_state == "removing":
            row.logo_tag = row.logo_state = row.logo_lang = None
        else:
            row.logo_state = "left"
    # a person's background or logo choice ("left", "theirs") is kept for when it is on again
    row.backdrop_tag = row.backdrop_from = row.logo_tag = row.logo_lang = None
    if row.backdrop_state not in ("left", "theirs"):
        row.backdrop_state = None
    if row.logo_state not in ("left", "theirs"):
        row.logo_state = None
    if item is not None and row.state == "set" and not _still_ours(row, item):
        row.state = "left"     # a person changed or removed one of the two: theirs from now on
        row.detail = "changed or removed in Jellyfin: left as it is"
    if item is not None:
        primary, thumb = _tags(item)
        for kind, ours, now in (("Primary", row.primary_tag, primary), ("Thumb", row.thumb_tag, thumb)):
            if ours and now == ours:
                jf.remove(row.item_id, kind)
                n += 1
    _forget(row)
    extras_kept = "left" in (row.backdrop_state, row.logo_state) or "theirs" in (row.backdrop_state, row.logo_state)
    if item is None or (row.state == "set" and not extras_kept):
        db.delete(row)
    elif row.state == "set":
        # its two pictures are made again when it is on again; the row stays
        # for what a person did to its background or logo
        row.state, row.primary_tag, row.thumb_tag = "off", None, None
    else:
        row.primary_tag = row.thumb_tag = None   # a person's choice stays theirs
    db.commit()
    return n


def remove_all(db: Session, jf) -> int:
    """Off: Tentacle's own pictures go (only where Jellyfin still has the very
    picture Tentacle set); what people set stays. Returns pictures removed.
    One item failing doesn't stop the others (each removal is on record
    first, so trying again is safe)."""
    n = 0
    rows = db.query(RecordingArtwork).filter(RecordingArtwork.state.in_(("set", "left"))).all()
    for row in [r for r in rows if r.primary_tag or r.thumb_tag or r.backdrop_tag or r.logo_tag
                or "pending" in (r.backdrop_state, r.logo_state)]:     # ("removing" keeps its tag)
        try:
            n += _remove_row(db, jf, row)
        except Exception as e:
            db.rollback()
            logger.warning(f"[Recording art] off: “{row.name}” not cleaned up yet: {e}")
    return n


def run_pass(db: Session, jf=None, now: Optional[datetime] = None, tmdb=None, grabber=None,
             limit: int = PER_PASS, fetch_team_logos: bool = False) -> dict:
    """One pass. Returns what it did. `fetch_team_logos`: teams' logos missing
    from the cache are fetched (the scheduler's pass; tests don't)."""
    now = now or datetime.utcnow()
    jf = jf if jf is not None else jellyfin_for(db)
    budget = [L.FETCHES_PER_PASS] if fetch_team_logos else None
    out = {"set": 0, "theirs": 0, "left": 0, "posters": 0, "games": 0, "logos": 0, "teams": 0, "folders": 0, "removed": 0, "waiting": 0,
           "failed": 0, "finished": 0, "backdrops": 0, "title_logos": 0}
    if jf is None:
        _last.update(blocked="Jellyfin isn't connected")
        return out
    with _lock:
        if not enabled(db):
            out["removed"] = remove_all(db, jf)
            _last.update(blocked=None)
            return out
        libs, why = recordings_libraries(jf)
        _last.update(blocked=why if not libs else None, note=why if libs else None)
        if not libs:
            return out
        videos, folders = {}, {}
        for lib in libs:
            # two libraries may hold the same folder: one item each
            videos.update((_id(i.get("Id")), i) for i in _children(jf, lib["id"], folders=False))
            folders.update((_id(i.get("Id")), i) for i in _children(jf, lib["id"], folders=True))
        videos, folders = list(videos.values()), list(folders.values())
        rows = {r.item_id: r for r in db.query(RecordingArtwork).all()}
        items = {_id(i.get("Id")): i for i in videos + folders}
        out["left"] = reconcile(db, rows, items, jf)
        db.commit()
        busy, now_on = _busy(jf, now)
        done = 0
        for item in sorted(videos, key=lambda v: v.get("DateCreated") or "", reverse=True):
            if done >= limit:
                break
            iid = _id(item.get("Id"))
            row = rows.get(iid)
            if row is not None and row.while_recording == 1:
                continue    # still recording: the live pass's
            if row is not None and row.state == "set" and row.while_recording == 2:
                ctx = context(db, item)
                if not _finished(item, ctx, now, now_on):
                    continue
                done += 1 if row.source not in KEPT_SOURCES else 0
                try:
                    take_over(db, jf, item, row, tmdb=tmdb, busy=busy, grabber=grabber, logo_budget=budget)
                    out["finished"] += 1
                except Defer as e:
                    out["waiting"] += 1
                    logger.info(f"[Recording art] “{item.get('Name')}” waits: {e}")
                except Exception as e:
                    row.attempts = (row.attempts or 0) + 1
                    if row.attempts >= MAX_ATTEMPTS:
                        row.while_recording = None    # the picture from while it recorded stays
                    logger.warning(f"[Recording art] “{item.get('Name')}”: not made again: {e}")
                db.commit()
                continue
            if row is not None and row.state in ("set", "left", "theirs"):
                continue
            if row is not None and row.state == "failed" and (
                    (row.attempts or 0) >= MAX_ATTEMPTS or (row.updated_at and row.updated_at + RETRY_AFTER > now)):
                continue
            if any(_tags(item)) and (row is None or row.state != "off" or any(_tags(_item(jf, iid) or {}))):
                _row(db, rows, item, "recording").state = "theirs"
                rows[iid].detail = "had a picture Tentacle didn't set"
                out["theirs"] += 1
                db.commit()
                continue
            ctx = context(db, item)
            if not _finished(item, ctx, now, now_on):
                continue
            done += 1
            row = _row(db, rows, item, "recording")
            try:
                state = give_picture(db, jf, item, row, tmdb=tmdb, busy=busy, grabber=grabber, ctx=ctx,
                                     logo_budget=budget)
                out["set" if state == "set" else "theirs" if state == "theirs" else "waiting"] += 1
            except Defer as e:
                if row.id is None:
                    db.expunge(row)
                    rows.pop(iid, None)
                out["waiting"] += 1
                logger.info(f"[Recording art] “{item.get('Name')}” waits: {e}")
            except Exception as e:
                row.state, row.attempts = "failed", (row.attempts or 0) + 1
                row.detail, row.updated_at = f"{type(e).__name__}: {e}"[:250], now
                out["failed"] += 1
                logger.warning(f"[Recording art] “{item.get('Name')}”: no picture: {e}")
            db.commit()
        out["posters"] = upgrade_posters(db, jf, items, rows, tmdb=tmdb)
        out["games"] = upgrade_games(db, jf, items, rows)
        out["logos"] = upgrade_logos(db, jf, items, rows, budget)
        out["teams"] = upgrade_teams(db, jf, items, rows, now, budget)
        roots = set().union(*(lib.get("roots") or set() for lib in libs))
        out["folders"] = _folders(db, jf, folders, videos, rows, roots)
        db.commit()
        # this pass may just have set pictures: the listing doesn't have them yet
        lang = _art_language(db) if tmdb is not None else None
        out.update(sync_details_art(db, jf, items, rows, tmdb=tmdb, lang=lang))
        db.commit()
    return out


def _viewer_id(jf, now: datetime) -> Optional[str]:
    """An administrator's id: LiveTv/Recordings lists nothing without a
    user. The one with the fewest blocked tags (Tentacle hides recordings
    from people with tags), kept for VIEWER_AGE."""
    if _viewer["id"] and _viewer["at"] and _viewer["at"] + VIEWER_AGE > now:
        return _viewer["id"]
    admins = [u for u in jf.get("/Users") or [] if (u.get("Policy") or {}).get("IsAdministrator")
              and not (u.get("Policy") or {}).get("IsDisabled")]
    admins.sort(key=lambda u: (len((u.get("Policy") or {}).get("BlockedTags") or []), u.get("Name") or ""))
    _viewer.update(id=_id(admins[0].get("Id")) if admins else None, at=now)
    return _viewer["id"]


def in_progress(jf, now: datetime) -> list:
    """Jellyfin's recordings still recording (items of Type Recording: by
    id, not in the library's listing; another item when finished)."""
    uid = _viewer_id(jf, now)
    if not uid:
        return []
    return (jf.get("/LiveTv/Recordings", UserId=uid, IsInProgress="true", Fields=FIELDS, EnableImages="true",
                   EnableUserData="false") or {}).get("Items") or []


def _under(item: dict, roots: set) -> bool:
    path = (item.get("Path") or "").replace("\\", "/")
    return any(r and path.startswith(r.replace("\\", "/") + "/") for r in roots)


def live_pass(db: Session, jf=None, now: Optional[datetime] = None, tmdb=None, grabber=None,
              make_tmdb=None, fetch_team_logos: bool = False, probe=None) -> dict:
    """The recordings still recording: a picture for each that has none,
    and a frame taken again where Tentacle's picture is a frame or a title
    card; the ones that finished: their picture to the finished item
    (module docstring). One Jellyfin call when nothing records; skips while
    the pass above runs. `make_tmdb()`: the TMDB client, made only when a
    picture is needed; `fetch_team_logos` as in run_pass; `probe`:
    frames.pts_of (tests). Returns what it did."""
    now = now or datetime.utcnow()
    jf = jf if jf is not None else jellyfin_for(db)
    out = {"set": 0, "frames": 0, "theirs": 0, "left": 0, "failed": 0, "moved": 0}
    budget = [L.FETCHES_PER_PASS] if fetch_team_logos else None
    if jf is None or not _lock.acquire(blocking=False):
        return out
    try:
        if not enabled(db):
            return out
        live = in_progress(jf, now)
        waiting = db.query(RecordingArtwork).filter(RecordingArtwork.while_recording == 1).all()
        if not live and not waiting:
            return out
        libs, _why = recordings_libraries(jf)
        if not libs:
            return out
        roots = set().union(*(lib.get("roots") or set() for lib in libs))
        live = [i for i in live if _under(i, roots)]
        live_ids = {_id(i.get("Id")) for i in live}
        gone = [r for r in waiting if r.item_id not in live_ids]
        if gone:
            videos = {}
            for lib in libs:
                videos.update((_id(i.get("Id")), i) for i in _children(jf, lib["id"], folders=False))
            out["moved"] = follow_finished(db, jf, gone, videos, now)
            db.commit()
        rows = {r.item_id: r for r in db.query(RecordingArtwork).filter(RecordingArtwork.item_id.in_(live_ids)).all()}
        for item in live:
            iid = _id(item.get("Id"))
            row = rows.get(iid)
            try:
                if row is None:
                    row = _row(db, rows, item, "recording")
                    if any(_tags(item)):
                        row.state, row.detail = "theirs", "had a picture Tentacle didn't set"
                        out["theirs"] += 1
                    else:
                        if tmdb is None and make_tmdb is not None:
                            tmdb = make_tmdb()
                        state = give_picture(db, jf, item, row, tmdb=tmdb, grabber=grabber, live_at=now,
                                             logo_budget=budget, ctx=live_context(db, jf, item, now, probe))
                        out["set" if state == "set" else "theirs" if state == "theirs" else "failed"] += 1
                elif row.state == "set" and not _still_ours(row, item):
                    row.state, row.updated_at, row.while_recording = "left", now, None
                    row.detail = "changed or removed in Jellyfin: left as it is"
                    _forget(row)
                    out["left"] += 1
                elif row.state == "set" and row.while_recording == 1 and row.source in ("frame", "title"):
                    wait = FRAME_EVERY if row.source == "frame" else FRAME_RETRY
                    if row.updated_at is None or row.updated_at + wait <= now:
                        out["frames"] += 1 if refresh_frame(db, jf, item, row, now, grabber=grabber,
                                                            probe=probe) else 0
            except Exception as e:
                if row is not None and row.state != "set":
                    row.state, row.attempts = "failed", (row.attempts or 0) + 1
                    row.detail, row.updated_at = f"{type(e).__name__}: {e}"[:250], now
                out["failed"] += 1
                logger.warning(f"[Recording art] “{item.get('Name')}” (recording): no picture: {e}")
            db.commit()
        return out
    finally:
        _lock.release()


def _tmdb_for(db: Session):
    try:
        from services.tmdb import TMDBService, get_tmdb_token
        return TMDBService(get_tmdb_token(db), get_setting(db, "data_dir", "/data") or "/data",
                           float(get_setting(db, "tmdb_match_threshold", "0.7") or 0.7))
    except Exception as e:
        logger.info(f"[Recording art] TMDB not set up: {e}")
        return None


def run_live_scheduled() -> None:
    """The scheduler's live pass, every LIVE_MINUTES."""
    _read_schedules()
    db = SessionLocal()
    try:
        summary = live_pass(db, make_tmdb=lambda: _tmdb_for(db), fetch_team_logos=True)
        if any(summary.values()):
            logger.info(f"[Recording art] live pass: {summary}")
            from services import live_updates
            live_updates.publish("recordings", admins=True)
    except Exception as e:
        db.rollback()
        logger.warning(f"[Recording art] live pass failed: {e}")
    finally:
        db.close()


def run_scheduled() -> None:
    """The scheduler's pass (and the one a setting change asks for)."""
    _read_schedules()
    db = SessionLocal()
    try:
        tmdb = _tmdb_for(db) if enabled(db) else None
        summary = run_pass(db, tmdb=tmdb, fetch_team_logos=True)
        _last.update(at=datetime.utcnow(), summary=summary, error=None)
        if any(summary.values()):
            logger.info(f"[Recording art] pass: {summary}")
            from services import live_updates
            live_updates.publish("recordings", admins=True)   # the settings page's counts
    except Exception as e:
        db.rollback()
        _last.update(at=datetime.utcnow(), error=str(e)[:200])
        logger.warning(f"[Recording art] pass failed: {e}")
    finally:
        db.close()


def request_pass(delay: float = 2.0) -> None:
    """A pass in a moment (the setting changed)."""
    global _timer
    with _timer_lock:
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, run_scheduled)
        _timer.daemon = True
        _timer.start()


def set_enabled(db: Session, on: bool) -> None:
    set_setting(db, SETTING, "true" if on else "false")
    request_pass()


def status(db: Session) -> dict:
    """For the settings page: on or off, how many pictures from where, and
    why nothing can be set when that's so."""
    counts: dict = {}
    sources: dict = {}
    with_logos = 0
    for row in db.query(RecordingArtwork).all():
        counts[row.state] = counts.get(row.state, 0) + 1
        if row.state == "set" and row.kind == "recording":
            sources[row.source or "?"] = sources.get(row.source or "?", 0) + 1
            with_logos += 1 if row.source == "matchup" and row.team_logos else 0
    return {"enabled": enabled(db), "counts": counts, "sources": sources, "with_logos": with_logos,
            "blocked": _last.get("blocked"), "note": _last.get("note"),
            "last_at": _last["at"].isoformat() + "Z" if _last.get("at") else None,
            "last": _last.get("summary"), "error": _last.get("error")}
