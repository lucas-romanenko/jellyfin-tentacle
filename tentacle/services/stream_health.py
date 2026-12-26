"""
Tentacle - Stream Health
Detects dead VOD .strm files — streams the IPTV provider no longer serves.

Checks are two-tier:
  Movies   — authoritative: ask the provider's own catalog via Xtream
             get_vod_info (the stream id embedded in the .strm URL is the
             vod_id the API expects). Catalog says gone = dead.
  Episodes — the id in an episode URL is the EPISODE's stream id, not the
             series_id get_series_info wants, so there's no cheap catalog
             lookup; fall back to a streamed range-GET probe (read one chunk,
             never buffer a whole movie) with the provider's user agent.

Inconclusive results (network error, malformed URL, provider down) are NEVER
treated as dead — only a definitive negative marks an entry bad. Known-bad
entries are rechecked after KNOWN_BAD_RECHECK_DAYS and auto-cleared if the
stream recovered.

The daily sweep probes a rotating batch of healthy items (cursor + batch size
persisted in settings) so a large catalog gets full coverage over time without
hammering the provider.
"""

import json
import time
import logging
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import requests

from models.database import (
    SessionLocal, get_setting, set_setting,
    Movie, Series, Provider, StreamHealth,
    log_activity, log_deletion,
)

logger = logging.getLogger(__name__)

KNOWN_BAD_RECHECK_DAYS = 7
DEFAULT_BATCH_SIZE = 100

# Every probe is a connection on the provider account that live TV streams
# from. Back to back they are a burst -- 100 in about two minutes -- and an
# Xtream panel answers a burst by refusing the stream that was already running
# (HTTP 509), which is a truncated recording. So: one at a time with a pause,
# never while live TV is being proxied, and not at all once the provider has
# said it is over its limit.
PROBE_INTERVAL_SECONDS = 3.0
PROVIDER_BUSY_STATUSES = {429, 509}
_probe_state = {"provider_busy": False, "busy_seq": 0}
# One sweep at a time: the 04:30 job and "Run sweep" both take it without
# waiting. A second sweep would read the same cursor, probe the same titles
# alongside the first (two connections at once is what a one-connection
# account answers 509 to), and its start would clear the first one's
# `provider_busy`. The scheduler's max_instances=1 only covers its own runs.
_sweep_lock = threading.Lock()


def _note_provider_busy():
    """A probe was answered 429/509. `provider_busy` stops the sweep for the
    rest of its run; `busy_seq` lets a recheck notice a 509 that happened
    during ITS run without resetting the sweep's flag (they can overlap)."""
    _probe_state["provider_busy"] = True
    _probe_state["busy_seq"] = _probe_state.get("busy_seq", 0) + 1


def _live_streams_active() -> bool:
    """True while Tentacle is proxying at least one live stream."""
    try:
        from routers import livetv
        slots = getattr(livetv, "_stream_slots", None)
        if slots is not None and getattr(slots, "active", 0) > 0:
            return True
        if getattr(livetv, "_shared_streams", None):
            return True
        # Without the configurable ceiling (#87) the limiter is a plain
        # asyncio.Semaphore: fewer free permits than it started with means a
        # stream is holding one.
        sem = getattr(livetv, "_stream_semaphore", None)
        free = getattr(sem, "_value", None)
        size = getattr(livetv, "_MAX_CONCURRENT_STREAMS", None)
        return isinstance(free, int) and isinstance(size, int) and free < size
    except Exception:
        return False

def _someone_watching(db) -> bool:
    """Live TV through Tentacle, or anything playing in Jellyfin (a VOD .strm
    streams straight from the provider, so only Jellyfin knows)."""
    from services.provider_activity import jellyfin_playing
    return _live_streams_active() or jellyfin_playing(db)


# 4xx codes that mean "not right now", not "not any more": the account's
# max_connections are already in use, the provider is rate-limiting our own
# sweep, or the credentials were refused. Marking a title dead on one of these
# is how a one-connection IPTV account loses its library to a nightly sweep.
INCONCLUSIVE_STATUSES = {401, 403, 407, 408, 423, 425, 429}

