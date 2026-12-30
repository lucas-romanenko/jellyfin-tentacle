"""
Tentacle - Duplicate resolution helpers

Shared by the duplicates router (user-initiated resolution) and the VOD sync
engine (continuous enforcement of past resolutions).

Key invariant: tmdb_id is UNIQUE on movies/series — a title has exactly ONE
DB row, whichever source owns it. Resolving a duplicate as "keep downloaded"
must therefore CONVERT the row to a downloaded-only row, never delete it:
with no row in the DB, the nightly VOD sync sees the provider still offers
the title and re-imports it as brand new (fresh .strm + "Recently Added"),
silently undoing the user's resolution.
"""

import logging
import re
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def is_downloaded_file(path: Optional[str]) -> bool:
    """A file Radarr/Sonarr imported, not one of Tentacle's own .strm files.
    Sonarr 4 counts .strm as video: a rescan of a folder the VOD sync also
    writes to lists Tentacle's .strm files as the series' episode files."""
    return bool(path) and not path.lower().endswith((".strm", ".strm.parked"))


def drop_orphan_tombstones(db, media_type: str) -> int:
    """Delete the "keep downloaded" tombstones whose title has no row left.

    Keep Downloaded converts the row, so a tombstone without one means the
    download it kept is gone too: deleted while Tentacle missed the delete
    webhook, then dropped by a scan that left the tombstone (before #334).
    Kept, it stops the VOD sync from bringing the provider copy back for
    good. Run by the Radarr/Sonarr scans after they add and remove rows (a
    download still in the *arr has its row by then). Does not commit."""
    from models.database import Duplicate, Movie, Series
    model = Movie if media_type == "movie" else Series
    db.flush()   # the scan's added and deleted rows (sessions don't autoflush)
    return db.query(Duplicate).filter(
        Duplicate.media_type == media_type,
        Duplicate.resolution == "keep_radarr",
        ~Duplicate.tmdb_id.in_(db.query(model.tmdb_id)),
    ).delete(synchronize_session=False)


# Titles a resolution is acting on now, (media_type, tmdb_id) (#515). Radarr
# and Sonarr post their delete webhooks inside Keep VOD's delete calls, so
# the handlers run while the resolve request holds the title's duplicates.
# They can't wait for _resolve_lock (the resolve waits for the arr, which
# waits for its webhook), so they leave those duplicates alone instead. One
# uvicorn worker, so a process set covers every request.
_resolving = set()
_resolving_lock = threading.Lock()


@contextmanager
def resolving(media_type: str, tmdb_id: int):
    key = (media_type, tmdb_id)
    with _resolving_lock:
        _resolving.add(key)
    try:
        yield
    finally:
        with _resolving_lock:
            _resolving.discard(key)


def droppable_duplicates(db, media_type: str, tmdb_id: int):
    """The query of a title's duplicates its download's delete may drop.
    None while a resolution acts on the title: it marks them itself, twins
    included. Otherwise all but a Keep VOD one holding users' saved watched
    state (#333): its kept copy is the VOD one, which an arr delete doesn't
    touch, and the state waits there for Jellyfin's new item (applied or
    dropped after _PENDING_DAYS). Delete with synchronize_session=False."""
    from sqlalchemy import false, or_
    from models.database import Duplicate
    q = db.query(Duplicate).filter(Duplicate.tmdb_id == tmdb_id, Duplicate.media_type == media_type)
    with _resolving_lock:
        if (media_type, tmdb_id) in _resolving:
            return q.filter(false())
    return q.filter(or_(Duplicate.resolution != "keep_vod", Duplicate.pending_user_data.is_(None)))


def series_has_real_download(sonarr, series_id) -> Optional[bool]:
    """True when Sonarr holds at least one episode file that is not a .strm,
    False when it holds none, None when Sonarr could not be asked."""
    try:
        files = sonarr.get_episode_files(series_id)
    except Exception as e:
        logger.warning(f"Could not read Sonarr's episode files for series {series_id}: {e}")
        return None
    return any(is_downloaded_file(f.get("path")) for f in files or [])


# S01E02, S01E02E03, S01E02-E03: every episode a file name covers.
_EPISODES_RE = re.compile(r"(?i)S(\d{1,3})((?:[ ._-]?E\d{1,4})+)")


