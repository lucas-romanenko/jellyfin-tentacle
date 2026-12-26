"""
Tentacle - SmartLists Router
Manage per-user Jellyfin SmartList config files.
"""

import os
import json
import logging
import re
import time
import threading
from pathlib import Path
from typing import List, Optional
from fastapi import APIRouter, Depends, Request, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from sqlalchemy import func
from models.database import (
    get_db, get_setting, get_recently_added_days, Movie, Series, Provider,
    ListSubscription, ListItem, AutoPlaylistToggle, TentacleUser, DownloadRequest,
)
from routers.auth import get_user_from_request, require_admin
from services.smartlists import (
    get_desired_smartlists, sync_smartlists, _scan_existing,
    write_home_config, _notify_jellyfin_plugin, refresh_smartlist_playlists,
    _get_smartlists_with_playlist_ids, update_playlist_sort, SORT_BY_DISPLAY,
    _user_smartlists_path, get_playlist_version, bump_playlist_version,
    get_home_version,
    sync_single_custom_playlist, toggle_auto_playlist_fast,
    home_config_lock, write_home_json,
)
from services import default_home
from services.home_rows import SECTION_MAP, TENTACLE_SECTIONS, merges_next_up, shape_of

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/smartlists", tags=["smartlists"])

HOME_CONFIG_DIR = "/data/home-configs"

# The rows a home can have besides playlists: Tentacle's own Continue Watching,
# On Now and Recordings (services/home_rows.py). Jellyfin's home sections are
# no longer offered or drawn (Lucas, 2026-10-26).
BUILTIN_SECTIONS = TENTACLE_SECTIONS
# Jellyfin's own home section ids, for recognising a home that is still the
# starter Tentacle used to give everyone (services/default_home.is_untouched_seed)
JELLYFIN_SECTION_IDS = {"resumevideo", "nextup", "onnow", "latestmedia", "activerecordings", "resumeaudio",
                        "smalllibrarytiles", "smalllibrarytiles_small", "resumebook", "livetv"}
BUILTIN_MAP = {s["section_id"]: s for s in BUILTIN_SECTIONS}

# Jellyfin homesection values → Tentacle builtin section ids (identity if absent)
JELLYFIN_SECTION_TO_BUILTIN = {
    "resume": "resumevideo",
    "librarybuttons": "smalllibrarytiles_small",
}


@router.get("/version")
def playlist_version():
    """Return the current playlist version counter. Polled by the Jellyfin plugin
    JS to detect playlist changes and live-update home screen rows."""
    return {"version": get_playlist_version()}


def _home_config_path(user: TentacleUser) -> Path:
    """Return per-user home config file path."""
    d = Path(HOME_CONFIG_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{user.jellyfin_user_id}.json"


def _read_home_json(user: TentacleUser) -> dict:
    """Read per-user home config from disk.

    Returns an empty dict ONLY when the file is genuinely missing. If the file
    exists but is corrupt/unparseable, the bad file is backed up and an error
    is raised — we must never treat a parse error as "no config", because the
    caller would then overwrite (and wipe) the user's real rows.
    """
    p = _home_config_path(user)
    if not p.exists():
        # Fall back to legacy global file only for admin (migration from pre-multi-user)
        if user.is_admin:
            legacy = Path("/data/tentacle-home.json")
            if legacy.exists():
                try:
                    return json.loads(legacy.read_text(encoding="utf-8"))
                except Exception:
                    pass
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        # Corrupt file — back it up and refuse to proceed rather than silently
        # treating it as empty (which would wipe the user's rows on next write).
        backup = p.with_name(f"{p.name}.corrupt.{int(time.time())}")
        try:
            os.replace(p, backup)
            logger.error(f"Corrupt home config for {user.display_name}, backed up to {backup}: {e}")
        except Exception as move_err:
            logger.error(f"Corrupt home config for {user.display_name} and backup failed: {move_err}")
        raise HTTPException(
            status_code=500,
            detail="Home config file was corrupt and has been backed up. Please retry.",
        )


def _write_home_json(user: TentacleUser, config: dict):
    """Write per-user home config to disk atomically (temp file + os.replace),
    keeping a backup of the config it replaces — these are hand-made layouts and
    a removed row is otherwise gone for good."""
    p = _home_config_path(user)
    write_home_json(p, config)


class _Home:
    """The home a Home Screen edit is for: the caller's own, or (admins, with
    ?scope=default) the default home for everyone without their own.

    Changing your own rows, spotlight or their settings makes your home your
    own (it stops following the default). A change to the default is saved
    once and then written into every follower's home in the background."""

    def __init__(self, db: Session, user: TentacleUser, is_default: bool):
        self.db, self.user, self.is_default = db, user, is_default

    def read(self) -> dict:
        if self.is_default:
            return json.loads(json.dumps(default_home.get_default(self.db)))
        return _read_home_json(self.user)

    def write(self, config: dict) -> None:
        if self.is_default:
            default_home.save_default(self.db, config)
            default_home.apply_to_followers_soon("the default home changed")
        else:
            config.pop(default_home.FOLLOWS, None)
            _write_home_json(self.user, config)

    def notify(self) -> dict:
        if self.is_default:
            return {"notified": True}   # each follower is told once it's written
        return _notify_jellyfin_plugin(self.db, self.user)

    def playlists(self) -> list:
        """Playlists rows can show: the caller's own, or for the default the
        ready-made ones everyone can have (ids are their keys)."""
        if self.is_default:
            return [{"playlist_id": e["key"], "name": e["name"], "is_youtube": e["category"] == "youtube",
                     "item_count": e["item_count"]}
                    for e in default_home.shareable_playlists(self.db)]
        return _get_smartlists_with_playlist_ids(self.db, user_id=self.user.id)


def _home_for(db: Session, user: TentacleUser, scope: Optional[str]) -> _Home:
    """`scope` is the request's ?scope= ("default" for the default home)."""
    if scope == "default":
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="Only an admin can change the default home")
        return _Home(db, user, True)
    return _Home(db, user, False)


@router.get("")
def list_smartlists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """List all desired SmartLists for the current user with on-disk status."""
    desired = get_desired_smartlists(db, user_id=user.id)
    try:
        smartlists_path = _user_smartlists_path(db, user.id)
    except ValueError:
        smartlists_path = Path(get_setting(db, "smartlists_path", "/data/smartlists"))
    existing = _scan_existing(smartlists_path)
    path_accessible = smartlists_path.exists() and smartlists_path.is_dir()

    result = []
    for sl in desired:
        entry = {
            "name": sl["name"],
            "tag": sl["tag"],
            "media_type": sl["media_type"],
            "enabled": sl["enabled"],
            "source": sl.get("source", ""),
            "exists_on_disk": sl["name"] in existing,
            "sort_by": "releasedate",
            "sort_order": "Descending",
        }
        # Read actual sort from disk config if it exists
        if sl["name"] in existing:
            _, config_data = existing[sl["name"]]
            sort_opts = (config_data.get("Order", {}).get("SortOptions") or [{}])
            if sort_opts:
                entry["sort_by"] = SORT_BY_DISPLAY.get(sort_opts[0].get("SortBy", "ReleaseDate"), "releasedate")
                entry["sort_order"] = sort_opts[0].get("SortOrder", "Descending")
        result.append(entry)

    result.sort(key=lambda x: x["name"].lower())

    return {
        "smartlists": result,
        "path": str(smartlists_path),
        "path_accessible": path_accessible,
    }


