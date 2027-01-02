"""
Tentacle - Main Application
FastAPI app with all routers
"""

from fastapi import FastAPI, HTTPException, Request
from starlette.datastructures import MutableHeaders
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import os
import logging
import re
from pathlib import Path
from datetime import datetime, timedelta

from models.database import create_tables, SessionLocal, seed_defaults, Setting, Provider, SyncRun
from services.exceptions import TMDBConnectionError
from routers import settings, providers, sync as sync_router, library, duplicates, lists as lists_router, widget, radarr as radarr_router, sonarr as sonarr_router, tags as tags_router, collections as collections_router, smartlists as smartlists_router, discover as discover_router, livetv as livetv_router, auth as auth_router, activity as activity_router, notifications as notifications_router, health as health_router, youtube as youtube_router, music as music_router
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

# APScheduler 3 drops a run that starts more than misfire_grace_time after its
# trigger (default 1 s), so a backup freezing the container or a clock step
# skipped that night's sync (#271). Late runs now run once when the scheduler
# wakes; the daily jobs below allow hours.
scheduler = BackgroundScheduler(job_defaults={"coalesce": True, "max_instances": 1,
                                              "misfire_grace_time": 300})


def _rollback(db):
    """Make the nightly job's shared session usable again after a failed step.

    A step that failed on a flush/commit leaves the session "rolled back due
    to a previous exception"; without this, the handler's own log_activity
    raised PendingRollbackError and every later step of the night was
    skipped (#269). A no-op on a healthy session.
    """
    try:
        db.rollback()
    except Exception as e:
        logger.warning(f"Nightly sync: could not roll back the session: {e}")


def run_scheduled_sync(claimed: bool = False):
    """The nightly sync: on its schedule, or now from Settings → Schedule's
    "Sync now" (POST /api/sync/run-now, which claims the run itself). One at a
    time: a run that finds another still going is skipped."""
    from routers.sync import begin_nightly_run, end_nightly_run
    if not claimed and not begin_nightly_run("schedule"):
        logger.info("Scheduled sync skipped: the last one (or a Sync now) is still running")
        return
    try:
        _run_scheduled_sync()
    finally:
        end_nightly_run()


# The nightly guide download goes after a quiet spell: at least this long
# since Tentacle last asked a provider's API anything, waiting at most
# GUIDE_QUIET_MAX_WAIT. Right after the VOD sync and discovery a household's
# panel refused the guide (#709): it holds an account back for a while after a
# burst, and the same download worked minutes later.
GUIDE_QUIET_SECONDS = 180
GUIDE_QUIET_MAX_WAIT = 600


def _quiet_before_guide(since_start: datetime, sleep=None) -> float:
    """Wait out the rest of GUIDE_QUIET_SECONDS since the last provider API
    request, when that request was made during this nightly run (started
    `since_start`, UTC). Returns the seconds waited."""
    from services.xtream_client import pause, seconds_since_api_request
    quiet = seconds_since_api_request()
    if quiet is None or quiet >= GUIDE_QUIET_SECONDS:
        return 0.0
    if quiet > (datetime.utcnow() - since_start).total_seconds():
        return 0.0      # asked before this run began: not its burst
    wait = min(GUIDE_QUIET_SECONDS - quiet, GUIDE_QUIET_MAX_WAIT)
    logger.info(f"Guide download waits {wait:.0f}s: a provider was asked something {quiet:.0f}s ago "
                f"(a quiet spell of {GUIDE_QUIET_SECONDS}s after the sync, #709)")
    (sleep or pause)(wait)
    return wait


