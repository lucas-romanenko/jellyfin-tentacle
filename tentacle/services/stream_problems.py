"""
Tentacle - Why a stream can't open

When a provider's film, episode or channel can't be opened, the player used
to spin and stop with nothing said (Dec 2026: an IPTV account expired at
14:12; every app spun on every film, the relay retried 17 s per try). This
keeps the reason, so every client can say it in plain words.

- `note(owner, reason, provider_id, detail)`: what the relay just learned
  about a title (its owner `vod:<kind>:<provider id>:<stream id>`,
  routers/vod.py), kept NOTE_SECONDS; `clear(owner)` once it opens.
- `account_block(db, provider)`: the provider's account is known to be
  expired or switched off. One login check (player_api, no stream) says
  so, its answer cached (a block BLOCK_SECONDS, so a renewal plays within a
  minute; a good answer CONFIRM_SECONDS). Never next to another stream
  (provider_health's stand-aside rule, #709) and never recorded into
  provider_health (one answer is not a confirmed failure, no alert). When
  no check can decide, only a failure provider_health itself confirmed
  in the last FRESH_SECONDS (state failing) refuses; a past `expires` alone lets the play try.
- `explain(db, item_id, admin)`: the reason for a Jellyfin item, for
  /api/stream/problem (Tentacle web, the plugin's Jellyfin Web script, the
  TV apps).

Reasons: expired, account, unavailable, busy, unreachable. The family's
words never name the provider or say what to do about the account (admin
things only under Server); an admin's do.
"""

import logging
import threading
import time
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

REASONS = ("expired", "account", "unavailable", "busy", "unreachable")
NOTE_SECONDS = 180
CONFIRM_SECONDS = 300
BLOCK_SECONDS = 60
FRESH_SECONDS = 120     # a saved failure this young refuses when no check can run

_notes: "dict[str, dict]" = {}
_confirmed: "dict[int, tuple]" = {}     # provider id -> (monotonic time, seconds valid, block or None)
_lock = threading.Lock()


def _mono() -> float:
    return time.monotonic()


def reset() -> None:
    with _lock:
        _notes.clear()
        _confirmed.clear()
        _item_sources.clear()


# ─── What the relay learned ──────────────────────────────────────────────────

def owner_of(title: str) -> Optional[str]:
    """`vod:movie:1:52300` for the relay's `movie/1.52300.<sig>.mkv`."""
    from services import vod_tokens
    kind, _, token_file = (title or "").partition("/")
    parsed = vod_tokens.parse(kind, token_file)
    return f"vod:{kind}:{parsed['provider_id']}:{parsed['stream_id']}" if parsed else None


def note(owner: str, reason: str, provider_id: Optional[int] = None, **detail) -> None:
    if not owner or reason not in REASONS:
        return
    with _lock:
        if len(_notes) > 2000:
            _notes.clear()
        _notes[owner] = {"reason": reason, "provider_id": provider_id, "at": _mono(),
                         "noted": datetime.now().astimezone().isoformat(), **detail}


def clear(owner: str) -> None:
    """The title opened: its reason is gone, and so is a cached account
    block of its provider (the account is plainly streaming again)."""
    pid = provider_of(owner)
    with _lock:
        _notes.pop(owner, None)
        hit = _confirmed.get(pid)
        if hit is not None and hit[2]:
            _confirmed.pop(pid, None)


def noted(owner: str) -> Optional[dict]:
    with _lock:
        n = _notes.get(owner)
        if n is None:
            return None
        if _mono() - n["at"] > NOTE_SECONDS:
            _notes.pop(owner, None)
            return None
        return dict(n)


# ─── The account ─────────────────────────────────────────────────────────────

def _day(epoch) -> str:
    try:
        return datetime.fromtimestamp(float(epoch)).astimezone().strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _from_state(entry: dict, now: float) -> Optional[dict]:
    """What provider_health's saved state says about the account, or None."""
    if not isinstance(entry, dict):
        return None
    if entry.get("state") == "failing":
        case, detail, kind = entry.get("case"), entry.get("case_detail") or "", entry.get("kind")
        try:
            checked = datetime.fromisoformat(entry.get("checked_at") or "").timestamp()
        except (TypeError, ValueError):
            checked = 0
        fresh = now - checked < FRESH_SECONDS
        if kind == "expired" or (case == "account" and detail == "expired"):
            return {"reason": "expired", "date": entry.get("expired_on") or _day(entry.get("expires")),
                    "confirmed": fresh}
        if kind in ("login", "status") or case == "account":
            return {"reason": "account", "detail": detail or ("login rejected" if kind == "login" else ""),
                    "confirmed": fresh}
        return None
    exp = entry.get("expires")
    if isinstance(exp, (int, float)) and 0 < exp < now:
        return {"reason": "expired", "date": _day(exp)}
    return None