class PlaylistSortRequest(BaseModel):
    name: str
    sort_by: str
    sort_order: str


@router.post("/sort")
def set_playlist_sort(req: PlaylistSortRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Update sort order for a per-user playlist and re-populate in Jellyfin."""
    return update_playlist_sort(req.name, req.sort_by, req.sort_order, db, user_id=user.id)


class SyncOneRequest(BaseModel):
    name: str = ""
    conditions: List[dict] = []
    apply_to: str = "both"
    output_tag: Optional[str] = None


@router.post("/sync-one")
def sync_one(body: SyncOneRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Fast sync a single custom playlist — used by create/edit to avoid rebuilding all configs."""
    name = body.name
    conditions = body.conditions
    apply_to = body.apply_to
    output_tag = body.output_tag if "output_tag" in body.model_fields_set else name
    if not name or not conditions:
        return {"error": "name and conditions required"}
    result = sync_single_custom_playlist(db, user.id, name, conditions, apply_to, output_tag)
    if result.get("busy"):
        raise HTTPException(503, result["error"])
    return result


# ── Full resync: run in the background so the request returns immediately ──
# A full resync rebuilds every playlist in Jellyfin, which can take minutes on
# large libraries. Running it inline blew past the reverse-proxy gateway timeout
# (Cloudflare tunnel / Nginx) even though the work succeeded. We run it in a
# daemon thread with its own DB session and expose progress via /sync-status.
_resync_lock = threading.Lock()
# Per user: a resync rebuilds one user's playlists, so one user's run must
# neither block another's nor be reported to them as their own.
_resync_states: dict = {}


def _resync_state_for(user_id: int) -> dict:
    """Caller holds _resync_lock."""
    return _resync_states.setdefault(user_id, {
        "running": False, "started_at": None, "finished_at": None,
        "summary": None, "error": None,
    })


def _finish_resync(user_id: int, summary: dict = None, error: str = None) -> None:
    with _resync_lock:
        _resync_state_for(user_id).update(
            running=False, finished_at=time.time(), summary=summary, error=error)


def _run_full_resync(user_id: int):
    """Full playlist resync pipeline, run in a background thread. Logs a clear
    start line and a completion summary (counts, per-playlist item totals,
    duration) so both manual and nightly runs are traceable in `docker logs`."""
    from models.database import SessionLocal
    start = time.time()
    logger.info(f"[Resync] Full playlist resync started (user_id={user_id})")
    db = SessionLocal()
    try:
        result = sync_smartlists(db, user_id=user_id)
        refresh = {}
        try:
            refresh = refresh_smartlist_playlists(db, user_id=user_id, only_names=None)
        except Exception as e:
            logger.error(f"[Resync] Playlist refresh failed: {e}", exc_info=True)
            result["refresh_error"] = str(e)

        # Remove duplicate/orphaned Jellyfin playlists (same name as a managed
        # playlist but not its canonical ID). Runs after the refresh so configs
        # hold current canonical IDs.
        try:
            from services.smartlists import cleanup_orphaned_playlists
            removed_dupes = cleanup_orphaned_playlists(db, user_id)
            if removed_dupes:
                result["orphans_removed"] = removed_dupes
        except Exception as e:
            logger.warning(f"[Resync] Orphan playlist cleanup failed: {e}")

        try:
            from routers.collections import sync_playlist_artwork
            sync_playlist_artwork(db)
        except Exception as e:
            logger.warning(f"[Resync] Artwork sync failed: {e}")

        try:
            write_home_config(db, user_id=user_id)
            _notify_jellyfin_plugin(db)
        except Exception as e:
            logger.warning(f"[Resync] Home config / plugin notify failed: {e}")

        bump_playlist_version()

        elapsed = round(time.time() - start, 1)
        counts = refresh.get("item_counts") or {}
        summary = {
            "created": result.get("created", 0),
            "updated": result.get("updated", 0),
            "removed": result.get("removed", 0),
            "errors": refresh.get("errors", 0),
            "playlists": len(counts),
            "orphans_removed": result.get("orphans_removed", 0),
            "elapsed_seconds": elapsed,
        }
        logger.info(
            f"[Resync] Full playlist resync complete in {elapsed}s — "
            f"created={summary['created']} updated={summary['updated']} "
            f"removed={summary['removed']} errors={summary['errors']} "
            f"playlists={summary['playlists']} orphans_removed={summary['orphans_removed']}"
        )
        if summary["errors"]:
            logger.warning(f"[Resync] {summary['errors']} playlist(s) had errors — see [SmartLists] lines above")
        if counts:
            detail = ", ".join(f"{n}={c}" for n, c in sorted(counts.items()))
            logger.info(f"[Resync] Playlist item counts: {detail}")
        _finish_resync(user_id, summary=summary)
    except Exception as e:
        logger.error(f"[Resync] Full playlist resync failed: {e}", exc_info=True)
        _finish_resync(user_id, error=str(e))
    finally:
        db.close()


@router.get("/sync-status")
def sync_status(user: TentacleUser = Depends(get_user_from_request)):
    """Report whether a full resync is running plus the last completion summary.
    Polled by the dashboard after triggering Resync All."""
    with _resync_lock:
        return dict(_resync_state_for(user.id))


class SyncRequest(BaseModel):
    full: bool = False


@router.post("/sync")
def sync(body: Optional[SyncRequest] = None, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Run per-user playlist pipeline: sync configs → populate items → artwork → home config → notify plugin.
    Pass {"full": true} to force refresh ALL playlists — this runs in the background
    and returns {"status": "started"} immediately (poll /sync-status for completion)."""
    full = bool(body and body.full)

    if full:
        # Heavy full rebuild — hand off to a background thread and return now.
        with _resync_lock:
            state = _resync_state_for(user.id)
            if state["running"]:
                return {"status": "already_running", "started_at": state["started_at"]}
            state.update(
                running=True, started_at=time.time(),
                finished_at=None, summary=None, error=None,
            )
        threading.Thread(
            target=_run_full_resync, args=(user.id,), daemon=True, name=f"resync-{user.id}",
        ).start()
        return {"status": "started"}

    # Targeted sync (fast path) — synchronous, only new/changed playlists.
    result = sync_smartlists(db, user_id=user.id)
    changed = result.get("changed_names") or []
    if changed:
        try:
            refresh_result = refresh_smartlist_playlists(
                db, user_id=user.id, only_names=changed
            )
            result["refresh"] = refresh_result
        except Exception as e:
            logger.warning(f"Playlist refresh after sync failed: {e}")
            result["refresh_error"] = str(e)

    # Sync artwork so new playlists get images
    try:
        from routers.collections import sync_playlist_artwork, _uploaded_artwork
        # Clear cache for changed playlists so artwork upload is always attempted
        if changed:
            keys_to_clear = [k for k in list(_uploaded_artwork.keys())
                             if any(name in k for name in changed)]
            for k in keys_to_clear:
                _uploaded_artwork.pop(k, None)
        artwork_result = sync_playlist_artwork(db)
        logger.info(f"Artwork sync: {artwork_result}")
    except Exception as e:
        logger.warning(f"Artwork sync after sync failed: {e}")

    # Rebuild home config and notify plugin
    try:
        write_home_config(db, user_id=user.id)
        _notify_jellyfin_plugin(db)
    except Exception as e:
        logger.warning(f"Home config/notify after sync failed: {e}")

    bump_playlist_version()
    return result


@router.post("/write-home-config")
def write_home(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Generate per-user home config. Preserves existing row order and hero pick."""
    config = write_home_config(db, user_id=user.id)
    if not config:
        return {"status": "error", "message": "No SmartLists with playlist IDs found"}
    # Clients hear of it like any other home save (they didn't, before).
    bump_playlist_version()
    _notify_jellyfin_plugin(db, user)
    return {"status": "ok", "rows": len(config.get("rows", [])), "config": config}


@router.get("/home-config")
def read_home(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Return the current per-user home config contents (or, `?scope=default`,
    the default home's).

    A first fetch for a user with no config gives them the default home at
    once (rows of playlists they don't have yet follow in the background).

    `home_version` is read before the config: a save in between makes the
    config newer than its version (one extra refresh later), never older."""
    home = _home_for(db, user, scope)
    if home.is_default:
        return {"exists": True, "config": home.read(), "home_version": 0,
                "custom": bool(default_home.saved_default(db)),
                "followers": [u.display_name for u in default_home.followers(db)]}
    home_version = get_home_version(user.id)
    config = _read_home_json(user)
    if not config and not _home_config_path(user).exists():
        config = default_home.apply_default(db, user, build=False)
        default_home.apply_soon(user.id)
    if not config:
        return {"exists": False, "config": {}, "home_version": home_version}
    return {"exists": True, "config": config, "home_version": home_version,
            "follows_default": default_home.follows_default(config)}


@router.post("/home/reset-to-default")
def reset_home_to_default(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Make the caller's home the default again (their toolbar stays)."""
    with home_config_lock:
        config = _read_home_json(user)
        config[default_home.FOLLOWS] = True
        _write_home_json(user, config)
    written = default_home.apply_default(db, user, build=False)
    default_home.apply_soon(user.id)
    return {"success": True, "rows": len(written.get("rows") or [])}


@router.post("/default-home/from-mine", dependencies=[Depends(require_admin)])
def default_home_from_mine(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Make the caller's own home the default for everyone (their own lists
    and custom playlists are left out: nobody else has them)."""
    cfg = default_home.save_default(db, default_home.default_from_home(db, user, _read_home_json(user)))
    default_home.apply_to_followers_soon(f"{user.display_name}'s home is the default now")
    return {"success": True, "rows": len(cfg["rows"])}


@router.post("/default-home/suggested", dependencies=[Depends(require_admin)])
def default_home_suggested(db: Session = Depends(get_db)):
    """Back to Tentacle's suggested default home."""
    default_home.clear_default(db)
    default_home.apply_to_followers_soon("back to Tentacle's suggested default")
    return {"success": True}



@router.post("/refresh-playlists")
def refresh_playlists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Refresh per-user SmartList playlists in Jellyfin."""
    stats = refresh_smartlist_playlists(db, user_id=user.id)
    if "error" in stats:
        return {"success": False, **stats}
    return {"success": True, **stats}


_SORT_LABELS = {
    "datecreated": "Recently Added", "releasedate": "Release Date",
    "premieredate": "Release Date", "sortname": "Name", "name": "Name",
    "communityrating": "Rating", "random": "Random",
}


@router.get("/health")
def playlist_health(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Per-playlist health: live Jellyfin item count, sort, last refresh, status,
    plus any orphan/duplicate Jellyfin playlists. One Jellyfin call (ChildCount
    for all playlists) + on-disk configs — cheap enough to poll from the UI."""
    from services.jellyfin import JellyfinService
    from services.smartlists import _get_jellyfin_user_id

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if not jellyfin_url or not jellyfin_key:
        return {"playlists": [], "orphans": [], "error": "Jellyfin not configured"}
    try:
        smartlists_path = _user_smartlists_path(db, user.id)
    except ValueError:
        return {"playlists": [], "orphans": []}
    jf_user_id = _get_jellyfin_user_id(db, user.id)
    if not jf_user_id:
        return {"playlists": [], "orphans": [], "error": "No Jellyfin user"}

    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)
    # Live playlists: id -> {name, count}
    live = {}
    try:
        for pl in jf.get_playlists(jf_user_id):
            live[pl.get("Id")] = {"name": pl.get("Name") or "", "count": pl.get("ChildCount")}
    except Exception:
        return {"playlists": [], "orphans": [], "error": "Could not reach Jellyfin"}

    existing = _scan_existing(smartlists_path)
    canonical_ids = set()
    managed_names = {n.strip().lower() for n in existing.keys()}
    playlists = []
    for name, (folder, config) in existing.items():
        if config.get("Type") != "Playlist":
            continue
        cid = None
        for up in (config.get("UserPlaylists") or []):
            if up.get("JellyfinPlaylistId"):
                cid = up["JellyfinPlaylistId"]
                break
        if not cid:
            cid = config.get("JellyfinPlaylistId")
        if cid:
            canonical_ids.add(cid)
        media_types = config.get("MediaTypes", []) or []
        is_series = "Series" in media_types and "Movie" not in media_types
        sort_opts = (config.get("Order", {}).get("SortOptions") or [{}])
        sort_raw = (sort_opts[0].get("SortBy") or "").strip() if sort_opts else ""
        sort = _SORT_LABELS.get(sort_raw.lower(), sort_raw or "—")
        info = live.get(cid) if cid else None
        count = info["count"] if info else None
        enabled = config.get("Enabled", True)
        if not enabled:
            status = "disabled"
        elif info is None:
            status = "missing"
        elif count == 0:
            status = "empty"
        else:
            status = "ok"
        playlists.append({
            "name": name,
            "count": count,
            "sort": sort,
            "media_types": media_types,
            "is_series": is_series,
            "last_refreshed": config.get("LastRefreshed"),
            "enabled": enabled,
            "status": status,
        })
    playlists.sort(key=lambda p: p["name"].lower())

    orphans = []
    for pid, info in live.items():
        nl = (info["name"] or "").strip().lower()
        if nl in managed_names and pid not in canonical_ids:
            orphans.append({"name": info["name"], "count": info["count"], "id": pid})

    return {"playlists": playlists, "orphans": orphans}


class PreviewRequest(BaseModel):
    apply_to: str = "both"
    conditions: List[dict] = []


@router.post("/preview-count")
def preview_count(body: PreviewRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Return the number of items matching the given conditions (for live preview)."""
    from services.smartlists import _rule_expressions, _build_query_params, _extract_genre_logic
    from services.jellyfin import JellyfinService

    jf_url = get_setting(db, "jellyfin_url")
    jf_key = get_setting(db, "jellyfin_api_key")
    if not jf_url or not jf_key:
        return {"count": 0}

    conditions = body.conditions
    if not conditions:
        return {"count": 0}

    media = ["Movie", "Series"]
    if body.apply_to == "movies":
        media = ["Movie"]
    elif body.apply_to == "series":
        media = ["Series"]

    # The query the playlist will run. A rule that queries its own tag (list,
    # runtime, downloaded) can't be counted before the tagger has run.
    tag, expressions = _rule_expressions(conditions, media, "")
    if not expressions and not tag:
        return {"count": -1}  # -1 signals "can't preview"
    if not expressions:
        expressions = [{"MemberName": "Tags", "Operator": "Contains", "TargetValue": tag}]

    config = {
        "MediaTypes": media,
        "ExpressionSets": [{"Expressions": expressions}],
    }

    jf = JellyfinService(jf_url, jf_key)
    # Count as the rule's owner, the same query the playlist runs (#538):
    # without a user Jellyfin answers for every library, on stale metadata.
    query = _build_query_params(config)
    query["user_id"] = user.jellyfin_user_id
    try:
        items = jf.query_items(**query)
    except Exception as e:
        logger.warning(f"[SmartLists] Preview count query failed: {e}")
        return {"count": -1}  # "can't preview", not a wrong number

    # AND filter for multiple genres (skip if OR mode)
    required_genres = query.get("genres") or []
    genre_logic = _extract_genre_logic(conditions)
    if len(required_genres) > 1 and genre_logic != "or":
        required_lower = [g.lower() for g in required_genres]
        items = [
            item for item in items
            if all(
                any(ig.lower() == rg for ig in (item.get("Genres") or []))
                for rg in required_lower
            )
        ]

    # Match _process_single_playlist: a native (non-tag) rule leaves YouTube
    # videos out of the playlist, so the preview must not count them either,
    # or the rule builder promises more items than the playlist will hold (#34).
    from services.smartlists import _is_native_playlist_config

    if _is_native_playlist_config(config):
        from services.jellyfin import is_youtube_video

        items = [item for item in items if not is_youtube_video(item)]

    return {"count": len(items)}


@router.post("/notify")
def notify(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Notify the Jellyfin plugin to reload. Does NOT touch the JSON."""
    result = _notify_jellyfin_plugin(db, user)
    return {"success": True, **result}


# ── Row identity helper ─────────────────────────────────────────────────────

def _row_key(row: dict) -> str:
    """Unique key for a row: 'playlist:<id>' or 'builtin:<section_id>'."""
    if row.get("type") == "builtin":
        return f"builtin:{row.get('section_id', '')}"
    return f"playlist:{row.get('playlist_id', '')}"


# ── Reorder rows ────────────────────────────────────────────────────────────

class ReorderRequest(BaseModel):
    order: list[str]  # list of row keys like "playlist:abc123" or "builtin:resumevideo"


@router.post("/reorder")
def reorder(req: ReorderRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Read JSON, reorder rows to match, write JSON back. That's it."""
    home = _home_for(db, user, scope)
    with home_config_lock:
        config = home.read()
        if not config or "rows" not in config:
            return {"success": False, "message": "No home config found"}

        rows_by_key = {_row_key(r): r for r in config["rows"]}

        new_rows = []
        for i, key in enumerate(req.order, start=1):
            if key in rows_by_key:
                row = rows_by_key.pop(key)
                row["order"] = i
                new_rows.append(row)

        # Append any leftover rows not in the request, continuing the order
        # sequence so order ints stay unique (no duplicate trailing values).
        for row in rows_by_key.values():
            row["order"] = len(new_rows) + 1
            new_rows.append(row)

        config["rows"] = new_rows
        home.write(config)
    bump_playlist_version()
    home.notify()
    logger.info(f"Reordered home rows for {user.display_name}: {[r['display_name'] for r in new_rows]}")
    return {"success": True, "rows": len(new_rows)}


# ── Hero pick ───────────────────────────────────────────────────────────────

class HeroPickRequest(BaseModel):
    playlist_id: str


@router.get("/all-playlists")
def all_playlists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Return all per-user SmartLists with playlist IDs."""
    home = _home_for(db, user, scope)
    playlists = home.playlists()
    playlists.sort(key=lambda x: x["name"].lower())
    return {"playlists": playlists}


@router.get("/available-playlists")
def available_playlists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Return per-user SmartLists with playlist IDs that are not yet in the home config rows."""
    home = _home_for(db, user, scope)
    all_pl = home.playlists()
    config = home.read()
    current_ids = {r.get("playlist_id") for r in config.get("rows", []) if r.get("type", "playlist") == "playlist"}
    available = [p for p in all_pl if p["playlist_id"] not in current_ids]
    if not home.is_default:
        # Offered as "My Downloads" among Tentacle's rows (builtin-sections)
        mine = _my_downloads_name(user)
        available = [p for p in available if p["name"] != mine]
    available.sort(key=lambda x: x["name"].lower())
    return {"playlists": available}


# "My Downloads" in everyone's row picker (Lucas, 2026-11-09: "each person
# should get their own my downloads row option"): their own "<name>'s
# Downloads" playlist, the titles they asked Radarr/Sonarr for that are in the
# library, newest first. Picking it switches the playlist on (empty until the
# first download is ready; an empty row isn't drawn). The default home offers
# it as the ready-made playlist "My Downloads" instead.
MY_DOWNLOADS = "my_downloads"


def _my_downloads_name(user: TentacleUser) -> str:
    from services.tagger import downloads_tag
    return downloads_tag(user.display_name)


def _my_downloads_playlist(home) -> Optional[dict]:
    name = _my_downloads_name(home.user)
    return next((p for p in home.playlists() if p["name"] == name), None)


def _switch_on_my_downloads(db: Session, home) -> tuple:
    """Make sure the person's downloads playlist exists. Returns (playlist, error)."""
    pl = _my_downloads_playlist(home)
    if pl:
        return pl, ""
    key = "builtin:my_downloads"
    toggle = db.query(AutoPlaylistToggle).filter(AutoPlaylistToggle.key == key,
                                                 AutoPlaylistToggle.user_id == home.user.id).first()
    if toggle:
        toggle.enabled = True
    else:
        db.add(AutoPlaylistToggle(key=key, enabled=True, user_id=home.user.id))
    db.commit()
    try:
        result = toggle_auto_playlist_fast(db, home.user.id, key, True)
    except Exception as e:
        logger.warning(f"[Home rows] Could not make {home.user.display_name}'s downloads playlist: {e}")
        result = {"error": str(e)}
    pl = _my_downloads_playlist(home)
    return pl, "" if pl else (result.get("error") or "Jellyfin didn't make the playlist")


class AddRowRequest(BaseModel):
    playlist_id: Optional[str] = None
    section_id: Optional[str] = None


@router.post("/add-row")
def add_row(req: AddRowRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Add a playlist or built-in section as a new row to the home config."""
    home = _home_for(db, user, scope)
    if req.section_id == MY_DOWNLOADS and not home.is_default:
        # Before the lock: making the playlist writes the home config itself
        pl, error = _switch_on_my_downloads(db, home)
        if not pl:
            return {"success": False, "message": f"Couldn't make your downloads playlist: {error}"}
        req = AddRowRequest(playlist_id=pl["playlist_id"])
    with home_config_lock:
        config = home.read()
        if not config:
            config = {"hero": {"enabled": False, "playlist_id": "", "display_name": ""}, "rows": []}
        config.setdefault("rows", [])

        if req.section_id:
            # Adding a built-in Jellyfin section
            builtin = SECTION_MAP.get(req.section_id)
            if not builtin:
                return {"success": False, "message": "Unknown row"}
            if any(r.get("type") == "builtin" and r.get("section_id") == req.section_id for r in config["rows"]):
                return {"success": False, "message": "Already in home screen"}
            if req.section_id == "nextup" and merges_next_up(config):
                return {"success": False, "message": "Continue Watching shows the next episodes; turn its Next episodes off first"}
            if req.section_id == "resumevideo" and any(
                    r.get("type") == "builtin" and r.get("section_id") == "nextup" for r in config["rows"]):
                # The next episodes have their own row: Continue Watching keeps to what was started
                config["merge_continue_watching"] = False
            for r in config["rows"]:
                r["order"] = r.get("order", 0) + 1
            row = {"type": "builtin", "section_id": req.section_id,
                   "display_name": builtin["display_name"], "order": 1}
            if builtin["shapes"]:
                row["shape"] = builtin["default_shape"]
            config["rows"].insert(0, row)
        elif req.playlist_id:
            # Adding a Tentacle playlist (per-user)
            all_playlists = home.playlists()
            match = next((p for p in all_playlists if p["playlist_id"] == req.playlist_id), None)
            if not match:
                return {"success": False, "message": "Playlist not found"}
            if any(r.get("playlist_id") == req.playlist_id and r.get("type", "playlist") == "playlist" for r in config["rows"]):
                return {"success": False, "message": "Already in home screen"}
            home_row_limit = int(get_setting(db, "home_row_limit", "20") or "20")
            for r in config["rows"]:
                r["order"] = r.get("order", 0) + 1
            # Carry the SmartList's sort and the row's starting shape, as
            # write_home_config() does for every row. Without them the plugin
            # reads the unset sort as "keep the stored playlist order" (#59), so
            # a release-date row showed a newly appended title last, and a
            # YouTube row drew cropped poster cards, until the next regeneration.
            config["rows"].insert(0, {
                "type": "playlist",
                "playlist_id": req.playlist_id,
                "display_name": match["name"],
                "order": 1,
                "max_items": home_row_limit,
                "sort_by": match.get("sort_by", "releasedate"),
                "sort_order": match.get("sort_order", "Descending"),
                "shape": "wide" if match.get("is_youtube") else "poster",
            })
        else:
            return {"success": False, "message": "Must provide playlist_id or section_id"}

        home.write(config)
        rows_count = len(config["rows"])
    bump_playlist_version()
    home.notify()
    return {"success": True, "rows": rows_count}


class RemoveRowRequest(BaseModel):
    row_key: Optional[str] = None  # "playlist:<id>" or "builtin:<section_id>"
    playlist_id: Optional[str] = None  # backwards compat


@router.post("/remove-row")
def remove_row(req: RemoveRowRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Remove a row from the home config."""
    home = _home_for(db, user, scope)
    with home_config_lock:
        config = home.read()
        if not config or "rows" not in config:
            return {"success": False, "message": "No home config"}

        if req.row_key:
            config["rows"] = [r for r in config["rows"] if _row_key(r) != req.row_key]
        elif req.playlist_id:
            config["rows"] = [r for r in config["rows"] if r.get("playlist_id") != req.playlist_id]
        else:
            return {"success": False, "message": "Must provide row_key or playlist_id"}

        for i, r in enumerate(config["rows"], start=1):
            r["order"] = i

        home.write(config)
        rows_count = len(config["rows"])
    bump_playlist_version()
    home.notify()
    return {"success": True, "rows": rows_count}


@router.get("/builtin-sections")
def list_builtin_sections(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Tentacle's own rows not yet on the home. Next Up only while Continue
    Watching doesn't show the next episodes itself."""
    home = _home_for(db, user, scope)
    config = home.read() or {}
    current_ids = {r.get("section_id") for r in config.get("rows", []) if r.get("type") == "builtin"}
    available = [{"section_id": s["section_id"], "display_name": s["display_name"]} for s in TENTACLE_SECTIONS
                 if s["section_id"] not in current_ids
                 and not (s["section_id"] == "nextup" and merges_next_up(config))]
    if not home.is_default:
        pl = _my_downloads_playlist(home)
        on_home = pl is not None and any(r.get("type", "playlist") == "playlist" and r.get("playlist_id") == pl["playlist_id"]
                                         for r in config.get("rows", []))
        if not on_home:
            available.append({"section_id": MY_DOWNLOADS, "display_name": "My Downloads"})
    return {"sections": available}


class RowMaxItemsRequest(BaseModel):
    playlist_id: Optional[str] = None
    row_key: Optional[str] = None
    max_items: int


class RowShapeRequest(BaseModel):
    playlist_id: Optional[str] = None
    row_key: Optional[str] = None
    shape: str


# How a row's cards are drawn. "poster" is the 2:3 artwork most library content
# has; "wide" is 16:9, which is the only shape YouTube artwork comes in — a
# thumbnail forced into a poster slot is cropped to a strip of its middle.
ROW_SHAPES = ("poster", "wide")


class MergeContinueRequest(BaseModel):
    enabled: bool


@router.post("/merge-continue-watching")
def set_merge_continue_watching(req: MergeContinueRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Continue Watching's "Include next episodes" switch: the next episodes
    of shows you're watching join the row. Per-user; the plugin works the row
    out once for the web home and the Android TV app. Switched on, a Next Up
    row leaves (its cards would show twice)."""
    home = _home_for(db, user, scope)
    removed_next_up = False
    with home_config_lock:
        config = home.read()
        if not config:
            config = {"hero": {"enabled": False, "playlist_id": "", "display_name": ""}, "rows": []}
        config["merge_continue_watching"] = bool(req.enabled)
        if merges_next_up(config):
            rows = config.get("rows") or []
            kept = [r for r in rows if not (r.get("type") == "builtin" and r.get("section_id") == "nextup")]
            if len(kept) != len(rows):
                removed_next_up = True
                for i, r in enumerate(sorted(kept, key=lambda r: r.get("order", 0)), 1):
                    r["order"] = i
                config["rows"] = kept
        home.write(config)
    bump_playlist_version()
    home.notify()
    return {"success": True, "merge_continue_watching": bool(req.enabled), "removed_next_up": removed_next_up}


# What a client may play as a "preview" when a card is merely focused: the
# Android TV app starts a server transcode of the item itself after 500 ms
# of focus, and for a provider (.strm) title that is a provider connection
# per card scrolled over -- four in fourteen seconds on one measured row,
# each lingering after focus moved on. On a connection-limited account that
# is what cut a running recording off. The server's answer is delivered
# with the toolbar config every client already fetches at start-up.
CARD_PREVIEW_POLICIES = ("all", "local_only", "off")


class CardPreviewsRequest(BaseModel):
    mode: str


@router.post("/card-previews")
def set_card_previews(req: CardPreviewsRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Which cards a client may preview on focus: all, local files only
    (never a provider stream), or none. Per-user, like the other home
    settings; served to clients as `cardPreviews` on /TentacleHome/Toolbar."""
    mode = (req.mode or "").strip().lower()
    if mode not in CARD_PREVIEW_POLICIES:
        raise HTTPException(status_code=422, detail=f"mode must be one of {', '.join(CARD_PREVIEW_POLICIES)}")
    with home_config_lock:
        config = _read_home_json(user)
        if not config:
            config = {"hero": {"enabled": False, "playlist_id": "", "display_name": ""}, "rows": []}
        config["card_previews"] = mode
        _write_home_json(user, config)
    bump_playlist_version()
    _notify_jellyfin_plugin(db, user)
    return {"success": True, "card_previews": mode}


@router.post("/row-max-items")
def set_row_max_items(req: RowMaxItemsRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Update max_items for a specific row."""
    home = _home_for(db, user, scope)
    with home_config_lock:
        config = home.read()
        if not config or "rows" not in config:
            return {"success": False, "message": "No home config found"}

        # Hard ceiling of 30 per row — keeps plugin payloads small and TV row
        # rendering snappy (full lists are always available via the playlist itself)
        val = max(5, min(30, req.max_items))
        for row in config["rows"]:
            if req.row_key and _row_key(row) == req.row_key:
                row["max_items"] = val
                break
            elif req.playlist_id and row.get("playlist_id") == req.playlist_id:
                row["max_items"] = val
                break
        else:
            return {"success": False, "message": "Row not found"}

        home.write(config)
    bump_playlist_version()
    home.notify()
    return {"success": True, "max_items": val}


@router.post("/row-shape")
def set_row_shape(req: RowShapeRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Choose whether a row draws poster (2:3) or wide (16:9) cards.

    Per-user and per-row, honoured by both the Jellyfin web home and the Android
    TV app. Stored on the row itself so write_home_config carries it across
    rebuilds like the rest of the row's settings.
    """
    home = _home_for(db, user, scope)
    shape = (req.shape or "").strip().lower()
    if shape not in ROW_SHAPES:
        raise HTTPException(400, f"shape must be one of {', '.join(ROW_SHAPES)}")

    with home_config_lock:
        config = home.read()
        if not config or "rows" not in config:
            return {"success": False, "message": "No home config found"}

        for row in config["rows"]:
            if ((req.row_key and _row_key(row) == req.row_key)
                    or (req.playlist_id and row.get("playlist_id") == req.playlist_id)):
                if row.get("type") == "builtin" and not shape_of(row):
                    return {"success": False, "message": "This row has its own cards"}
                row["shape"] = shape
                break
        else:
            return {"success": False, "message": "Row not found"}

        home.write(config)
    bump_playlist_version()
    notify = home.notify()
    return {"success": True, "shape": shape, **notify}


_JELLYFIN_ID = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}")


def _hero_display_name(db: Session, user: TentacleUser, playlist_id: str) -> str:
    """Name for a picked hero playlist: its home row, else Tentacle's playlist,
    else what Jellyfin calls it for this user (a playlist made in Jellyfin, #650).
    Jellyfin is asked as the user, so one they can't see stays unnamed; the id is
    the last resort. Runs outside home_config_lock: a slow Jellyfin must not hold
    up other home-config writes (the file is replaced atomically)."""
    rows = (_read_home_json(user) or {}).get("rows") or []
    matching = next((r for r in rows if r.get("playlist_id") == playlist_id), None)
    if matching and matching.get("display_name"):
        return matching["display_name"]
    all_playlists = _get_smartlists_with_playlist_ids(db, user_id=user.id)
    pl = next((p for p in all_playlists if p["playlist_id"] == playlist_id), None)
    if pl:
        return pl["name"]

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if jellyfin_url and jellyfin_key and user.jellyfin_user_id and _JELLYFIN_ID.fullmatch(playlist_id):
        from services.jellyfin import JellyfinService
        try:
            jf = JellyfinService(jellyfin_url, jellyfin_key, user.jellyfin_user_id)
            name = (jf._get(jf._item_path(playlist_id)) or {}).get("Name")
            if isinstance(name, str) and name.strip():
                return name
        except Exception as e:
            logger.debug(f"Hero playlist name lookup failed for {playlist_id}: {e}")
    return playlist_id


@router.post("/hero")
def set_hero(req: HeroPickRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Read JSON, update hero, write JSON back. That's it."""
    home = _home_for(db, user, scope)
    if home.is_default:
        display_name = next((p["name"] for p in home.playlists() if p["playlist_id"] == req.playlist_id), "")
        if req.playlist_id and not display_name:
            return {"success": False, "message": "Playlist not found"}
    else:
        display_name = _hero_display_name(db, user, req.playlist_id) if req.playlist_id else ""
    with home_config_lock:
        config = home.read()
        if not config:
            config = {"hero": {"enabled": False, "playlist_id": "", "display_name": ""}, "rows": []}
        if "rows" not in config:
            config["rows"] = []

        existing_hero = config.get("hero", {})
        if req.playlist_id:
            config["hero"] = {
                "enabled": True,
                "playlist_id": req.playlist_id,
                "display_name": display_name,
                "sort_by": existing_hero.get("sort_by", "random"),
                "sort_order": existing_hero.get("sort_order", "Descending"),
                "require_logo": existing_hero.get("require_logo", True),
                "require_trailer": existing_hero.get("require_trailer", False),
                # Missing means muted, as in the plugin's HeroConfig and write_home_config
                "trailer_audio": existing_hero.get("trailer_audio", False),
                "item_count": existing_hero.get("item_count", 10),
            }
        else:
            config["hero"] = {"enabled": False, "playlist_id": "", "display_name": "", "sort_by": "random", "sort_order": "Descending", "require_logo": True, "require_trailer": False, "item_count": 10}

        home.write(config)
    bump_playlist_version()
    home.notify()
    logger.info(f"Updated hero: {req.playlist_id or '(disabled)'}")
    return {"success": True}


class HeroSortRequest(BaseModel):
    sort_by: str
    sort_order: str
    require_logo: Optional[bool] = None
    require_trailer: Optional[bool] = None
    trailer_audio: Optional[bool] = None
    item_count: Optional[int] = None


@router.post("/hero-sort")
def set_hero_sort(req: HeroSortRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
        scope: Optional[str] = None):
    """Update hero spotlight sort order."""
    home = _home_for(db, user, scope)
    with home_config_lock:
        config = home.read()
        hero = config.get("hero", {})
        if not hero.get("enabled"):
            return {"success": False, "message": "Hero is not enabled"}

        hero["sort_by"] = req.sort_by
        hero["sort_order"] = req.sort_order
        if req.require_logo is not None:
            hero["require_logo"] = req.require_logo
        if req.require_trailer is not None:
            hero["require_trailer"] = req.require_trailer
        if req.trailer_audio is not None:
            hero["trailer_audio"] = req.trailer_audio
        if req.item_count is not None:
            hero["item_count"] = max(1, min(req.item_count, 25))
        config["hero"] = hero
        home.write(config)
    bump_playlist_version()
    home.notify()
    logger.info(f"Updated hero sort: {req.sort_by} {req.sort_order}")
    return {"success": True}


# ── Toolbar Config ─────────────────────────────────────────────────────────

VALID_TOOLBAR_BUTTONS = {"search", "discover", "activity", "favorites", "libraries", "shuffle", "genres"}
DEFAULT_TOOLBAR = [
    {"id": "search", "enabled": True},
    {"id": "discover", "enabled": True},
    {"id": "activity", "enabled": True},
    {"id": "favorites", "enabled": True},
    {"id": "libraries", "enabled": True},
    {"id": "shuffle", "enabled": False},
    {"id": "genres", "enabled": False},
]


class ToolbarButton(BaseModel):
    id: str
    enabled: bool


class ToolbarRequest(BaseModel):
    buttons: list[ToolbarButton]


@router.post("/toolbar")
def set_toolbar(req: ToolbarRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    with home_config_lock:
        config = _read_home_json(user)
        if not config:
            config = {}

        # Validate and build toolbar config
        toolbar = []
        seen = set()
        for btn in req.buttons:
            if btn.id in VALID_TOOLBAR_BUTTONS and btn.id not in seen:
                toolbar.append({"id": btn.id, "enabled": btn.enabled})
                seen.add(btn.id)

        # Add any missing buttons at the end (disabled)
        for btn_id in ["search", "discover", "activity", "favorites", "libraries", "shuffle", "genres"]:
            if btn_id not in seen:
                toolbar.append({"id": btn_id, "enabled": False})

        config["toolbar"] = toolbar
        _write_home_json(user, config)
    bump_playlist_version()
    _notify_jellyfin_plugin(db, user)
    logger.info(f"Updated toolbar config: {[b['id'] for b in toolbar if b['enabled']]}")
    return {"success": True}


# ── Auto Playlists ─────────────────────────────────────────────────────────

def _compute_auto_playlists(db: Session, user_id: int = None) -> list:
    """Compute all possible auto playlists from synced content, lists, and built-ins.
    Resolves enabled state from per-user toggles."""
    results = []

    # ── Source playlists (from IPTV providers) ──
    # Get distinct source_tags and which media types have content
    movie_tags = db.query(
        Movie.source_tag, Movie.provider_id, func.count(Movie.id)
    ).filter(
        Movie.source_tag.isnot(None), Movie.source_tag != "",
        Movie.source != "radarr",
    ).group_by(Movie.source_tag, Movie.provider_id).all()

    series_tags = db.query(
        Series.source_tag, Series.provider_id, func.count(Series.id)
    ).filter(
        Series.source_tag.isnot(None), Series.source_tag != "",
        Series.source != "sonarr",
    ).group_by(Series.source_tag, Series.provider_id).all()

    # Map provider_id to name
    providers = {p.id: p.name for p in db.query(Provider).all()}

    # Build source playlists
    seen_source_keys = set()
    for source_tag, provider_id, count in movie_tags:
        key = f"source:{source_tag}:movies"
        if key not in seen_source_keys:
            seen_source_keys.add(key)
            results.append({
                "key": key,
                "name": f"{source_tag} Movies",
                "tag": f"{source_tag} Movies",
                "category": "source",
                "origin": f"Provider: {providers.get(provider_id, 'Unknown')}",
                "media_type": ["Movie"],
                "item_count": count,
            })

    for source_tag, provider_id, count in series_tags:
        key = f"source:{source_tag}:series"
        if key not in seen_source_keys:
            seen_source_keys.add(key)
            results.append({
                "key": key,
                "name": f"{source_tag} TV",
                "tag": f"{source_tag} TV",
                "category": "source",
                "origin": f"Provider: {providers.get(provider_id, 'Unknown')}",
                "media_type": ["Series"],
                "item_count": count,
            })

    # ── List playlists (per-user) ──
    list_query = db.query(ListSubscription).filter(ListSubscription.active == True)
    if user_id is not None:
        list_query = list_query.filter(ListSubscription.user_id == user_id)
    lists = list_query.all()
    for lst in lists:
        item_count = db.query(func.count(ListItem.id)).filter(
            ListItem.list_id == lst.id
        ).scalar() or 0
        results.append({
            "key": f"list:{lst.id}",
            "name": lst.tag or lst.name,
            "tag": lst.tag,
            "category": "list",
            "origin": f"{lst.type.replace('_', ' ').title()} list",
            "media_type": ["Movie", "Series"],
            "item_count": item_count,
            "list_id": lst.id,
            "playlist_enabled": lst.playlist_enabled,
        })

    # ── Built-in playlists ──
    from datetime import datetime, timedelta
    from models.database import recently_added_cutoff
    recently_added_days = get_recently_added_days(db)
    recent_movies = db.query(func.count(Movie.id)).filter(
        Movie.date_added >= recently_added_cutoff(db, Movie)).scalar() or 0
    recent_series = db.query(func.count(Series.id)).filter(
        Series.date_added >= recently_added_cutoff(db, Series)).scalar() or 0
    # The playlists hold every title with a real file (#1042), so the count of
    # the last tag pass; Tentacle's own downloads until it has run
    from services.stale_download_tags import COUNT_SETTING
    dl_movies = _int_setting(db, COUNT_SETTING["Movie"]) or \
        db.query(func.count(Movie.id)).filter(Movie.source == "radarr").scalar() or 0
    dl_series = _int_setting(db, COUNT_SETTING["Series"]) or \
        db.query(func.count(Series.id)).filter(Series.source == "sonarr").scalar() or 0

    builtins = [
        {"key": "builtin:recently_added_movies", "name": "Recently Added Movies",
         "tag": "Recently Added Movies", "origin": f"Last {recently_added_days} days",
         "media_type": ["Movie"], "item_count": recent_movies},
        {"key": "builtin:recently_added_tv", "name": "Recently Added TV",
         "tag": "Recently Added TV", "origin": f"Last {recently_added_days} days",
         "media_type": ["Series"], "item_count": recent_series},
        {"key": "builtin:downloaded_movies", "name": "Downloaded Movies",
         "tag": "Downloaded Movies", "origin": "Files on the server, not streams",
         "media_type": ["Movie"], "item_count": dl_movies},
        {"key": "builtin:downloaded_tv", "name": "Downloaded TV",
         "tag": "Downloaded TV", "origin": "Files on the server, not streams",
         "media_type": ["Series"], "item_count": dl_series},
    ]
    # Per-user downloads playlist — items this user requested via Tentacle UI
    if user_id is not None:
        req_user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
        if req_user:
            # Everyone can have one, before their first download too (it fills
            # as their downloads arrive), so a default home with "My
            # Downloads" gives it to everyone
            my_dl_count = db.query(func.count(DownloadRequest.id)).filter(
                DownloadRequest.user_id == user_id,
            ).scalar() or 0
            user_tag = f"{req_user.display_name}'s Downloads"
            builtins.append({
                "key": "builtin:my_downloads",
                "name": f"{req_user.display_name}'s Downloads",
                "tag": user_tag,
                "origin": f"Requested by {req_user.display_name}",
                "media_type": ["Movie", "Series"],
                "item_count": my_dl_count,
            })

    for b in builtins:
        b["category"] = "builtin"
    results.extend(builtins)

    # ── YouTube channel playlists ──
    # One per added channel, containing that channel's uploads (never its live
    # streams). Always on: adding the channel is the decision, and the per-user
    # choice is whether it goes on a home screen, made on the Home Screen tab
    # like every other row. Listed here so it is visible with its count.
    from models.database import YouTubeChannel, YouTubeVideo
    from services.youtube.indexer import is_library_status

    from services.youtube.follows import followed_ids
    theirs = None
    if user_id is not None:
        owner = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
        theirs = followed_ids(db, owner.jellyfin_user_id) if owner else set()
    for ch in db.query(YouTubeChannel).filter(
            YouTubeChannel.enabled == True).order_by(YouTubeChannel.title).all():  # noqa: E712
        if theirs is not None and ch.id not in theirs:
            continue   # someone else's channel (services/youtube/follows.py)
        count = db.query(func.count(YouTubeVideo.id)).filter(
            YouTubeVideo.channel_fk == ch.id,
            YouTubeVideo.removed_at.is_(None),
            is_library_status(YouTubeVideo.live_status),
        ).scalar() or 0
        results.append({
            "key": f"youtube:{ch.id}",
            "name": ch.title,
            "tag": f"yt:{ch.slug}",
            "category": "youtube",
            "origin": "YouTube channel · always on — remove it on My YouTube",
            "media_type": ["Movie"],
            "item_count": count,
            "youtube_channel_id": ch.id,
            "enabled": True,
            "locked": True,
        })

    # ── Resolve enabled state from per-user DB toggles ──
    toggle_query = db.query(AutoPlaylistToggle)
    if user_id is not None:
        toggle_query = toggle_query.filter(AutoPlaylistToggle.user_id == user_id)
    toggles = {t.key: t.enabled for t in toggle_query.all()}
    for r in results:
        if r["category"] == "list":
            # Lists use their own playlist_enabled field
            r["enabled"] = r.pop("playlist_enabled", False)
        elif r["category"] == "youtube":
            pass   # always on; set where the entry is built, and not a toggle's to change
        else:
            r["enabled"] = toggles.get(r["key"], False)

    return results


@router.get("/auto-playlists")
def list_auto_playlists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Return all possible auto playlists with per-user enabled state."""
    return {"auto_playlists": _compute_auto_playlists(db, user_id=user.id)}


class AutoPlaylistToggleRequest(BaseModel):
    key: str
    enabled: bool


@router.post("/auto-playlists/toggle")
def toggle_auto_playlist(req: AutoPlaylistToggleRequest, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Toggle a per-user auto playlist on/off. Triggers sync to Jellyfin."""
    # A YouTube channel's playlist has no off switch: the channel being added
    # is the decision. Taking it away is done by removing the channel.
    if req.key.startswith("youtube:"):
        return {"success": False,
                "message": "YouTube channel playlists are always on. To remove one, "
                           "remove the channel on My YouTube."}
    # List playlists use ListSubscription.playlist_enabled
    elif req.key.startswith("list:"):
        list_id = int(req.key.replace("list:", ""))
        lst = db.query(ListSubscription).filter(
            ListSubscription.id == list_id,
            ListSubscription.user_id == user.id,
        ).first()
        if not lst:
            return {"success": False, "message": "List not found"}
        lst.playlist_enabled = req.enabled
        db.commit()
    else:
        # Source / built-in playlists use per-user AutoPlaylistToggle
        toggle = db.query(AutoPlaylistToggle).filter(
            AutoPlaylistToggle.key == req.key,
            AutoPlaylistToggle.user_id == user.id,
        ).first()
        if toggle:
            toggle.enabled = req.enabled
        else:
            db.add(AutoPlaylistToggle(key=req.key, enabled=req.enabled, user_id=user.id))
        db.commit()

    # Fast sync: only this one playlist (not all 20+)
    jellyfin_error = None
    try:
        result = toggle_auto_playlist_fast(db, user.id, req.key, req.enabled)
        if result.get("busy"):
            raise HTTPException(503, result["error"])
        if result.get("error"):
            jellyfin_error = result["error"]
    except Exception as e:
        logger.error(f"Auto playlist toggle failed: {e}")
        jellyfin_error = str(e)

    action = "enabled" if req.enabled else "disabled"
    return {
        "success": True,
        "message": f"Playlist {action}",
        "enabled": req.enabled,
        "jellyfin_error": jellyfin_error,
    }


def _int_setting(db, key: str) -> int:
    try:
        return int(get_setting(db, key) or 0)
    except ValueError:
        return 0
