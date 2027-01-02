"""
Tentacle - SmartLists Service
Creates and syncs per-user Jellyfin SmartList config files to disk.
Also generates per-user home configs for the Tentacle Jellyfin plugin.
"""

import os
import uuid
import json
import shutil
import logging
import threading
import time
import requests
from datetime import datetime
from pathlib import Path
from sqlalchemy.orm import Session

from models.database import get_setting, TagRule, TentacleUser, DownloadRequest, Movie, Series
from services.tagger import downloads_tag
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)

# Serialize every mutation of a Jellyfin playlist: full refreshes, the toggle /
# sync-one fast paths, the webhook add/remove paths and the orphan sweep.
# Re-entrant because refresh_smartlist_playlists() holds it while calling
# _process_single_playlist().
_playlist_refresh_lock = threading.RLock()

# Serialize home-config read-modify-write across the scheduler thread and HTTP
# handlers so concurrent edits can't lose each other's changes or tear the
# file. A single global lock is simplest and safe — home-config writes are
# infrequent and fast. Shared with routers/smartlists.py.
home_config_lock = threading.RLock()


def _atomic_write_json(path: Path, data: dict):
    """Write JSON to a temp file in the same dir, then os.replace() it into
    place so readers never observe a half-written (torn) file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)

# In-memory playlist version counter — bumped whenever playlists are modified.
# Polled by the Jellyfin plugin JS to detect changes and live-update home rows.
_playlist_version = 0
_playlist_version_lock = threading.Lock()


def bump_playlist_version():
    """Increment the playlist version counter. Called after any playlist modification."""
    global _playlist_version
    with _playlist_version_lock:
        _playlist_version += 1
    return _playlist_version


def get_playlist_version() -> int:
    """Return the current playlist version counter."""
    return _playlist_version


# Per-user home version: goes up on every save of a user's home or toolbar
# (and, for every user at once, on a change that isn't one user's: a sync, a
# Settings save). The plugin hands it out with the home sections and the
# toolbar and puts it in its push, so a client that missed a push (another
# screen, asleep, offline) sees on its next look that its home is old.
# Clients only compare for "different", and numbers are at least the time in
# ms, so a restart (which forgets this dict) never repeats an old number.
_home_versions: dict = {}
_home_version_floor = 0
_home_version_lock = threading.Lock()


def _next_home_version(current: int) -> int:
    import time
    return max(current + 1, int(time.time() * 1000))


def get_home_version(user_id: int) -> int:
    """The user's current home version (read it before reading the config)."""
    global _home_version_floor
    with _home_version_lock:
        if not _home_version_floor:
            _home_version_floor = _next_home_version(0)
        return max(_home_versions.get(user_id, 0), _home_version_floor)


def bump_home_version(user_id: int = None) -> int:
    """A new home version for one user, or for every user (None)."""
    global _home_version_floor
    with _home_version_lock:
        if user_id is None:
            top = max([_home_version_floor, *_home_versions.values()])
            _home_version_floor = _next_home_version(top)
            _home_versions.clear()
            version = _home_version_floor
        else:
            version = _next_home_version(max(_home_versions.get(user_id, 0), _home_version_floor))
            _home_versions[user_id] = version
    # Open dashboards showing this home (My Home Screen) read it again.
    from services import live_updates
    live_updates.publish("home", user_ids=[user_id] if user_id is not None else (), everyone=user_id is None,
                         data={"version": version})
    return version


PRESERVED_FIELDS = ["LastRefreshed", "DateCreated", "ItemCount", "Order"]

# Tag rule condition fields that map directly to Jellyfin API filters
NATIVE_FIELDS = {"genre", "rating", "year"}
# Fields that require Tentacle-applied tags (queried via tag filter)
TENTACLE_FIELDS = {"source", "source_tag", "list", "downloaded", "runtime"}


def _extract_genre_logic(conditions: list) -> str:
    """Extract genre_logic from conditions (default 'and')."""
    for c in conditions:
        if c.get("field") == "genre" and c.get("genre_logic"):
            return c["genre_logic"]
    return "and"


def _classify_conditions(conditions: list) -> str:
    """Classify tag rule conditions as 'native' (can query Jellyfin directly),
    'tentacle' (requires Tentacle tags), or 'mixed'."""
    if not conditions:
        return "tentacle"
    fields = {c.get("field", "") for c in conditions}
    if fields <= NATIVE_FIELDS:
        return "native"
    if fields.isdisjoint(NATIVE_FIELDS):
        return "tentacle"
    return "mixed"


def _conditions_to_expressions(conditions: list) -> list:
    """Convert tag rule conditions to Jellyfin-native SmartList expressions."""
    expressions = []
    op_map = {"greater_than": "GreaterThan", "less_than": "LessThan", "equals": "Equals", "contains": "Contains"}
    for cond in conditions:
        field = cond.get("field", "")
        operator = cond.get("operator", "")
        value = cond.get("value", "")
        mapped_op = op_map.get(operator)
        if not mapped_op:
            continue

        if field == "genre":
            expressions.append({"MemberName": "Genres", "Operator": mapped_op, "TargetValue": value})
        elif field == "rating":
            expressions.append({"MemberName": "CommunityRating", "Operator": mapped_op, "TargetValue": value})
        elif field == "year":
            expressions.append({"MemberName": "ProductionYear", "Operator": mapped_op, "TargetValue": value})
    return expressions


def _rule_expressions(conditions: list, media: list, output_tag: str) -> tuple[str, list | None]:
    """(tag, expressions) for a tag rule's playlist query, the same for the
    full sync and for saving the rule.

    - Only genre/rating/year: Jellyfin's own fields.
    - One provider ("source"/"source_tag" equals) plus zero or more of
      genre/rating/year: the provider's tag(s) ("X Movies" / "X TV", the
      suffix the tagger writes) AND Jellyfin's fields, so the filters are kept
      (#540) and the playlist fills on save.
    - Anything else (list, runtime, downloaded, two providers): the rule's own
      tag, which the tagger gives only to titles that pass every condition.
    """
    conditions = conditions or []
    if conditions and _classify_conditions(conditions) == "native":
        return output_tag, _conditions_to_expressions(conditions)
    sources = [c for c in conditions if c.get("field") in ("source", "source_tag")]
    rest = [c for c in conditions if c not in sources]
    if (len(sources) != 1 or sources[0].get("operator") != "equals"
            or not sources[0].get("value") or any(c.get("field") not in NATIVE_FIELDS for c in rest)):
        return output_tag, None
    value = sources[0]["value"]
    source_tags = [f"{value} {'Movies' if m == 'Movie' else 'TV'}" for m in media]
    if not rest and len(source_tags) == 1:
        return source_tags[0], None
    expressions = [{"MemberName": "Tags", "Operator": "Contains", "TargetValue": t} for t in source_tags]
    return source_tags[0], expressions + _conditions_to_expressions(rest)


# ── Per-user SmartLists paths ────────────────────────────────────────────────

def _user_smartlists_path(db: Session, user_id: int) -> Path:
    """Return per-user SmartLists directory: /data/smartlists/{jellyfin_user_id}/"""
    user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
    if not user:
        raise ValueError(f"TentacleUser id={user_id} not found")
    base = Path(get_setting(db, "smartlists_path", "/data/smartlists"))
    return base / user.jellyfin_user_id


def _user_display_name(db: Session, user_id: int) -> str:
    """The user's name as the database has it now. A TentacleUser the session
    loaded earlier (the nightly loads every user, then works through them for
    minutes) still has the name from before a sign-in renamed them (#454)."""
    return db.query(TentacleUser.display_name).filter(TentacleUser.id == user_id).scalar() or ""


def _get_jellyfin_user_id(db: Session, user_id: int) -> str:
    """Resolve TentacleUser.id to jellyfin_user_id string."""
    user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
    return user.jellyfin_user_id if user else ""


def _build_config(name: str, tag: str, media_types: list, folder_id: str,
                  enabled: bool = True, jellyfin_user_id: str = "",
                  expressions: list = None, sort_by: str = "ReleaseDate",
                  genre_logic: str = "and") -> dict:
    user_playlists = [{"UserId": jellyfin_user_id, "JellyfinPlaylistId": ""}] if jellyfin_user_id else []

    if expressions is None:
        expressions = [{"MemberName": "Tags", "Operator": "Contains", "TargetValue": tag}]

    return {
        "Public": False,
        "UserPlaylists": user_playlists,
        "Type": "Playlist",
        "Id": folder_id,
        "Name": name,
        "FileName": "config.json",
        "CreatedByUserId": jellyfin_user_id,
        "ExpressionSets": [
            {
                "Expressions": expressions,
                "MaxItems": None,
            }
        ],
        "Order": {
            "SortOptions": [
                {
                    "SortBy": sort_by,
                    "SortOrder": "Descending",
                }
            ]
        },
        "MediaTypes": media_types,
        "GenreLogic": genre_logic,
        "IncludeExtras": False,
        "Enabled": enabled,
        "MaxItems": 500,
        "MaxPlayTimeMinutes": 0,
        "AutoRefresh": "OnLibraryChanges",
        "Schedules": [],
        "VisibilitySchedules": [],
        "SimilarityComparisonFields": [],
    }


def _playlist_ids_of_other_users(db: Session, user_id: int) -> set:
    """Canonical Jellyfin playlist ids recorded in every OTHER Tentacle user's
    SmartList configs.

    Playlist names are not unique per user: every user gets the same generated
    names ("Netflix Movies", "HBO TV", ...), and a playlist that is public or
    shared shows up in other users' item listings too. Name-keyed lookups must
    therefore never resolve to, or delete, a playlist another user's config
    already owns.
    """
    ids = set()
    for other in db.query(TentacleUser).all():
        if other.id == user_id or not other.jellyfin_user_id:
            continue
        try:
            existing = _scan_existing(_user_smartlists_path(db, other.id))
        except Exception as e:
            logger.warning(f"[SmartLists] Could not read SmartLists of user {other.id}: {e}")
            continue
        for _name, (_folder, cfg) in existing.items():
            for up in (cfg.get("UserPlaylists") or []):
                if up.get("JellyfinPlaylistId"):
                    ids.add(up["JellyfinPlaylistId"])
            if cfg.get("JellyfinPlaylistId"):
                ids.add(cfg["JellyfinPlaylistId"])
    return ids


def _playlists_visible_to_other_users(jf, db: Session, user_id: int):
    """Ids of the playlists Jellyfin lists for every OTHER user.

    A playlist Tentacle created is private, so only its owner sees it. Anything
    that shows up in a second user's listing is therefore public, shared, or
    ownerless — someone else's row, not a duplicate to reap. Returns None if any
    listing failed, so callers can refuse to delete rather than guess.

    "Other user" means every other JELLYFIN user, not just the ones with a
    Tentacle login: someone who only ever uses a Jellyfin client has no
    TentacleUser row, and on a single-admin install that made their public
    playlist look like the admin's private duplicate.
    """
    me = (_get_jellyfin_user_id(db, user_id) or "").replace("-", "").lower()
    jf_user_ids = jf.get_user_ids()
    if jf_user_ids is None:
        logger.warning("[SmartLists] Could not list Jellyfin's users")
        return None
    others = {}
    for uid in jf_user_ids:
        others[uid.replace("-", "").lower()] = uid
    for other in db.query(TentacleUser).all():
        if other.id != user_id and other.jellyfin_user_id:
            key = other.jellyfin_user_id.replace("-", "").lower()
            if key not in others:
                # Logged in to Tentacle once, since deleted in Jellyfin. Listing
                # their playlists would 404 and, read as "could not check",
                # switch the cleanup off for everyone, for ever.
                logger.debug(f"[SmartLists] Tentacle user {other.id} is no longer a Jellyfin user — skipped")
    others.pop(me, None)

    ids = set()
    for other_jf_id in others.values():
        try:
            listing = jf.get_playlists_checked(other_jf_id)
        except Exception as e:
            logger.warning(f"[SmartLists] Could not list playlists of Jellyfin user {other_jf_id}: {e}")
            return None
        if listing is None:
            logger.warning(f"[SmartLists] Playlist listing of Jellyfin user {other_jf_id} did not arrive")
            return None
        for pl in listing:
            if pl.get("Id"):
                ids.add(pl["Id"])
    return ids


def _seen_by_another_jellyfin_user(playlist_id: str, user_id: str, jellyfin_url: str,
                                   jellyfin_key: str) -> bool:
    """True when any OTHER Jellyfin user's listing contains this playlist — or
    when Jellyfin would not say, so the caller creates its own rather than
    adopting what may be someone else's.

    Tentacle's playlists are private. One that a second user can see is public
    or shared, and its owner need not have a Tentacle login (so no SmartList
    config of theirs is there to exclude it).
    """
    base = jellyfin_url.rstrip("/")
    headers = jf_headers(jellyfin_key)
    me = (user_id or "").replace("-", "").lower()
    try:
        r = requests.get(f"{base}/Users", headers=headers, timeout=10)
        r.raise_for_status()
        users = r.json()
        if not isinstance(users, list):
            return True
        for u in users:
            uid = u.get("Id") or ""
            if not uid or uid.replace("-", "").lower() == me:
                continue
            lr = requests.get(f"{base}/Users/{uid}/Items", headers=headers,
                              params={"IncludeItemTypes": "Playlist", "Recursive": "true"},
                              timeout=10)
            lr.raise_for_status()
            if any(i.get("Id") == playlist_id for i in lr.json().get("Items", [])):
                return True
        return False
    except Exception as e:
        logger.warning(f"[SmartLists] Could not check who else sees playlist {playlist_id}: {e}")
        return True


def _mark_playlist(playlist_id: str, user_id: str, jellyfin_url: str, jellyfin_key: str) -> bool:
    """Mark a playlist as Tentacle's own (#152). A failure is healed by the next
    full sync, which marks every playlist a SmartList config links."""
    try:
        from services.jellyfin import JellyfinService
        if JellyfinService(jellyfin_url, jellyfin_key, user_id).mark_tentacle_playlist(playlist_id, user_id):
            return True
    except Exception as e:
        logger.debug(f"[SmartLists] Marking playlist {playlist_id} failed: {e}")
    logger.warning(f"[SmartLists] Could not mark playlist {playlist_id} as Tentacle's; the next sync retries")
    return False


def _find_jellyfin_playlist(name: str, user_id: str, jellyfin_url: str, jellyfin_key: str,
                            exclude_ids: set = None) -> str:
    """Find Tentacle's own playlist of this exact name for a user. Returns its ID or "".

    Only a playlist Tentacle made (it carries Tentacle's mark, see
    services.jellyfin.TENTACLE_PLAYLIST_PROVIDER) is taken over, or an EMPTY one,
    which is then marked: an interrupted create (the playlist was made, the mark
    or the config write wasn't), or an empty playlist of the user's with nothing
    to lose. A user's own playlist with entries is never taken: every refresh
    replaced its hand-picked entries with the rule's, and deleting the rule
    deleted it (#152). Tentacle then makes a playlist of its own next to it.
    This is also how a wiped data directory finds its playlists again.

    `exclude_ids` holds playlist ids other users' SmartLists already own; a
    shared or public playlist of theirs carries the same name and would
    otherwise be adopted here, making two users write to one playlist.
    """
    from services.jellyfin import is_tentacle_playlist
    try:
        r = requests.get(
            f"{jellyfin_url.rstrip('/')}/Users/{user_id}/Items",
            headers=jf_headers(jellyfin_key),
            params={
                "IncludeItemTypes": "Playlist",
                "Recursive": "true",
                "SearchTerm": name,
                # Without Fields=ChildCount an EMPTY playlist has no ChildCount
                # key at all (checked on 10.11.8), so a missing key is "unknown",
                # never "empty".
                "Fields": "ChildCount,ProviderIds",
            },
            timeout=10,
        )
        r.raise_for_status()
        marked, empty = [], []
        for item in r.json().get("Items", []):
            if item.get("Name") != name:
                continue
            if exclude_ids and item.get("Id") in exclude_ids:
                logger.info(
                    f"[SmartLists] Ignoring visible playlist '{name}' ({item['Id']}) — "
                    f"it is another user's SmartList playlist"
                )
                continue
            if _seen_by_another_jellyfin_user(item["Id"], user_id, jellyfin_url, jellyfin_key):
                logger.info(
                    f"[SmartLists] Ignoring visible playlist '{name}' ({item['Id']}) — "
                    f"another Jellyfin user sees it too, so it is shared/public, not this user's own"
                )
                continue
            if is_tentacle_playlist(item):
                marked.append(item["Id"])
            elif item.get("ChildCount") == 0:
                empty.append(item["Id"])
            else:
                logger.info(
                    f"[SmartLists] Leaving playlist '{name}' ({item['Id']}) alone — the user made it "
                    f"(no Tentacle mark) and it has entries; Tentacle makes its own"
                )
        if marked:
            logger.info(f"[SmartLists] Found Tentacle's playlist '{name}' (ID: {marked[0]})")
            return marked[0]
        if empty:
            logger.info(f"[SmartLists] Taking over empty playlist '{name}' (ID: {empty[0]})")
            _mark_playlist(empty[0], user_id, jellyfin_url, jellyfin_key)
            return empty[0]
    except Exception as e:
        logger.debug(f"Could not search for playlist '{name}': {e}")
    return ""


