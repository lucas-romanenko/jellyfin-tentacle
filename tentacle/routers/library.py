"""
Tentacle - Library Router
Unified view of movies and series
"""

import threading
import requests
import logging
import re
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import func, or_
from typing import Optional
from models.database import get_db, get_setting, Movie, Series, ListItem, DownloadRequest, TentacleUser, Duplicate, log_deletion
from routers.auth import get_user_from_request, require_admin
from services.media_files import delete_movie_files, delete_series_files
from services.cleaner import clean_list_title
from services.logstream import library_event_generator, emit_library_event
from services.tmdb import TMDBService
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/library", tags=["library"])

# Jellyfin item ids are GUIDs, with or without dashes. Anything else must be
# refused before it reaches a request URL: `requests` resolves dot-segments
# client-side, so an id of "../Users/<guid>" turns
# DELETE {jellyfin_url}/Items/{id} into DELETE {jellyfin_url}/Users/<guid> —
# sent with the stored Jellyfin *admin* API key.
_JELLYFIN_ID_RE = re.compile(r"\A[0-9a-fA-F]{32}\Z|\A[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\Z")


def _sees_only_some(db, user) -> bool:
    """A kids profile, or someone an admin gave only some libraries (People):
    Tentacle's Library then lists only what Jellyfin lets them open."""
    if user.kids_level:
        return True
    if user.is_admin:
        return False
    from services.person_access import library_limited
    return library_limited(db, user)


def _validate_jellyfin_item_id(item_id: str) -> str:
    if not _JELLYFIN_ID_RE.match(item_id or ""):
        raise HTTPException(400, "Invalid Jellyfin item id")
    return item_id


@router.get("/stream")
async def stream_library_events(user: TentacleUser = Depends(get_user_from_request)):
    """SSE endpoint for real-time library change events. Requires a session —
    the event stream narrates the whole library as it changes."""
    return StreamingResponse(
        library_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )


@router.get("/items")
def get_library_items(
    media_type: Optional[str] = None,
    source: Optional[str] = None,
    source_tag: Optional[str] = None,
    search: Optional[str] = None,
    list_id: Optional[int] = None,
    sort: Optional[str] = None,
    list_status: Optional[str] = None,
    limit: int = 48,
    offset: int = 0,
    request: Request = None,
    db: Session = Depends(get_db),
    user: TentacleUser = Depends(get_user_from_request),
):
    # List mode: return all items from the list with in_library status
    if list_id is not None:
        # Lists are per user; every /api/lists route checks the owner, and so
        # does this view of a list's contents (404 for another user's list).
        from models.database import ListSubscription
        owned = db.query(ListSubscription.id).filter(ListSubscription.id == list_id)
        if not user.is_admin:
            owned = owned.filter(ListSubscription.user_id == user.id)
        if owned.first() is None:
            raise HTTPException(404, "List not found")
        if user.kids_level:
            raise HTTPException(404, "List not found")
        return _get_list_items(list_id, search, sort, list_status, limit, offset, db)

    movies_q = db.query(Movie)
    series_q = db.query(Series)

    # Source filter
    if source == "vod":
        movies_q = movies_q.filter(Movie.source.like("provider_%"))
        series_q = series_q.filter(Series.source.like("provider_%"))
    elif source == "radarr":
        movies_q = movies_q.filter(Movie.source == "radarr")
        series_q = series_q.filter(Series.source.in_(["radarr", "sonarr"]))

    # Source tag filter
    if source_tag:
        movies_q = movies_q.filter(Movie.source_tag == source_tag)
        series_q = series_q.filter(Series.source_tag == source_tag)

    # Search
    if search:
        movies_q = movies_q.filter(Movie.title.ilike(f"%{search}%"))
        series_q = series_q.filter(Series.title.ilike(f"%{search}%"))

    # What the order needs of every title; the titles themselves only for the
    # page asked for (a big library is tens of thousands of rows).
    items = []
    by = {"title_asc": "title", "title_desc": "title", "rating": "rating",
          "year_desc": "year", "year_asc": "year"}.get(sort, "date_added")
    if not media_type or media_type == "movie":
        items += [("movie", *r) for r in movies_q.order_by(Movie.date_added.desc())
                  .with_entities(Movie.id, Movie.tmdb_id, getattr(Movie, by)).all()]
    if not media_type or media_type == "series":
        items += [("series", *r) for r in series_q.order_by(Series.date_added.desc())
                  .with_entities(Series.id, Series.tmdb_id, getattr(Series, by)).all()]
    if by == "rating":
        # The rating the pages show is IMDb's (services/ratings.py), not TMDB's
        from services.ratings import scores_map
        scores = scores_map(db, [(i[0], i[2]) for i in items])
        items = [(k, i, t, (scores.get((k, t)) or {}).get("imdb_rating")) for k, i, t, _ in items]

    # Sort
    if by == "title":
        items.sort(key=lambda x: (x[3] or "").lower(), reverse=sort == "title_desc")
    elif by == "rating":
        items.sort(key=lambda x: x[3] or 0, reverse=True)
    elif by == "year":
        items.sort(key=lambda x: x[3] or "", reverse=sort == "year_desc")
    else:
        items.sort(key=lambda x: x[3] or datetime.min, reverse=True)

    # Source tag breakdown (respects media_type + source filters, ignores source_tag + search)
    breakdown = {}
    if not media_type or media_type == "movie":
        m_q = db.query(Movie.source_tag, func.count())
        if source == "vod":
            m_q = m_q.filter(Movie.source.like("provider_%"))
        elif source == "radarr":
            m_q = m_q.filter(Movie.source == "radarr")
        for tag, n in m_q.group_by(Movie.source_tag).order_by(func.min(Movie.id)):
            if tag:
                breakdown[tag] = breakdown.get(tag, 0) + n
    if not media_type or media_type == "series":
        s_q = db.query(Series.source_tag, func.count())
        if source == "vod":
            s_q = s_q.filter(Series.source.like("provider_%"))
        elif source == "radarr":
            s_q = s_q.filter(Series.source.in_(["radarr", "sonarr"]))
        for tag, n in s_q.group_by(Series.source_tag).order_by(func.min(Series.id)):
            if tag:
                breakdown[tag] = breakdown.get(tag, 0) + n

    if _sees_only_some(db, user):
        # A kids profile or a few libraries (People): only what Jellyfin lets
        # this person open, and no per-source counts that would hint at the rest.
        from services.family import visible_titles
        allowed = visible_titles(db, user)
        items = [i for i in items if (i[0], i[2]) in allowed]
        breakdown = {}

    total = len(items)
    from services import watch_links
    from services.ratings import attach_scores
    paginated = watch_links.linker(db, request, user).attach(
        attach_scores(db, _library_page(db, items[offset:offset + limit])))

    return {"total": total, "items": paginated, "source_breakdown": breakdown}


