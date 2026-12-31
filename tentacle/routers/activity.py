"""
Tentacle - Activity Router
Real-time download queue from Radarr/Sonarr, plus the two waits either side of
it: titles still searching for a release, and titles not released yet.
Queue data fetched fresh every request; the wanted lists are cached (5min) and
dropped early whenever an item leaves the queue.
"""

import time
import threading
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import List, Optional

import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from models.database import get_db, get_setting, Movie, Series, DownloadRequest, TentacleUser, drop_own_interest, names_text, acts_for_everyone_refusal
from routers.auth import get_user_from_request
from services.download_health import classify_queue_item, get_stall_state

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/activity", tags=["activity"])

# ── Separate cache for the wanted lists (expensive, rarely changes) ───────
# Holds {"unreleased": [...], "searching": [...]}.
# "gen" counts invalidations, so a fetch that was running when the cache was
# invalidated does not store what it read before the change.
_unreleased_cache: dict = {"data": None, "ts": 0, "gen": 0}
# Each app's own wanted lists, behind the combined cache above (#204). A search
# changing state in Sonarr re-reads Sonarr only: the lists used to be cached as
# one, so it also re-read Radarr's entire /movie library (megabytes on a big
# install) up to three times per search.
_wanted_parts: dict = {"radarr": {"data": None, "ts": 0, "gen": 0},
                       "sonarr": {"data": None, "ts": 0, "gen": 0}}
# One wanted fetch at a time. With a slow Radarr/Sonarr a fetch takes longer
# than the Activity poll interval, and every request that found the cache empty
# used to fetch everything again, piling more load onto the slow app.
_wanted_lock = threading.Lock()
# The wanted lists are two or three large Radarr/Sonarr reads, so they are
# cached; searches started in Radarr/Sonarr themselves are noticed through
# their command lists (see _watch_arr_searches) and refresh it at once.
UNRELEASED_TTL = 60
# How long a request waits for another one's read of the wanted lists before
# it answers with the lists it last had. Every waiting request holds the pooled
# connection its sign-in took: waiting out a slow Radarr/Sonarr read let polls
# take the whole pool, and every route failed until the read ended (#1020).
_WANTED_WAIT = 5.0
SEARCHING_LIMIT = 20
UNRELEASED_LIMIT = 20   # Upcoming's first page; requests past it are always listed (#958)
# Queue ids seen on the previous poll. When one disappears a download finished
# (or was removed), so the wanted lists are re-read rather than showing that
# title as "searching" again until the cache expires.
_last_queue_keys: set = set()

# ── Throttled refresh (don't spam Radarr/Sonarr command queue) ────────────
_last_refresh: dict = {"radarr": 0, "sonarr": 0}
REFRESH_INTERVAL = 5  # seconds between RefreshMonitoredDownloads calls


# ── Searches started in Radarr/Sonarr themselves ──────────────────────────
# Re-monitoring an episode and pressing Search in Sonarr changes nothing
# Tentacle hears about: no webhook fires for it. Their command lists are cheap
# to read, so a new or finished search there re-reads the wanted lists —
# the title shows as Searching within seconds, not after the cache expires.
SEARCH_COMMANDS = {"EpisodeSearch", "SeasonSearch", "SeriesSearch", "MissingEpisodeSearch",
                   "MoviesSearch", "MissingMoviesSearch", "CutoffUnmetMoviesSearch",
                   "CutOffUnmetEpisodeSearch"}
COMMAND_WATCH_INTERVAL = 5
# "seen": the last good reading per app ({"radarr": {(id, status), ...}}). An
# app whose list could not be read keeps its previous reading and only its own
# changes go unnoticed; the other app is still watched.
_command_watch: dict = {"ts": 0, "seen": {}}
# Held for a whole watch: a second request arriving meanwhile skips it rather
# than reading the lists again (or waiting on a slow app).
_command_watch_lock = threading.Lock()


def _search_command_states(url: str, api_key: str) -> Optional[set]:
    try:
        r = requests.get(f"{url.rstrip('/')}/api/v3/command", headers={"X-Api-Key": api_key}, timeout=3)
        r.raise_for_status()
        return {(c.get("id"), c.get("status")) for c in (r.json() or [])
                if c.get("name") in SEARCH_COMMANDS}
    except Exception as e:
        logger.debug(f"Command list read failed: {e}")
        return None


def _watch_arr_searches(db: Session) -> None:
    """Drop the wanted cache when a search starts or finishes in Radarr/Sonarr."""
    if not _command_watch_lock.acquire(blocking=False):
        return
    try:
        now = time.time()
        if now - _command_watch["ts"] < COMMAND_WATCH_INTERVAL:
            return
        _command_watch["ts"] = now
        seen = _command_watch.get("seen") or {}
        changed = []
        for prefix in ("radarr", "sonarr"):
            url, key = get_setting(db, f"{prefix}_url"), get_setting(db, f"{prefix}_api_key")
            if not (url and key):
                seen.pop(prefix, None)
                continue
            got = _search_command_states(url, key)
            if got is None:
                continue  # unknown for this app only: not a change, and its last reading stands
            if prefix in seen and got - seen[prefix]:
                changed.append(prefix)
            seen[prefix] = got
        _command_watch["seen"] = seen
        for prefix in changed:
            invalidate_wanted_cache(prefix)     # only that app's lists (#204)
    finally:
        _command_watch_lock.release()


def _trigger_refresh_throttled(key: str, url: str, api_key: str) -> None:
    """Tell Radarr/Sonarr to re-check download client progress.
    Throttled to once per REFRESH_INTERVAL to avoid command queue backlog."""
    now = time.time()
    if (now - _last_refresh[key]) < REFRESH_INTERVAL:
        return
    _last_refresh[key] = now
    try:
        requests.post(
            f"{url.rstrip('/')}/api/v3/command",
            headers={"X-Api-Key": api_key},
            json={"name": "RefreshMonitoredDownloads"},
            timeout=2,
        )
    except Exception:
        pass


def _fetch_radarr_queue(url: str, api_key: str) -> list:
    """Fetch active download queue from Radarr."""
    try:
        r = requests.get(
            f"{url.rstrip('/')}/api/v3/queue",
            headers={"X-Api-Key": api_key},
            params={"pageSize": 100, "includeUnknownMovieItems": False, "includeMovie": True},
            timeout=5,
        )
        r.raise_for_status()
        return r.json().get("records", [])
    except Exception as e:
        logger.warning(f"Radarr queue fetch failed: {e}")
        return []


def _fetch_sonarr_queue(url: str, api_key: str) -> list:
    """Fetch active download queue from Sonarr."""
    try:
        r = requests.get(
            f"{url.rstrip('/')}/api/v3/queue",
            headers={"X-Api-Key": api_key},
            params={"pageSize": 100, "includeUnknownSeriesItems": False, "includeSeries": True, "includeEpisode": True},
            timeout=5,
        )
        r.raise_for_status()
        return r.json().get("records", [])
    except Exception as e:
        logger.warning(f"Sonarr queue fetch failed: {e}")
        return []


def _fetch_radarr_unreleased(url: str, api_key: str) -> list:
    """Monitored movies without files whose release is still ahead."""
    return _fetch_radarr_wanted(url, api_key)["unreleased"]


def _fetch_radarr_wanted(url: str, api_key: str) -> dict:
    """Monitored movies without files, split by why there is no file yet.

    "unreleased": a release date is still ahead. "searching": nothing is ahead
    and Radarr considers the movie available, so it is looking for a release —
    the gap between asking for a title and a download starting, which can be
    minutes or days and used to show nothing at all. One /movie read serves
    both, so the new list costs no extra request.
    """
    empty = {"unreleased": [], "searching": []}
    try:
        r = requests.get(
            f"{url.rstrip('/')}/api/v3/movie",
            headers={"X-Api-Key": api_key},
            timeout=15,
        )
        r.raise_for_status()
        movies = r.json()
        now = datetime.utcnow()
        unreleased = []
        searching = []
        release_labels = {
            "digitalRelease": "Digital",
            "physicalRelease": "Physical",
            "inCinemas": "Theatrical",
        }
        for m in movies:
            if not m.get("monitored") or m.get("hasFile"):
                continue
            release = None
            release_type = None
            all_dates = {}
            for field in ("digitalRelease", "physicalRelease", "inCinemas"):
                val = m.get(field)
                if val:
                    try:
                        dt = datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
                        all_dates[release_labels[field]] = dt.strftime("%Y-%m-%d")
                        if dt > now and (release is None or dt < release):
                            release = dt
                            release_type = release_labels[field]
                    except (ValueError, TypeError):
                        pass
            if not release and m.get("isAvailable", True):
                # Released. Radarr only searches once the movie meets its
                # minimum availability; before that it is waiting, not looking
                # (below: upcoming, with no date when Radarr has none ahead,
                # e.g. announced, or in cinemas with no digital date yet).
                searching.append({
                    "tmdb_id": m.get("tmdbId"),
                    "title": m.get("title", ""),
                    "year": str(m.get("year", "")),
                    "overview": m.get("overview", ""),
                    "media_type": "movie",
                    "source": "radarr",
                    "status": "searching",
                    "waiting_since": _iso_date(m.get("added")),
                    "last_searched": _iso_date(m.get("lastSearchTime")),
                    "radarr_poster": _extract_poster(m),
                })
                continue

            # Extract YouTube trailer from Radarr metadata
            trailer_url = None
            for yt in (m.get("youTubeTrailerId"),):
                if yt:
                    trailer_url = f"https://www.youtube.com/watch?v={yt}"
                    break

            unreleased.append({
                "tmdb_id": m.get("tmdbId"),
                "title": m.get("title", ""),
                "year": str(m.get("year", "")),
                "overview": m.get("overview", ""),
                "media_type": "movie",
                "source": "radarr",
                # No date ahead: "" (clients count down only to a real date).
                "release_date": release.strftime("%Y-%m-%d") if release else "",
                "release_type": release_type or "TBA",
                "all_dates": all_dates,
                "status": "unreleased",
                "radarr_poster": _extract_poster(m),
                "trailer_url": trailer_url,
            })
        unreleased.sort(key=_release_sort_key)
        return {"unreleased": unreleased, "searching": searching}
    except Exception as e:
        logger.debug(f"Radarr wanted fetch failed: {e}")
        return empty


