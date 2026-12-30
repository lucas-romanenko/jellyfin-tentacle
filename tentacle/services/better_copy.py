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
  Deletion Log says "better-copy". Not while someone is watching the film
  (duplicates_auto.held_while_playing, #1242): then on a later run.
- when nothing is found in NOT_FOUND_AFTER, the person who asked is told once;
  the stream plays as before and Radarr keeps looking. A request cancelled
  (Radarr no longer lists the film) is forgotten, and can be made again.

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
    # Asked again (after "told"): the flag as it was before the first ask,
    # not the True that ask set, so a cancel still puts it back (review).
    prior = state(db, tmdb_id) or {}
    prefer_before = (bool(prior["prefer_before"]) if "prefer_before" in prior
                     else bool(row is not None and row.prefer_download))
    if row is not None:
        row.prefer_download = True
    st = {"at": datetime.utcnow().isoformat(), "user_id": user.id if user else None,
          "user": (user.display_name if user else "") or "", "state": SEARCHING,
          "prefer_before": prefer_before, "already": bool(already_in_radarr),
          # Only an admin's pick changes the profile of an entry Radarr already
          # had (someone else may have chosen it); anyone's starts a search.
          "profile_id": profile_id, "may_switch": bool(user is not None and user.is_admin),
          "radarr_ok": False}
    _save(db, tmdb_id, st)
    logger.info(f"[Better copy] tmdb:{tmdb_id}: asked by {st['user'] or '?'}"
                f"{' (already in Radarr)' if already_in_radarr else ''}")
    _update_radarr(db, tmdb_id, st)


def _update_radarr(db, tmdb_id: int, st: dict) -> None:
    """Tag Radarr's entry (and for one it already had: profile, monitored,
    search). A failure is retried by run() every 15 minutes."""
    try:
        _radarr_entry(db, tmdb_id, st.get("already"), st.get("profile_id"), st.get("may_switch"))
    except Exception as e:
        logger.warning(f"[Better copy] tmdb:{tmdb_id}: couldn't update Radarr's entry (tried again later): {e}")
        return
    _save(db, tmdb_id, {**st, "radarr_ok": True})


def _radarr_entry(db, tmdb_id: int, already: bool, profile_id: Optional[int], may_switch: bool) -> None:
    url = (get_setting(db, "radarr_url") or "").rstrip("/")
    key = get_setting(db, "radarr_api_key") or ""
    if not (url and key):
        return
    h = {"X-Api-Key": key}
    r = requests.get(f"{url}/api/v3/movie", headers=h, params={"tmdbId": tmdb_id}, timeout=_TIMEOUT)
    r.raise_for_status()
    movie = next((m for m in r.json() or [] if isinstance(m, dict) and m.get("tmdbId") == tmdb_id), None)
    if movie is None:
        # Not listed yet: not done, so run() tries again (review).
        raise RuntimeError("Radarr doesn't list the film yet")
    tag_id = _tag_id(url, h)
    tags = list(movie.get("tags") or [])
    changed = False
    if tag_id is not None and tag_id not in tags:
        movie["tags"] = tags + [tag_id]
        changed = True
    if already and not movie.get("hasFile"):
        if may_switch:
            from services.media_requests import default_quality_profile
            want = profile_id or default_quality_profile(db, "radarr")
            if want and movie.get("qualityProfileId") != want:
                movie["qualityProfileId"] = want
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


def _radarr_has(db, tmdb_id: int) -> Optional[bool]:
    """Whether Radarr still lists the film; None when it can't be asked."""
    url = (get_setting(db, "radarr_url") or "").rstrip("/")
    key = get_setting(db, "radarr_api_key") or ""
    if not (url and key):
        return None
    try:
        r = requests.get(f"{url}/api/v3/movie", headers={"X-Api-Key": key}, params={"tmdbId": tmdb_id},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        return any(isinstance(m, dict) and m.get("tmdbId") == tmdb_id for m in r.json() or [])
    except Exception:
        return None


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

def _asked(db, tmdb_id: Optional[int] = None) -> list:
    """[(tmdb_id, state)] of every film asked for and not kept yet."""
    q = db.query(Setting).filter(Setting.key.like(f"{_PREFIX}%"))
    if tmdb_id is not None:
        q = db.query(Setting).filter(Setting.key == _key(tmdb_id))
    out = []
    for s in q.all():
        try:
            st = json.loads(s.value or "{}")
            out.append((int(s.key[len(_PREFIX):]), st))
        except (ValueError, TypeError):
            continue
    return [(t, st) for t, st in out if isinstance(st, dict) and st.get("state") in (SEARCHING, TOLD)]


def _pending_pair(db, row: Movie) -> Optional[Duplicate]:
    """The film's pending pair. A film whose pair was resolved before (Keep
    VOD or Keep Both, then a better copy asked for) gets a new one: the scan
    only records a pair for a film that never had one."""
    dup = db.query(Duplicate).filter(Duplicate.media_type == "movie", Duplicate.tmdb_id == row.tmdb_id,
                                     Duplicate.resolution == "pending").order_by(Duplicate.id).first()
    if dup is None and row.radarr_path and row.strm_path:
        dup = Duplicate(tmdb_id=row.tmdb_id, media_type="movie", resolution="pending",
                        sources=[{"source": "radarr", "path": row.radarr_path},
                                 {"source": row.source, "path": row.strm_path}])
        db.add(dup)
        db.commit()
    return dup


def settle(db, tmdb_id: Optional[int] = None) -> int:
    """Resolve the pair of each film asked for as Keep Downloaded, once Radarr
    really has its file. A pair someone resolved meanwhile on the Duplicates
    page is taken as it is. Returns how many this resolved."""
    from fastapi import HTTPException
    from routers.duplicates import _current_resolution, _resolve, _resolve_lock
    from services.duplicates_auto import KEEP_DOWNLOAD, _Facts, decide, held_while_playing
    done, facts = 0, None
    for tid, st in _asked(db, tmdb_id):
        row = db.query(Movie).filter(Movie.tmdb_id == tid).first()
        if row is None:
            continue
        if row.source == "radarr":
            # Kept already (the Duplicates page's Keep Downloaded, or the rule).
            _save(db, tid, {**st, "state": KEPT, "kept_at": datetime.utcnow().isoformat()})
            continue
        if not (row.source or "").startswith("provider_") or not row.radarr_path:
            continue
        dup = _pending_pair(db, row)
        if dup is None:
            continue
        facts = facts or _Facts(db)
        verdict = decide(db, dup, "download", facts)
        if verdict["action"] != KEEP_DOWNLOAD:
            logger.info(f"[Better copy] tmdb:{tid}: not yet ({verdict['why']})")
            continue
        held = held_while_playing(db, dup, facts)
        if held:
            logger.info(f"[Better copy] tmdb:{tid}: not yet ({held})")
            continue
        with _resolve_lock:
            if _current_resolution(db, dup.id) != "pending":
                continue
            try:
                _resolve(dup, "keep_radarr", db, reason=LOG_REASON,
                         why=f"better copy asked for by {st.get('user') or 'someone'}")
            except HTTPException as e:
                db.rollback()
                logger.warning(f"[Better copy] tmdb:{tid}: not resolved: {e.detail}")
                continue
            except Exception:
                db.rollback()
                logger.exception(f"[Better copy] tmdb:{tid}: not resolved")
                continue
        _save(db, tid, {**st, "state": KEPT, "kept_at": datetime.utcnow().isoformat()})
        done += 1
        logger.info(f"[Better copy] tmdb:{tid}: the download replaced the stream")
    if done:
        _changed()
    return done


def forget_dropped(db) -> int:
    """A film asked for that Radarr no longer lists (the request was
    cancelled, or Keep VOD removed the download) is no longer being looked
    for: its state goes and its prefer-download mark is put back."""
    gone = 0
    for tid, st in _asked(db):
        row = db.query(Movie).filter(Movie.tmdb_id == tid).first()
        if row is not None and row.radarr_path:
            continue
        if _radarr_has(db, tid) is not False:
            continue
        if row is not None and not st.get("prefer_before"):
            row.prefer_download = False
        db.query(Setting).filter(Setting.key == _key(tid)).delete()
        db.commit()
        gone += 1
        logger.info(f"[Better copy] tmdb:{tid}: Radarr no longer has it; no longer looked for")
    return gone


def tell_not_found(db, now: Optional[datetime] = None) -> int:
    """Still nothing after NOT_FOUND_AFTER: tell the person who asked, once."""
    from models.database import create_notification
    now = now or datetime.utcnow()
    told = 0
    for tmdb_id, st in _asked(db):
        try:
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
    for tid, st in _asked(db):
        if st.get("state") == SEARCHING and not st.get("radarr_ok"):
            _update_radarr(db, tid, st)
    try:
        forget_dropped(db)
    except Exception:
        logger.exception("[Better copy] check of dropped requests failed")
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