def _from_check(outcome: Optional[dict]) -> "tuple[bool, Optional[dict]]":
    """(settled, block) from a login check: settled False when it said
    nothing either way (busy, unreachable, no API)."""
    if not outcome:
        return False, None
    verdict = outcome.get("verdict")
    if verdict == "ok":
        return True, None
    if verdict != "fail":
        return False, None
    kind = outcome.get("kind")
    if kind == "expired":
        return True, {"reason": "expired", "date": outcome.get("detail") or ""}
    if kind in ("login", "status"):
        return True, {"reason": "account",
                      "detail": "login rejected" if kind == "login" else (outcome.get("detail") or "").lower()}
    return False, None


def _jellyfin_plays(db) -> int:
    """How many Jellyfin sessions play something now; 99 when Jellyfin is
    set up but can't say (count it busy, like provider_activity does)."""
    from models.database import get_setting
    from services.jellyfin_auth import jf_headers
    url = (get_setting(db, "jellyfin_url", "") or "").rstrip("/")
    key = get_setting(db, "jellyfin_api_key", "") or ""
    if not url or not key:
        return 0
    import requests
    try:
        r = requests.get(f"{url}/Sessions", params={"activeWithinSeconds": 960},
                         headers=jf_headers(key), timeout=10)
        r.raise_for_status()
        return sum(1 for s in r.json() if s.get("NowPlayingItem"))
    except Exception as e:
        logger.info(f"[Streams] Jellyfin sessions unknown ({type(e).__name__}): standing aside")
        return 99


def _others_streaming(db, provider, own: Optional[str]) -> bool:
    """Another stream runs (a live viewer, a recording, another film, a
    .strm straight from the provider that Jellyfin plays), a protected
    recording on this account, or the nightly sync: no login next to it
    (#709). `own`: the failing play's own lease owner, which doesn't count;
    with one, the failing play is one of Jellyfin's playing sessions, so
    only a second one counts."""
    from services import provider_activity as pa
    try:
        from routers import livetv
        from routers.sync import nightly_running
        if nightly_running():
            return True
        slots = livetv._stream_slots
        if any(l.owner != own and not l.preempted for l in slots.leases.values()):
            return True
        if getattr(livetv, "_shared_streams", None):
            return True
        if own is None and pa.live_streams_active():
            return True
        if pa.recording_protected(db, provider):
            return True
        return _jellyfin_plays(db) > (1 if own else 0)
    except Exception:
        return True


def account_block(db, provider, force: bool = False, own: Optional[str] = None) -> Optional[dict]:
    """{"reason": "expired", "date"} or {"reason": "account", "detail"} when
    the provider's account can't stream; None otherwise. `force`: ask the
    provider (cached) even when the saved state says nothing is wrong, for
    when a stream just answered with the provider's "expired" or
    "unavailable" clip. Blocking (a login check may run): call from a worker
    thread."""
    if provider is None:
        return None
    from services import provider_health as ph
    # A login check's answer stands for its while, for every caller: a block
    # it found refuses the next plays and Live TV opens at once, even while
    # provider_health's saved state still says ok
    with _lock:
        hit = _confirmed.get(provider.id)
        if hit is not None and _mono() - hit[0] < hit[1]:
            return hit[2]
    said = _from_state(ph.load_state(db).get(str(provider.id)) or {}, time.time())
    if said is None and not force:
        return None
    # A failure provider_health confirmed a moment ago stands when no check
    # decides; an older one, or a past `expires` alone, doesn't (the play
    # tries, its clip tells: the account may have been renewed since)
    fallback = {k: v for k, v in said.items() if k != "confirmed"} if said and said.get("confirmed") else None
    if _others_streaming(db, provider, own):
        # Streams or a sync are running: no login now (#709), nothing cached
        return fallback
    try:
        outcome = ph._check_api(provider, provider.user_agent or ph.DEFAULT_UA)
    except Exception as e:
        logger.info(f"[Streams] account check of provider {provider.id} failed: {type(e).__name__}")
        outcome = None
    settled, block = _from_check(outcome)
    if not settled:
        block = fallback
    with _lock:
        _confirmed[provider.id] = (_mono(), CONFIRM_SECONDS if settled and not block else BLOCK_SECONDS, block)
    if block:
        logger.warning(f"[Streams] provider {provider.id}: its account can't stream "
                       f"({block['reason']}{' ' + block.get('date', '') if block.get('date') else ''}): "
                       f"plays are refused at once")
    return block