def _run_scheduled_sync():
    """Run sync for all active providers on schedule"""
    from services.sync import sync_provider
    from services.tagger import refresh_recently_added_tags
    from services.radarr import scan_radarr_library
    from services.tmdb import TMDBService
    from models.database import get_setting, log_activity
    from routers.sync import _after_sync
    nightly_started = datetime.utcnow()
    db = SessionLocal()
    try:
        from models.database import ListSubscription
        from routers.lists import refresh_list, _get_tmdb_service
        from services.tmdb import get_tmdb_token
        bearer = get_tmdb_token(db)
        trakt_cid = get_setting(db, "trakt_client_id") or ""
        tmdb = _get_tmdb_service(db)
        active_lists = db.query(ListSubscription).filter(ListSubscription.active == True).all()
        for lst in active_lists:
            try:
                items, store_stats = refresh_list(lst, db, bearer, trakt_cid, tmdb)
                if items:
                    stored = store_stats.get("stored", len(items)) if store_stats else len(items)
                    new_count = store_stats.get("new", 0) if store_stats else 0
                    removed_count = store_stats.get("removed", 0) if store_stats else 0
                    if new_count or removed_count:
                        log_activity(db, "list_fetch", f"Fetched '{lst.name}' — {stored} items (+{new_count} new, -{removed_count} removed)")
                    else:
                        log_activity(db, "list_fetch", f"Fetched '{lst.name}' — {stored} items (no changes)")
                    logger.info(f"List '{lst.name}' refreshed: {len(items)} items")
                else:
                    # Not a failure to warn about every night: a missing Trakt
                    # client ID was already said once, at WARNING (#160).
                    logger.info(f"List '{lst.name}': {lst.last_fetch_note}")
            except Exception as e:
                _rollback(db)
                logger.warning(f"Failed to refresh list '{lst.name}': {e}")
        db.commit()

        from routers.sync import _running_syncs, _cancel_flags, _notify_sync_progress, _sync_progress, _sync_lock
        from services.provider_activity import JobPause
        import threading
        # A sync is minutes of provider API calls; on a connection-limited
        # account that is enough to make the provider 509 a running recording.
        # One wait budget for the whole nightly run (sync and discovery). The
        # sync itself waits before its first provider call, once its run is
        # visible -- so a waiting nightly sync can be cancelled like any other.
        pause = JobPause(db, "the scheduled provider sync")
        # Only the ids: the syncs take hours, and a provider waiting its turn
        # holds no slot, so it can be deleted or switched off meanwhile (#517).
        provider_ids = [pid for (pid,) in db.query(Provider.id).filter(Provider.active == True).all()]
        for provider_id in provider_ids:
            # Respect the same running-guard the manual sync endpoint uses, so the
            # nightly run never starts a second concurrent sync for a provider a
            # user (or a previous nightly job) is already syncing. Check-and-set
            # atomically under _sync_lock to avoid a TOCTOU race.
            with _sync_lock:
                if provider_id in _running_syncs:
                    logger.info(f"Scheduled sync skipping provider {provider_id} — sync already running")
                    continue
                # Read it fresh under the slot lock delete_provider() also takes:
                # end the open transaction first so a delete committed by another
                # request is seen (nothing is pending between providers).
                db.commit()
                provider = db.query(Provider).filter(Provider.id == provider_id, Provider.active == True).first()
                if provider is None:
                    logger.info(f"Scheduled sync skipping provider {provider_id} — "
                                "deleted or switched off since the job started")
                    continue
                _running_syncs[provider.id] = True
            db_running = db.query(SyncRun).filter(
                SyncRun.provider_id == provider.id,
                SyncRun.status == "running",
            ).first()
            if db_running:
                logger.info(f"Scheduled sync skipping {provider.name} — sync already running (DB)")
                _running_syncs.pop(provider.id, None)
                continue

            logger.info(f"Scheduled sync starting for {provider.name}")
            cancel_event = threading.Event()
            _cancel_flags[provider.id] = cancel_event

            def progress_cb(phase, category, stats, _pid=provider.id, item_title=None, item_pos=None,
                            item_total=None, **kwargs):
                progress = dict(stats)
                if item_title:          # e.g. "Waiting for live TV ..." -- shown like a manual sync's
                    progress["item_title"] = item_title
                if item_pos and item_total:
                    progress["item_pos"] = item_pos
                    progress["item_total"] = item_total
                _notify_sync_progress(_pid, phase, category, progress)

            def cancel_check(_ev=cancel_event):
                return _ev.is_set()

            try:
                run = sync_provider(provider, "full", db, progress_callback=progress_cb, cancel_check=cancel_check,
                                    pause=pause)
                phase = "complete" if run.status == "completed" else "cancelled" if run.status == "cancelled" else "error"
                _notify_sync_progress(provider.id, phase, "", {})
                if run.status == "failed" or (run.status == "completed" and run.error_message):
                    # A provider that could not be read (#267) or a failed run is said, not only logged
                    log_activity(db, "vod_sync", f"Scheduled sync of {provider.name} "
                                 f"{'failed' if run.status == 'failed' else 'completed'} — {run.error_message}")
            except Exception as e:
                _rollback(db)
                logger.error(f"Scheduled sync failed for {provider.name}: {e}")
                log_activity(db, "sync", f"Scheduled sync failed for {provider.name}: {e}")
            finally:
                _running_syncs.pop(provider.id, None)
                _cancel_flags.pop(provider.id, None)
                _sync_progress.pop(provider.id, None)

        # The provider runs above read "completed" from here on while the rest
        # of the job runs for a long while yet: report them as finishing (#159).
        _after_sync["nightly"] = nightly_started
        pause.run_id = None     # later waits (discovery) belong to no sync run
        pause.provider = None   # ... and to no one provider: they wait for a recording on any (#923)

        # One Jellyfin library scan for both, the pipeline's below: a scan each
        # cancelled and restarted Jellyfin's, and the Sonarr tag push timed out.
        from services.jellyfin import library_scan_later
        with library_scan_later():
            logger.info("Scheduled Radarr scan starting")
            try:
                radarr_stats = scan_radarr_library(db)
                new_count = radarr_stats.get("new", 0) if radarr_stats else 0
                if new_count:
                    log_activity(db, "radarr_scan", f"Radarr scan — {new_count} new movie(s) imported")
                logger.info(f"Radarr scan complete: {radarr_stats}")
            except Exception as e:
                _rollback(db)
                logger.error(f"Radarr scan failed: {e}")
                log_activity(db, "radarr_scan", f"Radarr scan failed: {e}")

            logger.info("Scheduled Sonarr scan starting")
            try:
                from services.sonarr import scan_sonarr_library
                sonarr_stats = scan_sonarr_library(db)
                new_count = sonarr_stats.get("new", 0) if sonarr_stats else 0
                if new_count:
                    log_activity(db, "sonarr_scan", f"Sonarr scan — {new_count} new series imported")
                logger.info(f"Sonarr scan complete: {sonarr_stats}")
            except Exception as e:
                _rollback(db)
                logger.error(f"Sonarr scan failed: {e}")
                log_activity(db, "sonarr_scan", f"Sonarr scan failed: {e}")

        # Library folders Radarr/Sonarr don't know about: added as they are,
        # only when "add confident matches automatically" is on (#871)
        try:
            from services import untracked
            untracked.nightly(db)
        except Exception as e:
            _rollback(db)
            logger.error(f"Adding untracked library folders failed: {e}")

        logger.info("Refreshing recently added tags")
        try:
            refresh_recently_added_tags(db)
        except Exception as e:
            _rollback(db)
            logger.error(f"Tag refresh failed: {e}")

        # Run full Jellyfin pipeline: library scan → wait → push tags → refresh playlists → home config
        logger.info("Running Jellyfin pipeline (scan, tags, playlists)")
        pipeline_stats = {}
        try:
            from services.jellyfin import run_full_jellyfin_pipeline
            # The per-user pass below refreshes every playlist for every user;
            # letting the pipeline do it too meant each nightly run rebuilt the
            # same playlists twice.
            pipeline_stats = run_full_jellyfin_pipeline(db, log_prefix="Nightly sync",
                                                        refresh_playlists=False)
            tags_pushed = pipeline_stats.get("tags_pushed", 0)
            if tags_pushed:
                log_activity(db, "jellyfin_push", f"Jellyfin pipeline — {tags_pushed} tag(s) pushed")
            logger.info(f"Jellyfin pipeline complete: {pipeline_stats}")
        except Exception as e:
            _rollback(db)
            logger.error(f"Jellyfin pipeline failed: {e}")
            log_activity(db, "jellyfin_push", f"Jellyfin pipeline failed: {e}")

        try:
            bearer = get_tmdb_token(db)
            data_dir = get_setting(db, "data_dir", "/data")
            if bearer:
                tmdb = TMDBService(bearer, data_dir)
                tmdb.cleanup_cache()
        except Exception as e:
            _rollback(db)
            logger.error(f"TMDB cache cleanup failed: {e}")

        # Discover new provider content: VOD categories + Live TV groups.
        # New entries are stored disabled/non-whitelisted and the user gets a
        # persistent dashboard notice + activity feed events.
        logger.info("Discovering new provider categories and Live TV groups")
        try:
            from services.discovery import discover_new_provider_content
            pause()
            discovered = discover_new_provider_content(db, gentle=True)
            if discovered["vod_new"] or discovered["live_new"]:
                logger.info(f"Discovery: {len(discovered['vod_new'])} new VOD categories, {len(discovered['live_new'])} new Live TV groups")
        except Exception as e:
            _rollback(db)
            logger.error(f"Provider content discovery failed: {e}")

        # Live TV channels, as the Live TV page's channel sync reads them: an
        # event channel is named for the day's game, and the lineup carries
        # only today's events. After the group refresh, before the guide.
        live_channels_synced = []
        logger.info("Refreshing Live TV channels")
        try:
            from services.discovery import refresh_live_channels
            pause()
            live_channels_synced = refresh_live_channels(db, gentle=True)
        except Exception as e:
            _rollback(db)
            logger.error(f"Live TV channel refresh failed: {e}")

        # Sweep orphaned downloads (radarr/sonarr records no longer in Jellyfin).
        # Deliberately BEFORE the EPG sync: that ends by starting Jellyfin's guide
        # refresh, and reading the whole library while Jellyfin rewrites its
        # guide is exactly when the listing timed out (#27).
        # With the scan still running it waits for services.after_scan.
        logger.info("Sweeping orphaned downloads")
        try:
            from services.jellyfin import sweep_orphaned_downloads
            orphans = 0 if pipeline_stats.get("scan_still_running") else sweep_orphaned_downloads(db)
            if orphans:
                log_activity(db, "orphan_sweep", f"Removed {orphans} orphaned download(s) from DB")
        except Exception as e:
            _rollback(db)
            logger.error(f"Orphan sweep failed: {e}")

        # Watched state saved when a duplicate's same-folder copy was deleted,
        # for the kept copy's new item, if the worker gave up before Jellyfin
        # made it (#333). After the Jellyfin pipeline's scan.
        try:
            from services.duplicates import apply_pending_user_data
            apply_pending_user_data(db)
        except Exception as e:
            _rollback(db)
            logger.error(f"Carrying saved watched state over failed: {e}")

        wrong_new = 0   # films newly flagged as possibly the wrong one, by either check
        # Flag VOD movies that play a different film than their label (found
        # once Jellyfin has probed them on first play). Same slot as the sweep:
        # it reads the whole movie library.
        try:
            from services.wrong_match import check_runtime_mismatches
            found = check_runtime_mismatches(db)
            wrong_new += found.get("flagged") or 0
        except Exception as e:
            _rollback(db)
            logger.error(f"Wrong-match check failed: {e}")

        # EPG sync for Live TV providers + Jellyfin guide refresh
        logger.info("Syncing Live TV EPG data")
        try:
            from models.database import LiveChannel
            from routers.livetv import (_epg_provider_data, _run_epg_sync_background,
                                         live_tv_providers, refresh_jellyfin_guide_after_sync)
            from services.provider_activity import wait_for_recordings, EPG_WAIT_FOR_RECORDING_SECONDS
            epg_may_download = True
            live_providers = live_tv_providers(db)
            if not live_providers:
                logger.info("No Live TV provider — nothing to sync")
            epg_synced = False
            if live_providers:
                _quiet_before_guide(nightly_started)
            for lp in live_providers:
                all_channels = db.query(LiveChannel).filter(LiveChannel.provider_id == lp.id).all()
                if not all_channels:
                    continue
                provider_data = _epg_provider_data(lp, all_channels)
                logger.info(f"EPG sync for '{lp.name}': {len(all_channels)} channels "
                            f"({provider_data['enabled_count']} enabled)")
                # Only trigger the Jellyfin guide refresh if the sync actually
                # produced data — refreshing after a failed sync makes Jellyfin
                # re-ingest a draining/stale guide for nothing.
                # The guide download is a provider request like any other; with
                # recording protection on it waits for a running recording --
                # for a bounded time, then this night's download is skipped.
                if epg_may_download:
                    epg_may_download = wait_for_recordings(db, "the scheduled EPG sync",
                                                           max_seconds=EPG_WAIT_FOR_RECORDING_SECONDS)
                if not epg_may_download:
                    continue
                if _run_epg_sync_background(provider_data):
                    epg_synced = True

            # Jellyfin reads the new guide and the channels' new names, takes
            # in the lineup's new channels and tells the open clients: what
            # the Live TV page does after a channel sync.
            if epg_synced or live_channels_synced:
                refresh_jellyfin_guide_after_sync(db)
        except Exception as e:
            _rollback(db)
            logger.error(f"EPG sync failed: {e}")
        finally:
            # From here on the job asks no provider anything: a failed guide
            # download is retried while the rest of it runs.
            import routers.livetv as _livetv
            _livetv.nightly_guide_done_at = datetime.utcnow()

        # Sweep VOD DB records whose .strm files no longer exist on disk
        logger.info("Sweeping orphaned VOD records")
        try:
            from services.sync import sweep_orphaned_vod_records
            vod_orphans = sweep_orphaned_vod_records(db)
            if vod_orphans:
                log_activity(db, "vod_sweep", f"Removed {vod_orphans} orphaned VOD record(s) with missing files")
        except Exception as e:
            _rollback(db)
            logger.error(f"VOD sweep failed: {e}")

        # Possible wrong movies from what the provider itself says about each
        # stream (#309): no provider request, TMDB only for contradicted titles,
        # capped. After the guide, so it never delays the EPG.
        try:
            from services.stream_evidence import check_stream_evidence
            wrong_new += check_stream_evidence(db).get("flagged") or 0
        except Exception as e:
            _rollback(db)
            logger.error(f"Wrong-movie evidence check failed: {e}")
        if wrong_new:
            try:
                from services.wrong_match import tell_admins_new_suspects
                tell_admins_new_suspects(db, wrong_new)
            except Exception as e:
                _rollback(db)
                logger.error(f"Telling the admins about possible wrong movies failed: {e}")

        # Repair season-folder ownership on hybrid shows (no-op unless PUID set)
        try:
            from services.sync import repair_hybrid_ownership
            repair_hybrid_ownership(db)
        except Exception as e:
            _rollback(db)
            logger.error(f"Hybrid ownership repair failed: {e}")

        # Per-user: sync smartlist configs + write home configs
        logger.info("Syncing per-user playlists and home configs")
        try:
            from models.database import TentacleUser
            from services.smartlists import sync_smartlists, write_home_config, migrate_global_smartlists_to_user, refresh_smartlist_playlists, get_home_config
            # Nobody's playlists are rebuilt for an account deleted in Jellyfin.
            try:
                from services import gone_people
                from services.livetv_tuners import jellyfin_for
                jf = jellyfin_for(db)
                if jf is not None:
                    forgot = gone_people.forget_gone(db, jf.get("/Users") or [])
                    if forgot:
                        logger.info(f"[Nightly] Forgot {len(forgot)} person(s) no longer in Jellyfin: {', '.join(forgot)}")
            except Exception as e:
                _rollback(db)
                logger.warning(f"[Nightly] Checking for people removed from Jellyfin failed: {e}")
            users = db.query(TentacleUser).all()
            for user in users:
                try:
                    migrate_global_smartlists_to_user(db, user.id)
                    sync_smartlists(db, user_id=user.id)
                    stats = refresh_smartlist_playlists(db, user_id=user.id) or {}
                    # Reap duplicate Jellyfin playlists (same name as a managed
                    # playlist but not its canonical id). Older builds could
                    # recreate a playlist whenever the existence check timed
                    # out, so installs can carry dozens of duplicates that never
                    # go away on their own.
                    try:
                        from services.smartlists import cleanup_orphaned_playlists
                        dupes = cleanup_orphaned_playlists(db, user.id)
                        if dupes:
                            logger.info(f"[Nightly] Removed {dupes} duplicate playlist(s) for user {user.id}")
                    except Exception as e:
                        _rollback(db)
                        logger.warning(f"[Nightly] Duplicate playlist cleanup failed for user {user.id}: {e}")
                    write_home_config(db, user_id=user.id)
                    # Someone on the default home gets today's default
                    # (new sources, the admin's latest layout)
                    from services import default_home
                    if default_home.follows_default(get_home_config(db, user_id=user.id)):
                        default_home.apply_default(db, user, build=True)
                    logger.info(
                        f"[Nightly] Playlists rebuilt for user {user.id}: "
                        f"{stats.get('processed', 0)} processed, {stats.get('created', 0)} created, "
                        f"{stats.get('updated', 0)} updated, {stats.get('errors', 0)} errors"
                    )
                    counts = stats.get("item_counts") or {}
                    if counts:
                        detail = ", ".join(f"{n}={c}" for n, c in sorted(counts.items()))
                        logger.info(f"[Nightly] Playlist item counts (user {user.id}): {detail}")
                    if stats.get("errors"):
                        logger.warning(
                            f"[Nightly] {stats['errors']} playlist(s) failed for user {user.id} "
                            f"— see [SmartLists] lines above"
                        )
                except Exception as e:
                    _rollback(db)
                    logger.error(f"Per-user sync failed for user {user.id}: {e}")
            # Notify plugin to clear caches once at end
            try:
                from services.smartlists import _notify_jellyfin_plugin
                _notify_jellyfin_plugin(db)
            except Exception:
                pass
            logger.info(f"Per-user sync complete for {len(users)} user(s)")
        except Exception as e:
            _rollback(db)
            logger.error(f"Per-user sync failed: {e}")

        logger.info("Syncing playlist artwork")
        try:
            from routers.collections import sync_playlist_artwork
            sync_playlist_artwork(db)
        except Exception as e:
            _rollback(db)
            logger.error(f"Artwork sync failed: {e}")

        if pipeline_stats.get("scan_still_running"):
            try:
                from services import after_scan
                after_scan.finish(db)
            except Exception as e:
                _rollback(db)
                logger.error(f"Second look after Jellyfin's scan failed: {e}")

        logger.info("Scheduled sync complete")
    except Exception as e:
        _rollback(db)
        logger.error(f"Scheduled sync failed: {e}", exc_info=True)
        # Surface the failure in the activity feed so it isn't silently swallowed.
        try:
            log_activity(db, "sync", f"Scheduled nightly sync failed: {e}")
        except Exception:
            pass
    finally:
        _after_sync.pop("nightly", None)
        db.close()


