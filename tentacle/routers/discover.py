"""
Tentacle - Discover Router
Trending, popular, upcoming content from TMDB + missing from user lists
"""

import asyncio
import hashlib
import logging
import threading
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session
from typing import Optional
import httpx
from models.database import get_db, get_setting, Movie, Series, ListSubscription, ListItem, DownloadRequest, LiveChannel, TentacleUser
from routers.auth import get_user_from_request
from services.cleaner import clean_list_title
from services.ssrf import is_safe_url, url_host_allowed
from services.exceptions import TMDBConnectionError
from services.tmdb import TMDBService
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)

# Routes of this router a kids profile may call; they answer a kid themselves.
_OPEN_TO_KIDS: set = set()


def _open_to_kids(endpoint):
    """Let a kids profile through the router's kids guard to this route."""
    _OPEN_TO_KIDS.add(endpoint)
    return endpoint


def _not_on_kids_profiles(request: Request, db: Session = Depends(get_db)):
    """Discover is TMDB's whole catalogue, whatever its rating: not on a kids
    profile (their navbar has no Discover either: services/family.py). Callers
    that aren't signed in get the route's own answer. Routes marked
    @_open_to_kids (Search: a kid's navbar keeps it) answer a kid themselves."""
    if request.scope.get("endpoint") in _OPEN_TO_KIDS:
        return
    try:
        user = get_user_from_request(request, db)
    except HTTPException:
        return
    if getattr(user, "kids_level", None):
        raise HTTPException(403, "Discover isn't available on a kids profile.")


router = APIRouter(prefix="/api/discover", tags=["discover"], dependencies=[Depends(_not_on_kids_profiles)])

TMDB_UNREACHABLE = "TMDB could not be reached: showing what is available."


def _get_tmdb(db: Session) -> Optional[TMDBService]:
    from services.tmdb import get_tmdb_token
    bearer = get_tmdb_token(db)
    data_dir = get_setting(db, "data_dir", "/data")
    if not bearer:
        return None
    return TMDBService(bearer, data_dir)


_jf_server_id_cache: dict = {"id": None, "checked": False}


def _jellyfin_web_url(db: Session, item_id: str):
    """Deep link to an item in Jellyfin's web UI, or None if not configured.

    The link is opened by the user's browser, so it must use the address the
    browser reaches Jellyfin on. jellyfin_url is the address *Tentacle* uses,
    which in Docker setups is typically http://jellyfin:8096 and unreachable
    from a browser. jellyfin_public_url (optional) overrides it for links.
    """
    internal = (get_setting(db, "jellyfin_url") or "").rstrip("/")
    base = (get_setting(db, "jellyfin_public_url") or "").strip().rstrip("/") or internal
    if not internal or not item_id:
        return None
    # serverId is optional in the route but makes the link work from a client
    # that has more than one server configured. Resolved once per process.
    # Only latch once a lookup actually succeeds. Marking it checked up front
    # meant an unreachable Jellyfin on the first call left every deep link
    # without a serverId until Tentacle restarted.
    if not _jf_server_id_cache["checked"]:
        try:
            from services.jellyfin import JellyfinService
            api_key = get_setting(db, "jellyfin_api_key")
            if api_key:
                server_id = JellyfinService(internal, api_key).get_server_id()
                if server_id:
                    _jf_server_id_cache["id"] = server_id
                    _jf_server_id_cache["checked"] = True
        except Exception as e:
            logger.debug(f"Could not resolve Jellyfin server id: {e}")
    server_id = _jf_server_id_cache["id"]
    suffix = f"&serverId={server_id}" if server_id else ""
    return f"{base}/web/#/details?id={item_id}{suffix}"


def _known_tmdb_ids(db: Session) -> dict:
    """Separate sets of TMDB IDs by media type (TMDB uses separate ID spaces for movies vs series)."""
    movie_ids = {m.tmdb_id for m in db.query(Movie.tmdb_id).all()}
    series_ids = {s.tmdb_id for s in db.query(Series.tmdb_id).all()}
    return {"movie": movie_ids, "series": series_ids}


# ── Jellyfin is the authority on "can the user watch this right now" ──
# Tentacle's Movie/Series tables are essentially the provider VOD catalog, so
# anything Jellyfin has that Tentacle's scanners never recorded (downloaded
# content added outside Tentacle, titles that predate a scan) looked addable in
# Discover — and adding it then reported "already in Radarr/Sonarr". Jellyfin
# sees both downloaded files and .strm, so it closes that gap for good.
_jf_ids_cache: dict = {"movie": None, "series": None, "ts": {"movie": 0, "series": 0}}
_jf_ids_locks = {"movie": threading.Lock(), "series": threading.Lock()}
JF_IDS_TTL = 300  # 5 minutes, matching ARR_IDS_TTL
# A failed or partial fetch is retried soon rather than being trusted for the
# full TTL — caching "Jellyfin has nothing" made every owned title look
# addable, and every .strm title lose its Watch link, for five minutes.
JF_IDS_FAILURE_TTL = 30


def bust_known_ids_cache():
    """A title left the library (e.g. a wrong VOD match was removed): make the
    next Discover read ask Jellyfin again instead of serving "In Library"."""
    for k in ("movie", "series"):
        _jf_ids_cache["ts"][k] = 0


def _get_jellyfin_tmdb_items(media_type: str) -> dict:
    """Cached {tmdb_id: jellyfin_item_id} for one media type.

    Fetched lazily per type: browsing movies must not pay for a full series
    library fetch. Only a COMPLETE fetch is cached for the full TTL; a failure
    or a partial page keeps the previous map (if any) and is retried in
    JF_IDS_FAILURE_TTL seconds. An unreachable Jellyfin with no previous map
    degrades to the DB-only behaviour rather than failing the page.
    """
    import time as _time
    key = "series" if media_type == "series" else "movie"

    def _fresh() -> bool:
        return _jf_ids_cache[key] is not None and _time.time() - _jf_ids_cache["ts"][key] < JF_IDS_TTL

    if _fresh():
        return _jf_ids_cache[key]

    # One fetch at a time per media type: several Discover rows resolve in
    # parallel threads, and without this each one runs its own full library
    # fetch the moment the cache expires.
    with _jf_ids_locks[key]:
        if _fresh():
            return _jf_ids_cache[key]

        from models.database import SessionLocal
        out = None
        complete = False
        db = SessionLocal()
        try:
            url = get_setting(db, "jellyfin_url")
            api_key = get_setting(db, "jellyfin_api_key")
            jf_user = get_setting(db, "jellyfin_user_id", "")
            if url and api_key:
                from services.jellyfin import JellyfinService
                jf = JellyfinService(url, api_key, jf_user)
                # user_scoped: link the item users are shown, not a hidden
                # merged-version alternate (e.g. the .strm next to a download).
                lookup, complete = jf.get_tmdb_lookup_checked(
                    "Series" if key == "series" else "Movie", user_scoped=True
                )
                out = {tid: item.get("Id") for tid, item in lookup.items() if item.get("Id")}
        except Exception as e:
            logger.warning(f"Jellyfin id fetch for in-library check failed: {e}")
        finally:
            db.close()

        now = _time.time()
        if out is not None and complete:
            _jf_ids_cache[key] = out
            _jf_ids_cache["ts"][key] = now
            return out

        # Incomplete or failed. Keep whatever we had rather than replacing a
        # good map with a worse one, and come back sooner than the full TTL.
        previous = _jf_ids_cache[key]
        if previous is not None:
            logger.warning(
                f"Jellyfin {key} listing was incomplete — keeping the previous map "
                f"({len(previous)} items) and retrying in {JF_IDS_FAILURE_TTL}s"
            )
            _jf_ids_cache["ts"][key] = now - JF_IDS_TTL + JF_IDS_FAILURE_TTL
            return previous

        # Nothing cached yet: serve what we got but don't treat it as the truth.
        partial = out or {}
        _jf_ids_cache[key] = partial
        _jf_ids_cache["ts"][key] = now - JF_IDS_TTL + JF_IDS_FAILURE_TTL
        return partial


def _jellyfin_item_id(tmdb_id: int, media_type: str):
    """Jellyfin item id for a TMDB id, or None. Used to offer Play / Open."""
    if not tmdb_id:
        return None
    return _get_jellyfin_tmdb_items(media_type).get(tmdb_id)


def _bust_jellyfin_ids_cache():
    _jf_ids_cache["ts"] = {"movie": 0, "series": 0}