def _create_jellyfin_playlist(name: str, user_id: str, jellyfin_url: str, jellyfin_key: str,
                             exclude_ids: set = None) -> str:
    """Find Tentacle's playlist of this name, or create a private one owned by
    user_id and mark it as Tentacle's."""
    # First check if Tentacle's playlist with this name already exists — avoids duplicates
    existing_id = _find_jellyfin_playlist(name, user_id, jellyfin_url, jellyfin_key,
                                          exclude_ids=exclude_ids)
    if existing_id:
        return existing_id

    try:
        r = requests.post(
            f"{jellyfin_url.rstrip('/')}/Playlists",
            headers={
                **jf_headers(jellyfin_key),
                "Content-Type": "application/json",
            },
            json={
                "Name": name,
                "UserId": user_id,
                "MediaType": "Unknown",
                "IsPublic": False,
            },
            timeout=10,
        )
        r.raise_for_status()
        playlist_id = r.json().get("Id", "")
    except Exception as e:
        logger.warning(f"Could not create Jellyfin playlist '{name}' for user {user_id}: {e}")
        return ""
    if playlist_id:
        _mark_playlist(playlist_id, user_id, jellyfin_url, jellyfin_key)
    return playlist_id


def get_desired_smartlists(db: Session, user_id: int = None) -> list:
    """Build the full list of SmartList definitions from:
    1. Enabled auto playlists (source, list, built-in) — filtered by user
    2. Custom playlists (tag rules) — filtered by user

    If user_id is None, returns the union across all users (legacy compat).
    """
    from models.database import ListSubscription, ListItem, AutoPlaylistToggle, Movie, Series
    smartlists = []
    existing_tags = set()

    # ── Auto playlists (source-based, from enabled toggles) ──
    toggle_query = db.query(AutoPlaylistToggle)
    if user_id is not None:
        toggle_query = toggle_query.filter(AutoPlaylistToggle.user_id == user_id)
    toggles = {t.key: t.enabled for t in toggle_query.all()}

    # Source playlists from VOD content
    movie_tags = db.query(Movie.source_tag).filter(
        Movie.source_tag.isnot(None), Movie.source_tag != "",
        Movie.source != "radarr",
    ).distinct().all()
    for (source_tag,) in movie_tags:
        key = f"source:{source_tag}:movies"
        tag = f"{source_tag} Movies"
        if toggles.get(key) and tag not in existing_tags:
            smartlists.append({"name": tag, "tag": tag, "media_type": ["Movie"], "enabled": True, "source": "auto"})
            existing_tags.add(tag)

    series_tags = db.query(Series.source_tag).filter(
        Series.source_tag.isnot(None), Series.source_tag != "",
        Series.source != "sonarr",
    ).distinct().all()
    for (source_tag,) in series_tags:
        key = f"source:{source_tag}:series"
        tag = f"{source_tag} TV"
        if toggles.get(key) and tag not in existing_tags:
            smartlists.append({"name": tag, "tag": tag, "media_type": ["Series"], "enabled": True, "source": "auto"})
            existing_tags.add(tag)

    # Built-in playlists — (name, media_types, default_sort, max_items or None)
    # default_sort: applied on initial creation. User can always change sort from the dashboard.
    # Once the user sets a sort via the dashboard, it's preserved across syncs via PRESERVED_FIELDS.
    builtin_map = {
        "builtin:recently_added_movies": ("Recently Added Movies", ["Movie"], "DateCreated", 50),
        "builtin:recently_added_tv": ("Recently Added TV", ["Series"], "DateCreated", 50),
        "builtin:downloaded_movies": ("Downloaded Movies", ["Movie"], "DateCreated", None),
        "builtin:downloaded_tv": ("Downloaded TV", ["Series"], "DateCreated", None),
    }
    for bkey, (bname, bmedia, bdefault_sort, bmax) in builtin_map.items():
        if toggles.get(bkey) and bname not in existing_tags:
            sl = {"name": bname, "tag": bname, "media_type": bmedia, "enabled": True, "source": "auto"}
            if bdefault_sort:
                sl["default_sort"] = bdefault_sort
            if bmax:
                sl["max_items"] = bmax
            smartlists.append(sl)
            existing_tags.add(bname)

    # Per-user downloads playlist — dynamic tag based on user display name
    if user_id is not None and toggles.get("builtin:my_downloads"):
        user_name = _user_display_name(db, user_id)
        if user_name:
            # Switched on, it's made before their first download too ("My
            # Downloads" in the row picker); empty, its row isn't drawn
            user_tag = downloads_tag(user_name)
            if user_tag not in existing_tags:
                smartlists.append({
                    "name": user_tag, "tag": user_tag,
                    "media_type": ["Movie", "Series"], "enabled": True, "source": "auto",
                    "default_sort": "DateCreated",
                })
                existing_tags.add(user_tag)

    # ── YouTube channel playlists ──
    # Every channel someone follows becomes a playlist of its uploads, for
    # them (services/youtube/follows.py: nobody else sees its videos).
    # Following is the decision; the choice is whether it goes on a home
    # screen, made on the Home Screen tab like any other row.
    # The tag is already in every video's NFO, which Jellyfin reads for .strm
    # files, so no tagger pass is needed. Being *desired* is also what keeps
    # the orphan cleanup and write_home_config from dropping the row.
    if user_id is not None:
        from models.database import YouTubeChannel
        from services.youtube.indexer import MAX_KEEP
        from services.youtube.follows import followed_ids
        theirs = followed_ids(db, _get_jellyfin_user_id(db, user_id) or "")
        channels = db.query(YouTubeChannel).filter(
            YouTubeChannel.enabled == True).order_by(YouTubeChannel.title).all()  # noqa: E712
        for channel in channels:
            if channel.id not in theirs:
                continue
            if channel.title in existing_tags:
                continue
            smartlists.append({
                "name": channel.title,
                "tag": f"yt:{channel.slug}",
                # Movies, not Series: Jellyfin expands a series into episodes
                # inside a playlist, and playlists can't hold Live TV items.
                "media_type": ["Movie"],
                "enabled": True,
                "source": "auto",
                "max_items": MAX_KEEP,
                # ReleaseDate maps to Jellyfin's PremiereDate, which is where
                # the NFO writes the upload date — so Descending is newest first.
                "default_sort": "ReleaseDate",
            })
            existing_tags.add(channel.title)

    # ── List playlists (use ListSubscription.playlist_enabled) ──
    list_query = db.query(ListSubscription).filter(
        ListSubscription.playlist_enabled == True,
        ListSubscription.active == True,
    )
    if user_id is not None:
        list_query = list_query.filter(ListSubscription.user_id == user_id)
    enabled_lists = list_query.all()
    for lst in enabled_lists:
        if lst.tag in existing_tags:
            continue
        item_types = db.query(ListItem.media_type).filter(
            ListItem.list_id == lst.id,
            ListItem.media_type.isnot(None),
        ).distinct().all()
        types = {t[0] for t in item_types if t[0]}
        if types == {"movie"}:
            media = ["Movie"]
        elif types == {"series"}:
            media = ["Series"]
        else:
            media = ["Movie", "Series"]

        smartlists.append({
            "name": lst.tag, "tag": lst.tag, "media_type": media,
            "enabled": True, "source": "list",
        })
        existing_tags.add(lst.tag)

    # ── Custom playlists from tag rules ──
    rule_query = db.query(TagRule).filter(TagRule.active == True)
    if user_id is not None:
        rule_query = rule_query.filter(TagRule.user_id == user_id)
    active_rules = rule_query.all()
    for rule in active_rules:
        if rule.output_tag in existing_tags:
            continue
        media = ["Movie", "Series"]
        if rule.apply_to == "movies":
            media = ["Movie"]
        elif rule.apply_to == "series":
            media = ["Series"]
        tag, expressions = _rule_expressions(rule.conditions, media, rule.output_tag)
        gl = _extract_genre_logic(rule.conditions or [])
        sl_entry = {"name": rule.output_tag, "tag": tag, "media_type": media, "enabled": True, "source": "custom", "genre_logic": gl}
        if expressions:
            sl_entry["expressions"] = expressions
        smartlists.append(sl_entry)
        existing_tags.add(rule.output_tag)

    return smartlists


def _rollback_quietly(db: Session) -> None:
    """Leave the shared session usable for the next user after a failed one."""
    try:
        db.rollback()
    except Exception:
        pass


def _scan_existing(smartlists_path: Path) -> dict:
    """Scan existing SmartList folders and return {name: (folder_path, config_data)}."""
    existing = {}
    if not smartlists_path.exists():
        return existing
    for folder in smartlists_path.iterdir():
        if not folder.is_dir():
            continue
        config_file = folder / "config.json"
        if config_file.exists():
            try:
                data = json.loads(config_file.read_text(encoding="utf-8"))
                name = data.get("Name", "")
                if isinstance(name, str) and name:
                    existing[name] = (folder, data)
                elif name:
                    logger.warning(f"[SmartLists] Skipping {config_file}: its Name is not text")
            except Exception:
                continue
    return existing


def migrate_global_smartlists_to_user(db: Session, user_id: int):
    """One-time migration: move existing global /data/smartlists/* configs
    into the admin user's per-user directory. Only runs if the user's
    per-user directory doesn't exist yet and the global dir has content."""
    try:
        user_path = _user_smartlists_path(db, user_id)
    except ValueError:
        return

    if user_path.exists():
        return  # Already migrated

    global_path = Path(get_setting(db, "smartlists_path", "/data/smartlists"))
    if not global_path.exists():
        return

    # Check if there are SmartList folders directly in the global path
    # (not in per-user subdirs — those would be jellyfin_user_id dirs)
    configs_to_move = []
    for item in global_path.iterdir():
        if item.is_dir() and (item / "config.json").exists():
            configs_to_move.append(item)

    if not configs_to_move:
        return

    user_path.mkdir(parents=True, exist_ok=True)
    moved = 0
    for folder in configs_to_move:
        dest = user_path / folder.name
        try:
            shutil.move(str(folder), str(dest))
            moved += 1
        except Exception as e:
            logger.warning(f"Failed to migrate SmartList folder {folder.name}: {e}")

    if moved:
        logger.info(f"Migrated {moved} global SmartList configs to user dir {user_path}")


def _enabled_toggle_names(db: Session, user_id: int) -> set:
    """Playlist names the user has switched ON, regardless of current content.

    Mirrors the name derivation in get_desired_smartlists(): a source toggle
    key `source:<tag>:movies` maps to the playlist "<tag> Movies". Used to
    protect a user's choices from content that is temporarily missing.
    """
    from models.database import AutoPlaylistToggle
    builtin_names = {
        "builtin:recently_added_movies": "Recently Added Movies",
        "builtin:recently_added_tv": "Recently Added TV",
        "builtin:downloaded_movies": "Downloaded Movies",
        "builtin:downloaded_tv": "Downloaded TV",
    }
    names = set()
    toggles = db.query(AutoPlaylistToggle).filter(
        AutoPlaylistToggle.user_id == user_id,
        AutoPlaylistToggle.enabled == True,  # noqa: E712 — SQLAlchemy needs ==
    ).all()
    for t in toggles:
        key = t.key or ""
        if key in builtin_names:
            names.add(builtin_names[key])
        elif key == "builtin:my_downloads":
            user_name = _user_display_name(db, user_id)
            if user_name:
                names.add(downloads_tag(user_name))
        elif key.startswith("source:"):
            parts = key.split(":")
            # source:<tag>:movies — rejoin the middle so a tag containing
            # a colon (e.g. "Sky: Cinema") still resolves correctly
            if len(parts) >= 3:
                tag = ":".join(parts[1:-1])
                kind = parts[-1]
                if kind == "movies":
                    names.add(f"{tag} Movies")
                elif kind == "series":
                    names.add(f"{tag} TV")
    return names


def _is_downloads_config(name: str, config: dict) -> bool:
    """Whether a SmartList config is a "<name>'s Downloads" as
    get_desired_smartlists() builds it: one Tags expression on its own name."""
    sets = config.get("ExpressionSets") or []
    return (name.endswith("'s Downloads") and len(sets) == 1
            and (sets[0] or {}).get("Expressions") == [
                {"MemberName": "Tags", "Operator": "Contains", "TargetValue": name}])


def _follow_downloads_rename(db: Session, user_id: int, wanted: set, existing: dict,
                             jf_user_id: str, jellyfin_url: str, jellyfin_key: str) -> str:
    """Rename a renamed user's "<old name>'s Downloads" to their current name
    in place: same folder, same Jellyfin playlist id and entries, so the home
    row and the hero stay on it (#454). Updates `existing`. Returns the old
    name, or "" when there was nothing to rename.

    The old name is one the sign-in that renamed them retired: the orphan
    sweep used to delete that playlist and create an empty one under the new
    name. Only Tentacle's own Jellyfin playlist is renamed (#152); a user's
    own one keeps its name and stays linked."""
    from services.tagger import retired_tags
    user_name = _user_display_name(db, user_id)
    if not user_name:
        return ""
    new = downloads_tag(user_name)
    if new not in wanted or new in existing:
        return ""
    retired = retired_tags(db)
    old_names = [n for n, (_, data) in existing.items()
                 if n in retired and n not in wanted and _is_downloads_config(n, data)]
    if len(old_names) != 1:
        return ""
    old = old_names[0]
    folder, config = existing.pop(old)
    config["Name"] = new
    config["ExpressionSets"][0]["Expressions"] = [
        {"MemberName": "Tags", "Operator": "Contains", "TargetValue": new}]
    _atomic_write_json(folder / "config.json", config)
    existing[new] = (folder, config)
    logger.info(f"[SmartLists] User {user_id} was renamed: '{old}' is now '{new}'")
    if jellyfin_url and jellyfin_key:
        from services.jellyfin import JellyfinService
        for entry in (config.get("UserPlaylists") or []):
            pid = entry.get("JellyfinPlaylistId")
            if not pid:
                continue
            # The config links it by id, so a playlist that keeps its old name
            # in Jellyfin is still this user's Downloads and still filled.
            try:
                if not JellyfinService(jellyfin_url, jellyfin_key, jf_user_id).rename_tentacle_playlist(
                        pid, new, jf_user_id):
                    logger.warning(f"[SmartLists] Jellyfin playlist {pid} keeps the name '{old}'")
            except Exception as e:
                logger.warning(f"[SmartLists] Could not rename Jellyfin playlist {pid} to '{new}': {e}")
    return old


def playlist_names_still_made(db: Session, user_id: int) -> set:
    """Names of the playlists something of this user's still makes: what
    get_desired_smartlists() builds, plus the switched-on ones the orphan
    sweep in sync_smartlists() protects. One name can have two producers (a
    list and a rule on one tag, a rule named like a built-in), so a fast path
    that removes a playlist by name must leave these alone (#382)."""
    return {s["name"] for s in get_desired_smartlists(db, user_id=user_id)} | _enabled_toggle_names(db, user_id)