# The provider renames its event channels for the day's games after the
# nightly job has read them: on 27 Oct 2026 the 3 am run (04:11) still got
# 26 Oct's names, the new ones came between 04:11 and 07:43, and 475 game
# channels showed yesterday's games all day. A second channel refresh at
# 08:00 (channel listings only, never a stream), then Jellyfin's guide.
MORNING_CHANNEL_REFRESH = (8, 0)
MORNING_CHANNEL_RETRY_SECONDS = 15 * 60


def run_morning_channel_refresh():
    """The nightly job's Live TV channel refresh and Jellyfin guide refresh,
    again in the morning. Stands aside as the nightly's does (a provider whose
    sync runs, a recording under recording protection); while the nightly job
    is still before its own guide step it tries again in 15 minutes."""
    from routers.livetv import _nightly_holds_guide, refresh_jellyfin_guide_after_sync
    from services.discovery import refresh_live_channels
    if _nightly_holds_guide():
        logger.info("[LiveTV] Morning channel refresh waits: the nightly job is reading the provider")
        schedule_once(run_morning_channel_refresh, MORNING_CHANNEL_RETRY_SECONDS, "morning_channel_refresh_retry")
        return
    hour, minute = MORNING_CHANNEL_REFRESH
    db = SessionLocal()
    try:
        if refresh_live_channels(db, gentle=True, run=f"{hour:02d}:{minute:02d}"):
            refresh_jellyfin_guide_after_sync(db)
    except Exception as e:
        _rollback(db)
        logger.error(f"Morning Live TV channel refresh failed: {e}")
    finally:
        db.close()