# (caller's Jellyfin user id, item id) -> (checked at, visible). Visibility
# follows the caller's Jellyfin policy, which changes rarely.
_visible_cache: dict = {}
_visible_lock = threading.Lock()
VISIBLE_TTL = 600
VISIBLE_CACHE_MAX = 5000
VISIBLE_TIMEOUT = 5
# After Jellyfin failed to answer, other callers don't wait on it again for
# this long (the id is left out meanwhile, as for a failure).
VISIBLE_FAILURE_TTL = 30
_visible_down_until = [0.0]


def _caller_can_open(db: Session, request: Request, item_id: str) -> bool:
    """Whether Jellyfin shows this item to the caller.

    The in-library map is built as the configured Jellyfin user, so an item it
    finds may be hidden from the caller. Asks Jellyfin as the caller
    (GET /Items/{id}?userId=, which applies parental rating, blocked tags and
    library access). 404 = hidden; a failure or another status counts as not
    visible this time and is not cached. Skipped when the caller is that
    configured user."""
    import time as _time
    try:
        user = get_user_from_request(request, db)
    except Exception:
        return False
    caller = (user.jellyfin_user_id or "").replace("-", "")
    configured = (get_setting(db, "jellyfin_user_id", "") or "").replace("-", "")
    if configured and caller == configured:
        return True
    key = (caller, str(item_id).replace("-", ""))
    now = _time.time()
    with _visible_lock:
        hit = _visible_cache.get(key)
        if hit and now - hit[0] < VISIBLE_TTL:
            return hit[1]
    if now < _visible_down_until[0]:
        return False
    url = (get_setting(db, "jellyfin_url", "") or "").rstrip("/")
    api_key = get_setting(db, "jellyfin_api_key", "")
    visible = False
    if url and api_key and caller:
        try:
            import requests
            r = requests.get(f"{url}/Items/{item_id}", params={"userId": caller},
                             headers=jf_headers(api_key), timeout=VISIBLE_TIMEOUT)
            if r.status_code not in (200, 404):
                logger.info(f"Discover detail: Jellyfin answered {r.status_code} checking item {key[1]}")
                return False  # not cached: ask again next time
            visible = r.status_code == 200
        except Exception as e:
            logger.info(f"Discover detail: could not check item {key[1]} for the caller: {e}")
            _visible_down_until[0] = now + VISIBLE_FAILURE_TTL
            return False  # not cached per item: asked again after the pause
    with _visible_lock:
        if len(_visible_cache) >= VISIBLE_CACHE_MAX:
            _visible_cache.clear()
        _visible_cache[key] = (now, visible)
    return visible


def _is_in_library(item: dict, known_ids: dict) -> bool:
    """Check if item is in library using the correct media-type-specific ID set.

    Tentacle's own tables first (cheap), then Jellyfin as the authority.
    """
    tid = item.get("tmdb_id")
    if not tid:
        return False
    mt = item.get("media_type", "movie")
    if mt == "series":
        if tid in known_ids["series"]:
            return True
        return tid in _get_jellyfin_tmdb_items("series")
    elif mt == "movie":
        if tid in known_ids["movie"]:
            return True
        return tid in _get_jellyfin_tmdb_items("movie")
    # Unknown type — check both (backward compat)
    if tid in known_ids["movie"] or tid in known_ids["series"]:
        return True
    return tid in _get_jellyfin_tmdb_items("movie") or tid in _get_jellyfin_tmdb_items("series")


# ── "Requested" annotation: titles known to Radarr/Sonarr with no file yet ──
# A movie added to Radarr that hasn't downloaded (searching, or no findable
# release) is otherwise invisible: not in the Tentacle DB (scans import
# files), not "unreleased" (already released), not in the download queue.
# Without this, Discover shows it as addable — and adding reports
# "Already in Radarr".
_arr_ids_cache: dict = {"data": None, "ts": 0}
ARR_IDS_TTL = 300  # 5 minutes


def _get_arr_tmdb_ids() -> dict:
    """Cached tmdb-id sets of everything Radarr/Sonarr track (incl. no-file)."""
    import time as _time
    now = _time.time()
    if _arr_ids_cache["data"] is not None and now - _arr_ids_cache["ts"] < ARR_IDS_TTL:
        return _arr_ids_cache["data"]

    from models.database import SessionLocal
    result = {"movie": set(), "series": set()}
    db = SessionLocal()
    try:
        try:
            url, key = get_setting(db, "radarr_url"), get_setting(db, "radarr_api_key")
            if url and key:
                from services.radarr import RadarrService
                for m in RadarrService(url, key).get_all_movies():
                    if m.get("tmdbId"):
                        result["movie"].add(m["tmdbId"])
        except Exception as e:
            logger.debug(f"Radarr id fetch for requested-badges failed: {e}")
        try:
            url, key = get_setting(db, "sonarr_url"), get_setting(db, "sonarr_api_key")
            if url and key:
                from services.sonarr import SonarrService
                for s in SonarrService(url, key).get_all_series():
                    if s.get("tmdbId"):
                        result["series"].add(s["tmdbId"])
        except Exception as e:
            logger.debug(f"Sonarr id fetch for requested-badges failed: {e}")
    finally:
        db.close()

    _arr_ids_cache["data"] = result
    _arr_ids_cache["ts"] = now
    return result


def bust_arr_ids_cache():
    """Called after add-to-arr so new requests badge immediately.

    Deliberately does NOT clear the Jellyfin map: a title just handed to
    Radarr/Sonarr has no file yet, so Jellyfin's answer cannot have changed.
    Clearing it only forced a full library re-fetch after every add — N of them
    during a bulk "add missing".
    """
    _arr_ids_cache["ts"] = 0


def _mark_requested(item: dict):
    """requested=True when the title is in Radarr/Sonarr but not in the library."""
    tid = item.get("tmdb_id")
    if item.get("in_library") or not tid:
        item["requested"] = False
        return
    ids = _get_arr_tmdb_ids()
    mt = item.get("media_type", "movie")
    item["requested"] = tid in (ids["series"] if mt == "series" else ids["movie"])


def _dedup_and_mark(items: list, known_ids: dict) -> list:
    """Deduplicate by tmdb_id+media_type and annotate in_library status."""
    seen = set()
    result = []
    for item in items:
        tid = item.get("tmdb_id")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        item["in_library"] = _is_in_library(item, known_ids)
        _mark_requested(item)
        result.append(item)
    return result


@router.get("")
def get_discover(
    type: str = "movies",
    db: Session = Depends(get_db),
    user: TentacleUser = Depends(get_user_from_request),
    request: Request = None,
):
    """Return discover sections based on media type.
    Movies: Popular, Now Playing, Upcoming, From Your Lists
    TV: Popular, On the Air, Top Rated, From Your Lists
    """
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"sections": []}
    # One timeout per page load, not one per section: at 10 s each they added
    # up past the plugin's 15 s. Cached sections still show.
    tmdb.fail_fast = True

    known_ids = _known_tmdb_ids(db)
    sections = []
    tmdb_down = []

    def _tmdb_rows(fn, *args):
        # A TMDB list that can't be reached (DNS, refused, reset, no answer) drops only its
        # own section: the rest, and "From My Lists", still show (#273).
        try:
            return fn(*args)
        except TMDBConnectionError as e:
            if not tmdb_down:
                logger.warning(f"[Discover] {e}")
            tmdb_down.append(True)
            return []

    if type == "series":
        # ── TV: Popular ──
        popular = _tmdb_rows(tmdb.get_popular, "series")
        if popular:
            sections.append({
                "id": "popular",
                "title": "Popular",
                "items": _dedup_and_mark(popular, known_ids),
            })

        # ── TV: On the Air ──
        on_the_air = _tmdb_rows(tmdb.get_on_the_air)
        if on_the_air:
            sections.append({
                "id": "on_the_air",
                "title": "On the Air",
                "items": _dedup_and_mark(on_the_air, known_ids),
            })

        # ── TV: Top Rated ──
        top_rated = _tmdb_rows(tmdb.get_top_rated, "series")
        if top_rated:
            sections.append({
                "id": "top_rated",
                "title": "Top Rated",
                "items": _dedup_and_mark(top_rated, known_ids),
            })
    else:
        # ── Movies: Popular ──
        popular = _tmdb_rows(tmdb.get_popular, "movie")
        if popular:
            sections.append({
                "id": "popular",
                "title": "Popular",
                "items": _dedup_and_mark(popular, known_ids),
            })

        # ── Movies: Now Playing ──
        now_playing = _tmdb_rows(tmdb.get_now_playing)
        if now_playing:
            sections.append({
                "id": "now_playing",
                "title": "Now Playing",
                "items": _dedup_and_mark(now_playing, known_ids),
            })

        # ── Movies: Upcoming ──
        upcoming = _tmdb_rows(tmdb.get_upcoming)
        if upcoming:
            sections.append({
                "id": "upcoming",
                "title": "Upcoming",
                "items": _dedup_and_mark(upcoming, known_ids),
            })

    # ── From Your Lists (both types) ──
    missing = _get_missing_from_lists(db, known_ids, type, user)
    if missing:
        sections.append({
            "id": "missing",
            "title": "From My Lists",
            "items": missing,
        })

    _watch_links(db, request, sections, user)
    _attach_scores(db, [it for sec in sections for it in sec.get("items") or []])
    if tmdb_down:
        return {"sections": sections, "warning": TMDB_UNREACHABLE}
    return {"sections": sections}