def _library_page(db, rows: list) -> list:
    """The titles of these (media type, row id, ...) in their order."""
    found = {}
    for kind, model in (("movie", Movie), ("series", Series)):
        ids = [r[1] for r in rows if r[0] == kind]
        for k in range(0, len(ids), 500):
            for t in db.query(model).filter(model.id.in_(ids[k:k + 500])):
                found[(kind, t.id)] = t
    items = []
    for kind, row_id, *_ in rows:
        t = found.get((kind, row_id))
        if t is None:       # deleted since
            continue
        item = {
            "tmdb_id": t.tmdb_id,
            "title": t.title,
            "year": t.year,
            "poster_path": t.poster_path,
            "genres": t.genres,
            "source": t.source,
            "source_tag": t.source_tag,
            "tags": t.tags,
            "media_type": kind,
            "date_added": t.date_added,
        }
        if kind == "movie":
            item["rating"] = t.rating
        else:
            item["following"] = t.sonarr_monitored or False
        items.append(item)
    return items


def _get_list_items(list_id: int, search: Optional[str], sort: Optional[str],
                    list_status: Optional[str], limit: int, offset: int, db):
    """Return all items from a list with in_library and source fields."""
    list_items = db.query(ListItem).filter(ListItem.list_id == list_id).all()
    if not list_items:
        return {"total": 0, "items": [], "source_breakdown": {}}

    # Batch-load library movies and series by tmdb_id
    tmdb_ids = [li.tmdb_id for li in list_items if li.tmdb_id]
    movie_map = {}
    series_map = {}
    if tmdb_ids:
        movies = db.query(Movie).filter(Movie.tmdb_id.in_(tmdb_ids)).all()
        movie_map = {m.tmdb_id: m for m in movies}
        series_list = db.query(Series).filter(Series.tmdb_id.in_(tmdb_ids)).all()
        series_map = {s.tmdb_id: s for s in series_list}

    items = []
    for li in list_items:
        # TMDB numbers films and shows separately: a list's show N is not the
        # library's film N (#510). Untyped rows are films, as in the #365 rebuild.
        is_series = li.media_type == "series"
        movie = movie_map.get(li.tmdb_id) if li.tmdb_id and not is_series else None
        serie = series_map.get(li.tmdb_id) if li.tmdb_id and is_series else None

        if movie:
            items.append({
                "tmdb_id": movie.tmdb_id,
                "title": movie.title,
                "year": movie.year,
                "poster_path": movie.poster_path,
                "rating": movie.rating,
                "genres": movie.genres,
                "source": movie.source,
                "source_tag": movie.source_tag,
                "tags": movie.tags,
                "media_type": "movie",
                "date_added": movie.date_added,
                "in_library": True,
            })
        elif serie:
            items.append({
                "tmdb_id": serie.tmdb_id,
                "title": serie.title,
                "year": serie.year,
                "poster_path": serie.poster_path,
                "rating": serie.rating,
                "genres": serie.genres,
                "source": serie.source,
                "source_tag": serie.source_tag,
                "tags": serie.tags,
                "media_type": "series",
                "date_added": serie.date_added,
                "in_library": True,
            })
        else:
            # Clean pre-fix rows (HTML entities + baked-in year) at serving time
            clean_name, clean_year = clean_list_title(li.title, li.year)
            items.append({
                "tmdb_id": li.tmdb_id,
                "imdb_id": li.imdb_id,
                "title": clean_name or (f"TMDB {li.tmdb_id}" if li.tmdb_id else f"IMDb {li.imdb_id}"),
                "year": clean_year,
                "poster_path": li.poster_path,
                "source": None,
                "source_tag": None,
                "tags": [],
                "media_type": li.media_type or "movie",
                "in_library": False,
            })

    from services.ratings import attach_scores
    attach_scores(db, items)

    # Search filter
    if search:
        search_lower = search.lower()
        items = [i for i in items if search_lower in (i.get("title") or "").lower()]

    # List status filter
    if list_status == "in_library":
        items = [i for i in items if i.get("in_library")]
    elif list_status == "missing":
        items = [i for i in items if not i.get("in_library")]

    # Sort
    if sort == "title_asc":
        items.sort(key=lambda x: (x.get("title") or "").lower())
    elif sort == "title_desc":
        items.sort(key=lambda x: (x.get("title") or "").lower(), reverse=True)
    elif sort == "rating":
        items.sort(key=lambda x: x.get("imdb_rating") or 0, reverse=True)
    elif sort == "year_desc":
        items.sort(key=lambda x: x.get("year") or "", reverse=True)
    elif sort == "year_asc":
        items.sort(key=lambda x: x.get("year") or "")
    else:
        # Default for lists: in-library first, then by title
        items.sort(key=lambda x: (not x.get("in_library"), (x.get("title") or "").lower()))

    total = len(items)
    paginated = items[offset:offset + limit]

    return {"total": total, "items": paginated, "source_breakdown": {}}


@router.get("/item/{media_type}/{tmdb_id}")
def get_item_detail(
    media_type: str,
    tmdb_id: int,
    request: Request = None,
    db: Session = Depends(get_db),
    user: TentacleUser = Depends(get_user_from_request),
):
    """Library item detail. Requires a session (#74): the response carries the
    on-disk .strm path and the playlist tags for the title. The dashboard
    sends its cookie and the plugin forwards the caller's token."""
    if _sees_only_some(db, user):
        from services.family import visible_titles
        if (("series" if media_type == "series" else "movie"), tmdb_id) not in visible_titles(db, user):
            raise HTTPException(404, "Not found")
    if media_type == "movie":
        item = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
        if not item:
            raise HTTPException(404, "Movie not found")
        result = {
            "tmdb_id": item.tmdb_id,
            "title": item.title,
            "year": item.year,
            "overview": item.overview,
            "runtime": item.runtime,
            "rating": item.rating,
            "genres": item.genres,
            "poster_path": item.poster_path,
            "backdrop_path": item.backdrop_path,
            "source": item.source,
            "source_tag": item.source_tag,
            "tags": item.tags,
            "strm_path": item.strm_path,
            "date_added": item.date_added,
            "media_type": "movie",
        }
    elif media_type == "series":
        item = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
        if not item:
            raise HTTPException(404, "Series not found")
        result = {
            "tmdb_id": item.tmdb_id,
            "title": item.title,
            "year": item.year,
            "overview": item.overview,
            "genres": item.genres,
            "poster_path": item.poster_path,
            "backdrop_path": item.backdrop_path,
            "source": item.source,
            "source_tag": item.source_tag,
            "tags": item.tags,
            "strm_path": item.strm_path,
            "date_added": item.date_added,
            "media_type": "series",
            "following": item.sonarr_monitored or False,
            "status": item.status,
        }
    else:
        raise HTTPException(400, "Invalid media type")

    # strm_managed: False when the user has opted this title out of .strm
    # writing/repair (it stays in the catalog; the sync just leaves its files
    # alone). Only meaningful for provider-sourced titles.
    from services.ratings import scores_for
    result.update(scores_for(db, media_type, tmdb_id))
    result["strm_managed"] = not bool(item.strm_disabled)
    # On the duplicates rule's prefer-download list (#872)
    result["prefer_download"] = bool(item.prefer_download)
    # "Get a better copy" (#906): being looked for, or the download kept
    result["better_copy"] = None
    if media_type == "movie":
        from services import better_copy
        result["better_copy"] = better_copy.for_detail(db, tmdb_id)
    result["is_vod"] = bool(item.source and item.source.startswith("provider_"))

    # can_delete: True if downloaded content AND (admin OR user requested it)
    result["can_delete"] = False
    if item.source in ("radarr", "sonarr"):
        if user.is_admin:
            result["can_delete"] = True
        else:
            has_request = db.query(DownloadRequest).filter(
                DownloadRequest.tmdb_id == tmdb_id,
                DownloadRequest.media_type == media_type,
                DownloadRequest.user_id == user.id,
            ).first()
            from models.database import others_who_asked
            result["can_delete"] = bool(has_request) and not others_who_asked(db, user, tmdb_id, media_type)

    # Tentacle's own show page: its next episode is read ahead for Skip intro
    # (services/segments.py read_ahead; Jellyfin's pages tell it through the plugin)
    if media_type == "series" and item.jellyfin_item_id and user is not None and user.jellyfin_user_id:
        from services import segments
        segments.read_ahead_soon(user.jellyfin_user_id, item.jellyfin_item_id)

    # ▶ Play / Open in Jellyfin (services/watch_links.py)
    from services import watch_links
    links = watch_links.linker(db, request, user).links(media_type, tmdb_id, item.jellyfin_item_id)
    if links:
        result["jellyfin"] = links
    return result