def account_block_for(bind, provider_id: Optional[int], force: bool = False,
                      own: Optional[str] = None) -> "tuple[Optional[dict], str]":
    """(account_block, provider name) on a session of its own on `bind` (the
    request's engine), for the relay's async paths, where the request's
    session may be closed. Blocking."""
    if provider_id is None or bind is None:
        return None, ""
    from sqlalchemy.orm import Session
    from models.database import Provider
    db = Session(bind=bind)
    try:
        provider = db.get(Provider, provider_id)
        if provider is None:
            return None, ""
        return account_block(db, provider, force, own), provider.name or ""
    finally:
        db.close()


def provider_of(owner: str) -> Optional[int]:
    """The provider id in an owner `vod:<kind>:<provider id>:<stream id>`."""
    try:
        return int((owner or "").split(":")[2])
    except (IndexError, ValueError):
        return None


# ─── The words ───────────────────────────────────────────────────────────────

def _date(text: str) -> str:
    """'2026-12-30' -> 'Dec 30'; anything else as it is."""
    try:
        d = datetime.strptime((text or "")[:10], "%Y-%m-%d")
    except ValueError:
        return text or ""
    return f"{d.strftime('%b')} {d.day}"


def busy_by(provider_id: Optional[int], leases, own: Optional[str] = None) -> str:
    """What holds the connection: 'a recording', 'Live TV', 'another film or
    show', from the running pulls (routers.livetv._StreamSlots.leases)."""
    if isinstance(leases, dict):
        leases = leases.values()
    kinds = [lease.kind for lease in leases
             if own is None or getattr(lease, "owner", None) != own
             if provider_id is None or getattr(lease, "provider_id", None) in (None, provider_id)]
    if "recording" in kinds:
        return "recording"
    if "live" in kinds:
        return "live"
    if "vod" in kinds:
        return "vod"
    return ""


_BY_WORDS = {"recording": "a recording", "live": "someone watching Live TV",
             "vod": "someone watching another film or show"}


def wording(problem: dict, admin: bool = False, provider_name: str = "") -> dict:
    """{"reason", "title", "text"} for a problem dict (note/explain)."""
    reason = problem.get("reason")
    name = provider_name or "the provider"
    if reason == "expired":
        on = _date(problem.get("date") or "")
        title = "The streaming subscription has ended"
        text = (f"This comes from a streaming subscription that ended{f' on {on}' if on else ''}. "
                f"It plays again once the subscription is back on.")
        if admin:
            title = f"The {name} account has expired"
            text = (f"The {name} account expired{f' on {on}' if on else ''}. Renew it with {name}: "
                    f"streams come back by themselves (Server → Health).")
    elif reason == "account":
        title = "The streaming subscription is off"
        text = "This comes from a streaming subscription that isn't active right now. It plays again once it's back on."
        if admin:
            why = problem.get("detail") or "not active"
            title = f"The {name} account can't stream"
            text = (f"The {name} account can't stream ({why}). Check the login in Server → Sources, "
                    f"or the account with {name}.")
    elif reason == "unavailable":
        title = "Not available right now"
        text = "The streaming service isn't sending this title right now. Try again later, or try another version."
        if admin:
            clip = problem.get("clip")
            text = (f"{name} isn't sending this title right now"
                    f"{f' (it answers with its {clip} clip)' if clip else ''}. Often it comes back by itself; "
                    f"if it stays, the title may have left {name}.")
    elif reason == "busy":
        by = _BY_WORDS.get(problem.get("by") or "", "")
        title = "The connection is in use"
        text = (f"The streaming connection is in use{f' by {by}' if by else ''}. "
                f"Try again when it's finished, or watch something from the library.")
        if admin:
            text += f" {name}'s streams-at-once limit is set in Server → Sources."
    else:
        reason = "unreachable"
        title = "Can't reach the streaming service"
        text = "The streaming service isn't answering right now. Try again in a few minutes."
        if admin:
            text = f"{name} isn't answering right now. Server → Health shows how it's doing."
    return {"reason": reason, "title": title, "text": text}


# ─── For a Jellyfin item ─────────────────────────────────────────────────────

_ITEM_SOURCES_SECONDS = 600
_item_sources: "dict[str, tuple]" = {}      # "user:item" -> (monotonic time, [path, ...])