def _episode_keys(name: str) -> set:
    keys = set()
    for m in _EPISODES_RE.finditer(name or ""):
        season = int(m.group(1))
        keys |= {f"S{season:02d}E{int(e):02d}" for e in re.findall(r"(?i)E(\d{1,4})", m.group(2))}
    return keys


def vod_only_episodes(sonarr, series_id, dup) -> Optional[list]:
    """The episodes (SxxEyy, sorted) the show's VOD folder has a .strm of and
    Sonarr holds no downloaded file of: Keep Downloaded would delete them for
    good (#800). None when Sonarr's files can't be read."""
    try:
        files = sonarr.get_episode_files(series_id)
    except Exception as e:
        logger.warning(f"Could not read Sonarr's episode files for series {series_id}: {e}")
        return None
    return sorted(_vod_episodes(dup) - downloaded_episodes(files))


def downloaded_episodes(files) -> set:
    """The episodes (SxxEyy) Sonarr's episode files hold a real download of."""
    keys = set()
    for f in files or []:
        if is_downloaded_file(f.get("path")):
            keys |= _episode_keys(Path(f["path"].replace("\\", "/")).name)
    return keys


def _vod_episodes(dup) -> set:
    """The episodes (SxxEyy) the show's VOD folders hold a .strm of."""
    vod = set()
    for s in dup.sources or []:
        path = s.get("path")
        if (s.get("source") or "").startswith("provider_") and path and Path(path).is_dir():
            for strm in [*Path(path).rglob("*.strm"), *Path(path).rglob("*.strm.parked")]:
                vod |= _episode_keys(strm.name)
    return vod


def episodes_only_in(files, dup) -> tuple:
    """(only as streams, only downloaded): the episodes, sorted, that one copy
    of a show duplicate has and the other doesn't. Keep Downloaded would lose
    the first for good (#800), Keep VOD the second."""
    downloaded, vod = downloaded_episodes(files), _vod_episodes(dup)
    return sorted(vod - downloaded), sorted(downloaded - vod)