@router.get("/watch/series/{tmdb_id}/season/{season}")
def get_episode_links(tmdb_id: int, season: int, request: Request, db: Session = Depends(get_db),
                      user: TentacleUser = Depends(get_user_from_request)):
    """▶ Play / Open in Jellyfin for each episode of a season the caller can
    watch: {"episodes": {"<number>": {"play", "open"}}}. Jellyfin is asked as
    the caller, so it lists only what they may open."""
    from services import watch_links
    from services.family import FamilyError, dashed, jellyfin
    links = watch_links.linker(db, request, user)
    series_id = links.item_id("series", tmdb_id)
    if not series_id or not user.jellyfin_user_id:
        return {"episodes": {}}
    try:
        res = jellyfin(db).get(f"/Shows/{series_id}/Episodes", userId=dashed(user.jellyfin_user_id),
                               season=season, EnableImages="false",
                               EnableUserData="false") or {}
    except (FamilyError, requests.RequestException) as e:
        logger.info(f"Episode links for tmdb:{tmdb_id} S{season} not read from Jellyfin: {e}")
        return {"episodes": {}}
    out = {}
    for ep in res.get("Items") or []:
        num = ep.get("IndexNumber")
        if num is None or ep.get("ParentIndexNumber") not in (None, season) or str(num) in out:
            continue
        if ep.get("LocationType") == "Virtual":
            continue
        out[str(num)] = links.links_for_item(ep.get("Id"))
    return {"episodes": {k: v for k, v in out.items() if v}}


def _get_followers_for_series(db, tmdb_id: int) -> list:
    """Return user IDs that have a DownloadRequest for this series (i.e. followers)."""
    return [
        dr.user_id for dr in
        db.query(DownloadRequest.user_id).filter(
            DownloadRequest.tmdb_id == tmdb_id,
            DownloadRequest.media_type == "series",
        ).all()
    ]


def _arr_copy_in_jellyfin(jf, tmdb_id: int, media_type: str, arr_folder: str) -> Optional[str]:
    """The Jellyfin item of the Radarr/Sonarr copy of a title: the one with
    this TMDB id whose folder is the app's folder (by name; the apps and
    Jellyfin mount it at different prefixes), never a VOD .strm. None when
    Jellyfin no longer lists it."""
    want = _path_tail(arr_folder, 1)
    jf_type = "Movie" if media_type == "movie" else "Series"
    for item in jf._fetch_all_items(jf_type):
        if (item.get("ProviderIds") or {}).get("Tmdb") != str(tmdb_id):
            continue
        path = (jf.get_item_by_id(item["Id"]) or {}).get("Path") or ""
        if path.lower().endswith(".strm"):
            continue
        folder = path.replace("\\", "/").rsplit("/", 1)[0] if media_type == "movie" else path
        if want and _path_tail(folder, 1) == want and (media_type == "movie" or _has_downloaded_episode(jf, item["Id"])):
            return item["Id"]
    return None


def _has_downloaded_episode(jf, series_id: str) -> bool:
    """A show's path is its folder, and the VOD copy's folder has the same name
    as Sonarr's ("<Title> (<Year>)"): the download is the show with an episode
    file that is not a .strm. A listing that fails counts as no."""
    try:
        data = jf._get("/Items", params={"ParentId": series_id, "Recursive": "true",
                                         "IncludeItemTypes": "Episode", "Fields": "Path", "Limit": 50,
                                         "EnableImages": "false", "EnableUserData": "false"})
    except Exception:
        return False
    return any((e.get("Path") or "") and not (e.get("Path") or "").lower().endswith(".strm")
               for e in ((data or {}).get("Items") or []))


def _cleanup_playlists_all_users(tmdb_id: int, media_type: str, jellyfin_item_id: str = None,
                                 arr_folder: str = None):
    """Background: remove an item from all users' playlists.

    arr_folder: the Radarr/Sonarr folder of a deleted download. Only the item
    in that folder (for a show: with a downloaded episode) is removed; "the first item with this TMDB id" can be the
    VOD copy that stays (#296)."""
    from models.database import SessionLocal
    from services.jellyfin import JellyfinService
    from services.smartlists import remove_item_from_playlists
    cleanup_db = SessionLocal()
    try:
        jf_url = get_setting(cleanup_db, "jellyfin_url", "")
        jf_key = get_setting(cleanup_db, "jellyfin_api_key", "")
        if not jf_url or not jf_key:
            return

        # Find the Jellyfin item ID if not provided
        jf_item_id = jellyfin_item_id
        if not jf_item_id:
            users = cleanup_db.query(TentacleUser).all()
            if not users:
                return
            jf = JellyfinService(jf_url, jf_key, users[0].jellyfin_user_id)
            if arr_folder:
                jf_item_id = _arr_copy_in_jellyfin(jf, tmdb_id, media_type, arr_folder)
            else:
                jf_type = "Movie" if media_type == "movie" else "Series"
                jf_item = jf.search_by_tmdb_id(tmdb_id, media_type=jf_type)
                jf_item_id = jf_item["Id"] if jf_item else None

        if not jf_item_id:
            logger.debug(f"No Jellyfin item found for tmdb:{tmdb_id}, skipping playlist cleanup")
            return

        users = cleanup_db.query(TentacleUser).all()
        total_removed = 0
        for user in users:
            try:
                result = remove_item_from_playlists(cleanup_db, jf_item_id, user.id)
                total_removed += result.get("removed_from", 0)
            except Exception as e:
                logger.warning(f"Playlist cleanup for user {user.id} failed: {e}")
        if total_removed:
            from services.smartlists import bump_playlist_version, _notify_jellyfin_plugin
            bump_playlist_version()
            _notify_jellyfin_plugin(cleanup_db)
            logger.info(f"Playlist cleanup for tmdb:{tmdb_id}: removed from {total_removed} playlists across {len(users)} users")
    except Exception as e:
        logger.warning(f"Playlist cleanup failed for tmdb:{tmdb_id}: {e}")
    finally:
        cleanup_db.close()