def _watch_links(db: Session, request: Request, sections: list, user=None) -> None:
    """▶ Play / Open in Jellyfin on the cards that are in the library, for
    this person (services/watch_links.py). Items are copied: TMDB answers
    are shared through caches."""
    from services import watch_links
    links = watch_links.linker(db, request, user)
    for section in sections:
        section["items"] = links.attach(section.get("items") or [], only_in_library=True)


def _get_missing_from_lists(db: Session, known_ids: dict, type_filter: str, user: TentacleUser = None,
                            only_list_id: int = None, limit: int = 40, shuffle: bool = True) -> list:
    """Items from active list subscriptions that aren't in the library.

    only_list_id restricts to a single list (a per-list tab); None mixes them all.
    """
    query = db.query(ListSubscription).filter(ListSubscription.active == True)
    if user:
        query = query.filter(ListSubscription.user_id == user.id)
    if only_list_id is not None:
        query = query.filter(ListSubscription.id == only_list_id)
    active_lists = query.all()

    if not active_lists:
        return []

    list_ids = [ls.id for ls in active_lists]
    list_names = {ls.id: ls.name for ls in active_lists}

    query = db.query(ListItem).filter(
        ListItem.list_id.in_(list_ids),
        ListItem.tmdb_id.isnot(None),
    )
    if type_filter == "movies":
        query = query.filter(ListItem.of_type("movie"))
    elif type_filter == "series":
        query = query.filter(ListItem.of_type("series"))

    all_items = query.all()

    # A film and a show may share a TMDB number: they are two titles (#365).
    seen = set()
    result = []
    for item in all_items:
        mt = item.media_type or "movie"
        type_ids = known_ids.get("series" if mt == "series" else "movie", set())
        if item.tmdb_id in type_ids or (item.tmdb_id, mt) in seen:
            continue
        if not item.poster_path:
            continue
        # Jellyfin is the authority here too (issue #5): an owned title that
        # Tentacle's tables never recorded is not "missing".
        if _is_in_library({"tmdb_id": item.tmdb_id, "media_type": mt}, known_ids):
            continue
        seen.add((item.tmdb_id, mt))
        # Clean pre-fix rows (HTML entities + baked-in year) at serving time
        clean_name, clean_year = clean_list_title(item.title, item.year)
        result.append((item.list_id, {
            "tmdb_id": item.tmdb_id,
            "title": clean_name or "Unknown",
            "year": clean_year or "",
            "overview": "",
            "rating": 0,
            "imdb_rating": None,
            "rt_score": None,
            "poster_path": item.poster_path,
            "backdrop_path": None,
            "media_type": item.media_type or "movie",
            "in_library": False,
            "list_name": list_names.get(item.list_id, ""),
        }))

    if not shuffle:
        # A single-list tab keeps the list's stored order.
        return [it for _, it in result][:limit]

    # The mixed "All" view interleaves the lists round-robin so every list is
    # represented instead of the biggest one filling the whole row. Each list's
    # own items are shuffled first so it's not always the same few on top.
    by_list = {}
    for lid, it in result:
        by_list.setdefault(lid, []).append(it)
    for items in by_list.values():
        random.shuffle(items)
    order = list(by_list.keys())
    random.shuffle(order)
    mixed = []
    idx = 0
    while len(mixed) < limit and any(by_list[lid] for lid in order):
        lid = order[idx % len(order)]
        if by_list[lid]:
            mixed.append(by_list[lid].pop())
        idx += 1
    return mixed[:limit]