def run_native_playlist_refresh():
    """Periodic: re-query only native (genre/rating/year) playlists so they pick up
    items whose Jellyfin metadata arrived after the last full refresh — without waiting
    for the 3am sync. Reuses the incremental, add-before-remove refresh path (no-op when
    unchanged); tag-based playlists are excluded to avoid the tag-indexing race. Notifies
    both clients (web version + Android WebSocket) only when something actually changed."""
    db = SessionLocal()
    try:
        from services.smartlists import refresh_native_playlists, _notify_jellyfin_plugin
        result = refresh_native_playlists(db)
        # "changed" counts playlists whose contents actually moved. "updated"
        # counts every playlist visited — including the no-change ones — so
        # keying off it pushed a plugin + WebSocket notification every 15
        # minutes whether or not anything had happened.
        if result.get("changed", 0) or result.get("created", 0):
            _notify_jellyfin_plugin(db)
            logger.info(f"[Native refresh] genre/rating playlists updated: {result}")
    except Exception as e:
        logger.warning(f"[Native refresh] failed: {e}")
    finally:
        db.close()


def reschedule_main_sync(cron: str = None) -> bool:
    """(Re)schedule the daily sync from a 5-field cron string. Reads the
    sync_schedule setting when cron is None. Safe to call at runtime — the job is
    replaced in place, so schedule changes take effect without a restart."""
    from models.database import NON_EMPTY_DEFAULTS, get_setting
    default = NON_EMPTY_DEFAULTS["sync_schedule"]
    from_settings = cron is None
    if from_settings:
        db = SessionLocal()
        try:
            # Through get_setting: a stored blank or whitespace value reads as
            # the default. Read raw, "  " was truthy, failed the 5-field check
            # below, and no nightly job was scheduled at all (#157).
            cron = get_setting(db, "sync_schedule", default)
        finally:
            db.close()
    from services.sync_schedule import sync_trigger
    try:
        trigger = sync_trigger(cron)
    except ValueError as e:
        if not from_settings or cron == default:
            logger.warning(f"Invalid sync schedule '{cron}': {e}")
            return False
        # A stored value that is no schedule ("0 24 * * *", or "0 3 * * 7"
        # before #458) must not leave the install with no nightly job: run at
        # the default time and say so.
        logger.warning(f"Invalid sync schedule '{cron}' in settings ({e}) — using the default '{default}'")
        cron, trigger = default, sync_trigger(default)
    try:
        scheduler.add_job(run_scheduled_sync, trigger, id="main_sync", replace_existing=True,
                          misfire_grace_time=6 * 3600)
        logger.info(f"Sync scheduled: {cron}")
        return True
    except Exception as e:
        logger.warning(f"Could not schedule sync '{cron}': {e}")
        return False


def reschedule_music_reconcile(time_str: str = None) -> bool:
    """The music module's daily check, at the music_reconcile_time setting (HH:MM).
    The job itself does nothing while the module is off or Lidarr isn't set up."""
    from services.music.jobs import scheduled_reconcile
    from services.music.settings import DEFAULTS
    if time_str is None:
        from models.database import get_setting
        db = SessionLocal()
        try:
            time_str = get_setting(db, "music_reconcile_time", DEFAULTS["music_reconcile_time"])
        finally:
            db.close()
    try:
        hour, minute = (int(x) for x in (time_str or "").strip().split(":")[:2])
        assert 0 <= hour < 24 and 0 <= minute < 60
    except Exception:
        logger.warning(f"Invalid music check time '{time_str}' — using {DEFAULTS['music_reconcile_time']}")
        hour, minute = (int(x) for x in DEFAULTS["music_reconcile_time"].split(":"))
    scheduler.add_job(scheduled_reconcile, CronTrigger(hour=hour, minute=minute), id="music_reconcile",
                      replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=3600)
    logger.info(f"Music check scheduled: daily at {hour:02d}:{minute:02d}")
    return True


def _schedule_memory(scheduler) -> None:
    """Memory that finished threads freed goes back to the system (services/memory.py)."""
    from services import memory
    scheduler.add_job(memory.give_back, IntervalTrigger(minutes=memory.EVERY_MINUTES), id="memory",
                      replace_existing=True, max_instances=1, coalesce=True)


def schedule_once(fn, delay_seconds: int, job_id: str) -> None:
    """Run fn once, delay_seconds from now (replacing a pending run with the same id)."""
    from datetime import datetime, timedelta
    from apscheduler.triggers.date import DateTrigger
    scheduler.add_job(fn, DateTrigger(run_date=datetime.now() + timedelta(seconds=delay_seconds)),
                      id=job_id, replace_existing=True)


def get_schedule_info() -> dict:
    """Current sync schedule as a friendly time + the effective timezone + next run."""
    from datetime import datetime
    from models.database import NON_EMPTY_DEFAULTS, get_setting
    db = SessionLocal()
    try:
        cron = get_setting(db, "sync_schedule", NON_EMPTY_DEFAULTS["sync_schedule"])
    finally:
        db.close()
    from services.sync_schedule import sync_trigger
    try:
        sync_trigger(cron)
        usable = True
    except ValueError:
        # Startup runs the default instead (reschedule_main_sync)
        usable = False
    parts = cron.strip().split()
    time_str = "03:00"
    if usable and len(parts) >= 2:
        try:
            time_str = f"{int(parts[1]):02d}:{int(parts[0]):02d}"
        except Exception:
            pass
    tz = scheduler.timezone
    try:
        tz_abbr = datetime.now(tz).strftime("%Z")
    except Exception:
        tz_abbr = ""
    next_run_human = None
    try:
        job = scheduler.get_job("main_sync")
        if job and job.next_run_time:
            next_run_human = job.next_run_time.strftime("%a %b %-d, %-I:%M %p %Z")
    except Exception:
        pass
    return {
        "cron": cron,
        "usable": usable,
        "time": time_str,
        "timezone": str(tz),
        "timezone_abbr": tz_abbr,
        "next_run_human": next_run_human,
    }