def _deletion_authorised(request: Request, db: Session, media_type: str, tmdb_id: int) -> bool:
    """Internal secret, an admin, or Jellyfin confirming it forwarded this deletion."""
    from routers.auth import _has_internal_secret, get_user_from_request
    if _has_internal_secret(request, db):
        return True
    try:
        if get_user_from_request(request, db).is_admin:
            return True
    except HTTPException:
        pass
    jf_url, jf_key = get_setting(db, "jellyfin_url", ""), get_setting(db, "jellyfin_api_key", "")
    if not (jf_url and jf_key):
        return False
    try:
        r = requests.post(f"{jf_url.rstrip('/')}/Tentacle/Deletions/{media_type}/{tmdb_id}/Confirm",
                          headers=jf_headers(jf_key), timeout=5)
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"[Library] Could not ask Jellyfin to confirm a deletion: {e}")
        return False


def _path_tail(path: str, parts: int) -> Optional[str]:
    bits = [b for b in (path or "").replace("\\", "/").split("/") if b]
    return "/".join(bits[-parts:]) if len(bits) >= parts else None


def _deleted_copy_is_rows(item, media_type: str, path: Optional[str]) -> bool:
    """Whether the item Jellyfin deleted was this row's copy (#296). The same
    title can be in Jellyfin twice (the VOD .strm and a download in another
    library), and the plugin reports a deletion by TMDB id. With the deleted
    item's path (plugins from #296 on), compare it to the row's own files by
    their last parts (folder/file for a film, the show folder for a series):
    Jellyfin, Radarr/Sonarr and Tentacle mount them at different prefixes.
    Without one (an older plugin), a VOD copy whose .strm is still on disk was
    not the one deleted; anything else is taken as before.

    A VOD copy still on disk (its .strm, or its show folder) was not the one
    deleted, whatever the path says: Sonarr and Tentacle both name a show's
    folder "<Title> (<Year>)", so in separate libraries the download's folder
    has the VOD folder's name, and the one-part comparison matched it.
    Jellyfin deletes a copy's files (a show's whole folder) before the plugin
    forwards the deletion, so a copy it really deleted is gone from disk."""
    parts = 2 if media_type == "movie" else 1
    download = getattr(item, "radarr_path" if media_type == "movie" else "sonarr_path", None)
    own = [p for p in (item.strm_path, download) if p]
    tail = _path_tail(path, parts) if path else None
    if item.strm_path:
        try:
            on_disk = Path(item.strm_path).exists()
        except OSError:
            on_disk = False  # can't tell: decide by the path, as before
        if on_disk:
            if tail and _path_tail(item.strm_path, parts) == tail:
                logger.info(f"[Library] Jellyfin deleted {path}, which has the name of this title's "
                            f"VOD copy {item.strm_path}; that is still on disk, so the row stays "
                            f"(another copy, or a mount that lags Jellyfin's)")
            return False
    if tail and own:
        return any(_path_tail(p, parts) == tail for p in own)
    return True


@router.delete("/item/{media_type}/{tmdb_id}")
def delete_library_item(
    media_type: str,
    tmdb_id: int,
    request: Request,
    db: Session = Depends(get_db),
    item_id: Optional[str] = None,
    path: Optional[str] = None,
):
    """Lightweight: remove from Tentacle DB + playlists only (Jellyfin item already gone).

    Called by the C# plugin's ItemRemoved handler (a server-side hosted service with no
    user context) when items are deleted through Jellyfin's native UI. It took no
    authentication, so one stray request on the LAN removed a title from the catalogue
    and from every user's playlists, and deleted request history a scan cannot rebuild
    (#139). The plugin has no shared secret, so the backend asks Jellyfin instead:
    the plugin records each deletion it forwards and confirms it once (POST
    /Tentacle/Deletions/{type}/{id}/Confirm, with the server's API key). The internal
    secret or an admin session is also accepted; the "no users yet" bootstrap pass is
    not. Anything else is refused with 403 before the catalogue is looked at, so the
    answer cannot be used to probe it.
    """
    if media_type not in ("movie", "series"):
        raise HTTPException(400, "Invalid media type")
    if not _deletion_authorised(request, db, media_type, tmdb_id):
        logger.warning(f"[Library] Refused a delete of {media_type} tmdb:{tmdb_id} that Jellyfin "
                       f"did not report (from {request.client.host if request.client else '?'})")
        raise HTTPException(403, "Not a deletion Jellyfin reported")

    model = Movie if media_type == "movie" else Series
    item = db.query(model).filter(model.tmdb_id == tmdb_id).first()
    if not item:
        # Nothing of this title is in the catalogue, so there is no deletion to
        # mirror. Stop here: the request history and the duplicate tombstones
        # are not ours to drop on a title we never had, and a library scan that
        # drops thousands of items would otherwise open thousands of playlist
        # sweeps for rows that don't exist.
        logger.info(
            f"[Library] Jellyfin reported {media_type} tmdb:{tmdb_id} deleted, "
            f"but it is not in the catalogue — nothing to clean up"
        )
        return {"success": True, "deleted": False}

    title = item.title if hasattr(item, "title") else str(tmdb_id)
    from services.bad_copy import is_replacing
    if not _deleted_copy_is_rows(item, media_type, path):
        # Another copy of the title was deleted (e.g. a download next to the
        # VOD copy): the row's own copy is still there, so the row stays. Only
        # a pending pairing goes -- one copy is left; a "keep downloaded"
        # tombstone stays. The deleted download's request goes with it, as the
        # Radarr/Sonarr delete webhooks do.
        db.query(Duplicate).filter(
            Duplicate.tmdb_id == tmdb_id,
            Duplicate.media_type == media_type,
            Duplicate.resolution == "pending",
        ).delete()
        if (item.source or "").startswith("provider_") and not is_replacing(db, media_type, tmdb_id):
            db.query(DownloadRequest).filter(
                DownloadRequest.tmdb_id == tmdb_id,
                DownloadRequest.media_type == media_type,
            ).delete()
        db.commit()
        logger.info(f"[Library] Jellyfin deleted another copy of {media_type} '{title}' (tmdb:{tmdb_id}, "
                    f"{path or 'no path'}); its catalogue row stays")
        if item_id:
            threading.Thread(target=_cleanup_playlists_all_users,
                             args=(tmdb_id, media_type, item_id), daemon=True).start()
        return {"success": True, "deleted": False}

    db.delete(item)

    # Also clean up DownloadRequest + duplicate tombstones (a deliberate full
    # delete is a clean slate — the title may re-import from VOD later).
    # Not while a bad copy is being replaced: the request still stands.
    if not is_replacing(db, media_type, tmdb_id):
        db.query(DownloadRequest).filter(
            DownloadRequest.tmdb_id == tmdb_id,
            DownloadRequest.media_type == media_type,
        ).delete()
    db.query(Duplicate).filter(
        Duplicate.tmdb_id == tmdb_id,
        Duplicate.media_type == media_type,
    ).delete()
    db.commit()

    log_deletion(db, kind="jellyfin-delete", name=title, media_type=media_type, reason="webhook",
                 detail="Deleted in Jellyfin — Tentacle DB record and playlists cleaned up")
    emit_library_event(f"{media_type}_removed", {"tmdb_id": tmdb_id, "media_type": media_type})

    # Remove the deleted item from all users' playlists in background, by its
    # own id. Never "the first item with this TMDB id": after the delete that
    # can only be a surviving copy (#296). Without an id (an older plugin), the
    # next playlist refresh prunes the dead entry.
    if item_id:
        threading.Thread(
            target=_cleanup_playlists_all_users,
            args=(tmdb_id, media_type, item_id),
            daemon=True,
        ).start()

    return {"success": True, "deleted": True}


