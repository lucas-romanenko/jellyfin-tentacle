"""
Tentacle - Sonarr Router
Sonarr library scanning, webhooks, and NFO management
"""

import threading
import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from models.database import get_db, Series, ListItem, ListSubscription, DownloadRequest, Duplicate, get_setting, log_activity
from services.sonarr import (scan_sonarr_library, SonarrService, holds_series_download,
                             release_vod_series_download)
from services.duplicates import droppable_duplicates
from services.nfo import update_nfo_tags, write_series_nfo, refresh_arr_nfo
from services import late_imports, media_files
from services.tagger import tentacle_owned_tags
from services.logstream import emit_library_event

from routers.auth import require_admin, _has_internal_secret

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/sonarr", tags=["sonarr"], dependencies=[Depends(require_admin)])


def _check_webhook_auth(request: Request, db: Session) -> None:
    """Opt-in webhook authentication (see routers/radarr.py for rationale).

    If `webhook_secret` is configured, require a matching `?secret=` (or
    X-Tentacle-Secret header); otherwise allow but log a one-line warning.
    """
    import hmac
    secret = get_setting(db, "webhook_secret", "")
    if not secret:
        logger.warning(
            "[Sonarr webhook] Received unauthenticated webhook — set a 'webhook_secret' "
            "in settings and add ?secret=... to the webhook URL to reject forged events."
        )
        return
    provided = request.headers.get("X-Tentacle-Secret") or request.query_params.get("secret") or ""
    if not (provided and hmac.compare_digest(provided.encode(), secret.encode())):
        logger.warning("[Sonarr webhook] Rejected webhook with missing/invalid secret")
        raise HTTPException(401, "Invalid or missing webhook secret")

_scan_running = False


def _run_scan_background():
    global _scan_running
    from models.database import SessionLocal, set_setting, log_activity
    from datetime import datetime
    db = SessionLocal()
    try:
        result = scan_sonarr_library(db)
        set_setting(db, "last_sonarr_scan", datetime.utcnow().isoformat())
        n = result.get("new", 0) if isinstance(result, dict) else 0
        msg = f"Sonarr scan — {n} new series" if n else "Sonarr scan — no new series"
        log_activity(db, "sonarr_scan", msg)
    except Exception as e:
        logger.error(f"Background Sonarr scan failed: {e}", exc_info=True)
    finally:
        _scan_running = False
        db.close()


@router.post("/scan")
def trigger_sonarr_scan(db: Session = Depends(get_db)):
    """Scan Sonarr library and apply Downloaded TV tags"""
    global _scan_running

    if _scan_running:
        raise HTTPException(400, "Sonarr scan already running")

    sonarr_url = get_setting(db, "sonarr_url")
    if not sonarr_url:
        raise HTTPException(400, "Sonarr not configured in Settings")

    _scan_running = True
    thread = threading.Thread(target=_run_scan_background, daemon=True)
    thread.start()

    return {"success": True, "message": "Sonarr scan started"}


@router.get("/scan/status")
def get_scan_status():
    return {"running": _scan_running}


