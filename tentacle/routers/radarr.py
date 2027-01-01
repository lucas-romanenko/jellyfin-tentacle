"""
Tentacle - Radarr Router
Radarr library scanning, quality profiles, and provider migration
"""

import re
import threading
import logging
from collections import Counter
import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional

from models.database import get_db, Provider, Movie, ListItem, ListSubscription, DownloadRequest, Duplicate, get_setting, log_activity
from services.radarr import (scan_radarr_library, RadarrService, download_loss_looks_like_an_outage, download_kind,
                             downloaded_movie_rows, release_vod_download)
from services.nfo import update_nfo_tags, write_movie_nfo, make_folder_name, refresh_arr_nfo
from services import late_imports, media_files
from services.media_files import arr_parent
from services.duplicates import droppable_duplicates
from services.tagger import tentacle_owned_tags
from services.migration import migrate_provider, preview_migration
from services.logstream import log_event_generator, get_recent_logs, emit_library_event

from routers.auth import require_admin, _has_internal_secret


def _check_webhook_auth(request: Request, db: Session) -> None:
    """Opt-in webhook authentication.

    If a `webhook_secret` setting is configured, require the caller to present a
    matching `?secret=` (or X-Tentacle-Secret header) — otherwise reject 401 so
    forged delete/scan events can't be injected. If no secret is configured
    (default), allow the call but log a one-line warning recommending setup, so
    existing Radarr/Sonarr installs keep working with no change.
    """
    import hmac
    secret = get_setting(db, "webhook_secret", "")
    if not secret:
        logger.warning(
            "[Radarr webhook] Received unauthenticated webhook — set a 'webhook_secret' "
            "in settings and add ?secret=... to the webhook URL to reject forged events."
        )
        return
    provided = request.headers.get("X-Tentacle-Secret") or request.query_params.get("secret") or ""
    if not (provided and hmac.compare_digest(provided.encode(), secret.encode())):
        logger.warning("[Radarr webhook] Rejected webhook with missing/invalid secret")
        raise HTTPException(401, "Invalid or missing webhook secret")

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/radarr", tags=["radarr"], dependencies=[Depends(require_admin)])

# One webhook pass per movie at a time (e.g. Download + MovieAdded close
# together). An event for a movie whose pass is still running is queued and
# run by that thread once it ends, never dropped (#380): the pass waits its
# turn for the library-wide scan (#268), and a Download skipped meanwhile lost
# its notice and downloaded_at. Locks are taken and released under the guard.
_webhook_locks: dict[int, threading.Lock] = {}
_webhook_followups: dict[int, dict] = {}   # tmdb_id -> {"title", "event_type", "is_upgrade"}
_webhook_locks_guard = threading.Lock()


def _queue_webhook_followup(tmdb_id, title, event_type, is_upgrade) -> None:
    """Under _webhook_locks_guard. Events queued for one movie make one pass;
    a Download outranks MovieAdded, and a new download outranks an upgrade."""
    entry = _webhook_followups.get(tmdb_id)
    if entry is None:
        _webhook_followups[tmdb_id] = {"title": title, "event_type": event_type, "is_upgrade": is_upgrade}
        return
    entry["title"] = title
    if event_type == "Download":
        entry["is_upgrade"] = is_upgrade and (entry["event_type"] != "Download" or entry["is_upgrade"])
        entry["event_type"] = "Download"

_scan_running = False


class MigrateRequest(BaseModel):
    from_provider_id: int
    to_provider_id: int
    dry_run: bool = False


def _run_scan_background():
    global _scan_running
    from models.database import SessionLocal, set_setting, log_activity
    from datetime import datetime
    db = SessionLocal()
    try:
        result = scan_radarr_library(db)
        set_setting(db, "last_radarr_scan", datetime.utcnow().isoformat())
        n = result.get("new", 0) if isinstance(result, dict) else 0
        msg = f"Radarr scan — {n} new movie{'s' if n != 1 else ''}" if n else "Radarr scan — no new movies"
        log_activity(db, "radarr_scan", msg)
    except Exception as e:
        logger.error(f"Background Radarr scan failed: {e}", exc_info=True)
    finally:
        _scan_running = False
        db.close()


@router.post("/scan")
def trigger_radarr_scan(db: Session = Depends(get_db)):
    """Scan Radarr library and apply Downloaded tags"""
    global _scan_running

    if _scan_running:
        raise HTTPException(400, "Radarr scan already running")

    radarr_url = get_setting(db, "radarr_url")
    if not radarr_url:
        raise HTTPException(400, "Radarr not configured in Settings")

    _scan_running = True
    thread = threading.Thread(target=_run_scan_background, daemon=True)
    thread.start()

    return {"success": True, "message": "Radarr scan started"}