@router.delete("/delete-download/{tmdb_id}")
def delete_download(
    tmdb_id: int,
    media_type: str,
    request: Request,
    jellyfin_item_id: str = None,
    db: Session = Depends(get_db),
):
    """Full delete: permission check, delete from Radarr/Sonarr + Jellyfin + Tentacle DB + playlists.

    Non-admin users can only delete content they requested (via DownloadRequest table).
    Admin users can delete any downloaded content.
    Pass jellyfin_item_id to skip the expensive library search.
    """
    if media_type not in ("movie", "series"):
        raise HTTPException(400, "Invalid media type")

    user = get_user_from_request(request, db)

    # Permission check
    if not user.is_admin:
        has_request = db.query(DownloadRequest).filter(
            DownloadRequest.tmdb_id == tmdb_id,
            DownloadRequest.media_type == media_type,
            DownloadRequest.user_id == user.id,
        ).first()
        if not has_request:
            raise HTTPException(403, "You can only delete content you requested")
        from models.database import acts_for_everyone_refusal
        refusal = acts_for_everyone_refusal(db, user, tmdb_id, media_type)
        if refusal:
            # Someone else asked for it too (#959): the files stay for them.
            # Refused rather than "deleted" (every client reads a 2xx as gone).
            raise HTTPException(409, refusal)

    # Check item exists in Tentacle DB
    model = Movie if media_type == "movie" else Series
    item = db.query(model).filter(model.tmdb_id == tmdb_id).first()
    if not item:
        raise HTTPException(404, "Item not found in library")

    # Check it's downloaded content (not VOD)
    if hasattr(item, "source") and item.source not in ("radarr", "sonarr"):
        raise HTTPException(400, "Only downloaded content can be deleted from here")

    title = item.title if hasattr(item, "title") else str(tmdb_id)

    # Use provided Jellyfin item ID or fall back to search
    from services.jellyfin import JellyfinService
    jf_url = get_setting(db, "jellyfin_url", "")
    jf_key = get_setting(db, "jellyfin_api_key", "")
    jf_item_id = _validate_jellyfin_item_id(jellyfin_item_id) if jellyfin_item_id else None
    jf_path = None      # the item's path as Jellyfin sees it
    jf = None
    if jf_url and jf_key:
        jf = JellyfinService(jf_url, jf_key, user.jellyfin_user_id)
        jf_type = "Movie" if media_type == "movie" else "Series"
        if jf_item_id:
            # The permission check above is about tmdb_id; the id actually
            # deleted is this caller-supplied one. Only use it if it IS that
            # title — otherwise a user who requested one film could delete any
            # item in Jellyfin (another user's film, a collection, a library
            # folder) by passing its id. Fetched through the user-scoped path,
            # so it must also be an item this user can see.
            try:
                supplied = jf.get_item_by_id(jf_item_id) or {}
            except Exception as e:
                # Already gone from Jellyfin (a retried fire-and-forget delete)
                # or not visible to this user: either way it is not the title
                # we were asked about. Fall back to the lookup below.
                logger.info(f"Delete-download tmdb:{tmdb_id}: supplied Jellyfin id {jf_item_id} "
                            f"could not be read ({e}) — ignoring it")
                supplied = {}
            if (supplied.get("Type") != jf_type
                    or (supplied.get("ProviderIds") or {}).get("Tmdb") != str(tmdb_id)):
                logger.warning(
                    f"Delete-download tmdb:{tmdb_id}: supplied Jellyfin id {jf_item_id} is not "
                    f"that {jf_type.lower()} — ignoring it (user={user.display_name})")
                jf_item_id = None
            else:
                jf_path = supplied.get("Path")
        if not jf_item_id:
            # Only the item of the file (a show: the folder) deleted below. By
            # TMDB id alone it could be another copy, a 4K one or a stream, and
            # Jellyfin deletes the files with the item. None: Jellyfin's next
            # scan drops the item.
            from services.media_files import arr_path_parts
            arr_path = item.radarr_path if media_type == "movie" else item.sonarr_path
            jf_item = jf.search_by_tmdb_id(tmdb_id, media_type=jf_type, with_path=True,
                                           file_name=(arr_path_parts(arr_path) or [None])[-1])
            jf_item_id = jf_item["Id"] if jf_item else None
            jf_path = jf_item.get("Path") if jf_item else None

    # Delete from Radarr/Sonarr (removes files from disk). Track whether the
    # backend that owns the files was attempted and whether it actually succeeded
    # so we don't claim success — and don't drop the DB record — when the disk
    # files may still be present (which would orphan them outside Tentacle).
    radarr_deleted = False
    sonarr_deleted = False
    arr_attempted = False
    arr_ok = True
    try:
        if media_type == "movie":
            radarr_url = get_setting(db, "radarr_url", "")
            radarr_key = get_setting(db, "radarr_api_key", "")
            if radarr_url and radarr_key:
                arr_attempted = True
                from services.radarr import RadarrService
                radarr = RadarrService(radarr_url, radarr_key)
                radarr_deleted = radarr.delete_movie(tmdb_id, delete_files=True)
                arr_ok = bool(radarr_deleted)
        else:
            sonarr_url = get_setting(db, "sonarr_url", "")
            sonarr_key = get_setting(db, "sonarr_api_key", "")
            if sonarr_url and sonarr_key:
                arr_attempted = True
                from services.sonarr import SonarrService
                sonarr = SonarrService(sonarr_url, sonarr_key)
                sonarr_deleted = sonarr.delete_series(tmdb_id, delete_files=True)
                arr_ok = bool(sonarr_deleted)
    except Exception as e:
        arr_ok = False
        logger.error(f"Delete-download tmdb:{tmdb_id} ({media_type}): Radarr/Sonarr delete error: {e}")

    # If the *arr backend was configured and attempted but failed, the files are
    # still on disk. Abort: keep the Tentacle DB record (and playlists) so the
    # user can retry / the nightly orphan sweep can reconcile, and surface 502.
    if arr_attempted and not arr_ok:
        logger.warning(
            f"Delete-download tmdb:{tmdb_id} ({media_type}): backend delete failed — "
            f"keeping DB record for retry (user={user.display_name})"
        )
        raise HTTPException(502, f"Failed to delete '{title}' from {'Radarr' if media_type == 'movie' else 'Sonarr'} — files may still exist")

    # Delete from Jellyfin
    jf_deleted = False
    jf_result = "item not found"
    if jf_item_id and jf_url and jf_key:
        jf_deleted = jf.delete_item(jf_item_id)
        jf_result = "yes" if jf_deleted else "refused"
        # DELETE /Items also deletes the files, which Jellyfin refuses when its
        # media folders are read-only. Radarr/Sonarr has removed them already:
        # tell Jellyfin the path is gone, and it drops the item within a minute
        # or so. Without that it stayed on Home until the next library scan (#910).
        if not jf_deleted and jf_path and (radarr_deleted or sonarr_deleted):
            if jf.notify_media_updated([jf_path], "Deleted"):
                jf_result = "refused, told that the files are gone"

    # Delete from Tentacle DB (+ duplicate tombstones — deliberate delete is a
    # clean slate, the title may legitimately re-import from VOD later)
    db.delete(item)
    db.query(DownloadRequest).filter(
        DownloadRequest.tmdb_id == tmdb_id,
        DownloadRequest.media_type == media_type,
    ).delete()
    db.query(Duplicate).filter(
        Duplicate.tmdb_id == tmdb_id,
        Duplicate.media_type == media_type,
    ).delete()
    db.commit()

    arr_name = "Radarr" if media_type == "movie" else "Sonarr"
    log_deletion(db, kind="download-delete", name=title, media_type=media_type, reason="manual",
                 user_name=user.display_name,
                 detail=f"{arr_name} delete (files removed): {'yes' if (radarr_deleted or sonarr_deleted) else 'not configured'}; "
                        f"Jellyfin delete: {jf_result}")

    emit_library_event(f"{media_type}_removed", {
        "tmdb_id": tmdb_id, "title": title, "media_type": media_type,
    })

    # Remove from all users' playlists in background
    if jf_item_id:
        threading.Thread(
            target=_cleanup_playlists_all_users,
            args=(tmdb_id, media_type, jf_item_id),
            daemon=True,
        ).start()

    logger.info(
        f"Delete-download tmdb:{tmdb_id} ({media_type}): "
        f"radarr={radarr_deleted}, sonarr={sonarr_deleted}, "
        f"jellyfin={jf_deleted} ({jf_result}), user={user.display_name}"
    )

    # jf_deleted may be False if the item wasn't found in Jellyfin (already gone) —
    # that's not a failure for the caller, but report it so clients can react.
    return {
        "success": True,
        "deleted": True,
        "title": title,
        "radarr_deleted": radarr_deleted,
        "sonarr_deleted": sonarr_deleted,
        "jellyfin_deleted": jf_deleted,
    }


