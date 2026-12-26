"""Takes "Downloaded Movies" / "Downloaded TV" off titles that are only streams.

A title can be two Jellyfin items: a stream (.strm) and a download, or two
folders of one show. The tag push only ever adds to those (services.jellyfin
.sync_owned_tags), because one row can't say which item is the download, so a
tag left from a download since deleted stayed for ever and the stream was
listed under Downloaded Movies / Downloaded TV. The files can say it: an item
with nothing but .strm files is no download, whatever its other half is.
"""
import logging

logger = logging.getLogger(__name__)


def drop(db, jf) -> int:
    """Returns the number of items the tag came off. Anything unknown (a
    listing cut short, an item with no path, a show with no episodes yet)
    leaves the item as it is."""
    from models.database import Movie, Series
    from services.radarr import DOWNLOADED_MOVIES_TAG
    from services.sonarr import DOWNLOADED_TV_TAG
    dropped = 0
    for media_type, model, tag in (("Movie", Movie, DOWNLOADED_MOVIES_TAG),
                                   ("Series", Series, DOWNLOADED_TV_TAG)):
        items, complete = jf._fetch_all_items_checked(media_type, with_path=True)
        if not complete:
            continue
        fresh = jf._fresh_tags_by_id(media_type)
        # A row that says downloaded is right until its own scan says otherwise
        downloaded = {str(r.tmdb_id) for r in db.query(model.tmdb_id, model.tags, model.downloaded_at)
                      if r.downloaded_at is not None or tag in (r.tags or [])}
        for item in items:
            if tag not in fresh.get(item.get("Id"), item.get("Tags") or []):
                continue
            tmdb_id = (item.get("ProviderIds") or {}).get("Tmdb")
            if not tmdb_id or tmdb_id in downloaded or not _only_streams(jf, item, media_type):
                continue
            if jf.set_item_owned_tags(item["Id"], [], {tag}) == "written":
                dropped += 1
                logger.info(f"[Tags] '{item.get('Name')}' is only a stream: '{tag}' taken off")
    return dropped


def _only_streams(jf, item: dict, media_type: str) -> bool:
    if media_type == "Movie":
        paths = [item.get("Path")]
    else:
        data = jf._get("/Items", params={
            "ParentId": item["Id"], "IncludeItemTypes": "Episode", "Recursive": "true",
            "Fields": "Path", "EnableImages": "false", "EnableUserData": "false",
            # Missing episodes Jellyfin lists from TMDB have no file at all
            "IsMissing": "false"})
        if not data:
            return False
        paths = [e.get("Path") for e in data.get("Items") or []]
        if len(paths) < (data.get("TotalRecordCount") or 0):
            return False
    return bool(paths) and all((p or "").lower().endswith(".strm") for p in paths)


def has_real_file(jf, item: dict, media_type: str) -> bool:
    """True when Jellyfin knows a real (not .strm) file for the item: a film's
    own path, any episode of a show. Unknown (no path, no answer, a listing
    cut short) is False."""
    if media_type == "Movie":
        path = item.get("Path") or ""
        return bool(path) and not path.lower().endswith(".strm")
    data = jf._get("/Items", params={
        "ParentId": item["Id"], "IncludeItemTypes": "Episode", "Recursive": "true",
        "Fields": "Path", "EnableImages": "false", "EnableUserData": "false",
        "IsMissing": "false"})
    if not data:
        return False
    paths = [e.get("Path") or "" for e in data.get("Items") or []]
    return any(p and not p.lower().endswith(".strm") for p in paths)


def _norm(path: str) -> str:
    return (path or "").replace("\\", "/").rstrip("/")


def _under(path: str, roots: set) -> bool:
    path = _norm(path)
    return any(path == r or path.startswith(r + "/") for r in roots)