@router.get("/scan/status")
def get_scan_status():
    return {"running": _scan_running}


_nfo_running = False


@router.post("/write-nfos")
def write_nfos(db: Session = Depends(get_db)):
    """Force rewrite NFO files for all Radarr movies in the DB"""
    global _nfo_running
    from pathlib import Path
    from services.tagger import apply_tag_rules, imdb_score, get_list_tags_for_tmdb_id

    if _nfo_running:
        raise HTTPException(400, "NFO write already running")

    _nfo_running = True
    try:
        radarr_movies_path = media_files.RADARR_MEDIA_ROOT
        logger.info(f"[NFO] Writing NFOs using base path: {radarr_movies_path}")

        movies = db.query(Movie).filter(Movie.source == "radarr").all()
        written = 0
        skipped = 0
        owned = tentacle_owned_tags(db)

        for db_movie in movies:
            try:
                # Radarr's own folder, as the scan finds it (#649); else by title
                folder_name = make_folder_name(db_movie.title, db_movie.year)
                movie_folder = (media_files.local_arr_folder(arr_parent(db_movie.radarr_path), radarr_movies_path, "/data/movies")
                                or Path(radarr_movies_path) / folder_name)
                logger.debug(f"[NFO] {db_movie.title} → {movie_folder}")

                if not movie_folder.exists():
                    logger.debug(f"[NFO] Skipped {db_movie.title} — folder not found: {movie_folder}")
                    skipped += 1
                    continue

                # Build tag list
                tags = []
                if db_movie.source_tag:
                    tags.append(db_movie.source_tag)

                metadata = {
                    "genres": db_movie.genres or [],
                    "rating": imdb_score(db, "movie", db_movie.tmdb_id, db_movie.rating),
                    "year": db_movie.year,
                    "runtime": db_movie.runtime or 0,
                }
                rule_tags = apply_tag_rules(metadata, "movie", "radarr", db_movie.source_tag, db)
                for rt in rule_tags:
                    if rt not in tags:
                        tags.append(rt)

                list_tags = get_list_tags_for_tmdb_id(db_movie.tmdb_id, "movie", db)
                for lt in list_tags:
                    if lt not in tags:
                        tags.append(lt)

                db_movie.tags = tags

                nfo_metadata = {
                    "title": db_movie.title,
                    "tmdb_id": db_movie.tmdb_id,
                    "year": db_movie.year,
                    "overview": db_movie.overview,
                    "runtime": db_movie.runtime,
                    "rating": db_movie.rating,
                    "genres": db_movie.genres or [],
                    "poster_path": db_movie.poster_path,
                    "backdrop_path": db_movie.backdrop_path,
                    "date_added": db_movie.downloaded_at or db_movie.date_added,
                }

                # Match NFO filename to actual video file
                video_file = None
                for ext in ('.mkv', '.mp4', '.avi', '.m4v'):
                    files = list(movie_folder.glob(f'*{ext}'))
                    if files:
                        video_file = files[0]
                        break
                nfo_path = video_file.with_suffix('.nfo') if video_file else movie_folder / f"{folder_name}.nfo"
                if refresh_arr_nfo(nfo_path, write_movie_nfo, nfo_metadata, tags, owned):
                    written += 1
                else:
                    skipped += 1
                if nfo_path.exists():
                    db_movie.nfo_path = str(nfo_path)

            except Exception as e:
                logger.debug(f"NFO write failed for {db_movie.title}: {e}")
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

        logger.info(f"NFO rewrite complete: {written} written, {skipped} skipped")
        return {"success": True, "written": written, "skipped": skipped}
    finally:
        _nfo_running = False


webhook_router = APIRouter(prefix="/api/radarr", tags=["radarr"])


def _tell_jellyfin_the_folder(db: Session, db_movie, title: str) -> None:
    """Jellyfin was scanning already when this film arrived: it would be listed
    after that scan or the one after it (half an hour each on a large library)."""
    from models.database import get_setting
    from services.jellyfin import JellyfinService
    try:
        jf = JellyfinService(get_setting(db, "jellyfin_url"), get_setting(db, "jellyfin_api_key"),
                             get_setting(db, "jellyfin_user_id", ""))
        if jf.notify_film_folder(db_movie.radarr_path):
            logger.info(f"[Radarr webhook] Told Jellyfin the folder of '{title}': it is scanning already")
    except Exception as e:
        logger.warning(f"[Radarr webhook] Could not tell Jellyfin the folder of '{title}': {e}")


