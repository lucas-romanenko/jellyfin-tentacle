"""'Get a better copy' (#906): swap a film's provider stream for a download that is then kept.

A provider stream is only as good as the provider's one listing. For a film
that plays from a stream and has no download, anyone who may request titles
can ask for a download at a quality profile picked from Radarr's list. It is
an ordinary request (routers/lists.add_to_radarr: approvals, the requester's
"ready to watch" message, Activity → Searching while Radarr looks), plus:

- the film goes on the "prefer the download" list (Movie.prefer_download), so
  the duplicates rule's stream first keeps the download too;
- Radarr's entry gets the tag KEEP_TAG ("tentacle-keep"), so a cleaner
  outside Tentacle (Janitorr's exclusion tags, say) can be told to leave it.
  A fixed name, not a setting (Tentacle doesn't grow Radarr settings). When
  Radarr already had the film without a file, the picked profile is set on
  it, it is monitored and searched;
- the stream stays and keeps playing until the download is in. Then the pair
  is resolved as Keep Downloaded right away, whatever the duplicates rule's
  mode and even with the rule off: the person asked for exactly that. Same
  path as the Duplicates page (routers/duplicates._resolve): users' watched
  state and progress move to the download, the .strm/.nfo go, the row becomes
  a download so the nightly sync doesn't write the stream back, and the
  Deletion Log says "better-copy".
- when nothing is found in NOT_FOUND_AFTER, the person who asked is told once;
  the stream plays as before and Radarr keeps looking.

Nothing here opens a provider stream. Shows don't need this: "Download More"
on a VOD show already sends episodes to Sonarr, and one-series (#889) parks an
episode's stream copy while its download is there.

State per film: the setting `better_copy:movie:<tmdb>` = JSON
{"at", "user_id", "user", "state": searching | kept | told}.
"""
import json
import logging
from datetime import datetime, timedelta
from typing import Optional

import requests

from models.database import Duplicate, Movie, Setting, TentacleUser, get_setting, set_setting

logger = logging.getLogger(__name__)

KEEP_TAG = "tentacle-keep"
NOT_FOUND_AFTER = timedelta(days=14)
LOG_REASON = "better-copy"
SEARCHING, KEPT, TOLD = "searching", "kept", "told"
_PREFIX = "better_copy:movie:"
_TIMEOUT = 30


def _key(tmdb_id: int) -> str:
    return f"{_PREFIX}{int(tmdb_id)}"


def state(db, tmdb_id: int) -> Optional[dict]:
    raw = get_setting(db, _key(tmdb_id))
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _save(db, tmdb_id: int, data: dict) -> None:
    set_setting(db, _key(tmdb_id), json.dumps(data))
    db.commit()


def offerable(db, tmdb_id: int) -> bool:
    """A film that plays from a provider stream and has no download."""
    row = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
    if row is None or not (row.source or "").startswith("provider_") or row.radarr_path:
        return False
    st = state(db, tmdb_id)
    return not (st and st.get("state") == SEARCHING)


def for_detail(db, tmdb_id: int) -> Optional[dict]:
    """What the title's page says: {"state": searching | kept, "since", "by"}."""
    st = state(db, tmdb_id)
    if not st:
        return None
    return {"state": KEPT if st.get("state") == KEPT else SEARCHING,
            "since": st.get("at"), "by": st.get("user") or ""}


# ── Asking ──────────────────────────────────────────────────────────────

def start(db, tmdb_id: int, user: Optional[TentacleUser], *, already_in_radarr: bool,
          profile_id: Optional[int] = None) -> None:
    """After Radarr took the request (added, or it had the film already)."""
    row = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
    if row is not None:
        row.prefer_download = True
    _save(db, tmdb_id, {"at": datetime.utcnow().isoformat(), "user_id": user.id if user else None,
                        "user": (user.display_name if user else "") or "", "state": SEARCHING})
    logger.info(f"[Better copy] tmdb:{tmdb_id}: asked by {user.display_name if user else '?'}"
                f"{' (already in Radarr)' if already_in_radarr else ''}")
    try:
        _radarr_entry(db, tmdb_id, already_in_radarr, profile_id)
    except Exception as e:
        # The request stands; only the tag (or the profile switch) is missing.
        logger.warning(f"[Better copy] tmdb:{tmdb_id}: couldn't update Radarr's entry: {e}")


def _radarr_entry(db, tmdb_id: int, already: bool, profile_id: Optional[int]) -> None:
    url = (get_setting(db, "radarr_url") or "").rstrip("/")
    key = get_setting(db, "radarr_api_key") or ""
    if not (url and key):
        return
    h = {"X-Api-Key": key}
    r = requests.get(f"{url}/api/v3/movie", headers=h, params={"tmdbId": tmdb_id}, timeout=_TIMEOUT)
    r.raise_for_status()
    movie = next((m for m in r.json() or [] if isinstance(m, dict) and m.get("tmdbId") == tmdb_id), None)
    if movie is None:
        return
    tag_id = _tag_id(url, h)
    tags = list(movie.get("tags") or [])
    changed = False
    if tag_id is not None and tag_id not in tags:
        movie["tags"] = tags + [tag_id]
        changed = True
    if already and not movie.get("hasFile"):
        if profile_id and movie.get("qualityProfileId") != profile_id:
            movie["qualityProfileId"] = profile_id
            changed = True
        if not movie.get("monitored"):
            movie["monitored"] = True
            changed = True
    if changed:
        requests.put(f"{url}/api/v3/movie/{movie['id']}", headers=h, json=movie,
                     timeout=_TIMEOUT).raise_for_status()
    if already and not movie.get("hasFile"):
        requests.post(f"{url}/api/v3/command", headers=h, json={"name": "MoviesSearch", "movieIds": [movie["id"]]},
                      timeout=_TIMEOUT).raise_for_status()