@router.get("/detail/{media_type}/{tmdb_id}", dependencies=[Depends(get_user_from_request)])
def get_discover_detail(
    media_type: str,
    tmdb_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Fetch full TMDB details for a single item (used by modal)."""
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"error": "TMDB not configured"}

    if media_type == "series":
        details = tmdb.get_series_details(tmdb_id)
    else:
        details = tmdb.get_movie_details(tmdb_id)

    if not details:
        return {"error": "Not found"}

    # Enrich with library source info + can_delete permission
    db_item = None
    if media_type == "series":
        db_item = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
        if db_item:
            details["in_library"] = True
            details["library_source"] = db_item.source
            # Sonarr holds it (a VOD show downloaded too is one show, #889):
            # the clients offer Manage Episodes, not Download More
            details["in_sonarr"] = bool(db_item.source == "sonarr" or db_item.sonarr_path)
        else:
            details["in_library"] = False
    else:
        db_item = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
        details["in_library"] = bool(db_item)

    try:
        from services.ratings import detail_scores
        details.update(detail_scores(db, "series" if media_type == "series" else "movie",
                                     tmdb_id, details.get("imdb_id")))
    except Exception as e:
        logger.warning(f"[Discover] IMDb/Rotten Tomatoes scores for {media_type} {tmdb_id}: {e}")
        details.update({"imdb_rating": None, "rt_score": None})

    # Resolve a Jellyfin item id so an owned title can actually be opened and
    # played. VOD (.strm) rows essentially never have jellyfin_item_id set, so
    # "In Library" used to lead nowhere — the modal only offered download-again
    # actions for episodes the user already had. Prefer the stored id, fall
    # back to a cached TMDB→item lookup, and backfill the row when we resolve
    # one so the next open is free.
    details["jellyfin_item_id"] = None
    stored_id = getattr(db_item, "jellyfin_item_id", None) if db_item else None
    # A stored id goes stale whenever Jellyfin re-creates the item (library
    # rebuild, folder rename, a .strm folder recreated by a sync), and a stale
    # id sends Watch to an error page permanently. Trust it only while the
    # current map still contains it; otherwise re-resolve.
    live_id = _jellyfin_item_id(tmdb_id, media_type)
    if stored_id and live_id and stored_id != live_id:
        logger.info(
            f"Jellyfin item id for tmdb:{tmdb_id} changed ({stored_id} → {live_id}) — re-resolving"
        )
        stored_id = None
    resolved_id = live_id or stored_id
    if resolved_id:
        # Only a caller Jellyfin shows the item to gets an id to open it by
        # (parental rating, blocked tags, library access); in_library and the
        # stored id follow Jellyfin as before.
        if _caller_can_open(db, request, resolved_id):
            details["jellyfin_item_id"] = resolved_id
            details["jellyfin_url"] = _jellyfin_web_url(db, resolved_id)
            # ▶ Play / Open in Jellyfin (services/watch_links.py): not while
            # a download of it is still being got ready.
            from services import watch_links
            from services.download_readiness import held_back
            if not held_back("series" if media_type == "series" else "movie", tmdb_id):
                links = watch_links.linker(db, request).links_for_item(resolved_id)
                if links:
                    details["jellyfin"] = links
        if db_item is not None and getattr(db_item, "jellyfin_item_id", None) != resolved_id:
            try:
                db_item.jellyfin_item_id = resolved_id
                db.commit()
            except Exception:
                db.rollback()
        # Jellyfin knows about it even if Tentacle's tables don't (issue #5).
        details["in_library"] = True

    # requested: in Radarr/Sonarr but no file yet (searching / no release found)
    details["media_type"] = details.get("media_type") or media_type
    _mark_requested(details)

    # can_delete: True if downloaded content AND (admin OR user requested it)
    details["can_delete"] = False
    if db_item and hasattr(db_item, "source") and db_item.source in ("radarr", "sonarr"):
        try:
            user = get_user_from_request(request, db)
            if user.is_admin:
                details["can_delete"] = True
            else:
                has_request = db.query(DownloadRequest).filter(
                    DownloadRequest.tmdb_id == tmdb_id,
                    DownloadRequest.media_type == media_type,
                    DownloadRequest.user_id == user.id,
                ).first()
                from models.database import others_who_asked
                details["can_delete"] = bool(has_request) and not others_who_asked(db, user, tmdb_id, media_type)
        except HTTPException:
            pass

    # can_replace: "Bad copy? Get another one" — a downloaded movie, or a show
    # with downloaded episodes (Sonarr-only or hybrid), for admin or requester.
    details["can_replace"] = False
    if db_item is not None and (getattr(db_item, "source", None) in ("radarr", "sonarr")
                                or (media_type == "series" and getattr(db_item, "sonarr_path", None))):
        try:
            user = get_user_from_request(request, db)
            from models.database import others_who_asked
            details["can_replace"] = bool(user.is_admin or (db.query(DownloadRequest).filter(
                DownloadRequest.tmdb_id == tmdb_id,
                DownloadRequest.media_type == media_type,
                DownloadRequest.user_id == user.id,
            ).first() and not others_who_asked(db, user, tmdb_id, media_type)))
        except Exception:
            pass

    # can_better_copy: "Get a better copy" (#906) — a film that plays from a
    # provider stream with no download, for anyone signed in (it is a request:
    # theirs wait for an admin when their requests do). better_copy: one
    # being looked for, or kept ({"state": searching | kept, "since", "by"}).
    details["can_better_copy"] = False
    details["better_copy"] = None
    if media_type == "movie" and db_item is not None:
        try:
            from services import better_copy
            details["better_copy"] = better_copy.for_detail(db, tmdb_id)
            if better_copy.offerable(db, tmdb_id):
                get_user_from_request(request, db)
                details["can_better_copy"] = True
        except Exception:
            pass  # never breaks the detail itself

    # can_report_wrong: an admin may flag a VOD movie as a different film than
    # its label ("Wrong movie") — blocks the provider stream and removes it.
    details["can_report_wrong"] = False
    if media_type == "movie" and db_item is not None \
            and (getattr(db_item, "source", "") or "").startswith("provider_"):
        try:
            details["can_report_wrong"] = bool(get_user_from_request(request, db).is_admin)
        except Exception:
            pass  # a permission flag must never break the detail itself

    # can_manage: may this viewer "search again" / remove a requested title
    # (in Radarr/Sonarr, no file yet)? Same rule: admin or the requester.
    details["can_manage"] = False
    if details.get("requested"):
        try:
            user = get_user_from_request(request, db)
            details["can_manage"] = bool(user.is_admin or db.query(DownloadRequest).filter(
                DownloadRequest.tmdb_id == tmdb_id,
                DownloadRequest.media_type == media_type,
                DownloadRequest.user_id == user.id,
            ).first())
        except HTTPException:
            pass

    # request: this viewer's request waiting for an admin, or answered lately
    # ({"status": "pending" | "declined" | ...}), and whether theirs wait
    # at all ("ask") — the button then reads "Request" (services/approvals.py).
    details["request"] = None
    details["request_mode"] = "direct"
    try:
        from services import approvals
        user = get_user_from_request(request, db)
        details["request"] = approvals.status_for(db, user, media_type, tmdb_id)
        details["request_mode"] = approvals.request_mode(db, user)["mode"]
        details["approver"] = approvals.approver_name(db)
    except Exception:
        pass  # never breaks the detail itself

    return details


@router.get("/detail-tvdb/{tvdb_id}", dependencies=[Depends(get_user_from_request)])
def get_discover_detail_tvdb(
    tvdb_id: int,
    db: Session = Depends(get_db),
):
    """Fetch detail for a TheTVDB-only series via Sonarr lookup."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        return {"error": "Sonarr not configured"}

    from services.sonarr import SonarrService
    sonarr = SonarrService(sonarr_url, sonarr_key)
    lookup = sonarr.lookup_by_tvdb(tvdb_id)
    if not lookup:
        return {"error": "Not found"}

    # Get images from TMDB via tvdbId cross-reference (TVDB CDN blocks direct access)
    poster = None
    backdrop = None
    for img in lookup.get("images", []):
        if img.get("coverType") == "poster" and img.get("remoteUrl"):
            poster = img["remoteUrl"]
        elif img.get("coverType") == "fanart" and img.get("remoteUrl"):
            backdrop = img["remoteUrl"]

    genres = [g.strip() for g in lookup.get("genres", [])]

    # Rewrite TVDB image URLs to go through proxy
    poster = _rewrite_tvdb_url(poster) if poster else None
    backdrop = _rewrite_tvdb_url(backdrop) if backdrop else None

    return {
        "tmdb_id": lookup.get("tmdbId") or 0,
        "tvdb_id": tvdb_id,
        "title": lookup.get("title", ""),
        "year": str(lookup.get("year", "")),
        "overview": lookup.get("overview", ""),
        "runtime": lookup.get("runtime", 0),
        "rating": round(lookup.get("ratings", {}).get("value", 0), 1),
        "vote_count": lookup.get("ratings", {}).get("votes", 0),
        **_arr_scores(lookup, "series"),
        "genres": genres,
        "poster_path": poster,
        "backdrop_path": backdrop,
        "tagline": "",
        "status": lookup.get("status", ""),
        "cast": [],
        "directors": [],
        "media_type": "series",
        "in_library": False,
        "can_delete": False,
        "source": "sonarr",
    }


def _arr_scores(lookup: dict, media_type: str) -> dict:
    """IMDb and Rotten Tomatoes scores from a Radarr lookup's ratings
    ({"imdb": {"value"}, "rottenTomatoes": {"value"}}); Sonarr has only one
    unnamed score, so a show gets none here. 0 or missing = None."""
    ratings = lookup.get("ratings") or {}
    def value(name):
        try:
            v = float((ratings.get(name) or {}).get("value") or 0)
        except (TypeError, ValueError, AttributeError):
            return None
        return v if v > 0 else None
    imdb, rt = (value("imdb"), value("rottenTomatoes")) if media_type == "movie" else (None, None)
    return {"imdb_rating": round(imdb, 1) if imdb else None, "rt_score": int(round(rt)) if rt else None}


def _sonarr_lookup_to_items(results: list) -> list:
    """Convert Sonarr lookup results to standard discover item format."""
    items = []
    for s in results:
        poster = None
        backdrop = None
        for img in s.get("images", []):
            if img.get("coverType") == "poster" and img.get("remoteUrl"):
                poster = img["remoteUrl"]
            elif img.get("coverType") == "fanart" and img.get("remoteUrl"):
                backdrop = img["remoteUrl"]
        items.append({
            "tmdb_id": s.get("tmdbId") or 0,
            "tvdb_id": s.get("tvdbId") or 0,
            "title": s.get("title", ""),
            "year": str(s.get("year", "")),
            "overview": s.get("overview", ""),
            "rating": round(s.get("ratings", {}).get("value", 0), 1),
            **_arr_scores(s, "series"),
            "poster_path": poster,
            "backdrop_path": backdrop,
            "media_type": "series",
            "popularity": 0,
            "source": "sonarr",
        })
    return items


def _radarr_lookup_to_items(results: list) -> list:
    """Convert Radarr lookup results to standard discover item format.
    Radarr uses TMDB images natively so no cross-reference needed."""
    items = []
    for m in results:
        poster = None
        backdrop = None
        for img in m.get("images", []):
            cover = img.get("coverType")
            remote = img.get("remoteUrl")
            if cover == "poster" and remote:
                poster = remote
            elif cover == "fanart" and remote:
                backdrop = remote
        items.append({
            "tmdb_id": m.get("tmdbId") or 0,
            "title": m.get("title", ""),
            "year": str(m.get("year", "")),
            "overview": m.get("overview", ""),
            "rating": round(m.get("ratings", {}).get("value", 0), 1),
            **_arr_scores(m, "movie"),
            "poster_path": poster,
            "backdrop_path": backdrop,
            "media_type": "movie",
            "popularity": 0,
            "source": "radarr",
        })
    return items


# ── Search: answer while the user types ────────────────────────────────────
# The TV app searches on every keystroke ("t", "ts", "tsn"). Each request used
# to wait on Radarr's and Sonarr's text lookups, which ask the internet
# metadata services and took up to their 15 s timeout ("ts"): past the
# plugin's own 15 s, so the TV showed "Tentacle is busy" (2026-10-21). Now
# TMDB gives the results; the lookups (TheTVDB titles TMDB lacks) get a short
# wait and never hold the answer; "In Library" / "Requested" come from the
# cached id maps; each query's lookups are shared and kept for a few minutes.
SEARCH_CACHE_TTL = 300      # seconds a query's results are reused
SEARCH_CACHE_MAX = 300      # queries kept; the oldest go first
SEARCH_MIN_CHARS = 2        # shorter queries search Live TV channels only
SEARCH_ARR_MIN_CHARS = 3    # shorter queries skip the Radarr/Sonarr lookups
SEARCH_TMDB_WAIT = 8.0      # TMDB answers in well under a second; stay below the plugin's 15 s
SEARCH_ARR_WAIT = 2.0       # the lookups and a first id-map fetch get this much
_search_cache: dict = {}    # (query, media type) -> {"ts", "tmdb", "sonarr", "radarr"} futures
_search_lock = threading.Lock()
_search_pools: dict = {}
_search_pools_lock = threading.Lock()
_id_refreshes: dict = {}    # id map name -> refresh future running in the background
_id_refreshes_lock = threading.Lock()
# Threads per kind of work, so lookups stuck on a slow metadata service never
# queue the next keystroke's TMDB search (or an id-map refresh) behind them.
_SEARCH_POOL_SIZES = {"tmdb": 6, "arr": 4, "ids": 3}


def _search_executor(kind: str):
    """Threads shared by all searches. A lookup that outlives its request
    finishes here (and fills the cache) instead of holding the request."""
    with _search_pools_lock:
        pool = _search_pools.get(kind)
        if pool is None:
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(max_workers=_SEARCH_POOL_SIZES[kind],
                                      thread_name_prefix=f"discover-search-{kind}")
            _search_pools[kind] = pool
        return pool


def _normalize_query(q: str) -> str:
    return " ".join((q or "").split()).lower()


def clear_search_cache():
    with _search_lock:
        _search_cache.clear()


def _tmdb_search_job(tmdb: TMDBService, q: str, media_type: str) -> list:
    tmdb._tl.failed = False
    results = tmdb.search_multi_results(q, media_type)
    if tmdb._lookup_failed():
        # Not an answer: raise so this query is not cached as "nothing found".
        raise TMDBConnectionError("TMDB search did not complete")
    return results


def _arr_lookup_job(kind: str, url: str, key: str, q: str) -> list:
    if kind == "sonarr":
        from services.sonarr import SonarrService
        return SonarrService(url, key).lookup_by_term(q)
    from services.radarr import RadarrService
    return RadarrService(url, key).lookup_by_term(q)


def _search_entry(norm: str, media_type: str, tmdb, arr: dict) -> dict:
    """The cached (or newly started) searches for one query. Requests for the
    same query while it runs share it, so a lookup is never started twice."""
    import time as _time
    now = _time.time()
    with _search_lock:
        entry = _search_cache.get((norm, media_type))
        if entry and now - entry["ts"] < SEARCH_CACHE_TTL:
            return entry
        entry = {"ts": now, "tmdb": None, "sonarr": None, "radarr": None}
        if tmdb:
            entry["tmdb"] = _search_executor("tmdb").submit(_tmdb_search_job, tmdb, norm, media_type)
        if len(norm) >= SEARCH_ARR_MIN_CHARS:
            for kind, (url, key) in arr.items():
                entry[kind] = _search_executor("arr").submit(_arr_lookup_job, kind, url, key, norm)
        if not tmdb:
            return entry    # not kept: TMDB set up a minute later must be used
        if len(_search_cache) >= SEARCH_CACHE_MAX:
            for old in sorted(_search_cache, key=lambda k: _search_cache[k]["ts"])[:SEARCH_CACHE_MAX // 4]:
                del _search_cache[old]
        _search_cache[(norm, media_type)] = entry

    def _drop_if_failed(fut, k=(norm, media_type), e=entry):
        # A failed TMDB search is asked again by the next request, not reused.
        if fut.exception() is not None:
            with _search_lock:
                if _search_cache.get(k) is e:
                    del _search_cache[k]
    if entry["tmdb"] is not None:
        entry["tmdb"].add_done_callback(_drop_if_failed)
    return entry


def _future_result(fut, timeout: float, what: str) -> list:
    """A search's result within the time left, else nothing (it keeps running)."""
    if fut is None:
        return []
    from concurrent.futures import TimeoutError as _FutureTimeout
    try:
        return [dict(i) for i in (fut.result(timeout=max(0.0, timeout)) or [])]
    except _FutureTimeout:
        logger.info(f"Discover search: {what} still running, answering without it")
    except Exception as e:
        logger.warning(f"Discover search: {what} failed: {e}")
    return []


def _refresh_in_background(name: str, fn):
    """At most one background refresh per id map; returns its future."""
    with _id_refreshes_lock:
        fut = _id_refreshes.get(name)
        if fut is None or fut.done():
            fut = _search_executor("ids").submit(fn)
            _id_refreshes[name] = fut
        return fut


def _search_jellyfin_ids(media_type: str, deadline: float) -> dict:
    """The Jellyfin in-library map without waiting on Jellyfin: a stale map is
    used while a fresh one is fetched in the background. Only before the first
    fetch ever, wait for it until the deadline."""
    import time as _time
    key = "series" if media_type == "series" else "movie"
    cached = _jf_ids_cache[key]
    fresh = cached is not None and _time.time() - _jf_ids_cache["ts"][key] < JF_IDS_TTL
    if fresh:
        return cached
    fut = _refresh_in_background(f"jellyfin-{key}", lambda: _get_jellyfin_tmdb_items(key))
    if cached is not None:
        return cached
    return _future_dict(fut, deadline - _time.time())


def _search_arr_ids(deadline: float) -> dict:
    """The Radarr/Sonarr id sets for "Requested", the same way: stale while a
    refresh runs, a first fetch waited for until the deadline only."""
    import time as _time
    cached = _arr_ids_cache["data"]
    if cached is not None and _time.time() - _arr_ids_cache["ts"] < ARR_IDS_TTL:
        return cached
    fut = _refresh_in_background("arr", _get_arr_tmdb_ids)
    if cached is not None:
        return cached
    return _future_dict(fut, deadline - _time.time()) or {"movie": set(), "series": set()}


def _future_dict(fut, timeout: float) -> dict:
    try:
        return fut.result(timeout=max(0.0, timeout)) or {}
    except Exception:
        return {}


def _mark_search_items(items: list, known_ids: dict, deadline: float) -> None:
    """in_library and requested, as _is_in_library / _mark_requested decide
    them, from Tentacle's tables and the cached Jellyfin and *arr id maps."""
    jf = {}
    arr = None
    for item in items:
        tid = item.get("tmdb_id")
        mt = "series" if item.get("media_type") == "series" else "movie"
        if not tid:
            item["in_library"] = False
            item["requested"] = False
            continue
        if mt not in jf and tid not in known_ids[mt]:
            jf[mt] = _search_jellyfin_ids(mt, deadline)
        item["in_library"] = tid in known_ids[mt] or tid in jf.get(mt, {})
        if item["in_library"]:
            item["requested"] = False
            continue
        if arr is None:
            arr = _search_arr_ids(deadline)
        item["requested"] = tid in arr.get(mt, set())


@router.get("/search")
@_open_to_kids
def search_discover(
    q: str = "",
    type: str = "all",
    db: Session = Depends(get_db),
    request: Request = None,
    user: TentacleUser = Depends(get_user_from_request),
):
    """Live TV channels first, then TMDB movies/series, supplemented by
    Sonarr/Radarr lookups (TheTVDB coverage) when they answer in time.
    A kids profile gets {"items": [], "kids": true}: TMDB's catalogue isn't
    theirs, and the client shows Jellyfin's own search instead, where their
    age limit applies (#773)."""
    import time as _time
    if getattr(user, "kids_level", None):
        return {"items": [], "kids": True}
    if not q or not q.strip():
        return {"items": []}
    started = _time.time()
    norm = _normalize_query(q)

    media_type = "all"
    if type == "movies":
        media_type = "movie"
    elif type == "series":
        media_type = "series"

    items = []
    if type != "channels" and len(norm) >= SEARCH_MIN_CHARS:
        # Settings and tables are read here (SQLAlchemy sessions aren't thread-safe)
        arr = {}
        if media_type in ("all", "series"):
            url, key = get_setting(db, "sonarr_url"), get_setting(db, "sonarr_api_key")
            if url and key:
                arr["sonarr"] = (url, key)
        if media_type in ("all", "movie"):
            url, key = get_setting(db, "radarr_url"), get_setting(db, "radarr_api_key")
            if url and key:
                arr["radarr"] = (url, key)
        tmdb = _get_tmdb(db)
        known_ids = _known_tmdb_ids(db)
        entry = _search_entry(norm, media_type, tmdb, arr)
        # Start any id-map refresh now, next to the searches (no wait here)
        for mt in (("movie", "series") if media_type == "all" else (media_type,)):
            _search_jellyfin_ids(mt, deadline=0)
        _search_arr_ids(deadline=0)

        arr_deadline = started + SEARCH_ARR_WAIT
        tmdb_results = _future_result(entry["tmdb"], started + SEARCH_TMDB_WAIT - _time.time(), "TMDB")
        sonarr_results = _future_result(entry["sonarr"], arr_deadline - _time.time(), "Sonarr lookup")
        radarr_results = _future_result(entry["radarr"], arr_deadline - _time.time(), "Radarr lookup")

        # TMDB results first (deduplicated), then Sonarr/Radarr titles TMDB lacks
        seen_tmdb, seen_tvdb = set(), set()
        for item in tmdb_results:
            tid = item.get("tmdb_id")
            if not tid or tid in seen_tmdb:
                continue
            seen_tmdb.add(tid)
            items.append(item)
        for item in _sonarr_lookup_to_items(sonarr_results) + _radarr_lookup_to_items(radarr_results):
            tmdb_id, tvdb_id = item.get("tmdb_id"), item.get("tvdb_id")
            if (tmdb_id and tmdb_id in seen_tmdb) or (tvdb_id and tvdb_id in seen_tvdb):
                continue
            if tmdb_id:
                seen_tmdb.add(tmdb_id)
            if tvdb_id:
                seen_tvdb.add(tvdb_id)
            items.append(item)
        _mark_search_items(items, known_ids, arr_deadline)

    # Rewrite TVDB image URLs to go through proxy
    items = [_rewrite_item_images(item) for item in items]

    # Search Live TV channels — prepend to items list
    if type in ("all", "channels"):
        from routers.livetv import _is_separator
        term = f"%{q.strip()}%"
        channel_rows = db.query(LiveChannel).filter(
            LiveChannel.enabled == True,
            or_(LiveChannel.name.ilike(term), LiveChannel.custom_name.ilike(term)),
        ).order_by(LiveChannel.sort_order).limit(40).all()
        # Separator rows ("####### SPORTSNET PPV #######") are no channel.
        channel_rows = [ch for ch in channel_rows if not _is_separator(ch.guide_name)][:20]
        channel_items = [{
            "media_type": "channel",
            "title": ch.guide_name,
            "channel_id": ch.id,
            "logo_url": ch.guide_logo,
            "group_title": ch.group_title,
        } for ch in channel_rows]
        items = channel_items + items

    out = {"items": items}
    _watch_links(db, request, [out])
    _attach_scores(db, items)
    return out


def _attach_scores(db, items: list) -> None:
    """IMDb and Rotten Tomatoes scores Tentacle already has on Discover and
    search cards (movies and shows only; none = the card shows none)."""
    from services.ratings import attach_scores
    try:
        attach_scores(db, [it for it in items if isinstance(it, dict)
                           and it.get("media_type") in ("movie", "series")])
    except Exception as e:
        logger.debug(f"[Discover] scores: {e}")


# ── New on Streaming Services ──────────────────────────────────────────────
# TMDB watch-provider ids are per-region. These are Canada (watch_region=CA);
# change the region via the `discover_watch_region` setting for another country
# and update the ids from GET /watch/providers/movie?watch_region=XX.
STREAMING_PROVIDERS = [
    {"slug": "netflix", "name": "Netflix", "id": 8},
    {"slug": "crave", "name": "Crave", "id": 230},
    {"slug": "disney", "name": "Disney+", "id": 337},
    {"slug": "prime", "name": "Amazon Prime", "id": 119},
    {"slug": "appletv", "name": "Apple TV+", "id": 350},
]
_PROVIDER_BY_SLUG = {p["slug"]: p for p in STREAMING_PROVIDERS}


@router.get("/providers", dependencies=[Depends(get_user_from_request)])
def get_streaming_providers(db: Session = Depends(get_db)):
    """The streaming services offered on the 'New on Streaming' Discover section."""
    region = get_setting(db, "discover_watch_region", "CA") or "CA"
    return {"region": region, "providers": [
        {"slug": p["slug"], "name": p["name"]} for p in STREAMING_PROVIDERS
    ]}


@router.get("/lists", dependencies=[Depends(get_user_from_request)])
def get_discover_lists(type: str = "movies", db: Session = Depends(get_db),
                       user: TentacleUser = Depends(get_user_from_request)):
    """Active list subscriptions for the From My Lists picker: [{id, name}]."""
    q = db.query(ListSubscription).filter(ListSubscription.active == True)
    if user:
        q = q.filter(ListSubscription.user_id == user.id)
    lists = [{"id": ls.id, "name": ls.name} for ls in q.order_by(ListSubscription.name).all()]
    return {"lists": lists}


@router.get("/list-missing", dependencies=[Depends(get_user_from_request)])
def get_discover_list_missing(list_id: str = "all", type: str = "movies",
                              db: Session = Depends(get_db),
                              user: TentacleUser = Depends(get_user_from_request)):
    """Missing (not-in-library) items from one list, or all lists mixed."""
    known_ids = _known_tmdb_ids(db)
    if list_id == "all" or not list_id:
        items = _get_missing_from_lists(db, known_ids, type, user)
    else:
        try:
            lid = int(list_id)
        except (ValueError, TypeError):
            raise HTTPException(400, "Invalid list id")
        items = _get_missing_from_lists(db, known_ids, type, user,
                                        only_list_id=lid, limit=60, shuffle=False)
    return {"list_id": list_id, "items": items}


@router.get("/genres", dependencies=[Depends(get_user_from_request)])
def get_discover_genres(type: str = "movies", db: Session = Depends(get_db)):
    """Genre list for the Discover genre picker."""
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"genres": []}
    media_type = "series" if type == "series" else "movie"
    return {"genres": tmdb.get_genres(media_type)}


@router.get("/genre", dependencies=[Depends(get_user_from_request)])
def get_discover_by_genre(genre_id: int, type: str = "movies", mode: str = "top_rated",
                          db: Session = Depends(get_db), request: Request = None):
    """Titles in a genre. mode='top_rated' (all-time best) or 'new' (recent). Marked."""
    if mode not in ("top_rated", "new"):
        mode = "top_rated"
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"items": []}
    media_type = "series" if type == "series" else "movie"
    items = tmdb.get_by_genre(media_type, genre_id, mode=mode)
    known_ids = _known_tmdb_ids(db)
    out = {"genre_id": genre_id, "mode": mode, "items": _dedup_and_mark(items, known_ids)}
    _watch_links(db, request, [out])
    return out


