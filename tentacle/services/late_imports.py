"""Downloads Jellyfin hadn't listed yet when their webhook gave up looking.

After an import the webhook looks for the title in Jellyfin five times, over
2.5 minutes, then left its tags and playlists to the nightly sync. On a big
library Jellyfin's scan takes far longer than that (25 to 33 minutes on a live
one with 21,000 films), so whether a download reached "Downloaded Movies" in
minutes or the next morning depended on where the scan happened to be.

Such a title is noted here instead, and one thread looks again until Jellyfin
lists it: then it gets its tags and goes into its playlists, as the webhook
would have done. In memory only: after a restart, or past LOOK_MAX_SECONDS, the
nightly sync picks it up as before.

The "ready to watch" message waits with it: sent when the webhook gave up, it
came 4 to 44 minutes before the film could be found, and nobody was told when
it could. It is stored (a setting per title), so a restart doesn't lose it.
"""
import functools
import json
import logging
import re
import threading
import time

logger = logging.getLogger(__name__)

# Each look is at most one full Jellyfin listing per media type, however many
# titles wait. The limit covers a scan already running plus the one that follows it.
LOOK_EVERY_SECONDS = 120
LOOK_MAX_SECONDS = 3 * 3600

_lock = threading.Lock()
_waiting: "dict[tuple, dict]" = {}      # (media_type, tmdb_id) -> {"title", "until"}
_worker = None


def wait_for(media_type: str, tmdb_id: int, title: str) -> None:
    """Keep looking for this download ("movie" or "series") in Jellyfin."""
    global _worker
    with _lock:
        _waiting[(media_type, int(tmdb_id))] = {"title": title, "until": time.monotonic() + LOOK_MAX_SECONDS}
        if _worker is None:
            _worker = threading.Thread(target=_run, daemon=True, name="late-imports")
            _worker.start()


def _notice_key(media_type: str, tmdb_id: int) -> str:
    return f"late_notice:{media_type}:{tmdb_id}"


def tell_when_there(db, media_type: str, tmdb_id: int, title: str, message: str) -> None:
    """The requesters get this message once Jellyfin has the title, not now.
    A later episode of a show that still waits joins the message there is."""
    from models.database import get_setting, set_setting
    key = _notice_key(media_type, int(tmdb_id))
    if media_type == "series" and get_setting(db, key):
        message = f"New episodes of {title} have completed and are ready to watch"
    set_setting(db, key, json.dumps({"title": title, "message": message}))


def _take_notice(db, media_type: str, tmdb_id: int) -> "dict | None":
    """The stored message, taken out with the caller's next commit."""
    from models.database import Setting
    row = db.query(Setting).filter(Setting.key == _notice_key(media_type, tmdb_id)).first()
    if row is None:
        return None
    db.delete(row)
    try:
        return json.loads(row.value)
    except (TypeError, ValueError):
        return None


def _tell(db, media_type: str, tmdb_id: int) -> None:
    from models.database import Movie, Series, notify_requesters
    notice = _take_notice(db, media_type, tmdb_id)
    if notice:
        model = Movie if media_type == "movie" else Series
        row = db.query(model).filter(model.tmdb_id == tmdb_id).first()
        notify_requesters(db, tmdb_id, media_type, notice["title"], notice["message"],
                          row and row.poster_path, row and row.jellyfin_item_id)
    db.commit()


def _give_up(media_type: str, tmdb_id: int) -> None:
    """Not found for hours, so more likely listed in a way Tentacle can't match
    than still missing: the message goes out."""
    from models.database import SessionLocal
    db = SessionLocal()
    try:
        _tell(db, media_type, tmdb_id)
    finally:
        db.close()


def resume(db) -> None:
    """At startup: go on looking for the titles whose message still waits."""
    from models.database import Setting
    for row in db.query(Setting).filter(Setting.key.like("late_notice:%")).all():
        try:
            _, media_type, tmdb_id = row.key.split(":")
            wait_for(media_type, int(tmdb_id), json.loads(row.value)["title"])
        except (KeyError, TypeError, ValueError):
            db.delete(row)
    db.commit()


def is_other_stream(item, file_name: str) -> bool:
    """Whether this Jellyfin item is a .strm while the download is a real file:
    the VOD copy of the film, not the download."""
    path = ((item or {}).get("Path") or "").lower()
    return path.endswith(".strm") and not (file_name or "").lower().endswith(".strm")


def _run() -> None:
    global _worker
    while True:
        time.sleep(LOOK_EVERY_SECONDS)
        try:
            look_once()
        except Exception as e:
            logger.warning(f"[Late imports] Looking in Jellyfin failed, trying again: {e}")
        now = time.monotonic()
        with _lock:
            late = [(k, _waiting.pop(k)) for k in [k for k, e in _waiting.items() if now >= e["until"]]]
        for key, entry in late:
            logger.warning(f"[Late imports] '{entry['title']}' still not in Jellyfin: left to the nightly sync")
            try:
                _give_up(*key)
            except Exception as e:
                logger.warning(f"[Late imports] The message for '{entry['title']}' was not sent: {e}")
        with _lock:
            if not _waiting:
                _worker = None
                return