def add(db, jf) -> int:
    """The other direction of drop() (#1042): an item with a TMDB id and a
    real file gets "Downloaded Movies" / "Downloaded TV", also when Radarr or
    Sonarr doesn't list that file (copied in by hand, a loose file, a season
    Sonarr didn't recognise). Only the tag: no row and no download date, so
    nothing that deletes or resolves duplicates ever acts on these files. Only
    in Jellyfin libraries that already hold a tracked download, so
    recordings, YouTube and other libraries stay out. Returns the number of
    items tagged; anything unknown leaves the item as it is."""
    from models.database import Movie, Series
    from services.radarr import DOWNLOADED_MOVIES_TAG
    from services.sonarr import DOWNLOADED_TV_TAG
    libraries = jf.get_libraries()
    locations = {_norm(loc) for lib in libraries or [] if isinstance(lib, dict)
                 for loc in lib.get("Locations") or [] if _norm(loc)}
    if not locations:
        return 0
    added = 0
    for media_type, model, tag in (("Movie", Movie, DOWNLOADED_MOVIES_TAG),
                                   ("Series", Series, DOWNLOADED_TV_TAG)):
        items, complete = jf._fetch_all_items_checked(media_type, with_path=True)
        if not complete:
            continue
        fresh = jf._fresh_tags_by_id(media_type)
        tracked = {str(r.tmdb_id) for r in db.query(model.tmdb_id)
                   .filter(model.downloaded_at.isnot(None))}

        def tags_of(item):
            return fresh.get(item.get("Id"), item.get("Tags") or [])

        _save_count(db, media_type, items, tags_of, tag)
        # The libraries a tracked download sits in
        roots = {loc for loc in locations for item in items
                 if (item.get("ProviderIds") or {}).get("Tmdb") in tracked
                 and tag in tags_of(item) and _under(item.get("Path"), {loc})
                 and not (item.get("Path") or "").lower().endswith(".strm")}
        if not roots:
            continue
        for item in items:
            if tag in tags_of(item) or not (item.get("ProviderIds") or {}).get("Tmdb"):
                continue
            path = item.get("Path") or ""
            if not path or path.lower().endswith(".strm") or not _under(path, roots):
                continue
            if not has_real_file(jf, item, media_type):
                continue
            if jf.set_item_owned_tags(item["Id"], [tag], {tag}, add_only=True) == "written":
                added += 1
                item["Tags"] = list(tags_of(item)) + [tag]
                fresh.pop(item.get("Id"), None)
                logger.info(f"[Tags] '{item.get('Name')}' has a real file: '{tag}' added")
        _save_count(db, media_type, items, tags_of, tag)
    return added


COUNT_SETTING = {"Movie": "downloaded_on_disk_movies", "Series": "downloaded_on_disk_tv"}


def _save_count(db, media_type, items, tags_of, tag) -> None:
    """How many titles the playlist holds (one per TMDB id, real files only),
    for the playlist picker's count: Tentacle's rows no longer say it."""
    from models.database import get_setting, set_setting
    count = len({(i.get("ProviderIds") or {}).get("Tmdb") for i in items
                 if tag in tags_of(i) and (i.get("ProviderIds") or {}).get("Tmdb")
                 and i.get("Path") and not i["Path"].lower().endswith(".strm")})
    if get_setting(db, COUNT_SETTING[media_type]) != str(count):
        set_setting(db, COUNT_SETTING[media_type], str(count))


def keep_on_push(jf, jf_item: dict, media_type: str, listed: list, desired: list) -> list:
    """The tag push takes Tentacle's tags a row lacks off its one item; a
    "Downloaded ..." tag on an item with a real file stays (#1042), or the
    push and add() would flip it every run. Returns `desired`, with the tag
    added back where it stays."""
    from services.radarr import DOWNLOADED_MOVIES_TAG
    from services.sonarr import DOWNLOADED_TV_TAG
    tag = DOWNLOADED_MOVIES_TAG if media_type == "Movie" else DOWNLOADED_TV_TAG
    if tag not in listed or tag in desired:
        return desired
    try:
        item = jf_item
        if media_type == "Movie" and "Path" not in item:
            item = jf._get(jf._item_path(jf_item["Id"])) or {}
        if item.get("Id") and has_real_file(jf, item, media_type):
            return desired + [tag]
    except Exception as e:   # unknown: the push does what it always did
        logger.debug(f"[Tags] Couldn't check '{jf_item.get('Name')}' for a real file: {e}")
    return desired