def sync_smartlists(db: Session, user_id: int = None) -> dict:
    """Sync per-user SmartList config files to disk. Returns {created, updated, total}.

    Each user gets their own SmartList directory and Jellyfin playlists (IsPublic=false).
    Does NOT write home config — call write_home_config() separately per-user.

    If user_id is None, syncs for all users.
    """
    if user_id is None:
        # Sync for all users
        users = db.query(TentacleUser).all()
        if not users:
            return {"created": 0, "updated": 0, "removed": 0, "total": 0}
        combined = {"created": 0, "updated": 0, "removed": 0, "total": 0}
        for u in users:
            # One user's failure (a Jellyfin error, a config file that can't be
            # read) must not stop the others, as in the nightly loop.
            try:
                result = sync_smartlists(db, user_id=u.id)
            except Exception as e:
                _rollback_quietly(db)
                logger.warning(f"[SmartLists] Playlist sync failed for user {u.id}: {e}", exc_info=True)
                combined["errors"] = combined.get("errors", 0) + 1
                continue
            for key in ("created", "updated", "removed", "total"):
                combined[key] += result.get(key, 0)
        # Artwork sync is global (once after all users)
        try:
            from routers.collections import sync_playlist_artwork
            combined["artwork"] = sync_playlist_artwork(db)
        except Exception as e:
            logger.warning(f"Artwork sync failed: {e}")
        return combined

    # Single-user sync
    try:
        smartlists_path = _user_smartlists_path(db, user_id)
    except ValueError as e:
        return {"created": 0, "updated": 0, "total": 0, "error": str(e)}

    if not smartlists_path.exists():
        try:
            smartlists_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(f"Cannot create SmartLists path {smartlists_path}: {e}")
            return {"created": 0, "updated": 0, "total": 0, "error": str(e)}

    desired = get_desired_smartlists(db, user_id=user_id)
    existing = _scan_existing(smartlists_path)
    jf_user_id = _get_jellyfin_user_id(db, user_id)
    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")

    # Playlists the user has explicitly enabled are protected even when they
    # aren't in `desired` right now (see the orphan cleanup below).
    protected_names = _enabled_toggle_names(db, user_id)
    _follow_downloads_rename(db, user_id, {sl["name"] for sl in desired} | protected_names, existing,
                             jf_user_id, jellyfin_url, jellyfin_key)

    # Playlists other users' configs own — never adopt one by name (see
    # _playlist_ids_of_other_users). Read once per sync, not once per playlist.
    other_playlist_ids = _playlist_ids_of_other_users(db, user_id)

    created = 0
    updated = 0
    changed_names = []  # Track which playlists were created or need refresh

    for sl in desired:
        name = sl["name"]
        tag = sl["tag"]
        media_types = sl["media_type"]
        enabled = sl["enabled"]
        expressions = sl.get("expressions")  # None for tag-based, list for native
        default_sort = sl.get("default_sort")  # Default sort for new playlists (user can change)
        forced_max = sl.get("max_items")  # Built-in playlists can cap item count
        gl = sl.get("genre_logic", "and")

        if name in existing:
            # Update existing
            folder, old_data = existing[name]
            folder_id = old_data.get("Id", str(uuid.uuid4()))
            config = _build_config(name, tag, media_types, folder_id, enabled, jf_user_id, expressions=expressions,
                                   sort_by=default_sort or "ReleaseDate", genre_logic=gl)

            # Preserve user-managed fields from existing config
            for field in PRESERVED_FIELDS:
                if field in old_data:
                    config[field] = old_data[field]

            # Built-in playlists with forced max items always override
            if forced_max:
                config["MaxItems"] = forced_max

            # Preserve UserPlaylists entries that have a linked JellyfinPlaylistId
            old_playlists = old_data.get("UserPlaylists", [])
            for entry in old_playlists:
                if entry.get("JellyfinPlaylistId"):
                    config["UserPlaylists"] = old_playlists
                    break
            else:
                # No linked playlists — create one if we have Jellyfin credentials
                if jf_user_id and jellyfin_url and jellyfin_key:
                    playlist_id = _create_jellyfin_playlist(name, jf_user_id, jellyfin_url, jellyfin_key,
                                                            exclude_ids=other_playlist_ids)
                    if playlist_id:
                        config["UserPlaylists"] = [{"UserId": jf_user_id, "JellyfinPlaylistId": playlist_id}]

            # Detect if expressions changed (custom playlist was edited)
            old_exprs = old_data.get("ExpressionSets", [])
            new_exprs = config.get("ExpressionSets", [])
            if old_exprs != new_exprs or old_data.get("MediaTypes") != config.get("MediaTypes"):
                changed_names.append(name)

            config_file = folder / "config.json"
            config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")
            updated += 1
        else:
            # Create new folder
            folder_id = str(uuid.uuid4())
            folder = smartlists_path / folder_id
            folder.mkdir(parents=True, exist_ok=True)

            config = _build_config(name, tag, media_types, folder_id, enabled, jf_user_id, expressions=expressions,
                                   sort_by=default_sort or "ReleaseDate", genre_logic=gl)

            if forced_max:
                config["MaxItems"] = forced_max

            # Create private Jellyfin playlist for this user
            if jf_user_id and jellyfin_url and jellyfin_key:
                playlist_id = _create_jellyfin_playlist(name, jf_user_id, jellyfin_url, jellyfin_key,
                                                        exclude_ids=other_playlist_ids)
                if playlist_id:
                    config["UserPlaylists"] = [{"UserId": jf_user_id, "JellyfinPlaylistId": playlist_id}]

            config_file = folder / "config.json"
            config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")
            changed_names.append(name)
            created += 1

    # Clean up orphaned SmartList folders (deleted tag rules, disabled toggles, removed providers)
    desired_names = {sl["name"] for sl in desired}

    # Playlists the user has explicitly enabled (protected_names) are kept even
    # when they aren't in `desired` right now. `desired` is derived from current
    # content, so a source with no rows this run (provider blip, partial sync,
    # orphan sweep) drops out of it — and deleting the Jellyfin playlist + folder
    # on that basis is irreversible and takes the user's home row with it.
    orphaned = {
        name: (folder, data) for name, (folder, data) in existing.items()
        if name not in desired_names and name not in protected_names
    }
    skipped_protected = [
        name for name in existing
        if name not in desired_names and name in protected_names
    ]
    if skipped_protected:
        logger.warning(
            f"SmartLists for user {user_id} have no matching content right now but are "
            f"enabled — keeping them instead of deleting: {skipped_protected}"
        )
    removed = 0

    # Safety check: only skip if ALL existing playlists would be removed and none are desired
    # (likely a transient DB issue). Partial orphan removal is normal — e.g. provider deleted.
    if orphaned and len(orphaned) == len(existing) and not desired:
        logger.warning(
            f"Skipping orphan cleanup for user {user_id}: ALL {len(orphaned)} playlists would be removed "
            f"with 0 desired — likely a transient issue. "
            f"Orphans: {list(orphaned.keys())}"
        )
    else:
        for name, (folder, data) in orphaned.items():
            # Delete the Jellyfin playlist if it exists
            playlist_id = None
            for entry in (data.get("UserPlaylists") or []):
                if entry.get("JellyfinPlaylistId"):
                    playlist_id = entry["JellyfinPlaylistId"]
                    break
            playlist_deleted = False
            if playlist_id and jellyfin_url and jellyfin_key:
                try:
                    from services.jellyfin import JellyfinService
                    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)
                    # Only a playlist Tentacle made; a user's own is unlinked and kept (#152).
                    playlist_deleted = jf.delete_tentacle_playlist(playlist_id, jf_user_id)
                except Exception as e:
                    logger.warning(f"Could not delete Jellyfin playlist for '{name}': {e}")

            # Remove the folder from disk
            try:
                shutil.rmtree(folder)
                logger.info(f"Removed orphaned SmartList folder: {name}")
                removed += 1
                # Both deletions above are irreversible — leave an audit trail.
                from models.database import log_deletion
                log_deletion(
                    db, kind="smartlist-orphan", name=name, reason="auto",
                    detail=f"SmartList no longer desired for user {user_id} — folder removed"
                           + (f", Jellyfin playlist {playlist_id} deleted" if playlist_deleted
                              else f", Jellyfin playlist {playlist_id} kept" if playlist_id else ""),
                )
            except Exception as e:
                logger.warning(f"Could not remove folder for '{name}': {e}")

    # Clean up stale AutoPlaylistToggle entries (sources that no longer have content)
    try:
        from models.database import AutoPlaylistToggle
        valid_keys = set()
        # Source keys from current DB content
        movie_src = db.query(Movie.source_tag).filter(
            Movie.source_tag.isnot(None), Movie.source_tag != "", Movie.source != "radarr",
        ).distinct().all()
        for (tag,) in movie_src:
            valid_keys.add(f"source:{tag}:movies")
        series_src = db.query(Series.source_tag).filter(
            Series.source_tag.isnot(None), Series.source_tag != "", Series.source != "sonarr",
        ).distinct().all()
        for (tag,) in series_src:
            valid_keys.add(f"source:{tag}:series")
        # Built-in keys are always valid
        valid_keys.update(["builtin:recently_added_movies", "builtin:recently_added_tv",
                          "builtin:downloaded_movies", "builtin:downloaded_tv", "builtin:my_downloads"])

        stale_toggles = db.query(AutoPlaylistToggle).filter(
            AutoPlaylistToggle.user_id == user_id,
            ~AutoPlaylistToggle.key.in_(valid_keys),
            ~AutoPlaylistToggle.key.like("list:%"),  # Lists use ListSubscription, not toggles
        ).all()

        # An ENABLED toggle is the user saying "I want this row whenever there's
        # content for it". Content being absent right now — a provider blip, a
        # category briefly un-whitelisted, a partial sync — is not the user
        # changing their mind, and deleting the row cascades into SmartList +
        # Jellyfin playlist + home row deletion that never comes back. Only ever
        # prune toggles the user has switched OFF.
        keep_enabled = [t for t in stale_toggles if t.enabled]
        stale_toggles = [t for t in stale_toggles if not t.enabled]
        if keep_enabled:
            logger.warning(
                f"Auto playlist toggles for user {user_id} have no matching content right now "
                f"but are enabled — keeping them: {[t.key for t in keep_enabled]}"
            )

        if stale_toggles:
            stale_keys = [t.key for t in stale_toggles]
            for t in stale_toggles:
                db.delete(t)
            db.commit()
            logger.info(f"Cleaned up {len(stale_keys)} stale auto playlist toggles for user {user_id}: {stale_keys}")
    except Exception as e:
        logger.warning(f"Failed to clean stale toggles for user {user_id}: {e}")

    try:
        _mark_linked_playlists(db, user_id, jf_user_id, jellyfin_url, jellyfin_key)
    except Exception as e:
        logger.warning(f"[SmartLists] Marking user {user_id}'s playlists failed: {e}")

    logger.info(f"SmartLists sync (user {user_id}): {created} created, {updated} updated, {removed} removed, {len(desired)} total")

    return {
        "created": created, "updated": updated, "removed": removed, "total": len(desired),
        "changed_names": changed_names,
    }


def _mark_linked_playlists(db: Session, user_id: int, jf_user_id: str, jellyfin_url: str,
                           jellyfin_key: str) -> int:
    """Mark every playlist this user's SmartList configs link, if it isn't yet (#152).

    The first sync after the upgrade marks every playlist Tentacle already
    manages, so they are found again after a wiped data directory and are
    still deleted when their rule goes. A playlist that was the user's own
    before Tentacle took it over by name can't be told apart and is
    grandfathered (its hand-picked entries were replaced long ago). After that
    this only heals a mark that failed when a playlist was created. A linked
    playlist another Jellyfin user also sees is shared, not this user's
    alone, and is never marked. Returns how many were marked.
    """
    if not (jf_user_id and jellyfin_url and jellyfin_key):
        return 0
    from services.jellyfin import JellyfinService, is_tentacle_playlist
    try:
        smartlists_path = _user_smartlists_path(db, user_id)
    except ValueError:
        return 0
    linked = set()
    for _name, (_folder, config) in _scan_existing(smartlists_path).items():
        for up in (config.get("UserPlaylists") or []):
            if up.get("JellyfinPlaylistId"):
                linked.add(up["JellyfinPlaylistId"])
        if config.get("JellyfinPlaylistId"):
            linked.add(config["JellyfinPlaylistId"])
    if not linked:
        return 0
    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)
    listing = jf.get_playlists_checked(jf_user_id)
    if listing is None:
        return 0
    unmarked = [pl["Id"] for pl in listing if pl.get("Id") in linked and not is_tentacle_playlist(pl)]
    if not unmarked:
        return 0
    shared = _playlists_visible_to_other_users(jf, db, user_id)
    if shared is None:
        logger.info(f"[SmartLists] Not marking user {user_id}'s playlists this run: "
                    f"shared playlists can't be told apart")
        return 0
    marked = 0
    for pid in unmarked:
        if pid in shared:
            logger.info(f"[SmartLists] Not marking playlist {pid}: another Jellyfin user sees it too")
            continue
        if jf.mark_tentacle_playlist(pid, jf_user_id):
            marked += 1
    if marked:
        logger.info(f"[SmartLists] Marked {marked} of user {user_id}'s playlists as Tentacle's")
    return marked


def _get_smartlists_with_playlist_ids(db: Session, user_id: int = None) -> list:
    """Scan existing per-user SmartList configs and return those with a non-empty JellyfinPlaylistId."""
    if user_id is not None:
        try:
            smartlists_path = _user_smartlists_path(db, user_id)
        except ValueError:
            return []
    else:
        smartlists_path = Path(get_setting(db, "smartlists_path", "/data/smartlists"))
    existing = _scan_existing(smartlists_path)
    result = []
    for name, (_folder, data) in existing.items():
        playlist_id = ""
        user_playlists = data.get("UserPlaylists", [])
        for entry in user_playlists:
            if entry.get("JellyfinPlaylistId"):
                playlist_id = entry["JellyfinPlaylistId"]
                break
        if not playlist_id:
            continue

        # Extract sort info from config
        sort_by = "releasedate"
        sort_order = "Descending"
        order = data.get("Order") or {}
        sort_options = order.get("SortOptions") or []
        if sort_options:
            raw_sort = sort_options[0].get("SortBy", "ReleaseDate")
            sort_by = SORT_BY_DISPLAY.get(raw_sort, "releasedate")
            sort_order = sort_options[0].get("SortOrder", "Descending")

        # YouTube artwork is 16:9 and has no portrait form, so those rows
        # default to wide cards. Detected from the tag the playlist queries
        # rather than its name, which the user can change.
        expr_sets = data.get("ExpressionSets") or []
        yt_tags = sorted({
            str(e.get("TargetValue"))
            for es in expr_sets for e in (es.get("Expressions") or [])
            if str(e.get("TargetValue") or "").startswith("yt:")
        })
        is_youtube = bool(yt_tags)

        result.append({
            "name": name,
            "playlist_id": playlist_id,
            "media_types": data.get("MediaTypes", []),
            "enabled": data.get("Enabled", True),
            "sort_by": sort_by,
            "sort_order": sort_order,
            "is_youtube": is_youtube,
            # The channel identity ("yt:<slug>") the playlist queries: what
            # a channel removal matches on, never the display name.
            "yt_tags": yt_tags,
        })
    return result


def _user_home_config_path(db: Session, user_id: int = None) -> Path:
    """Return per-user home config path, or legacy global path if no user."""
    if user_id is not None:
        user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
        if user:
            d = Path("/data/home-configs")
            d.mkdir(parents=True, exist_ok=True)
            return d / f"{user.jellyfin_user_id}.json"
    return Path(get_setting(db, "home_config_path", "/data/tentacle-home.json"))


# Home rows are hand-configured and never re-added automatically, so an
# unresolvable row is kept rather than dropped until it has been unresolvable
# this long — long enough to outlast any transient sync failure, short enough
# that a genuinely deleted playlist doesn't leave a dead row forever.
UNRESOLVED_ROW_GRACE_DAYS = 7
HOME_CONFIG_BACKUPS = 10


def _unresolved_for_days(since_iso: str) -> float:
    """Days since an ISO timestamp. Unparseable values count as 0 (keep the row)."""
    try:
        return (datetime.utcnow() - datetime.fromisoformat(since_iso)).total_seconds() / 86400
    except (TypeError, ValueError):
        return 0.0


def _backup_home_config(path: Path) -> None:
    """Copy the current home config aside before it is overwritten.

    The home layout is the only Tentacle state with no other snapshot, so a bad
    regeneration is otherwise unrecoverable. Keeps the last
    HOME_CONFIG_BACKUPS copies (the file is ~2 KB). Never raises — a failed
    backup must not block the write.
    """
    try:
        if not path.exists():
            return
        backups = path.parent / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        # Microseconds: two writes in the same second (a seed then a
        # regeneration) used to share one name, so the second backup replaced
        # the first — which could be the only copy of a corrupt original.
        stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S%f")
        shutil.copy2(path, backups / f"{path.stem}-{stamp}.json")
        old = sorted(backups.glob(f"{path.stem}-*.json"))
        for stale in old[:-HOME_CONFIG_BACKUPS]:
            stale.unlink(missing_ok=True)
    except Exception as e:
        logger.warning(f"Could not back up home config {path}: {e}")


def write_home_json(path: Path, config: dict) -> None:
    """Write a home config, keeping a copy of what it replaces.

    The home layout is the only Tentacle state with no other snapshot, and the
    Home Screen page rewrites this file on every edit (reorder, remove row,
    hero, toolbar). Those writes used to go straight to _atomic_write_json, so
    a mistaken removal was unrecoverable. Identical rewrites are not backed up,
    so polling/no-op saves can't push real history out of the capped set.
    """
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    except Exception:
        current = None
    if current != config:
        _backup_home_config(path)
    _atomic_write_json(path, config)