def _remove_downloaded_movie(db: Session, tmdb_id: int, title: str, arr_folder: Optional[str],
                             clean_up_if_gone: bool = False, movie_removed: bool = False) -> int:
    """A download's file is gone: drop its row (a VOD title's row stays and
    goes back to VOD only, #378), its request (unless a "Bad copy"
    replacement is coming; movie_removed: the film left Radarr, so none is)
    and its duplicate tombstones, and take it out of every user's playlists.
    Returns the rows that lost the download; raises on a DB error (rolled
    back). clean_up_if_gone: the playlist clean-up runs even when the row was
    already gone (a scan removed it while the report waited; the scan does no
    playlist clean-up), by the download's folder only."""
    from services.bad_copy import is_replacing
    replacing = not movie_removed and is_replacing(db, "movie", tmdb_id)
    try:
        deleted = db.query(Movie).filter(Movie.tmdb_id == tmdb_id, Movie.source == "radarr").delete()
        vod_rows = downloaded_movie_rows(db).filter(Movie.tmdb_id == tmdb_id, Movie.source != "radarr").all()
        for row in vod_rows:
            release_vod_download(db, row, drop_request_tags=not replacing)
        if not replacing:  # "Bad copy": the request stands while another copy comes
            db.query(DownloadRequest).filter(DownloadRequest.tmdb_id == tmdb_id, DownloadRequest.media_type == "movie").delete()
        # Clear duplicate tombstones — deleting the downloaded copy is a
        # clean slate; the title may legitimately re-import from VOD later.
        # Not while Keep VOD (whose delete sent this) holds them, nor one
        # holding users' saved watched state (#515).
        droppable_duplicates(db, "movie", tmdb_id).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if deleted:
        emit_library_event("movie_removed", {"tmdb_id": tmdb_id, "title": title, "media_type": "movie"})
        log_activity(db, "radarr_remove", f"Removed '{title}' from Radarr library")
    elif vod_rows:
        log_activity(db, "radarr_remove", f"Removed the download of '{title}'; the VOD copy stays")
    if deleted or vod_rows or (clean_up_if_gone and arr_folder):
        from routers.library import _cleanup_playlists_all_users
        threading.Thread(target=_cleanup_playlists_all_users, args=(tmdb_id, "movie"),
                         kwargs={"arr_folder": arr_folder}, daemon=True).start()
    return deleted + len(vod_rows)


# File deletes Radarr makes because it can't see the file any more
# (deleteReason "missingFromDisk", #381) go through the scan's storage-outage
# guard (#106). Radarr sends one per film as its refresh walks the library, so
# when its storage goes away (a share mounted below the root folder, a pool
# with a disk gone) a burst arrives -- sometimes with pauses (a slow metadata
# call) and for longer than any fixed wait on a large library. So reports are
# collected until none has come for MISSING_SETTLE_SECONDS, and then judged
# like a scan's lost files together with every report of the last
# MISSING_WINDOW_SECONDS (films removed or kept for it before): a loss that
# looks like an outage is refused (rows, requests and tombstones kept), any
# other is removed as before. A burst that a pause split is so judged as a
# whole once its total looks like an outage, instead of slice by slice. In
# memory only: after a restart the next scan judges them.
MISSING_SETTLE_SECONDS = 600
MISSING_WINDOW_SECONDS = 6 * 3600
_missing_lock = threading.Lock()
_missing_pending: dict = {}          # tmdb_id -> (title, arr_folder)
_missing_recent: dict = {}           # tmdb_id -> (monotonic time judged, its download_kind, None if not a downloaded row)
_missing_gen = 0
_missing_timer = None


def _queue_missing_from_disk(tmdb_id: int, title: str, arr_folder: Optional[str]) -> None:
    global _missing_gen, _missing_timer
    with _missing_lock:
        _missing_pending[tmdb_id] = (title, arr_folder)
        if _missing_timer is not None:
            _missing_timer.cancel()
        _missing_gen += 1
        _missing_timer = threading.Timer(MISSING_SETTLE_SECONDS, _flush_missing_from_disk, args=(_missing_gen,))
        _missing_timer.daemon = True
        _missing_timer.start()


def _forget_missing_from_disk(tmdb_id) -> None:
    """The film was imported again (or removed from Radarr): its queued
    missingFromDisk delete no longer applies, nor does its earlier report."""
    with _missing_lock:
        _missing_pending.pop(tmdb_id, None)
        _missing_recent.pop(tmdb_id, None)