def _folder_name(path: Optional[str]) -> str:
    name = (path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return unicodedata.normalize("NFC", name).casefold()


def arr_folder_is_vod_folder(media_type: str, arr_path: Optional[str], record) -> bool:
    """Is the Radarr/Sonarr folder of this title also its VOD folder (the
    merged layout)? Radarr/Sonarr see the folder under their own mount, so the
    names are compared, not the paths. Errs towards True: the answer decides
    whether the arr may delete the whole folder."""
    if "/vod/" in (arr_path or "").replace("\\", "/").lower():
        return True
    strm_path = getattr(record, "strm_path", None) if record is not None else None
    if strm_path and arr_path:
        vod_folder = Path(strm_path).parent if media_type == "movie" else Path(strm_path)
        if _folder_name(str(vod_folder)) == _folder_name(arr_path):
            return True
    from routers.activity import _has_vod_folder
    return _has_vod_folder(media_type, arr_path)


def vod_copy_on_disk(dup, record) -> bool:
    """Is the VOD copy of this duplicate on disk: a film's .strm, or a show
    folder holding at least one .strm? Looked for at every provider source of
    the duplicate and at the row's strm_path while a provider owns the row
    (the folder may have been renamed since the duplicate was recorded).
    These are Tentacle's own paths, so a missing file means the copy is gone
    (or was never written: a title downloaded first, which a provider offers
    later). A path that can't be read counts as missing."""
    paths = [s.get("path") for s in dup.sources or []
             if (s.get("source") or "").startswith("provider_") and s.get("path")]
    if record is not None and (record.source or "").startswith("provider_") and record.strm_path:
        paths.append(record.strm_path)
    for p in paths:
        path = Path(p)
        try:
            if dup.media_type == "movie":
                if path.suffix.lower() == ".strm" and path.is_file():
                    return True
            elif path.is_dir() and any(f.is_file() for pattern in ("*.strm", "*.strm.parked")
                                       for f in path.rglob(pattern)):
                return True
        except OSError as e:
            logger.warning(f"Could not check the VOD copy at {p}: {e}")
    return False


def delete_vod_files(strm_path: str):
    """Delete a VOD .strm file and its companion .nfo, plus empty parent folder.

    Delegates to media_files.delete_movie_files, which keeps the NFO when a
    downloaded copy shares the .strm's stem in a merged folder ("Heat
    (1995).mkv" + "Heat (1995).nfo"): that NFO then describes the download
    the user chose to keep. This helper unlinked it unconditionally, and it is
    what "Keep Downloaded" and the sync's enforcement of it call (#28 guarded
    only the media_files path).
    """
    from services.media_files import delete_movie_files
    if delete_movie_files(strm_path):
        logger.info(f"Deleted VOD files for {strm_path}")


def convert_record_to_downloaded(record, media_type: str):
    """Turn a provider-owned Movie/Series row into a downloaded-only row in place.

    After conversion the VOD sync skips the title (source is radarr/sonarr) and
    the Radarr/Sonarr scan sees an existing record — nothing shows up as "new".
    """
    old_source_tag = record.source_tag

    record.source = "radarr" if media_type == "movie" else "sonarr"
    record.provider_id = None
    record.strm_path = None
    record.nfo_path = None
    record.source_tag = None
    # Pointed at the VOD Jellyfin item (now deleted) — let the pipeline re-match
    record.jellyfin_item_id = None

    # Drop provider tags (e.g. "Netflix Movies"); keep list/recently-added tags
    tags = [
        t for t in (record.tags or [])
        if not (old_source_tag and t.startswith(old_source_tag))
    ]
    if media_type == "movie" and "Downloaded Movies" not in tags:
        tags.append("Downloaded Movies")
    record.tags = tags

    logger.info(f"Converted tmdb:{record.tmdb_id} to downloaded-only record ({record.source})")


# ── Users' watched state on the copy that is removed (#297) ──────────────────
#
# Jellyfin 10.11 keeps played / play count / resume point / favourite per item,
# and two items of the same film (a VOD .strm and a download in another folder)
# do not share it. Resolving a duplicate deletes one copy, and with it
# everything every user had on it. So before anything is deleted, each user's
# data on the removed copy is merged onto the kept copy: played = either, play
# count and last played = the larger, favourite = either, the resume point =
# the removed copy's when the kept one has none and isn't played. The merge is
# monotonic, so a retry (or Resolve All after a partial run) changes nothing
# twice.
#
# A film whose two copies share one folder is ONE Jellyfin item with both as
# versions, and users' data is on that item (#333). When the removed copy is
# its main version, deleting it makes Jellyfin create a new item for the kept
# copy, with nobody's data on it. Then the data is saved on the duplicate
# (pending_user_data) and committed before anything is deleted, Jellyfin is
# told the file went, and it is merged onto the new item once that appears: a
# worker polls for a while, the nightly run catches up. A resolution that fails
# after that keeps the saved data (#506): it merges only onto an item whose
# Path is the kept file, which doesn't exist while the removed copy does, and
# it is dropped after _PENDING_DAYS.

class UserDataCarryError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


_JF_TIMEOUT = 30


def _jf_paged(jf, params: dict) -> list:
    items, start = [], 0
    while True:
        r = jf.session.get(f"{jf.url}/Items", params=dict(params, StartIndex=start, Limit=5000),
                           timeout=_JF_TIMEOUT)
        r.raise_for_status()
        data = r.json() or {}
        page = data.get("Items") or []
        items.extend(page)
        start += len(page)
        if not page or start >= (data.get("TotalRecordCount") or 0):
            return items


def _items_for_tmdb(jf, kind: str, tmdb_id: int) -> list:
    """Every Jellyfin item of this kind with this TMDB id, with Path. Not the
    second version of a film whose two copies share a folder: Jellyfin lists
    those as one item (an owned item holds the other version), see
    _source_paths."""
    tmdb = str(tmdb_id)
    return [i for i in _jf_paged(jf, {"IncludeItemTypes": kind, "Recursive": "true",
                                      "Fields": "ProviderIds,Path", "EnableImages": "false",
                                      "EnableUserData": "false"})
            if (i.get("ProviderIds") or {}).get("Tmdb") == tmdb]


def _source_paths(jf, item_ids: list) -> dict:
    """{item id: the paths of its versions (MediaSources)}."""
    if not item_ids:
        return {}
    r = jf.session.get(f"{jf.url}/Items", params={"Ids": ",".join(item_ids), "Fields": "MediaSources,Path",
                                                  "EnableImages": "false", "EnableUserData": "false"},
                       timeout=_JF_TIMEOUT)
    r.raise_for_status()
    return {i["Id"]: [(s.get("Path") or "").replace("\\", "/") for s in i.get("MediaSources") or []]
            for i in (r.json() or {}).get("Items") or []}


def _episodes(jf, series_id: str) -> list:
    """The show's episodes that have a file (missing/virtual ones have no Path)."""
    return [e for e in _jf_paged(jf, {"ParentId": series_id, "Recursive": "true",
                                      "IncludeItemTypes": "Episode", "Fields": "Path",
                                      "EnableImages": "false", "EnableUserData": "false"})
            if e.get("Path")]


def _path(item: dict) -> str:
    return (item.get("Path") or "").replace("\\", "/")


def _file_name(path: Optional[str]) -> str:
    """A path's file name, case-folded, whatever its mount or separators."""
    return re.split(r"[\\/]", path or "")[-1].casefold()


def _vod_path(dup, record) -> Optional[str]:
    path = getattr(record, "strm_path", None) if record is not None else None
    return path or next((s.get("path") for s in dup.sources or []
                         if (s.get("source") or "").startswith("provider_") and s.get("path")), None)


def _copy_pairs(jf, dup, record, keep: str) -> tuple:
    """([(removed_item_id, [kept_item_id, ...])], orphans, merged): whose user
    data goes where. `orphans` are removed-copy films with no item on the kept
    side (a download Jellyfin hasn't scanned yet). `merged` are
    [(item_id, removed_path, kept_path)]: a film whose two copies share a
    folder, one Jellyfin item with both as versions, its Path the removed one."""
    vod_path = _vod_path(dup, record)
    if not vod_path:
        return [], [], []
    if dup.media_type == "movie":
        parts = Path(vod_path).parts
        tail = "/".join(parts[-2:]) if len(parts) >= 2 else None

        def is_vod(path):
            return bool(tail) and path.endswith("/" + tail)

        items = _items_for_tmdb(jf, "Movie", dup.tmdb_id)
        vod = [i["Id"] for i in items if is_vod(_path(i))]
        dl = [i["Id"] for i in items if i["Id"] not in vod and is_downloaded_file(_path(i))]
        # Several downloaded items with this TMDB id (an old loose file, or one
        # Jellyfin matched to the wrong film): the kept copy is Radarr's file
        # only, or Resume can open another film (#1239). None of them Radarr's:
        # its copy isn't in Jellyfin yet, handled below like no kept item.
        name = _file_name(getattr(record, "radarr_path", None))
        if keep == "download" and len(dl) > 1 and name:
            paths = {i["Id"]: _path(i) for i in items}
            dl = [i for i in dl if _file_name(paths[i]) == name]
        removed, kept = (vod, dl) if keep == "download" else (dl, vod)
        if kept:
            return [(i, kept) for i in removed], [], []
        # Nothing listed on the kept side: either Jellyfin hasn't scanned it,
        # or both copies share a folder and Jellyfin shows them as one film
        # whose other version only its MediaSources name (#333).
        # A .strm item's MediaSource path is the address inside the file
        # (".../movie/1.mkv"): never a kept file, or the resume point is saved
        # for an item no scan ever makes (#1241).
        keeps = is_vod if keep == "vod" else (
            lambda p: is_downloaded_file(p) and "://" not in p and not is_vod(p))
        paths = {i["Id"]: _path(i) for i in items}
        merged = []
        for item_id, sources in _source_paths(jf, removed).items():
            kept_path = next((p for p in sources if keeps(p)), None)
            if kept_path and item_id in paths:
                merged.append((item_id, paths[item_id], kept_path))
        merged_ids = {m[0] for m in merged}
        return [], [i for i in removed if i not in merged_ids], merged

    # A show: its show items (separate folders make two), then every episode,
    # matched by season and episode number. An episode's side is its file's:
    # a .strm is the VOD copy, anything else the download (in a merged folder
    # both are episodes of one show). Episodes only the removed copy has are
    # gone with it, as the user chose; they don't block the resolution.
    shows = _items_for_tmdb(jf, "Series", dup.tmdb_id)
    episodes = {s["Id"]: _episodes(jf, s["Id"]) for s in shows}
    # The VOD show is the one with .strm episodes (both folders can have the
    # same name under different mounts); without episodes, go by the name.
    vod_name = _folder_name(vod_path)
    vod_shows = [s["Id"] for s in shows
                 if any(not is_downloaded_file(_path(e)) for e in episodes[s["Id"]])
                 or (not episodes[s["Id"]] and _folder_name(_path(s)) == vod_name)]
    dl_shows = [s["Id"] for s in shows if s["Id"] not in vod_shows]
    removed, kept = (vod_shows, dl_shows) if keep == "download" else (dl_shows, vod_shows)
    pairs = [(i, kept) for i in removed if kept]
    removed_eps, kept_eps = {}, {}
    for show in shows:
        for ep in episodes[show["Id"]]:
            if ep.get("ParentIndexNumber") is None or ep.get("IndexNumber") is None:
                continue
            is_vod = not is_downloaded_file(_path(ep))
            side = removed_eps if is_vod == (keep == "download") else kept_eps
            side.setdefault((ep["ParentIndexNumber"], ep["IndexNumber"]), []).append(ep["Id"])
    for key, ids in removed_eps.items():
        if kept_eps.get(key):
            pairs.extend((i, kept_eps[key]) for i in ids)
    return pairs, [], []


def _user_data(jf, user_id: str, item_id: str) -> dict:
    r = jf.session.get(f"{jf.url}/UserItems/{item_id}/UserData", params={"userId": user_id},
                       timeout=_JF_TIMEOUT)
    if r.status_code == 404:  # not visible to this user: nothing of theirs on it
        return {}
    r.raise_for_status()
    return r.json() or {}


def _has_user_data(d: dict) -> bool:
    return bool(d.get("Played") or d.get("PlayCount") or d.get("PlaybackPositionTicks") or d.get("IsFavorite"))


def merged_user_data(src: dict, dst: dict) -> dict:
    """The fields to write on the kept copy; empty when nothing changes."""
    out = {}
    if src.get("Played") and not dst.get("Played"):
        out["Played"] = True
    if (src.get("PlayCount") or 0) > (dst.get("PlayCount") or 0):
        out["PlayCount"] = src["PlayCount"]
    if src.get("IsFavorite") and not dst.get("IsFavorite"):
        out["IsFavorite"] = True
    if (src.get("PlaybackPositionTicks") and not dst.get("PlaybackPositionTicks")
            and not (dst.get("Played") or out.get("Played"))):
        out["PlaybackPositionTicks"] = src["PlaybackPositionTicks"]
    s_last, d_last = src.get("LastPlayedDate"), dst.get("LastPlayedDate")
    if s_last and (not d_last or str(s_last)[:19] > str(d_last)[:19]):
        out["LastPlayedDate"] = s_last
    return out


def carry_user_data(db, dup, record, keep: str) -> int:
    """Merge every Jellyfin user's data on the copy a resolution removes onto
    the copy it keeps (keep = "download" | "vod"), before anything is deleted.
    Returns the number of writes. Raises UserDataCarryError when that can't be
    done safely; the caller then deletes nothing. Jellyfin not configured, or
    the removed copy not in Jellyfin: nothing to carry."""
    from models.database import get_setting
    url, key = get_setting(db, "jellyfin_url", ""), get_setting(db, "jellyfin_api_key", "")
    if not (url and key):
        return 0
    from services.jellyfin import JellyfinService
    jf = JellyfinService(url, key)
    writes = 0
    saved = {}  # item id -> {user id: data}
    places = {}  # item id -> its places in people's playlists (playlist_places)
    try:
        pairs, orphans, merged = _copy_pairs(jf, dup, record, keep)
        if not pairs and not orphans and not merged:
            return 0
        users = jf.get_user_ids()
        if users is None:
            raise RuntimeError("could not list Jellyfin's users")
        if merged:
            places = playlist_places(jf, users, [item_id for item_id, _, _ in merged])
        for user_id in users:
            if any(_has_user_data(_user_data(jf, user_id, i)) for i in orphans):
                raise UserDataCarryError(
                    409, "The copy you are keeping isn't in Jellyfin yet, and users have watched state "
                         "(played, resume point, favourite) on the one you are removing. Scan the library "
                         "in Jellyfin, then try again. Nothing was deleted.")
            for item_id, _, _ in merged:
                d = _user_data(jf, user_id, item_id)
                if _has_user_data(d):
                    saved.setdefault(item_id, {})[user_id] = {k: d[k] for k in _USER_DATA_FIELDS if d.get(k)}
            for src_id, dst_ids in pairs:
                src = _user_data(jf, user_id, src_id)
                if not _has_user_data(src):
                    continue
                for dst_id in dst_ids:
                    change = merged_user_data(src, _user_data(jf, user_id, dst_id))
                    if not change:
                        continue
                    r = jf.session.post(f"{jf.url}/UserItems/{dst_id}/UserData", params={"userId": user_id},
                                        json=change, timeout=_JF_TIMEOUT)
                    r.raise_for_status()
                    writes += 1
    except UserDataCarryError:
        raise
    except Exception as e:
        logger.error(f"Duplicate tmdb:{dup.tmdb_id}: could not carry users' watched state over: {e}")
        raise UserDataCarryError(
            502, "Couldn't carry users' watched state (played, resume point, favourite) over to the copy "
                 "you are keeping: Jellyfin didn't answer. Nothing was deleted; try again.")
    if writes:
        logger.info(f"Duplicate tmdb:{dup.tmdb_id}: carried {writes} user-data record(s) over to the kept copy")
    now = datetime.now(timezone.utc).isoformat()
    pending = [{"removed_path": removed_path, "kept_path": kept_path, "users": saved.get(item_id) or {},
                "playlists": places.get(item_id) or [], "saved_at": now}
               for item_id, removed_path, kept_path in merged if saved.get(item_id) or places.get(item_id)]
    if pending:
        # Committed now, before anything is deleted: once the copy is gone this
        # is the only record of it, and a failure after the delete (log commit,
        # crash, the *arr refusing the title) rolls the session back (#506).
        # A retry replaces its entry rather than adding a second one.
        fresh = {(p["removed_path"], p["kept_path"]) for p in pending}
        dup.pending_user_data = [p for p in dup.pending_user_data or []
                                 if (p["removed_path"], p["kept_path"]) not in fresh] + pending
        db.commit()
        logger.info(f"Duplicate tmdb:{dup.tmdb_id}: both copies share a folder; saved "
                    f"{sum(len(p['users']) for p in pending)} user(s)' watched state for the kept copy's "
                    f"new Jellyfin item")
    return writes


def _paged(jf, path: str, params: dict) -> Optional[list]:
    """Every row of a Jellyfin listing, or None when it can't be read."""
    rows, start = [], 0
    while True:
        r = jf.session.get(f"{jf.url}{path}", params={**params, "StartIndex": start, "Limit": 1000},
                           timeout=_JF_TIMEOUT)
        if r.status_code >= 400:
            return None
        body = r.json() or {}
        page = body.get("Items") or []
        rows += page
        start += len(page)
        if not page or start >= (body.get("TotalRecordCount") or 0):
            return rows


def playlist_places(jf, users, item_ids) -> dict:
    """Where these items sit in people's own playlists, before their files
    move and Jellyfin gives them new ids (#1016): {item id: [{"playlist",
    "users" (who can see it, to add as), "index"}]}. Tentacle's own playlists
    are left out: its refresh rebuilds them. Best effort: a playlist that
    can't be read is skipped, so a move never waits on this."""
    from services.jellyfin import is_tentacle_playlist
    want, out, seen = set(item_ids), {}, {}
    if not want:
        return out
    for user_id in users:
        try:
            lists = _paged(jf, "/Items", {"IncludeItemTypes": "Playlist", "Recursive": "true", "UserId": user_id,
                                          "Fields": "ProviderIds,ChildCount", "EnableUserData": "false"}) or []
            for pl in lists:
                pid = pl.get("Id")
                if not pid or is_tentacle_playlist(pl) or pl.get("ChildCount") == 0:
                    continue
                if pid in seen:                    # shared with this user too: one more who may add to it
                    for place in seen[pid]:
                        place["users"].append(user_id)
                    continue
                entries = _paged(jf, f"/Playlists/{pid}/Items", {"UserId": user_id, "EnableUserData": "false",
                                                                 "EnableImages": "false"})
                if entries is None:
                    continue
                seen[pid] = []
                for index, e in enumerate(entries):
                    if e.get("Id") in want:
                        place = {"playlist": pid, "users": [user_id], "index": index}
                        out.setdefault(e["Id"], []).append(place)
                        seen[pid].append(place)
        except Exception as e:
            logger.info(f"Playlists of user {user_id} not read before a move: {e}")
    return out


def put_in_playlists(jf, item_id: str, places: list) -> list:
    """Add the item to each saved playlist place (where the old item was),
    once; returns the places still to do (the playlist couldn't be read or
    written yet). A playlist deleted meanwhile is done."""
    left = []
    for place in places:
        pid, done = place["playlist"], False
        for user_id in place.get("users") or []:
            entries = _paged(jf, f"/Playlists/{pid}/Items", {"UserId": user_id, "EnableUserData": "false",
                                                             "EnableImages": "false"})
            if entries is None:
                continue
            if any(e.get("Id") == item_id for e in entries):
                done = True
                break
            r = jf.session.post(f"{jf.url}/Playlists/{pid}/Items", params={"Ids": item_id, "UserId": user_id},
                                timeout=_JF_TIMEOUT)
            if r.status_code == 404:
                done = True                        # the playlist is gone
                break
            if r.status_code >= 400:
                continue                           # this user may not change it: the next one
            done = True
            index = place.get("index")
            if index is None or index >= len(entries):
                break                              # it was last: it is last again
            after = _paged(jf, f"/Playlists/{pid}/Items", {"UserId": user_id, "EnableUserData": "false",
                                                           "EnableImages": "false"}) or []
            entry = next((e.get("PlaylistItemId") for e in after if e.get("Id") == item_id), None)
            if entry:                               # its place back; the plugin moves as the owner (jellyfin.move_playlist_item)
                try:
                    jf.session.post(f"{jf.url}/Tentacle/Playlists/{pid}/Items/{entry}/Move/{index}",
                                    params={"userId": user_id}, timeout=_JF_TIMEOUT)
                except Exception as e:
                    logger.info(f"Playlist {pid}: moved item not put back in its place: {e}")
            break
        if not done:
            left.append(place)
    return left


_USER_DATA_FIELDS = ("Played", "PlayCount", "IsFavorite", "PlaybackPositionTicks", "LastPlayedDate")
_PENDING_DAYS = 30


def watch_pending_user_data(db, dup) -> None:
    """After the removed copy of a same-folder film is deleted: tell Jellyfin
    the file went, so it makes the kept copy's item now rather than at its
    next scan, and start the worker that carries the saved data over."""
    if not dup.pending_user_data:
        return
    from models.database import get_setting
    from services.jellyfin import JellyfinService
    try:
        jf = JellyfinService(get_setting(db, "jellyfin_url", ""), get_setting(db, "jellyfin_api_key", ""))
        jf.notify_media_updated([p["removed_path"] for p in dup.pending_user_data], "Deleted")
    except Exception as e:  # its own scan finds it later
        logger.warning(f"Duplicate tmdb:{dup.tmdb_id}: could not tell Jellyfin the copy was deleted: {e}")
    start_pending_user_data_worker()


def _radarr_item(db, dup, items) -> Optional[str]:
    """The Jellyfin item of Radarr's file for a film (matched by file name):
    the kept copy of an entry saved before #1241 with the stream's address
    as its kept_path."""
    from models.database import Movie
    row = db.query(Movie).filter(Movie.tmdb_id == dup.tmdb_id).first()
    name = _file_name(getattr(row, "radarr_path", None))
    if not name:
        return None
    return next((i["Id"] for i in items if "://" not in (_path(i) or "") and _file_name(_path(i)) == name), None)


def apply_pending_user_data(db) -> int:
    """Merge saved watched state onto the kept copy's new Jellyfin item (the
    one whose Path is the kept file) wherever that item exists now. Returns
    how many saved entries are still waiting."""
    from models.database import Duplicate, get_setting
    dups = db.query(Duplicate).filter(Duplicate.pending_user_data.isnot(None)).all()
    if not dups:
        return 0
    url, key = get_setting(db, "jellyfin_url", ""), get_setting(db, "jellyfin_api_key", "")
    if not (url and key):
        return sum(len(d.pending_user_data) for d in dups)
    from services.jellyfin import JellyfinService
    jf = JellyfinService(url, key)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=_PENDING_DAYS)).isoformat()
    waiting = 0
    for dup in dups:
        left = []
        try:
            if dup.media_type == "movie":
                items = _items_for_tmdb(jf, "Movie", dup.tmdb_id)
            else:   # a show put into one folder (services.one_series): its episodes, and the show
                shows = _items_for_tmdb(jf, "Series", dup.tmdb_id)
                items = list(shows)
                for show in shows:
                    # Jellyfin lists the moved-away copy's show for a while after
                    # removing it, and answers 400 for its episodes: skip it
                    try:
                        items.extend(_episodes(jf, show["Id"]))
                    except Exception as e:
                        logger.debug(f"Duplicate tmdb:{dup.tmdb_id}: episodes of {show.get('Path')}: {e}")
        except Exception as e:
            logger.warning(f"Duplicate tmdb:{dup.tmdb_id}: could not read Jellyfin for the saved watched state: {e}")
            waiting += len(dup.pending_user_data)
            continue
        for entry in dup.pending_user_data:
            entry = dict(entry)            # a copy: the JSON column sees the change on assignment
            target = next((i["Id"] for i in items if _path(i) == entry["kept_path"]), None)
            if target is None and "://" in (entry.get("kept_path") or "") and dup.media_type == "movie":
                target = _radarr_item(db, dup, items)   # saved with the stream's address (#1241)
            if target is None:
                if entry.get("saved_at", "") < cutoff:
                    logger.warning(f"Duplicate tmdb:{dup.tmdb_id}: {entry['kept_path']} never appeared in "
                                   f"Jellyfin in {_PENDING_DAYS} days; its saved watched state is dropped")
                else:
                    left.append(entry)
                continue
            try:
                writes = 0
                for user_id, data in (entry.get("users") or {}).items():
                    change = merged_user_data(data, _user_data(jf, user_id, target))
                    if change:
                        r = jf.session.post(f"{jf.url}/UserItems/{target}/UserData", params={"userId": user_id},
                                            json=change, timeout=_JF_TIMEOUT)
                        r.raise_for_status()
                        writes += 1
                if writes:
                    logger.info(f"Duplicate tmdb:{dup.tmdb_id}: carried {writes} saved user-data record(s) over "
                                f"to the kept copy's new item")
                if entry.get("playlists"):
                    places = entry["playlists"]
                    entry["playlists"] = put_in_playlists(jf, target, places)
                    if len(entry["playlists"]) < len(places):
                        logger.info(f"Duplicate tmdb:{dup.tmdb_id}: the kept copy's new item put back in "
                                    f"{len(places) - len(entry['playlists'])} playlist(s)")
                    if entry["playlists"] and entry.get("saved_at", "") >= cutoff:
                        left.append(entry)         # a playlist not readable yet: next time
            except Exception as e:  # the merge is monotonic, the playlist add checks first: retrying is safe
                logger.warning(f"Duplicate tmdb:{dup.tmdb_id}: could not write the saved watched state: {e}")
                left.append(entry)
        dup.pending_user_data = left or None
        db.commit()
        waiting += len(left)
    return waiting