@router.get("/streaming", dependencies=[Depends(get_user_from_request)])
def get_new_on_streaming(provider: str, type: str = "movies", db: Session = Depends(get_db),
                         request: Request = None):
    """Recently released movies or TV on one streaming service, newest first.

    In-library and already-requested titles are marked the same way as the rest
    of Discover, so the user sees what is genuinely new to them.
    """
    prov = _PROVIDER_BY_SLUG.get(provider)
    if not prov:
        raise HTTPException(404, "Unknown streaming provider")
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"provider": provider, "items": []}
    region = get_setting(db, "discover_watch_region", "CA") or "CA"
    media_type = "series" if type == "series" else "movie"
    items = tmdb.get_new_on_provider(media_type, prov["id"], region=region)
    known_ids = _known_tmdb_ids(db)
    out = {"provider": provider, "name": prov["name"],
           "items": _dedup_and_mark(items, known_ids)}
    _watch_links(db, request, [out])
    return out


@router.get("/config")
def get_discover_config(db: Session = Depends(get_db)):
    """DEPRECATED: the global discover_in_jellyfin toggle is retired — per-user
    toolbar config (Home Screen tab) now controls which tabs each client shows.
    Always returns enabled for backwards compatibility with older plugin builds
    that still gate the Discover tab / unified search on this flag."""
    return {"discover_in_jellyfin": True}