def write_home_config(db: Session, user_id: int = None, dropped_ids: frozenset = frozenset()) -> dict:
    """Generate and write per-user home config based on current SmartLists.

    Preserves existing row order, hero pick, and built-in Jellyfin sections.
    Only playlist rows are validated against disk (built-in sections are always kept).
    `dropped_ids` are playlists the user just deleted (a deleted list, #679):
    their rows go now instead of lingering as unresolvable.
    Returns the config dict that was written.
    """
    home_row_limit = int(get_setting(db, "home_row_limit", "20") or "20")
    smartlists = _get_smartlists_with_playlist_ids(db, user_id=user_id)

    if not smartlists:
        # A user who already has a home config keeps it untouched: an empty
        # lookup can be transient, and rebuilding from it would drop their rows.
        if user_id is None or get_home_config(db, user_id=user_id):
            logger.warning(f"No SmartLists with JellyfinPlaylistId found for user {user_id}, skipping home config write")
            return {}
        # A user with no playlists and no config at all — a new household
        # member, a fresh install's owner — used to get nothing until the
        # nightly job or a settings change, so their home and toolbar were
        # blank (#120). They start on the default home (services/default_home).
        from services.default_home import apply_default
        user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
        return apply_default(db, user, build=True) if user else {}

    # A user who has playlists but no home config yet — every user gets the
    # YouTube channel playlists, so a new household member has at least one —
    # used to get a config with no rows at all: the starter rows below were only
    # built when the user had NO playlists, and once this empty file existed the
    # starter seed never ran again. Seed first, so this regeneration keeps the
    # starter built-in rows and toolbar exactly as for a user with no playlists.
    # Gate on the FILE, not on its contents: get_home_config() also answers {}
    # for an unreadable file, and seeding over that destroyed the only copy of
    # the user's old rows. (Users already given `rows: []` by the old code keep
    # it: that cannot be told apart from rows removed on purpose.)
    if user_id is not None and not _home_config_exists(db, user_id):
        from services.default_home import apply_default
        new_user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
        if new_user:
            # Writes the file, then comes back here for the rest
            return apply_default(db, new_user, build=True)

    with home_config_lock:
        existing_config = get_home_config(db, user_id=user_id)
        existing_rows = existing_config.get("rows", []) if existing_config else []
        existing_hero = existing_config.get("hero") if existing_config else None

        # Set of playlist_ids from the disk scan (current truth)
        current_ids = {sl["playlist_id"] for sl in smartlists}
        # Lookup for display names and reverse lookup by name
        name_by_id = {sl["playlist_id"]: sl["name"] for sl in smartlists}
        # Reverse lookup by name — but a display name can be shared by more than
        # one playlist. Only remap-by-name when the name is unambiguous, else a
        # collision would silently point the row at the wrong playlist.
        name_counts = {}
        for sl in smartlists:
            name_counts[sl["name"]] = name_counts.get(sl["name"], 0) + 1
        id_by_name = {sl["name"]: sl["playlist_id"] for sl in smartlists if name_counts[sl["name"]] == 1}
        # Sort info lookup by playlist_id
        sort_by_id = {sl["playlist_id"]: (sl.get("sort_by", "releasedate"), sl.get("sort_order", "Descending")) for sl in smartlists}
        youtube_ids = {sl["playlist_id"] for sl in smartlists if sl.get("is_youtube")}

        # Names that exist on disk but map to more than one playlist — the row
        # can't be remapped safely, but it must not be thrown away either.
        ambiguous_names = {n for n, c in name_counts.items() if c > 1}

        # Start with existing rows (in their saved order)
        now_iso = datetime.utcnow().isoformat()
        rows = []
        aged_out = []  # (row, name, since, reason) unresolvable past the grace period
        dropped = []   # rows of a playlist the user just deleted
        for r in existing_rows:
            if r.get("type") == "builtin":
                # Always keep built-in sections
                rows.append(r)
            elif r.get("playlist_id") in current_ids:
                # Keep playlist rows that still exist on disk, ensure type field
                r["type"] = "playlist"
                r["display_name"] = name_by_id.get(r["playlist_id"], r["display_name"])
                r.pop("unresolved_since", None)
                rows.append(r)
            elif r.get("display_name") and r["display_name"] in id_by_name:
                # Playlist was recreated with a new ID — remap the reference
                # (only when the name is unambiguous; see name_counts above)
                new_id = id_by_name[r["display_name"]]
                logger.info(f"Home config: remapping '{r['display_name']}' from {r.get('playlist_id')} to {new_id}")
                r["playlist_id"] = new_id
                r["type"] = "playlist"
                r.pop("unresolved_since", None)
                rows.append(r)
            elif r.get("playlist_id") in dropped_ids:
                logger.info(f"Home config: dropping row '{r.get('display_name')}' — its playlist was deleted")
                dropped.append(r)
            else:
                # Unresolvable this run. Home rows are hand-configured and are
                # never re-added automatically, so dropping one on a transient
                # failure (a playlist momentarily between IDs, a failed
                # create, a duplicate making the name ambiguous) loses user
                # configuration permanently. Keep the row with its stale id and
                # a first-unresolved timestamp; it renders empty until the
                # playlist is back, and is only dropped once it has been
                # unresolvable for UNRESOLVED_ROW_GRACE_DAYS.
                name = r.get("display_name") or "(unnamed)"
                if name in ambiguous_names:
                    reason = f"stale playlist_id and '{name}' matches {name_counts[name]} playlists"
                else:
                    reason = f"no SmartList named '{name}' has a Jellyfin playlist id right now"
                since = r.get("unresolved_since") or now_iso
                if _unresolved_for_days(since) >= UNRESOLVED_ROW_GRACE_DAYS:
                    # Decided after the safety check below
                    aged_out.append((r, name, since, reason))
                    rows.append(r)
                    continue
                r["unresolved_since"] = since
                r.setdefault("type", "playlist")
                logger.warning(
                    f"Home config: keeping unresolvable row '{name}' ({reason}) — "
                    f"it will be dropped if it stays unresolvable for "
                    f"{UNRESOLVED_ROW_GRACE_DAYS} days"
                )
                rows.append(r)

        # Safety check: if we'd drop more than half the playlist rows, something
        # is wrong. Compare like with like — built-in rows are never dropped, so
        # counting them in made this guard far weaker than it reads.
        #
        # When it fires, keep the aged rows but still write every other change
        # (remaps, sort info, hero). Returning the old config here froze the file
        # permanently: aged rows only get older, so the condition held on every run.
        aged_ids = {id(r) for r, *_ in aged_out}
        # A dropped row is a delete the user asked for, not a loss to guard.
        dropped_rows = {id(r) for r in dropped}
        existing_playlist_rows = [r for r in existing_rows
                                  if r.get("type") != "builtin" and id(r) not in dropped_rows]
        kept_playlist_rows = [r for r in rows if r.get("type") != "builtin" and id(r) not in aged_ids]
        if aged_out and existing_playlist_rows and len(kept_playlist_rows) < len(existing_playlist_rows) / 2:
            logger.warning(
                f"Home config safety: would drop from {len(existing_playlist_rows)} to "
                f"{len(kept_playlist_rows)} playlist rows — keeping the unresolvable rows "
                f"{[n for _, n, _, _ in aged_out]} to prevent data loss "
                f"(remove them from the Home Screen page if intended)"
            )
        else:
            for r, name, since, reason in aged_out:
                logger.warning(f"Home config: dropping row '{name}' — unresolvable since {since} ({reason})")
            rows = [r for r in rows if id(r) not in aged_ids]

        # No auto-bootstrap: users add rows manually via the Home Screen page.

        # Renumber, set max_items, and enrich playlist rows with sort info
        for i, r in enumerate(rows, start=1):
            r["order"] = i
            if r.get("type", "playlist") == "playlist":
                r.setdefault("max_items", home_row_limit)
                pid = r.get("playlist_id", "")
                if pid in sort_by_id:
                    r["sort_by"], r["sort_order"] = sort_by_id[pid]
                # setdefault, so a row the user has explicitly shaped keeps its
                # choice — this only picks the starting point.
                r.setdefault("shape", "wide" if pid in youtube_ids else "poster")

        # Hero: preserve existing pick, remap if playlist was recreated, disable if gone
        if existing_hero and existing_hero.get("playlist_id") in current_ids:
            hero = existing_hero
            # A playlist renamed in place (a renamed user's Downloads, #454)
            hero["display_name"] = name_by_id.get(hero["playlist_id"], hero.get("display_name", ""))
        elif existing_hero and existing_hero.get("display_name") and existing_hero["display_name"] in id_by_name:
            # Hero playlist was recreated with a new ID — remap (unambiguous name only)
            new_id = id_by_name[existing_hero["display_name"]]
            logger.info(f"Home config: remapping hero '{existing_hero['display_name']}' from {existing_hero.get('playlist_id')} to {new_id}")
            existing_hero["playlist_id"] = new_id
            hero = existing_hero
        else:
            hero = {"enabled": False, "playlist_id": "", "display_name": "", "sort_by": "random", "sort_order": "Descending", "require_logo": True, "require_trailer": False, "trailer_audio": False, "item_count": 10}

        # Toolbar: preserve existing config or use defaults
        existing_toolbar = existing_config.get("toolbar") if existing_config else None
        if not existing_toolbar:
            existing_toolbar = [
                {"id": "search", "enabled": True},
                {"id": "discover", "enabled": True},
                {"id": "activity", "enabled": True},
                {"id": "favorites", "enabled": True},
                {"id": "libraries", "enabled": True},
                {"id": "shuffle", "enabled": False},
                {"id": "genres", "enabled": False},
            ]

        config = {
            "hero": hero,
            "rows": rows,
            "toolbar": existing_toolbar,
        }
        # Preserve auxiliary keys across regenerations (this dict is rebuilt from
        # scratch on every sync — anything not carried over here gets wiped)
        if existing_config:
            if existing_config.get("jellyfin_sections_snapshot"):
                config["jellyfin_sections_snapshot"] = existing_config["jellyfin_sections_snapshot"]
            if "merge_continue_watching" in existing_config:
                config["merge_continue_watching"] = existing_config["merge_continue_watching"]
            if existing_config.get("card_previews"):
                config["card_previews"] = existing_config["card_previews"]
            if existing_config.get("follows_default") is True:
                config["follows_default"] = True

        # Only Tentacle's own rows besides playlists (services/home_rows.py)
        from services.home_rows import normalize_rows
        normalize_rows(config)

        # Detect whether the generated config actually differs from what's on disk,
        # so we only bump the live-update version (and notify clients) on real
        # changes. Nightly syncs that produce an identical config won't spam clients,
        # but a config that genuinely changed (e.g. remapped playlist IDs) will.
        config_changed = existing_config != config

        try:
            path = _user_home_config_path(db, user_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            if config_changed:
                _backup_home_config(path)
            _atomic_write_json(path, config)
            logger.info(f"Wrote home config with {len(rows)} rows to {path}")
        except Exception as e:
            logger.error(f"Failed to write home config: {e}")
            return {}

        # M22: bump the playlist version when the home config changed so web
        # clients (which poll /api/smartlists/version) pick up the update.
        if config_changed:
            bump_playlist_version()

    take_over_jellyfin_home(db, user_id, config)
    return config



def take_over_jellyfin_home(db: Session, user_id: int, config: dict) -> None:
    """While a user has Tentacle home rows, Jellyfin's own home sections are
    off for them (rows would show twice); the first time, what they had is
    kept as `jellyfin_sections_snapshot`. An emptied Tentacle home gives
    Jellyfin's sections back from it."""
    if config.get("rows"):
        try:
            from services.jellyfin import JellyfinService
            jellyfin_url = get_setting(db, "jellyfin_url", "")
            jellyfin_key = get_setting(db, "jellyfin_api_key", "")
            jf_user_id = _get_jellyfin_user_id(db, user_id)
            if jellyfin_url and jellyfin_key and jf_user_id:
                jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)
                snapshot = jf.disable_home_sections()
                # First takeover: persist what the user had configured in Jellyfin
                # (only meaningful snapshots — never overwrite an existing one)
                if snapshot and any(v not in ("none", "") for v in snapshot.values()) \
                        and not config.get("jellyfin_sections_snapshot"):
                    with home_config_lock:
                        config["jellyfin_sections_snapshot"] = snapshot
                        path = _user_home_config_path(db, user_id)
                        _atomic_write_json(path, config)
                        logger.info(f"Saved Jellyfin home sections snapshot for user {user_id}")
        except Exception as e:
            logger.debug(f"Could not disable Jellyfin home sections: {e}")
    else:
        # Tentacle home was emptied — give the user their native Jellyfin home
        # back from the snapshot (no-op if they've since customized it by hand)
        snapshot = config.get("jellyfin_sections_snapshot")
        if snapshot:
            try:
                from services.jellyfin import JellyfinService
                jellyfin_url = get_setting(db, "jellyfin_url", "")
                jellyfin_key = get_setting(db, "jellyfin_api_key", "")
                jf_user_id = _get_jellyfin_user_id(db, user_id)
                if jellyfin_url and jellyfin_key and jf_user_id:
                    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)
                    jf.restore_home_sections(snapshot)
            except Exception as e:
                logger.debug(f"Could not restore Jellyfin home sections: {e}")


def _home_config_exists(db: Session, user_id: int) -> bool:
    """Whether the user has a home config file at all, readable or not — with
    the same legacy-global-file fallback for the admin as get_home_config()."""
    path = _user_home_config_path(db, user_id)
    if path.exists():
        return True
    user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
    if user and user.is_admin:
        return Path(get_setting(db, "home_config_path", "/data/tentacle-home.json")).exists()
    return False


def get_home_config(db: Session, user_id: int = None) -> dict:
    """Read and return the current per-user home config contents."""
    path = _user_home_config_path(db, user_id)
    if not path.exists():
        # Fall back to legacy global file only for admin (migration from pre-multi-user)
        if user_id is not None:
            user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
            if user and user.is_admin:
                legacy = Path(get_setting(db, "home_config_path", "/data/tentacle-home.json"))
                if legacy.exists():
                    try:
                        return json.loads(legacy.read_text(encoding="utf-8"))
                    except Exception:
                        pass
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error(f"Failed to read home config from {path}: {e}")
        return {}



def _notify_jellyfin_plugin(db: Session, user: TentacleUser = None) -> dict:
    """POST to the Tentacle Jellyfin plugin refresh endpoint. Returns result dict.

    Bumps the home version first (call it after the config is written). With
    `user` (a save of that user's home or toolbar only) the plugin clears just
    the home caches and pushes to that user; without, everything as before.
    An older plugin ignores the query and does the full refresh."""
    if user is not None:
        params = {"userId": user.jellyfin_user_id.replace("-", ""),
                  "homeVersion": bump_home_version(user.id)}
    else:
        params = {"homeVersion": bump_home_version()}
    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if not jellyfin_url or not jellyfin_key:
        return {"notified": False, "error": "Jellyfin not configured"}
    try:
        r = requests.post(
            f"{jellyfin_url.rstrip('/')}/Tentacle/Refresh",
            headers=jf_headers(jellyfin_key),
            params=params,
            timeout=5,
        )
        if r.ok:
            logger.info("Notified Tentacle Jellyfin plugin to refresh")
            return {"notified": True}
        elif r.status_code == 404:
            err = "Tentacle plugin not installed in Jellyfin"
        elif r.status_code == 401:
            err = "Jellyfin API key is invalid"
        elif r.status_code == 403:
            # /Tentacle/Refresh requires an administrator. A user access token or a
            # non-admin key passes ordinary API calls (so the Settings badge looked
            # green) but is rejected here, and Android TV never hears about changes.
            err = ("Jellyfin API key is not an administrator — use an API key from "
                   "Jellyfin Dashboard → API Keys")
        else:
            err = f"Jellyfin returned {r.status_code}"
    except requests.ConnectionError:
        err = f"Cannot reach Jellyfin at {jellyfin_url}"
    except requests.Timeout:
        err = "Jellyfin connection timed out"
    except Exception:
        err = "Jellyfin plugin not reachable"
    # This is the only signal Android TV gets (web polls the version counter
    # instead), so a failure here must never be silent.
    logger.warning(f"Jellyfin plugin NOT notified — {err}. Android TV clients will not live-update.")
    return {"notified": False, "error": err}


# ── Playlist Population (replaces C# SmartLists plugin) ─────────────────

def _build_query_params(config: dict) -> dict:
    """Translate SmartList config expressions into Jellyfin query_items() kwargs."""
    params = {
        "include_types": config.get("MediaTypes", ["Movie"]),
        "tags": [],
        "genres": [],
        "years": [],
        "min_rating": None,
        "max_rating": None,
        "sort_by": None,
        "sort_order": "Ascending",
        "limit": None,
        "min_premiere_date": None,
        "max_premiere_date": None,
    }

    # Parse expression sets (mirrors C# ApplyExpression logic)
    for expr_set in config.get("ExpressionSets", []):
        for expr in expr_set.get("Expressions", []):
            member = (expr.get("MemberName") or "").lower()
            operator = (expr.get("Operator") or "").lower()
            value = expr.get("TargetValue", "")

            if member == "tags" and operator == "contains" and value:
                params["tags"].append(value)
            elif member == "genres" and operator == "contains" and value:
                for g in [v.strip() for v in value.split(",") if v.strip()]:
                    params["genres"].append(g)
            elif member in ("productionyear", "year"):
                try:
                    year = int(value)
                    if operator == "equals":
                        params["years"].append(year)
                    elif operator == "greaterthan":
                        params["min_premiere_date"] = f"{year + 1}-01-01T00:00:00Z"
                    elif operator == "lessthan":
                        params["max_premiere_date"] = f"{year - 1}-12-31T23:59:59Z"
                except ValueError:
                    pass
            elif member in ("communityrating", "rating"):
                try:
                    rating = float(value)
                    if operator == "greaterthan":
                        params["min_rating"] = rating
                    elif operator == "lessthan":
                        params["max_rating"] = rating
                except ValueError:
                    pass

    # Sorting
    order = config.get("Order") or {}
    sort_options = order.get("SortOptions") or []
    if sort_options:
        first = sort_options[0]
        sort_by_map = {
            "releasedate": "PremiereDate",
            "name": "SortName",
            "datecreated": "DateCreated",
            "communityrating": "CommunityRating",
            "random": "Random",
        }
        raw = (first.get("SortBy") or "").lower()
        params["sort_by"] = sort_by_map.get(raw, first.get("SortBy", "SortName"))
        params["sort_order"] = first.get("SortOrder", "Ascending")

    # Limit
    max_items = config.get("MaxItems")
    if max_items and max_items > 0:
        params["limit"] = max_items

    # Clean up empty lists
    if not params["tags"]:
        params["tags"] = None
    if not params["genres"]:
        params["genres"] = None
    if not params["years"]:
        params["years"] = None

    return params


def refresh_smartlist_playlists(db: Session, user_id: int = None, only_names: list = None,
                                reorder_names: list = None) -> dict:
    """Read per-user SmartList configs from disk, query Jellyfin for matching items,
    and create/update playlists. This replaces the C# SmartLists plugin entirely.

    If user_id is None, refreshes for all users.
    If only_names is provided, only processes playlists with matching names.
    reorder_names: playlists whose stored order must be rewritten from this
    query even if their sort normally lets the stored order stand (a playlist
    just switched to Random gets its one shuffle).
    Returns {processed, created, updated, changed, errors}.
    """
    with _playlist_refresh_lock:
        result = _refresh_smartlist_playlists_inner(db, user_id, only_names=only_names,
                                                    reorder_names=reorder_names)
        if "error" not in result:
            pruned = _prune_dead_entries_locked(db, user_id=user_id, only_names=only_names)
            if pruned:
                result["dead_removed"] = pruned
                result["changed"] = result.get("changed", 0) + 1
        # "updated" counts every playlist visited; only a real change (or a new
        # playlist) should make clients live-reload their home rows.
        if result.get("changed", 0) > 0 or result.get("created", 0) > 0:
            bump_playlist_version()
        return result