@router.post("/write-nfos")
def write_nfos(db: Session = Depends(get_db)):
    """Force rewrite NFO files for all Sonarr series in the DB"""
    from pathlib import Path
    from services.tagger import apply_tag_rules, imdb_score, get_list_tags_for_tmdb_id

    sonarr_series_path = media_files.SONARR_MEDIA_ROOT
    logger.info(f"[NFO] Writing series NFOs using base path: {sonarr_series_path}")

    all_series = db.query(Series).filter(Series.source == "sonarr").all()
    written = 0
    skipped = 0
    owned = tentacle_owned_tags(db)

    for db_series in all_series:
        try:
            # Sonarr's own folder, as the scan finds it (#649); without a path, by title
            if db_series.sonarr_path:
                series_folder = media_files.local_arr_folder(db_series.sonarr_path, sonarr_series_path, "/data/shows")
            else:
                from services.nfo import make_folder_name
                folder_name = make_folder_name(db_series.title, db_series.year)
                series_folder = Path(sonarr_series_path) / folder_name

            if series_folder is None or not series_folder.exists():
                skipped += 1
                continue

            # Build tag list
            tags = []
            if db_series.source_tag:
                tags.append(db_series.source_tag)

            metadata = {
                "genres": db_series.genres or [],
                "rating": imdb_score(db, "series", db_series.tmdb_id, db_series.rating),
                "year": db_series.year,
                "runtime": 0,
            }
            rule_tags = apply_tag_rules(metadata, "series", "sonarr", db_series.source_tag, db)
            for rt in rule_tags:
                if rt not in tags:
                    tags.append(rt)

            list_tags = get_list_tags_for_tmdb_id(db_series.tmdb_id, "series", db)
            for lt in list_tags:
                if lt not in tags:
                    tags.append(lt)

            db_series.tags = tags

            nfo_metadata = {
                "title": db_series.title,
                "tmdb_id": db_series.tmdb_id,
                "year": db_series.year,
                "overview": db_series.overview,
                "rating": db_series.rating,
                "genres": db_series.genres or [],
                "poster_path": db_series.poster_path,
                "backdrop_path": db_series.backdrop_path,
                "status": db_series.status,
                "date_added": db_series.downloaded_at or db_series.date_added,
            }

            nfo_path = series_folder / "tvshow.nfo"
            if refresh_arr_nfo(nfo_path, write_series_nfo, nfo_metadata, tags, owned):
                written += 1
            else:
                skipped += 1
            if nfo_path.exists():
                db_series.nfo_path = str(nfo_path)

        except Exception as e:
            logger.debug(f"NFO write failed for {db_series.title}: {e}")
            skipped += 1

    db.commit()

    # Trigger Jellyfin scan
    if written > 0:
        jellyfin_url = get_setting(db, "jellyfin_url")
        jellyfin_key = get_setting(db, "jellyfin_api_key")
        jellyfin_uid = get_setting(db, "jellyfin_user_id", "")
        if jellyfin_url and jellyfin_key:
            try:
                from services.jellyfin import JellyfinService
                jf = JellyfinService(jellyfin_url, jellyfin_key, jellyfin_uid)
                jf.scan_library_without_cancelling()
            except Exception:
                pass

    logger.info(f"Series NFO rewrite complete: {written} written, {skipped} skipped")
    return {"success": True, "written": written, "skipped": skipped}


webhook_router = APIRouter(prefix="/api/sonarr", tags=["sonarr"])


