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
