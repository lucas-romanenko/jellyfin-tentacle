"""Add to Radarr/Sonarr with "Add to my favourites too" (#956).

A title asked for from Discover has no Jellyfin item yet, so it can't be a
favourite at that moment. The wish is kept here (PendingFavourite, one per
person per title) and the favourite is set in Jellyfin, as that person, the
first time the title is there, whichever way it arrives:

  - a download: Radarr/Sonarr's webhook got it ready (download_readiness.end)
  - a provider stream: the VOD sync wrote its .strm and Jellyfin found it
  - already there when asked (a stream Tentacle has): at once

settle() does the work. It runs right after an add, after a download is
ready, after a VOD sync and every few minutes as a backstop, and costs
nothing while no wish is waiting.

A row goes when:
  - the favourite is set (or the person had already made it one)
  - nothing is coming any more: the title isn't in Jellyfin, the person has
    neither a download request for it nor a request waiting for an admin
    (cancelled, declined, deleted), and Radarr/Sonarr don't have it
  - the person is gone
A person who sees only part of the library (kids, some libraries) gets the
favourite only on a title Jellyfin lets them open; until then it waits.

Per person, never per household: only the person who ticked the box gets the
favourite. Off unless ticked: adds without it behave exactly as before.
"""
import logging
import threading
from typing import Iterable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.database import (DownloadRequest, MediaRequest, Movie, PendingFavourite, Series,
                             SessionLocal, TentacleUser)

logger = logging.getLogger(__name__)

# The scheduler's backstop (main.py).
EVERY_MINUTES = 10

_settle_lock = threading.Lock()


def _kind(media_type: str) -> str:
    return "series" if media_type in ("series", "tv", "show") else "movie"


def want(db: Session, user_id: Optional[int], media_type: str, tmdb_ids: Iterable) -> int:
    """Keep the wish for each title. Returns how many are new."""
    if not user_id:
        return 0
    kind = _kind(media_type)
    new = 0
    for t in tmdb_ids or []:
        try:
            tmdb_id = int(t)
        except (TypeError, ValueError):
            continue
        if tmdb_id <= 0:
            continue
        if db.query(PendingFavourite.id).filter(
                PendingFavourite.user_id == user_id, PendingFavourite.tmdb_id == tmdb_id,
                PendingFavourite.media_type == kind).first():
            continue
        db.add(PendingFavourite(user_id=user_id, tmdb_id=tmdb_id, media_type=kind))
        try:
            db.commit()
            new += 1
        except IntegrityError:   # the same add twice at once
            db.rollback()
    return new


def waiting(db: Session, user_id: int) -> set:
    """{(media_type, tmdb_id)} this person is waiting to get as a favourite."""
    return {(m, t) for m, t in db.query(PendingFavourite.media_type, PendingFavourite.tmdb_id)
            .filter(PendingFavourite.user_id == user_id)}


def _stored_item(db: Session, kind: str, tmdb_id: int) -> Optional[str]:
    model = Series if kind == "series" else Movie
    row = db.query(model.jellyfin_item_id).filter(
        model.tmdb_id == tmdb_id, model.jellyfin_item_id.isnot(None), model.jellyfin_item_id != "").first()
    return row[0] if row else None


def _jellyfin_map(kind: str) -> dict:
    """{tmdb_id: item id} of what Jellyfin has, fetched fresh (a title that
    just arrived must not wait for Discover's 5-minute cache)."""
    from routers import discover
    try:
        return discover._get_jellyfin_tmdb_items(kind) or {}
    except Exception as e:
        logger.debug(f"[Favourites] No Jellyfin {kind} map: {e}")
        return {}


def _still_coming(db: Session, row: PendingFavourite) -> bool:
    """The person still has a request for it: Radarr/Sonarr are getting it, an
    admin hasn't said yes or no yet, or an approved add failed and can be
    tried again."""
    if db.query(DownloadRequest.id).filter(
            DownloadRequest.user_id == row.user_id, DownloadRequest.tmdb_id == row.tmdb_id,
            DownloadRequest.media_type == row.media_type).first():
        return True
    for req in db.query(MediaRequest).filter(MediaRequest.user_id == row.user_id,
                                             MediaRequest.kind == row.media_type,
                                             MediaRequest.status.in_(("pending", "failed"))):
        # failed: the admin said yes and the add failed; they can try again
        if req.tmdb_id == row.tmdb_id or row.tmdb_id in _request_tmdb_ids(req):
            return True
    # Radarr/Sonarr have it though nobody in Tentacle asked (the admin added it there)
    return row.tmdb_id in _arr_ids().get(row.media_type, set())