def reschedule_youtube_index() -> bool:
    """(Re)schedule the YouTube check from its settings. Safe at runtime: a
    settings save calls it, so a change takes effect without a restart.

    Never at a fixed beat: the interval carries random jitter, and the first run
    lands at a random point of the first interval rather than at startup plus the
    interval. Removed entirely when background checks are off.
    """
    from services.youtube import traffic as yt_traffic
    from services.youtube.sync import run_youtube_sync
    from models.database import get_setting
    import random
    db = SessionLocal()
    try:
        enabled = get_setting(db, "youtube_background_checks", "true") != "false"
        minutes = yt_traffic.interval_minutes(
            get_setting(db, "youtube_index_interval_minutes", str(yt_traffic.DEFAULT_INTERVAL_MINUTES)))
    finally:
        db.close()
    if not enabled:
        try:
            scheduler.remove_job("youtube_index")
        except Exception:
            pass
        logger.info("YouTube background checks are off: channels refresh only on request")
        return False
    first = datetime.now() + timedelta(seconds=random.uniform(5 * 60, minutes * 60))
    scheduler.add_job(
        run_youtube_sync,
        IntervalTrigger(minutes=minutes, jitter=int(minutes * 60 * 0.2), start_date=first),
        id="youtube_index",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info(f"YouTube channel checks scheduled: about every {minutes} min (±20%), first at {first:%H:%M}")
    return True


def _resume_youtube_channels() -> None:
    from routers.youtube import resume_unfinished_channels
    try:
        resume_unfinished_channels()
    except Exception as e:
        logger.warning(f"[YouTube] Could not resume unfinished channels: {e}")


def _youtube_follows() -> None:
    """Everyone's YouTube blocked tags as their follows say (services/youtube/
    follows.py): also people made in Jellyfin since, who follow nothing."""
    from models.database import SessionLocal
    from services.youtube import follows
    db = SessionLocal()
    try:
        follows.apply_everyone(db)
        follows.drop_old_playlists(db)
    except Exception as e:
        logger.warning(f"[YouTube] Could not update who sees which channels: {e}")
    finally:
        db.close()


def _resume_provider_relinks() -> None:
    from services.provider_relink import resume_pending
    try:
        resume_pending()
    except Exception as e:
        logger.warning(f"[Relink] Could not resume a provider's .strm rewrite: {e}")


def _start_vod_route_relink() -> None:
    from services.provider_relink import start_vod_route_relink
    try:
        start_vod_route_relink()
    except Exception as e:
        logger.warning(f"[Relink] Could not start the VOD .strm rewrite: {e}")


def setup_scheduler(db):
    """Setup cron scheduler from settings"""
    reschedule_main_sync()

    # Keep native (genre/rating/year) playlists current between nightly syncs, so a
    # genre row fills in within minutes of its content getting Jellyfin metadata
    # instead of waiting until 3am. Cheap: incremental + no-op when nothing changed.
    scheduler.add_job(
        run_native_playlist_refresh,
        IntervalTrigger(minutes=15),
        id="native_playlist_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info("Native playlist refresh scheduled: every 15 min")

    # Download health: advance stall tracking every 5 min; auto-fix/auto-import
    # only act when their toggles are enabled (Health page, default off).
    from services.download_health import run_download_health_check
    scheduler.add_job(
        run_download_health_check,
        IntervalTrigger(minutes=5),
        id="download_health",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info("Download health check scheduled: every 5 min")

    # Problems go to the admin (a message in Jellyfin, Pushover if set up),
    # plain words to the family (services/admin_alerts.py).
    from services.admin_alerts import run_check as run_admin_alerts
    scheduler.add_job(
        run_admin_alerts,
        IntervalTrigger(minutes=10),
        id="admin_alerts",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now() + timedelta(minutes=3),
    )
    logger.info("Problem alerts for admins scheduled: every 10 min")

    # Release checks: why titles in Activity → Searching haven't downloaded.
    # A couple per run, only for titles searching 45+ min, each again after 12 h,
    # longer while the answer stays the same (arr_insight.next_check_in: an
    # interactive search queries every indexer).
    from services.arr_insight import run_auto_checks
    scheduler.add_job(
        run_auto_checks,
        IntervalTrigger(minutes=10),
        id="arr_release_checks",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info("Release checks for searching titles scheduled: every 10 min")

    _schedule_memory(scheduler)

    # Stream health: daily rotating-batch probe of VOD streams + recheck of
    # known-bad entries (auto-clears recovered streams).
    from services.stream_health import run_stream_health_sweep
    # At a fixed quiet hour, not "24 h after the container last started" -- that
    # put a burst of provider connections wherever the last restart happened to
    # fall, e.g. early afternoon, on top of live recordings. It still stands
    # aside if live TV is streaming when it fires (services/stream_health.py).
    scheduler.add_job(
        run_stream_health_sweep,
        CronTrigger(hour=4, minute=30),
        id="stream_health",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    logger.info("Stream health sweep scheduled: daily at 04:30")

    # The automatic duplicates rule (services/duplicates_auto.py, #872): off
    # unless the admin turns it on; the job does nothing while it is off.
    from services import duplicates_auto as _dup_rule
    scheduler.add_job(
        _dup_rule.run_scheduled,
        IntervalTrigger(minutes=_dup_rule.RUN_MINUTES, start_date=datetime.now() + timedelta(seconds=270)),
        id="duplicates_rule",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Provider health: every hour, one login on each provider's address in
    # use (no test stream, never while anything plays or records); a
    # confirmed failure shows on the dashboard and goes to Pushover
    # (services/provider_health.py). Once shortly after start, so the state is
    # fresh after a restart, unless the last check is under an hour old: then
    # the hourly run comes an hour after that one ("Check now" still runs).
    from services.provider_health import run_provider_health, next_due, MIN_GAP_SECONDS
    due = next_due(db)
    scheduler.add_job(
        run_provider_health,
        IntervalTrigger(hours=1, start_date=due) if due else IntervalTrigger(hours=1),
        id="provider_health",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    if due is None:
        schedule_once(run_provider_health, 120, "provider_health_first")
        logger.info("Provider health check scheduled: hourly")
    else:
        last = due - timedelta(seconds=MIN_GAP_SECONDS)
        logger.info(f"Provider health check scheduled: hourly; start-up check skipped "
                    f"(last check {last.strftime('%H:%M')}), next at {due.strftime('%H:%M')}")

    # A provider said down or refusing: "/" of its address (no login) every 5
    # minutes, and a check (a login) as soon as it answers again, so "back" shows
    # without waiting for the hourly check (services/provider_status.py).
    from services.provider_status import watch as watch_provider_status
    scheduler.add_job(
        watch_provider_status,
        IntervalTrigger(minutes=5),
        id="provider_status_watch",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Live TV guide: a nightly download that failed, or a feed that reaches
    # only a day or so ahead, left an empty guide until the next night. A
    # failed guide sync is tried again after 5, 15, 30 minutes, then hourly,
    # and a guide running out is synced again (routers.livetv.run_guide_top_up);
    # the check itself reads only the database. Its first run is 5 minutes
    # after start-up; the back-off after a failed download is kept in the
    # database, so a restart doesn't retry any sooner.
    from routers.livetv import run_guide_top_up, GUIDE_TOP_UP_EVERY
    scheduler.add_job(
        run_guide_top_up,
        IntervalTrigger(seconds=int(GUIDE_TOP_UP_EVERY.total_seconds())),
        id="guide_top_up",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info("Live TV guide retry and top-up scheduled: every 5 min (after a failed download: "
                "5, 15, 30 min, then hourly)")

    # Live TV channel names again at 08:00 (run_morning_channel_refresh)
    scheduler.add_job(
        run_morning_channel_refresh,
        CronTrigger(hour=MORNING_CHANNEL_REFRESH[0], minute=MORNING_CHANNEL_REFRESH[1]),
        id="morning_channel_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    logger.info("Live TV channel refresh scheduled: daily at 08:00 (after the nightly one)")

    # YouTube source: check enabled channels for new uploads and live streams.
    # The job checks the youtube_enabled setting itself, so the schedule can
    # stay in place whether or not the feature is turned on.
    reschedule_youtube_index()
    # A channel whose first index a restart cut short is picked up a minute
    # after start-up, background checks or not (#288).
    schedule_once(_resume_youtube_channels, 60, "youtube_resume_first_index")
    # Who sees which YouTube channels: soon after start-up (a migrated
    # install's channels become the admin's only), then hourly.
    from apscheduler.triggers.interval import IntervalTrigger as _Every
    scheduler.add_job(_youtube_follows, _Every(hours=1, start_date=datetime.now() + timedelta(seconds=30)),
                      id="youtube_follows", replace_existing=True)
    # A provider save's .strm rewrite a restart cut short (#149)
    schedule_once(_resume_provider_relinks, 60, "provider_relink_resume")
    # VOD through Tentacle (the default): existing .strm files move to the
    # /api/vod route (or back, for an install that opted out) without a sync
    schedule_once(_start_vod_route_relink, 90, "vod_route_relink")
    # Live TV per person: Tentacle keeps Jellyfin's tuners, tags and blocked
    # tags in line (services/livetv_tuners.py). Hourly catches people added
    # in Jellyfin; once after start-up moves an install off the old tuner.
    from services.livetv_tuners import enable as _livetv_enable, run_sync as _livetv_sync
    _livetv_enable()
    scheduler.add_job(
        _livetv_sync,
        IntervalTrigger(hours=1),
        kwargs={"reason": "hourly check", "check": True},
        id="livetv_setup",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    schedule_once(lambda: _livetv_sync("start-up"), 150, "livetv_setup_first")
    # Recording rules (services/recording_rules): what each would record, and
    # Jellyfin timers for the ones that record. Nothing to do without rules.
    from services.recording_rules import book as _rec_book
    scheduler.add_job(_rec_book.run_scan, IntervalTrigger(minutes=_rec_book.SCAN_MINUTES,
                                                          start_date=datetime.now() + timedelta(seconds=240)),
                      id="recording_rules", replace_existing=True, max_instances=1, coalesce=True)
    # Pictures for Live TV recordings (services/recording_art): a few finished
    # recordings per pass; the job checks its setting itself.
    from services.recording_art import job as _rec_art
    scheduler.add_job(_rec_art.run_scheduled, IntervalTrigger(minutes=_rec_art.PASS_MINUTES,
                                                              start_date=datetime.now() + timedelta(seconds=300)),
                      id="recording_art", replace_existing=True, max_instances=1, coalesce=True)
    # ... and the ones still recording: a picture within a minute or two, a
    # frame from the part written so far (one Jellyfin call when none records).
    scheduler.add_job(_rec_art.run_live_scheduled, IntervalTrigger(minutes=_rec_art.LIVE_MINUTES,
                                                                   start_date=datetime.now() + timedelta(seconds=90)),
                      id="recording_art_live", replace_existing=True, max_instances=1, coalesce=True)
    # After a Live TV recording (services/recording_check, #869): its clock
    # (a re-dial with another clock: copied with continuous timestamps) and
    # its PremiereDate, once per finished recording, through the plugin.
    from services import recording_check as _rec_check
    scheduler.add_job(_rec_check.run_scheduled, IntervalTrigger(minutes=_rec_check.PASS_MINUTES,
                                                                start_date=datetime.now() + timedelta(seconds=360)),
                      id="recording_check", replace_existing=True, max_instances=1, coalesce=True)
    # The recordings space limit (services/recording_space, #868): reads
    # Jellyfin's recordings for the Recordings page's total; deletes only
    # once an admin set a limit.
    from services import recording_space as _rec_space
    scheduler.add_job(_rec_space.run_scheduled, IntervalTrigger(minutes=_rec_space.PASS_MINUTES,
                                                                start_date=datetime.now() + timedelta(seconds=420)),
                      id="recording_space", replace_existing=True, max_instances=1, coalesce=True)
    # Save offline's MP4s on the server (services/offline_convert): ones left
    # from before a restart are deleted hours after they last changed.
    # Downloaded titles that arrived: their subtitles read from disk (services/subtitles.py)
    from services import subtitles as _subs
    scheduler.add_job(_subs.queue_added_job, IntervalTrigger(minutes=30), id="subtitles_added",
                      replace_existing=True, max_instances=1, coalesce=True)
    # "Add to my favourites too" (#956): titles that arrived from a stream or
    # a download become favourites (services/pending_favourites; free while none wait)
    from services import pending_favourites as _pfav
    scheduler.add_job(_pfav.run_scheduled, IntervalTrigger(minutes=_pfav.EVERY_MINUTES,
                                                           start_date=datetime.now() + timedelta(seconds=120)),
                      id="pending_favourites", replace_existing=True, max_instances=1, coalesce=True)
    # Skip intro: rows and fingerprints of items Jellyfin no longer has (services/segments.prune, #1016)
    from services import segments as _seg
    scheduler.add_job(_seg.prune_job, IntervalTrigger(days=7, start_date=datetime.now() + timedelta(hours=1)),
                      id="segments_prune", replace_existing=True, max_instances=1, coalesce=True)
    # New intros and ad breaks Jellyfin didn't hear about yet (restarting, busy): services/segments.tell_jellyfin
    scheduler.add_job(_seg.retell_job, IntervalTrigger(minutes=_seg.RETELL_MINUTES,
                                                       start_date=datetime.now() + timedelta(seconds=150)),
                      id="segments_retell", replace_existing=True, max_instances=1, coalesce=True)
    # Skip ad break: rows of recordings Jellyfin no longer has, their ads kept (services/ad_breaks.prune, #875)
    from services import ad_breaks as _ads
    scheduler.add_job(_ads.prune_job, IntervalTrigger(days=7, start_date=datetime.now() + timedelta(hours=2)),
                      id="ad_breaks_prune", replace_existing=True, max_instances=1, coalesce=True)
    from services import offline_convert as _offline_convert
    scheduler.add_job(_offline_convert.sweep_left_files, IntervalTrigger(minutes=_offline_convert.SWEEP_MINUTES,
                                                                         start_date=datetime.now() + timedelta(seconds=600)),
                      id="offline_sweep", replace_existing=True, max_instances=1, coalesce=True)
    # Save offline requests nobody came back for (services/offline_saves)
    from services import offline_saves as _offline_saves
    scheduler.add_job(_offline_saves.sweep, IntervalTrigger(minutes=_offline_convert.SWEEP_MINUTES,
                                                            start_date=datetime.now() + timedelta(seconds=660)),
                      id="offline_saves_sweep", replace_existing=True, max_instances=1, coalesce=True)
    # Live TV channel logos (services/channel_logos): the fallback chain and
    # the logo cache, a few logos checked per pass.
    from services import channel_logos as _logos
    scheduler.add_job(_logos.run_scheduled, IntervalTrigger(minutes=_logos.PASS_MINUTES,
                                                            start_date=datetime.now() + timedelta(seconds=420)),
                      id="channel_logos", replace_existing=True, max_instances=1, coalesce=True)
    # Logos in the household's artwork language for titles Jellyfin already
    # has (services/artwork_check.py, #888), a few titles per pass.
    from services import artwork_check as _artwork
    scheduler.add_job(_artwork.run_scheduled, IntervalTrigger(minutes=_artwork.PASS_MINUTES,
                                                              start_date=datetime.now() + timedelta(seconds=540)),
                      id="artwork_check", replace_existing=True, max_instances=1, coalesce=True)
    # A TMDB trailer for titles Jellyfin has none for (services/trailer_check.py,
    # #933), a few titles per pass.
    from services import trailer_check as _trailers
    scheduler.add_job(_trailers.run_scheduled, IntervalTrigger(minutes=_trailers.PASS_MINUTES,
                                                               start_date=datetime.now() + timedelta(seconds=600)),
                      id="trailer_check", replace_existing=True, max_instances=1, coalesce=True)
    # IMDb and Rotten Tomatoes scores (services/ratings.py): the .nfo rating
    # is IMDb's, not TMDB's; a few hundred titles per pass.
    from services import ratings as _ratings
    scheduler.add_job(_ratings.run_scheduled, IntervalTrigger(minutes=_ratings.PASS_MINUTES,
                                                              start_date=datetime.now() + timedelta(seconds=660)),
                      id="ratings_check", replace_existing=True, max_instances=1, coalesce=True)
    # The welcome's "You now have access to N movies, N TV shows and N live TV
    # channels" for everyone it is still due for, kept counted (services/welcome.py).
    # Backup & restore (services/backup.py, #870): the setup (categories,
    # channels, home rows, playlists, lists, recording rules) saved daily at
    # 02:30 in /data/backups, the last 14 kept.
    from services import backup as _backup
    scheduler.add_job(_backup.run_scheduled, CronTrigger(hour=2, minute=30), id="setup_backup",
                      replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=6 * 3600)
    from services.welcome import warm_everyone_due as _welcome_counts
    scheduler.add_job(_welcome_counts, IntervalTrigger(hours=1, start_date=datetime.now() + timedelta(seconds=180)),
                      id="welcome_counts", replace_existing=True, max_instances=1, coalesce=True)
    # Music module: the daily reconcile (checks the setting itself when it runs),
    # and any request a restart interrupted before its pin and search.
    reschedule_music_reconcile()
    from services.music.jobs import resume_requests
    resume_requests()
    from services.youtube import traffic as _yt_traffic
    scheduler.add_job(
        _yt_traffic.hourly_report,
        IntervalTrigger(hours=1),
        id="youtube_traffic_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

logging.basicConfig(level=logging.INFO)
from services.log_redaction import install as _install_log_redaction
_install_log_redaction()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Tentacle starting up...")
    create_tables()
    db = SessionLocal()
    try:
        seed_defaults(db)

        stuck_runs = db.query(SyncRun).filter(SyncRun.status == "running").all()
        for run in stuck_runs:
            run.status = "failed"
            run.error_message = "Interrupted by container restart"
            run.completed_at = datetime.utcnow()
            if run.started_at:
                run.duration_seconds = int((run.completed_at - run.started_at).total_seconds())
        if stuck_runs:
            db.commit()
            logger.info(f"Cleaned up {len(stuck_runs)} stuck sync run(s) from previous restart")

        setup_scheduler(db)

        # The household's artwork language (#888): an admin's pick at once,
        # Jellyfin's server language as soon as Jellyfin answers (a thread:
        # start-up never waits on Jellyfin)
        try:
            from services import artwork_language as _artwork_language
            _artwork_language.start(db)
        except Exception as e:
            logger.warning(f"Artwork language not read: {e}")

        # One-time migration: move global smartlists to per-user directories
        from models.database import get_setting, TentacleUser as _TU
        from services.smartlists import migrate_global_smartlists_to_user
        for _u in db.query(_TU).all():
            try:
                migrate_global_smartlists_to_user(db, _u.id)
            except Exception as e:
                logger.warning(f"SmartLists migration failed for {_u.display_name}: {e}")

        # Once: homes still on the old starter rows (Jellyfin's own sections)
        # follow the default home from now on; nobody's own layout is touched
        try:
            from services import default_home
            if default_home.migrate_existing_homes(db):
                default_home.apply_to_followers_soon("homes moved to the default")
        except Exception as e:
            logger.warning(f"Default home migration failed: {e}")

        # Once: Jellyfin's home sections leave every home; Continue Watching,
        # On Now and Recordings are Tentacle's own rows (2026-10-26)
        try:
            from services import home_rows
            home_rows.migrate_homes(db)
        except Exception as e:
            logger.warning(f"Home rows migration failed: {e}")

        # Once: the downloads made before the admins' download history existed
        try:
            from services import download_history
            download_history.backfill_once(db)
        except Exception as e:
            db.rollback()
            logger.warning(f"Download history backfill failed: {e}")

        # "Ready to watch" messages that waited for Jellyfin when Tentacle stopped
        try:
            from services import late_imports
            late_imports.resume(db)
        except Exception as e:
            db.rollback()
            logger.warning(f"Waiting downloads not picked up: {e}")

        # Everyone but admins locks after a few wrong passwords (Jellyfin's
        # default never does), once Jellyfin answers
        if get_setting(db, "jellyfin_url"):
            from services import person_access
            person_access.ensure_lockout_soon()

        # Validate Jellyfin connection
        jf_url = get_setting(db, "jellyfin_url")
        jf_key = get_setting(db, "jellyfin_api_key")
        jf_uid = get_setting(db, "jellyfin_user_id", "")
        if jf_url and jf_key:
            from services.jellyfin import JellyfinService
            jf = JellyfinService(jf_url, jf_key, jf_uid)
            if not jf.test_connection():
                logger.warning("[Startup] Jellyfin API key is invalid — tagging via API will fail. Update in Settings → Connections.")
            else:
                logger.info("[Startup] Jellyfin connection OK")
    finally:
        db.close()

    from services.logstream import setup_sse_logging
    setup_sse_logging()

    scheduler.start()
    # Live TV: the background stream checker (one channel at a time, only
    # while nobody watches or records; any stream open pre-empts it).
    from services import livetv_checker
    livetv_checker.start()
    # Live updates: Radarr/Sonarr queue changes reach open screens (services/live_updates.py)
    from services import live_updates
    live_updates.start()
    from services import provider_status
    provider_status.start()
    # Subtitles got ready ahead of time, one title at a time (services/subtitles.py)
    from services import subtitles as _subtitles
    _subtitles.start()
    # Skip intro / Skip credits found ahead of time (services/segments.py)
    from services import segments as _segments
    _segments.start()
    # Skip ad break: the ad breaks in finished Live TV recordings (services/ad_breaks.py, #875)
    from services import ad_breaks as _ad_breaks
    _ad_breaks.start()
    # Save offline: copies the server makes first, picked up after a restart
    from services import offline_saves as _offline_saves
    _offline_saves.start()
    # An image without a release stamp asks GitHub which release it follows
    from services import versions
    versions.derive_in_background(BUILD_COMMIT)
    logger.info("Tentacle ready")
    yield
    from services import multiview
    await multiview.close_all()
    live_updates.stop()
    livetv_checker.stop()
    scheduler.shutdown(wait=False)
    logger.info("Tentacle shutting down")


app = FastAPI(
    title="Tentacle",
    description="Unified media library manager",
    version="1.0.0",
    lifespan=lifespan
)

def _build_cors_origins() -> list[str]:
    """Allowlist of browser origins permitted to call the API.

    Restricts CORS from the previous wildcard to: the configured Jellyfin origin
    (the web plugin runs inside Jellyfin's page), the dashboard's own external
    host if set, and localhost for local dev. The Jellyfin plugin and Android TV
    app call the API server-to-server (no browser Origin / CORS preflight), so
    they are unaffected. allow_credentials stays False, so this is purely about
    which web origins' JS may read responses.
    """
    from urllib.parse import urlparse
    origins: set[str] = {
        "http://localhost:8888",
        "http://127.0.0.1:8888",
    }
    try:
        db = SessionLocal()
        try:
            from models.database import get_setting
            for key in ("jellyfin_url", "youtube_base_url", "external_url", "hdhr_base_url"):
                val = (get_setting(db, key, "") or "").strip().rstrip("/")
                if not val:
                    continue
                p = urlparse(val)
                if p.scheme and p.netloc:
                    origins.add(f"{p.scheme}://{p.netloc}")
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Could not build CORS allowlist from settings: {e}")
    return sorted(origins)


app.add_middleware(
    CORSMiddleware,
    allow_origins=_build_cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router.router)
app.include_router(settings.router)
app.include_router(settings.plugin_router)
app.include_router(providers.router)
app.include_router(sync_router.router)
app.include_router(library.router)
app.include_router(duplicates.router)
app.include_router(lists_router.router)
app.include_router(widget.router)
app.include_router(radarr_router.router)
app.include_router(radarr_router.webhook_router)
app.include_router(sonarr_router.router)
app.include_router(sonarr_router.webhook_router)
app.include_router(tags_router.router)
app.include_router(collections_router.router)
app.include_router(smartlists_router.router)
app.include_router(discover_router.router)
from routers import similar as similar_router  # noqa: E402
app.include_router(similar_router.router)
app.include_router(activity_router.router)
app.include_router(livetv_router.router)
from routers import my_livetv as my_livetv_router
app.include_router(my_livetv_router.router)
from routers import my_youtube as my_youtube_router
app.include_router(my_youtube_router.router)
from routers import recordings as recordings_router  # noqa: E402
app.include_router(recordings_router.router)
from routers import multiview as multiview_router  # noqa: E402
app.include_router(multiview_router.router)
from routers import catchup as catchup_router  # noqa: E402
app.include_router(catchup_router.router)
from routers import livetv_checker as livetv_checker_router
app.include_router(livetv_checker_router.router)
from routers import livetv_catalog as livetv_catalog_router
app.include_router(livetv_catalog_router.router)
app.include_router(livetv_catalog_router.stream_router)
from routers import provider_new as provider_new_router
app.include_router(provider_new_router.router)
from routers import family as family_router
app.include_router(family_router.router)
app.include_router(family_router.tv_router)
# A refused tuner open answers 503 with no body: Jellyfin's tuner copies any
# body as if it were the stream (#140).
app.add_exception_handler(livetv_router._TunerRefusal, livetv_router.tuner_refusal_handler)
from routers import vod as vod_router
from routers import offline as offline_router
app.include_router(vod_router.router)
app.include_router(offline_router.router)
from routers import subtitles as subtitles_router  # noqa: E402
app.include_router(subtitles_router.router)
# A VOD range ended on purpose (a seek) closes its connection through an
# exception uvicorn would log as a crash (#285).
logging.getLogger("uvicorn.error").addFilter(vod_router.EarlyRangeEndFilter())
app.include_router(notifications_router.router)
from routers import updates as updates_router  # noqa: E402
app.include_router(updates_router.router)
from routers import about as about_router  # noqa: E402
app.include_router(about_router.router)
from routers import backup as backup_router  # noqa: E402
app.include_router(backup_router.router)
app.include_router(health_router.router)
app.include_router(youtube_router.router)
app.include_router(music_router.router)
app.include_router(music_router.webhook_router)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse("static/favicon.ico")


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    # Served from root (not /static) so the service worker gets root scope and
    # can control SPA navigations. Service-Worker-Allowed pins the scope to "/".
    return FileResponse(
        "static/sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


class NoCacheStatic:
    """Dashboard assets are never cached (a stale pages.js after an update
    looks like a bug).

    Pure ASGI on purpose, NOT `@app.middleware("http")`: Starlette's
    BaseHTTPMiddleware wraps every response -- the live-TV and VOD streams
    included -- in a second task group and a memory stream, after which a
    client that hangs up is no longer delivered to the stream's generator
    as a cancellation (its `finally` runs whenever the garbage collector
    gets to it) and `request.is_disconnected()` cannot see the socket at
    all. Measured on the QA stack: a departed VOD player's connection slot
    was freed in 3 s on one trial in six and 15-50 s on the others."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/static/"):
            await self.app(scope, receive, send)
            return

        async def send_no_cache(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                headers["Pragma"] = "no-cache"
                headers["Expires"] = "0"
            await send(message)

        await self.app(scope, receive, send_no_cache)


app.add_middleware(NoCacheStatic)


# Stamped into the image by CI. Without it "which version am I running?" had
# no answer at all — a container that looks up to date but is not is
# indistinguishable from a bug, and both present as a feature simply not
# being there.
BUILD_COMMIT = (os.environ.get("TENTACLE_COMMIT") or "").strip() or "unknown"
BUILD_DATE = (os.environ.get("TENTACLE_BUILD_DATE") or "").strip() or "unknown"
# The release version ("v1.23.0", or "v1.23.0+3" for a build of main 3
# commits after it): services/versions.py.


@app.get("/api/health")
def health():
    return {"status": "ok", "commit": BUILD_COMMIT, "built": BUILD_DATE}


@app.get("/api/provider-status")
def provider_status():
    """For a monitor (rmnk): 200 {"status": "ok"}, or 503 {"status":
    "failing", "since", "checked_at", "problems": [reason, ...]} while the
    hourly check finds a provider failing. Unauthenticated like /api/version,
    so it carries no provider names, URLs or logins."""
    from services.provider_health import public_status
    db = SessionLocal()
    try:
        code, body = public_status(db)
    finally:
        db.close()
    return JSONResponse(body, status_code=code)


def code_drift(manifest_path: str = ".build-manifest") -> dict:
    """Compare the files being executed against the image's own fingerprint.

    None when there is no manifest (a dev checkout). Otherwise which files
    differ from the build and which are missing — the signature of a bind
    mount of a modified checkout over /app. An install can report the right
    version and run the wrong code at the same time; this is how it says so.
    """
    import hashlib
    path = Path(manifest_path)
    if not path.exists():
        return None
    modified, missing = [], []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0], parts[1].strip()
        f = Path(name)
        if not f.exists():
            missing.append(name)
            continue
        if hashlib.sha256(f.read_bytes()).hexdigest() != digest:
            modified.append(name)
    return {"matches": not modified and not missing, "modified": modified, "missing": missing}


@app.get("/api/version")
def version():
    """What this container is. Unauthenticated on purpose: it is the first
    thing to check when something is missing, and needing to log in to find
    out you are on an old build is the wrong way round. Reports no
    configuration and no data — a version, a commit, a date, and which API
    paths exist."""
    from services import versions
    return {
        # None when the image has no stamp and GitHub hasn't said (yet).
        "version": versions.current(),
        "commit": BUILD_COMMIT,
        "built": BUILD_DATE,
        "assets": _asset_version(),
        # Whether the code running is the code the image was built with.
        "code": code_drift(),
        "endpoints": sorted({
            r.path for r in app.routes
            if getattr(r, "path", "").startswith("/api/") and "{" not in getattr(r, "path", "")
        }),
    }


@app.api_route("/api/{full_path:path}",
               methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def api_not_found(full_path: str, request: Request):
    """Answer unknown /api paths properly instead of letting the SPA catch them.

    The catch-all below serves index.html and is GET-only, so an unknown API
    path used to answer a GET with the HTML page and anything else with
    "Method Not Allowed" — which is what a browser showed when the dashboard
    called an endpoint its backend did not have yet. The method was never the
    problem, and the message sent people looking in the wrong place entirely.

    Declared after every router, so real routes still win; only paths nothing
    claimed reach here.
    """
    raise HTTPException(
        status_code=404,
        detail=(f"No such endpoint: {request.method} /api/{full_path}. "
                f"If this page is newer than the Tentacle it is talking to, "
                f"pull the latest image and restart the container."),
    )


# The dashboard's JS is referenced as app.js?v=N, and browsers cache it on that
# URL. The number used to be edited by hand, which meant remembering on every
# change — and forgetting sent users a mix of new HTML and months-old
# JavaScript, where the page simply lacks whatever was added. Derived from the
# files now, so it cannot fall out of step with them.
_ASSET_FILES = ("static/js/app.js", "static/js/pages.js", "static/js/sources.js", "static/js/music.js")
_index_cache: dict = {"key": None, "html": None}


def _asset_version() -> str:
    """Short digest of the front-end scripts, plus their sizes as a cheap key."""
    import hashlib
    h = hashlib.sha256()
    for name in _ASSET_FILES:
        try:
            h.update(Path(name).read_bytes())
        except OSError:
            h.update(name.encode())
    return h.hexdigest()[:12]


def _index_html() -> str:
    """index.html with ?v= rewritten to match what the scripts actually contain.

    Recomputed when a script's (or index.html's) modified time or size changes,
    so editing one during development takes effect without a restart.
    """
    key = []
    for name in _ASSET_FILES + ("static/index.html",):
        try:
            st = Path(name).stat()
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    key = tuple(key)
    if _index_cache["key"] != key:
        html = Path("static/index.html").read_text(encoding="utf-8")
        _index_cache["html"] = re.sub(r"\?v=[\w.]+", f"?v={_asset_version()}", html)
        _index_cache["key"] = key
    return _index_cache["html"]


@app.get("/{full_path:path}")
async def serve_frontend(full_path: str):
    # The dashboard, or with a web app build present the web app at / and
    # the dashboard at /settings/ (services/web_app.py).
    from services import web_app
    return web_app.respond(full_path, _index_html)


@app.exception_handler(TMDBConnectionError)
async def _tmdb_unreachable(request: Request, exc: TMDBConnectionError):
    # TMDB down at the connection level (DNS, refused, reset) where a route
    # doesn't handle it itself, e.g. a Discover detail or genre page (#273):
    # say so, instead of a bare 500 with a traceback.
    logger.warning(f"{request.method} {request.url.path}: {exc}")
    return JSONResponse(status_code=503, content={"detail": "TMDB could not be reached. Try again later."})


@app.exception_handler(RequestValidationError)
async def _refused_body(request: Request, exc: RequestValidationError):
    # FastAPI's own answer repeats the refused value. NaN, Infinity or half an
    # emoji can't be written as JSON, so that 422 became a 500 with a traceback.
    return JSONResponse(status_code=422, content={"detail": [
        {"type": e["type"], "loc": [str(p).encode("utf-8", "replace").decode() if isinstance(p, str) else p
                                    for p in e["loc"]], "msg": e["msg"]} for e in exc.errors()]})

@app.exception_handler(UnicodeEncodeError)
async def _half_a_character(request: Request, exc: UnicodeEncodeError):
    # Half an emoji ("\\ud83d") inside a free-form body: nothing can store it.
    if exc.reason == "surrogates not allowed":
        return JSONResponse(status_code=400, content={"detail": "The text contains a broken character"})
    return await global_exception_handler(request, exc)

@app.exception_handler(OverflowError)
async def _id_out_of_range(request: Request, exc: OverflowError):
    # FastAPI accepts an int of any size in a path or query; SQLite refuses to
    # bind one above 2**63-1. Such an id can't exist: answer like any unknown id
    # (#286) instead of a 500 with a traceback. Any other overflow is a real bug.
    if "too large to convert to SQLite" in str(exc):
        return JSONResponse(status_code=404, content={"detail": "Not found"})
    return await global_exception_handler(request, exc)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    # Log the full detail server-side, but return a generic message to the client
    # so internal paths, library/version info, or secrets in exception text aren't
    # leaked to callers.
    from routers.vod import is_early_range_end
    if is_early_range_end(exc):
        # A VOD range ended on purpose below its Content-Length (a seek);
        # the server closes that connection, which is the point (#285).
        logger.debug(f"{request.method} {request.url.path}: range ended early on purpose; connection closed")
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})
    logger.error(f"Unhandled exception on {request.method} {request.url.path}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"}
    )