def look_once() -> int:
    """One look for everything waiting. Returns how many were finished."""
    from models.database import SessionLocal, get_setting
    from services.jellyfin import JellyfinService
    with _lock:
        batch = dict(_waiting)
    if not batch:
        return 0
    db = SessionLocal()
    try:
        url, key = get_setting(db, "jellyfin_url"), get_setting(db, "jellyfin_api_key")
        if not url or not key:
            return 0
        jf = JellyfinService(url, key, get_setting(db, "jellyfin_user_id", ""))
        done = 0
        for media_type, jf_type in (("movie", "Movie"), ("series", "Series")):
            wanted = {t: e for (kind, t), e in batch.items() if kind == media_type}
            if not wanted:
                continue
            listing = functools.cache(lambda: jf._fetch_all_items(jf_type, with_path=True))
            for tmdb_id, entry in wanted.items():
                try:
                    finished = _finish(db, jf, listing, media_type, tmdb_id)
                except Exception as e:
                    db.rollback()
                    logger.warning(f"[Late imports] '{entry['title']}' not finished, trying again: {e}")
                    continue
                if finished:
                    done += 1
                    with _lock:
                        # Not one a newer import put back meanwhile
                        if _waiting.get((media_type, tmdb_id)) is entry:
                            del _waiting[(media_type, tmdb_id)]
        if done:
            from services.smartlists import _notify_jellyfin_plugin
            _notify_jellyfin_plugin(db)
        return done
    finally:
        db.close()


def _finish(db, jf, listing, media_type: str, tmdb_id: int) -> bool:
    """Tags and playlists for one title. True when there is nothing left to do."""
    from models.database import Movie, Series
    from services.media_files import arr_path_parts
    from services.smartlists import add_item_to_matching_playlists
    from services.tagger import tentacle_owned_tags
    model = Movie if media_type == "movie" else Series
    row = db.query(model).filter(model.tmdb_id == tmdb_id).first()
    if row is None or (row.source or "").startswith("provider_") and row.downloaded_at is None:
        _take_notice(db, media_type, tmdb_id)
        db.commit()
        return True     # deleted again while it waited
    # Asked for by its title: while Jellyfin scans, the listing gets no answer in
    # time, and this only looks while it scans. The listing when that finds nothing.
    arr_path = row.radarr_path if media_type == "movie" else row.sonarr_path
    item = jf.search_by_tmdb_id(tmdb_id, "Movie" if media_type == "movie" else "Series", title=row.title,
                                file_name=(arr_path_parts(arr_path) or [None])[-1], quick=True)
    item = item or _item_of(listing(), row, media_type)
    if item is None:
        return False
    # Only ever added to: the title can be two items (a VOD copy beside it).
    tags = list(row.tags or [])
    if jf.set_item_owned_tags(item["Id"], tags, tentacle_owned_tags(db), add_only=True) \
            not in ("written", "unchanged"):
        return False
    if row.jellyfin_item_id != item["Id"]:
        row.jellyfin_item_id = item["Id"]
        db.commit()
    full = jf.get_item_by_id(item["Id"]) or item
    added = add_item_to_matching_playlists(db, item["Id"], tags, media_type, jf_item=full)
    if added.get("no_episodes"):
        jf.refresh_item_metadata(item["Id"])    # reads its episodes, before the scan gets there
        return False
    logger.info(f"[Late imports] '{row.title}' is in Jellyfin now: tagged, "
                f"added to {added.get('added_to', 0)} playlist(s)")
    _tell(db, media_type, tmdb_id)
    return not added.get("again")


def _item_of(listing: list, row, media_type: str):
    """The download's own item: a film by its file name, as a VOD copy shares
    its TMDB id; a show by TMDB id, its download folder's item first."""
    from services.media_files import arr_path_parts

    def name(path):
        return re.split(r"[\\/]", path or "")[-1].casefold()

    if media_type == "movie":
        file_name = (arr_path_parts(row.radarr_path) or [""])[-1].casefold()
        if file_name:
            return next((i for i in listing if name(i.get("Path")) == file_name), None)
    same = [i for i in listing if (i.get("ProviderIds") or {}).get("Tmdb") == str(row.tmdb_id)]
    if media_type == "series":
        folder = (arr_path_parts(row.sonarr_path) or [""])[-1].casefold()
        same.sort(key=lambda i: name(i.get("Path")) != folder)
    return same[0] if same else None


def reset() -> None:
    """For tests."""
    with _lock:
        _waiting.clear()