def _release_sort_key(item) -> str:
    """Soonest first; no date yet ("") last."""
    return item.get("release_date") or "9999-99-99"


def _parse_dt(val) -> Optional[datetime]:
    """Radarr/Sonarr timestamp -> naive UTC datetime, or None."""
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _iso_date(val) -> Optional[str]:
    dt = _parse_dt(val)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _read_sonarr_series(url: str, api_key: str) -> Optional[list]:
    """Sonarr's whole series list, or None when it could not be read."""
    try:
        r = requests.get(f"{url.rstrip('/')}/api/v3/series", headers={"X-Api-Key": api_key}, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        logger.debug(f"Sonarr series list fetch failed: {e}")
        return None


def _read_once(read):
    """`read()` at most once, however many helpers ask for its answer: one
    refresh reads Sonarr's /series once, not once per helper (#204)."""
    box = []

    def get():
        if not box:
            box.append(read())
        return box[0]
    return get


def _fetch_sonarr_file_counts(url: str, api_key: str, series=None) -> dict:
    """Series id → episode files on disk. The episodes embedded in
    wanted/missing carry no statistics, so ask the series list. `series`,
    when given, supplies that list (see _read_once)."""
    all_series = series() if series is not None else _read_sonarr_series(url, api_key)
    try:
        return {s["id"]: (s.get("statistics") or {}).get("episodeFileCount", 0)
                for s in all_series or [] if s.get("id")}
    except Exception as e:
        logger.debug(f"Sonarr series stats fetch failed: {e}")
        return {}


# Episodes are read by id this many at a time: a long pick's ids would not fit
# in one address (Sonarr refuses a request line over 8 KB).
EPISODE_READ_CHUNK = 100


def _sonarr_episode_searches(url: str, api_key: str) -> dict:
    """Episode id → when it was asked for, for every EpisodeSearch Sonarr has
    queued or is running. Manage Episodes, Download More and an add with
    picked episodes all search this way, and Sonarr works through the picks
    one at a time: 105 of them took 22 minutes. Empty if it can't be read."""
    try:
        r = requests.get(f"{url.rstrip('/')}/api/v3/command", headers={"X-Api-Key": api_key}, timeout=3)
        r.raise_for_status()
        commands = r.json()
    except Exception as e:
        logger.debug(f"Sonarr command list read failed: {e}")
        return {}
    asked: dict = {}
    for c in commands if isinstance(commands, list) else []:
        if not isinstance(c, dict) or c.get("name") != "EpisodeSearch" \
                or c.get("status") not in ("queued", "started"):
            continue
        at = _parse_dt(c.get("queued")) or datetime.utcnow()
        for eid in (c.get("body") or {}).get("episodeIds") or []:
            if eid not in asked or at > asked[eid]:
                asked[eid] = at
    return asked


def _read_sonarr_episodes(url: str, api_key: str, ids: list) -> list:
    """Sonarr's records for these episodes, each with its series (the shape
    wanted/missing gives). What was read before a failure is kept."""
    out = []
    for i in range(0, len(ids), EPISODE_READ_CHUNK):
        try:
            r = requests.get(f"{url.rstrip('/')}/api/v3/episode", headers={"X-Api-Key": api_key},
                             params={"episodeIds": ids[i:i + EPISODE_READ_CHUNK], "includeSeries": "true"},
                             timeout=15)
            r.raise_for_status()
            body = r.json()
        except Exception as e:
            logger.debug(f"Sonarr episode read failed: {e}")
            break
        out += [ep for ep in body if isinstance(ep, dict)] if isinstance(body, list) else []
    return out


def _fetch_sonarr_searching(url: str, api_key: str, file_counts: Optional[dict] = None) -> list:
    """Monitored series with aired episodes Sonarr has not found yet.

    Sonarr's own Wanted → Missing list: monitored, aired, no file. One entry
    per series, with how many episodes are outstanding and the first of them.
    `waiting_since` is when the newest of those became wanted — the later of
    the series being added and the episode airing — so a new episode of a
    long-followed show counts from its air date, not from years ago.

    Plus the episodes Sonarr is searching for right now, whatever their show:
    a show added for a few picked episodes is left unmonitored itself
    (services/sonarr.py), and Sonarr's Wanted list leaves out every episode of
    an unmonitored show — so picks showed nowhere until each one was grabbed.
    They count from when they were asked for.
    """
    asked = _sonarr_episode_searches(url, api_key)

    def page(sort_key: str, size: int) -> list:
        r = requests.get(
            f"{url.rstrip('/')}/api/v3/wanted/missing",
            headers={"X-Api-Key": api_key},
            params={"page": 1, "pageSize": size, "monitored": "true",
                    "includeSeries": "true",
                    "sortKey": sort_key, "sortDirection": "descending"},
            timeout=15,
        )
        r.raise_for_status()
        body = r.json()
        return body.get("records", []) if isinstance(body, dict) else (body or [])

    try:
        records = list(page("episodes.airDateUtc", 250))
    except Exception as e:
        logger.debug(f"Sonarr wanted/missing fetch failed: {e}")
        return []
    # The newest-aired page misses an old episode someone just re-monitored and
    # searched in a long backlog; the most recently searched ones catch it.
    try:
        seen_ids = {ep.get("id") for ep in records}
        records += [ep for ep in page("episodes.lastSearchTime", 50) if ep.get("id") not in seen_ids]
    except Exception as e:
        logger.debug(f"Sonarr wanted/missing (recently searched) fetch failed: {e}")
    # Episodes being searched that neither page has: an unmonitored show's
    # picks, or old picks in a long backlog.
    listed = {ep.get("id") for ep in records}
    records += _read_sonarr_episodes(url, api_key, [eid for eid in asked if eid not in listed])

    now = datetime.utcnow()
    by_series: dict = {}
    for ep in records:
        if ep.get("hasFile") or ep.get("monitored") is False:
            continue
        aired = _parse_dt(ep.get("airDateUtc"))
        if not aired or aired > now:
            continue
        series = ep.get("series") or {}
        # Sonarr looks for an unmonitored show's episodes only while a search
        # someone asked for runs; after it, not at all.
        if series.get("monitored") is False and ep.get("id") not in asked:
            continue
        sid = ep.get("seriesId") or series.get("id")
        if not sid:
            continue
        added = _parse_dt(series.get("added"))
        wanted_since = max(d for d in (aired, added, asked.get(ep.get("id"))) if d)
        entry = by_series.get(sid)
        if entry is None:
            entry = by_series[sid] = {
                "series": series, "episodes": {}, "ids": [], "wanted_since": wanted_since, "last_searched": None,
            }
        key = (ep.get("seasonNumber", 0), ep.get("episodeNumber", 0))
        if key not in entry["episodes"]:    # a dict: a whole show's pick is thousands
            entry["episodes"][key] = None
            if ep.get("id") is not None:
                entry["ids"].append(ep["id"])
        searched = _parse_dt(ep.get("lastSearchTime"))
        if searched and (entry["last_searched"] is None or searched > entry["last_searched"]):
            entry["last_searched"] = searched
        if wanted_since > entry["wanted_since"]:
            entry["wanted_since"] = wanted_since

    searching = []
    for sid, entry in by_series.items():
        series = entry["series"]
        eps = sorted(entry["episodes"])
        labels = [f"S{a:02d}E{b:02d}" for a, b in eps]
        first = labels[0]
        searching.append({
            "tmdb_id": series.get("tmdbId") or 0,
            "tvdb_id": series.get("tvdbId") or 0,
            "title": series.get("title", ""),
            "year": str(series.get("year", "")),
            "overview": series.get("overview", ""),
            "media_type": "series",
            "source": "sonarr",
            "status": "searching",
            "episode": first if len(eps) == 1 else f"{first} +{len(eps) - 1}",
            "missing_episodes": len(eps),
            "missing_labels": labels[:50],
            # Anything on disk: removing the show would delete it, so clients
            # offer "stop looking for the missing episodes" instead.
            "episodes_on_disk": (file_counts or {}).get(sid, 0),
            "waiting_since": entry["wanted_since"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_searched": entry["last_searched"].strftime("%Y-%m-%dT%H:%M:%SZ") if entry["last_searched"] else None,
            "sonarr_poster": _extract_poster(series),
            # Server-side only (stripped from the API): exactly the episodes
            # this card counts, so "stop looking" (no list = all of them)
            # never reaches past what the person was shown.
            "_missing_ids": list(entry["ids"]),
            "_sonarr_id": sid,
            # Server-side only too: every label, so a download takes just its
            # own episode off the card (get_activity).
            "_labels": labels,
        })
    return searching


def _fetch_sonarr_unreleased(url: str, api_key: str, series=None) -> list:
    """Fetch monitored series from Sonarr that haven't aired yet. `series`,
    when given, supplies the series list (see _read_once)."""
    all_series = series() if series is not None else _read_sonarr_series(url, api_key)
    if all_series is None:
        return []
    try:
        now = datetime.utcnow()
        unreleased = []
        for s in all_series:
            if not s.get("monitored"):
                continue
            # Series with no episodes yet — check firstAired or nextAiring
            stats = s.get("statistics", {})
            if stats.get("episodeFileCount", 0) > 0:
                continue  # Already has episodes downloaded

            # Find the next air date
            release = None
            release_type = None
            next_airing = s.get("nextAiring")
            first_aired = s.get("firstAired")

            if next_airing:
                try:
                    dt = datetime.fromisoformat(next_airing.replace("Z", "+00:00")).replace(tzinfo=None)
                    if dt > now:
                        release = dt
                        release_type = "Premiere"
                except (ValueError, TypeError):
                    pass

            if not release and first_aired:
                try:
                    dt = datetime.fromisoformat(first_aired.replace("Z", "+00:00")).replace(tzinfo=None)
                    if dt > now:
                        release = dt
                        release_type = "Premiere"
                except (ValueError, TypeError):
                    pass

            if not release and (next_airing or first_aired):
                continue  # aired: the Wanted list has it (Searching)

            unreleased.append({
                "tmdb_id": s.get("tmdbId") or 0,
                "tvdb_id": s.get("tvdbId") or 0,
                "title": s.get("title", ""),
                "year": str(s.get("year", "")),
                "overview": s.get("overview", ""),
                "media_type": "series",
                "source": "sonarr",
                "release_date": release.strftime("%Y-%m-%d") if release else "",
                "release_type": release_type or "TBA",
                "all_dates": {release_type: release.strftime("%Y-%m-%d")} if release and release_type else {},
                "status": "unreleased",
                "sonarr_poster": _extract_poster(s),
            })
        unreleased.sort(key=_release_sort_key)
        return unreleased
    except Exception as e:
        logger.debug(f"Sonarr unreleased fetch failed: {e}")
        return []


def _format_time(timeleft: str) -> str:
    """Convert Radarr/Sonarr time string like '00:12:34' to readable format."""
    if not timeleft:
        return ""
    try:
        # Handle day format like "1.02:30:00" first
        if "." in timeleft.split(":")[0]:
            day_rest = timeleft.split(".")
            days = int(day_rest[0])
            rest = day_rest[1].split(":")
            h = int(rest[0]) if len(rest) > 0 else 0
            if days > 0:
                return f"{days}d {h}h"
            return f"{h}h"
        parts = timeleft.split(":")
        if len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
            if h == 0 and m == 0 and s == 0:
                return ""
            if h > 0:
                return f"{h}h {m}m"
            return f"{m}m {s}s" if m < 2 else f"{m}m"
    except (ValueError, IndexError):
        pass
    return timeleft


def _format_size(size_bytes) -> str:
    """Format bytes to human-readable size."""
    if not size_bytes:
        return ""
    try:
        size = float(size_bytes)
        if size >= 1073741824:
            return f"{size / 1073741824:.1f} GB"
        if size >= 1048576:
            return f"{size / 1048576:.0f} MB"
        return f"{size / 1024:.0f} KB"
    except (ValueError, TypeError):
        return ""


def _timeleft_seconds(timeleft) -> float:
    """Radarr/Sonarr's time left ('00:09:00', '1.02:30:00', '00:00:10.5') in seconds."""
    if not timeleft or not isinstance(timeleft, str) or timeleft.startswith("-"):
        return 0.0
    try:
        days = 0
        head, _, rest = timeleft.partition(":")
        if "." in head:
            d, head = head.split(".", 1)
            days = int(d)
        m, s = rest.split(":")
        return days * 86400 + int(head) * 3600 + int(m) * 60 + float(s)
    except (ValueError, TypeError):
        return 0.0


def _download_speed(sizeleft, timeleft) -> str:
    """The download client's current rate (size left / time left), e.g. "7.1 MB/s" (#908).
    No extra call: both come from the queue. "" when there's nothing to go on."""
    seconds = _timeleft_seconds(timeleft)
    try:
        left = float(sizeleft or 0)
    except (ValueError, TypeError):
        return ""
    # The last seconds are rounded to whole seconds by the client: 1.5 s read as
    # 1 s shows half again the real rate, so the final moments show none.
    if seconds < 5 or left <= 0:
        return ""
    bps = left / seconds
    # Unit chosen from the rounded figure: 1023.7 KB/s is "1.0 MB/s", not "1024 KB/s".
    if round(bps / 1048576, 1) >= 1024:
        return f"{bps / 1073741824:.1f} GB/s"
    if round(bps / 1048576, 1) >= 10:
        return f"{bps / 1048576:.0f} MB/s"
    if round(bps / 1024) >= 1024:
        return f"{bps / 1048576:.1f} MB/s"
    if round(bps) >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps:.0f} B/s"


def _get_poster(db: Session, tmdb_id: int, media_type: str) -> Optional[str]:
    """Look up poster path from local DB."""
    if not tmdb_id:
        return None
    if media_type == "movie":
        m = db.query(Movie.poster_path).filter(Movie.tmdb_id == tmdb_id).first()
        return m[0] if m else None
    else:
        s = db.query(Series.poster_path).filter(Series.tmdb_id == tmdb_id).first()
        return s[0] if s else None


def _extract_poster(arr_item: dict) -> Optional[str]:
    """Extract poster path from Radarr/Sonarr images array.
    Returns TMDB relative path (e.g. /abc.jpg) or full TVDB URL."""
    for img in arr_item.get("images", []):
        if img.get("coverType") == "poster":
            # Try remoteUrl first (full TMDB URL like https://image.tmdb.org/t/p/original/abc.jpg)
            url = img.get("remoteUrl", "")
            if "/t/p/" in url:
                after = url.split("/t/p/")[1]  # "original/abc.jpg"
                slash_idx = after.find("/")
                if slash_idx >= 0:
                    return after[slash_idx:]  # "/abc.jpg"
            # TVDB CDN URL — return full URL (will be proxied later)
            if url and "thetvdb.com" in url:
                return url
            # Some Sonarr responses only have local proxy URLs — try url field too
            url = img.get("url", "")
            if "/t/p/" in url:
                after = url.split("/t/p/")[1]
                slash_idx = after.find("/")
                if slash_idx >= 0:
                    return after[slash_idx:]
    return None


def _fetch_tmdb_poster(tmdb_id: int, media_type: str, db: Session) -> Optional[str]:
    """Last-resort poster fetch from TMDB API."""
    try:
        from services.tmdb import TMDBService, get_tmdb_token
        bearer = get_tmdb_token(db)
        if not bearer:
            return None
        data_dir = get_setting(db, "data_dir", "/data")
        tmdb = TMDBService(bearer, data_dir)
        if media_type == "series":
            details = tmdb.get_series_details(tmdb_id)
        else:
            details = tmdb.get_movie_details(tmdb_id)
        return details.get("poster_path") if details else None
    except Exception:
        return None


def _build_downloads(db: Session) -> list:
    """Fetch queue from Radarr/Sonarr — always fresh, no cache."""
    radarr_url = get_setting(db, "radarr_url")
    radarr_key = get_setting(db, "radarr_api_key")
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")

    downloads = []
    futures = {}
    stall_state = get_stall_state(db)
    with ThreadPoolExecutor(max_workers=4) as pool:
        # Fire throttled refresh commands (preps data for next poll cycle)
        if radarr_url and radarr_key:
            pool.submit(_trigger_refresh_throttled, "radarr", radarr_url, radarr_key)
            futures["radarr"] = pool.submit(_fetch_radarr_queue, radarr_url, radarr_key)
        if sonarr_url and sonarr_key:
            pool.submit(_trigger_refresh_throttled, "sonarr", sonarr_url, sonarr_key)
            futures["sonarr"] = pool.submit(_fetch_sonarr_queue, sonarr_url, sonarr_key)

        for key, future in futures.items():
            try:
                result = future.result(timeout=6)
                if key == "radarr":
                    for item in result:
                        movie = item.get("movie", {})
                        tmdb_id = movie.get("tmdbId")
                        total = item.get("size", 0) or 0
                        left = item.get("sizeleft", 0) or 0
                        progress = ((total - left) / total * 100) if total > 0 else 0
                        cls = classify_queue_item(item, stall_state)

                        poster = _get_poster(db, tmdb_id, "movie") or _extract_poster(movie) or _fetch_tmdb_poster(tmdb_id, "movie", db)
                        downloads.append({
                            "tmdb_id": tmdb_id,
                            "title": movie.get("title", item.get("title", "")),
                            "year": str(movie.get("year", "")),
                            "poster_path": poster,
                            "media_type": "movie",
                            "source": "radarr",
                            "status": cls["status"],
                            "reason": cls["reason"],
                            "stalled_minutes": cls["stalled_minutes"],
                            "queue_id": item.get("id"),
                            "download_id": item.get("downloadId"),
                            "protocol": item.get("protocol"),
                            "indexer": item.get("indexer"),
                            "progress": round(progress, 1),
                            "size_remaining": _format_size(item.get("sizeleft")),
                            "eta": _format_time(item.get("timeleft", "")),
                            # Only while it's really running: queued items get a time left too (SABnzbd).
                            "speed": _download_speed(item.get("sizeleft"), item.get("timeleft"))
                            if cls["status"] == "downloading" else "",
                            "quality": item.get("quality", {}).get("quality", {}).get("name", ""),
                        })

                elif key == "sonarr":
                    for item in result:
                        series = item.get("series", {})
                        episode = item.get("episode", {})
                        tmdb_id = series.get("tmdbId")
                        total = item.get("size", 0) or 0
                        left = item.get("sizeleft", 0) or 0
                        progress = ((total - left) / total * 100) if total > 0 else 0
                        cls = classify_queue_item(item, stall_state)

                        ep_label = ""
                        if episode:
                            ep_label = f"S{episode.get('seasonNumber', 0):02d}E{episode.get('episodeNumber', 0):02d}"

                        poster = _get_poster(db, tmdb_id, "series") or _extract_poster(series) or _fetch_tmdb_poster(tmdb_id, "series", db)
                        downloads.append({
                            "tmdb_id": tmdb_id,
                            # A show Sonarr knows only by TVDB has tmdb_id 0; this
                            # is what matches it against Searching/Upcoming.
                            "tvdb_id": series.get("tvdbId") or 0,
                            "title": series.get("title", item.get("title", "")),
                            "year": str(series.get("year", "")),
                            "poster_path": poster,
                            "media_type": "series",
                            "source": "sonarr",
                            "status": cls["status"],
                            "reason": cls["reason"],
                            "stalled_minutes": cls["stalled_minutes"],
                            "queue_id": item.get("id"),
                            "download_id": item.get("downloadId"),
                            "protocol": item.get("protocol"),
                            "indexer": item.get("indexer"),
                            "progress": round(progress, 1),
                            "size_remaining": _format_size(item.get("sizeleft")),
                            "eta": _format_time(item.get("timeleft", "")),
                            # Only while it's really running: queued items get a time left too (SABnzbd).
                            "speed": _download_speed(item.get("sizeleft"), item.get("timeleft"))
                            if cls["status"] == "downloading" else "",
                            "quality": item.get("quality", {}).get("quality", {}).get("name", ""),
                            "episode": ep_label,
                        })
            except Exception as e:
                logger.debug(f"Activity fetch {key} failed: {e}")

    _sort_downloads(downloads)
    return downloads


_DOWNLOAD_STATUS_ORDER = {"stuck": 0, "import_blocked": 1, "downloading": 2, "importing": 3, "queued": 4, "paused": 5, "warning": 6}


def _sort_downloads(downloads: list) -> None:
    downloads.sort(key=lambda d: (_DOWNLOAD_STATUS_ORDER.get(d["status"], 9), -d["progress"]))


def _enrich_posters(db: Session, items: list) -> None:
    """Poster from the local DB first, then Radarr/Sonarr's own image."""
    from routers.discover import _rewrite_tvdb_url
    for item in items:
        fallback_poster = item.pop("radarr_poster", None) or item.pop("sonarr_poster", None)
        poster = _get_poster(db, item.get("tmdb_id"), item.get("media_type", "movie")) or fallback_poster
        # Rewrite TVDB CDN URLs to proxy paths
        if poster:
            poster = _rewrite_tvdb_url(poster)
        item["poster_path"] = poster


def _same_title(a: dict, b_tmdb: set, b_tvdb: set) -> bool:
    return bool((a.get("tmdb_id") and a["tmdb_id"] in b_tmdb)
                or (a.get("tvdb_id") and a["tvdb_id"] in b_tvdb))


def _fresh_wanted() -> Optional[dict]:
    if _unreleased_cache["data"] is not None and (time.time() - _unreleased_cache["ts"]) < UNRELEASED_TTL:
        return _unreleased_cache["data"]
    return None


def _get_wanted(db: Session) -> dict:
    """Unreleased and still-searching titles — cached for UNRELEASED_TTL (expensive calls)."""
    cached = _fresh_wanted()
    if cached is not None:
        return cached
    if not _wanted_lock.acquire(timeout=_WANTED_WAIT):
        # Another request's read is slow: answer with what was read last (it
        # stays when a change drops the cache) rather than wait it out.
        return _unreleased_cache.get("last") or {"unreleased": [], "searching": []}
    try:
        cached = _fresh_wanted()  # fetched by the request we waited for
        if cached is not None:
            return cached
        gen = _unreleased_cache.get("gen", 0)
        result = _fetch_wanted(db)
        _unreleased_cache["last"] = result
        # Counted from when the lists were read, not from when the fetch
        # started: a fetch slower than the TTL was stored already expired.
        if _unreleased_cache.get("gen", 0) == gen:
            _unreleased_cache["data"] = result
            _unreleased_cache["ts"] = time.time()
        return result
    finally:
        _wanted_lock.release()


def _wanted_part(app: str, fetch) -> dict:
    """One app's {"unreleased", "searching"}: cached for UNRELEASED_TTL, and
    dropped on its own when that app's searches change (#204)."""
    part = _wanted_parts[app]
    if part["data"] is not None and (time.time() - part["ts"]) < UNRELEASED_TTL:
        data = part["data"]
    else:
        gen = part["gen"]
        data = fetch()
        if part["gen"] == gen:      # not invalidated while it was being read
            part.update(data=data, ts=time.time())
    # Copies: the combined result below is edited (posters, waits, card ids).
    return {k: [dict(x) for x in data[k]] for k in ("unreleased", "searching")}


def _fetch_radarr_part(url: str, key: str) -> dict:
    wanted = _fetch_radarr_wanted(url, key)
    return {"unreleased": wanted["unreleased"], "searching": wanted["searching"]}


def _fetch_sonarr_part(url: str, key: str) -> dict:
    series = _read_once(lambda: _read_sonarr_series(url, key))
    return {"unreleased": _fetch_sonarr_unreleased(url, key, series=series),
            "searching": _fetch_sonarr_searching(url, key, _fetch_sonarr_file_counts(url, key, series=series))}


def _fetch_wanted(db: Session) -> dict:
    unreleased, searching = [], []

    radarr_url = get_setting(db, "radarr_url")
    radarr_key = get_setting(db, "radarr_api_key")
    if radarr_url and radarr_key:
        wanted = _wanted_part("radarr", lambda: _fetch_radarr_part(radarr_url, radarr_key))
        unreleased.extend(wanted["unreleased"])
        searching.extend(wanted["searching"])

    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if sonarr_url and sonarr_key:
        wanted = _wanted_part("sonarr", lambda: _fetch_sonarr_part(sonarr_url, sonarr_key))
        unreleased.extend(wanted["unreleased"])
        searching.extend(wanted["searching"])

    # A series with no files whose next episode is ahead used to be listed as
    # upcoming even when earlier episodes had already aired. If Sonarr is
    # looking for aired ones, "searching" is the true state; never show both.
    s_tmdb = {x["tmdb_id"] for x in searching if x.get("media_type") == "series" and x.get("tmdb_id")}
    s_tvdb = {x["tvdb_id"] for x in searching if x.get("tvdb_id")}
    unreleased = [u for u in unreleased
                  if not (u.get("media_type") == "series" and _same_title(u, s_tmdb, s_tvdb))]

    # Sort all unreleased by release date
    unreleased.sort(key=_release_sort_key)
    # The wait counts from the latest search: an episode re-monitored and
    # searched just now reads "searching · 2m", not the years since it aired.
    # Most recent first, so a title re-searched in Radarr/Sonarr jumps to the
    # top; the rest of the backlog lives in Radarr/Sonarr.
    for x in searching:
        if (x.get("last_searched") or "") > (x.get("waiting_since") or ""):
            x["waiting_since"] = x["last_searched"]
    searching.sort(key=lambda x: x.get("waiting_since") or "", reverse=True)

    # What each series' Searching card counts, for every series in the window
    # (not only the first SEARCHING_LIMIT), by Sonarr series id: two Sonarr
    # shows can share a TMDB number. Also remembered past this cache, so a
    # card someone is looking at still means the same episodes after a
    # rebuild pushed its show out of the one-page window.
    now = time.time()   # when the lists were read (see _get_wanted)
    missing_ids = {}
    for x in searching:
        ids = x.pop("_missing_ids", None)
        sid = x.pop("_sonarr_id", None)
        if x.get("media_type") == "series" and ids is not None and sid:
            missing_ids[sid] = ids
            with _shown_lock:
                _shown_ids[sid] = (now, ids)
    with _shown_lock:
        for sid in [k for k, (at, _) in _shown_ids.items() if now - at > SHOWN_IDS_KEEP]:
            _shown_ids.pop(sid, None)
    result = {"unreleased": unreleased[:UNRELEASED_LIMIT], "searching": searching[:SEARCHING_LIMIT],
              "_missing_ids": missing_ids,
              # Whole lists, un-enriched, for a non-admin's own titles: the
              # library-wide first 20 can hold none of theirs.
              "_unreleased_all": [dict(u) for u in unreleased],
              "_searching_all": [dict(x) for x in searching]}
    _enrich_posters(db, result["unreleased"])
    _enrich_posters(db, result["searching"])
    return result


def _get_unreleased(db: Session) -> list:
    """Get unreleased movies and series — cached for 5 minutes (expensive call)."""
    return _get_wanted(db)["unreleased"]


SHOWN_IDS_KEEP = 24 * 3600
_shown_ids: dict = {}  # Sonarr series id -> (when, episode ids its card last counted)
_shown_lock = threading.Lock()


def _missing_ids_for(db: Session, rec: dict) -> Optional[set]:
    """The episode ids a series' Searching card counts, or None if it has no card.

    Sonarr's wanted/missing is read one page deep, so on a large library a
    show's older missing episodes are not on its card: "S12E03" can stand for
    81 missing episodes. "Stop looking" without a list means "the ones shown".
    """
    sid = rec.get("id")
    try:
        got = (_get_wanted(db).get("_missing_ids") or {}).get(sid)
    except Exception:
        got = None
    if got is None:
        # Not on a card any more (the list was rebuilt since): what its card
        # last counted. Never a card: None (every missing episode).
        with _shown_lock:
            at, remembered = _shown_ids.get(sid, (0, None))
        if remembered is not None and time.time() - at <= SHOWN_IDS_KEEP:
            got = remembered
    return set(got) if got is not None else None


def invalidate_wanted_cache(app: Optional[str] = None) -> None:
    """Drop the wanted lists: one app's ("radarr" / "sonarr") or, by default, both."""
    for name in ((app,) if app in _wanted_parts else tuple(_wanted_parts)):
        part = _wanted_parts[name]
        part.update(data=None, ts=0, gen=part.get("gen", 0) + 1)
    _unreleased_cache["data"] = None
    _unreleased_cache["ts"] = 0
    _unreleased_cache["gen"] = _unreleased_cache.get("gen", 0) + 1


def download_arrived(app: str) -> None:
    """Radarr or Sonarr imported a download: re-read what it still wants. The
    queue only tells when the page was open while the download was in it; else
    a title already in the library stayed "searching" until the lists ran out."""
    invalidate_wanted_cache(app)


def _note_queue(downloads: list) -> None:
    """Re-read the wanted lists when something has left the download queue."""
    global _last_queue_keys
    keys = {(d.get("source"), d.get("queue_id")) for d in downloads if d.get("queue_id") is not None}
    left = _last_queue_keys - keys
    apps = {source for source, _ in left}
    if left:
        # Only the app a download left (#204); an unknown source re-reads both.
        for app in (apps if apps <= set(_wanted_parts) else {None}):
            invalidate_wanted_cache(app)
    _last_queue_keys = keys


def _hours_remaining(date_added) -> int:
    """Compute hours until 24h window expires, calculated in UTC."""
    from datetime import timedelta
    import math
    if not date_added:
        return 24
    expires_at = date_added + timedelta(hours=24)
    remaining = (expires_at - datetime.utcnow()).total_seconds()
    return max(0, math.ceil(remaining / 3600))


def _ready_to_watch(media_type: str, row) -> bool:
    """Only what can be played belongs under "Recently downloaded": Jellyfin
    has it (a jellyfin_item_id), and the webhook is not still getting it ready
    -- it joins the list the moment its "ready to watch" notification is sent
    (services.download_readiness). Until then Activity shows it as importing."""
    from services import download_readiness
    return bool(row.jellyfin_item_id) and not download_readiness.held_back(media_type, row.tmdb_id)


def _getting_ready(downloads: list) -> list:
    """"Importing" cards for titles Radarr/Sonarr have handed over but that are
    not ready to watch yet (services.download_readiness) -- the queue has
    dropped them, so without these they would vanish from Activity for a
    minute or two. A title the queue still lists for the same episode is not
    repeated."""
    from services import download_readiness
    listed = {(d.get("media_type"), d.get("tmdb_id"), d.get("episode") or "") for d in downloads}
    cards, seen = [], set()
    for e in download_readiness.in_flight():
        key = (e["media_type"], e["tmdb_id"], e["episode"])
        if key in listed or key in seen:
            continue
        seen.add(key)
        cards.append({
            "tmdb_id": e["tmdb_id"],
            "title": e["title"],
            "year": "",
            "poster_path": None,
            "media_type": e["media_type"],
            "source": e["source"],
            "status": "importing",
            "reason": "Getting it ready to watch",
            "stalled_minutes": 0,
            "queue_id": None,
            "download_id": None,
            "protocol": None,
            "indexer": None,
            "progress": 100.0,
            "size_remaining": "",
            "eta": "",
            "speed": "",
            "quality": "",
            "episode": e["episode"],
        })
    return cards


def _get_recently_downloaded(db: Session) -> list:
    """Return items downloaded in the last 24 hours, oldest first (expiring soonest).

    By when the download arrived (downloaded_at), not by when the title entered
    the library: a new episode of a show from last week, or a film that was a
    stream first, is a download of today too."""
    from datetime import timedelta
    from sqlalchemy import func, or_
    cutoff = datetime.utcnow() - timedelta(hours=24)

    def downloads(model, app):
        arrived = func.coalesce(model.downloaded_at, model.date_added)
        return db.query(model).filter(or_(model.source == app, model.downloaded_at.isnot(None)),
                                      arrived >= cutoff).order_by(arrived.asc()).all()

    result = []

    for m in downloads(Movie, "radarr"):
        if not _ready_to_watch("movie", m):
            continue
        result.append({
            "tmdb_id": m.tmdb_id,
            "title": m.title,
            "year": m.year or "",
            "poster_path": m.poster_path,
            "media_type": "movie",
            "hours_remaining": _hours_remaining(m.downloaded_at or m.date_added),
            "jellyfin_item_id": m.jellyfin_item_id or "",
        })

    for s in downloads(Series, "sonarr"):
        if not _ready_to_watch("series", s):
            continue
        result.append({
            "tmdb_id": s.tmdb_id,
            "title": s.title,
            "year": s.year or "",
            "poster_path": s.poster_path,
            "media_type": "series",
            "episode": s.last_downloaded_episode or "",
            "hours_remaining": _hours_remaining(s.downloaded_at or s.date_added),
            "jellyfin_item_id": s.jellyfin_item_id or "",
        })

    result.sort(key=lambda x: x["hours_remaining"])
    return result


@router.get("")
def get_activity(request: Request, db: Session = Depends(get_db),
                 user: TentacleUser = Depends(get_user_from_request)):
    """Return current download queue (always fresh) and unreleased (5min cache).
    Admin users see all downloads with requester names. Non-admin users only see their own.

    Requires authentication (dashboard cookie or plugin-forwarded user token) — an
    anonymous caller previously received the full, unfiltered download queue."""
    downloads = _build_downloads(db)
    _note_queue(downloads)
    getting_ready = _getting_ready(downloads)
    if getting_ready:
        for card in getting_ready:
            card["poster_path"] = _get_poster(db, card["tmdb_id"], card["media_type"])
        downloads = downloads + getting_ready
        _sort_downloads(downloads)
    _watch_arr_searches(db)
    wanted = _get_wanted(db)
    # Copies: the lists are shared through the cache and edited per user below.
    unreleased = [dict(u) for u in wanted["unreleased"]]
    searching = [dict(x) for x in wanted["searching"]]
    recently_downloaded = _get_recently_downloaded(db)

    # Build lookup: (media_type, tmdb_id) -> requester display name. TMDB
    # numbers movies and shows separately, so movie 1399 and show 1399 are two
    # different titles; a request is for one of them.
    all_requests = db.query(DownloadRequest, TentacleUser.display_name).join(
        TentacleUser, DownloadRequest.user_id == TentacleUser.id
    ).all()
    # Several people can ask for one title (#959): names in the order they
    # asked, and every requester's id.
    requester_names: dict[tuple, list] = {}
    requester_ids: dict[tuple, set] = {}
    user_requests: set[tuple] = set()
    for dr, display_name in sorted(all_requests, key=lambda r: (r[0].created_at or datetime.min, r[0].id)):
        k = (dr.media_type, dr.tmdb_id)
        requester_names.setdefault(k, []).append(display_name)
        requester_ids.setdefault(k, set()).add(dr.user_id)
        if user and dr.user_id == user.id:
            user_requests.add(k)
    requester_map = {k: ", ".join(v) for k, v in requester_names.items()}

    def not_others(key: tuple) -> bool:
        # The admin's own, or nobody in Tentacle asked (added in Radarr/Sonarr).
        ids = requester_ids.get(key)
        return not ids or (user is not None and user.id in ids)

    def req_key(item: dict) -> tuple:
        return ("series" if item.get("media_type") == "series" else "movie", item.get("tmdb_id"))

    # Remove items from unreleased that are already showing in downloads (prevents duplicates)
    # Keyed by media type too: movie N downloading is not show N.
    downloading_keys = {req_key(d) for d in downloads if d.get("tmdb_id")}
    downloading_tvdb_ids = {d.get("tvdb_id") for d in downloads
                            if d.get("tvdb_id") and d.get("media_type") == "series"}

    def _is_downloading(item: dict) -> bool:
        return bool((item.get("tmdb_id") and req_key(item) in downloading_keys)
                    or (item.get("media_type") == "series" and item.get("tvdb_id")
                        and item["tvdb_id"] in downloading_tvdb_ids))

    unreleased = [u for u in unreleased if not _is_downloading(u)]
    if "_unreleased_all" in wanted:
        # Upcoming is the first UNRELEASED_LIMIT by date that this viewer may
        # see, plus every later one someone they see asked for in Tentacle:
        # the cap never hides a request (#958). Picked from the whole list,
        # so other people's titles can't push theirs out.
        from models.database import sees_others_downloads as _sees_others
        if user and user.is_admin and _sees_others(user):
            visible, asked = (lambda u: True), set(requester_ids)
        elif user and user.is_admin:
            visible = lambda u: not_others(req_key(u))  # noqa: E731
            asked = user_requests
        else:
            visible = lambda u: req_key(u) in user_requests  # noqa: E731
            asked = user_requests
        pool = [u for u in wanted["_unreleased_all"] if visible(u) and not _is_downloading(u)]
        unreleased = [dict(u) for k, u in enumerate(pool) if k < UNRELEASED_LIMIT or req_key(u) in asked]
        # Posters: reuse the cached first page's, look up only the rest.
        posters = {(u.get("media_type"), u.get("tmdb_id"), u.get("tvdb_id")): u.get("poster_path")
                   for u in wanted["unreleased"]}
        missing = []
        for u in unreleased:
            key = (u.get("media_type"), u.get("tmdb_id"), u.get("tvdb_id"))
            if key in posters:
                u.pop("radarr_poster", None); u.pop("sonarr_poster", None)
                u["poster_path"] = posters[key]
            else:
                missing.append(u)
        _enrich_posters(db, missing)

    # Same for searching: the moment a grab lands in the queue it is a download.
    # For a show, that episode is: the rest of its card is still being looked
    # for. Dropping the whole card at the first grab hid the other 104
    # episodes of a 105-episode pick until each one was grabbed.
    busy_episodes: dict = {}
    for d in downloads:
        if d.get("media_type") == "series":
            for key in (("tmdb", d.get("tmdb_id")), ("tvdb", d.get("tvdb_id"))):
                if key[1]:
                    busy_episodes.setdefault(key, set()).add(d.get("episode") or "")

    def _still_searching(item: dict) -> Optional[dict]:
        """The card without what is downloading, or None if that is all of it."""
        if not _is_downloading(item):
            return item
        labels = item.get("_labels")
        busy = busy_episodes.get(("tmdb", item.get("tmdb_id")), set()) \
            | busy_episodes.get(("tvdb", item.get("tvdb_id")), set())
        if item.get("media_type") != "series" or labels is None or "" in busy:
            return None     # a movie, or a download of no known episode: the whole title
        left = [label for label in labels if label not in busy]
        if not left:
            return None
        item.update(episode=left[0] if len(left) == 1 else f"{left[0]} +{len(left) - 1}",
                    missing_episodes=len(left), missing_labels=left[:50], _labels=left)
        return item

    # A movie Tentacle already holds a Radarr file for is found, whatever the
    # cached list says.
    searching_movie_ids = [x["tmdb_id"] for x in searching
                           if x.get("media_type") == "movie" and x.get("tmdb_id")]
    have_movie_file = {tid for (tid,) in db.query(Movie.tmdb_id).filter(
        Movie.source == "radarr", Movie.tmdb_id.in_(searching_movie_ids)).all()} if searching_movie_ids else set()
    searching = [x for x in map(_still_searching, searching)
                 if x is not None
                 and not (x.get("media_type") == "movie" and x.get("tmdb_id") in have_movie_file)]

    is_admin = user and user.is_admin
    from models.database import sees_others_downloads

    if is_admin and not sees_others_downloads(user):
        # An admin who turned other people's downloads off: their own, and
        # what nobody in Tentacle asked for (added in Radarr/Sonarr directly).
        def theirs(item: dict) -> bool:
            return not_others(req_key(item))
        downloads = [d for d in downloads if theirs(d)]
        unreleased = [u for u in unreleased if theirs(u)]
        searching = [x for x in searching if theirs(x)]
        recently_downloaded = [r for r in recently_downloaded if theirs(r)]

    if not is_admin and user:
        # Non-admin: only show items they requested — picked from the whole
        # lists, then capped, so an admin's backlog can't push them out.
        downloads = [d for d in downloads if req_key(d) in user_requests]
        if "_searching_all" in wanted:
            searching = [s for s in (_still_searching(dict(x)) for x in wanted["_searching_all"]
                                     if req_key(x) in user_requests) if s is not None]
            mine = [x["tmdb_id"] for x in searching if x.get("media_type") == "movie" and x.get("tmdb_id")]
            have = {tid for (tid,) in db.query(Movie.tmdb_id).filter(
                Movie.source == "radarr", Movie.tmdb_id.in_(mine)).all()} if mine else set()
            searching = [x for x in searching
                         if not (x.get("media_type") == "movie" and x.get("tmdb_id") in have)][:SEARCHING_LIMIT]
            _enrich_posters(db, searching)
        unreleased = [u for u in unreleased if req_key(u) in user_requests]
        searching = [x for x in searching if req_key(x) in user_requests]
        recently_downloaded = [r for r in recently_downloaded if req_key(r) in user_requests]

    for x in searching:
        x.pop("_labels", None)      # server-side only (_still_searching)

    if is_admin:
        # Admin: attach requester name to each item, and "for": whose it is
        # when it's someone else's ("for Sam"; absent on their own).
        for item in (*downloads, *unreleased, *searching, *recently_downloaded):
            item["requested_by"] = requester_map.get(req_key(item))
            if not not_others(req_key(item)):
                item["for"] = requester_map.get(req_key(item))

    # Why each title is still searching (the last release check, if any) and
    # the week ahead. What in Radarr/Sonarr is stopping downloads (indexers,
    # download client, disk) is the admins' and is on Health only
    # (/api/health/arr-problems): Activity is everyone's page (Lucas, 31 Oct:
    # "users dont know or care"). "problems" stays, always empty, for the TV
    # app and the plugin's Discover, which draw a banner when it isn't.
    from services import arr_insight
    # "Not found yet" (#907): searched for days and nobody has uploaded it.
    # Flagged inside Searching, so clients from before it still list it there.
    kept = arr_insight.history(db, searching)
    for x in searching:
        mt, tm, tv = x.get("media_type"), x.get("tmdb_id") or 0, x.get("tvdb_id") or 0
        row = kept.get(arr_insight.title_key(mt, tm, tv))
        x["check"] = arr_insight.cached_line(mt, tm, tv) or arr_insight.history_line(row)
        nf = arr_insight.not_found(row)
        if nf:
            x["not_found"] = nf
    problems = []
    try:
        unreleased_series = {u.get("tmdb_id") for u in unreleased if u.get("media_type") == "series"}
        sees_all = sees_others_downloads(user)
        coming_up = [dict(c) for c in arr_insight.coming_up(db)
                     if c.get("tmdb_id") not in unreleased_series
                     and ((is_admin and (sees_all or not_others(req_key(c))))
                          or req_key(c) in user_requests)]
        if is_admin:
            for c in coming_up:
                if not not_others(req_key(c)):
                    c["for"] = requester_map.get(req_key(c))
        _enrich_posters(db, coming_up)
    except Exception as e:
        logger.debug(f"Activity: calendar failed: {e}")
        coming_up = []

    if downloads:
        logger.info(f"Activity: {len(downloads)} download(s) in queue")
    # ▶ Play / Open in Jellyfin on what is ready to watch (services/watch_links.py)
    from services import watch_links
    recently_downloaded = watch_links.linker(db, request, user).attach(recently_downloaded)
    # The viewer's own requests waiting for a yes or declined lately (the
    # apps' "Your requests"; Tentacle web reads /api/requests/mine).
    from services import approvals
    try:
        my_requests = approvals.for_activity(db, user)
        approver = approvals.approver_name(db) if my_requests else ""
    except Exception as e:
        logger.warning(f"Activity: requests failed: {e}")
        my_requests, approver = [], ""
    # for_names: items carry "for" (whose it is) only when it's someone else's;
    # clients from before it show requested_by instead.
    return {"downloads": downloads, "searching": searching, "unreleased": unreleased,
            "recently_downloaded": recently_downloaded, "problems": problems, "coming_up": coming_up,
            "for_names": True, "requests": my_requests, "request_approver": approver}


# ── Actions on requested titles: search again / remove ────────────────────
# For a title Radarr/Sonarr is monitoring but has not found (the "Searching"
# list, or a Discover detail marked requested). Before, the only way to give up
# on one was to find it in Radarr/Sonarr and delete it there by hand.

class ArrTitle(BaseModel):
    media_type: str
    tmdb_id: int = 0
    tvdb_id: int = 0
    # Remove only: a series with episodes on disk is deleted whole only when
    # the caller says so explicitly (older clients never do).
    delete_downloaded: bool = False
    # Stop-missing only: limit to these episodes, as "S01E02" labels (the
    # Searching row's missing_labels). Default: every missing episode.
    episodes: Optional[List[str]] = None
    # Stop-missing only: sent with the card's labels when every one is ticked
    # -- how many episodes the card counted (missing_labels is capped at 50).
    episode_count: Optional[int] = None
    # Check only: search again even if a recent check exists.
    fresh: bool = False
    # Grab only: the release, from a check's list.
    guid: Optional[str] = None
    indexer_id: Optional[int] = None


def _can_manage(db: Session, user: TentacleUser, title: ArrTitle) -> bool:
    """Admins, or the user who asked for it — the same rule as deleting a download."""
    if user.is_admin:
        return True
    if not title.tmdb_id:
        return False
    return db.query(DownloadRequest).filter(
        DownloadRequest.tmdb_id == title.tmdb_id,
        DownloadRequest.media_type == title.media_type,
        DownloadRequest.user_id == user.id,
    ).first() is not None


def _find_arr_record(db: Session, title: ArrTitle, strict: bool = False):
    """(service, record) for this title in Radarr/Sonarr, or raise 404/503.

    strict (every non-admin caller): the record must be the one the user's
    request is about. _can_manage checks the request by tmdb_id only, so the
    fallback to a caller-supplied tvdb_id could land on any other show in
    Sonarr -- which search, stop-missing and remove would then act on, files
    included. Under strict the fallback is only taken when the request itself
    is keyed by that TVDB id (a TVDB-only add records tmdb_id = -tvdb_id).
    """
    if title.media_type == "movie":
        url, key = get_setting(db, "radarr_url"), get_setting(db, "radarr_api_key")
        if not (url and key):
            raise HTTPException(503, "Radarr is not configured")
        from services.radarr import RadarrService
        svc = RadarrService(url, key)
        rec = svc.get_movie_by_tmdb(title.tmdb_id) if title.tmdb_id else None
        if not rec:
            raise HTTPException(404, "This movie is not in Radarr")
        return svc, rec
    if title.media_type == "series":
        url, key = get_setting(db, "sonarr_url"), get_setting(db, "sonarr_api_key")
        if not (url and key):
            raise HTTPException(503, "Sonarr is not configured")
        from services.sonarr import SonarrService
        svc = SonarrService(url, key)
        series = svc.get_all_series()
        rec = next((x for x in series if title.tmdb_id and x.get("tmdbId") == title.tmdb_id), None)
        if rec is None and (not strict or (title.tvdb_id and title.tmdb_id == -title.tvdb_id)):
            rec = next((x for x in series if title.tvdb_id and x.get("tvdbId") == title.tvdb_id), None)
        if not rec:
            raise HTTPException(404, "This series is not in Sonarr")
        return svc, rec
    raise HTTPException(400, "media_type must be movie or series")


def _after_arr_change(title: Optional["ArrTitle"] = None) -> None:
    invalidate_wanted_cache()
    if title is not None:
        from services import arr_insight
        arr_insight.forget(title.media_type, title.tmdb_id, title.tvdb_id)
    try:
        from routers.discover import bust_arr_ids_cache
        bust_arr_ids_cache()
    except Exception:
        pass
    # Open Activity screens: a title removed, a search stopped or a release
    # picked. Every tab (its requester's request row may be gone already);
    # the Jellyfin clients of its requester, if any is left, and the admins.
    from services import live_updates
    live_updates.publish("activity", everyone=True)
    owners = live_updates.owners_of([{"media_type": title.media_type, "tmdb_id": title.tmdb_id}]) \
        if title is not None and live_updates.active() else ()
    live_updates.tell_clients("activity", user_ids=owners, admins=True)


def _ep_label(ep: dict) -> str:
    return f"S{ep.get('seasonNumber') or 0:02d}E{ep.get('episodeNumber') or 0:02d}"


def _missing_aired(episodes: list) -> list:
    """The episodes Sonarr is actually looking for: monitored, aired, no file."""
    now = datetime.utcnow()
    out = []
    for ep in episodes:
        aired = _parse_dt(ep.get("airDateUtc"))
        if ep.get("monitored") and not ep.get("hasFile") and aired and aired <= now:
            out.append(ep)
    return out


def ask_arr_search(db: Session, title: "ArrTitle", strict: bool = False,
                   episode_ids: Optional[list] = None) -> tuple:
    """Ask Radarr/Sonarr to search for a title now: (accepted, name, what).
    episode_ids: a show's episodes to search for (default: every missing one)."""
    svc, rec = _find_arr_record(db, title, strict=strict)
    name = rec.get("title", "")
    if title.media_type == "movie":
        return svc.search_movie(rec["id"]), name, "movie"
    if episode_ids:
        return svc.search_episodes(episode_ids), name, f"{len(episode_ids)} episode{'s' if len(episode_ids) != 1 else ''}"
    missing = [ep["id"] for ep in _missing_aired(svc.get_episodes(rec["id"]))]
    if missing:
        return svc.search_episodes(missing), name, f"{len(missing)} missing episode{'s' if len(missing) != 1 else ''}"
    return svc.search_series(rec["id"]), name, "series"


@router.post("/arr/search")
def search_again(title: ArrTitle, db: Session = Depends(get_db),
                 user: TentacleUser = Depends(get_user_from_request)):
    """Ask Radarr/Sonarr to search for this title again, now."""
    if not _can_manage(db, user, title):
        raise HTTPException(403, "You can only manage titles you requested")
    ok, name, what = ask_arr_search(db, title, strict=not user.is_admin)
    if not ok:
        raise HTTPException(502, f"{'Radarr' if title.media_type == 'movie' else 'Sonarr'} did not accept the search")
    from services import arr_insight
    arr_insight.forget(title.media_type, title.tmdb_id, title.tvdb_id)  # its last check is stale now
    logger.info(f"Activity: search again for '{name}' ({what}) by {user.display_name}")
    return {"ok": True, "title": name,
            "message": f"Searching again for {what if title.media_type == 'series' else name}"}


@router.post("/arr/check")
def check_releases(title: ArrTitle, db: Session = Depends(get_db),
                   user: TentacleUser = Depends(get_user_from_request)):
    """Why hasn't this downloaded? Runs Radarr/Sonarr's interactive search (every
    indexer, so it can take a minute) and sums up the releases it found.
    A recent check is reused unless `fresh`."""
    if not _can_manage(db, user, title):
        raise HTTPException(403, "You can only check titles you requested")
    from services import arr_insight
    try:
        # The list is for picking from, and Radarr/Sonarr only keep a search's
        # releases for about half an hour: reuse a check only while its
        # releases can still be downloaded. (The Searching card's short line
        # keeps using the last check for longer.)
        return arr_insight.check(db, title.media_type, title.tmdb_id, title.tvdb_id,
                                 max_age=0 if title.fresh else arr_insight.GRAB_FRESH, strict=not user.is_admin)
    except arr_insight.InsightError as e:
        raise HTTPException(e.status, str(e))


@router.post("/arr/grab")
def grab_release(title: ArrTitle, db: Session = Depends(get_db),
                 user: TentacleUser = Depends(get_user_from_request)):
    """Download one release from a check — including one the profile rejected."""
    if not _can_manage(db, user, title):
        raise HTTPException(403, "You can only manage titles you requested")
    refusal = acts_for_everyone_refusal(db, user, title.tmdb_id, title.media_type) if title.tmdb_id else None
    if refusal:
        raise HTTPException(409, refusal)
    if not title.guid or title.indexer_id is None:
        raise HTTPException(400, "Which release? (guid and indexer_id)")
    from services import arr_insight
    try:
        result = arr_insight.grab(db, title.media_type, title.tmdb_id, title.tvdb_id, title.guid, title.indexer_id,
                                  strict=not user.is_admin)
    except arr_insight.InsightError as e:
        raise HTTPException(e.status, str(e))
    invalidate_wanted_cache()
    logger.info(f"Activity: {user.display_name} picked a release for {title.media_type} "
                f"tmdb:{title.tmdb_id} tvdb:{title.tvdb_id}")
    return result


@router.post("/arr/stop-missing")
def stop_missing(title: ArrTitle, db: Session = Depends(get_db),
                 user: TentacleUser = Depends(get_user_from_request)):
    """Stop Sonarr looking for a show's missing episodes; keep everything else.

    Unmonitors only the aired, monitored episodes without a file (or the
    given subset of them). Downloaded episodes, the Jellyfin entry and
    playlists are untouched, and so is Following: new episodes are still
    grabbed as they air. Undo from Manage Episodes.
    """
    if title.media_type != "series":
        raise HTTPException(400, "Only shows have episodes to stop looking for")
    if not _can_manage(db, user, title):
        raise HTTPException(403, "You can only manage titles you requested")
    refusal = acts_for_everyone_refusal(db, user, title.tmdb_id, title.media_type) if title.tmdb_id else None
    if refusal:
        raise HTTPException(409, refusal)
    svc, rec = _find_arr_record(db, title, strict=not user.is_admin)
    name = rec.get("title", "")
    missing = _missing_aired(svc.get_episodes(rec["id"]))
    labels = {e.strip().upper() for e in title.episodes} if title.episodes is not None else None
    if labels is not None and title.episode_count is None:
        missing = [ep for ep in missing if _ep_label(ep) in labels]  # the ones chosen
    else:
        # "All" = exactly the episodes the card counted -- never every missing
        # episode: Sonarr's wanted list is read one page deep, so a card saying
        # "S12E03" can stand for 81 missing episodes it never showed.
        shown = _missing_ids_for(db, rec)
        if shown is not None:
            missing = [ep for ep in missing if ep.get("id") in shown]
        elif labels is not None and len(labels) >= (title.episode_count or 0):
            missing = [ep for ep in missing if _ep_label(ep) in labels]  # the card's full list
        elif missing:
            raise HTTPException(409, "Activity has changed since this was shown. Refresh Activity and try again.")
    if not missing:
        _after_arr_change(title)
        return {"ok": True, "title": name, "stopped": 0,
                "message": (f"Sonarr isn't looking for those episodes of {name} any more" if title.episodes is not None
                            else f"Sonarr isn't looking for any episodes of {name}")}
    if not svc.set_episode_monitoring([ep["id"] for ep in missing], False):
        raise HTTPException(502, "Sonarr did not accept the change")
    labels = [_ep_label(ep) for ep in missing]
    from models.database import log_deletion
    log_deletion(db, kind="arr-unmonitor", name=name, media_type="series", reason="manual",
                 user_name=user.display_name,
                 detail=f"Stopped looking for {len(labels)} missing episode(s): {', '.join(labels[:20])}")
    _after_arr_change(title)
    logger.info(f"Activity: stopped looking for {len(labels)} missing episode(s) of '{name}' by {user.display_name}")
    n = len(labels)
    return {"ok": True, "title": name, "stopped": n, "episodes": labels,
            "message": f"Stopped looking for {labels[0] if n == 1 else f'{n} episodes'} of {name}"}


def _series_files_on_disk(db: Session, title: ArrTitle, row, strict: bool = False) -> int:
    """Downloaded episodes a whole-show delete would destroy. VOD folders are
    never deleted (their files are kept), so they don't count."""
    try:
        svc, rec = _find_arr_record(db, title, strict=strict)
    except HTTPException:
        return 0
    path = (rec.get("path") or "").lower()
    if "/vod/" in path or (row is not None and getattr(row, "sonarr_path", None)
                           and getattr(row, "source", None) not in ("sonarr",)):
        return 0
    stats = rec.get("statistics")
    if isinstance(stats, dict) and "episodeFileCount" in stats:
        return int(stats.get("episodeFileCount") or 0)
    # No statistics: Tentacle only keeps a Sonarr-sourced row for a show with files.
    return 1 if row is not None and getattr(row, "source", None) == "sonarr" else 0


def _has_vod_folder(media_type: str, arr_path: Optional[str]) -> bool:
    """Does Tentacle's VOD tree hold a folder of this name with .strm files in
    it? Radarr/Sonarr see the folder under their own mount, so the path can't
    be compared, but in a merged setup the folder name is the same. Catches a
    VOD title Tentacle has no row for under this id (a show Sonarr knows only
    by its TVDB number). The roots are fixed (services.sync); names are tried
    as given and in both Unicode normal forms (Sonarr on macOS/APFS reports
    NFD, Tentacle writes NFC)."""
    import unicodedata
    from pathlib import Path
    from services import sync
    name = (arr_path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not name:
        return False
    root = Path(sync.VOD_MOVIES_ROOT if media_type == "movie" else sync.VOD_SERIES_ROOT)
    try:
        for n in dict.fromkeys((name, unicodedata.normalize("NFC", name), unicodedata.normalize("NFD", name))):
            folder = root / n
            if folder.is_dir() and next(folder.rglob("*.strm"), None) is not None:
                return True
        return False
    except OSError:
        return True  # can't tell: keep the files


@router.post("/arr/remove")
def remove_from_arr(title: ArrTitle, request: Request, db: Session = Depends(get_db),
                    user: TentacleUser = Depends(get_user_from_request)):
    """Remove a requested title from Radarr/Sonarr, folder included.

    - Nothing downloaded yet: deleted from Radarr/Sonarr with its folder.
    - Some of it downloaded (a series with episodes on disk): the full delete
      used for downloads — Radarr/Sonarr, Jellyfin, Tentacle, playlists.
    - A series whose folder is VOD content (a hybrid VOD + download series, or
      any folder under the VOD tree): removed from Sonarr, files KEPT — deleting
      it would delete the .strm files too.
    """
    from models.database import log_deletion
    if not _can_manage(db, user, title):
        raise HTTPException(403, "You can only remove titles you requested")

    model = Movie if title.media_type == "movie" else Series
    row = db.query(model).filter(model.tmdb_id == title.tmdb_id).first() if title.tmdb_id else None
    others = drop_own_interest(db, user, title.tmdb_id, title.media_type) if title.tmdb_id else None
    if others is not None:
        # Someone else asked for it too (#959): only this person's request
        # goes; Radarr/Sonarr keep looking for the others.
        name = (getattr(row, "title", None) or "This title") if row is not None else "This title"
        _after_arr_change(title)
        from services import live_updates
        live_updates.tell_clients("activity", user_ids=[user.id])   # their own other screens
        who = names_text(others)
        logger.info(f"Activity: {user.display_name} dropped their request for '{name}'; kept for {who}")
        return {"ok": True, "title": name, "files_deleted": False, "kept_for_others": True,
                "message": f"{name} is off your list. It stays for {who}, who asked for it too"}
    if title.media_type == "series" and not title.delete_downloaded:
        on_disk = _series_files_on_disk(db, title, row, strict=not user.is_admin)
        if on_disk:
            raise HTTPException(409, f"{on_disk} episode{'s are' if on_disk != 1 else ' is'} already downloaded. "
                                     "Stop looking for the missing episodes instead, or confirm deleting the whole show.")
    if row is not None and getattr(row, "source", None) in ("radarr", "sonarr"):
        from routers.library import delete_download
        result = delete_download(title.tmdb_id, title.media_type, request, db=db)
        _after_arr_change(title)
        return {"ok": True, "title": result.get("title"), "files_deleted": True,
                "message": f"Removed {result.get('title')} and its downloaded files"}

    svc, rec = _find_arr_record(db, title, strict=not user.is_admin)
    name = rec.get("title", "")
    path = (rec.get("path") or "").lower()
    hybrid = title.media_type == "series" and row is not None and bool(getattr(row, "sonarr_path", None))
    # A title Tentacle also serves from VOD (the documented way to get a proper
    # download of a VOD title is to add it to Radarr/Sonarr): in the merged
    # setup the docs describe, Radarr/Sonarr's folder IS the VOD folder, and
    # deleteFiles removes the whole folder — .strm and .nfo included — even
    # though nothing was downloaded. Nothing is on disk for a searching title
    # anyway, so keep the folder.
    vod_copy = row is not None and (getattr(row, "source", None) or "").startswith("provider_")
    keep_files = hybrid or vod_copy or "/vod/" in path or _has_vod_folder(title.media_type, rec.get("path"))
    if title.media_type == "movie":
        ok = svc.delete_movie_by_id(rec["id"], delete_files=not keep_files)
    else:
        ok = svc.delete_series_by_id(rec["id"], delete_files=not keep_files)
    if not ok:
        raise HTTPException(502, f"{'Radarr' if title.media_type == 'movie' else 'Sonarr'} refused the delete")

    if hybrid:
        row.sonarr_path = None
        row.sonarr_monitored = False
    if title.tmdb_id:
        db.query(DownloadRequest).filter(
            DownloadRequest.tmdb_id == title.tmdb_id,
            DownloadRequest.media_type == title.media_type,
        ).delete()
    db.commit()
    from services import arr_insight
    arr_insight.drop_history(db, title.media_type, title.tmdb_id, title.tvdb_id)
    arr = "Radarr" if title.media_type == "movie" else "Sonarr"
    log_deletion(db, kind="arr-remove", name=name, media_type=title.media_type, reason="manual",
                 user_name=user.display_name,
                 detail=f"Removed from {arr} while searching; files {'kept (VOD)' if keep_files else 'deleted'}")
    _after_arr_change(title)
    logger.info(f"Activity: removed '{name}' from {arr} (deleteFiles={not keep_files}) by {user.display_name}")
    return {"ok": True, "title": name, "files_deleted": not keep_files,
            "message": f"Removed {name} from {arr}" + (
                (" (files kept: Tentacle's VOD library has a folder of this name, so "
                 + ("any downloaded episodes are" if title.media_type == "series" else "a downloaded file, if any, is")
                 + f" still on disk; delete it in {arr} if you meant to)")
                if keep_files and title.delete_downloaded else " (VOD files kept)" if keep_files else "")}