# Direct provider URLs as written by the VOD sync:
#   http://server/movie/{user}/{pass}/{stream_id}.mp4
#   http://server/series/{user}/{pass}/{episode_id}.mp4
_STREAM_ID_RE = re.compile(r"/(movie|series)/[^/]+/[^/]+/(\d+)\.")


def _read_strm(strm_path: str):
    try:
        return Path(strm_path).read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _parse_stream_id(url: str):
    from services import vod_tokens
    via_tentacle = vod_tokens.stream_id_in_url(url)
    if via_tentacle:
        return via_tentacle
    m = _STREAM_ID_RE.search(url or "")
    return (m.group(1), int(m.group(2))) if m else (None, None)


def _direct_url(url: str, kind, stream_id, provider) -> str:
    """The provider's own address for a probe. A .strm that points at
    Tentacle's /api/vod route must not be probed through Tentacle itself:
    that would take a playback slot for a health check."""
    from services import vod_tokens
    from services.xtream_client import quote_cred
    if provider and kind and stream_id and vod_tokens.is_vod_url(url):
        container = url.rsplit(".", 1)[-1].split("?")[0] if "." in url else "mp4"
        path = "movie" if kind == "movie" else "series"
        login = f"{quote_cred(provider.username)}/{quote_cred(provider.password)}"
        return f"{provider.server_url.rstrip('/')}/{path}/{login}/{stream_id}.{container}"
    return url


_PAGE_MAX_BYTES = 1 << 20
_TOTAL_RE = re.compile(r"/\s*(\d+)\s*$")