def prune_dead_entries(db: Session, user_id: int = None, only_names: list = None) -> int:
    """Remove playlist entries whose item Jellyfin no longer has. See the plugin's
    PruneDead: YouTube retention and Radarr file replacements leave entries that
    Jellyfin hides from every read, so a refresh can never see them to remove
    them. Covers the managed playlists of one user (or all). Returns how many
    entries were removed; 0 when there were none or the plugin can't do it.

    Skipped while Jellyfin scans the library or refreshes the guide: the prune
    resolves every entry through Jellyfin's database, competes with them, and
    holds the playlist lock meanwhile (every slow run coincided with one, #181).
    This is the hourly sweep; the next hour catches up."""
    from services.jellyfin import JellyfinService

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if jellyfin_url and jellyfin_key:
        busy = JellyfinService(jellyfin_url, jellyfin_key).running_library_tasks()
        if busy:
            logger.info(f"[SmartLists] Dead-entry prune skipped this hour: Jellyfin is running {', '.join(busy)}")
            return 0
    with _playlist_refresh_lock:
        return _prune_dead_entries_locked(db, user_id=user_id, only_names=only_names)


def _prune_dead_entries_locked(db: Session, user_id: int = None, only_names: list = None) -> int:
    from services.jellyfin import JellyfinService

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if not jellyfin_url or not jellyfin_key:
        return 0
    user_ids = [user_id] if user_id is not None else [u.id for u in db.query(TentacleUser).all()]
    ids = []
    for uid in user_ids:
        for p in _get_smartlists_with_playlist_ids(db, user_id=uid):
            if only_names and p["name"] not in only_names:
                continue
            ids.append(p["playlist_id"])
    if not ids:
        return 0
    try:
        result = JellyfinService(jellyfin_url, jellyfin_key).prune_dead_playlist_entries(ids)
    except Exception as e:
        logger.warning(f"[SmartLists] Could not prune dead playlist entries: {e}")
        return 0
    if not result:
        return 0
    if result.get("refused"):
        logger.warning(f"[SmartLists] Jellyfin refused to prune {result.get('dead')} dead playlist entries — "
                       f"too many at once, which looks like media storage being offline")
    for skipped in result.get("skipped") or []:
        logger.warning(f"[SmartLists] Playlist '{skipped.get('name')}': none of its {skipped.get('total')} "
                       f"entries resolve in Jellyfin — left alone (storage offline?)")
    removed = int(result.get("removed") or 0)
    if removed:
        logger.info(f"[SmartLists] Removed {removed} dead entr{'y' if removed == 1 else 'ies'} "
                    f"(deleted or replaced files) from {result.get('prunedPlaylists')} playlist(s)")
    return removed


def _refresh_smartlist_playlists_inner(db: Session, user_id: int = None, only_names: list = None,
                                       reorder_names: list = None) -> dict:
    if user_id is None:
        users = db.query(TentacleUser).all()
        if not users:
            return {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0}
        combined = {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0}
        for u in users:
            try:  # one user's failure must not stop the others
                result = _refresh_smartlist_playlists_inner(db, user_id=u.id, only_names=only_names,
                                                            reorder_names=reorder_names)
            except Exception as e:
                _rollback_quietly(db)
                logger.warning(f"[SmartLists] Playlist refresh failed for user {u.id}: {e}", exc_info=True)
                combined["errors"] += 1
                continue
            for key in ("processed", "created", "updated", "changed", "errors"):
                combined[key] += result.get(key, 0)
        return combined

    from services.jellyfin import JellyfinService

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    jf_user_id = _get_jellyfin_user_id(db, user_id)

    if not jellyfin_url or not jellyfin_key:
        return {"error": "Jellyfin not configured", "processed": 0}

    # Use the target user's Jellyfin ID so playlist operations are scoped to them
    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)

    if not jf.test_connection():
        return {"error": "Jellyfin connection failed", "processed": 0}

    try:
        smartlists_path = _user_smartlists_path(db, user_id)
    except ValueError:
        return {"error": "User not found", "processed": 0}

    existing = _scan_existing(smartlists_path)
    if not existing:
        return {"error": "No SmartList configs found on disk", "processed": 0}

    stats = {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0, "item_counts": {}}

    for name, (folder, config) in existing.items():
        if not config.get("Enabled", True) or config.get("Type") != "Playlist":
            continue
        if only_names and name not in only_names:
            continue

        try:
            _process_single_playlist(jf, folder, config, jf_user_id, stats, db=db,
                                     reorder=bool(reorder_names) and name in reorder_names)
        except Exception as e:
            logger.error(f"[SmartLists] Failed to process '{name}': {e}")
            stats["errors"] += 1

    # "updated" counts playlists visited; only "changed" ones were written to.
    # Reporting the former as "updated" read as work done on a pass that wrote
    # nothing (#107).
    logger.info(
        f"[SmartLists] Playlist refresh (user {user_id}): {stats['processed']} processed, "
        f"{stats['created']} created, {stats.get('changed', 0)} changed, "
        f"{stats['updated'] - stats.get('changed', 0)} unchanged, {stats['errors']} errors"
    )
    return stats


def _is_native_playlist_config(config: dict) -> bool:
    """True if a playlist queries Jellyfin's OWN metadata only (genre/rating/year),
    i.e. has expressions but none tag-based. Native queries are stable: unlike
    tag-based ones they can't transiently 'lose' matches to a tag-indexing race, so
    they are safe to re-query on a short interval."""
    expr_sets = config.get("ExpressionSets") or []
    exprs = [e for es in expr_sets for e in (es.get("Expressions") or [])]
    if not exprs:
        return False
    return all((e.get("MemberName") or "").lower() != "tags" for e in exprs)


def refresh_native_playlists(db: Session, user_id: int = None) -> dict:
    """Re-query only native (genre/rating/year) playlists so they pick up items whose
    Jellyfin metadata arrived after the last full refresh (VOD .strm NFO scans, late
    TMDB fetches) — instead of waiting for the 3am sync. Reuses the incremental,
    add-before-remove _process_single_playlist path (no-op when unchanged, never
    clears on a transient failure). Tag-based playlists are intentionally excluded:
    they stay on the webhook + nightly path to avoid the tag-indexing race.
    Returns combined {processed, created, updated, changed, errors}."""
    combined = {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0}
    users = ([db.query(TentacleUser).filter(TentacleUser.id == user_id).first()]
             if user_id else db.query(TentacleUser).all())
    for u in users:
        if not u:
            continue
        try:
            smartlists_path = _user_smartlists_path(db, u.id)
        except ValueError:
            continue
        native_names = [
            name for name, (folder, config) in _scan_existing(smartlists_path).items()
            if config.get("Enabled", True) and config.get("Type") == "Playlist"
            and _is_native_playlist_config(config)
        ]
        if not native_names:
            continue
        result = refresh_smartlist_playlists(db, user_id=u.id, only_names=native_names)
        for key in ("processed", "created", "updated", "changed", "errors"):
            combined[key] += result.get(key, 0)
    return combined


def _resort_by_db_date(items: list, config: dict, db: Session = None) -> list:
    """Re-sort Jellyfin items by Tentacle's date_added when sort is DateCreated.

    Jellyfin's DateCreated is unreliable for bulk-imported content (all items get
    the same timestamp from the library scan). Tentacle's DB tracks actual download
    time, so we use that instead.
    """
    if not db or not items:
        return items

    order = config.get("Order") or {}
    sort_options = order.get("SortOptions") or []
    if not sort_options:
        return items
    sort_by = (sort_options[0].get("SortBy") or "").lower()
    sort_order = sort_options[0].get("SortOrder", "Descending")
    if sort_by != "datecreated":
        return items

    # The "recently added" time for a downloaded copy is when the FILE was
    # imported (downloaded_at), not when Tentacle's DB row was created
    # (date_added). date_added is unreliable for this: a bulk re-add of a list,
    # or a rescan, stamps it recently on a title that was downloaded months ago
    # — which floated a pile of old acclaimed downloads above a fresh one. So
    # prefer downloaded_at whenever it is set; VOD has none, and falls back to
    # date_added, which for VOD is its .strm creation (its real arrival). Not
    # max(): a recent date_added must never override an old real download date.
    # In the Downloaded playlists a provider row without one is a file
    # Radarr/Sonarr doesn't list (#1042): date_added is its stream's arrival,
    # so a film copied in years ago went to the front when the provider listed
    # it. No date: it sorts last.
    from services.radarr import DOWNLOADED_MOVIES_TAG
    from services.sonarr import DOWNLOADED_TV_TAG
    downloads = bool({DOWNLOADED_MOVIES_TAG, DOWNLOADED_TV_TAG} & set(_build_query_params(config).get("tags") or []))

    def _effective(date_added, downloaded_at, source):
        return downloaded_at or (None if downloads and (source or "").startswith("provider") else date_added)

    media_types = config.get("MediaTypes", [])
    date_map = {}  # jellyfin_item_id -> effective date
    tmdb_date_map = {}  # tmdb_id_str -> effective date
    models = []
    if "Movie" in media_types:
        models.append(Movie)
    if "Series" in media_types:
        models.append(Series)
    for model in models:
        for row in db.query(model.jellyfin_item_id, model.tmdb_id, model.date_added,
                            model.downloaded_at, model.source).all():
            d = _effective(row.date_added, row.downloaded_at, row.source)
            if not d:
                continue
            if row.jellyfin_item_id:
                date_map[row.jellyfin_item_id] = d
            if row.tmdb_id:
                tmdb_date_map[str(row.tmdb_id)] = d

    if not date_map and not tmdb_date_map:
        return items

    fallback = datetime.min

    def get_date(item):
        # Try direct jellyfin_item_id match first
        d = date_map.get(item.get("Id"))
        if d:
            return d
        # Fallback to TMDB ID match
        tmdb_id = (item.get("ProviderIds") or {}).get("Tmdb", "")
        return tmdb_date_map.get(tmdb_id, fallback)

    reverse = sort_order == "Descending"
    items.sort(key=get_date, reverse=reverse)
    return items


def _playlist_order_matters(config: dict) -> bool:
    """True when clients display this playlist in its STORED order.

    The plugin re-sorts 'releasedate', 'communityrating' and 'name' rows at read
    time (tentacle-plugin/Api/HomeScreenController.cs), so for those only the
    set of items matters. 'datecreated' rows use the stored order, which the
    backend sets from Tentacle's date_added. 'random' rows also use the stored
    order, but that order is meant to be a shuffle fixed at populate time:
    comparing a fresh SortBy=Random query against it would clear and re-add
    the playlist on every refresh.
    """
    sort_options = (config.get("Order") or {}).get("SortOptions") or []
    if not sort_options:
        return False
    return (sort_options[0].get("SortBy") or "").lower() == "datecreated"


# Looks at a cleared playlist before it counts as empty (_clear_playlist)
CLEAR_WAIT_SECONDS = 1.5
CLEAR_MAX_LOOKS = 12


def _clear_playlist(jf, playlist_id: str, name: str, entry_ids: list) -> bool:
    """Remove every entry, and see that they stay away. True = it is empty.

    Every removal makes Jellyfin queue a refresh of the playlist, which reads
    playlist.xml and puts what it finds there IN FRONT of the entries the
    playlist has by then (PlaylistMetadataService.MergeData). When a list takes
    several removals, a refresh that read the file before the last ones can
    finish after them and bring those entries back: they stayed at the top,
    ahead of the newest title, and the re-add skipped them as already there.
    So look until it is empty twice in a row."""
    from services.jellyfin import REMOVE_CHUNK_SIZE
    ok = jf.remove_from_playlist(playlist_id, entry_ids)
    if len(entry_ids) <= REMOVE_CHUNK_SIZE:
        return ok
    empty = 0
    for _ in range(CLEAR_MAX_LOOKS):
        time.sleep(CLEAR_WAIT_SECONDS)
        left = jf.get_playlist_items(playlist_id)
        if left is None:            # no answer says nothing about the list
            empty = 0
            continue
        if not left:
            empty += 1
            if empty == 2:
                return True
            continue
        empty = 0
        logger.info(f"[SmartLists] '{name}': {len(left)} entries came back after the clear, removing them again")
        jf.remove_from_playlist(playlist_id, [e.get("PlaylistItemId", e["Id"]) for e in left])
    return False


def _update_episode_playlist(jf, playlist_id: str, name: str, item_ids: list,
                             current_entries: list, stats: dict,
                             order_matters: bool = True, series_ids: set = None) -> None:
    """Update a playlist whose stored entries are episodes of the desired series.

    Both sides of the diff are mapped into series space first: current episode
    entries are grouped back to their SeriesId, and removals are then translated
    back into the episode entries that belong to the series being dropped.

    The previous code compared episode ids against series ids directly. Those
    sets never intersect, so `to_add` was every series and `to_remove` was every
    episode currently present — including the episodes Jellyfin had just
    recreated from the adds — and the playlist drained to a handful of entries.

    Desired series that currently have no episodes in Jellyfin are left out of
    the diff: adding one expands to nothing, so it can never become "present"
    and would otherwise force an add (or, mid-list, a full rebuild) on every
    refresh.
    """
    # Group entries by the series they belong to, preserving playlist order.
    entries_by_series = {}
    current_series_ordered = []
    for e in current_entries:
        sid = e.get("SeriesId") if e.get("Type") == "Episode" else e.get("Id")
        if not sid:
            continue
        if sid not in entries_by_series:
            entries_by_series[sid] = []
            current_series_ordered.append(sid)
        entries_by_series[sid].append(e.get("PlaylistItemId", e["Id"]))

    desired = list(dict.fromkeys(item_ids))  # de-dupe, keep order
    current_set = set(current_series_ordered)

    # Drop missing desired series that expand to zero episodes. Only series not
    # already present are probed, and an unknown count (None) keeps the series,
    # so a failed probe changes nothing.
    counter = getattr(jf, "count_series_episodes", None)
    if counter is not None:
        empty = set()
        for sid in desired:
            if sid in current_set or (series_ids is not None and sid not in series_ids):
                continue
            if counter(sid) == 0:
                empty.add(sid)
        if empty:
            logger.info(f"[SmartLists] '{name}': {len(empty)} desired series have no episodes yet — skipped")
            desired = [s for s in desired if s not in empty]

    # A desired series can be the second Jellyfin item of a show (a leftover
    # folder with the same provider id): adding it expands to the OTHER item's
    # episodes, whose SeriesId never matches, so it was added again on every
    # refresh and the playlist never settled. Count such an id as the series
    # its episodes carry. Only series not already present are probed, and an
    # unknown answer (None) changes nothing.
    resolver = getattr(jf, "episode_series_id", None)
    if resolver is not None:
        mapped = {}
        for sid in desired:
            if sid in current_set or (series_ids is not None and sid not in series_ids):
                continue
            real = resolver(sid)
            if real and real != sid:
                mapped[sid] = real
        if mapped:
            logger.info(f"[SmartLists] '{name}': {len(mapped)} desired series are another item's episodes — counted as that series")
            desired = list(dict.fromkeys(mapped.get(s, s) for s in desired))
    desired_set = set(desired)

    def _done(message: str, changed: bool = False):
        logger.info(f"[SmartLists] '{name}': {message}")
        stats["updated"] += 1
        # "updated" counts playlists visited; "changed" counts the ones whose
        # contents actually moved. The periodic refresh notifies clients off
        # the latter — keying off "updated" pushed a notification every run
        # even when nothing had changed.
        if changed:
            stats["changed"] = stats.get("changed", 0) + 1
        stats["processed"] += 1
        stats["item_counts"][name] = len(item_ids)

    if current_series_ordered == desired or (not order_matters and current_set == desired_set):
        _done(f"no changes needed ({len(desired)} series → {len(current_entries)} episodes)")
        return

    to_add = [s for s in desired if s not in current_set]
    to_remove = [s for s in current_series_ordered if s not in desired_set]

    # Jellyfin playlists only support append, so when the stored order matters
    # an incremental update is only safe when the series that stay keep their
    # relative order and every new series belongs at the end.
    kept_current = [s for s in current_series_ordered if s in desired_set]
    kept_desired = [s for s in desired if s in current_set]
    order_preserved = kept_current == kept_desired
    if to_add:
        add_set = set(to_add)
        last_kept_pos = max((i for i, sid in enumerate(desired) if sid in current_set), default=-1)
        first_add_pos = min((i for i, sid in enumerate(desired) if sid in add_set), default=len(desired))
        adds_at_end = first_add_pos > last_kept_pos
    else:
        adds_at_end = True

    if not order_matters or (order_preserved and adds_at_end):
        if to_add and not jf.add_to_playlist(playlist_id, to_add):
            logger.error(f"[SmartLists] '{name}': add failed — leaving playlist unchanged")
            stats["errors"] = stats.get("errors", 0) + 1
            return
        if to_remove:
            remove_entry_ids = [eid for sid in to_remove for eid in entries_by_series.get(sid, [])]
            if remove_entry_ids and not jf.remove_from_playlist(playlist_id, remove_entry_ids):
                logger.error(f"[SmartLists] '{name}': some removals failed — will retry next refresh")
                stats["errors"] = stats.get("errors", 0) + 1
        _done(
            f"incremental series update +{len(to_add)} -{len(to_remove)} ({len(desired)} series)",
            changed=True,
        )
        return

    # Order changed — clear and re-add the series in the desired order.
    all_entry_ids = [e.get("PlaylistItemId", e["Id"]) for e in current_entries]
    if all_entry_ids and not _clear_playlist(jf, playlist_id, name, all_entry_ids):
        # remove_from_playlist() carries on past a failed chunk, so most entries
        # are already gone by now. Re-add rather than leave the row near-empty
        # until the next full refresh.
        logger.error(f"[SmartLists] '{name}': rebuild clear partly failed — re-adding anyway")
        stats["errors"] = stats.get("errors", 0) + 1
    if desired and not jf.add_to_playlist(playlist_id, desired):
        logger.error(f"[SmartLists] '{name}': rebuild re-add failed after clear — will repopulate next sync")
        stats["errors"] = stats.get("errors", 0) + 1
        return
    _done(f"full series rebuild — cleared + re-added {len(desired)} series in order", changed=True)