@router.get("/seasons/{tmdb_id}", dependencies=[Depends(get_user_from_request)])
def get_seasons(
    tmdb_id: int,
    db: Session = Depends(get_db)
):
    """Fetch season list for a TV series from TMDB."""
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"error": "TMDB not configured"}

    details = tmdb.get_series_details(tmdb_id)
    if not details:
        return {"error": "Not found"}

    return {
        "title": details.get("title", ""),
        "seasons": details.get("seasons", []),
    }


@router.get("/season/{tmdb_id}/{season_number}", dependencies=[Depends(get_user_from_request)])
def get_season_episodes(
    tmdb_id: int,
    season_number: int,
    db: Session = Depends(get_db)
):
    """Fetch episode list for a specific season from TMDB."""
    tmdb = _get_tmdb(db)
    if not tmdb:
        return {"error": "TMDB not configured"}

    episodes = tmdb.get_season_episodes(tmdb_id, season_number)
    if episodes is None:
        return {"error": "Not found"}

    return {"episodes": episodes}


@router.get("/seasons-tvdb/{tvdb_id}", dependencies=[Depends(get_user_from_request)])
def get_seasons_tvdb(
    tvdb_id: int,
    db: Session = Depends(get_db)
):
    """Fetch season list for a TheTVDB-only series via Sonarr lookup."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        return {"error": "Sonarr not configured"}

    from services.sonarr import SonarrService
    sonarr = SonarrService(sonarr_url, sonarr_key)

    # Check if series is already in Sonarr (has full episode data)
    all_series = sonarr.get_all_series()
    existing = next((s for s in all_series if s.get("tvdbId") == tvdb_id), None)

    if existing:
        # Series is in Sonarr — fetch real episode data to build accurate season info
        episodes = sonarr.get_episodes(existing["id"])
        season_map = {}
        for ep in episodes:
            sn = ep.get("seasonNumber", 0)
            if sn not in season_map:
                season_map[sn] = {"count": 0, "first_air": None}
            season_map[sn]["count"] += 1
            air = ep.get("airDateUtc")
            if air and (season_map[sn]["first_air"] is None or air < season_map[sn]["first_air"]):
                season_map[sn]["first_air"] = air

        seasons = [
            {
                "season_number": sn,
                "name": f"Season {sn}" if sn > 0 else "Specials",
                "episode_count": info["count"],
                "air_date": info["first_air"][:10] if info["first_air"] else None,
                "poster_path": None,
            }
            for sn, info in sorted(season_map.items())
        ]
    else:
        # Not in Sonarr — use lookup data (season-level only)
        lookup = sonarr.lookup_by_tvdb(tvdb_id)
        if not lookup:
            return {"error": "Not found"}

        seasons = []
        for s in lookup.get("seasons", []):
            sn = s.get("seasonNumber", 0)
            stats = s.get("statistics", {})
            seasons.append({
                "season_number": sn,
                "name": f"Season {sn}" if sn > 0 else "Specials",
                "episode_count": stats.get("totalEpisodeCount", 0),
                "air_date": None,
                "poster_path": None,
            })

    return {
        "title": existing.get("title", "") if existing else "",
        "seasons": seasons,
    }


@router.get("/season-tvdb/{tvdb_id}/{season_number}", dependencies=[Depends(get_user_from_request)])
def get_season_episodes_tvdb(
    tvdb_id: int,
    season_number: int,
    db: Session = Depends(get_db)
):
    """Fetch episode list for a specific season via Sonarr (TheTVDB data)."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        return {"error": "Sonarr not configured"}

    from services.sonarr import SonarrService
    sonarr = SonarrService(sonarr_url, sonarr_key)

    # Check if series is already in Sonarr
    all_series = sonarr.get_all_series()
    existing = next((s for s in all_series if s.get("tvdbId") == tvdb_id), None)

    if existing:
        # Fetch episodes from Sonarr — has titles, air dates, etc.
        all_eps = sonarr.get_episodes(existing["id"])
        episodes = [
            {
                "episode_number": ep.get("episodeNumber"),
                "name": ep.get("title", ""),
                "overview": "",
                "air_date": ep["airDateUtc"][:10] if ep.get("airDateUtc") else None,
                "runtime": None,
                "still_path": None,
            }
            for ep in all_eps
            if ep.get("seasonNumber") == season_number
        ]
        return {"episodes": episodes}

    # Not in Sonarr — we only have season-level data from lookup
    # Return placeholder episodes based on episode count
    lookup = sonarr.lookup_by_tvdb(tvdb_id)
    if not lookup:
        return {"error": "Not found"}

    for s in lookup.get("seasons", []):
        if s.get("seasonNumber") == season_number:
            count = s.get("statistics", {}).get("totalEpisodeCount", 0)
            episodes = [
                {
                    "episode_number": i + 1,
                    "name": f"Episode {i + 1}",
                    "overview": "",
                    "air_date": None,
                    "runtime": None,
                    "still_path": None,
                }
                for i in range(count)
            ]
            return {"episodes": episodes}

    return {"episodes": []}


