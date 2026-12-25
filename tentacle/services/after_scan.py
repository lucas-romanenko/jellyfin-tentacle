"""The nightly job's second look, once Jellyfin's library scan has ended.

The job starts a scan and gives it two minutes. On a big library the scan takes
far longer (23 to 28 minutes on a live one with 21,000 films), so the tags,
playlists and the clean-up of removed downloads worked from a library Jellyfin
was still reading: a download it hadn't reached yet waited for the next night,
and the listing the clean-up needs timed out every night.
"""
import logging
import time

logger = logging.getLogger(__name__)

POLL_SECONDS = 30
WAIT_MAX_SECONDS = 3 * 3600


def finish(db) -> bool:
    """Wait for the scan, then tags, clean-up and playlists again. False when
    Jellyfin was still busy after WAIT_MAX_SECONDS: nothing is done then."""
    from models.database import TentacleUser, get_setting, log_activity
    from services.jellyfin import JellyfinService, push_tags_to_jellyfin, sweep_orphaned_downloads
    from services.smartlists import _notify_jellyfin_plugin, refresh_smartlist_playlists
    url, key = get_setting(db, "jellyfin_url"), get_setting(db, "jellyfin_api_key")
    if not url or not key:
        return False
    jf = JellyfinService(url, key, get_setting(db, "jellyfin_user_id", ""))
    db.commit()     # no open transaction while waiting
    logger.info("[After scan] Waiting for Jellyfin's library scan to end")
    deadline = time.monotonic() + WAIT_MAX_SECONDS
    # The guide refresh as well: listings time out during either
    while jf.running_library_tasks():
        if time.monotonic() >= deadline:
            logger.warning("[After scan] Jellyfin is still busy: left to the next nightly run")
            return False
        time.sleep(POLL_SECONDS)

    def step(what, fn):
        try:
            return fn()
        except Exception as e:
            db.rollback()
            logger.error(f"[After scan] {what} failed: {e}")

    step("Tag push", lambda: push_tags_to_jellyfin(db, "After scan"))
    orphans = step("Orphan sweep", lambda: sweep_orphaned_downloads(db))
    if orphans:
        log_activity(db, "orphan_sweep", f"Removed {orphans} orphaned download(s) from DB")
    for (user_id,) in db.query(TentacleUser.id).all():
        step(f"Playlists of user {user_id}", lambda: refresh_smartlist_playlists(db, user_id=user_id))
    step("Telling the plugin", lambda: _notify_jellyfin_plugin(db))
    logger.info("[After scan] Done")
    return True