def _flush_missing_from_disk(gen: Optional[int] = None, db: Optional[Session] = None) -> dict:
    """Judge the collected missingFromDisk deletes, with the recent ones (see above)."""
    import time
    with _missing_lock:
        if gen is not None and gen != _missing_gen:
            return {"status": "superseded"}   # a newer event re-armed the timer
        batch = dict(_missing_pending)
        _missing_pending.clear()
        now = time.monotonic()
        for k in [k for k, (t, _) in _missing_recent.items() if now - t > MISSING_WINDOW_SECONDS]:
            del _missing_recent[k]
        recent = {k: v for k, v in _missing_recent.items() if k not in batch}
    if not batch:
        return {"status": "empty"}
    own_db = db is None
    if own_db:
        from models.database import SessionLocal
        db = SessionLocal()
    try:
        row_objs = {m.tmdb_id: m for m in downloaded_movie_rows(db)}
        rows = {t: download_kind(m) for t, m in row_objs.items()}
        # Downloads already removed for an earlier report still count, in the
        # loss and in the library it is measured against. Judged over all of
        # them and over each kind alone (#505).
        gone = Counter(kind for t, (_, kind) in recent.items() if kind and t not in rows)
        lost_now = rows.keys() & set(batch)
        lost_by_kind = Counter(rows[t] for t in lost_now | (rows.keys() & set(recent))) + gone
        total_by_kind = Counter(rows.values()) + gone
        lost, total = sum(lost_by_kind.values()), sum(total_by_kind.values())
        if download_loss_looks_like_an_outage(lost_by_kind, total_by_kind):
            with _missing_lock:
                for t in batch:
                    _missing_recent[t] = (now, rows.get(t))
            # Which files are still there: Radarr may have only lost track (#913).
            on_disk = [row_objs[t].title for t in lost_now if media_files.arr_file_on_disk(
                row_objs[t].radarr_path, media_files.RADARR_MEDIA_ROOT, "/data/movies")]
            logger.error(
                f"[Radarr webhook] REFUSING to remove {len(lost_now)} downloaded movies Radarr reported missing "
                f"from disk: with the reports of the last {MISSING_WINDOW_SECONDS // 3600} h that is {lost} of "
                f"{total}. That many looks like Radarr's media storage being unavailable, not a clean-up. Rows "
                f"kept. " + media_files.lost_track_advice(on_disk, len(lost_now) - len(on_disk), "Radarr", "movies"))
            return {"status": "refused", "kept": len(lost_now)}
        removed = 0
        for tmdb_id, (title, arr_folder) in batch.items():
            try:
                removed += _remove_downloaded_movie(db, tmdb_id, title, arr_folder, clean_up_if_gone=True)
                logger.info(f"[Radarr webhook] MovieFileDelete (missing from disk) for '{title}' (tmdb:{tmdb_id}) — removed from DB")
            except Exception as e:
                logger.error(f"[Radarr webhook] MovieFileDelete DB cleanup failed for tmdb:{tmdb_id}: {e}")
            with _missing_lock:
                _missing_recent[tmdb_id] = (now, rows.get(tmdb_id))
        return {"status": "removed", "removed": removed}
    finally:
        if own_db:
            db.close()