@router.get("/tmdb/{media_type}/{tmdb_id}")
def get_tmdb_detail(
    media_type: str,
    tmdb_id: int,
    db: Session = Depends(get_db),
    user: TentacleUser = Depends(get_user_from_request),
):
    """Fetch item details from TMDB (for items not in library).

    Requires a session: this spends the server's TMDB token on behalf of the
    caller, so leaving it open turns Tentacle into a free TMDB proxy."""
    from services.tmdb import get_tmdb_token
    bearer = get_tmdb_token(db)
    data_dir = get_setting(db, "data_dir", "/data")
    tmdb = TMDBService(bearer, data_dir)
    if media_type == "series":
        details = tmdb.get_series_details(tmdb_id)
    else:
        details = tmdb.get_movie_details(tmdb_id)
    if not details:
        raise HTTPException(404, "Not found on TMDB")
    from services.ratings import scores_for
    return {**details, **scores_for(db, "series" if media_type == "series" else "movie", tmdb_id)}


@router.get("/following")
def get_following_series(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request),
                         request: Request = None):
    """Return series being followed for new episodes by the current user."""
    # Get TMDB IDs this user has requested (their downloads)
    user_tmdb_ids = {
        dr.tmdb_id for dr in
        db.query(DownloadRequest.tmdb_id).filter(
            DownloadRequest.user_id == user.id,
            DownloadRequest.media_type == "series",
        ).all()
    }

    series = db.query(Series).filter(
        Series.sonarr_monitored == True,
        or_(Series.status == None, ~Series.status.in_(["Ended", "Canceled"])),
    ).order_by(Series.title).all()

    # Admin sees all followed series; non-admin only sees series they requested
    if not user.is_admin:
        series = [s for s in series if s.tmdb_id in user_tmdb_ids]

    from services import watch_links
    return watch_links.linker(db, request, user).attach([
        {
            "tmdb_id": s.tmdb_id,
            "title": s.title,
            "year": s.year,
            "poster_path": s.poster_path,
            "genres": s.genres,
            "source": s.source,
            "source_tag": s.source_tag,
            "tags": s.tags,
            "media_type": "series",
            "date_added": s.date_added,
            "following": True,
            "status": s.status,
            "jellyfin_item_id": s.jellyfin_item_id,
        }
        for s in series
    ])


class StrmManagedBody(BaseModel):
    enabled: bool               # False = stop writing/repairing .strm for this title
    delete_files: bool = False  # also remove the .strm/.nfo Tentacle wrote


@router.get("/strm-managed", dependencies=[Depends(require_admin)])
def list_strm_unmanaged(db: Session = Depends(get_db)):
    """The titles whose .strm files Tentacle doesn't write or repair (the
    admins' list on Health → Duplicates)."""
    rows = [{"media_type": "movie", "tmdb_id": m.tmdb_id, "title": m.title}
            for m in db.query(Movie).filter(Movie.strm_disabled.is_(True)).all()]
    rows += [{"media_type": "series", "tmdb_id": s.tmdb_id, "title": s.title}
             for s in db.query(Series).filter(Series.strm_disabled.is_(True)).all()]
    return sorted(rows, key=lambda r: (r["title"] or "").casefold())


@router.post("/strm-managed/{media_type}/{tmdb_id}")
def set_strm_managed(media_type: str, tmdb_id: int, body: StrmManagedBody,
                     db: Session = Depends(get_db),
                     user: TentacleUser = Depends(require_admin)):
    """Turn .strm management on or off for one title.

    Switching it off keeps the title in the catalog (Discover, tags, playlists
    all behave as before) but stops the sync from writing or repairing its
    .strm files — for shows the user has deliberately moved to downloaded
    copies, typically because the provider's stream is broken. Without this the
    nightly sync regenerates every .strm, and in a merged folder the download
    and the stream fight each other.
    """
    if media_type not in ("movie", "series"):
        raise HTTPException(400, "media_type must be 'movie' or 'series'")
    Model = Movie if media_type == "movie" else Series
    item = db.query(Model).filter(Model.tmdb_id == tmdb_id).first()
    if not item:
        raise HTTPException(404, f"No {media_type} with tmdb_id {tmdb_id}")

    item.strm_disabled = not body.enabled
    # The VOD sweep skips opted-out titles, so a missing-file mark set before
    # the opt-out is never cleared by it. Left in place, that stale mark would
    # count as the first strike on the first sweep after re-enabling.
    item.file_missing_since = None
    deleted = 0
    if not body.enabled and body.delete_files and item.strm_path:
        # Removes only the .strm/.nfo Tentacle wrote — downloaded episodes in
        # the same folder are left alone.
        deleted = (delete_movie_files(item.strm_path) if media_type == "movie"
                   else delete_series_files(item.strm_path))
        log_deletion(db, kind="strm-optout", name=item.title, media_type=media_type,
                     reason="manual",
                     user_name=getattr(user, "display_name", None),  # None in bootstrap mode
                     detail=f"{deleted} .strm/.nfo file(s) removed — .strm management disabled")
    db.commit()

    logger.info(
        f"[Library] .strm management {'enabled' if body.enabled else 'disabled'} for "
        f"{media_type} '{item.title}' (tmdb:{tmdb_id})"
        + (f", {deleted} file(s) removed" if deleted else "")
    )
    return {"success": True, "strm_managed": body.enabled, "files_deleted": deleted}