@router.get("/sonarr-episodes/{tmdb_id}", dependencies=[Depends(get_user_from_request)])
def get_sonarr_episodes(
    tmdb_id: int,
    db: Session = Depends(get_db)
):
    """Fetch current episode monitoring state from Sonarr for an existing series."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        return {"in_sonarr": False, "reason": "not_configured"}

    from services.sonarr import SonarrService
    sonarr = SonarrService(sonarr_url, sonarr_key)
    # A failed read must not show as an empty list: Save on an empty list
    # unmonitors every episode (#764).
    try:
        series = sonarr.get_series_by_tmdb(tmdb_id, raise_errors=True)
    except Exception:
        raise HTTPException(503, "Could not read Sonarr's series list (Sonarr may be busy or down).")
    if not series:
        return {"in_sonarr": False}

    try:
        episodes = sonarr.get_episodes(series["id"], raise_errors=True)
    except Exception:
        raise HTTPException(503, "Could not read the series' episodes from Sonarr.")
    return {
        "in_sonarr": True,
        "sonarr_id": series["id"],
        "episodes": with_episode_sources(db, tmdb_id, sonarr, series["id"], episodes),
    }


def _air_time(ep: dict):
    try:
        return datetime.fromisoformat((ep.get("airDateUtc") or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def episode_source(downloaded: bool, stream: bool, aired) -> str:
    """Where an episode plays from, one word for the clients: both, download,
    stream, upcoming (not aired yet), missing."""
    if downloaded and stream:
        return "both"
    if downloaded:
        return "download"
    if stream:
        return "stream"
    if aired is not None and aired > datetime.now(timezone.utc):
        return "upcoming"
    return "missing"


def with_episode_sources(db, tmdb_id: int, sonarr, series_id: int, episodes: list) -> list:
    """Sonarr's episodes with where each one plays from (#889): `downloaded`
    (a real file Sonarr imported), `stream` (the show's VOD .strm, parked
    beside a download or not) and `source` (episode_source). `hasFile` says
    downloaded: Sonarr counts Tentacle's .strm files as episode files once
    both share the show's folder; Sonarr's own is `sonarrHasFile`."""
    from services.duplicates import is_downloaded_file
    from services.one_series import episode_sources
    try:
        files = {f.get("id"): f for f in sonarr.get_episode_files(series_id)}
    except Exception as e:
        logger.warning(f"Could not read Sonarr's episode files of series {series_id}: {e}")
        files = None
    row = db.query(Series).filter(Series.tmdb_id == tmdb_id).first() if db is not None else None
    on_disk = episode_sources(row.strm_path) if row is not None and row.strm_path and \
        (row.source or "").startswith("provider_") else {}
    out = []
    for ep in episodes:
        key = f"S{ep.get('seasonNumber') or 0:02d}E{ep.get('episodeNumber') or 0:02d}"
        f = (files or {}).get(ep.get("episodeFileId"))
        if files is None:   # couldn't tell: Sonarr's word
            downloaded = bool(ep.get("hasFile"))
        else:
            downloaded = bool(ep.get("hasFile") and f is not None and is_downloaded_file(f.get("path")))
        stream = bool(on_disk.get(key, {}).get("stream")) or bool(
            ep.get("hasFile") and f is not None and not is_downloaded_file(f.get("path")))
        out.append({**ep, "sonarrHasFile": bool(ep.get("hasFile")), "hasFile": downloaded,
                    "downloaded": downloaded, "stream": stream,
                    "source": episode_source(downloaded, stream, _air_time(ep))})
    return out


@router.get("/vod-episodes/{tmdb_id}", dependencies=[Depends(get_user_from_request)])
def get_vod_episodes(
    tmdb_id: int,
    db: Session = Depends(get_db)
):
    """Scan VOD folder for existing .strm episodes of a series."""
    series = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
    if not series or not series.strm_path:
        return {"has_episodes": False}

    if not series.source.startswith("provider_"):
        return {"has_episodes": False}

    show_dir = Path(series.strm_path)
    if not show_dir.exists() or not show_dir.is_dir():
        return {"has_episodes": False}

    episodes = {}
    ep_pattern = re.compile(r'S(\d+)E(\d+)', re.IGNORECASE)
    from services.one_series import is_stream_name

    for item in sorted(show_dir.iterdir()):
        if not item.is_dir() or not item.name.startswith("Season"):
            continue
        for strm_file in sorted(item.iterdir()):
            # A stream copy parked beside its download counts (#889)
            if not is_stream_name(strm_file.name):
                continue
            match = ep_pattern.search(strm_file.name)
            if match:
                season = int(match.group(1))
                episode = int(match.group(2))
                if episode not in episodes.get(season, []):
                    episodes.setdefault(season, []).append(episode)

    for season in episodes:
        episodes[season].sort()

    return {
        "has_episodes": bool(episodes),
        "episodes": episodes,
    }


class ManageEpisodesBody(BaseModel):
    tmdb_id: int
    selected_episodes: list  # [{season: int, episode: int}]
    # Set by a client that showed the list and had every episode unticked on
    # purpose; an empty selection without it is refused (#764).
    unmonitor_all: bool = False


@router.post("/manage-episodes")
def manage_episodes(
    body: ManageEpisodesBody,
    db: Session = Depends(get_db),
    user=Depends(get_user_from_request),
):
    """Apply episode monitoring changes to an existing Sonarr series."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        raise HTTPException(400, "Sonarr not configured")

    from services.sonarr import SonarrService
    sonarr = SonarrService(sonarr_url, sonarr_key)
    # "Sonarr is down" must not read as "series not found", and an empty
    # episode list from a failed read must not be applied as a selection.
    try:
        series = sonarr.get_series_by_tmdb(body.tmdb_id, raise_errors=True)
    except Exception:
        raise HTTPException(503, "Could not read Sonarr's series list (Sonarr may be busy or down). "
                                 "Nothing was changed — please retry in a moment.")
    if not series:
        raise HTTPException(404, "Series not found in Sonarr")
    try:
        episodes = sonarr.get_episodes(series["id"], raise_errors=True)
    except Exception:
        raise HTTPException(503, "Could not read the series' episodes from Sonarr. "
                                 "Nothing was changed — please retry in a moment.")
    ep_lookup = {(ep["seasonNumber"], ep["episodeNumber"]): ep for ep in episodes}

    # Map selected episodes to Sonarr episode IDs
    selected_ids = []
    for sel in body.selected_episodes:
        ep = ep_lookup.get((sel["season"], sel["episode"]))
        if ep:
            selected_ids.append(ep["id"])

    # Nothing selected unmonitors the whole show: only when the client says
    # that's what the person chose, never for a list that didn't load (#764).
    if not selected_ids and episodes and not body.unmonitor_all:
        raise HTTPException(400, "No episodes were selected, so nothing was changed. To stop monitoring "
                                 "every episode, untick them all in the list and save again.")

    # Track which are newly monitored (for search)
    currently_monitored = {ep["id"] for ep in episodes if ep.get("monitored")}

    # Monitor the selection FIRST, then unmonitor the rest: if the second call
    # fails the user keeps a superset of what they asked for, never nothing.
    selected_set = set(selected_ids)
    # Specials (season 0) are in no client's picker: a save leaves them as they are.
    to_unmonitor = [ep["id"] for ep in episodes
                    if ep["id"] not in selected_set and (ep.get("seasonNumber") or 0) > 0]
    if selected_ids and not sonarr.set_episode_monitoring(selected_ids, True):
        raise HTTPException(502, "Sonarr did not accept monitoring the selected episodes. Please retry.")
    if to_unmonitor and not sonarr.set_episode_monitoring(to_unmonitor, False):
        raise HTTPException(502, "Sonarr monitored the selected episodes but did not accept unmonitoring the "
                                 "others. Please retry.")

    # Search for newly monitored episodes that aren't downloaded: a stream
    # copy in the show's folder is a file to Sonarr, not a download (#889)
    downloaded = {ep["id"] for ep in with_episode_sources(db, body.tmdb_id, sonarr, series["id"], episodes)
                  if ep["downloaded"]}
    need_search = []
    for sel in body.selected_episodes:
        ep = ep_lookup.get((sel["season"], sel["episode"]))
        if ep and ep["id"] not in currently_monitored and ep["id"] not in downloaded:
            need_search.append(ep["id"])
    search_ok = True
    if need_search:
        search_ok = sonarr.search_episodes(need_search)
        if not search_ok:
            logger.warning(f"Managed episodes for tmdb:{body.tmdb_id}: Sonarr did not accept the search "
                           f"for {len(need_search)} episode(s) — monitoring is set, it will search on its own schedule")

    logger.info(f"Managed episodes for tmdb:{body.tmdb_id} — monitoring {len(selected_ids)}, searching {len(need_search) if search_ok else 0}")
    result = {"success": True, "monitored": len(selected_ids),
              "searching": len(need_search) if search_ok else 0}
    if need_search and not search_ok:
        result["search_failed"] = True
    return result