# How long a request-path caller (a toggle, a custom-playlist save) waits for
# the refresh lock before giving up. A full resync or the nightly refresh holds
# it for minutes; a request thread blocked that long times out at the reverse
# proxy while the UI shows the optimistic state, so answer "busy" instead.
FAST_PATH_LOCK_TIMEOUT = 20.0


class PlaylistsBusy(RuntimeError):
    """A playlist refresh is running; the fast path could not get the lock."""


def _process_single_playlist(jf, folder: Path, config: dict, user_id: str, stats: dict, db: Session = None,
                             reorder: bool = False):
    """Process a single SmartList config: query items, create/update playlist.

    Holds _playlist_refresh_lock so the toggle / sync-one fast paths can't
    interleave with a running refresh of the same playlist. Waits at most
    FAST_PATH_LOCK_TIMEOUT for it and raises PlaylistsBusy otherwise."""
    if not _playlist_refresh_lock.acquire(timeout=FAST_PATH_LOCK_TIMEOUT):
        raise PlaylistsBusy("Playlists are being refreshed right now — try again in a moment")
    try:
        return _process_single_playlist_locked(jf, folder, config, user_id, stats, db=db, reorder=reorder)
    finally:
        _playlist_refresh_lock.release()


def _nothing_matches(jf, query: dict) -> bool:
    return jf.nothing_matches(**{k: v for k, v in query.items() if k not in ("sort_by", "sort_order", "limit")})


def _process_single_playlist_locked(jf, folder: Path, config: dict, user_id: str, stats: dict, db: Session = None,
                                    reorder: bool = False):
    name = config.get("Name", "Unknown")

    # Query Jellyfin for matching items, as the playlist's owner: without a
    # user Jellyfin filters on stale metadata (see JellyfinService.query_items).
    query = _build_query_params(config)
    query["user_id"] = user_id

    # Jellyfin Genres filter is OR — if we need AND post-filtering, remove the
    # query limit so we get ALL matching items before filtering. Apply MaxItems after.
    required_genres = query.get("genres") or []
    genre_logic = config.get("GenreLogic", "and")
    needs_genre_filter = len(required_genres) > 1 and genre_logic != "or"
    saved_limit = query.get("limit")
    if needs_genre_filter:
        query["limit"] = None

    # A query FAILURE (timeout / connection reset / HTTP error) must never be
    # treated as a genuine empty result — otherwise we'd clear the playlist.
    try:
        items = jf.query_items(**query)
    except Exception as e:
        logger.warning(f"[SmartLists] '{name}': query failed ({e}) — leaving playlist unchanged")
        stats["errors"] = stats.get("errors", 0) + 1
        return

    found = bool(items)   # Jellyfin answered; the filters below may still leave nothing

    # YouTube videos (services/youtube) are ordinary Movie items. A native rule
    # (genre/rating/year) only matches them by accident — "Year > 2020" matches
    # every recent upload — so leave them out. A tag rule selects them on
    # purpose and keeps them.
    if _is_native_playlist_config(config):
        from services.jellyfin import is_youtube_video

        filtered = [i for i in items if not is_youtube_video(i)]
        if len(filtered) < len(items) and query.get("limit"):
            # The Jellyfin-side limit counted the videos too; fetch the full
            # match so real items fill those slots, then re-cap.
            query["limit"] = None
            try:
                filtered = [i for i in jf.query_items(**query) if not is_youtube_video(i)]
            except Exception as e:
                logger.warning(f"[SmartLists] '{name}': query failed ({e}) — leaving playlist unchanged")
                stats["errors"] = stats.get("errors", 0) + 1
                return
            filtered = filtered[:saved_limit]
        items = filtered

    if needs_genre_filter:
        required_lower = [g.lower() for g in required_genres]
        items = [
            item for item in items
            if all(
                any(ig.lower() == rg for ig in (item.get("Genres") or []))
                for rg in required_lower
            )
        ]
        # Re-apply MaxItems limit after post-filter
        if saved_limit and saved_limit > 0:
            items = items[:saved_limit]

    items = _resort_by_db_date(items, config, db)

    # Deduplicate items — Jellyfin can return the same content twice if it exists
    # in multiple libraries (e.g. "TV Shows" + "4K TV"). Keep first occurrence only,
    # a real file before a stream: "Downloaded Movies" showed the provider's copy
    # of a film that is also downloaded, and playing it used the stream.
    # Keyed on the type too: TMDB numbers films and shows separately, so a film
    # and a show with the same TMDB id are two titles (#384).
    def is_stream(item):
        return (item.get("Path") or "").lower().endswith(".strm")

    has_file = {(i.get("Type"), (i.get("ProviderIds") or {}).get("Tmdb"))
                for i in items if i.get("Path") and not is_stream(i)}
    seen_tmdb = set()
    deduped = []
    for item in items:
        tmdb_id = (item.get("ProviderIds") or {}).get("Tmdb")
        key = (item.get("Type"), tmdb_id)
        if tmdb_id and (key in seen_tmdb or key in has_file and is_stream(item)):
            continue
        if tmdb_id:
            seen_tmdb.add(key)
        deduped.append(item)
    if len(deduped) < len(items):
        logger.info(f"[SmartLists] '{name}': deduplicated {len(items)} → {len(deduped)} items")
    items = deduped

    item_ids = [item["Id"] for item in items]

    logger.info(f"[SmartLists] '{name}': {len(item_ids)} matching items from Jellyfin query")

    # Find existing playlist ID from UserPlaylists or JellyfinPlaylistId
    playlist_id = None
    user_playlists = config.get("UserPlaylists") or []
    for entry in user_playlists:
        if entry.get("JellyfinPlaylistId"):
            playlist_id = entry["JellyfinPlaylistId"]
            break
    if not playlist_id:
        playlist_id = config.get("JellyfinPlaylistId")

    # Verify the playlist still exists in Jellyfin. "Jellyfin didn't answer in
    # time" is NOT "the playlist was deleted": recreating on a timeout leaves
    # the original playlist in place and adds a duplicate every time, and each
    # duplicate slows Jellyfin down enough to make the next timeout likelier.
    # Only an explicit 404 justifies creating a replacement.
    if playlist_id:
        exists = jf.item_exists(playlist_id)
        if exists is None:
            logger.warning(
                f"[SmartLists] '{name}': could not verify playlist {playlist_id} "
                f"(timeout or transport error, not a deletion) — leaving it unchanged"
            )
            stats["errors"] = stats.get("errors", 0) + 1
            return
        if exists is False:
            logger.warning(f"[SmartLists] Playlist {playlist_id} for '{name}' no longer exists (404), will create new")
            playlist_id = None

    if playlist_id:
        # Update existing playlist — incremental diff to minimize API calls
        current_entries = jf.get_playlist_items(playlist_id)
        if current_entries is None:
            # A failed read is not an empty playlist — treating it as one
            # re-appends every desired item (same class of bug as #7).
            logger.warning(
                f"[SmartLists] '{name}': could not read playlist {playlist_id} "
                f"(timeout or transport error) — leaving it unchanged"
            )
            stats["errors"] = stats.get("errors", 0) + 1
            return
        current_ordered_ids = [entry["Id"] for entry in current_entries]
        # `reorder`: the caller wants this query's order stored even though the
        # sort normally lets the stored order stand (see update_playlist_sort).
        order_matters = reorder or _playlist_order_matters(config)

        # M5 guard: query_items() also returns [] when the underlying request
        # fails silently (timeout / connection reset → _get returns None). If
        # the query came back empty but the playlist currently has items, ask
        # Jellyfin once more in a way that tells the two apart, and empty the
        # playlist only when it says that nothing matches. Skipping every time
        # kept the last title of a list for good: each run looked the same.
        if not item_ids and current_ordered_ids and not found and not _nothing_matches(jf, query):
            logger.warning(
                f"[SmartLists] '{name}': query returned 0 items but playlist has "
                f"{len(current_ordered_ids)} — skipping clear (Jellyfin didn't confirm that nothing matches)"
            )
            stats["updated"] += 1
            stats["processed"] += 1
            stats["item_counts"][name] = len(current_ordered_ids)
            return

        # Jellyfin expands series into their episodes inside playlists, so a
        # "series" playlist stores episode entries, not the series themselves.
        # Episode ids and series ids are disjoint, so the id-space diff below
        # cannot be used here at all — it would see every desired series as new
        # and every stored episode as stale, and the removal pass would delete
        # the entries the add pass had just created. Diff in series space.
        if any(e.get("Type") == "Episode" for e in current_entries):
            series_ids = {item["Id"] for item in items if item.get("Type") == "Series"}
            _update_episode_playlist(jf, playlist_id, name, item_ids, current_entries, stats,
                                     order_matters=order_matters, series_ids=series_ids)
            return

        if current_ordered_ids == item_ids or (
                not order_matters and set(current_ordered_ids) == set(item_ids)):
            # No changes needed — same items (in the same order, where order matters)
            logger.info(f"[SmartLists] '{name}': no changes needed ({len(item_ids)} items)")
        else:
            desired_set = set(item_ids)
            current_set = set(current_ordered_ids)
            to_add = desired_set - current_set
            to_remove = current_set - desired_set

            # Determine if we can do an incremental update instead of full rebuild.
            # Jellyfin playlists only support append — no insert-at-position.
            # Safe incremental cases:
            #   1. Only removals (order of remaining items preserved)
            #   2. Only appends at end (new items all come after existing kept items)
            #   3. Only removals + appends at end combined
            kept_current = [x for x in current_ordered_ids if x in desired_set]
            kept_desired = [x for x in item_ids if x in current_set]
            order_preserved = kept_current == kept_desired

            # New items must all be at the end of the desired list (after all kept items)
            if to_add and order_preserved:
                last_kept_pos = max(
                    (i for i, x in enumerate(item_ids) if x in current_set),
                    default=-1
                )
                first_add_pos = min(
                    (i for i, x in enumerate(item_ids) if x in to_add),
                    default=len(item_ids)
                )
                adds_at_end = first_add_pos > last_kept_pos
            else:
                adds_at_end = not to_add  # no adds = trivially true

            can_incremental = (not order_matters or (order_preserved and adds_at_end)) and (to_add or to_remove)

            if can_incremental:
                # Incremental update — add new items first, then remove stale
                # ones. If the add fails we abort before removing, so we never
                # leave the playlist short.
                if to_add:
                    add_ordered = [x for x in item_ids if x in to_add]
                    if not jf.add_to_playlist(playlist_id, add_ordered):
                        logger.error(f"[SmartLists] '{name}': add failed — leaving playlist unchanged")
                        stats["errors"] = stats.get("errors", 0) + 1
                        return
                if to_remove:
                    entry_id_map = {entry["Id"]: entry.get("PlaylistItemId", entry["Id"]) for entry in current_entries}
                    remove_entry_ids = [entry_id_map[rid] for rid in to_remove if rid in entry_id_map]
                    if remove_entry_ids and not jf.remove_from_playlist(playlist_id, remove_entry_ids):
                        logger.error(f"[SmartLists] '{name}': some removals failed — will retry next refresh")
                        stats["errors"] = stats.get("errors", 0) + 1
                logger.info(f"[SmartLists] '{name}': incremental update +{len(to_add)} -{len(to_remove)} (total {len(item_ids)})")
                stats["changed"] = stats.get("changed", 0) + 1
            else:
                # Order changed — rebuild in the desired order. Jellyfin DEDUPES
                # playlist adds: re-adding an item already in the playlist is a
                # no-op that keeps its OLD position. The previous "add all, then
                # remove old" therefore silently dropped every item present in
                # BOTH the old and new set — its old entry got removed and the
                # re-add was deduped away — leaving only the brand-new items
                # (e.g. Netflix 420 → 72, keeping just the 72 newly-added).
                # Clear the playlist first, then add all desired items in order.
                # Adds are reliable now (120s timeout); if the re-add fails the
                # playlist is briefly empty and the next sync repopulates it.
                if current_entries:
                    all_entry_ids = [entry.get("PlaylistItemId", entry["Id"]) for entry in current_entries]
                    if not _clear_playlist(jf, playlist_id, name, all_entry_ids):
                        # Chunks that succeeded are already gone — re-add rather
                        # than leave the playlist near-empty until the next sync.
                        logger.error(f"[SmartLists] '{name}': rebuild clear partly failed — re-adding anyway")
                        stats["errors"] = stats.get("errors", 0) + 1
                if item_ids:
                    if not jf.add_to_playlist(playlist_id, item_ids):
                        logger.error(f"[SmartLists] '{name}': rebuild re-add failed after clear — will repopulate next sync")
                        stats["errors"] = stats.get("errors", 0) + 1
                        return
                logger.info(f"[SmartLists] '{name}': full rebuild — cleared + re-added {len(item_ids)} in order (+{len(to_add)} -{len(to_remove)})")
                stats["changed"] = stats.get("changed", 0) + 1

        stats["updated"] += 1
    else:
        # Create new private playlist with items
        playlist_id = jf.create_playlist(name, item_ids if item_ids else None, user_id=user_id, is_public=False)
        if playlist_id:
            # Save playlist ID back to config
            if user_id:
                config["UserPlaylists"] = [{"UserId": user_id, "JellyfinPlaylistId": playlist_id}]
            config["JellyfinPlaylistId"] = playlist_id
            config_file = folder / "config.json"
            config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")
            logger.info(f"[SmartLists] Created playlist '{name}' (ID: {playlist_id}) with {len(item_ids)} items")
            stats["created"] += 1
        else:
            logger.error(f"[SmartLists] Failed to create playlist for '{name}'")
            stats["errors"] += 1
            return

    stats["processed"] += 1
    stats["item_counts"][name] = len(item_ids)


def cleanup_orphaned_playlists(db: Session, user_id: int) -> int:
    """See _cleanup_orphaned_playlists_locked. Runs under _playlist_refresh_lock so
    canonical ids are read from disk only after any in-flight create has saved
    its new id (otherwise that just-created playlist looks like a duplicate)."""
    with _playlist_refresh_lock:
        return _cleanup_orphaned_playlists_locked(db, user_id)


def _cleanup_orphaned_playlists_locked(db: Session, user_id: int) -> int:
    """Delete Jellyfin playlists that share a name with a Tentacle-managed
    playlist but aren't that config's canonical playlist (duplicates / orphans
    left behind by renames or ID mismatches).

    Safety guards:
    - Only considers names Tentacle actually manages, and only deletes a
      playlist that carries Tentacle's mark: a user's own playlist with a
      managed name is never touched (#152).
    - Only deletes when the canonical Jellyfin ID(s) for that name are KNOWN
      (non-empty) — never guesses, so a config with a missing ID can't cause
      the real playlist to be deleted.
    - Playlists whose ID IS a canonical ID are always kept (so two legitimately
      distinct configs that share a name, e.g. "Docs" and "DOCS", both survive).
    """
    from services.jellyfin import JellyfinService, is_tentacle_playlist

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if not jellyfin_url or not jellyfin_key:
        return 0
    try:
        smartlists_path = _user_smartlists_path(db, user_id)
    except ValueError:
        return 0
    jf_user_id = _get_jellyfin_user_id(db, user_id)
    if not jf_user_id:
        return 0

    existing = _scan_existing(smartlists_path)

    # name(lower) -> set of canonical Jellyfin playlist IDs
    canonical: dict[str, set] = {}
    for name, (folder, config) in existing.items():
        if config.get("Type") != "Playlist":
            continue
        ids = set()
        for up in config.get("UserPlaylists", []):
            pid = up.get("JellyfinPlaylistId")
            if pid:
                ids.add(pid)
        if config.get("JellyfinPlaylistId"):
            ids.add(config["JellyfinPlaylistId"])
        if ids:
            canonical.setdefault(name.strip().lower(), set()).update(ids)

    if not canonical:
        return 0

    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)

    # Every user's generated playlists carry the same names, and a playlist that
    # is shared, public or ownerless is listed for other users too. Deleting by
    # name alone therefore reaches into other people's home screens, using an
    # admin key that no permission check stops. Two extra guards:
    #   - never delete an id another user's SmartList config owns;
    #   - never delete an id Jellyfin also lists for another user (Tentacle's own
    #     playlists are private, so that can only be someone else's).
    other_canonical_ids = _playlist_ids_of_other_users(db, user_id)
    other_visible_ids = _playlists_visible_to_other_users(jf, db, user_id)
    if other_visible_ids is None:
        logger.warning(
            f"[SmartLists] Skipping duplicate playlist cleanup for user {user_id}: "
            f"could not list another user's playlists, so a shared playlist can't be ruled out"
        )
        return 0

    deleted = 0
    for pl in jf.get_playlists(jf_user_id):
        nl = (pl.get("Name") or "").strip().lower()
        cids = canonical.get(nl)
        pid = pl.get("Id")
        if cids and pid and pid not in cids:
            if pid in other_canonical_ids:
                logger.info(
                    f"[SmartLists] Keeping '{pl.get('Name')}' ({pid}) — it is another user's "
                    f"SmartList playlist, not a duplicate of this user's"
                )
                continue
            if pid in other_visible_ids:
                logger.info(
                    f"[SmartLists] Keeping '{pl.get('Name')}' ({pid}) — Jellyfin also lists it "
                    f"for another user, so it is shared/public rather than this user's duplicate"
                )
                continue
            if not is_tentacle_playlist(pl):
                # The user's own playlist of that name: the name alone never
                # made it Tentacle's to delete (#152).
                logger.info(
                    f"[SmartLists] Keeping '{pl.get('Name')}' ({pid}) — Tentacle didn't make it"
                )
                continue
            if jf.delete_item(pid):
                deleted += 1
                logger.info(f"[SmartLists] Deleted duplicate/orphaned playlist '{pl.get('Name')}' ({pid}) for user {user_id}")
            else:
                logger.warning(f"[SmartLists] Failed to delete duplicate playlist '{pl.get('Name')}' ({pid})")
    deleted += _cleanup_ownerless_playlists_locked(db, jf)
    if deleted:
        logger.info(f"[SmartLists] Cleaned up {deleted} duplicate/orphaned playlist(s) for user {user_id}")
    return deleted