class FollowBody(BaseModel):
    follow: bool


@router.post("/follow/{tmdb_id}")
def toggle_follow(tmdb_id: int, body: FollowBody, db: Session = Depends(get_db),
                  user: TentacleUser = Depends(get_user_from_request)):
    """Enable or disable following for new episodes on a series. Requires auth
    (dashboard cookie or the plugin-forwarded user token)."""
    from services.sonarr import SonarrService

    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        raise HTTPException(400, "Sonarr not configured")

    sonarr = SonarrService(sonarr_url, sonarr_key)
    success = sonarr.set_follow(tmdb_id, body.follow)
    if not success:
        raise HTTPException(400, "Series not found in Sonarr")

    # Update local DB
    series = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
    if series:
        series.sonarr_monitored = body.follow
        db.commit()

    return {"success": True, "following": body.follow}


# ── Wrong movie: mislabelled provider streams ─────────────────────────────────
# See services/wrong_match.py. Admin only: removing a VOD title and blocking its
# stream affects every user.

@router.post("/wrong-match/movie/{tmdb_id}")
def report_wrong_match(tmdb_id: int, db: Session = Depends(get_db),
                       user: Optional[TentacleUser] = Depends(require_admin)):
    """This VOD movie plays a different film: block its stream, remove the copy."""
    from services.wrong_match import WrongMatchError, block_and_remove_movie
    try:
        result = block_and_remove_movie(db, tmdb_id, user_name=user.display_name if user else None)
    except WrongMatchError as e:
        raise HTTPException(e.status, str(e))
    emit_library_event("movie_removed", {"tmdb_id": tmdb_id, "media_type": "movie"})
    return result


@router.get("/match-suspects", dependencies=[Depends(require_admin)])
def list_match_suspects(db: Session = Depends(get_db)):
    """VOD movies whose played length is far from their TMDB runtime."""
    from models.database import MatchSuspect
    rows = db.query(MatchSuspect).filter(MatchSuspect.dismissed == False).order_by(  # noqa: E712
        MatchSuspect.detected_at.desc()).all()
    posters = {m.tmdb_id: m.poster_path for m in db.query(Movie.tmdb_id, Movie.poster_path).filter(
        Movie.tmdb_id.in_([r.tmdb_id for r in rows])).all()} if rows else {}
    return {"suspects": [{
        "tmdb_id": r.tmdb_id, "media_type": r.media_type, "title": r.title,
        "expected_minutes": r.expected_minutes, "actual_minutes": r.actual_minutes,
        "jellyfin_item_id": r.jellyfin_item_id, "poster_path": posters.get(r.tmdb_id), "reason": r.reason,
        "detail": r.detail, "suggested_tmdb_id": r.suggested_tmdb_id,
        "detected_at": r.detected_at.isoformat() + "Z" if r.detected_at else None,
    } for r in rows]}


@router.post("/match-suspects/{tmdb_id}/dismiss", dependencies=[Depends(require_admin)])
def dismiss_match_suspect(tmdb_id: int, db: Session = Depends(get_db)):
    """It really is the right film (a different cut, say) — stop flagging it."""
    from models.database import MatchSuspect
    row = db.query(MatchSuspect).filter(MatchSuspect.tmdb_id == tmdb_id,
                                        MatchSuspect.media_type == "movie").first()
    if not row:
        raise HTTPException(404, "Not flagged")
    row.dismissed = True
    db.commit()
    return {"ok": True}


@router.post("/match-suspects/{tmdb_id}/undo-follow")
def undo_follow(tmdb_id: int, db: Session = Depends(get_db),
                user: Optional[TentacleUser] = Depends(require_admin)):
    """A fix followed a re-listed stream that is not that film: put it back."""
    from services.wrong_match import WrongMatchError, undo_followed_fix
    try:
        return undo_followed_fix(db, tmdb_id, user_name=user.display_name if user else None)
    except WrongMatchError as e:
        raise HTTPException(e.status, str(e))


@router.post("/match-suspects/check", dependencies=[Depends(require_admin)])
def check_match_suspects_now(db: Session = Depends(get_db)):
    from services.stream_evidence import TMDB_MANUAL_CAP, check_stream_evidence
    from services.wrong_match import check_runtime_mismatches
    result = check_runtime_mismatches(db)
    evidence = check_stream_evidence(db, cap=TMDB_MANUAL_CAP, wait=False)
    from services import live_updates
    live_updates.publish("health", admins=True)
    return {**result, "evidence": evidence,
            "flagged": (result.get("flagged") or 0) + (evidence.get("flagged") or 0)}


@router.get("/blocked-streams", dependencies=[Depends(require_admin)])
def list_blocked_streams(db: Session = Depends(get_db)):
    from models.database import BlockedStream, Provider
    names = {p.id: p.name for p in db.query(Provider.id, Provider.name).all()}
    return {"blocked": [{
        "id": b.id, "provider": names.get(b.provider_id, f"provider {b.provider_id}"),
        "media_type": b.media_type, "stream": b.stream_key if b.stream_key.isdigit() else "(stream URL)",
        "tmdb_id": b.tmdb_id, "title": b.title, "reason": b.reason, "blocked_by": b.blocked_by,
        "created_at": b.created_at.isoformat() + "Z" if b.created_at else None,
    } for b in db.query(BlockedStream).order_by(BlockedStream.created_at.desc()).all()]}


@router.delete("/blocked-streams/{block_id}", dependencies=[Depends(require_admin)])
def unblock_stream(block_id: int, db: Session = Depends(get_db)):
    """Undo a block; the stream is imported again on the next sync."""
    from models.database import BlockedStream
    row = db.query(BlockedStream).filter(BlockedStream.id == block_id).first()
    if not row:
        raise HTTPException(404, "Not blocked")
    db.delete(row)
    db.commit()
    return {"ok": True}


class FixMatchBody(BaseModel):
    tmdb_id: int


@router.get("/fix-match/movie/{tmdb_id}/suggestions", dependencies=[Depends(require_admin)])
def fix_match_suggestions(tmdb_id: int, q: Optional[str] = None, db: Session = Depends(get_db)):
    """Films this VOD movie might really be — ranked by its real length when known."""
    from services.wrong_match import WrongMatchError, suggest_matches
    try:
        return suggest_matches(db, tmdb_id, q)
    except WrongMatchError as e:
        raise HTTPException(e.status, str(e))


class ReplaceCopyBody(BaseModel):
    season_number: Optional[int] = None
    episode_number: Optional[int] = None