_PENDING_POLL_SECONDS = 30
_PENDING_POLLS = 30
_worker_lock = threading.Lock()
_worker = {"running": False, "kicked": False}


def start_pending_user_data_worker() -> None:
    """Poll for the kept copies' new items for a while (one worker at a time)."""
    with _worker_lock:
        _worker["kicked"] = True
        if _worker["running"]:
            return
        _worker["running"] = True
    threading.Thread(target=_pending_worker, daemon=True, name="duplicate-user-data").start()


def _pending_worker() -> None:
    """Stops when nothing waits or after _PENDING_POLLS polls (the nightly run
    catches up); a new resolution meanwhile starts the count again. It decides
    to stop under the lock, so a start can't slip in between."""
    from models.database import SessionLocal
    polls = 0
    while True:
        with _worker_lock:
            if _worker["kicked"]:
                _worker["kicked"], polls = False, 0
            if polls >= _PENDING_POLLS:
                _worker["running"] = False
                return
        time.sleep(_PENDING_POLL_SECONDS)
        polls += 1
        db = SessionLocal()
        try:
            waiting = apply_pending_user_data(db)
        except Exception as e:
            logger.error(f"Carrying saved watched state over failed: {e}")
            waiting = 1
        finally:
            db.close()
        with _worker_lock:
            if not waiting and not _worker["kicked"]:
                _worker["running"] = False
                return