def _arr_ids() -> dict:
    import time
    from routers import discover
    try:
        return discover._search_arr_ids(time.time() + 3) or {}
    except Exception as e:
        logger.debug(f"[Favourites] No Radarr/Sonarr ids: {e}")
        return {}


def _request_tmdb_ids(req: MediaRequest) -> set:
    import json
    try:
        body = json.loads(req.payload or "{}")
    except (TypeError, ValueError):
        return set()
    out = set()
    for t in body.get("tmdb_ids") or []:
        try:
            out.add(int(t))
        except (TypeError, ValueError):
            pass
    return out


def _sees(db: Session, user: TentacleUser, kind: str, tmdb_id: int) -> bool:
    from routers.library import _sees_only_some
    if not _sees_only_some(db, user):
        return True
    from services.family import visible_titles
    return (kind, tmdb_id) in visible_titles(db, user)


def _set_favourite(db: Session, user: TentacleUser, item_id: str) -> bool:
    from services.family import dashed, jellyfin
    try:
        jf = jellyfin(db)
        jf.post(f"/UserFavoriteItems/{item_id}", userId=dashed(user.jellyfin_user_id))
        return True
    except Exception as e:
        logger.info(f"[Favourites] Couldn't set a favourite for {user.display_name} yet: {e}")
        return False


def settle(db: Optional[Session] = None) -> dict:
    """Set every waiting favourite whose title is in Jellyfin now; drop the
    ones nothing is coming for. Returns {"set": n, "dropped": n, "waiting": n}."""
    own = db is None
    if own:
        db = SessionLocal()
    out = {"set": 0, "dropped": 0, "waiting": 0}
    if not _settle_lock.acquire(blocking=False):
        if own:
            db.close()
        return out   # another pass is at it; it sees the same rows
    try:
        rows = db.query(PendingFavourite).order_by(PendingFavourite.id).all()
        if not rows:
            return out
        maps = {}
        touched = set()
        for row in rows:
            user = db.query(TentacleUser).filter(TentacleUser.id == row.user_id).first()
            if user is None:
                db.delete(row)
                out["dropped"] += 1
                continue
            kind = row.media_type
            if kind not in maps:
                maps[kind] = _jellyfin_map(kind)
            item = maps[kind].get(row.tmdb_id) or _stored_item(db, kind, row.tmdb_id)
            from services import download_readiness
            if item and download_readiness.held_back(kind, row.tmdb_id):
                item = None   # still being got ready: set it with "ready to watch"
            if not item:
                if _still_coming(db, row):
                    out["waiting"] += 1
                else:
                    db.delete(row)
                    out["dropped"] += 1
                continue
            if not _sees(db, user, kind, row.tmdb_id):
                out["waiting"] += 1   # a kid: only once Jellyfin lets them open it
                continue
            if _set_favourite(db, user, str(item).replace("-", "")):
                db.delete(row)
                out["set"] += 1
                touched.add(user.id)
                logger.info(f"[Favourites] {kind} tmdb {row.tmdb_id} is now a favourite of {user.display_name}")
            else:
                out["waiting"] += 1
        db.commit()
        if touched:
            _tell_clients(touched)
        return out
    finally:
        _settle_lock.release()
        if own:
            db.close()


def _tell_clients(user_ids: set) -> None:
    """Favourites rows and Activity's heart on open screens (live updates)."""
    try:
        from services import live_updates
        if live_updates.active():
            live_updates.changed("activity", user_ids=user_ids, clients=True)
    except Exception as e:
        logger.debug(f"[Favourites] live update not sent: {e}")


def settle_soon() -> None:
    """settle() in the background: callers are request handlers and webhooks."""
    def run():
        try:
            settle()
        except Exception as e:
            logger.warning(f"[Favourites] settle failed: {e}")
    threading.Thread(target=run, name="pending-favourites", daemon=True).start()


def run_scheduled() -> None:
    try:
        settle()
    except Exception as e:
        logger.warning(f"[Favourites] scheduled settle failed: {e}")