def _is_page(headers) -> bool:
    """An HTML answer too small to be a film: what a provider sends for a
    file it still lists but no longer has (#1011; the relay's
    routers/vod._not_the_file judges it the same way)."""
    ctype = (headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype not in ("text/html", "application/xhtml+xml"):
        return False
    length = (headers.get("content-length") or "").strip()
    total = _TOTAL_RE.search(headers.get("content-range") or "")
    size = int(total.group(1)) if total else (int(length) if length.isdigit() else None)
    return size is None or size < _PAGE_MAX_BYTES


def _probe_url(url: str, user_agent: str) -> bool | None:
    """Streamed range-GET reachability check. True = alive, False = definitively
    dead (HTTP error status / empty body), None = inconclusive."""
    try:
        with requests.get(url, headers={"Range": "bytes=0-65535", "User-Agent": user_agent},
                          timeout=(10, 15), stream=True, allow_redirects=True) as r:
            if r.status_code in (200, 206):
                if _is_page(getattr(r, "headers", None) or {}):
                    return False        # #1011: listed, but the file is gone
                for chunk in r.iter_content(65536):
                    return len(chunk) > 0
                return False
            if r.status_code in PROVIDER_BUSY_STATUSES:
                _note_provider_busy()
                return None
            if r.status_code in INCONCLUSIVE_STATUSES:
                return None
            if 400 <= r.status_code < 500:
                return False
            return None  # 5xx — provider hiccup, not proof the content is gone
    except requests.RequestException:
        return None


def check_stream(db, media_type: str, kind: str, stream_id: int, url: str, provider: Provider,
                 listed_is_alive: bool = True) -> bool | None:
    """True = alive, False = dead, None = couldn't determine.
    `listed_is_alive=False`: a film its catalog still lists is opened too --
    a known-bad entry's recheck, since a listed film's file can be gone (#1011)."""
    user_agent = (provider.user_agent if provider else None) or "TiviMate/4.7.0 (Linux; Android 12)"
    # Movies: catalog check is authoritative and cheap
    if kind == "movie" and provider and provider.provider_type == "xtream":
        try:
            from services.xtream_client import XtreamClient
            client = XtreamClient(provider.server_url, provider.username, provider.password,
                                  user_agent=user_agent, timeout=20)
            try:
                data = client.get_vod_info(stream_id)
            finally:
                client.close()
            if isinstance(data, dict):
                user_info = data.get("user_info")
                if isinstance(user_info, dict) and not user_info.get("auth", 1):
                    # Credentials refused / account throttled — this answer says
                    # nothing about whether the title is still in the catalog.
                    logger.warning(
                        f"[Stream health] catalog check for vod {stream_id} came back "
                        f"unauthenticated — treating as inconclusive"
                    )
                elif "info" in data:
                    if data["info"]:
                        # Its length (and TMDB id), kept for the wrong-movie
                        # check: no request of its own (#309).
                        try:
                            from services.stream_evidence import record_vod_info
                            record_vod_info(db, provider.id, str(stream_id), data["info"])
                        except Exception as e:   # never changes this check's verdict
                            logger.debug(f"[Stream health] length of vod {stream_id} not kept: {type(e).__name__}")
                    # Providers signal "unknown vod_id" with an empty info block.
                    if not data["info"] or listed_is_alive:
                        return bool(data["info"])
                else:
                    # Not a get_vod_info answer at all (empty body, error JSON):
                    # fall through to the reachability probe rather than
                    # declaring the title gone.
                    logger.debug(
                        f"[Stream health] catalog answer for vod {stream_id} had no "
                        f"info block — falling back to a probe"
                    )
        except Exception as e:
            logger.debug(f"[Stream health] catalog check inconclusive for vod {stream_id}: {e}")
    return _probe_url(_direct_url(url, kind, stream_id, provider), user_agent)


def _mark_bad(db, media_type: str, tmdb_id: int, title: str, episode: str,
              strm_path: str, stream_url: str):
    entry = db.query(StreamHealth).filter(StreamHealth.strm_path == strm_path).first()
    now = datetime.utcnow()
    if entry:
        entry.fail_count = (entry.fail_count or 1) + 1
        entry.last_checked_at = now
        # Dead at the address the file holds now: that is what Remove checks
        # against (a file the sync repointed since is not this entry's).
        if stream_url:
            entry.stream_url = stream_url
    else:
        db.add(StreamHealth(
            media_type=media_type, tmdb_id=tmdb_id, title=title, episode=episode,
            strm_path=strm_path, stream_url=stream_url,
            fail_count=1, first_failed_at=now, last_checked_at=now,
        ))
    db.commit()


def _provider_map(db) -> dict:
    return {p.id: p for p in db.query(Provider).all()}


def _series_sample_strm(show_dir: str):
    """First .strm under a show folder — a cheap liveness sample. If the
    provider dropped the show, every episode URL dies together."""
    try:
        root = Path(show_dir)
        if not root.is_dir():
            return None
        for f in sorted(root.rglob("*.strm")):
            return str(f)
    except OSError:
        pass
    return None


def _check_item(db, item, media_type: str, providers: dict) -> bool | None:
    """Check one Movie/Series row. Returns alive/dead/inconclusive; records
    dead results in the registry."""
    if getattr(item, "strm_disabled", False):
        # Not managed by Tentacle any more — its streams are the user's problem
        # and a "dead stream" result would only produce noise.
        return None
    if media_type == "movie":
        strm_path = item.strm_path
        episode = None
    else:
        strm_path = _series_sample_strm(item.strm_path) if item.strm_path else None
        episode = None
        if strm_path:
            m = re.search(r"S(\d{2})E(\d{2})", Path(strm_path).stem, re.IGNORECASE)
            if m:
                episode = f"S{m.group(1)}E{m.group(2)}"
    if not strm_path or not Path(strm_path).exists():
        return None
    url = _read_strm(strm_path)
    if not url:
        return None
    kind, stream_id = _parse_stream_id(url)
    provider = providers.get(item.provider_id)
    alive = check_stream(db, media_type, kind, stream_id, url, provider)
    if alive is False:
        _mark_bad(db, media_type, item.tmdb_id, item.title, episode, strm_path, url)
    elif alive is True:
        # Alive now: an entry from an earlier dead verdict (the file was
        # repaired or repointed since) must not keep offering Remove.
        stale = db.query(StreamHealth).filter(StreamHealth.strm_path == strm_path).first()
        if stale:
            db.delete(stale)
            db.commit()
    return alive


def check_title(db, media_type: str, tmdb_id: int) -> dict:
    """On-demand check for one library title."""
    model = Movie if media_type == "movie" else Series
    item = db.query(model).filter(model.tmdb_id == tmdb_id).first()
    if not item or not item.strm_path:
        return {"ok": False, "error": "No VOD record with a .strm path for this title"}
    alive = _check_item(db, item, media_type, _provider_map(db))
    return {"ok": True, "title": item.title,
            "result": "alive" if alive else ("dead" if alive is False else "inconclusive")}


def recheck_known_bad(db, limit: int = 0) -> dict:
    """Re-test known-bad entries; clear the ones that recovered or whose files
    are gone (nothing left to track). `limit` > 0 re-tests at most that many
    this call (the dashboard button: at 3 s per probe, a long list would
    outlast a reverse proxy's request timeout) and reports the remainder."""
    providers = _provider_map(db)
    cleared, rechecked = [], 0
    deferred = provider_busy = False
    remaining = 0
    # "Over its limit" is about THIS run: a 509 seen by an earlier sweep or
    # "Check now" must not keep the Recheck button dead until the next sweep
    # -- and resetting the shared flag could un-stop a sweep running now.
    busy_at_start = _probe_state.get("busy_seq", 0)
    # Least recently re-tested first, so successive limited calls work
    # through the whole list instead of re-testing the same few each time.
    entries = db.query(StreamHealth).order_by(StreamHealth.last_checked_at.asc(), StreamHealth.id.asc()).all()
    for index, entry in enumerate(entries):
        if limit and rechecked >= limit:
            remaining = len(entries) - index
            break
        if not Path(entry.strm_path).exists():
            cleared.append(entry.title)
            db.delete(entry)
            continue
        # The file's address first: a sync that repointed or repaired the
        # .strm since (a re-listed stream id, new credentials, VOD through
        # Tentacle) left the recorded address behind, and probing that kept
        # a playing title "dead" for good. A blank file falls back to it.
        current = _read_strm(entry.strm_path)
        url = current or entry.stream_url
        if not url:
            continue
        # Each re-test is a real stream open on the account. The same manners
        # as the sweep: pace them, stand aside for live TV, a recording and
        # anything playing in Jellyfin (#689), and stop once the provider says it is over its limit. What was not
        # re-tested waits for the next run.
        if _someone_watching(db):
            deferred = True
            break
        if _probe_state.get("busy_seq", 0) != busy_at_start:
            provider_busy = True
            break
        if rechecked:
            time.sleep(PROBE_INTERVAL_SECONDS)
        kind, stream_id = _parse_stream_id(url)
        # Look up provider through the library record (creds may have rotated)
        model = Movie if entry.media_type == "movie" else Series
        item = db.query(model).filter(model.tmdb_id == entry.tmdb_id).first()
        provider = providers.get(item.provider_id) if item else None
        rechecked += 1
        alive = check_stream(db, entry.media_type, kind, stream_id, url, provider, listed_is_alive=False)
        entry.last_checked_at = datetime.utcnow()
        if alive is True:
            cleared.append(entry.title)
            db.delete(entry)
        elif alive is False:
            entry.fail_count = (entry.fail_count or 1) + 1
            entry.stream_url = url   # dead at this address (Remove checks against it)
    db.commit()
    return {"rechecked": rechecked, "cleared": cleared,
            "deferred": deferred, "provider_busy": provider_busy, "remaining": remaining}


def stream_health_sweep_running() -> bool:
    return _sweep_lock.locked()


def start_stream_health_sweep() -> bool:
    """"Run sweep": run it in the background. False (nothing started) while a
    sweep is already running."""
    if not _sweep_lock.acquire(blocking=False):
        return False

    def run():
        try:
            _sweep()
        finally:
            _sweep_lock.release()
    try:
        threading.Thread(target=run, daemon=True, name="stream-health-sweep").start()
    except Exception:
        _sweep_lock.release()
        raise
    return True


def run_stream_health_sweep() -> bool:
    """Daily job: recheck stale known-bad entries, then probe the next rotating
    batch of healthy VOD titles. False (nothing probed) while a sweep is
    already running."""
    if not _sweep_lock.acquire(blocking=False):
        logger.info("[Stream health] a sweep is already running — this one probes nothing")
        return False
    try:
        _sweep()
    finally:
        _sweep_lock.release()
    return True


def _sweep():
    db = SessionLocal()
    try:
        stats = {"rechecked": 0, "cleared": 0, "probed": 0, "new_bad": 0, "inconclusive": 0}
        _probe_state["provider_busy"] = False
        if _someone_watching(db):
            stats["deferred"] = True
            set_setting(db, "stream_health_last_run", json.dumps({
                "at": datetime.utcnow().isoformat(), **stats,
            }))
            logger.info("[Stream health] someone is watching — sweep deferred, nothing probed")
            return

        # 1. Recheck known-bad entries older than the recheck window
        cutoff = datetime.utcnow() - timedelta(days=KNOWN_BAD_RECHECK_DAYS)
        stale = db.query(StreamHealth).filter(StreamHealth.last_checked_at < cutoff).count()
        if stale:
            result = recheck_known_bad(db)
            stats["rechecked"] = result["rechecked"]
            stats["cleared"] = len(result["cleared"])

        # 2. Probe the next batch of healthy items (movies + series interleaved,
        #    cursor per type so both make progress every night)
        try:
            batch_size = int(get_setting(db, "stream_health_batch_size", str(DEFAULT_BATCH_SIZE)))
        except ValueError:
            batch_size = DEFAULT_BATCH_SIZE
        providers = _provider_map(db)
        bad_paths = {e.strm_path for e in db.query(StreamHealth.strm_path).all()}

        for media_type, model in (("movie", Movie), ("series", Series)):
            per_type = max(1, batch_size // 2)
            cursor_key = f"stream_health_cursor_{media_type}"
            try:
                cursor = int(get_setting(db, cursor_key, "0"))
            except ValueError:
                cursor = 0
            items = (db.query(model)
                     .filter(model.source.like("provider_%"), model.strm_path.isnot(None))
                     .order_by(model.id)
                     .all())
            if not items:
                continue
            if cursor >= len(items):
                cursor = 0
            batch = items[cursor:cursor + per_type]
            done = 0
            for item in batch:
                # Stand aside the moment somebody starts watching or recording,
                # and stop once the provider says it is over its limit. The
                # cursor rests on the first title NOT probed, so nothing is
                # skipped -- the next sweep picks up here.
                if _someone_watching(db):
                    stats["deferred"] = True
                    break
                if _probe_state["provider_busy"]:
                    stats["provider_busy"] = True
                    break
                if item.strm_path not in bad_paths:
                    if stats["probed"]:
                        time.sleep(PROBE_INTERVAL_SECONDS)
                    alive = _check_item(db, item, media_type, providers)
                    stats["probed"] += 1
                    if alive is False:
                        stats["new_bad"] += 1
                    elif alive is None:
                        stats["inconclusive"] += 1
                done += 1
            set_setting(db, cursor_key, str(cursor + done))
            if _probe_state["provider_busy"]:
                stats["provider_busy"] = True
            if stats.get("deferred") or stats.get("provider_busy"):
                break

        set_setting(db, "stream_health_last_run", json.dumps({
            "at": datetime.utcnow().isoformat(), **stats,
        }))
        if stats["new_bad"]:
            log_activity(db, "stream_health",
                         f"Stream health sweep: {stats['new_bad']} dead stream(s) found "
                         f"({stats['probed']} probed)")
        if stats.get("deferred"):
            logger.info(f"[Stream health] someone started watching — sweep stopped early: {stats}")
        elif stats.get("provider_busy"):
            logger.warning(f"[Stream health] provider answered 429/509 — sweep stopped early: {stats}")
        else:
            logger.info(f"[Stream health] sweep complete: {stats}")
    except Exception:
        logger.exception("[Stream health] sweep failed")
    finally:
        db.close()


def remove_dead_stream(db, entry_id: int, user_name: str = None) -> dict:
    """Delete the dead .strm (+ .nfo / DB record for movies) and drop the
    registry entry."""
    entry = db.query(StreamHealth).filter(StreamHealth.id == entry_id).first()
    if not entry:
        return {"ok": False, "error": "Entry not found"}

    # The entry says the address it found dead. A file that plays another one
    # now (the sync repointed or repaired it) was never tested: deleting it
    # would remove a title that may well play. Recheck tests it first.
    current = _read_strm(entry.strm_path)
    if current and entry.stream_url and current != entry.stream_url:
        return {"ok": False, "error": "The file has changed since it was found dead; press Recheck first"}

    strm = Path(entry.strm_path)
    try:
        if entry.media_type == "movie":
            from services.dub_versions import remove_versions
            remove_versions(strm)   # #957: never left behind as the film, file or not
        if strm.exists():
            strm.unlink()
            nfo = strm.with_suffix(".nfo")
            if nfo.exists():
                nfo.unlink()
            if strm.parent.exists() and not any(strm.parent.iterdir()):
                strm.parent.rmdir()
    except OSError as e:
        return {"ok": False, "error": f"File delete failed: {e}"}

    detail = "Dead stream removed — .strm/.nfo deleted"
    if entry.media_type == "movie":
        movie = db.query(Movie).filter(Movie.tmdb_id == entry.tmdb_id).first()
        if movie and movie.strm_path == entry.strm_path:
            db.delete(movie)
            detail += " along with the library record"
    # Series entries only remove the sampled episode file — the show record
    # stays; remaining episodes get their own entries if they're dead too.

    label = entry.title + (f" {entry.episode}" if entry.episode else "")
    log_deletion(db, kind="stream-health", name=label, media_type=entry.media_type,
                 reason="manual", user_name=user_name, detail=detail)
    db.delete(entry)
    db.commit()
    return {"ok": True, "title": label}


_noted_dead: dict = {}                 # (provider id, kind, stream id) -> when the relay last noted it
_NOTE_AGAIN_SECONDS = 3600


def note_dead_at_play(provider_id: int, kind: str, stream_id: int) -> bool:
    """The relay found this title's file gone (#1011: listed, but the
    provider answers a page). The catalog check can't see that, so record it
    as known bad here, as a sweep's dead verdict is: the duplicates rule
    then never deletes a download in its favour, and the weekly recheck
    opens the file before clearing it. Films only (a film's .strm names its
    stream id; an episode's would need every episode file read). True when
    an entry was written."""
    key = (provider_id, kind, stream_id)
    now = time.monotonic()
    if kind != "movie" or now - _noted_dead.get(key, -1e9) < _NOTE_AGAIN_SECONDS:
        return False
    _noted_dead[key] = now
    db = SessionLocal()
    try:
        for m in db.query(Movie).filter(Movie.provider_id == provider_id, Movie.strm_path.isnot(None)).all():
            url = _read_strm(m.strm_path)
            if url and _parse_stream_id(url) == ("movie", stream_id):
                _mark_bad(db, "movie", m.tmdb_id, m.title, None, m.strm_path, url)
                logger.info(f"[Stream health] {m.title}: its file is gone at the provider (found at play); "
                            f"known bad until a recheck opens it")
                return True
        return False
    except Exception as e:
        logger.warning(f"[Stream health] couldn't note a dead file at play ({type(e).__name__}: {e})")
        return False
    finally:
        db.close()