def _item_paths(db, item_id: str, user_id: str = "") -> Optional[list]:
    """The item's media source paths (its .strm addresses), from Jellyfin,
    read as `user_id` (an item hidden from them has none); None when
    Jellyfin can't say. Blocking."""
    user_id = "".join(c for c in (user_id or "") if c.isalnum())
    cache_key = f"{user_id}:{item_id}"
    from models.database import get_setting
    with _lock:
        hit = _item_sources.get(cache_key)
        if hit is not None and _mono() - hit[0] < _ITEM_SOURCES_SECONDS:
            return list(hit[1])
    url = (get_setting(db, "jellyfin_url", "") or "").rstrip("/")
    key = get_setting(db, "jellyfin_api_key", "") or ""
    if not url or not key:
        return None
    import requests
    from services.jellyfin_auth import jf_headers
    try:
        r = requests.get(f"{url}/Users/{user_id}/Items" if user_id else f"{url}/Items",
                         params={"Ids": item_id, "Fields": "MediaSources,Path"},
                         headers=jf_headers(key), timeout=10)
        r.raise_for_status()
        items = r.json().get("Items") or []
    except Exception as e:
        logger.info(f"[Streams] item {item_id} not read from Jellyfin ({type(e).__name__})")
        return None
    paths = []
    for it in items:
        for ms in it.get("MediaSources") or []:
            if ms.get("Path"):
                paths.append(ms["Path"])
        if not paths and it.get("Path"):
            paths.append(it["Path"])
    with _lock:
        if len(_item_sources) > 2000:
            _item_sources.clear()
        _item_sources[cache_key] = (_mono(), paths)
    return paths


def _provider_for_path(db, path: str):
    """(title or None, provider or None) for a media source path: a relay
    address names its provider; a provider's own address is matched by host,
    and by the login in its address when several providers share the host
    (several share it and none matches: None, never a guess)."""
    from urllib.parse import urlsplit
    from models.database import Provider
    from services import vod_tokens
    title = vod_tokens.title_in_url(path or "")
    if title:
        kind, _, token_file = title.partition("/")
        parsed = vod_tokens.parse(kind, token_file)
        return title, (db.get(Provider, parsed["provider_id"]) if parsed else None)
    try:
        host = (urlsplit(path or "").hostname or "").lower()
    except ValueError:
        return None, None
    if not host:
        return None, None
    same = []
    for p in db.query(Provider).filter(Provider.server_url.isnot(None)).all():
        try:
            if (urlsplit(p.server_url).hostname or "").lower() == host:
                same.append(p)
        except ValueError:
            continue
    if len(same) <= 1:
        return None, (same[0] if same else None)
    from urllib.parse import parse_qs
    split = urlsplit(path)
    logins = {x for x in split.path.split("/") if x} | set(parse_qs(split.query).get("username", []))
    mine = [p for p in same if p.username and p.username in logins]
    return None, (mine[0] if len(mine) == 1 else None)


def problem_for_paths(db, paths: list) -> "tuple[Optional[dict], object]":
    """(problem, provider) for an item's media sources: a reason the relay
    noted lately for one of them, else its provider's account, else the
    provider failing as a whole (provider_health); (None, None) when nothing
    is known, and always when one of the sources isn't a provider's stream
    (a library file plays whatever the provider does). Blocking."""
    from services import provider_health as ph
    found = [_provider_for_path(db, p) for p in paths]
    if any(provider is None for _, provider in found):
        return None, None
    for title, provider in found:
        n = noted(owner_of(title)) if title else None
        if n is not None:
            return n, provider
    providers = []
    for _, provider in found:
        if provider is not None and provider.id not in {p.id for p in providers}:
            providers.append(provider)
    if not providers:
        return None, None
    blocks = [(account_block(db, p), p) for p in providers]
    if all(b for b, _ in blocks):
        return blocks[0]
    state = ph.load_state(db)
    # Only a provider that doesn't answer at all (or blocks this server): an
    # API-only failure (odd answer, database error) can leave streams working
    failing = [p for p in providers
               if (state.get(str(p.id)) or {}).get("state") == "failing"
               and (state.get(str(p.id)) or {}).get("case") in ("down", "blocked")]
    if len(failing) == len(providers):
        return {"reason": "unreachable"}, failing[0]
    return None, None


def explain(db, item_id: str, admin: bool = False, user_id: str = "") -> Optional[dict]:
    """{"reason", "title", "text"} for why a Jellyfin item's stream can't
    open (or is about to be refused), None when nothing is known. Blocking."""
    item_id = (item_id or "").replace("-", "").strip().lower()
    if not item_id or not item_id.isalnum() or len(item_id) > 64:
        return None
    paths = _item_paths(db, item_id, user_id)
    if not paths:
        return None
    problem, provider = problem_for_paths(db, paths)
    if problem is None:
        return None
    return wording(problem, admin, provider.name if provider is not None else "")