# ---------------------------------------------------------------------------
# Image proxy — TVDB CDN blocks non-browser HTTP clients (TLS fingerprinting),
# so we proxy TVDB images through Tentacle using httpx with HTTP/2
# ---------------------------------------------------------------------------

TVDB_PROXY_CACHE = Path("/data/tvdb_image_cache")


def _rewrite_tvdb_url(url: str) -> str:
    """Rewrite a TVDB CDN URL to a relative proxy path (no host).
    The C# plugin prepends its own Tentacle base URL when proxying."""
    if not url or "thetvdb.com" not in url:
        return url
    from urllib.parse import quote
    cache_key = hashlib.md5(url.encode()).hexdigest()
    return f"/api/discover/image-proxy/{cache_key}?url={quote(url, safe='')}"


def _rewrite_item_images(item: dict) -> dict:
    """Rewrite TVDB image URLs in a discover item to use the proxy."""
    if item.get("poster_path"):
        item["poster_path"] = _rewrite_tvdb_url(item["poster_path"])
    if item.get("backdrop_path"):
        item["backdrop_path"] = _rewrite_tvdb_url(item["backdrop_path"])
    return item


def _normalize_proxy_url(url: str) -> str:
    """Undo extra layers of percent-encoding on a forwarded image URL.

    These URLs are minted percent-encoded; clients differ in how many times
    they re-encode the query value before handing it back, and a still-encoded
    value has no scheme or host, so it fails the allowlist check and every
    image is rejected. Decode until the value stops changing or parses.
    """
    from urllib.parse import unquote, urlparse
    for _ in range(3):
        try:
            if urlparse(url).scheme in ("http", "https"):
                return url
        except ValueError:      # "http://[::1": refused by the allowlist check
            return url
        decoded = unquote(url)
        if decoded == url:
            return url
        url = decoded
    return url


_TVDB_HOSTS = {"thetvdb.com"}


@router.get("/image-proxy/{cache_key}")
async def image_proxy(cache_key: str, url: str = ""):
    """Proxy TVDB images through the server to bypass CDN TLS fingerprinting."""
    url = _normalize_proxy_url(url)
    # Strict host allowlist (substring matching like "thetvdb.com" in url is
    # trivially bypassed, e.g. ?url=http://169.254.169.254/?x=thetvdb.com).
    # Ahead of the cache: older versions cached any URL that merely contained
    # "thetvdb.com", and nothing prunes the cache.
    if not url_host_allowed(url, allowed_hosts=_TVDB_HOSTS):
        raise HTTPException(status_code=400, detail="Invalid URL")
    # The cache file is named by cache_key, so it must be the key this URL was
    # minted with (_rewrite_tvdb_url). Otherwise anyone who can reach the
    # backend can store image B under image A's key (served to everyone
    # afterwards, forever) or write unlimited copies under made-up keys. The
    # plugin already enforces this; the backend is reachable directly too.
    if cache_key.lower() != hashlib.md5(url.encode()).hexdigest():
        raise HTTPException(status_code=400, detail="cache key does not match url")
    cache_key = cache_key.lower()

    # Check disk cache
    TVDB_PROXY_CACHE.mkdir(parents=True, exist_ok=True)
    # Extract extension from URL path (strip query params first)
    url_path = url.split("?")[0]
    ext = Path(url_path).suffix if Path(url_path).suffix in (".jpg", ".jpeg", ".png", ".webp") else ".jpg"
    cached = TVDB_PROXY_CACHE / f"{cache_key}{ext}"
    if cached.exists():
        media_type = "image/jpeg"
        if ext == ".png":
            media_type = "image/png"
        elif ext == ".webp":
            media_type = "image/webp"
        return Response(content=cached.read_bytes(), media_type=media_type)

    # The public-IP check. Only here: a file is written only after its URL
    # passed it, so a cache hit needs no lookup. It resolves DNS with a
    # blocking getaddrinfo: off the event loop, so a resolver that hangs
    # doesn't freeze every stream and request (#464).
    if not await asyncio.to_thread(is_safe_url, url, allowed_hosts=_TVDB_HOSTS):
        raise HTTPException(status_code=400, detail="Invalid URL")

    # Fetch from TVDB using httpx with HTTP/2 (better TLS fingerprint).
    # follow_redirects=False: a redirect could send us to an internal host that
    # the up-front allowlist check would not have covered (TVDB artwork is direct).
    try:
        async with httpx.AsyncClient(http2=True, follow_redirects=False, timeout=15) as client:
            resp = await client.get(url, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://thetvdb.com/",
            })
            if resp.status_code != 200:
                logger.warning(f"TVDB image proxy failed: {resp.status_code} for {url}")
                raise HTTPException(status_code=502, detail="Upstream image fetch failed")

            content = resp.content
            content_type = resp.headers.get("content-type", "image/jpeg")

            # Cache to disk
            cached.write_bytes(content)
            return Response(content=content, media_type=content_type)
    except httpx.HTTPError as e:
        logger.warning(f"TVDB image proxy error: {e}")
        raise HTTPException(status_code=502, detail="Upstream image fetch failed")