def _managed_playlist_names(db: Session) -> set:
    """Lower-cased names of every playlist any Tentacle user manages."""
    names = set()
    for user in db.query(TentacleUser).all():
        try:
            path = _user_smartlists_path(db, user.id)
        except ValueError:
            continue
        for name, (_folder, config) in _scan_existing(path).items():
            if config.get("Type") == "Playlist":
                names.add(name.strip().lower())
    return names


def _is_managed_name_variant(name: str, managed: set) -> bool:
    """The managed name itself, or it with the digits Jellyfin appends when a
    playlist folder of that name already exists ("Recently Added Movies1")."""
    n = (name or "").strip().lower()
    if n in managed:
        return True
    # Not rstrip(digits): "Top 250" + "1" is "Top 2501".
    return any(n.startswith(m) and n[len(m):].isdigit() for m in managed)


def _cleanup_ownerless_playlists_locked(db: Session, jf) -> int:
    """Delete EMPTY playlists that have no owner and carry a managed name (#120),
    and the private, unshared playlists of people deleted in Jellyfin.

    Jellyfin can leave one behind — an interrupted create, where the folder got
    a "1" suffix because the name was taken, and no owner was ever written.
    It shows up in nobody's settings yet may be listed for everyone, and the
    duplicate clean-up above can never remove it: it matches exact names only
    and leaves anything other users can see alone. Jellyfin's API never says
    who owns a playlist, so the plugin reports these. Only an empty one is
    removed — nothing is lost — and only under a name Tentacle manages.

    Deleting a user in Jellyfin removes their private, unshared playlists from
    the library but leaves the folders, and the next scan brings them back
    owned by nobody who exists (the plugin says `ownerGone`). Those are what
    Jellyfin meant to delete, so they go whatever their name or entries.
    """
    try:
        ownerless = jf.get_ownerless_playlists()
    except Exception as e:
        logger.debug(f"[SmartLists] Could not list ownerless playlists: {e}")
        return 0
    if not ownerless:
        return 0
    managed = _managed_playlist_names(db)
    deleted = 0
    for pl in ownerless:
        name, pid = pl.get("name") or "", pl.get("id")
        if not pid:
            continue
        if pl.get("ownerGone"):
            # A deleted person's playlist the library scan brought back:
            # Jellyfin's user delete meant to remove it (it removes only
            # private, unshared ones too) but left the folder behind.
            if pl.get("openAccess") or (pl.get("shares") or 0):
                continue
            what = "playlist of a deleted user"
        elif (pl.get("entries") or 0) == 0 and _is_managed_name_variant(name, managed):
            what = "empty ownerless playlist"
        else:
            continue
        if jf.delete_item(pid):
            deleted += 1
            logger.info(f"[SmartLists] Deleted {what} '{name}' ({pid})")
        else:
            logger.warning(f"[SmartLists] Failed to delete {what} '{name}' ({pid})")
    return deleted


def sync_single_custom_playlist(db: Session, user_id: int, rule_name: str, conditions: list,
                                 apply_to: str, output_tag: str) -> dict:
    """Sync a single custom playlist to Jellyfin — fast path for create/edit.

    Instead of rebuilding all 20+ playlist configs, this writes only the one
    changed playlist's config, creates/populates the Jellyfin playlist, writes
    home config, and notifies clients. Instant from the user's perspective.
    """
    from services.jellyfin import JellyfinService

    smartlists_path = _user_smartlists_path(db, user_id)
    smartlists_path.mkdir(parents=True, exist_ok=True)
    jf_user_id = _get_jellyfin_user_id(db, user_id)
    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")

    if not jellyfin_url or not jellyfin_key:
        return {"error": "Jellyfin not configured"}

    # Determine media types
    media_types = ["Movie", "Series"]
    if apply_to == "movies":
        media_types = ["Movie"]
    elif apply_to == "series":
        media_types = ["Series"]

    # The same query get_desired_smartlists() builds for this rule
    tag, expressions = _rule_expressions(conditions, media_types, output_tag)
    gl = _extract_genre_logic(conditions or [])

    # Check if config already exists on disk
    existing = _scan_existing(smartlists_path)
    is_new = rule_name not in existing

    # A name this user's list, built-in, source or YouTube playlist already
    # makes is that one's playlist (get_desired_smartlists skips the rule):
    # refill it as it is, never rewrite it with the rule's filters (#382).
    owner = next((s for s in get_desired_smartlists(db, user_id=user_id) if s["name"] == rule_name), None)
    served_by_other = owner is not None and owner.get("source") != "custom"
    if served_by_other and is_new:
        return {"success": True, "name": rule_name, "item_count": 0, "is_new": False}

    # Never adopt a playlist another user's SmartList already owns (see
    # _playlist_ids_of_other_users).
    other_playlist_ids = _playlist_ids_of_other_users(db, user_id)

    if served_by_other:
        folder, config = existing[rule_name]
        logger.info(f"[SmartLists] '{rule_name}' is made by a {owner.get('source')} playlist of the same name — left as it is")
    elif is_new:
        folder_id = str(uuid.uuid4())
        folder = smartlists_path / folder_id
        folder.mkdir(parents=True, exist_ok=True)
        config = _build_config(rule_name, tag, media_types, folder_id, True, jf_user_id,
                               expressions=expressions, genre_logic=gl)
        # Create Jellyfin playlist
        playlist_id = _create_jellyfin_playlist(rule_name, jf_user_id, jellyfin_url, jellyfin_key,
                                                exclude_ids=other_playlist_ids)
        if playlist_id:
            config["UserPlaylists"] = [{"UserId": jf_user_id, "JellyfinPlaylistId": playlist_id}]
    else:
        folder, old_data = existing[rule_name]
        folder_id = old_data.get("Id", str(uuid.uuid4()))
        config = _build_config(rule_name, tag, media_types, folder_id, True, jf_user_id,
                               expressions=expressions, genre_logic=gl)
        # Preserve user-managed fields
        for field in PRESERVED_FIELDS:
            if field in old_data:
                config[field] = old_data[field]
        # Preserve playlist link
        old_playlists = old_data.get("UserPlaylists") or []
        for entry in old_playlists:
            if entry.get("JellyfinPlaylistId"):
                config["UserPlaylists"] = old_playlists
                break
        else:
            playlist_id = _create_jellyfin_playlist(rule_name, jf_user_id, jellyfin_url, jellyfin_key,
                                                exclude_ids=other_playlist_ids)
            if playlist_id:
                config["UserPlaylists"] = [{"UserId": jf_user_id, "JellyfinPlaylistId": playlist_id}]

    # Write config to disk
    if not served_by_other:
        config_file = folder / "config.json"
        config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")

    # Populate the Jellyfin playlist with matching items
    jf = JellyfinService(jellyfin_url, jellyfin_key, user_id=jf_user_id)
    stats = {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0, "item_counts": {}}
    try:
        _process_single_playlist(jf, folder, config, jf_user_id, stats, db=db)
    except PlaylistsBusy as e:
        return {"error": str(e), "busy": True}

    # Sync artwork for this playlist
    try:
        from routers.collections import sync_playlist_artwork, _uploaded_artwork
        # Clear cache so artwork upload is attempted
        keys_to_clear = [k for k in list(_uploaded_artwork.keys()) if rule_name in k]
        for k in keys_to_clear:
            _uploaded_artwork.pop(k, None)
        sync_playlist_artwork(db)
    except Exception as e:
        logger.warning(f"Artwork sync for '{rule_name}' failed: {e}")

    # Update home config and notify clients
    write_home_config(db, user_id=user_id)
    _notify_jellyfin_plugin(db)
    bump_playlist_version()

    item_count = stats["item_counts"].get(rule_name, 0)
    logger.info(f"[SmartLists] Fast sync '{rule_name}': {item_count} items ({'created' if is_new else 'updated'})")
    return {"success": True, "name": rule_name, "item_count": item_count, "is_new": is_new}


def toggle_auto_playlist_fast(db: Session, user_id: int, key: str, enabled: bool) -> dict:
    """Fast toggle for auto/list/built-in playlists.

    ON: write one config + create Jellyfin playlist + populate + artwork + notify.
    OFF: remove config + delete Jellyfin playlist + notify.
    """
    from services.jellyfin import JellyfinService

    smartlists_path = _user_smartlists_path(db, user_id)
    smartlists_path.mkdir(parents=True, exist_ok=True)
    jf_user_id = _get_jellyfin_user_id(db, user_id)
    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")

    if not jellyfin_url or not jellyfin_key:
        return {"error": "Jellyfin not configured"}

    # Resolve key → playlist name, tag, media_types
    builtin_map = {
        "builtin:recently_added_movies": ("Recently Added Movies", ["Movie"], "DateCreated", 50),
        "builtin:recently_added_tv": ("Recently Added TV", ["Series"], "DateCreated", 50),
        "builtin:downloaded_movies": ("Downloaded Movies", ["Movie"], "DateCreated", None),
        "builtin:downloaded_tv": ("Downloaded TV", ["Series"], "DateCreated", None),
    }

    name = tag = None
    media_types = ["Movie", "Series"]
    default_sort = "ReleaseDate"
    max_items = None

    if key in builtin_map:
        name, media_types, default_sort, max_items = builtin_map[key]
        tag = name
    elif key.startswith("source:"):
        parts = key.split(":")
        if len(parts) == 3:
            source_tag, mtype = parts[1], parts[2]
            if mtype == "movies":
                tag = f"{source_tag} Movies"
                media_types = ["Movie"]
            elif mtype == "series":
                tag = f"{source_tag} TV"
                media_types = ["Series"]
            else:
                tag = source_tag
            name = tag
    elif key.startswith("list:"):
        from models.database import ListSubscription
        list_id = int(key.replace("list:", ""))
        lst = db.query(ListSubscription).filter(ListSubscription.id == list_id).first()
        if lst:
            name = lst.tag
            tag = lst.tag
            from models.database import ListItem
            item_types = db.query(ListItem.media_type).filter(
                ListItem.list_id == lst.id, ListItem.media_type.isnot(None),
            ).distinct().all()
            types = {t[0] for t in item_types if t[0]}
            if types == {"movie"}:
                media_types = ["Movie"]
            elif types == {"series"}:
                media_types = ["Series"]
    elif key == "builtin:my_downloads":
        user_obj = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
        if user_obj:
            name = f"{user_obj.display_name}'s Downloads"
            tag = name
            default_sort = "DateCreated"

    if not name or not tag:
        return {"error": f"Unknown playlist key: {key}"}

    existing = _scan_existing(smartlists_path)
    jf = JellyfinService(jellyfin_url, jellyfin_key, user_id=jf_user_id)

    # Never adopt a playlist another user's SmartList already owns (see
    # _playlist_ids_of_other_users).
    other_playlist_ids = _playlist_ids_of_other_users(db, user_id)

    if enabled:
        # Create config + Jellyfin playlist + populate
        if name in existing:
            folder, old_data = existing[name]
            folder_id = old_data.get("Id", str(uuid.uuid4()))
            config = _build_config(name, tag, media_types, folder_id, True, jf_user_id,
                                   sort_by=default_sort)
            for field in PRESERVED_FIELDS:
                if field in old_data:
                    config[field] = old_data[field]
            if max_items:
                config["MaxItems"] = max_items
            old_playlists = old_data.get("UserPlaylists") or []
            for entry in old_playlists:
                if entry.get("JellyfinPlaylistId"):
                    config["UserPlaylists"] = old_playlists
                    break
            else:
                playlist_id = _create_jellyfin_playlist(name, jf_user_id, jellyfin_url, jellyfin_key,
                                                        exclude_ids=other_playlist_ids)
                if playlist_id:
                    config["UserPlaylists"] = [{"UserId": jf_user_id, "JellyfinPlaylistId": playlist_id}]
        else:
            folder_id = str(uuid.uuid4())
            folder = smartlists_path / folder_id
            folder.mkdir(parents=True, exist_ok=True)
            config = _build_config(name, tag, media_types, folder_id, True, jf_user_id,
                                   sort_by=default_sort)
            if max_items:
                config["MaxItems"] = max_items
            playlist_id = _create_jellyfin_playlist(name, jf_user_id, jellyfin_url, jellyfin_key,
                                                    exclude_ids=other_playlist_ids)
            if playlist_id:
                config["UserPlaylists"] = [{"UserId": jf_user_id, "JellyfinPlaylistId": playlist_id}]

        config_file = folder / "config.json"
        config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")

        # Populate
        stats = {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0, "item_counts": {}}
        try:
            _process_single_playlist(jf, folder, config, jf_user_id, stats, db=db)
        except PlaylistsBusy as e:
            return {"error": str(e), "busy": True}
        item_count = stats["item_counts"].get(name, 0)

        # Artwork
        try:
            from routers.collections import sync_playlist_artwork, _uploaded_artwork
            keys_to_clear = [k for k in list(_uploaded_artwork.keys()) if name in k]
            for k in keys_to_clear:
                _uploaded_artwork.pop(k, None)
            sync_playlist_artwork(db)
        except Exception as e:
            logger.warning(f"Artwork sync for '{name}' failed: {e}")

        logger.info(f"[SmartLists] Fast toggle ON '{name}': {item_count} items")
    else:
        # Disable: delete Jellyfin playlist + remove config folder, unless
        # another producer of this user's still makes a playlist of that name
        # (a rule on the list's tag, #382): that one keeps it, and the next
        # full sync gives it that producer's definition.
        item_count = 0
        if name in existing and name in playlist_names_still_made(db, user_id):
            logger.info(f"[SmartLists] Fast toggle OFF '{name}': kept, another playlist source of this user makes it")
        elif name in existing:
            folder, old_data = existing[name]
            # Delete Jellyfin playlist
            for entry in (old_data.get("UserPlaylists") or []):
                pid = entry.get("JellyfinPlaylistId")
                if pid:
                    try:
                        jf.delete_tentacle_playlist(pid, jf_user_id)
                    except Exception:
                        pass
            # Remove config folder
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
        logger.info(f"[SmartLists] Fast toggle OFF '{name}'")

    # Update home config and notify clients
    write_home_config(db, user_id=user_id)
    _notify_jellyfin_plugin(db)
    bump_playlist_version()

    return {"success": True, "name": name, "item_count": item_count, "enabled": enabled}


VALID_SORT_BY = {"releasedate", "name", "datecreated", "communityrating", "random"}
SORT_BY_DISPLAY = {
    "ReleaseDate": "releasedate",
    "SortName": "name",
    "DateCreated": "datecreated",
    "CommunityRating": "communityrating",
    "Random": "random",
}
# Reverse mapping for config
SORT_BY_TO_CONFIG = {v: k for k, v in SORT_BY_DISPLAY.items()}


def update_playlist_sort(name: str, sort_by: str, sort_order: str, db, user_id: int = None) -> dict:
    """Update sort order for a per-user playlist and notify clients.

    Sort is applied at read time by the C# plugin (same pattern as hero spotlight),
    so we just save the config, regenerate home config, and notify — no Jellyfin
    playlist manipulation needed.
    """
    if sort_by not in VALID_SORT_BY:
        return {"success": False, "message": f"Invalid sort_by: {sort_by}"}
    if sort_order not in ("Ascending", "Descending"):
        return {"success": False, "message": f"Invalid sort_order: {sort_order}"}

    if user_id is not None:
        try:
            smartlists_path = _user_smartlists_path(db, user_id)
        except ValueError:
            return {"success": False, "message": "User not found"}
    else:
        smartlists_path = Path(get_setting(db, "smartlists_path", "/data/smartlists"))

    existing = _scan_existing(smartlists_path)

    if name not in existing:
        return {"success": False, "message": f"Playlist '{name}' not found on disk"}

    folder, config = existing[name]
    config_sort_by = SORT_BY_TO_CONFIG.get(sort_by, "ReleaseDate")

    # Update sort in config
    config["Order"] = {
        "SortOptions": [{"SortBy": config_sort_by, "SortOrder": sort_order}]
    }
    config_file = folder / "config.json"
    config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")
    logger.info(f"[SmartLists] Updated sort for '{name}': {config_sort_by} {sort_order}")

    # Refresh this playlist so the new sort order takes effect immediately.
    # Random is the one sort nobody applies at read time: the plugin shows a
    # Random row in its stored order (a shuffle fixed at populate time), and
    # the refresh keeps that order whenever the set of items is unchanged. So
    # switching an existing playlist to Random never shuffled it at all; ask
    # for this refresh to store the new, shuffled query order once.
    try:
        refresh_smartlist_playlists(db, user_id=user_id, only_names=[name],
                                    reorder_names=[name] if sort_by == "random" else None)
    except Exception as e:
        logger.warning(f"[SmartLists] Playlist refresh after sort change failed: {e}")

    # Regenerate home config (includes new sort info for plugin) and notify clients
    write_home_config(db, user_id=user_id)
    _notify_jellyfin_plugin(db)
    bump_playlist_version()

    return {"success": True, "sort_by": sort_by, "sort_order": sort_order}