@webhook_router.post("/webhook")
def sonarr_webhook(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Sonarr webhook — triggered on Download, SeriesAdd, SeriesDelete, EpisodeFileDelete events."""
    _check_webhook_auth(request, db)
    event_type = payload.get("eventType", "unknown")
    logger.info(f"[Sonarr webhook] Received event: {event_type}")
    valid_events = ("Download", "SeriesAdd", "SeriesDelete", "EpisodeFileDelete", "Test")
    if event_type not in valid_events:
        return {"status": "ignored", "event": event_type}

    # Handle Sonarr test ping
    if event_type == "Test":
        logger.info("[Sonarr webhook] Test event received")
        return {"status": "ok"}

    series_data = payload.get("series", {})
    if not isinstance(series_data, dict):
        return {"status": "skipped", "reason": "no series"}
    tmdb_id = series_data.get("tmdbId") or 0
    title = series_data.get("title", "Unknown")
    episodes = payload.get("episodes", [])
    if not isinstance(episodes, list):
        episodes = []
    episodes = [e for e in episodes if isinstance(e, dict)]
    logger.info(f"[Sonarr webhook] {event_type} for '{title}' (tmdb:{tmdb_id})")
    if event_type == "Download":
        from routers.activity import download_arrived
        download_arrived("sonarr")

    # EpisodeFileDelete with upgrade reason — file is being replaced, ignore
    if event_type == "EpisodeFileDelete":
        delete_reason = payload.get("deleteReason", "")
        if delete_reason == "upgrade":
            logger.info(f"[Sonarr webhook] EpisodeFileDelete upgrade for '{title}' — ignoring")
            return {"status": "ignored", "reason": "upgrade"}
        # Non-upgrade file deletion — just log, don't remove series
        # (series may still have other episodes)
        logger.info(f"[Sonarr webhook] EpisodeFileDelete for '{title}' — will re-scan")

    # SeriesDelete — remove from DB or clear sonarr state
    if event_type == "SeriesDelete":
        if tmdb_id:
            try:
                # A VOD show Sonarr held too: it is VOD only again, and one that
                # held a download stops claiming it (#617). One still searching
                # only loses its Sonarr state.
                released = False
                hybrid = db.query(Series).filter(Series.tmdb_id == tmdb_id, Series.source != "sonarr").first()
                if hybrid:
                    hybrid.sonarr_monitored = False
                    if holds_series_download(hybrid):
                        release_vod_series_download(db, hybrid)
                        released = True
                    else:
                        hybrid.sonarr_path = None
                deleted = db.query(Series).filter(Series.tmdb_id == tmdb_id, Series.source == "sonarr").delete()
                db.query(DownloadRequest).filter(DownloadRequest.tmdb_id == tmdb_id, DownloadRequest.media_type == "series").delete()
                # Clear duplicate tombstones — deleting the downloaded copy is a
                # clean slate; the title may legitimately re-import from VOD later.
                # Not while Keep VOD (whose delete sent this) holds them, nor
                # one holding users' saved watched state (#515).
                if deleted or released:
                    droppable_duplicates(db, "series", tmdb_id).delete(synchronize_session=False)
                db.commit()
            except Exception as e:
                db.rollback()
                logger.error(f"[Sonarr webhook] SeriesDelete DB cleanup failed for tmdb:{tmdb_id}: {e}")
                raise HTTPException(500, "Failed to process delete event")
            if deleted:
                emit_library_event("series_removed", {"tmdb_id": tmdb_id, "title": title, "media_type": "series"})
                log_activity(db, "sonarr_remove", f"Removed '{title}' from Sonarr library")
                from routers.library import _cleanup_playlists_all_users
                # Sonarr's folder: the clean-up removes that copy only, never the
                # VOD one "first with this TMDB id" (#296)
                threading.Thread(target=_cleanup_playlists_all_users, args=(tmdb_id, "series"),
                                 kwargs={"arr_folder": series_data.get("path")}, daemon=True).start()
            elif released:
                # No playlist clean-up: Jellyfin usually merges the two folders
                # into one show, which must stay in its VOD playlists. The tag
                # push and the next playlist refresh take it out of the rest.
                log_activity(db, "sonarr_remove", f"Removed the download of '{title}'; the VOD show stays")
            logger.info(f"[Sonarr webhook] SeriesDelete for '{title}' (tmdb:{tmdb_id}) — removed {deleted} from DB")
        return {"status": "deleted", "tmdb_id": tmdb_id}

    # Download / SeriesAdd / EpisodeFileDelete — scan and tag, coalesced (#182)
    _queue_webhook_event(tmdb_id, title, event_type, episodes,
                         is_upgrade=event_type == "Download" and payload.get("isUpgrade") is True,
                         files=_imported_files(payload, episodes) if event_type == "Download" else None)
    return {"status": "processing", "event": event_type, "tmdb_id": tmdb_id}


@router.get("/rootfolders")
def get_root_folders(db: Session = Depends(get_db)):
    """Get Sonarr root folders"""
    import requests
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        raise HTTPException(400, "Sonarr not configured")
    try:
        r = requests.get(
            f"{sonarr_url.rstrip('/')}/api/v3/rootfolder",
            headers={"X-Api-Key": sonarr_key},
            timeout=10,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(502, f"Failed to fetch Sonarr root folders ({type(e).__name__})")
    return [{"path": f["path"], "freeSpace": f["freeSpace"]} for f in r.json()]


@router.get("/quality-profiles")
def get_quality_profiles(db: Session = Depends(get_db)):
    """Get Sonarr quality profiles"""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")

    if not sonarr_url or not sonarr_key:
        raise HTTPException(400, "Sonarr not configured")

    sonarr = SonarrService(sonarr_url, sonarr_key)
    profiles = sonarr.get_quality_profiles()
    return [{"id": p["id"], "name": p["name"]} for p in profiles]


def _after_scan(db, tmdb_id, title, event_type, first_episode=None, episode_count=1, notify=True, files=None):
    """What one series' webhook event does once the Sonarr scan has run:
    download bookkeeping, list tags, the Jellyfin tag push, playlists and the
    ready-to-watch notification (not for quality upgrades only: notify=False,
    unless a bad copy is being replaced). True when the series is in Jellyfin
    and its notification step ran: ready to watch (services.download_readiness)."""
    from models.database import get_setting
    from services.jellyfin import JellyfinService, wait_for_title
    try:
        if not tmdb_id:
            logger.warning(f"[Sonarr webhook] No TMDB ID for '{title}' — scan completed but cannot tag")
            return

        db_series = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
        if not db_series:
            logger.warning(f"[Sonarr webhook] Series tmdb:{tmdb_id} not found after scan")
            return

        if event_type == "Download":
            # An episode just landed: that is the series' newest download,
            # which is what a "recently downloaded" row sorts by. (The
            # episode label used to be recorded only the first time, when
            # date_added was still missing.)
            db_series.downloaded_at = datetime.utcnow()
            if not db_series.date_added:
                db_series.date_added = datetime.utcnow()
            if first_episode:
                s = first_episode.get("seasonNumber", 0)
                e = first_episode.get("episodeNumber", 0)
                ep_title = first_episode.get("title", "")
                label = f"S{s:02d}E{e:02d}"
                if ep_title:
                    label += f" \u00b7 {ep_title}"
                db_series.last_downloaded_episode = label
            db.commit()

        list_items = db.query(ListItem).filter(
            ListItem.tmdb_id == tmdb_id, ListItem.of_type("series")).all()
        if not list_items:
            logger.info(f"[Sonarr webhook] '{title}' not in any lists")
        else:
            list_ids = [li.list_id for li in list_items]
            subscriptions = db.query(ListSubscription).filter(
                ListSubscription.id.in_(list_ids),
                ListSubscription.active == True
            ).all()

            tags = list(db_series.tags or [])
            tagged_from = []
            for sub in subscriptions:
                if sub.tag not in tags:
                    tags.append(sub.tag)
                    tagged_from.append(sub.name)

            if tagged_from:
                db_series.tags = tags
                if db_series.nfo_path:
                    from pathlib import Path
                    update_nfo_tags(Path(db_series.nfo_path), tags, tentacle_owned_tags(db))
                db.commit()
                logger.info(f"[Sonarr webhook] Tagged '{title}' with {tagged_from}")
            else:
                logger.info(f"[Sonarr webhook] '{title}' already has all list tags")

        # Push tags to Jellyfin via API. (jf_item was unset when Jellyfin was not
        # configured or the series had no tags, and the NameError that followed
        # skipped the plugin notify below.)
        jf_item = None
        late = False    # Jellyfin doesn't have it: services.late_imports goes on looking
        jf_url = get_setting(db, "jellyfin_url")
        jf_key = get_setting(db, "jellyfin_api_key")
        jf_uid = get_setting(db, "jellyfin_user_id", "")
        if jf_url and jf_key and db_series.tags:
            jf = JellyfinService(jf_url, jf_key, jf_uid)
            series_title = db_series.title or title
            series_year = str(db_series.year or "")

            # Retry loop: wait for Jellyfin to index the new series/episode
            # A show can be two items (its VOD folder beside Sonarr's): Sonarr's.
            from services.media_files import arr_path_parts
            folder = (arr_path_parts(db_series.sonarr_path) or [None])[-1]
            max_attempts = 5
            for attempt in range(max_attempts):
                jf_item = jf.search_by_tmdb_id(
                    tmdb_id, "Series", title=series_title, year=series_year, prefer_name=folder
                )
                if jf_item:
                    break
                if attempt < max_attempts - 1:
                    wait = 15 * (attempt + 1)
                    logger.info(
                        f"[Sonarr webhook] '{title}' not in Jellyfin yet, "
                        f"retrying in {wait}s (attempt {attempt + 1}/{max_attempts})"
                    )
                    jf_item = wait_for_title(jf, wait, tmdb_id, "Series", title=series_title, prefer_name=folder)
                    if jf_item:
                        break
                    if attempt == 1:
                        try:
                            jf.scan_library_without_cancelling()
                        except Exception:
                            pass

            if jf_item:
                # Cache Jellyfin item ID for click-to-play
                if jf_item.get("Id") and db_series.jellyfin_item_id != jf_item["Id"]:
                    db_series.jellyfin_item_id = jf_item["Id"]
                    db.commit()

                # Fetch full item DTO (includes Genres, CommunityRating, ProductionYear)
                # for native playlist expression matching
                full_item = jf.get_item_by_id(jf_item["Id"])
                if full_item:
                    jf_item = full_item

                # Tentacle's own tags replaced, everything else kept (#180).
                from services.tagger import merge_owned_tags
                merged = merge_owned_tags(jf_item.get("Tags"), db_series.tags or [], tentacle_owned_tags(db))
                if jf.set_item_tags(jf_item["Id"], merged):
                    logger.info(f"[Sonarr webhook] Pushed tags to Jellyfin for '{title}': {merged}")
                else:
                    logger.warning(f"[Sonarr webhook] Failed to set tags on '{title}' in Jellyfin")

                if jf.refresh_item_metadata(jf_item["Id"]):
                    logger.info(f"[Sonarr webhook] Triggered metadata refresh for '{title}'")
                    # A show Jellyfin has had for months is found at once, its new
                    # episode is read by this refresh: a playlist written before that
                    # stays without it, and "ready to watch" would come too early.
                    if files and not jf.wait_for_episode_files(jf_item["Id"], files):
                        logger.info(f"[Sonarr webhook] New episode of '{title}' not in Jellyfin after 30s: "
                                    f"looked for again later")
                        late = event_type == "Download"
                    if jf.wait_for_images(jf_item["Id"], max_wait=30, poll_interval=3):
                        logger.info(f"[Sonarr webhook] Images ready for '{title}'")
                        refreshed = jf.get_item_by_id(jf_item["Id"])
                        if refreshed:
                            jf_item = refreshed
                    else:
                        logger.info(f"[Sonarr webhook] Images not ready for '{title}' after 30s, continuing anyway")
            else:
                logger.warning(
                    f"[Sonarr webhook] '{title}' (tmdb:{tmdb_id}) not found in Jellyfin "
                    f"after {max_attempts} attempts — still looking while Jellyfin scans"
                )
                late = event_type == "Download"

        # Add item directly to matching playlists — no Jellyfin tag query needed
        again = False
        try:
            if jf_item:
                from services.smartlists import add_item_to_matching_playlists
                result = add_item_to_matching_playlists(
                    db, jf_item["Id"], list(db_series.tags or []), "series", jf_item=jf_item
                )
                logger.info(f"[Sonarr webhook] Added '{title}' to {result.get('added_to', 0)} playlist(s)")
                again = event_type == "Download" and result.get("again", False)
                if result.get("no_episodes"):   # nothing to play yet: the message waits too
                    late = event_type == "Download"
            else:
                logger.info(f"[Sonarr webhook] Skipping playlist update for '{title}' (not in Jellyfin yet)")

            # Notify plugin to clear caches + broadcast WebSocket to all clients
            from services.smartlists import _notify_jellyfin_plugin
            _notify_jellyfin_plugin(db)
        except Exception as e:
            logger.warning(f"[Sonarr webhook] Playlist update failed: {e}")

        # Per-user download notification
        if event_type == "Download":
            try:
                # Build episode label for the message
                ep_label = ""
                if episode_count > 1:
                    ep_label = f" - {episode_count} new episodes"
                elif first_episode:
                    s = first_episode.get("seasonNumber", 0)
                    e = first_episode.get("episodeNumber", 0)
                    ep_label = f" - S{s:02d}E{e:02d}"

                verb = "have" if episode_count > 1 else "has"
                notif_msg = f"{db_series.title}{ep_label} {verb} completed and {'are' if episode_count > 1 else 'is'} ready to watch"
                from services.bad_copy import is_replacing, clear_replacing
                replaced = is_replacing(db, "series", tmdb_id)
                if replaced:
                    clear_replacing(db, "series", tmdb_id)
                    notif_msg = f"A new copy of {db_series.title}{ep_label} is ready to watch"

                if not notify and not replaced:
                    # Only quality upgrades: the user already has these episodes.
                    logger.info(f"[Sonarr webhook] '{db_series.title}' quality upgrade: nobody notified again")
                elif late:
                    late_imports.tell_when_there(db, "series", tmdb_id, db_series.title, notif_msg)
                else:
                    # Everyone who asked for the show (#959; a monitored show's
                    # followers are its requesters), then the admins once.
                    from models.database import notify_requesters
                    notify_requesters(db, tmdb_id, "series", db_series.title, notif_msg,
                                      db_series.poster_path, db_series.jellyfin_item_id)
            except Exception as e:
                logger.warning(f"[Sonarr webhook] Notification creation failed: {e}")
        if late or again:    # after the message is stored: the next look may find it
            late_imports.wait_for("series", tmdb_id, title)
        ready = bool(jf_item)

        # Activity log
        from models.database import log_activity as _log_act
        _log_act(db, "sonarr_add", f"Sonarr downloaded '{db_series.title}'")

        emit_library_event("series_added", {
            "tmdb_id": tmdb_id,
            "title": db_series.title,
            "year": db_series.year,
            "poster_path": db_series.poster_path,
            "source": db_series.source,
            "source_tag": db_series.source_tag,
            "tags": list(db_series.tags or []),
            "media_type": "series",
            "in_library": True,
        })
        return ready
    except Exception as e:
        logger.error(f"[Sonarr webhook] Background processing failed: {e}", exc_info=True)
        # The batch's other series share this session: a failed flush must not
        # fail every one after it.
        db.rollback()
    return False


# ── Webhook coalescing (#182) ─────────────────────────────────────────────
# Every event used to run its own full Sonarr scan and Jellyfin listing in its
# own thread: five EpisodeFileDelete events for one series in 2 s were five
# concurrent scans of every series, with Jellyfin timing out for minutes
# after. Events are queued per series; one worker waits for a quiet spell
# (WEBHOOK_QUIET_SECONDS, at most WEBHOOK_MAX_WAIT_SECONDS after the first
# event), runs ONE scan, then does each series' own follow-up. Events that
# arrive during a scan form the next batch, with their own wait.
WEBHOOK_QUIET_SECONDS = 10
WEBHOOK_MAX_WAIT_SECONDS = 30
_webhook_lock = threading.Lock()
_webhook_pending: dict = {}      # series key -> {"tmdb_id", "title", "event_type", "episodes", "notify", "readiness"}
_webhook_state: dict = {"worker": None, "first": 0.0, "last": 0.0}


def _imported_files(payload: dict, episodes: list) -> set:
    """{(season, file name)} of what Sonarr imported: one file, or since Sonarr 4
    the files of a whole download."""
    one, many = payload.get("episodeFile"), payload.get("episodeFiles")
    seasons = {e.get("seasonNumber") for e in episodes}
    out = set()
    for f in [one, *(many if isinstance(many, list) else [])]:
        path = str((f.get("relativePath") or f.get("path") or "") if isinstance(f, dict) else "")
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        season = f.get("seasonNumber", next(iter(seasons)) if len(seasons) == 1 else None) if name else None
        if isinstance(season, int):
            out.add((season, name))
    return out


def _queue_webhook_event(tmdb_id, title, event_type, episodes, is_upgrade=False, files=None) -> None:
    import time
    from services import download_readiness
    key = tmdb_id or f"title:{title}"
    # Activity shows a downloaded episode as "importing" from now (the queue
    # has dropped it) until it can be watched, and only then under "Recently
    # downloaded" -- the moment its notification goes out. The batch ends it.
    pub = None
    if event_type == "Download":
        ep = (episodes or [None])[0] or {}
        pub = download_readiness.begin(
            "series", tmdb_id, title,
            f"S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}" if ep else "", "sonarr")
    # A quality upgrade replaced a file the user already had: not a new
    # episode, no "ready to watch" (#380). Its scan and Jellyfin pass still run.
    new_download = event_type == "Download" and not is_upgrade
    with _webhook_lock:
        now = time.monotonic()
        if not _webhook_pending:
            _webhook_state["first"] = now
        entry = _webhook_pending.get(key)
        if entry is None:
            _webhook_pending[key] = {"tmdb_id": tmdb_id, "title": title, "event_type": event_type,
                                     "episodes": list(episodes or []) if new_download else [],
                                     "files": set(files or ()) if new_download else set(),
                                     "notify": new_download, "readiness": [pub] if pub else []}
        else:
            if pub:
                entry["readiness"].append(pub)
            # A Download outranks the others: it carries the episodes and the
            # ready-to-watch notification. Only a Download's episodes count: a
            # deleted episode is not a new one.
            if event_type == "Download" and entry["event_type"] != "Download":
                entry["episodes"] = []
            if event_type == "Download" or entry["event_type"] != "Download":
                entry["event_type"] = event_type
            if new_download:
                entry["episodes"].extend(episodes or [])
                entry["files"] |= set(files or ())
                entry["notify"] = True
        _webhook_state["last"] = now
        if _webhook_state["worker"] is None:
            worker = threading.Thread(target=_drain_webhook_events, daemon=True, name="sonarr-webhooks")
            _webhook_state["worker"] = worker
            worker.start()


def _drain_webhook_events() -> None:
    try:
        _drain_webhook_batches()
    finally:
        # Normally cleared under the lock when the queue is empty; this covers
        # an unexpected exit, which would otherwise leave every later event
        # queued behind a worker that no longer exists.
        with _webhook_lock:
            if _webhook_state["worker"] is threading.current_thread():
                _webhook_state["worker"] = None


def _follow_up(db, entry) -> bool:
    """One series' own part of a batch. True when it is ready to watch."""
    # A file deleted or a series added downloaded nothing: the scan
    # is all it needs. Its tail used to push tags, refresh the item
    # (waiting 30 s for images), add it to playlists and log
    # "Sonarr downloaded" for a deletion (#182).
    if entry["event_type"] != "Download":
        logger.info(f"[Sonarr webhook] {entry['event_type']} for '{entry['title']}': library rescanned")
        return False
    eps = entry["episodes"]
    return bool(_after_scan(db, entry["tmdb_id"], entry["title"], entry["event_type"],
                            eps[0] if eps else None, episode_count=max(1, len(eps)),
                            notify=entry["notify"], **({"files": entry["files"]} if entry.get("files") else {})))


def _end_readiness(entry, ready) -> None:
    from services import download_readiness
    for pub in entry.pop("readiness", []):
        download_readiness.end(pub, ready.get(id(entry), False))


def _drain_webhook_batches() -> None:
    import time
    from models.database import SessionLocal
    while True:
        with _webhook_lock:
            if not _webhook_pending:
                _webhook_state["worker"] = None
                return
            now = time.monotonic()
            due = min(_webhook_state["last"] + WEBHOOK_QUIET_SECONDS,
                      _webhook_state["first"] + WEBHOOK_MAX_WAIT_SECONDS)
            if now < due:
                batch, wait = None, due - now
            else:
                batch, wait = list(_webhook_pending.values()), 0
                _webhook_pending.clear()
        if batch is None:
            time.sleep(wait)
            continue
        db = None
        ready = {}       # id(entry) -> ready to watch
        try:
            db = SessionLocal()
            logger.info(f"[Sonarr webhook] One scan for {len(batch)} series")

            def follow_ups():
                for entry in batch:
                    if id(entry) not in ready:
                        ready[id(entry)] = _follow_up(db, entry)
                        _end_readiness(entry, ready)
            scan_sonarr_library(db, follow_up=follow_ups)
            follow_ups()    # after a scan that found a new series: not run yet
        except Exception as e:
            logger.error(f"[Sonarr webhook] Processing failed: {e}", exc_info=True)
        finally:
            for entry in batch:
                _end_readiness(entry, ready)
            if db is not None:
                db.close()