def _tag_id(url: str, h: dict) -> Optional[int]:
    r = requests.get(f"{url}/api/v3/tag", headers=h, timeout=_TIMEOUT)
    r.raise_for_status()
    for t in r.json() or []:
        if isinstance(t, dict) and (t.get("label") or "").casefold() == KEEP_TAG:
            return t.get("id")
    r = requests.post(f"{url}/api/v3/tag", headers=h, json={"label": KEEP_TAG}, timeout=_TIMEOUT)
    r.raise_for_status()
    return (r.json() or {}).get("id")


# ── When the download is in ─────────────────────────────────────────────

def settle(db, tmdb_id: Optional[int] = None) -> int:
    """Resolve the pending pair of each film asked for as Keep Downloaded,
    once Radarr really has its file. Returns how many were resolved."""
    from fastapi import HTTPException
    from routers.duplicates import _current_resolution, _resolve, _resolve_lock
    from services.duplicates_auto import KEEP_DOWNLOAD, _Facts, decide
    q = db.query(Duplicate).filter(Duplicate.media_type == "movie", Duplicate.resolution == "pending")
    if tmdb_id is not None:
        q = q.filter(Duplicate.tmdb_id == tmdb_id)
    done, seen, facts = 0, set(), None
    for dup in q.order_by(Duplicate.id).all():
        if dup.tmdb_id in seen:
            continue
        seen.add(dup.tmdb_id)
        st = state(db, dup.tmdb_id)
        if not st or st.get("state") == KEPT:
            continue
        facts = facts or _Facts(db)
        verdict = decide(db, dup, "download", facts)
        if verdict["action"] != KEEP_DOWNLOAD:
            logger.info(f"[Better copy] tmdb:{dup.tmdb_id}: not yet ({verdict['why']})")
            continue
        with _resolve_lock:
            if _current_resolution(db, dup.id) != "pending":
                continue
            try:
                _resolve(dup, "keep_radarr", db, reason=LOG_REASON,
                         why=f"better copy asked for by {st.get('user') or 'someone'}")
            except HTTPException as e:
                db.rollback()
                logger.warning(f"[Better copy] tmdb:{dup.tmdb_id}: not resolved: {e.detail}")
                continue
            except Exception:
                db.rollback()
                logger.exception(f"[Better copy] tmdb:{dup.tmdb_id}: not resolved")
                continue
        _save(db, dup.tmdb_id, {**st, "state": KEPT, "kept_at": datetime.utcnow().isoformat()})
        done += 1
        logger.info(f"[Better copy] tmdb:{dup.tmdb_id}: the download replaced the stream")
    if done:
        _changed()
    return done


def tell_not_found(db, now: Optional[datetime] = None) -> int:
    """Still nothing after NOT_FOUND_AFTER: tell the person who asked, once."""
    from models.database import create_notification
    now = now or datetime.utcnow()
    told = 0
    for s in db.query(Setting).filter(Setting.key.like(f"{_PREFIX}%")).all():
        try:
            tmdb_id = int(s.key[len(_PREFIX):])
            st = json.loads(s.value or "{}")
            since = datetime.fromisoformat(st.get("at") or "")
        except (ValueError, TypeError):
            continue
        if st.get("state") != SEARCHING:
            continue
        row = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
        if row is not None and (row.source == "radarr" or row.radarr_path):
            continue   # it came in; settle() (or the Duplicates page) finishes it
        if now - since < NOT_FOUND_AFTER:
            continue
        title = (row.title if row is not None else None) or f"tmdb:{tmdb_id}"
        if st.get("user_id"):
            try:
                create_notification(db, st["user_id"], tmdb_id, "movie", title,
                                    f"No better copy of {title} found in {NOT_FOUND_AFTER.days} days. "
                                    f"The stream still plays, and Radarr keeps looking.",
                                    poster_path=row.poster_path if row is not None else None,
                                    jellyfin_item_id=row.jellyfin_item_id if row is not None else None,
                                    kind="problem")
            except Exception as e:
                logger.warning(f"[Better copy] tmdb:{tmdb_id}: couldn't tell the requester: {e}")
        _save(db, tmdb_id, {**st, "state": TOLD})
        told += 1
    return told


def run(db) -> None:
    """The duplicates rule's 15-minute job runs this first, whatever its mode."""
    try:
        settle(db)
    except Exception:
        logger.exception("[Better copy] settle failed")
    try:
        tell_not_found(db)
    except Exception:
        logger.exception("[Better copy] not-found check failed")


def _changed() -> None:
    try:
        from services import live_updates
        live_updates.publish("health", admins=True)
    except Exception:
        pass