def remove_item_from_playlists(db: Session, jellyfin_item_id: str, user_id: int) -> dict:
    """Runs _remove_item_from_playlists_locked under _playlist_refresh_lock."""
    with _playlist_refresh_lock:
        return _remove_item_from_playlists_locked(db, jellyfin_item_id, user_id)


def _remove_item_from_playlists_locked(db: Session, jellyfin_item_id: str, user_id: int) -> dict:
    """Remove a specific Jellyfin item from all of a user's playlists.

    Much faster than a full refresh — only fetches items for each playlist
    and removes the matching entry. Skips playlists that don't contain the item.
    """
    from services.jellyfin import JellyfinService

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    jf_user_id = _get_jellyfin_user_id(db, user_id)

    if not jellyfin_url or not jellyfin_key or not jf_user_id:
        return {"removed_from": 0, "error": "Jellyfin not configured"}

    jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)

    try:
        smartlists_path = _user_smartlists_path(db, user_id)
    except ValueError:
        return {"removed_from": 0, "error": "User not found"}

    existing = _scan_existing(smartlists_path)
    if not existing:
        return {"removed_from": 0}

    removed_from = 0
    for name, (folder, config) in existing.items():
        if not config.get("Enabled", True) or config.get("Type") != "Playlist":
            continue

        # Find the Jellyfin playlist ID from config
        playlist_id = None
        for up in config.get("UserPlaylists", []):
            if up.get("UserId") == jf_user_id:
                playlist_id = up.get("JellyfinPlaylistId")
                break
        if not playlist_id:
            continue

        try:
            items = jf.get_playlist_items(playlist_id)
            if items is None:
                logger.warning(f"[SmartLists] Could not read '{name}' — skipping removal of {jellyfin_item_id}")
                continue
            entry_ids = [
                item["PlaylistItemId"] for item in items
                if item.get("Id") == jellyfin_item_id and "PlaylistItemId" in item
            ]
            if entry_ids:
                jf.remove_from_playlist(playlist_id, entry_ids)
                removed_from += 1
                logger.info(f"[SmartLists] Removed item {jellyfin_item_id} from playlist '{name}'")
        except Exception as e:
            logger.warning(f"[SmartLists] Failed to check/remove from '{name}': {e}")

    return {"removed_from": removed_from}


def _item_matches_expressions(config: dict, item_tags: set, jf_item: dict = None) -> bool:
    """Check if an item matches a playlist config's expressions.

    Evaluates both tag-based and native (genre/rating/year) expressions.
    For genre AND logic, all required genres must be present on the item.
    """
    expressions = []
    for expr_set in config.get("ExpressionSets", []):
        expressions.extend(expr_set.get("Expressions", []))

    if not expressions:
        return False

    # Separate expressions by type
    tag_exprs = []
    genre_exprs = []
    rating_exprs = []
    year_exprs = []

    for expr in expressions:
        member = (expr.get("MemberName") or "").lower()
        if member == "tags":
            tag_exprs.append(expr)
        elif member == "genres":
            genre_exprs.append(expr)
        elif member in ("communityrating", "rating"):
            rating_exprs.append(expr)
        elif member in ("productionyear", "year"):
            year_exprs.append(expr)

    # Tag matching — any matching tag expression is sufficient
    if tag_exprs:
        tag_match = any(
            (expr.get("Operator") or "").lower() == "contains"
            and expr.get("TargetValue", "") in item_tags
            for expr in tag_exprs
        )
        if not tag_match:
            return False

    # Native expressions require jf_item metadata
    if (genre_exprs or rating_exprs or year_exprs) and not jf_item:
        return False

    # Genre matching — respects AND/OR logic
    if genre_exprs:
        required_genres = [
            expr.get("TargetValue", "")
            for expr in genre_exprs
            if (expr.get("Operator") or "").lower() == "contains"
        ]
        if required_genres:
            item_genres = [g.lower() for g in (jf_item.get("Genres") or [])]
            genre_logic = config.get("GenreLogic", "and")
            if genre_logic == "or":
                if not any(rg.lower() in item_genres for rg in required_genres):
                    return False
            else:
                if not all(rg.lower() in item_genres for rg in required_genres):
                    return False

    # Rating matching
    if rating_exprs:
        item_rating = jf_item.get("CommunityRating") or 0
        for expr in rating_exprs:
            op = (expr.get("Operator") or "").lower()
            try:
                val = float(expr.get("TargetValue", 0))
            except (ValueError, TypeError):
                continue
            if op == "greaterthan" and item_rating < val:
                return False
            if op == "lessthan" and item_rating > val:
                return False

    # Year matching
    if year_exprs:
        item_year = jf_item.get("ProductionYear") or 0
        for expr in year_exprs:
            op = (expr.get("Operator") or "").lower()
            try:
                val = int(expr.get("TargetValue", 0))
            except (ValueError, TypeError):
                continue
            if op == "greaterthan" and item_year <= val:
                return False
            if op == "lessthan" and item_year >= val:
                return False
            if op == "equals" and item_year != val:
                return False

    return True


def add_item_to_matching_playlists(db: Session, jellyfin_item_id: str, item_tags: list,
                                    media_type: str, jf_item: dict = None) -> dict:
    """Runs _add_item_to_matching_playlists_locked under _playlist_refresh_lock,
    so a webhook add can't land in the middle of a refresh's clear + re-add."""
    with _playlist_refresh_lock:
        return _add_item_to_matching_playlists_locked(db, jellyfin_item_id, item_tags,
                                                      media_type, jf_item=jf_item)


def _add_item_to_matching_playlists_locked(db: Session, jellyfin_item_id: str, item_tags: list,
                                           media_type: str, jf_item: dict = None) -> dict:
    """Directly add a Jellyfin item to all matching playlists for all users.

    Matches both tag-based AND native (genre/rating/year) expressions against
    the item's known metadata. No Jellyfin query needed — avoids the tag-indexing
    race condition entirely. Plugin applies sort at read time, so we just append.

    The person who asked for the title comes first, and each person's clients
    are told as soon as their own playlists are done: on a large library one
    person's playlists take 10-20 s, and everyone used to wait for all.

    added_to counts the playlists it really is in. "again" is set when some are
    still to do (services.late_imports looks again): a playlist that couldn't be
    read, or "no_episodes", a show whose episodes Jellyfin hasn't attached yet,
    which it adds as nothing without saying so.
    """
    from services.jellyfin import JellyfinService

    if not jellyfin_item_id:
        return {"added_to": 0}

    jellyfin_url = get_setting(db, "jellyfin_url", "")
    jellyfin_key = get_setting(db, "jellyfin_api_key", "")
    if not jellyfin_url or not jellyfin_key:
        return {"added_to": 0, "error": "Jellyfin not configured"}

    jf_media_type = "Movie" if media_type == "movie" else "Series"
    item_tags_set = set(item_tags or [])

    asked = _who_asked_for(db, jellyfin_item_id, media_type)
    users = sorted(db.query(TentacleUser).all(), key=lambda u: u.id not in asked)
    total_added = 0
    plugin_answers = True
    unread = empty = False

    for user in users:
        try:
            smartlists_path = _user_smartlists_path(db, user.id)
        except ValueError:
            continue

        jf_user_id = _get_jellyfin_user_id(db, user.id)
        if not jf_user_id:
            continue

        jf = JellyfinService(jellyfin_url, jellyfin_key, jf_user_id)
        existing = _scan_existing(smartlists_path)
        added_before = total_added
        episodes = None         # this person's, read once

        for name, (folder, config) in existing.items():
            if not config.get("Enabled", True) or config.get("Type") != "Playlist":
                continue

            # Check media type matches
            config_types = config.get("MediaTypes", [])
            if jf_media_type not in config_types:
                continue

            # Check if item matches this playlist's expressions
            if not _item_matches_expressions(config, item_tags_set, jf_item):
                continue

            # Find Jellyfin playlist ID
            playlist_id = None
            for up in config.get("UserPlaylists", []):
                if up.get("JellyfinPlaylistId"):
                    playlist_id = up["JellyfinPlaylistId"]
                    break
            if not playlist_id:
                continue

            # Check if item is already in the playlist
            try:
                if jf_media_type == "Series":
                    if episodes is None:
                        episodes = jf.series_episode_ids(jellyfin_item_id)
                    if episodes == []:      # none yet, or none this person may see
                        empty = True
                        break
                current_items = jf.get_playlist_items(playlist_id)
                if current_items is None:
                    logger.warning(f"[SmartLists] Could not read '{name}' — adding {jellyfin_item_id} later")
                    unread = True
                    continue
                current_ids = {item["Id"] for item in current_items}
                if jellyfin_item_id in current_ids:
                    continue
                # A series playlist stores the series' EPISODES, so a Series id
                # never appears as an entry Id. An already-present series is still
                # re-added (Jellyfin appends only its new episodes) but not moved.
                is_series = jf_media_type == "Series"
                series_was_present = is_series and any(
                    item.get("SeriesId") == jellyfin_item_id for item in current_items)

                if not jf.add_to_playlist(playlist_id, [jellyfin_item_id]):
                    logger.warning(f"[SmartLists] Failed to add {jellyfin_item_id} to '{name}'")
                    continue

                # For recently-added / downloaded playlists (DateCreated sort),
                # move the new item to the front so it appears first immediately
                # instead of waiting for the nightly full rebuild. A series that
                # was already present (a NEW EPISODE just landed) moves too: the
                # row groups by series in first-occurrence order, so moving any
                # one of its episode entries puts the series first.
                sort_by = (config.get("Order", {}).get("SortOptions", [{}])[0]
                           .get("SortBy", "")) if config.get("Order") else ""
                front = _new_entry(jf, current_items, jellyfin_item_id, is_series) if sort_by == "DateCreated" else None
                if front and jf.move_playlist_item(playlist_id, front, 0):
                    logger.info(f"[SmartLists] Moved item to front of '{name}' (DateCreated sort)")
                elif sort_by == "DateCreated":
                    # Jellyfin's move endpoint needs the PlaylistItemId, not the library Id.
                    # Re-fetch playlist entries to find the newly appended item's PlaylistItemId.
                    updated_items = jf.get_playlist_items(playlist_id)
                    if updated_items is not None and not any(
                            jellyfin_item_id in (e.get("Id"), e.get("SeriesId")) for e in updated_items):
                        logger.info(f"[SmartLists] '{name}' of {user.display_name} doesn't take {jellyfin_item_id}: "
                                    f"not visible to them in Jellyfin")
                        continue
                    # What was in front before the add: a later try moves only
                    # while it still is (nothing newer has gone in front since).
                    front_before = current_items[0].get("PlaylistItemId") if current_items else None
                    if updated_items is None:
                        logger.warning(f"[SmartLists] Could not read '{name}' to move {jellyfin_item_id} to the front "
                                       f"— trying again in {MOVE_RETRY_DELAYS[0]:g}s")
                        _move_later(jf, playlist_id, name, jellyfin_item_id, is_series, front_before, user.id)
                    updated_items = updated_items or []
                    # For a series, moving ONE of its episode entries to the front is
                    # enough: the plugin groups a row by series in first-occurrence order.
                    for entry in reversed(updated_items):  # newly added is last
                        if entry.get("Id") == jellyfin_item_id or (
                                is_series and entry.get("SeriesId") == jellyfin_item_id):
                            playlist_item_id = entry.get("PlaylistItemId")
                            if playlist_item_id:
                                moved = jf.move_playlist_item(playlist_id, playlist_item_id, 0)
                                if moved:
                                    logger.info(f"[SmartLists] Moved item to front of '{name}' (DateCreated sort)")
                                else:
                                    logger.warning(f"[SmartLists] Failed to move item to front of '{name}' "
                                                   f"— trying again in {MOVE_RETRY_DELAYS[0]:g}s")
                                    _move_later(jf, playlist_id, name, jellyfin_item_id, is_series,
                                                front_before, user.id)
                            else:
                                logger.warning(f"[SmartLists] No PlaylistItemId for item {jellyfin_item_id} in '{name}'")
                            break

                total_added += 1
                logger.info(f"[SmartLists] Added item {jellyfin_item_id} to playlist '{name}' for user {user.display_name}")
            except Exception as e:
                logger.warning(f"[SmartLists] Failed to add to '{name}': {e}")

        if total_added > added_before:
            bump_playlist_version()
            if plugin_answers:      # else the caller's message to everyone, at the end
                plugin_answers = bool(_notify_jellyfin_plugin(db, user).get("notified"))
    result = {"added_to": total_added}
    if empty and not total_added:
        # Nobody's: not attached yet, unless these people just may not see it.
        if JellyfinService(jellyfin_url, jellyfin_key, "").series_episode_ids(jellyfin_item_id) == []:
            result["no_episodes"] = True
    if unread or result.get("no_episodes"):
        result["again"] = True
    return result


def _new_entry(jf, before: list, item_id: str, is_series: bool) -> str | None:
    """The playlist entry id of what was just added, without reading the
    playlist again: on a list of 5,000 episodes each read takes Jellyfin 2 s.

    before: the entries read before the add. An entry's id is its item's id in
    Jellyfin 10.10 to 12; None when these entries say otherwise, or don't say.
    A series was added as those of its episodes that weren't there; with none
    new, the last one that was."""
    if not before or any(e.get("PlaylistItemId") != e["Id"] for e in before):
        return None
    if not is_series:
        return item_id
    there = {e["Id"] for e in before}
    new = [i for i in jf.series_episode_ids(item_id) or [] if i not in there]
    return new[-1] if new else next((e["Id"] for e in reversed(before) if e.get("SeriesId") == item_id), None)


# A move to the front that failed is tried again after each of these delays
# (#1274): Jellyfin is slow for a moment at times, past the 10 s a move waits,
# and the title stayed at the end of "Downloaded Movies" until the nightly
# rebuild. Only that move, only in that list.
MOVE_RETRY_DELAYS = (30.0, 90.0, 300.0)


def _start_timer(delay: float, fn, *args) -> None:
    t = threading.Timer(delay, fn, args)
    t.daemon = True
    t.start()


def _move_later(jf, playlist_id: str, name: str, item_id: str, is_series: bool,
                front_before: str | None, user_id: int, attempt: int = 0) -> None:
    """Try the move of item_id to the front of this playlist again later."""
    if attempt >= len(MOVE_RETRY_DELAYS):
        logger.warning(f"[SmartLists] {item_id} still isn't in front of '{name}' after {attempt} more tries "
                       f"— the next full rebuild puts it there")
        return
    _start_timer(MOVE_RETRY_DELAYS[attempt], _retry_move, jf, playlist_id, name, item_id, is_series,
                 front_before, user_id, attempt + 1)


def _retry_move(jf, playlist_id: str, name: str, item_id: str, is_series: bool,
                front_before: str | None, user_id: int, attempt: int) -> None:
    """One later try. Reads the list first: a move that ran out of time may have
    been done by Jellyfin after all. Stops when the title is in front, gone from
    the list, or when something else is in front now (a newer title, a rebuild)."""
    def ours(e):
        return e.get("Id") == item_id or (is_series and e.get("SeriesId") == item_id)

    with _playlist_refresh_lock:
        try:
            entries = jf.get_playlist_items(playlist_id)
        except Exception as e:
            logger.warning(f"[SmartLists] Could not read '{name}' to move {item_id} to the front: {e}")
            entries = None
        if entries is None:
            return _move_later(jf, playlist_id, name, item_id, is_series, front_before, user_id, attempt)
        mine = [e for e in entries if ours(e)]
        if not mine:
            return
        if ours(entries[0]):
            logger.info(f"[SmartLists] {item_id} is in front of '{name}' now")
            return
        if entries[0].get("PlaylistItemId") != front_before:
            logger.info(f"[SmartLists] Not moving {item_id} to the front of '{name}': something else went in front since")
            return
        entry_id = mine[-1].get("PlaylistItemId")
        try:
            moved = bool(entry_id) and jf.move_playlist_item(playlist_id, entry_id, 0)
        except Exception as e:
            logger.warning(f"[SmartLists] Move of {item_id} in '{name}' failed: {e}")
            moved = False
        if not moved:
            return _move_later(jf, playlist_id, name, item_id, is_series, front_before, user_id, attempt)
        logger.info(f"[SmartLists] Moved item to front of '{name}' (DateCreated sort, try {attempt + 1})")
        bump_playlist_version()
    from models.database import SessionLocal
    db = SessionLocal()
    try:
        _notify_jellyfin_plugin(db, db.get(TentacleUser, user_id))
    except Exception as e:
        logger.warning(f"[SmartLists] Could not tell the plugin '{name}' changed: {e}")
    finally:
        db.close()


def _who_asked_for(db: Session, jellyfin_item_id: str, media_type: str) -> set:
    """Ids of the people whose download request this item is."""
    model = Movie if media_type == "movie" else Series
    return {uid for (uid,) in db.query(DownloadRequest.user_id)
            .join(model, model.tmdb_id == DownloadRequest.tmdb_id)
            .filter(model.jellyfin_item_id == jellyfin_item_id, DownloadRequest.media_type == media_type).all()}