@webhook_router.post("/webhook")
def radarr_webhook(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Radarr webhook — triggered on Download, MovieAdded, MovieDelete, MovieFileDelete events."""
    _check_webhook_auth(request, db)
    event_type = payload.get("eventType", "unknown")
    logger.info(f"[Radarr webhook] Received event: {event_type}")
    valid_events = ("Download", "MovieAdded", "MovieDelete", "MovieFileDelete", "Test")
    if event_type not in valid_events:
        return {"status": "ignored", "event": event_type}

    # Handle Radarr test ping
    if event_type == "Test":
        logger.info("[Radarr webhook] Test event received")
        return {"status": "ok"}

    movie_data = payload.get("movie", {})
    if not isinstance(movie_data, dict):
        return {"status": "skipped", "reason": "no movie"}
    tmdb_id = movie_data.get("tmdbId")
    title = movie_data.get("title", "Unknown")
    # The deleted download's folder: its playlist clean-up must find that
    # copy, not "the first item with this TMDB id" (maybe the VOD one, #296).
    movie_file = payload.get("movieFile") if isinstance(payload.get("movieFile"), dict) else {}
    file_path = str(movie_file.get("path") or "").replace("\\", "/")
    arr_folder = file_path.rsplit("/", 1)[0] if "/" in file_path else movie_data.get("folderPath")
    logger.info(f"[Radarr webhook] {event_type} for '{title}' (tmdb:{tmdb_id})")
    if event_type == "Download":
        from routers.activity import download_arrived
        download_arrived("radarr")

    if not tmdb_id:
        return {"status": "skipped", "reason": "no tmdbId"}

    # MovieFileDelete with upgrade reason — file is being replaced, ignore
    if event_type == "MovieFileDelete":
        delete_reason = payload.get("deleteReason", "")
        if delete_reason == "upgrade":
            logger.info(f"[Radarr webhook] MovieFileDelete upgrade for '{title}' — ignoring")
            return {"status": "ignored", "reason": "upgrade"}
        if str(delete_reason).lower() == "missingfromdisk":
            # Radarr can't see the file: judged with the others of its burst (#381).
            _queue_missing_from_disk(tmdb_id, title, arr_folder)
            logger.info(f"[Radarr webhook] MovieFileDelete missing from disk for '{title}' — queued for the storage-outage check")
            return {"status": "queued", "tmdb_id": tmdb_id}
        # Non-upgrade file deletion — remove from DB
        _forget_missing_from_disk(tmdb_id)
        try:
            deleted = _remove_downloaded_movie(db, tmdb_id, title, arr_folder)
        except Exception as e:
            logger.error(f"[Radarr webhook] MovieFileDelete DB cleanup failed for tmdb:{tmdb_id}: {e}")
            raise HTTPException(500, "Failed to process delete event")
        logger.info(f"[Radarr webhook] MovieFileDelete for '{title}' (tmdb:{tmdb_id}) — download gone from {deleted} row(s)")
        return {"status": "deleted", "tmdb_id": tmdb_id}

    # MovieDelete — remove from DB
    if event_type == "MovieDelete":
        _forget_missing_from_disk(tmdb_id)
        try:
            deleted = _remove_downloaded_movie(db, tmdb_id, title, arr_folder, movie_removed=True)
        except Exception as e:
            logger.error(f"[Radarr webhook] MovieDelete DB cleanup failed for tmdb:{tmdb_id}: {e}")
            raise HTTPException(500, "Failed to process delete event")
        logger.info(f"[Radarr webhook] MovieDelete for '{title}' (tmdb:{tmdb_id}) — download gone from {deleted} row(s)")
        return {"status": "deleted", "tmdb_id": tmdb_id}

    # Download / MovieAdded — scan and tag
    _forget_missing_from_disk(tmdb_id)

    def _webhook_background(tmdb_id, title, event_type, is_upgrade):
        # Per-movie lock: if another webhook event for the same movie is
        # still being processed, this one runs after it, in that thread (#380).
        with _webhook_locks_guard:
            lock = _webhook_locks.get(tmdb_id)
            if lock is not None and lock.locked():
                _queue_webhook_followup(tmdb_id, title, event_type, is_upgrade)
                logger.info(f"[Radarr webhook] tmdb:{tmdb_id} is still being processed: "
                            f"{event_type} queued to run after it")
                return
            # Bound the dict: prune unlocked (idle) locks if it grows large.
            if len(_webhook_locks) > 512:
                for k in [k for k, l in _webhook_locks.items() if not l.locked()]:
                    _webhook_locks.pop(k, None)
            lock = _webhook_locks.setdefault(tmdb_id, threading.Lock())
            lock.acquire()

        released = False
        try:
            while True:
                _webhook_pass(tmdb_id, title, event_type, is_upgrade)
                with _webhook_locks_guard:
                    followup = _webhook_followups.pop(tmdb_id, None)
                    if followup is None:
                        lock.release()
                        released = True
                        return
                title, event_type, is_upgrade = followup["title"], followup["event_type"], followup["is_upgrade"]
                logger.info(f"[Radarr webhook] Running the queued {event_type} for '{title}' (tmdb:{tmdb_id})")
        finally:
            if not released:
                with _webhook_locks_guard:
                    _webhook_followups.pop(tmdb_id, None)
                    lock.release()

    def _webhook_pass(tmdb_id, title, event_type, is_upgrade):
        from datetime import datetime
        from models.database import SessionLocal, get_setting
        from pathlib import Path
        from services.jellyfin import JellyfinService, wait_for_title
        from services import download_readiness

        db = SessionLocal()
        # Activity shows the film as "importing" until it can be watched, and
        # only then under "Recently downloaded" -- the moment its notification
        # goes out (services.download_readiness). end() in `finally` says which.
        pub = download_readiness.begin("movie", tmdb_id, title, "", "radarr") if event_type == "Download" else None
        ready = False
        try:
            stats = scan_radarr_library(db)

            db_movie = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
            if not db_movie:
                logger.warning(f"[Radarr webhook] Movie tmdb:{tmdb_id} not found after scan")
                return

            # A Download just landed: stamp its download time now, so it is at the
            # front of "recently added" rows immediately, without waiting for the
            # scan's movieFile.dateAdded (which is normally the same moment, but
            # this is the authoritative "it arrived now"). date_added (first seen
            # in the library) is only set if the row had none.
            if event_type == "Download":
                db_movie.downloaded_at = datetime.utcnow()
                if not db_movie.date_added:
                    db_movie.date_added = datetime.utcnow()
                db.commit()
                if (stats or {}).get("jellyfin_scan_waits"):
                    _tell_jellyfin_the_folder(db, db_movie, title)

            list_items = db.query(ListItem).filter(
                ListItem.tmdb_id == tmdb_id, ListItem.of_type("movie")).all()
            if not list_items:
                logger.info(f"[Radarr webhook] '{title}' not in any lists")
            else:
                list_ids = [li.list_id for li in list_items]
                subscriptions = db.query(ListSubscription).filter(
                    ListSubscription.id.in_(list_ids),
                    ListSubscription.active == True
                ).all()

                tags = list(db_movie.tags or [])
                tagged_from = []
                for sub in subscriptions:
                    if sub.tag not in tags:
                        tags.append(sub.tag)
                        tagged_from.append(sub.name)

                if tagged_from:
                    db_movie.tags = tags
                    if db_movie.nfo_path:
                        update_nfo_tags(Path(db_movie.nfo_path), tags, tentacle_owned_tags(db))
                    db.commit()
                    logger.info(f"[Radarr webhook] Tagged '{title}' with {tagged_from}")
                else:
                    logger.info(f"[Radarr webhook] '{title}' already has all list tags")

            # Push tags to Jellyfin via API.
            # scan_radarr_library() already triggered a library scan and pushed tags
            # for movies it found in Jellyfin. But for newly downloaded movies, Jellyfin
            # may not have indexed them yet. Wait for Jellyfin to scan, then retry.
            # jf_item stays None when Jellyfin is not configured or the movie
            # has no tags; the playlist block below reads it (#284).
            jf_item = None
            late = False    # Jellyfin doesn't have it: services.late_imports goes on looking
            jf_url = get_setting(db, "jellyfin_url")
            jf_key = get_setting(db, "jellyfin_api_key")
            jf_uid = get_setting(db, "jellyfin_user_id", "")
            try:
                if jf_url and jf_key and db_movie.tags:
                    jf = JellyfinService(jf_url, jf_key, jf_uid)
                    movie_title = db_movie.title or title
                    movie_year = str(db_movie.year or "")

                    # Retry loop: wait for Jellyfin to index the new movie: the item
                    # of the file Radarr has now. After a quality upgrade the listing
                    # can still hold the replaced file's item, about to be removed.
                    file_name = re.split(r"[\\/]", db_movie.radarr_path or "")[-1] or None
                    jf_item = None
                    max_attempts = 5
                    for attempt in range(max_attempts):
                        jf_item = jf.search_by_tmdb_id(
                            tmdb_id, "Movie", title=movie_title, year=movie_year, file_name=file_name
                        )
                        if jf_item:
                            break
                        if file_name and attempt == max_attempts - 1:
                            # Never listed under that file name (another layout):
                            # the TMDB match, as before.
                            # Not a stream of the same film, though: that is the
                            # VOD copy, and tagging it as the download left the
                            # real one out.
                            jf_item = jf.search_by_tmdb_id(
                                tmdb_id, "Movie", title=movie_title, year=movie_year, with_path=True
                            )
                            if late_imports.is_other_stream(jf_item, file_name):
                                jf_item = None
                            break
                        if attempt < max_attempts - 1:
                            wait = 15 * (attempt + 1)  # 15s, 30s, 45s, 60s
                            logger.info(
                                f"[Radarr webhook] '{title}' not in Jellyfin yet, "
                                f"retrying in {wait}s (attempt {attempt + 1}/{max_attempts})"
                            )
                            jf_item = wait_for_title(jf, wait, tmdb_id, "Movie", title=movie_title, file_name=file_name)
                            if jf_item:
                                break
                            # Re-trigger scan in case it finished before file was ready
                            if attempt == 1:
                                try:
                                    jf.scan_library_without_cancelling()
                                except Exception:
                                    pass

                    if jf_item:
                        # Cache Jellyfin item ID for click-to-play
                        if jf_item.get("Id") and db_movie.jellyfin_item_id != jf_item["Id"]:
                            db_movie.jellyfin_item_id = jf_item["Id"]
                            db.commit()

                        # Fetch full item DTO (includes Genres, CommunityRating, ProductionYear)
                        # for native playlist expression matching
                        full_item = jf.get_item_by_id(jf_item["Id"])
                        if full_item:
                            jf_item = full_item

                        # Merge with existing Jellyfin tags rather than replacing
                        existing_jf_tags = set(jf_item.get("Tags", []))
                        desired_tags = set(db_movie.tags)
                        merged = list(existing_jf_tags | desired_tags)
                        if jf.set_item_tags(jf_item["Id"], merged):
                            logger.info(f"[Radarr webhook] Pushed tags to Jellyfin for '{title}': {merged}")
                        else:
                            logger.warning(f"[Radarr webhook] Failed to set tags on '{title}' in Jellyfin")

                        # Refresh metadata so Jellyfin fetches posters/info from TMDB,
                        # then wait for images before notifying clients (avoids empty posters).
                        if jf.refresh_item_metadata(jf_item["Id"]):
                            logger.info(f"[Radarr webhook] Triggered metadata refresh for '{title}'")
                            if jf.wait_for_images(jf_item["Id"], max_wait=30, poll_interval=3):
                                logger.info(f"[Radarr webhook] Images ready for '{title}'")
                                # Re-fetch full DTO now that images are available
                                refreshed = jf.get_item_by_id(jf_item["Id"])
                                if refreshed:
                                    jf_item = refreshed
                            else:
                                logger.info(f"[Radarr webhook] Images not ready for '{title}' after 30s, continuing anyway")
                    else:
                        logger.warning(
                            f"[Radarr webhook] '{title}' (tmdb:{tmdb_id}) not found in Jellyfin "
                            f"after {max_attempts} attempts — still looking while Jellyfin scans"
                        )
                        late = event_type == "Download"
            except requests.HTTPError as e:
                # Jellyfin refused a read or write of the item (e.g. it was just
                # removed). The tags and playlists catch up on the next scan;
                # the notice and the rest of this pass must still happen.
                logger.warning(f"[Radarr webhook] Jellyfin update for '{title}' stopped: {e}")
                jf_item = None

            again = False
            # Add item directly to matching playlists — no need to wait for
            # Jellyfin tag indexing since we match by known tags from the DB.
            try:
                if jf_item:
                    from services.smartlists import add_item_to_matching_playlists
                    result = add_item_to_matching_playlists(
                        db, jf_item["Id"], list(db_movie.tags or []), "movie", jf_item=jf_item
                    )
                    logger.info(f"[Radarr webhook] Added '{title}' to {result.get('added_to', 0)} playlist(s)")
                    again = event_type == "Download" and result.get("again", False)
                else:
                    # Item not in Jellyfin yet — skip playlist update.
                    # services.late_imports (or the nightly sync) adds it once
                    # Jellyfin has indexed it.
                    # Never do a full playlist rebuild from a webhook — clearing
                    # and re-querying all playlists can drop items whose tags
                    # haven't been indexed yet, causing content to disappear.
                    logger.info(f"[Radarr webhook] Skipping playlist update for '{title}' (not in Jellyfin yet)")

                # Notify plugin to clear caches + broadcast WebSocket to all clients
                from services.smartlists import _notify_jellyfin_plugin
                _notify_jellyfin_plugin(db)
            except Exception as e:
                logger.warning(f"[Radarr webhook] Playlist update failed: {e}")

            # Per-user download notification
            if event_type == "Download":
                try:
                    from models.database import DownloadRequest
                    dr = db.query(DownloadRequest).filter(
                        DownloadRequest.tmdb_id == tmdb_id,
                        DownloadRequest.media_type == "movie"
                    ).first()
                    from services.bad_copy import is_replacing, clear_replacing
                    replaced = is_replacing(db, "movie", tmdb_id)
                    if replaced:
                        clear_replacing(db, "movie", tmdb_id)
                    if dr and is_upgrade and not replaced:
                        # A better file for a film the requester already has:
                        # not a new download, no second "ready to watch".
                        logger.info(f"[Radarr webhook] '{db_movie.title}' quality upgrade: requester not notified again")
                    elif dr:
                        message = (f"A new copy of {db_movie.title} is ready to watch" if replaced
                                   else f"{db_movie.title} has completed and is ready to watch")
                        if late:
                            late_imports.tell_when_there(db, "movie", tmdb_id, db_movie.title, message)
                        else:
                            # Everyone who asked for it (#959), then the admins once.
                            from models.database import notify_requesters
                            notify_requesters(db, tmdb_id, "movie", db_movie.title, message,
                                              db_movie.poster_path, db_movie.jellyfin_item_id)
                except Exception as e:
                    logger.warning(f"[Radarr webhook] Notification creation failed: {e}")
            if late or again:    # after the message is stored: the next look may find it
                late_imports.wait_for("movie", tmdb_id, title)
            ready = bool(jf_item)
            if event_type == "Download" and jf_item:
                # "Get a better copy" (#906): the download replaces the stream now.
                try:
                    from services import better_copy
                    better_copy.settle(db, tmdb_id)
                except Exception as e:
                    logger.warning(f"[Radarr webhook] better copy of '{title}' not settled: {e}")

            # Activity log
            from models.database import log_activity as _log_act
            _log_act(db, "radarr_add", f"Radarr downloaded '{db_movie.title}'")

            # Emit library event for the newly processed movie
            emit_library_event("movie_added", {
                "tmdb_id": tmdb_id,
                "title": db_movie.title,
                "year": db_movie.year,
                "poster_path": db_movie.poster_path,
                "source": db_movie.source,
                "source_tag": db_movie.source_tag,
                "tags": list(db_movie.tags or []),
                "media_type": "movie",
                "in_library": True,
            })
        except Exception as e:
            logger.error(f"[Radarr webhook] Background processing failed: {e}", exc_info=True)
        finally:
            download_readiness.end(pub, ready)
            db.close()

    is_upgrade = event_type == "Download" and payload.get("isUpgrade") is True
    thread = threading.Thread(target=_webhook_background, args=(tmdb_id, title, event_type, is_upgrade), daemon=True)
    thread.start()

    return {"status": "processing", "event": event_type, "tmdb_id": tmdb_id}


@router.get("/rootfolders")
def get_root_folders(db: Session = Depends(get_db)):
    """Get Radarr root folders"""
    import requests
    radarr_url = get_setting(db, "radarr_url")
    radarr_key = get_setting(db, "radarr_api_key")
    if not radarr_url or not radarr_key:
        raise HTTPException(400, "Radarr not configured")
    try:
        r = requests.get(
            f"{radarr_url.rstrip('/')}/api/v3/rootfolder",
            headers={"X-Api-Key": radarr_key},
            timeout=10,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(502, f"Failed to fetch Radarr root folders ({type(e).__name__})")
    return [{"path": f["path"], "freeSpace": f["freeSpace"]} for f in r.json()]


@router.get("/quality-profiles")
def get_quality_profiles(db: Session = Depends(get_db)):
    """Get Radarr quality profiles for settings"""
    radarr_url = get_setting(db, "radarr_url")
    radarr_key = get_setting(db, "radarr_api_key")

    if not radarr_url or not radarr_key:
        raise HTTPException(400, "Radarr not configured")

    radarr = RadarrService(radarr_url, radarr_key)
    profiles = radarr.get_quality_profiles()
    return [{"id": p["id"], "name": p["name"]} for p in profiles]


@router.get("/migration/preview")
def preview_migration_endpoint(
    from_id: int,
    to_id: int,
    db: Session = Depends(get_db)
):
    """Preview a provider migration without making changes"""
    from_provider = db.query(Provider).filter(Provider.id == from_id).first()
    to_provider = db.query(Provider).filter(Provider.id == to_id).first()

    if not from_provider or not to_provider:
        raise HTTPException(404, "Provider not found")
    from services.provider_activity import refuse_while_recording
    refuse_while_recording(db, "A provider migration preview")

    return preview_migration(from_provider, to_provider, db)


@router.post("/migration/run")
def run_migration(body: MigrateRequest, db: Session = Depends(get_db)):
    """Migrate content from one provider to another"""
    from services.provider_activity import refuse_while_recording
    refuse_while_recording(db, "A provider migration")
    result = migrate_provider(
        body.from_provider_id,
        body.to_provider_id,
        db,
        dry_run=body.dry_run
    )
    if "error" in result:
        raise HTTPException(400, result["error"])
    return {"success": True, **result}


# ── SSE Log Stream ────────────────────────────────────────────────────────

@router.get("/logs/stream")
async def stream_logs(last_id: int = 0):
    """SSE endpoint for real-time log streaming"""
    return StreamingResponse(
        log_event_generator(last_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )


@router.get("/logs/recent")
def get_recent_log_entries(limit: int = 200):
    """Get recent log entries (non-streaming)"""
    return {"logs": get_recent_logs(limit)}