@router.post("/replace/{media_type}/{tmdb_id}")
def replace_copy(media_type: str, tmdb_id: int, body: ReplaceCopyBody, db: Session = Depends(get_db),
                 user: TentacleUser = Depends(get_user_from_request)):
    """'Bad copy? Get another one': blocklist the release a downloaded file came
    from, delete the file and search for a different one. A movie, or one
    episode (season_number + episode_number). Admin, or whoever requested it."""
    from services.bad_copy import BadCopyError, replace_episode, replace_movie
    if media_type not in ("movie", "series"):
        raise HTTPException(400, "Invalid media type")
    if not user.is_admin and not db.query(DownloadRequest).filter(
            DownloadRequest.tmdb_id == tmdb_id, DownloadRequest.media_type == media_type,
            DownloadRequest.user_id == user.id).first():
        raise HTTPException(403, "You can only replace content you requested")
    from models.database import acts_for_everyone_refusal
    refusal = acts_for_everyone_refusal(db, user, tmdb_id, media_type)
    if refusal:
        raise HTTPException(409, refusal)
    try:
        if media_type == "movie":
            result = replace_movie(db, tmdb_id, user_name=user.display_name)
        else:
            if body.season_number is None or body.episode_number is None:
                raise HTTPException(400, "Which episode? (season_number and episode_number)")
            result = replace_episode(db, tmdb_id, body.season_number, body.episode_number,
                                     user_name=user.display_name)
    except BadCopyError as e:
        raise HTTPException(e.status, str(e))
    try:
        from routers.activity import invalidate_wanted_cache
        invalidate_wanted_cache()
    except Exception:
        pass
    return result


@router.get("/fix-match/movie/{tmdb_id}/frames", dependencies=[Depends(require_admin)])
def fix_match_frames(tmdb_id: int, db: Session = Depends(get_db)):
    """A few stills from the stream, for when its length and language aren't enough."""
    from services.wrong_match import WrongMatchError, stream_frames
    try:
        return stream_frames(db, tmdb_id)
    except WrongMatchError as e:
        raise HTTPException(e.status, str(e))


@router.post("/fix-match/movie/{tmdb_id}")
def fix_match(tmdb_id: int, body: FixMatchBody, db: Session = Depends(get_db),
              user: Optional[TentacleUser] = Depends(require_admin)):
    """This VOD movie is really `body.tmdb_id`: move it there and keep it there."""
    from services.wrong_match import WrongMatchError, rematch_movie
    try:
        result = rematch_movie(db, tmdb_id, body.tmdb_id, user_name=user.display_name if user else None)
    except WrongMatchError as e:
        raise HTTPException(e.status, str(e))
    emit_library_event("movie_removed", {"tmdb_id": tmdb_id, "media_type": "movie"})
    return result


# ── Folders Radarr/Sonarr don't know about (#871, services/untracked.py) ──

class UntrackedAddBody(BaseModel):
    kind: str
    folder: str
    tmdb_id: Optional[int] = None
    monitored: bool = False


class UntrackedSureBody(BaseModel):
    monitored: bool = False


class UntrackedOptionsBody(BaseModel):
    auto_add: Optional[bool] = None
    monitored: Optional[bool] = None


def _untracked_options(db) -> dict:
    return {"auto_add": (get_setting(db, "untracked_auto_add", "false") or "").lower() == "true",
            "monitored": (get_setting(db, "untracked_monitored", "false") or "").lower() == "true"}


def _rescan_after_add(kinds: set) -> None:
    """Radarr/Sonarr read the folder right after the add; Tentacle's own scan
    then picks the titles up as downloaded, a little later."""
    import routers.radarr as radarr_router
    import routers.sonarr as sonarr_router

    def run():
        for kind, mod in (("movie", radarr_router), ("series", sonarr_router)):
            if kind in kinds and not mod._scan_running:
                mod._scan_running = True
                mod._run_scan_background()

    timer = threading.Timer(30, run)
    timer.daemon = True
    timer.start()


@router.get("/untracked", dependencies=[Depends(require_admin)])
def list_untracked(db: Session = Depends(get_db)):
    """Folders in the movie/show library Radarr/Sonarr don't know about.
    Read-only; an old (or no) list starts a check in the background."""
    from services import untracked
    if untracked.stale():
        untracked.scan_in_background()
    return {**untracked.state(), "options": _untracked_options(db)}


@router.post("/untracked/scan", dependencies=[Depends(require_admin)])
def rescan_untracked():
    from services import untracked
    untracked.scan_in_background()
    return untracked.state()


@router.post("/untracked/add", dependencies=[Depends(require_admin)])
def add_untracked(body: UntrackedAddBody, db: Session = Depends(get_db)):
    """Tell Radarr/Sonarr to use this folder as it is: the default quality
    profile, no search; nothing is downloaded, moved or renamed."""
    from services import untracked
    from services.media_requests import RequestRefused
    if body.kind not in ("movie", "series"):
        raise HTTPException(400, "kind must be movie or series")
    try:
        outcome, reason = untracked.add(db, body.kind, body.folder, tmdb_id=body.tmdb_id,
                                        monitored=body.monitored)
    except RequestRefused as e:
        raise HTTPException(e.status, e.message)
    if outcome == "failed":
        raise HTTPException(409, reason or "It wasn't added.")
    _rescan_after_add({body.kind})
    return {"outcome": outcome, "count": untracked.state()["count"]}


@router.post("/untracked/add-sure", dependencies=[Depends(require_admin)])
def add_untracked_sure(body: UntrackedSureBody, db: Session = Depends(get_db)):
    from services import untracked
    from services.media_requests import RequestRefused
    kinds = {i["kind"] for i in untracked.state()["items"]}
    try:
        result = untracked.add_sure(db, monitored=body.monitored, via="library-untracked")
    except RequestRefused as e:
        raise HTTPException(e.status, e.message)
    if result["added"]:
        _rescan_after_add(kinds)
    return {**result, "count": untracked.state()["count"]}


@router.get("/untracked/search", dependencies=[Depends(require_admin)])
def search_untracked(kind: str, q: str, db: Session = Depends(get_db)):
    """TMDB titles for Pick, by what the person typed ("Heat 1995")."""
    from services import untracked
    if kind not in ("movie", "series"):
        raise HTTPException(400, "kind must be movie or series")
    tmdb = untracked._tmdb(db)
    if not tmdb:
        raise HTTPException(503, "TMDB isn't set up")
    title, year = untracked.title_and_year(q.strip()[:200])
    try:
        return {"candidates": untracked.search_candidates(tmdb, kind, title, year)}
    except LookupError:
        raise HTTPException(502, "TMDB didn't answer. Try again in a moment.")


@router.put("/untracked/options", dependencies=[Depends(require_admin)])
def set_untracked_options(body: UntrackedOptionsBody, db: Session = Depends(get_db)):
    from models.database import set_setting
    if body.auto_add is not None:
        set_setting(db, "untracked_auto_add", "true" if body.auto_add else "false")
    if body.monitored is not None:
        set_setting(db, "untracked_monitored", "true" if body.monitored else "false")
    return _untracked_options(db)
