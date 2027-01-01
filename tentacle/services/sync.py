"""
Tentacle - Sync Engine
Core sync logic for VOD content.
Replaces xtream_to_jellyfin.py as a proper service.
"""

import os
import re
import zlib
import shutil
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple
import requests

from sqlalchemy.orm import Session

from models.database import (
    Provider, ProviderCategory, Movie, Series,
    SyncRun, CategorySnapshot, Duplicate, get_setting, set_setting, log_deletion,
    get_recently_added_days,
)
from services.tmdb import TMDBService, label_names_film
from services.nfo import write_movie_nfo, write_series_nfo, make_folder_name, vod_folder_name, fit_file_stem
from services.cleaner import clean_title
from services.m3u_parser import episode_from_title, container_from_url
from services.duplicates import delete_vod_files, convert_record_to_downloaded
from services.media_files import delete_movie_files, delete_series_files, _delete_subtitles, MEDIA_SUFFIXES
from services.one_series import season_dir_for, season_folders, stream_file_of
from services.tagger import compute_tags, get_list_tags_for_tmdb_id, apply_tag_rules, imdb_score
from services.exceptions import (ProviderConnectionError, ProviderDataError, ProviderRefusedError,
                                 SyncCancelledError, SyncError, TMDBConnectionError)
from services.xtream_client import RequestGuard, pacing_is_virtual, quote_cred, retry_after_seconds

logger = logging.getLogger(__name__)

MIN_DISK_SPACE_MB = 500
WARN_DISK_SPACE_MB = 2000
DISK_CHECK_INTERVAL = 50  # Check every N items

# Sentinel offset for synthetic (no-TMDB-match) negative tmdb_ids.
# Each provider gets a 1-billion-wide block so a large Xtream stream_id can
# never collide with another provider's range (modern stream_ids can exceed
# the old 10M window). Keep this large enough that stream_id never overflows
# into the next provider's block.
NEGATIVE_ID_BLOCK = 1_000_000_000


# Ownership for created VOD files/dirs (linuxserver-style PUID/PGID).
# Tentacle runs as root; on a hybrid show (VOD .strm + Sonarr downloads in one
# folder) whichever container creates a season folder FIRST owns it. When
# Tentacle wins that race — a new season hits VOD before Sonarr grabs anything —
# the folder is root-owned and Sonarr can no longer write into it. Setting
# PUID/PGID to Sonarr's user hands ownership over at creation time. Unset =
# a created path takes its parent folder's owner (see chown_path).
VOD_PUID = os.environ.get("PUID")
VOD_PGID = os.environ.get("PGID")


def chown_path(path) -> None:
    """Best-effort chown of a path Tentacle just created.

    To PUID/PGID when set. Without them, a path root created takes the owner
    of the folder it was created in (#239): library roots belong to the media
    user Sonarr/Radarr run as, and a root-owned season folder made Sonarr's
    imports into it fail with "permission denied" weeks later. Nothing
    changes under a root-owned folder, or when Tentacle doesn't run as root.
    The chown never follows a symlink (a link is skipped; one swapped in
    between the check and the chown changes only the link itself), so what a
    link points at is never re-owned. A real folder reached through a
    symlinked show folder is library content and is handed over as usual.

    A path that has its owner already is left alone: a chown to the same owner
    is a change to the file system all the same, and Jellyfin watches for those.
    The nightly sync comes here for every season folder of every show, and
    Jellyfin refreshed each of them (19,000 in one night).
    """
    try:
        if os.path.islink(path):
            return
        if VOD_PUID is not None:
            owner, now = (int(VOD_PUID), int(VOD_PGID or VOD_PUID)), os.lstat(path)
            if (now.st_uid, now.st_gid) != owner:
                os.chown(path, *owner, follow_symlinks=False)
            return
        if not hasattr(os, "geteuid") or os.geteuid() != 0:
            return
        parent = os.stat(os.path.dirname(os.path.abspath(str(path))))
        if (parent.st_uid, parent.st_gid) == (0, 0):
            return
        if (os.lstat(path).st_uid, os.lstat(path).st_gid) == (0, 0):
            os.chown(path, parent.st_uid, parent.st_gid, follow_symlinks=False)
    except (OSError, ValueError) as e:
        logger.debug(f"chown_path failed for {path}: {e}")


_VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm", ".mov", ".wmv"}


def repair_hybrid_ownership(db) -> list:
    """Nightly repair for the ownership race on EXISTING hybrid shows (Series
    rows with sonarr_path set): chown the show dir, its season dirs, and any
    real video files not owned by PUID. Narrow on purpose — only hybrid shows
    are ever written to by Sonarr, so the huge pure-VOD catalog is never
    walked. It skips a symlinked show folder and symlinked season folders (the
    video files behind them are not re-owned; season folders reached through
    a symlinked show folder are still handed over when the sync writes into
    them). No-op when PUID is unset."""
    if VOD_PUID is None:
        return []
    from models.database import Series as _Series
    uid = int(VOD_PUID)
    fixed = []
    hybrids = db.query(_Series).filter(_Series.sonarr_path.isnot(None),
                                       _Series.strm_path.isnot(None)).all()
    for s in hybrids:
        show_dir = Path(s.strm_path)
        if not show_dir.is_dir() or show_dir.is_symlink():
            continue
        targets = [show_dir] + [d for d in show_dir.iterdir() if d.is_dir() and not d.is_symlink()]
        for d in targets:
            try:
                changed = False
                if d.stat().st_uid != uid:
                    chown_path(d)
                    changed = True
                if d.is_dir():
                    for f in d.iterdir():
                        if f.suffix.lower() in _VIDEO_EXTS and f.is_file() and f.stat().st_uid != uid:
                            chown_path(f)
                            changed = True
                if changed:
                    fixed.append(str(d.relative_to(show_dir.parent)))
            except OSError as e:
                logger.warning(f"[Ownership repair] could not fix {d}: {e}")
    if fixed:
        logger.info(f"[Ownership repair] fixed ownership on: {fixed}")
    return fixed


def check_disk_space(path: Path) -> int:
    """Check available disk space in MB. Returns available MB."""
    try:
        usage = shutil.disk_usage(path)
        return usage.free // (1024 * 1024)
    except OSError:
        return -1  # Can't check, skip


def _check_disk_before_sync(path: Path):
    """Raise SyncError if disk space is critically low before sync starts."""
    available_mb = check_disk_space(path)
    if available_mb == -1:
        return
    if available_mb < MIN_DISK_SPACE_MB:
        raise SyncError(
            f"Insufficient disk space: only {available_mb} MB available on {path}. "
            f"Free up space before syncing."
        )
    if available_mb < WARN_DISK_SPACE_MB:
        logger.warning(f"Low disk space: {available_mb} MB available on {path}")


def _check_disk_during_sync(path: Path):
    """Raise SyncCancelledError if disk space drops critically low during sync."""
    available_mb = check_disk_space(path)
    if available_mb == -1:
        return
    if available_mb < MIN_DISK_SPACE_MB:
        raise SyncCancelledError(f"Sync stopped: disk full ({available_mb} MB remaining on {path})")
    if available_mb < WARN_DISK_SPACE_MB:
        logger.warning(f"Low disk space: {available_mb} MB available on {path}")

XTREAM_HEADERS = {"User-Agent": "TiviMate/4.7.0 (Linux; Android 12)"}


# ── Xtream API ─────────────────────────────────────────────────────────────

class XtreamClient:
    def __init__(self, provider: Provider):
        self.base = (f"{provider.server_url.rstrip('/')}/player_api.php"
                     f"?username={quote_cred(provider.username)}&password={quote_cred(provider.password)}")
        self.server = provider.server_url.rstrip('/')
        self.username = provider.username
        self.password = provider.password
        self.session = requests.Session()
        self.session.headers.update(XTREAM_HEADERS)
        # requests ignores a `timeout` attribute on a Session; it has to be
        # passed per call. Without it a stalled panel hung the sync for ever.
        # (connect, read): a large category can take a slow panel well over
        # 30 s before its first byte; a stalled one must still not hang the
        # nightly sync for ever.
        self.timeout = (15, 180)
        # A services.provider_activity.JobPause when the sync must stand
        # aside for live TV / a recording. It is called at CATEGORY
        # boundaries, never between calls inside one, because a category's
        # writes are committed once at its end: pausing with writes pending
        # would hold the SQLite lock for as long as the pause lasts, and every
        # other write in Tentacle (webhooks, settings) would fail meanwhile.
        self.job_pause = None
        self.provider_id = getattr(provider, "id", None)
        # A services.vod_tokens.Links when VOD is served through Tentacle
        # (setting `vod_via_tentacle_enabled`): the .strm files then point
        # at Tentacle's /api/vod route instead of at the provider.
        self.vod_links = None
        # Paces the API requests and stops them once the provider refuses
        # this server (#149): a refused sync went on asking for every
        # category and series left, and the block lasted longer.
        self.guard = RequestGuard()
        # Spaces the category listings out, and waits before asking again
        # when the provider holds back (see _read_category).
        self.pacer = ListingPacer()

    def _request(self, url: str):
        self.guard.before()
        r = self.session.get(url, timeout=self.timeout)
        self.guard.after(getattr(r, "status_code", None))
        return r

    def _get(self, action: str, extra: str = "") -> list:
        try:
            r = self._request(f"{self.base}&action={action}{extra}")
            r.raise_for_status()
            try:
                data = r.json()
            except ValueError:
                # A login/Cloudflare page or a cut-off body, with status 200 (#267)
                body = (getattr(r, "text", "") or "").lstrip()[:200].lower()
                if body.startswith("<") or "html" in body:
                    raise ProviderDataError("the provider returned a web page instead of data "
                                            "(check the server URL and the account)")
                raise ProviderDataError("the provider's answer was not valid data")
            if isinstance(data, dict):
                user_info = data.get("user_info")
                if isinstance(user_info, dict) and not user_info.get("auth", 1):
                    # The panel refused the login (a wrong or expired account) and
                    # answers every action like this. Read as [] it looked like an
                    # emptied category: after EMPTY_CATEGORY_STRIKES nights the run
                    # was "completed" with no message again (#267).
                    raise ProviderDataError("the provider refused the login: check the account and its expiry")
            return data if isinstance(data, list) else []
        except requests.ConnectionError as e:
            raise ProviderConnectionError(self.username, str(e))

    def get_vod_streams(self, category_id: str) -> list:
        return _usable_entries(self._get(f"get_vod_streams&category_id={category_id}"), "stream_id", category_id)

    def get_series_list(self, category_id: str) -> list:
        return _usable_entries(self._get(f"get_series&category_id={category_id}"), "series_id", category_id)

    def get_series_info(self, series_id: str) -> dict:
        r = self._request(f"{self.base}&action=get_series_info&series_id={series_id}")
        r.raise_for_status()
        return r.json()

    def movie_stream_url(self, stream_id, container="mp4") -> str:
        if self.vod_links is not None:
            return self.vod_links.movie(stream_id, container)
        return f"{self.server}/movie/{quote_cred(self.username)}/{quote_cred(self.password)}/{stream_id}.{container}"

    def episode_stream_url(self, episode_id, container="mp4") -> str:
        if self.vod_links is not None:
            return self.vod_links.episode(episode_id, container)
        return f"{self.server}/series/{quote_cred(self.username)}/{quote_cred(self.password)}/{episode_id}.{container}"


def _panel_id(value):
    """A panel's id (12, "12", 12.0) as it goes into a link, or None when it is not one."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str):
        value = value.strip()
    return value if re.fullmatch(r"[0-9]+", str(value)) else None


def _container_of(item: dict) -> str:
    """A film's or episode's file type; "mp4" when the panel gives none or null."""
    return str(item.get("container_extension") or "").strip(". ") or "mp4"


def _usable_entries(items: list, id_key: str, category_id="") -> list:
    """A panel's listing without the entries nothing can play (not an object, no
    numeric id), and with names as text. One such entry failed the whole run:
    no film and no show of any category after it was imported."""
    usable = []
    for item in items:
        number = _panel_id(item.get(id_key)) if isinstance(item, dict) else None
        if number is None:
            continue
        item[id_key] = number
        name = item.get("name")
        # A panel may send 1917 as a number, or half of a cut emoji
        item["name"] = str("" if name is None else name).encode("utf-8", "replace").decode("utf-8")
        if id_key == "stream_id":
            item["container_extension"] = _container_of(item)
        usable.append(item)
    if len(usable) < len(items):
        logger.warning(f"[Sync] Category {category_id}: {len(items) - len(usable)} of {len(items)} "
                       f"entries skipped: the provider gave them no usable {id_key}")
    return usable


def vod_links_for(db: Session, provider: Provider):
    """The Links the sync client writes .strm files with, or None for direct
    provider URLs. Needs VOD through Tentacle on (the default) and Tentacle's
    own address as players reach it (vod_base_url_for). An M3U provider's
    client uses it only for the films of its own panel login (M3UClient._link)."""
    from routers.vod import vod_enabled
    from services import vod_tokens
    if not vod_enabled(db):
        return None
    base = vod_base_url_for(db)
    if not base:
        return None
    return vod_tokens.Links(base, vod_tokens.token_secret(db), provider.id)


def _player_unreachable(url: str) -> str:
    """Why players could not use this address, or "" when they might: no
    host, a loopback address, or a one-word name (a container name like
    "tentacle" resolves inside Docker, not on the TV)."""
    import ipaddress
    from urllib.parse import urlparse
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return "not an address"
    if parsed.scheme not in ("http", "https") or not host:
        return "not an http address"
    try:
        if ipaddress.ip_address(host).is_loopback:
            return "a loopback address"
        return ""
    except ValueError:
        pass
    if host == "localhost" or "." not in host:
        return "a local name only this machine or its containers know"
    return ""


def vod_base_url_for(db: Session) -> str:
    """The address written into .strm files that play through Tentacle, or ""
    for direct provider links. Every film and episode depends on it, so an
    address is used only when it is safe:
      - `vod_base_url` as saved (the admin's, or one worked out before);
      - else the Jellyfin plugin's TentacleUrl (how Jellyfin already reaches
        Tentacle), then the YouTube page's saved Tentacle address: the first
        that players can resolve and that answers as Tentacle with no login
        in front (services.youtube.sync.check_base_url) is saved as
        `vod_base_url`, so the files never flip between addresses;
      - else "" and a warning saying why: direct links stay."""
    saved = (get_setting(db, "vod_base_url", "") or "").strip().rstrip("/")
    if saved:
        return saved
    from services.youtube.sync import check_base_url, plugin_tentacle_url
    tried = []
    seen = set()
    for source, url in (("the Jellyfin plugin's Tentacle address", lambda: plugin_tentacle_url(db)),
                        ("the YouTube Tentacle address", lambda: get_setting(db, "youtube_base_url", ""))):
        url = (url() or "").strip().rstrip("/")
        if not url or url in seen:
            continue
        seen.add(url)
        why = _player_unreachable(url)
        if not why:
            probe = check_base_url(url, timeout=5)
            if probe.get("ok"):
                set_setting(db, "vod_base_url", url)
                logger.info(f"[Sync] VOD streams through Tentacle at {url} ({source})")
                return url
            why = probe.get("detail") or "it did not answer as Tentacle"
        tried.append(f"{source} {url}: {why}")
    logger.warning("[Sync] VOD keeps direct provider links: Tentacle's address for players is not known "
                   + ("(" + "; ".join(tried) + ")" if tried else
                      "(no Jellyfin plugin address and no YouTube Tentacle address)")
                   + ". Set vod_base_url to the address Jellyfin reaches Tentacle at.")
    return ""


WAITING_FOR_LIVE_TV = "Waiting for live TV / a recording to finish before continuing"


def _pause_between_categories(client, db: Session, progress_callback=None, phase: str = "",
                              category: str = "", stats: dict = None) -> None:
    """Stand aside for live TV / a recording, with nothing left uncommitted.
    A sync started from the dashboard says on screen why it is not moving."""
    pause = getattr(client, "job_pause", None)
    if pause is None:
        return
    db.commit()
    if progress_callback and pause.would_wait():
        progress_callback(phase, category, stats or {}, item_title=WAITING_FOR_LIVE_TV, item_pos=0, item_total=0)
    cancel_check = getattr(pause, "cancel_check", None)
    if not pause() and cancel_check and cancel_check():
        # Cancelled while waiting: stop here, not after another category's
        # provider calls and TMDB lookups.
        raise SyncCancelledError("Sync cancelled while waiting for live TV to finish")


# One provider's VOD sync at a time (#446). A category's new rows are
# committed once, at its end, so a second provider's sync running alongside
# could not see them: both wrote the same "Title (Year).strm" (the last write
# won) and both added the row, and the second commit failed on
# UNIQUE(tmdb_id), leaving its files with no row. A sync now waits for the
# one running and then finds its rows (a duplicate, a priority takeover), as
# if the two had run one after the other.
_vod_sync_lock = threading.Lock()
_vod_sync_holder = None   # name of the provider whose sync holds the lock
VOD_SYNC_POLL_SECONDS = 1.0


def _wait_for_vod_sync_turn(provider: Provider, run: SyncRun, db: Session, progress_callback=None,
                            cancel_check=None, phase: str = "movies") -> None:
    """Take _vod_sync_lock; meanwhile say on screen whose sync it waits for,
    stay cancellable, and book the wait to the run so the status route does
    not call it stuck."""
    global _vod_sync_holder
    if not _vod_sync_lock.acquire(blocking=False):
        db.commit()   # nothing open while waiting; the queries after it see the other sync's rows
        from services.provider_activity import booked_wait
        shown = None
        with booked_wait(run.id):
            while True:
                holder = _vod_sync_holder or "another provider"
                if holder != shown:
                    shown = holder
                    logger.info(f"Sync of {provider.name} waits for {holder}'s sync to finish")
                    if progress_callback:
                        progress_callback(phase, "", {}, item_title=f"Waiting for {holder}'s sync to finish",
                                          item_pos=0, item_total=0)
                if _vod_sync_lock.acquire(timeout=VOD_SYNC_POLL_SECONDS):
                    break
                if cancel_check and cancel_check():
                    raise SyncCancelledError("Sync cancelled while waiting for another provider's sync to finish")
    _vod_sync_holder = provider.name


def _release_vod_sync_turn() -> None:
    global _vod_sync_holder
    _vod_sync_holder = None
    _vod_sync_lock.release()


def _direct_stream_res(prefix: str = ""):
    """A direct Xtream stream URL: scheme://host[:port]<prefix>/movie|series/<u>/<p>/<id>.<ext>,
    where <prefix> is the path of the provider's own server_url (usually
    empty). Anything else -- a proxy that puts the provider's path under
    its own prefix -- is not one. The second pattern finds such a URL
    carried inside another one (a resume proxy's `?d=`)."""
    p = re.escape(prefix.rstrip("/"))
    return (re.compile(rf"(?i)^https?://([^/:?#]+)(?::\d+)?{p}/(movie|series)/[^/?#]+/[^/?#]+/(\d+)\.[a-z0-9]+$"),
            re.compile(rf"(?i)https?://([^/:?#&]+)(?::\d+)?{p}/(movie|series)/[^/?#&]+/[^/?#&]+/(\d+)\.[a-z0-9]+"))


def _direct_ref(url_text: str, embedded: bool = False, prefix: str = ""):
    """(host, kind, id) of a direct Xtream URL; with `embedded`, also of one
    carried URL-encoded inside another URL."""
    from urllib.parse import unquote
    direct, carried = _direct_stream_res(prefix)
    m = direct.match(url_text or "")
    if m is None and embedded:
        m = carried.search(unquote(url_text or "")) if "%2F" in (url_text or "").upper() else None
    return (m.group(1).lower(), m.group(2).lower(), int(m.group(3))) if m else None


def _strm_is_blank(strm_file: Path) -> bool:
    """An existing .strm with no address in it (0 bytes or whitespace): what a
    write cut short leaves (#283). Rewritten for any provider type, M3U too."""
    try:
        return strm_file.stat().st_size < 64 and not strm_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False


def _write_strm(strm_file: Path, url: str) -> None:
    """Write a .strm through a hidden temp file and a rename, so a write cut
    short (disk full, the container stopped, a power loss) leaves the old file
    whole instead of an empty one nothing repaired (#283). An existing file's
    owner and mode carry over; the caller still runs chown_path."""
    import uuid
    # A short name: the .strm's own can already be at the 255-byte limit
    tmp = strm_file.with_name(f".tentacle-{uuid.uuid4().hex[:12]}.tmp")
    try:
        tmp.write_text(url, encoding="utf-8")
        try:
            st = os.stat(strm_file)
        except OSError:
            st = None
        if st is not None:
            try:
                os.chmod(tmp, st.st_mode & 0o7777)
                os.chown(tmp, st.st_uid, st.st_gid, follow_symlinks=False)
            except OSError:
                pass  # not ours to give away (no root): the file is still written
        os.replace(tmp, strm_file)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _strm_needs_rewrite(strm_file: Path, expected: str, client) -> bool:
    """An existing .strm is rewritten only when it plays the SAME stream of
    THIS Xtream provider as the sync would write today, in a different form:
      - switching to or from Tentacle's VOD route (vod_via_tentacle_enabled),
        including a file that wraps the provider URL in a resume proxy
        (URL-encoded), when moving TO Tentacle's route;
      - the provider's own URL with changed credentials, scheme, port or
        container extension;
      - the same stream with this provider's own login on another host: the
        provider moved, and its new address was saved before a save rewrote
        the files (#142; services/provider_relink.py does it at the save);
      - a blank file, or one holding only the start of today's address: a
        write cut short (#283, #629).
    Everything else is left alone: another stream id (a title listed twice
    would otherwise flip every night), another host with another login, a
    proxy of somebody's own, and M3U providers (their playlist URLs may
    rotate tokens or hosts on every fetch), except while a save that moved
    their playlist is pending (client.repoint_all, #149): then any listed
    file that plays another address follows the playlist."""
    if not isinstance(client, XtreamClient):
        if not expected:
            return False
        try:
            current = strm_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return False
        if getattr(client, "repoint_all", False):
            return current != expected
        # The same film of the provider's own panel, to or from Tentacle's
        # VOD route (M3UClient._link)
        have = _m3u_stream_of(current, client)
        return current != expected and have is not None and have == _m3u_stream_of(expected, client)
    try:
        current = strm_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False
    if not current:
        return True   # 0 bytes / blank: a write cut short, never a link of anyone's (#283)
    if current == expected:
        return False
    if expected.startswith(current):
        return True   # a strict prefix of today's address: a write cut short, never a link of anyone's (#629)
    # A file written before the login was percent-encoded (#529): a '#', '?' or
    # '/' in it broke the URL. Read it in today's form, so the checks below
    # repair it when it plays this stream and leave it alone when not.
    raw_user, raw_pass = getattr(client, "username", "") or "", getattr(client, "password", "") or ""
    old_login, new_login = f"/{raw_user}/{raw_pass}/", f"/{quote_cred(raw_user)}/{quote_cred(raw_pass)}/"
    if (raw_user or raw_pass) and old_login != new_login and old_login in current:
        current = current.replace(old_login, new_login, 1)
    from urllib.parse import urlparse
    from services import vod_tokens
    provider_host = (urlparse(client.server).hostname or "").lower()
    prefix = urlparse(client.server).path or ""
    if not provider_host:
        return False

    def ours(url_text):
        """(kind, id) of a Tentacle VOD link for THIS provider, else None."""
        m = vod_tokens._TOKEN_URL.search(url_text or "")
        if m is None or int(m.group(2)) != getattr(client, "provider_id", None):
            return None
        return m.group(1), int(m.group(3))

    def moved(url_text):
        """(kind, id) of a direct URL with this provider's login on another host."""
        m = _MOVED_RE.match(url_text or "")
        if (m is None or not (raw_user or raw_pass) or m.group(1).lower() == provider_host
                or f"/{m.group(3)}/{m.group(4)}/" != new_login):
            return None
        return m.group(2).lower(), int(m.group(5))
    want = ours(expected)
    if want is not None:                                   # moving TO Tentacle's route
        have = ours(current)
        if have is not None:
            return have == want                            # new secret / address
        ref = _direct_ref(current, embedded=True, prefix=prefix)
        return (ref is not None and ref == (provider_host, want[0], want[1])) or moved(current) == want
    exp = _direct_ref(expected, prefix=prefix)
    if exp is None:
        return False
    have = ours(current)
    if have is not None:                                   # moving back to direct
        return have == (exp[1], exp[2])
    if moved(current) == (exp[1], exp[2]):
        return True                                        # the provider moved
    ref = _direct_ref(current, prefix=prefix)
    return ref is not None and ref == exp and exp[0] == provider_host


def _m3u_stream_of(url_text: str, client):
    """(kind, panel stream id) of a .strm address that plays a film or episode
    of an M3U provider's own panel login: Tentacle's VOD link for this
    provider, or the panel's direct URL. Else None."""
    from urllib.parse import unquote
    from services import vod_tokens
    from services.m3u_parser import panel_link
    m = vod_tokens._TOKEN_URL.search(url_text or "")
    if m is not None:
        return (m.group(1), int(m.group(3))) if int(m.group(2)) == getattr(client, "provider_id", None) else None
    link = panel_link(url_text or "")
    p = getattr(client, "provider", None)
    if (link is None or link.kind not in ("movie", "series") or p is None or not p.server_url
            or (link.base, unquote(link.user), unquote(link.pw)) != (p.server_url, p.username, p.password)):
        return None
    return link.kind, int(link.stream_id)


# A direct Xtream stream URL without a path prefix: host, kind, user,
# password, stream id (_strm_needs_rewrite, a provider that moved).
_MOVED_RE = re.compile(r"(?i)^https?://([^/:?#]+)(?::\d+)?/(movie|series)/([^/?#]+)/([^/?#]+)/(\d+)\.[a-z0-9]+$")


# A direct Xtream stream URL, for its host and username.
_XTREAM_ACCOUNT_RE = re.compile(
    r"(?i)^https?://([^/:?#]+)(?::\d+)?(?:/[^?#]*?)?/(?:movie|series)/([^/?#]+)/[^/?#]+/\d+\.[a-z0-9]+$")


def _note_other_providers(client, provider: Provider, db: Session) -> None:
    """Tell the client which provider ids and Xtream accounts are someone
    else's, for _strm_plays_other_provider."""
    from urllib.parse import urlparse
    own = ((urlparse(provider.server_url or "").hostname or "").lower(), provider.username or "")
    ids, accounts = set(), set()
    for other in db.query(Provider).filter(Provider.id != provider.id).all():
        ids.add(other.id)
        account = ((urlparse(other.server_url or "").hostname or "").lower(), other.username or "")
        if account[0] and account[1] and account != own:
            accounts.add(account)
    client.other_providers = {"ids": ids, "accounts": accounts}


def _strm_plays_other_provider(strm_file: Path, client) -> bool:
    """True only on positive evidence that an existing .strm plays ANOTHER
    configured provider: a Tentacle VOD link naming another provider id, or a
    direct Xtream URL on another provider's host and account.

    A title a higher-priority provider takes over keeps its row but its file
    still played the lower-priority provider, and _strm_needs_rewrite never
    rewrites a file that plays a different stream: when the backup provider
    expired, the title stopped playing (#154). This heals those files, the
    ones taken over before this fix included. A hand-made or proxy URL, or
    one of this provider's own, is left alone."""
    others = getattr(client, "other_providers", None)
    if not others:
        return False
    try:
        current = strm_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False
    from urllib.parse import unquote
    from services import vod_tokens
    m = vod_tokens._TOKEN_URL.search(current)
    if m:
        return int(m.group(2)) in others["ids"]
    m = _XTREAM_ACCOUNT_RE.match(current)
    # The URL carries the username percent-encoded (#529), the accounts as typed
    return bool(m) and (m.group(1).lower(), unquote(m.group(2))) in others["accounts"]


# ── M3U provider support ─────────────────────────────────────────────────
# An M3U playlist has no categories/streams API — it's a flat list. M3UClient
# parses it once and exposes the SAME interface as XtreamClient so the entire
# VOD sync pipeline (_sync_movies / _sync_series) works unchanged. Movies vs
# series are classified by URL path (/movie/ vs /series/) and SxxExx markers in
# the title; the M3U group-title is used as the category.

# Stable positive id from a string, kept < NEGATIVE_ID_BLOCK so the synthetic
# negative tmdb_id math (require_tmdb=False) can't overflow into other providers.
def _m3u_id(s: str) -> int:
    return zlib.crc32(s.encode("utf-8", "ignore")) % NEGATIVE_ID_BLOCK


class M3UClient:
    """XtreamClient-compatible adapter backed by a parsed M3U playlist."""

    def __init__(self, provider: Provider, db: Session = None):
        self.provider = provider
        self.db = db                   # set: what the playlist says is kept (m3u_source.learn)
        self.provider_id = getattr(provider, "id", None)
        self.vod_links = None          # Tentacle's VOD route for the panel's films (vod_links_for)
        self._loaded = False
        self.playlist = None
        self._movies: dict = {}        # group-title -> [stream dict]
        self._series: dict = {}        # group-title -> { show -> { season(str) -> [ep dict] } }
        self._series_info: dict = {}   # series_id -> {"episodes": {season: [ep dict]}}
        self._urls: dict = {}          # stream_id / ep_id -> direct url
        self.live_count = 0
        self.unplaced_episodes = 0

    def _load(self):
        if self._loaded:
            return
        from services import m3u_source
        try:
            playlist = m3u_source.read(self.provider)
        except Exception as e:
            raise ProviderConnectionError(self.provider.name, str(e))
        self.playlist = playlist
        if self.db is not None:
            m3u_source.learn(self.db, self.provider, playlist)

        for e, kind in zip(playlist.entries, playlist.kinds):
            url = (e.get("stream_url") or "").strip()
            name = (e.get("name") or "").strip()
            if not url or not name:
                continue
            if kind == "live":
                # A channel: Live TV's, never a film (#M3U lists both)
                self.live_count += 1
                continue
            group = (e.get("group_title") or "").strip() or "Uncategorized"
            container = container_from_url(url)
            if kind == "series":
                ep = episode_from_title(name)
                if not ep:
                    self.unplaced_episodes += 1
                    continue  # an episode with no SxxExx in its name: no season or number to file it under
                show, season, epnum = ep
                if not show:
                    show = name
                ep_id = _m3u_id(url)
                self._urls[ep_id] = url
                seasons = self._series.setdefault(group, {}).setdefault(show, {})
                seasons.setdefault(str(season), []).append(
                    {"id": ep_id, "episode_num": epnum, "container_extension": container}
                )
            else:
                sid = _m3u_id(url)
                self._urls[sid] = url
                self._movies.setdefault(group, []).append({
                    "stream_id": sid, "name": name, "category_id": group,
                    "container_extension": container, "stream_icon": e.get("logo_url") or "",
                })

        if self.unplaced_episodes:
            logger.info(f"[M3U] {self.provider.name}: {self.unplaced_episodes} episode(s) skipped: "
                        f"no season and episode number (S01E02) in their names")
        for group, shows in self._series.items():
            for show, seasons in shows.items():
                self._series_info[_m3u_id(f"{group}|{show}")] = {"episodes": seasons}
        self._loaded = True

    # ── Category discovery (fetch-categories) ──
    def get_vod_categories(self) -> list:
        self._load()
        return [{"category_id": g, "category_name": g} for g in sorted(self._movies)]

    def get_series_categories(self) -> list:
        self._load()
        return [{"category_id": g, "category_name": g} for g in sorted(self._series)]

    def vod_counts(self) -> dict:
        self._load()
        return {g: len(v) for g, v in self._movies.items()}

    def series_counts(self) -> dict:
        self._load()
        return {g: len(shows) for g, shows in self._series.items()}

    # ── XtreamClient-compatible interface used by _sync_movies / _sync_series ──
    def get_vod_streams(self, category_id: str) -> list:
        self._load()
        return list(self._movies.get(category_id, []))

    def get_series_list(self, category_id: str) -> list:
        self._load()
        shows = self._series.get(category_id, {})
        return [
            {"series_id": _m3u_id(f"{category_id}|{show}"), "name": show,
             "category_id": category_id, "cover": ""}
            for show in sorted(shows)
        ]

    def get_series_info(self, series_id) -> dict:
        self._load()
        try:
            return self._series_info.get(int(series_id), {"episodes": {}})
        except (TypeError, ValueError):
            return {"episodes": {}}

    def _link(self, key) -> str:
        """The .strm address for one entry: Tentacle's VOD route when the
        entry is a film or episode of the provider's own panel login (the
        relay rebuilds exactly this URL from server_url, username, password),
        else the playlist's URL as listed."""
        try:
            url = self._urls.get(int(key), "")
        except (TypeError, ValueError):
            return ""
        if not url or self.vod_links is None:
            return url
        from urllib.parse import unquote
        from services.m3u_parser import panel_link
        link = panel_link(url)
        p = self.provider
        if (link is None or link.kind not in ("movie", "series") or not p.server_url
                or (link.base, unquote(link.user), unquote(link.pw)) != (p.server_url, p.username, p.password)):
            return url
        if link.kind == "series":
            return self.vod_links.episode(int(link.stream_id), link.ext)
        return self.vod_links.movie(int(link.stream_id), link.ext)

    def movie_stream_url(self, stream_id, container="mp4") -> str:
        return self._link(stream_id)

    def episode_stream_url(self, episode_id, container="mp4") -> str:
        return self._link(episode_id)


def _unhidden(name: str) -> str:
    return name.lstrip(". ")


def unhide_vod_paths(db: Session) -> int:
    """Move VOD titles written under a dot-prefixed name to a visible one.

    Jellyfin never scans a path matching `**/.*`, so these titles were on disk
    but missing from the library. Renames the folder and every file in it
    whose name starts with the old stem, then updates the stored paths. Skips
    a title when the target name is already taken rather than merging folders.
    Returns the number of titles moved.
    """
    moved = 0
    for Model in (Movie, Series):
        rows = db.query(Model).filter(Model.source.like("provider_%"),
                                      Model.strm_path.isnot(None)).all()
        for row in rows:
            strm = Path(row.strm_path)
            folder = strm if Model is Series else strm.parent
            if not folder.name.startswith("."):
                continue
            new_folder = folder.with_name(_unhidden(folder.name))
            if not _unhidden(folder.name) or new_folder.exists() or not folder.is_dir():
                continue
            old_stem = folder.name
            folder.rename(new_folder)
            for f in list(new_folder.rglob("*")):
                if f.is_file() and f.name.startswith(old_stem):
                    f.rename(f.with_name(_unhidden(old_stem) + f.name[len(old_stem):]))
            def _fix(p):
                if not p:
                    return p
                p = Path(p)
                rel = p.relative_to(folder) if p != folder else None
                if rel is None:
                    return str(new_folder)
                parts = list(rel.parts)
                if parts and parts[-1].startswith(old_stem):
                    parts[-1] = _unhidden(old_stem) + parts[-1][len(old_stem):]
                return str(new_folder.joinpath(*parts))
            row.strm_path = _fix(row.strm_path)
            row.nfo_path = _fix(row.nfo_path) if row.nfo_path and Path(row.nfo_path).is_relative_to(folder) else row.nfo_path
            row.jellyfin_item_id = None
            moved += 1
            logger.info(f"Moved hidden VOD folder so Jellyfin can see it: {folder.name} -> {new_folder.name}")
    if moved:
        db.commit()
    return moved


def make_provider_client(provider: Provider):
    """Return the right VOD client for a provider based on provider_type."""
    if (provider.provider_type or "xtream") in ("m3u_url", "m3u_file"):
        return M3UClient(provider)
    return XtreamClient(provider)


# ── Tag Merging ──────────────────────────────────────────────────────────

def _merge_source_tag(tmdb_id: int, media_type: str, source_tag: str, provider_id: int, db: Session):
    """
    When a movie/series already exists but appears in another category,
    merge the new category's source tag into the existing record's tags.
    Also updates the NFO file if it exists.
    """
    if not source_tag:
        return

    type_label = "Movies" if media_type == "movie" else "TV"
    new_tag = f"{source_tag} {type_label}"

    Model = Movie if media_type == "movie" else Series
    record = db.query(Model).filter(
        Model.tmdb_id == tmdb_id,
        Model.provider_id == provider_id
    ).first()

    if not record:
        return

    # A copy: appending to the loaded list changed the value SQLAlchemy
    # compares against too, so the assignment below looked like no change and
    # the tag was never written for a title already in the DB.
    tags = list(record.tags or [])
    if new_tag in tags:
        return

    tags.append(new_tag)
    record.tags = tags
    record.date_updated = datetime.utcnow()

    # Update NFO file with new tags
    nfo_path = record.nfo_path
    if nfo_path:
        try:
            from pathlib import Path
            nfo_file = Path(nfo_path)
            if nfo_file.exists():
                content = nfo_file.read_text(encoding='utf-8')
                if f"<tag>{new_tag}</tag>" not in content:
                    # Insert new tag before closing </movie> or </tvshow>
                    for closing_tag in ['</movie>', '</tvshow>']:
                        if closing_tag in content:
                            content = content.replace(
                                closing_tag,
                                f"    <tag>{new_tag}</tag>\n{closing_tag}"
                            )
                            nfo_file.write_text(content, encoding='utf-8')
                            break
        except Exception:
            pass  # NFO update is best-effort


def _our_episode_id(strm_file: Path, client) -> Optional[int]:
    """The episode id this .strm plays when it is an episode of THIS Xtream
    provider, else None. Not for M3U (its ids are made from the URL) or a
    link that is not ours."""
    if not isinstance(client, XtreamClient):
        return None
    try:
        current = strm_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    from urllib.parse import urlparse
    from services import vod_tokens
    m = vod_tokens._TOKEN_URL.search(current)
    if m:
        ours = m.group(1) == "series" and int(m.group(2)) == getattr(client, "provider_id", None)
        return int(m.group(3)) if ours else None
    host = (urlparse(client.server).hostname or "").lower()
    ref = _direct_ref(current, embedded=True, prefix=urlparse(client.server).path or "")
    return ref[2] if ref is not None and ref[0] == host and ref[1] == "series" else None


class _EpisodeSlots:
    """The episodes each listing of a show offers at each SxxEyy file, so a
    file playing an id listed there by none of them can be repointed (#263):
    the provider replaced the upload under a new id, or renumbered it (the
    old id now sits at another number). The file is keyed by its SxxEyy, so
    the episode listed there now is the one to play.

    A provider can list one show under several series ids (an EN and a DE
    category) that match one show folder. Judged per listing, each one took
    the other's ids for delisted and the files flipped twice a night (#376),
    so the series sync collects every listing and settles once, after a
    complete fetch. A file whose id is listed at its number by any listing
    stays as it is."""

    def __init__(self):
        self.offers = {}      # strm path -> [(episode id, stream url), ...] in listing order
        self.unsure = set()   # show folders with a listing we couldn't read

    def offer(self, strm_file: Path, ep_id: int, url: str) -> None:
        self.offers.setdefault(strm_file, []).append((ep_id, url))

    def unknown(self, show_dir: Path) -> None:
        self.unsure.add(show_dir)

    def settle(self, client) -> int:
        """Repoint the files that play an id no listing offers at their number."""
        rewritten = 0
        for strm_file, offered in self.offers.items():
            if strm_file.parent.parent in self.unsure or not strm_file.exists() or _strm_is_blank(strm_file):
                continue
            current = _our_episode_id(strm_file, client)
            if current is None or current in {ep_id for ep_id, _ in offered}:
                continue
            _write_strm(strm_file, offered[0][1])
            chown_path(strm_file)
            rewritten += 1
            logger.info(f"[Sync] Rewrote {strm_file.name}: its old episode id is no longer listed at this number")
        return rewritten


def _write_episode_strms(client: "XtreamClient", episodes: dict, show_dir: Path, folder_name: str,
                         slots: Optional[_EpisodeSlots] = None) -> int:
    """Write .strm files for any episodes that don't already exist on disk.

    Returns the number of NEW episode files written. Safe to call on an
    existing series to back-fill newly-added seasons/episodes (idempotent).
    An existing file is rewritten when it plays the same stream in another
    form, plays another provider (a takeover, #154), or plays an id no longer
    listed at its number (#263, see _EpisodeSlots). That last one is left to
    the caller's `slots` when given: the series sync settles it once all
    listings of the show are read.
    """
    ep_count = 0
    listed = None   # the show's season folders, listed once
    own = slots is None
    if own:
        slots = _EpisodeSlots()
    for season_num, eps in episodes.items():
        if isinstance(eps, list) and eps and isinstance(eps[0], list):
            eps = eps[0]
        if not isinstance(eps, list):
            continue

        try:
            season_int = int(season_num)
        except (TypeError, ValueError):
            continue

        # Sonarr's season folder ("Season 1") when it has one, so Jellyfin
        # shows the season once (services.one_series); else "Season 01".
        if listed is None:
            listed = season_folders(show_dir)
        season_dir = season_dir_for(show_dir, season_int, listed.get(season_int))
        season_dir.mkdir(parents=True, exist_ok=True)
        chown_path(season_dir)
        other_dirs = [d for d in listed.get(season_int, []) if d != season_dir]

        for ep in eps:
            if not isinstance(ep, dict):
                continue
            ep_id = _panel_id(ep.get("id"))
            if ep_id is None:
                slots.unknown(show_dir)   # an id we can't read: can't tell what is gone
                continue
            ep_num = ep.get("episode_num", 0)
            container = _container_of(ep)
            try:
                code = f" S{season_int:02d}E{int(ep_num):02d}"
            except (TypeError, ValueError):
                continue
            # Byte-safe: a show folder that fits can still overflow once the
            # episode code and ".strm" are added. Unchanged when it fits.
            ep_filename = fit_file_stem(folder_name, code, len(".strm"))
            # The episode's stream copy may be parked beside its download
            # (services.one_series): that is the file to keep up to date.
            # A copy in the season's other folder is that episode's (merged later): never a second one.
            strm_file = next((f for d in [season_dir, *other_dirs]
                              if (f := stream_file_of(d / f"{ep_filename}.strm"))), season_dir / f"{ep_filename}.strm")
            expected = client.episode_stream_url(ep_id, container)
            if not strm_file.exists():
                _write_strm(strm_file, expected)
                chown_path(strm_file)
                ep_count += 1
            elif _strm_is_blank(strm_file):
                _write_strm(strm_file, expected)
                chown_path(strm_file)
                logger.info(f"[Sync] Rewrote {strm_file.name}: it was empty")
            elif _strm_needs_rewrite(strm_file, expected, client) or _strm_plays_other_provider(strm_file, client):
                _write_strm(strm_file, expected)
                chown_path(strm_file)
                logger.info(f"[Sync] Rewrote {strm_file.name}: stream address changed")
            slots.offer(strm_file, int(ep_id), expected)
    if own:
        slots.settle(client)
    return ep_count


def _repair_movie_strm(client, stream: dict, tmdb_id: int, provider: Provider, db: Session,
                       restore: bool = True) -> bool:
    """Rewrite an existing movie's .strm when it has gone missing from disk.

    Series already self-heal via _backfill_series_episodes; movies did not, so a
    deleted .strm was never restored — which also meant re-enabling the .strm
    opt-out on a movie did nothing, despite the UI saying the files would be
    kept up to date. Opted-out titles are skipped, since not writing their files
    is the point. Best-effort: any error is swallowed so one bad title can't
    break the category batch.
    """
    record = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
    if not record or record.provider_id != provider.id or record.strm_disabled:
        return False
    if not record.strm_path:
        return False
    try:
        strm = Path(record.strm_path)
        expected = client.movie_stream_url(stream.get("stream_id"), stream.get("container_extension", "mp4"))
        if strm.exists():
            if _strm_is_blank(strm):
                if restore:   # only the row's own stream may fill it (#185 E25), as for a missing one
                    _write_strm(strm, expected)
                    chown_path(strm)
                    logger.info(f"[Sync] Rewrote {strm.name}: it was empty")
            elif _strm_needs_rewrite(strm, expected, client) or _strm_plays_other_provider(strm, client):
                _write_strm(strm, expected)
                chown_path(strm)
                logger.info(f"[Sync] Rewrote {strm.name}: stream address changed")
            return False
        if not restore:
            # #185 (E25): with two films of one title, only the row's own stream
            # may restore its file -- another listing could be its namesake.
            return False
        if _vod_root_unavailable(strm.parent.parent):
            # Storage unavailable, as for a show folder (#439).
            return False
        strm.parent.mkdir(parents=True, exist_ok=True)
        chown_path(strm.parent)
        _write_strm(strm, expected)
        chown_path(strm)
        # The NFO goes with it when the whole folder was lost (or an opt-out
        # deleted both) — without it Jellyfin has to guess the match again.
        nfo = strm.with_suffix(".nfo")
        if not nfo.exists():
            write_movie_nfo(nfo, {
                "tmdb_id": record.tmdb_id, "title": record.title, "year": record.year,
                "overview": record.overview, "runtime": record.runtime, "rating": record.rating,
                "genres": record.genres or [], "poster_path": record.poster_path,
                "backdrop_path": record.backdrop_path,
            }, record.tags or [])
            chown_path(nfo)
        record.date_updated = datetime.utcnow()
        logger.info(f"[Sync] Restored missing .strm for existing movie '{record.title}'")
        return True
    except Exception as e:
        logger.debug(f"[Sync] .strm repair failed for tmdb_id={tmdb_id}: {e}")
        return False


def _backfill_series_episodes(
    client: "XtreamClient",
    series: dict,
    tmdb_id: int,
    provider: Provider,
    db: Session,
    slots: Optional[_EpisodeSlots] = None,
    series_info: Optional[dict] = None,
) -> int:
    """For an EXISTING VOD series owned by this provider, fetch series info and
    write any newly-added season/episode .strm files. Returns count of new files.

    No-ops for series not owned by this provider or without a known folder.
    Best-effort: any provider/IO error is swallowed so a single bad series
    doesn't break the category batch. `slots`: see _write_episode_strms.
    `series_info`: the listing's info when the caller already fetched it.
    """
    record = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
    if not record or record.provider_id != provider.id:
        return 0
    if record.strm_disabled:
        # The user switched this title to downloaded copies. Regenerating its
        # .strm files every night would put two sources in the same folder.
        logger.debug(f"[Sync] Skipping .strm repair for '{record.title}' (strm management disabled)")
        return 0
    show_dir_str = record.strm_path
    if not show_dir_str:
        return 0
    show_dir = Path(show_dir_str)
    recreate = not show_dir.exists()
    if recreate:
        # The whole show folder is gone (failed disk, restore, an opt-out with
        # "delete files" switched back on). Returning here left the row to the
        # VOD sweep, which deleted it, and the next sync re-imported the title as
        # new. Rebuild it instead — but only when the library root is there: a
        # missing or empty mount point means storage is unavailable.
        if _vod_root_unavailable(show_dir.parent):
            return 0

    try:
        if series_info is None:
            series_info = client.get_series_info(series.get("series_id"))
        episodes = series_info.get("episodes", {})
        if isinstance(episodes, list):
            episodes = {"1": episodes}
        if not episodes:
            return 0   # an empty listing offers nothing; the show's other listings decide (#512)
        if recreate:
            show_dir.mkdir(parents=True, exist_ok=True)
            chown_path(show_dir)
            nfo = show_dir / "tvshow.nfo"
            write_series_nfo(nfo, {
                "tmdb_id": record.tmdb_id, "title": record.title, "year": record.year,
                "overview": record.overview, "genres": record.genres or [],
                "rating": record.rating, "status": record.status,
                "poster_path": record.poster_path, "backdrop_path": record.backdrop_path,
            }, record.tags or [])
            chown_path(nfo)
            logger.info(f"[Sync] Restored missing folder for existing series '{record.title}'")
        folder_name = show_dir.name
        new_eps = _write_episode_strms(client, episodes, show_dir, folder_name, slots)
        if new_eps:
            record.date_updated = datetime.utcnow()
            logger.info(f"[Sync] Back-filled {new_eps} new episode(s) for existing series '{record.title}'")
        return new_eps
    except Exception as e:
        if slots is not None:
            slots.unknown(show_dir)   # this listing's episodes are unknown: repoint nothing
        logger.debug(f"[Sync] Episode back-fill failed for tmdb_id={tmdb_id}: {e}")
        return 0


# ── Duplicate Detection ───────────────────────────────────────────────────

# What check_and_record_duplicate answers when a higher-priority provider has
# just taken a title over: truthy (the caller still creates no new row), and
# the caller must point the title's files at the new provider (#154).
TAKEOVER = "takeover"
# ... and when a downloaded-only show (source sonarr) becomes the provider's:
# falsy for "skip" purposes is wrong here, the caller writes the VOD files
# into its folder and updates that row instead of inserting one (#889).
ADOPT = "adopt"


def _take_over_files(db: Session, media_type: str, tmdb_id: int, client, item: dict,
                     provider: Provider, slots: Optional[_EpisodeSlots] = None) -> None:
    """Point a title a higher-priority provider just took over at that provider:
    the same repairs every later sync runs (see _strm_plays_other_provider),
    so paths and Jellyfin items stay. Tags are left alone: the old provider
    still offers the title, and this provider's tag is merged in on its next
    pass like any title's (#154)."""
    if media_type == "movie":
        _repair_movie_strm(client, item, tmdb_id, provider, db)
        # The other provider's language versions (#957) go with it; this
        # provider's pass writes its own.
        row = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
        if row is not None and row.strm_path:
            from services.dub_versions import remove_versions
            remove_versions(row.strm_path)
    else:
        _backfill_series_episodes(client, item, tmdb_id, provider, db, slots)
    logger.info(f"[Sync] tmdb:{tmdb_id} now plays from {provider.name} (higher priority)")


def _claim_vod_name(db: Session, media_type: str, output_dir: Path, title: str, year: Optional[str],
                    tmdb_id: int) -> str:
    """The folder name for a new VOD title, clear of other titles' files.

    Two different titles can map to one folder: namesakes with the same
    year, or names sanitize_filename reduces to the same string. The second
    import overwrote the first one's .strm and NFO, and pruning either
    deleted both (#155). When another row owns the path, this title gets a
    " [tmdbid-N]" folder, which Jellyfin also reads as the TMDB id."""
    Model = Movie if media_type == "movie" else Series

    def target(name):
        return output_dir / name / f"{name}.strm" if media_type == "movie" else output_dir / name

    name = vod_folder_name(title, year)
    taken = db.query(Model).filter(Model.strm_path == str(target(name)), Model.tmdb_id != tmdb_id).first()
    if taken is None:
        return name
    tag = f" [tmdbid-{tmdb_id}]" if tmdb_id > 0 else f" [id-{abs(tmdb_id)}]"
    claimed = vod_folder_name(title, year, tag=tag)
    logger.info(f"[Sync] '{name}' already holds '{taken.title}' (tmdb:{taken.tmdb_id}); "
                f"writing tmdb:{tmdb_id} to '{claimed}'")
    return claimed

# ── Namesakes: two films with the same title and year (#185) ─────────────
# Name matching cannot tell two such films apart: the same name and year give
# the same TMDB search result. The only thing that can is the TMDB id many
# Xtream panels attach to each stream ("tmdb"). It is used for that tie-break
# only: it must name a film with exactly the title and year the name found,
# and a stream never leaves the film whose .strm it already plays.

_ASCII_ID_RE = re.compile(r"[0-9]+")


def _provider_tmdb_hint(stream: dict):
    """The TMDB id the provider attached to this stream, or None. Only plain
    ASCII digits count: str.isdigit() also accepts "²" (which int() rejects,
    failing the whole provider sync) and other scripts' digits."""
    for key in ("tmdb", "tmdb_id"):
        try:
            raw = stream.get(key)
            if isinstance(raw, bool):
                continue
            text = str(raw or "").strip()
            if _ASCII_ID_RE.fullmatch(text) and 0 < int(text) < 2 ** 31:
                return int(text)
        except Exception:
            continue
    return None


class _MovieIndex:
    """What the namesake checks need to know about movie rows, loaded once per
    sync and kept up to date as titles are imported. A query per new import
    (on the unindexed strm_path column) made a first import of a large
    catalogue twice as slow."""

    def __init__(self, db: Session, provider: Provider):
        self.provider = provider
        self.strm_owner = {}  # strm_path -> tmdb_id, every row
        self.own_strm = {}    # tmdb_id -> strm_path, this provider's rows
        self.own_meta = {}    # tmdb_id -> {"title", "year"}, this provider's rows
        self.own_by_title = {}  # _plain_title -> this provider's tmdb_ids with that title, any year
        self.title_count = {}  # (normalised title, year) -> rows with it, any source
        # Accounts of the OTHER configured providers, as (host, username), and
        # their ids: positive evidence that a .strm plays another provider's
        # stream. Anything else a file of ours points at is this provider at
        # an earlier address (a host change), never "someone else" (D3).
        self.our_pair = _account_of(provider)
        self.other_pairs = set()
        self.other_ids = set()
        for other in db.query(Provider).filter(Provider.id != provider.id).all():
            self.other_ids.add(other.id)
            pair = _account_of(other)
            if pair and pair != self.our_pair:
                self.other_pairs.add(pair)
        # folder NAME -> tmdb_ids of Radarr downloads in a folder of that name.
        # Names, not paths: Radarr sees /data/movies/X while Tentacle writes
        # /media/vod/movies/X, and in the merged layout both are one folder.
        self.radarr_folders = {}
        self.shared = set()
        for tid, strm, pid, radarr, title, year in db.query(
                Movie.tmdb_id, Movie.strm_path, Movie.provider_id, Movie.radarr_path,
                Movie.title, Movie.year).all():
            if strm:
                if strm in self.strm_owner and self.strm_owner[strm] != tid:
                    self.shared.add(strm)  # two rows, one file (#155, from before)
                self.strm_owner[strm] = tid
            if radarr:
                self.radarr_folders.setdefault(Path(radarr).parent.name, set()).add(tid)
            key = _title_key(title, year)
            self.title_count[key] = self.title_count.get(key, 0) + 1
            if pid == provider.id:
                self.own_strm[tid] = strm
                self.own_meta[tid] = {"title": title, "year": year}
                self.own_by_title.setdefault(_plain_title(title), set()).add(tid)

    def add(self, tmdb_id: int, strm_path: str, title=None, year=None):
        self.strm_owner[strm_path] = tmdb_id
        self.own_strm[tmdb_id] = strm_path
        self.own_meta[tmdb_id] = {"title": title, "year": year}
        self.own_by_title.setdefault(_plain_title(title), set()).add(tmdb_id)
        key = _title_key(title, year)
        self.title_count[key] = self.title_count.get(key, 0) + 1

    def is_other_provider(self, origin) -> bool:
        if origin is None:
            return False
        if origin[0] == "pid":
            return origin[1] != self.provider.id
        return (origin[1], origin[2]) in self.other_pairs

    def only_one_with_title(self, tmdb_id: int) -> bool:
        meta = self.own_meta.get(tmdb_id)
        return not meta or self.title_count.get(_title_key(meta["title"], meta["year"]), 0) <= 1


_NS_STREAM_RE = re.compile(r"/(movie|series)/[^/?#&]+/[^/?#&]+/(\d+)\.[A-Za-z0-9]+")
_NS_CARRIED_RE = re.compile(r"(?i)https?://[^\s?#&]+/(?:movie|series)/[^/?#&]+/[^/?#&]+/\d+\.[a-z0-9]+")


def _title_key(title, year):
    return (re.sub(r"\W+", "", str(title or "").casefold()), str(year or ""))


def _plain_title(title) -> str:
    """A title for comparing a provider label with a film's TMDB title
    whatever the year: case, punctuation and accents ignored ("Amelie" is
    "Amélie"), since providers often drop accents TMDB keeps."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(title or ""))
    return re.sub(r"\W+", "", "".join(c for c in text if not unicodedata.combining(c)).casefold())


def _account_of(provider: Provider):
    """(host, username) of a provider's Xtream account, or None (as _note_other_providers)."""
    from urllib.parse import urlparse
    host = (urlparse(provider.server_url or "").hostname or "").lower()
    return (host, provider.username or "") if host else None


def _play_ref(url_text: str, unwrap: bool = False):
    """(kind, stream number) a .strm plays: Tentacle's VOD address, a direct
    Xtream URL, or (with `unwrap`) one carried inside a resume proxy's URL."""
    from urllib.parse import unquote
    from services import vod_tokens
    via = vod_tokens.stream_id_in_url(url_text or "")
    if via:
        return via
    for candidate in ((url_text, unquote(url_text or "")) if unwrap else (url_text,)):
        m = _NS_STREAM_RE.search(candidate or "")
        if m:
            return m.group(1), int(m.group(2))
    return None


def _stream_origin(url_text: str, unwrap: bool = False):
    """Whose stream a URL plays: ("pid", provider id) for Tentacle's own VOD
    address, ("host", host, username) for a direct Xtream URL, None if unknown."""
    from urllib.parse import unquote
    from services import vod_tokens
    m = vod_tokens._TOKEN_URL.search(url_text or "")
    if m:
        return ("pid", int(m.group(2)))
    m = _XTREAM_ACCOUNT_RE.match(url_text or "")
    if m is None and unwrap:
        carried = _NS_CARRIED_RE.search(unquote(url_text or ""))
        m = _XTREAM_ACCOUNT_RE.match(carried.group(0)) if carried else None
    return ("host", m.group(1).lower(), unquote(m.group(2))) if m else None


def _movie_row_plays_stream(client, stream: dict, strm_path, index: "_MovieIndex" = None):
    """True / False when this .strm (a row's) does / does not play `stream`;
    None when that cannot be told (no row, no file, a hand-made URL).
    Stream numbers are only unique per provider, so with `index` a file playing
    the same number counts as another stream only on positive evidence that it
    is another configured provider's: its Tentacle VOD token names another
    provider, or its (host, username) is another provider's account. An older
    host of this provider is still this provider (#185 D3, E14/E27)."""
    if not strm_path:
        return None
    try:
        current = Path(strm_path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    expected = client.movie_stream_url(stream.get("stream_id"), stream.get("container_extension", "mp4"))
    mine = _play_ref(expected)
    theirs = _play_ref(current, unwrap=True)
    if mine is None or theirs is None:
        return None
    if mine != theirs:
        return False
    if index is None:
        return True
    return not index.is_other_provider(_stream_origin(current, unwrap=True))


def _same_film_name(a: dict, b: dict) -> bool:
    def norm(s):
        return re.sub(r"\W+", "", str(s or "").casefold())
    return bool(norm(a.get("title"))) and norm(a.get("title")) == norm(b.get("title")) \
        and str(a.get("year") or "") == str(b.get("year") or "")


def _known_title_id(ids, stream: dict, owns, namesake_of=None, rivals=()):
    """The already-imported film a stream is, from the title->ids map, or None
    when it needs a real lookup. `owns(id)` is _movie_row_plays_stream for it;
    `namesake_of(hint, id)` says whether TMDB names the hinted film with the
    same title and year as row `id`; `rivals` are this provider's films with
    the same title in another year (remakes).

    One film with this title and a stream that carries no hint (or the same id)
    is the normal case, and stays a map lookup with no file read. Otherwise a
    stream keeps the film its .strm already plays, a hint picks among namesakes
    already imported, a hint that is not a namesake of the one known film is
    ignored (no name search), and a stream the map cannot place gets a real
    lookup. A stream relabelled onto the year of another film of ours with the
    same title stays with the one whose .strm plays it (#627), also when the
    provider's id names that other film (#672)."""
    if not ids:
        return None
    hint = _provider_tmdb_hint(stream)
    if hint is not None and not any(i > 0 for i in ids):
        hint = None  # provider-only titles (synthetic ids): the hint means nothing here
    if len(ids) == 1 and (hint is None or hint == ids[0]):
        if hint is None and rivals and owns(ids[0]) is False:
            playing = [r for r in rivals if owns(r) is True]
            if len(playing) == 1:
                return playing[0]  # relabelled onto our other remake's year (#627)
        return ids[0]
    verdicts = {i: owns(i) for i in ids}
    for i in ids:
        if verdicts[i] is True:
            return i
    if hint is not None and hint in ids:
        return hint
    if len(ids) == 1 and verdicts[ids[0]] is None:
        return ids[0]  # cannot tell: as before
    if hint is not None and hint in rivals and owns(hint) is True:
        return hint  # only the label's year is wrong: the provider's id and our .strm name the rival (#672)
    if len(ids) == 1 and hint is not None and namesake_of is not None and not namesake_of(hint, ids[0]):
        return ids[0]  # another listing of the known film with a wrong id: as before
    return None


def _namesake_claim(details, client, stream: dict, metadata: dict, index: _MovieIndex):
    """#185 D1: the hinted film's metadata when this stream's provider id names a
    DIFFERENT film with exactly the title and year the name found (a namesake
    claim), else None. A stream whose .strm already plays under the found film
    (or where that cannot be told) stays with it: no claim."""
    hint = _provider_tmdb_hint(stream)
    found = metadata.get("tmdb_id")
    if hint is None or not isinstance(found, int) or found <= 0 or hint == found:
        return None
    if found in index.own_strm and \
            _movie_row_plays_stream(client, stream, index.own_strm.get(found), index) is not False:
        return None
    other = details(hint)
    if not other or other.get("tmdb_id") != hint or not _same_film_name(other, metadata):
        return None
    return other


_NFO_TMDB_RE = re.compile(r"<tmdbid>\s*(-?\d+)\s*</tmdbid>|<uniqueid[^>]*type=\"tmdb\"[^>]*>\s*(-?\d+)\s*<", re.I)


def _nfo_tmdb_ids(folder: Path, names) -> set:
    """TMDB ids named by these NFOs in `folder` (missing/unreadable ones skipped)."""
    ids = set()
    for n in names:
        try:
            text = (folder / n).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for a, b in _NFO_TMDB_RE.findall(text):
            ids.add(int(a or b))
    return ids


def _folder_owned_elsewhere(index: _MovieIndex, folder: Path, tmdb_id: int, claim: bool = False) -> bool:
    """#185 additions to _claim_vod_name (which already moves a new title out
    of a folder another row's .strm is in): True when another film owns the
    folder without a .strm row there --
    - a Radarr download of another film in a folder of that NAME (the merged
      Radarr/VOD layout, where Radarr writes no NFO by default; names, since
      Radarr sees /data/movies/X and Tentacle /media/vod/movies/X);
    - an NFO there naming another TMDB id;
    - for a namesake claim only: a video there with no NFO naming this film
      and no Radarr row of this film in it (an unknown owner). A plain import
      writes next to such a video, as it always did.
    A re-import of the same film (its own NFO still on disk) keeps its folder."""
    radarr_ids = index.radarr_folders.get(folder.name, set())
    if radarr_ids - {tmdb_id}:
        return True
    if not folder.is_dir():
        return False
    try:
        entries = [f for f in folder.iterdir()]
    except OSError:
        return True  # cannot look inside: do not write into it
    nfo_ids = _nfo_tmdb_ids(folder, [f.name for f in entries if f.suffix.lower() == ".nfo"])
    if nfo_ids - {tmdb_id}:
        return True
    if not claim:
        return False
    has_video = any(f.suffix.lower() in MEDIA_SUFFIXES for f in entries)
    return has_video and tmdb_id not in nfo_ids and tmdb_id not in radarr_ids


def _record_duplicate_only(tmdb_id: int, source: str, path: str, db: Session) -> None:
    """Note that `source` also offers `tmdb_id`, which another source owns --
    the duplicate record of check_and_record_duplicate, without its #154
    takeover. For a film found through a provider id (#185 E26): a mislabelled
    stream must never move a row to a provider that does not really have it."""
    existing = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
    if not existing:
        return
    dup = db.query(Duplicate).filter(Duplicate.tmdb_id == tmdb_id, Duplicate.media_type == "movie").first()
    new_source = {"source": source, "path": path}
    if dup:
        sources = dup.sources or []
        if not any(s["source"] == source for s in sources):
            dup.sources = sources + [new_source]
    elif existing.source != source:
        db.add(Duplicate(
            tmdb_id=tmdb_id, media_type="movie",
            sources=[{"source": existing.source,
                      "path": existing.strm_path or existing.radarr_path or ""}, new_source],
            resolution="pending"))


def _stream_num(stream: dict) -> int:
    try:
        return int(stream.get("stream_id") or 0)
    except (TypeError, ValueError):
        return 0


def check_and_record_duplicate(
    tmdb_id: int,
    media_type: str,
    source: str,
    path: str,
    provider: Provider,
    db: Session
) -> bool:
    """
    Check if this TMDB ID already exists from another source.
    Records duplicate if found. Returns True if a higher-priority source
    already owns this content (caller should skip creating files).
    """
    if media_type == "movie":
        existing = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
    else:
        existing = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()

    dup = db.query(Duplicate).filter(
        Duplicate.tmdb_id == tmdb_id,
        Duplicate.media_type == media_type
    ).first()

    if not existing:
        # Tombstone: this duplicate was resolved as keep-downloaded — the
        # provider copy was deliberately removed, so never re-import it as
        # a "new" title just because the provider still offers it.
        if dup and dup.resolution == "keep_radarr":
            return True
        return False

    # Enforce a past keep-downloaded resolution: the provider copy must not
    # own this title. Also self-heals rows that were re-imported by older
    # versions, where resolving deleted the row instead of converting it.
    if dup and dup.resolution == "keep_radarr" and existing.source and existing.source.startswith("provider_"):
        if existing.strm_path:
            if media_type == "movie":
                delete_vod_files(existing.strm_path)
            else:
                # A series' strm_path is its show folder, which the movie
                # helper ignores — the episodes' .strm files stayed on disk
                # with nothing tracking them once the row was converted.
                from services.media_files import delete_series_files
                delete_series_files(existing.strm_path)
        convert_record_to_downloaded(existing, media_type)
        logger.info(f"[Sync] Enforced keep-downloaded resolution for tmdb:{tmdb_id} — provider copy suppressed")
        return True

    # One series per show (#889): a show downloaded before the provider
    # offered it gets its VOD episodes too, the row becoming the VOD show the
    # download belongs to; services.one_series then moves Sonarr's copy into
    # the VOD folder. Not after Keep Downloaded: its tombstone says no VOD.
    if media_type == "series" and existing.source == "sonarr":
        if dup and dup.resolution == "keep_radarr":
            return True
        return ADOPT   # the caller converts the row once the files are written

    new_source = {"source": source, "path": path}

    if dup:
        sources = dup.sources or []
        if not any(s["source"] == source for s in sources):
            sources.append(new_source)
            dup.sources = sources
    else:
        db.add(Duplicate(
            tmdb_id=tmdb_id,
            media_type=media_type,
            sources=[
                {"source": existing.source, "path": existing.strm_path or getattr(existing, 'radarr_path', None) or getattr(existing, 'sonarr_path', None) or ""},
                new_source
            ],
            resolution="pending"
        ))

    # Downloaded content always takes priority -- Sonarr's as much as Radarr's.
    # A "sonarr" row used to fall through to `return False` below, which tells
    # the caller to insert a second row for a UNIQUE tmdb_id.
    if existing.source in ("radarr", "sonarr"):
        return True

    # If existing is from another provider, decide which wins by priority.
    # tmdb_id is globally unique, so we must NEVER let the caller insert a
    # competing row — that would raise an IntegrityError and lose the whole
    # per-category batch. Either skip (existing wins) or update the existing
    # row in place to point at the higher-priority provider (new wins).
    if existing.provider_id and existing.provider_id != provider.id:
        existing_provider = db.query(Provider).filter(Provider.id == existing.provider_id).first()
        if existing_provider and existing_provider.priority <= provider.priority:
            return True  # Existing provider has equal or higher priority, skip

        # New provider is higher priority (lower number) — take over the
        # existing row instead of inserting a duplicate tmdb_id. The caller
        # points the files at it (see TAKEOVER).
        existing.provider_id = provider.id
        existing.source = source
        existing.date_updated = datetime.utcnow()
        if media_type == "series":
            existing.provider_series_ids = None   # the old provider's ids name nothing here (#621)
        return TAKEOVER

    # Same provider (e.g. re-sync / appears in a second category of the same
    # provider): the existing row already belongs to us — don't insert again.
    if existing.provider_id == provider.id:
        return True

    # A row exists for this tmdb_id, whoever owns it. tmdb_id is unique, so
    # telling the caller to insert can only ever raise IntegrityError.
    return True


# A category must return nothing this many syncs in a row before we believe it
# genuinely emptied. Zeroing the count after a single empty response meant a
# two-night provider outage was accepted as real on the second night.
EMPTY_CATEGORY_STRIKES = 3


# A TMDB lookup that FAILED (429/5xx/timeout/unreachable/refused key) is not
# "TMDB has no such title" (#377). With "Require TMDB match" off, such a title
# used to be imported under a provider-only id, and from then on the known-title
# map skipped its lookup for good. Now it is left for the next sync, like a
# title with the setting on, for up to LOOKUP_RETRY_DAYS from its first failed
# lookup; after that it is imported without a match as before, so an install
# that can never reach TMDB still gets its titles. The first-failure times live
# in one setting per provider and type, rewritten at the end of each sync with
# only the titles that failed again (matched or vanished titles drop out).
LOOKUP_RETRY_DAYS = 3


def _save_failed_lookups(db: Session, failed_lookups: "_FailedLookups", kind: str) -> None:
    if failed_lookups.deferred:
        logger.info(f"[Sync] {failed_lookups.deferred} {kind} title(s) whose TMDB lookup failed are left for the "
                    f"next sync instead of being imported without a match (after {LOOKUP_RETRY_DAYS} days of "
                    f"failed lookups they are imported anyway)")
    try:
        failed_lookups.save(db)
    except Exception as e:
        db.rollback()
        logger.warning(f"[Sync] Could not save the failed TMDB lookups: {e}")


class _FailedLookups:
    def __init__(self, db: Session, provider_id: int, media_type: str):
        import json
        self.key = f"tmdb_failed_lookups:{provider_id}:{media_type}"
        try:
            prior = json.loads(get_setting(db, self.key) or "{}")
        except ValueError:
            prior = {}
        self.prior = prior if isinstance(prior, dict) else {}
        self.tonight = {}
        self.deferred = 0

    def defer(self, lookup_key, now: datetime) -> bool:
        """True: skip the title tonight and look it up again next sync."""
        name, year = lookup_key
        k = f"{name}|{year or ''}"
        first = self.tonight.get(k) or self.prior.get(k)
        try:
            first = datetime.fromisoformat(first) if first else now
            # A clock set back since: never later than now (no longer wait)
            first = min(first.replace(tzinfo=None), now)
        except (TypeError, ValueError, AttributeError):
            first = now
        if now - first >= timedelta(days=LOOKUP_RETRY_DAYS):
            return False
        self.tonight[k] = first.isoformat()
        self.deferred += 1
        return True

    def save(self, db: Session) -> None:
        import json
        from models.database import Setting
        if self.tonight:
            set_setting(db, self.key, json.dumps(self.tonight, sort_keys=True))
        elif self.prior or db.query(Setting).filter(Setting.key == self.key).first() is not None:
            db.query(Setting).filter(Setting.key == self.key).delete()
            db.commit()


def _category_went_empty(db: Session, cat: ProviderCategory, returned: int) -> bool:
    """True when a category returned nothing but is known to hold titles.

    An HTTP 200 carrying an empty list is indistinguishable from a category
    that genuinely emptied, so the previous title count is the only signal we
    have — and it is kept at its last non-zero value the whole time, so the
    signal doesn't erase itself. Empty responses are counted instead, and only
    after EMPTY_CATEGORY_STRIKES in a row is the category believed and normal
    pruning allowed to resume.
    """
    if returned:
        if cat.consecutive_empty_syncs:
            cat.consecutive_empty_syncs = 0
            db.commit()
        return False

    if not cat.title_count:
        return False  # never held anything — nothing to protect

    cat.consecutive_empty_syncs = (cat.consecutive_empty_syncs or 0) + 1
    db.add(CategorySnapshot(category_id=cat.id, title_count=0, new_count=0))
    db.commit()

    if cat.consecutive_empty_syncs >= EMPTY_CATEGORY_STRIKES:
        logger.warning(
            f"Category '{cat.category_name}' has returned 0 titles "
            f"{cat.consecutive_empty_syncs} syncs in a row (it held {cat.title_count}) "
            f"— treating it as genuinely empty from now on"
        )
        return False

    return True


# A single run may never delete more than this share of a provider's rows.
# A genuine catalogue removal trickles; a provider outage arrives all at once.
PRUNE_MAX_FRACTION = 0.05
PRUNE_MIN_ALLOWANCE = 50
# A removal the cap refused is no longer "an outage" once every sync has agreed
# for this long. It is then processed gradually, at most the allowance per run,
# instead of being refused (and leaving dead .strm files in Jellyfin) forever.
PRUNE_BLOCKED_GRACE = timedelta(days=7)
# The two strikes are two nights, not two syncs: a "Sync now" minutes after the
# nightly (or a provider's bad hour spanning both) is still the first strike.
# Under a day, so one nightly run to the next always counts.
PRUNE_MIN_AGE = timedelta(hours=20)


def _clear_provider_marks(db: Session, provider: Provider, Model, seen_ids: set) -> None:
    """Clear provider_missing_since on every row the provider served this sync.

    Runs even when the prune itself is skipped because a fetch failed: a title
    that was served is positive evidence, and a stale mark must never count as
    the first strike of a later, unrelated absence.
    Filtered in Python: the marked set is small, and an IN clause over a
    26k-id seen set would blow SQLite's bound-variable limit.
    """
    for record in db.query(Model).filter(
        Model.provider_id == provider.id,
        Model.provider_missing_since.isnot(None),
    ).all():
        if record.tmdb_id in seen_ids:
            record.provider_missing_since = None


def _prune_removed_content(db: Session, provider: Provider, media_type: str, seen_ids: set) -> int:
    """Delete DB rows (and their .strm/.nfo files) for content this provider
    used to offer but didn't return during the latest successful sync.

    Two guards make a transient provider response harmless:

    * **Two strikes.** A title missing for the first time is only marked
      (``provider_missing_since``); it is deleted on a run at least
      ``PRUNE_MIN_AGE`` later (the next night) that still doesn't see it.
      Anything that reappears has the mark cleared.
    * **Blast radius.** A run refuses to delete more than 5% of the provider's
      rows (floor 50) and logs loudly instead, so a partial outage that slips
      past the per-category guard still can't wipe the library.

    Strictly scoped to rows owned by this provider. Returns count removed.
    """
    Model = Movie if media_type == "movie" else Series
    now = datetime.utcnow()

    # Anything the provider served again is healthy — clear our own mark only.
    _clear_provider_marks(db, provider, Model, seen_ids)

    # Diff in Python rather than with a NOT IN over the whole seen set — that
    # set runs to tens of thousands of ids on a large provider, past SQLite's
    # bound-variable limit.
    stale_pks = [
        pk for pk, tmdb_id in db.query(Model.id, Model.tmdb_id).filter(
            Model.provider_id == provider.id
        ).all()
        if tmdb_id not in seen_ids
    ]
    if not stale_pks:
        db.commit()
        return 0
    stale = []
    for i in range(0, len(stale_pks), 500):
        stale.extend(db.query(Model).filter(Model.id.in_(stale_pks[i:i + 500])).all())

    # First sighting of an absence is recorded, not acted on. Only this guard's
    # own mark counts as a first strike — a file that went missing on disk says
    # nothing about whether the provider still lists the title.
    confirmed = [r for r in stale if r.provider_missing_since is not None
                 and now - r.provider_missing_since >= PRUNE_MIN_AGE]
    newly_missing = [r for r in stale if r.provider_missing_since is None]
    for record in newly_missing:
        record.provider_missing_since = now
    if newly_missing:
        logger.info(
            f"[Sync] {len(newly_missing)} {media_type}(s) missing from provider "
            f"{provider.name} for the first time — marked, will be removed if "
            f"they are still gone at tomorrow's sync"
        )

    if not confirmed:
        db.commit()
        return 0

    total_rows = db.query(Model).filter(Model.provider_id == provider.id).count()
    allowance = max(PRUNE_MIN_ALLOWANCE, int(total_rows * PRUNE_MAX_FRACTION))
    if len(confirmed) > allowance:
        settled = sorted(
            (r for r in confirmed if now - r.provider_missing_since >= PRUNE_BLOCKED_GRACE),
            key=lambda r: r.provider_missing_since,
        )
        if not settled:
            logger.error(
                f"[Sync] REFUSING to prune {len(confirmed)} {media_type}(s) from provider "
                f"{provider.name}: that exceeds the safety limit of {allowance} "
                f"({int(PRUNE_MAX_FRACTION * 100)}% of {total_rows} rows). This looks like a "
                f"provider outage rather than a catalogue change — nothing was deleted. "
                f"If they are still missing after {PRUNE_BLOCKED_GRACE.days} days they will "
                f"be removed gradually, at most {allowance} per sync."
            )
            db.commit()
            log_deletion(
                db, kind="sync-prune-blocked", name=provider.name, media_type=media_type,
                reason="safety-limit",
                detail=f"{len(confirmed)} {media_type}(s) were absent from two consecutive syncs "
                       f"but exceed the {allowance}-row limit; nothing deleted",
            )
            return 0
        logger.warning(
            f"[Sync] {len(settled)} {media_type}(s) from provider {provider.name} have been "
            f"missing from every sync for over {PRUNE_BLOCKED_GRACE.days} days — removing "
            f"{min(len(settled), allowance)} this sync (safety limit {allowance})"
        )
        confirmed = settled[:allowance]

    removed = 0
    for record in confirmed:
        # Two titles that were written to one folder before #155 share its
        # files: removing one row must not delete what the other plays.
        shared = record.strm_path and db.query(Model).filter(
            Model.strm_path == record.strm_path, Model.id != record.id).first()
        if shared:
            logger.info(f"[Sync] Keeping the files of '{record.title}': '{shared.title}' still uses them")
        elif media_type == "movie":
            # strm_path points at the .strm file itself.
            delete_movie_files(record.strm_path)
        else:
            # strm_path points at the show directory. Only Tentacle's own
            # .strm/.nfo files are removed — merged setups share this folder
            # with Sonarr downloads.
            delete_series_files(record.strm_path)

        # Clean up any duplicate records referencing this content
        db.query(Duplicate).filter(
            Duplicate.tmdb_id == record.tmdb_id,
            Duplicate.media_type == media_type,
        ).delete(synchronize_session=False)

        db.delete(record)
        removed += 1

    db.commit()
    if removed:
        log_deletion(
            db, kind="sync-prune", name=provider.name, media_type=media_type,
            reason="removed-upstream",
            detail=f"{removed} {media_type}(s) absent from two consecutive syncs",
        )
    return removed



# ── Orphaned VOD record sweep ──────────────────────────────────────────────

VOD_MOVIES_ROOT = Path("/media/vod/movies")
VOD_SERIES_ROOT = Path("/media/vod/shows")


def _vod_root_unavailable(root: Path) -> bool:
    """A library root that is missing or empty: the storage is not mounted.

    mergerfs/NFS/SMB/rclone all report plain "not found" for every path while
    a branch is out, and Docker shows a share that isn't mounted as the bare,
    empty mount point. A stale mount (NFS/SMB/FUSE) raises OSError when read:
    unavailable too (#440)."""
    try:
        return not root.is_dir() or not any(root.iterdir())
    except OSError:
        return True


def _swept_rows(db: Session, Model):
    """The VOD rows the sweep checks against the disk (and the sync must not
    lose by writing onto an unmounted root)."""
    return db.query(Model).filter(
        Model.source.like("provider_%"),
        Model.strm_path.isnot(None),
        # Titles the user opted out of .strm management are expected to have no
        # .strm on disk — that is the whole point. Sweeping them would delete
        # the row and the next sync would re-import the title and rewrite the
        # file, silently undoing the opt-out.
        Model.strm_disabled.isnot(True),
    )


# An empty file the user puts in a library root emptied on purpose (a new
# disk): the root is used although none of the recorded titles is in it.
VOD_LIBRARY_MARKER = ".tentacle-library"


def _vod_root_holds_none(db: Session, Model, root: Path) -> bool:
    """Titles are recorded in the root, and none of their files is there.

    In a merged setup (VOD and Radarr/Sonarr in one folder) an import onto the
    bare mount point of an unmounted share makes the root non-empty, so
    _vod_root_unavailable() passes it (#698). Unless the root carries
    VOD_LIBRARY_MARKER."""
    paths = [p for (p,) in _swept_rows(db, Model).with_entities(Model.strm_path)]
    if not paths or (root / VOD_LIBRARY_MARKER).exists():
        return False
    return not any(_holds_own_file(Path(p)) for p in paths)


def _holds_own_file(path: Path) -> bool:
    """A recorded title's file is there: a film's .strm, or a show folder
    with a .strm in it. A show folder alone proves nothing: Sonarr creates
    that very folder when it imports an episode of a show Tentacle also
    serves (the vod_root layout, or one folder for both), so an import onto
    the bare mount point re-creates it. A read error counts as not there."""
    try:
        if not path.is_dir():
            return path.exists()
        return any(True for pattern in ("*.strm", "*.strm.parked") for _ in path.rglob(pattern))
    except OSError:
        return False


def _check_vod_root_before_sync(db: Session, Model, root: Path, what: str):
    """Raise SyncError when the library root is missing or empty while titles
    are recorded in it (#439), or holds none of them (#698). Writing there put
    the provider's titles on the container's own disk, hidden again once the
    share was mounted, and the root was no longer empty, so the VOD sweep
    deleted every title the sync had not written back. A new install has no
    rows, so it syncs."""
    way_out = (f"If the library really is new (a new disk), put an empty file named "
               f"{VOD_LIBRARY_MARKER} in it and sync again.")
    if _vod_root_unavailable(root):
        count = _swept_rows(db, Model).count()
        if count:
            raise SyncError(
                f"{root} is missing or empty, but {count} {what} are recorded there: the storage "
                f"looks unmounted, so nothing was synced. Mount it and sync again. {way_out}"
            )
    elif _vod_root_holds_none(db, Model, root):
        raise SyncError(
            f"{root} holds none of the {_swept_rows(db, Model).count()} {what} recorded there: "
            f"the storage looks unmounted (a Radarr or Sonarr import may have written onto the "
            f"bare mount point), so nothing was synced. Mount it and sync again. {way_out}"
        )


def _sweep_one_type(db: Session, Model, media_type: str, root: Path, now: datetime):
    """Sweep one media type. Returns (removed_count, removed_titles)."""
    rows = _swept_rows(db, Model).all()
    if not rows:
        return 0, []

    # A mount that is missing or empty, or holds none of the recorded titles
    # (#698), means the storage is unavailable, not that every title was deleted.
    if _vod_root_unavailable(root) or _vod_root_holds_none(db, Model, root):
        logger.error(
            f"[VOD sweep] {root} is missing, empty or holds none of the recorded titles — "
            f"storage looks unavailable. Skipping the {media_type} sweep rather than deleting "
            f"{len(rows)} record(s)."
        )
        return 0, []

    missing = [r for r in rows if not Path(r.strm_path).exists()]
    missing_ids = {r.id for r in missing}

    # Files that came back clear this guard's own mark.
    for r in rows:
        if r.id not in missing_ids and r.file_missing_since is not None:
            r.file_missing_since = None

    # Two strikes: a title must be missing on two separate sweeps to be deleted,
    # so a transient outage never destroys records. Only a mark this guard set
    # counts — the prune's mark means the provider dropped the title, which says
    # nothing about whether its file is on disk.
    confirmed = [r for r in missing if r.file_missing_since is not None]
    for r in missing:
        if r.file_missing_since is None:
            r.file_missing_since = now
    if len(missing) != len(confirmed):
        logger.info(
            f"[VOD sweep] {len(missing) - len(confirmed)} {media_type}(s) missing "
            f"for the first time — marked, will be removed if still missing next sweep"
        )
    if not confirmed:
        return 0, []

    allowance = max(PRUNE_MIN_ALLOWANCE, int(len(rows) * PRUNE_MAX_FRACTION))
    if len(confirmed) > allowance:
        logger.error(
            f"[VOD sweep] REFUSING to remove {len(confirmed)} {media_type} record(s): "
            f"that exceeds the safety limit of {allowance} "
            f"({int(PRUNE_MAX_FRACTION * 100)}% of {len(rows)}). Files disappearing "
            f"this fast points at a storage problem, not at content removal — "
            f"nothing was deleted."
        )
        log_deletion(
            db, kind="vod-sweep-blocked", name=f"{len(confirmed)} {media_type} record(s)",
            media_type=media_type, reason="safety-limit",
            detail=f"{len(confirmed)} record(s) had missing files on two consecutive "
                   f"sweeps but exceed the {allowance}-record limit; nothing deleted",
        )
        return 0, []

    titles = []
    for r in confirmed:
        logger.info(f"[VOD sweep] Removing orphaned {media_type}: {r.title} (missing: {r.strm_path})")
        titles.append(r.title)
        if media_type == "movie":
            from services.dub_versions import remove_versions
            remove_versions(r.strm_path)   # #957: alone, one would become the film
        db.delete(r)
    return len(confirmed), titles


def sweep_orphaned_vod_records(db: Session) -> int:
    """Remove provider-owned Movie/Series rows whose .strm files are gone.

    Guarded three ways, because the cascade downstream of a wrong answer here
    is severe (the record loss takes auto-playlist toggles, SmartLists and home
    rows with it): the media root is probed first, a record must be missing on
    two separate sweeps, and no single sweep may remove more than 5% of the
    rows for that media type.
    """
    now = datetime.utcnow()
    removed = 0
    swept_titles = []
    for Model, media_type, root in (
        (Movie, "movie", VOD_MOVIES_ROOT),
        (Series, "series", VOD_SERIES_ROOT),
    ):
        count, titles = _sweep_one_type(db, Model, media_type, root, now)
        removed += count
        swept_titles.extend(titles)
    db.commit()

    if removed:
        log_deletion(
            db, kind="vod-sweep", name=f"{removed} VOD record(s)", reason="auto",
            detail="DB records removed — .strm files missing on disk over two sweeps: "
                   + ", ".join(swept_titles[:20]) + ("…" if len(swept_titles) > 20 else ""),
        )
        logger.info(f"VOD sweep: removed {removed} orphaned record(s)")
    return removed


# ── Gentle on the provider ──────────────────────────────────────────────────
#
# A category listing is the biggest answer an Xtream panel gives (one category
# on a household's panel holds 6,557 films), and the sync asked for them back
# to back. That panel answered the burst by holding the account back for a
# while: on most nights of 1-14 Oct 2026, 14-16 of its 42 categories got HTTP
# 403; on 23 Oct categories 2-14 came back empty, all of which had titles the
# night before; and the guide download after the sync was refused too (#709).
# So, for an Xtream provider:
#   * category listings are at least CATEGORY_GAP_SECONDS apart (the time a
#     category takes to process counts towards it);
#   * a listing the panel refuses with a status that passes (403, 429, 5xx,
#     509, 511) after this run has read a listing, or answers empty when the
#     category held titles, is asked again after CATEGORY_RETRY_WAITS (the
#     panel's Retry-After when it sends one, up to RETRY_AFTER_MAX_SECONDS)
#     instead of being given up at once, and the gap doubles for the rest of
#     the run, up to CATEGORY_GAP_MAX_SECONDS. Refused from the first listing
#     on, the account was blocked before the run began: it is not asked again
#     (#149);
#   * the waiting is capped per run (RETRY_BUDGET_SECONDS): a provider that
#     stays blocked ends the run as before instead of keeping it going for
#     hours. RequestGuard still stops asking after PROVIDER_REFUSAL_LIMIT
#     refusals in a row, a category counting once however often it is asked:
#     a panel that refuses one category for good (it may restrict some) still
#     has the rest read, and one that refuses everything stops the run after
#     three categories, minutes apart now instead of within a second.
CATEGORY_GAP_SECONDS = 5.0
CATEGORY_GAP_MAX_SECONDS = 40.0
CATEGORY_RETRY_WAITS = (60.0, 180.0)
RETRY_AFTER_MAX_SECONDS = 600.0
RETRY_BUDGET_SECONDS = 900.0
_PASSING_STATUSES = {403, 429, 500, 502, 503, 504, 509, 511}


class ListingPacer:
    """One sync client's category listings: spaced out, and backed off when
    the provider holds back. `clock` and `sleep` are replaceable for tests."""

    def __init__(self):
        self.clock = time.monotonic
        self.sleep = time.sleep
        if pacing_is_virtual():
            self._offset = 0.0
            self.clock = lambda: time.monotonic() + self._offset
            self.sleep = self._skip
        self.gap = CATEGORY_GAP_SECONDS
        self.budget = RETRY_BUDGET_SECONDS
        self.retries = 0        # listings asked again this run
        self.waited = 0.0       # seconds spent waiting before asking again
        self.read = 0           # listings answered this run
        self._last = None

    def _skip(self, seconds: float) -> None:
        self._offset += seconds

    def _sleep(self, seconds: float, cancel_check=None) -> None:
        end = self.clock() + seconds
        while True:
            if cancel_check and cancel_check():
                raise SyncCancelledError("Sync cancelled while waiting for the provider")
            left = end - self.clock()
            if left <= 0:
                return
            self.sleep(min(left, 1.0))

    def wait_turn(self, cancel_check=None) -> None:
        """Before a listing: wait out what is left of the gap since the last one."""
        if self._last is not None:
            left = self._last + self.gap - self.clock()
            if left > 0:
                self._sleep(left, cancel_check)

    def done(self) -> None:
        """After a listing (answered or not)."""
        self._last = self.clock()

    def back_off(self, seconds: float, cancel_check=None):
        """Wait before asking again, within the run's budget. Returns the
        seconds waited, or None when the budget is spent (give up)."""
        if self.budget <= 0:
            return None
        seconds = min(seconds, self.budget)
        self.budget -= seconds
        self.gap = min(self.gap * 2, CATEGORY_GAP_MAX_SECONDS)
        self.retries += 1
        self.waited += seconds
        self._sleep(seconds, cancel_check)
        return seconds


def _read_category(client, fetch, cat, cancel_check=None) -> list:
    """`fetch(cat.category_id)`, gently: see "Gentle on the provider" above.
    Raises what the last attempt raised; returns its listing otherwise (an
    empty one then goes through _category_went_empty as before)."""
    pacer = getattr(client, "pacer", None)
    if not isinstance(pacer, ListingPacer):   # M3U: the playlist was read once, nothing to pace
        return fetch(cat.category_id)
    waits = list(CATEGORY_RETRY_WAITS)
    guard = getattr(client, "guard", None)
    counted = guard.refusals if isinstance(guard, RequestGuard) else None
    while True:
        pacer.wait_turn(cancel_check)
        error = None
        try:
            items = fetch(cat.category_id)
        except requests.HTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status not in _PASSING_STATUSES:
                raise
            error, items = e, None
        finally:
            pacer.done()
        if error is None:
            pacer.read += 1
            if items or not cat.title_count:
                return items
        if not waits or _refused_reason(client) or (error is not None and not pacer.read):
            if error is not None:
                raise error
            return items
        wait = waits.pop(0)
        what = "an empty list" if error is None else f"HTTP {status}"
        if error is not None:
            asked = retry_after_seconds(error)
            if asked:
                wait = min(float(asked), RETRY_AFTER_MAX_SECONDS)
        logger.warning(f"[Sync] {cat.category_name}: the provider answered {what}"
                       + (f" (it held {cat.title_count} last time)" if error is None else "")
                       + f" — asking again in {wait:.0f}s; category listings now "
                       f"{min(pacer.gap * 2, CATEGORY_GAP_MAX_SECONDS):.0f}s apart")
        if pacer.back_off(wait, cancel_check) is None:
            logger.warning(f"[Sync] {cat.category_name}: no waiting left this run "
                           f"({RETRY_BUDGET_SECONDS:.0f}s spent) — not asked again")
            if error is not None:
                raise error
            return items
        if counted is not None:
            guard.refusals = counted    # this category's refusal is counted once


# ── Main Sync Functions ────────────────────────────────────────────────────

def _provider_error_reason(e: Exception) -> str:
    """A short reason, for the run and Activity, why a category fetch failed
    (#267). Provider URLs carry the account's login: never quote one."""
    if isinstance(e, ProviderDataError):
        return str(e)
    if isinstance(e, requests.HTTPError):
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status is None:
            m = re.match(r"\s*(\d{3})\b", str(e))
            status = m.group(1) if m else None
        return f"the provider answered HTTP {status}" if status else "the provider answered with an error"
    if isinstance(e, requests.Timeout):
        return "the provider did not answer in time"
    if isinstance(e, (ProviderConnectionError, requests.ConnectionError)):
        return "the provider could not be reached"
    text = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    return re.sub(r"https?://\S+", "<provider URL>", text)[:200]


def _refused_reason(client):
    """Why the client stopped asking (the provider refuses this server, #149), else None."""
    status = getattr(getattr(client, "guard", None), "refused_status", None)
    return str(ProviderRefusedError(status)) if isinstance(status, int) else None


def _unread_summary(unread: list, total: int, reason: str = None) -> str:
    """"N of M categories could not be read (reason)", with the first reason."""
    return (f"{len(unread)} of {total} categor{'y' if total == 1 else 'ies'} could not be read "
            f"({reason or unread[0][1]})")


def _tell_provider_health(db: Session, provider: Provider, client, run: SyncRun,
                          unread: list, total_cats: int) -> None:
    """What this run learned about the provider, for its health (#652): it
    refused the sync (401/403), or every category read. Anything else
    (part unread, 5xx, timeouts) says nothing. An M3U file has no provider
    to hear from. Never fails the sync."""
    if (provider.provider_type or "xtream") not in ("xtream", "m3u_url") or total_cats <= 0:
        return
    try:
        from services import provider_health
        guard = getattr(client, "guard", None)
        code = guard.refused(len(unread) >= total_cats) if guard is not None else None
        if code in (401, 403):
            provider_health.note(db, provider.id, False, "api", code)
        elif run.status == "completed" and not unread:
            provider_health.note(db, provider.id, True, "api")
    except Exception as e:
        logger.warning(f"Could not tell provider health about the sync of {provider.name}: {e}")


def _finish_run(db: Session, run: SyncRun, status: str, message: str) -> SyncRun:
    """Record how a sync run ended after an error (#270).

    Committed as before when the session can still write (what the sync did
    up to the error is kept). When the error was a failed flush ("database is
    locked", a constraint) the session refuses every statement until it is
    rolled back: committing the run's end on it raised PendingRollbackError and
    the row stayed "running" for good (the nightly skipped the provider every
    night; "Sync now" said a sync was running). Then roll back (only the
    uncommitted work is lost; each category commits its own) and record it,
    or record it with a fresh session if even that fails."""
    text = (message or "").strip()
    message = text.splitlines()[0][:1000] if text else status.capitalize()
    from sqlalchemy import inspect as sa_inspect
    run_id = (sa_inspect(run).identity or (None,))[0]   # no load: the session may refuse one

    def _stamp(row):
        row.status = status
        row.error_message = message
        row.completed_at = datetime.utcnow()
        if row.started_at:
            row.duration_seconds = int((row.completed_at - row.started_at).total_seconds())

    for attempt in ("as is", "after a rollback"):
        try:
            if attempt != "as is":
                db.rollback()
                run = db.merge(run)
            _stamp(run)
            db.commit()
            return run
        except Exception as e:
            logger.warning(f"Could not record the end of sync run #{run_id} ({attempt}): {e}")
            try:
                db.rollback()
            except Exception:
                pass
    from sqlalchemy.orm import sessionmaker
    fresh = sessionmaker(bind=db.get_bind())()
    try:
        row = fresh.get(SyncRun, run_id)
        if row is not None:
            _stamp(row)
            fresh.commit()
            fresh.refresh(row)
            fresh.expunge(row)
            return row
    except Exception as e:
        logger.error(f"Could not record the end of sync run #{run_id}: {e}")
    finally:
        fresh.close()
    return run


def sync_provider(
    provider: Provider,
    sync_type: str,  # "full" | "movies" | "series"
    db: Session,
    progress_callback=None,
    cancel_check=None,
    pause=None,
) -> SyncRun:
    """
    Main entry point for syncing a provider.
    Creates and returns a SyncRun record.
    cancel_check: callable that returns True if sync should be cancelled.
    pause: a services.provider_activity.JobPause shared with the caller's
    other provider work, so one wait budget covers the whole run.
    """
    # Load settings
    from services.tmdb import get_tmdb_token
    bearer_token = get_tmdb_token(db)
    data_dir = get_setting(db, "data_dir", "/data")
    vod_movies_path = Path("/media/vod/movies")
    vod_series_path = Path("/media/vod/shows")
    match_threshold = float(get_setting(db, "tmdb_match_threshold", "0.7"))
    recently_added_days = get_recently_added_days(db)
    require_tmdb = provider.require_tmdb_match if provider.require_tmdb_match is not None else True

    # Create sync run record
    run = SyncRun(
        provider_id=provider.id,
        status="running",
        sync_type=sync_type,
        started_at=datetime.utcnow(),
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    logger.info(f"Starting {sync_type} sync for provider: {provider.name} (run #{run.id})")

    turn = False
    try:
        _wait_for_vod_sync_turn(provider, run, db, progress_callback, cancel_check,
                                "series" if sync_type == "series" else "movies")
        turn = True
        try:
            unhide_vod_paths(db)
        except Exception as e:
            logger.warning(f"Could not move hidden VOD folders: {e}")
        # A new address reaches every file first, locally: a provider that
        # refuses this sync still gets its library off the former host (#149)
        from services import provider_relink
        provider_relink.relink_before_sync(db, provider)

        # Pre-sync disk space check
        if sync_type in ("full", "movies"):
            _check_vod_root_before_sync(db, Movie, vod_movies_path, "films")
            _check_disk_before_sync(vod_movies_path)
        if sync_type in ("full", "series"):
            _check_vod_root_before_sync(db, Series, vod_series_path, "shows")
            _check_disk_before_sync(vod_series_path)

        from services.artwork_language import refresh as _artwork_language
        _artwork_language(db)          # the pictures the .nfo files name are in it (#888)
        tmdb = TMDBService(bearer_token, data_dir, match_threshold)
        client = make_provider_client(provider)
        if isinstance(client, M3UClient):
            client.db = db             # what its playlist says is kept (m3u_source.learn)
        # The sync stands aside for live TV / a recording at every category
        # boundary (services.provider_activity), so a recording that starts
        # mid-sync is not competed with either. One budget for the whole run.
        from services.provider_activity import JobPause
        client.job_pause = pause if pause is not None else JobPause(db, "the provider sync", cancel_check)
        client.job_pause.cancel_check = cancel_check
        client.job_pause.run_id = run.id    # protected waits are booked to this run (routers.sync)
        client.job_pause.provider = provider    # protection holds it only for a recording on its account (#923)
        client.vod_links = vod_links_for(db, provider)
        _note_other_providers(client, provider, db)
        client.repoint_all = provider_relink.m3u_pending(db, provider)
        # Before the first provider call, with the run already visible (so a
        # waiting sync can be seen and cancelled from the dashboard).
        _pause_between_categories(client, db, progress_callback,
                                  "series" if sync_type == "series" else "movies", "", {})

        category_stats = {}
        new_movies_feed = []
        new_series_feed = []

        m_cleanup = None
        s_cleanup = None

        if sync_type in ("full", "movies"):
            m_stats, m_feed, m_cat_stats, m_cleanup = _sync_movies(
                provider, client, tmdb, db,
                vod_movies_path, recently_added_days,
                progress_callback, cancel_check, require_tmdb
            )
            run.movies_new = m_stats["new"]
            run.movies_existing = m_stats["existing"]
            run.movies_failed = m_stats["failed"]
            run.movies_skipped = m_stats["skipped"]
            new_movies_feed = m_feed
            category_stats.update(m_cat_stats)
            # Keep the label and TMDB id of every listed stream (#309), in a
            # session of its own: it never fails or rolls back the sync.
            if m_cleanup and m_cleanup.get("evidence") is not None:
                from services.stream_evidence import record_listing
                db.commit()
                record_listing(db, provider.id, m_cleanup.pop("evidence"),
                               complete=bool(m_cleanup.get("fetch_ok")) and not m_cleanup.get("unread"))
            if isinstance(client, XtreamClient):
                # Other-language copies as versions of the same films (#957).
                # Never fails the run: what it can't read stays as it was.
                from services import dub_versions
                db.commit()   # the run's film counts are kept whatever happens next
                try:
                    dub_versions.sync_versions(db, provider, client, cancel_check, progress_callback, m_stats)
                except SyncCancelledError:
                    raise
                except Exception as e:
                    db.rollback()
                    logger.warning(f"[Versions] {provider.name}: {type(e).__name__}")  # never the text: it can carry the login

        if sync_type in ("full", "series"):
            s_stats, s_feed, s_cat_stats, s_cleanup = _sync_series(
                provider, client, tmdb, db,
                vod_series_path, recently_added_days,
                progress_callback, cancel_check, require_tmdb
            )
            run.series_new = s_stats["new"]
            run.series_existing = s_stats["existing"]
            run.series_failed = s_stats["failed"]
            run.series_skipped = s_stats["skipped"]
            new_series_feed = s_feed
            category_stats.update(s_cat_stats)

        # Prune content the provider has dropped upstream. Only when the sync
        # fetched everything cleanly AND found at least some content (an empty
        # seen set with fetch_ok almost certainly means a transient/empty
        # response — never wipe the whole provider on that basis).
        # Just switched to another address (services/provider_addresses.py):
        # nothing is marked or pruned until a listing on it read everything.
        from services import provider_addresses
        removed = 0
        settled = sync_type == "full"
        for media_type, Model, cleanup in (("movie", Movie, m_cleanup), ("series", Series, s_cleanup)):
            if not (cleanup and cleanup.get("seen_ids")):
                if cleanup is not None and db.query(Model).filter(Model.provider_id == provider.id).count():
                    settled = False
                continue
            prunable = provider_addresses.may_prune(db, provider, media_type, cleanup["seen_ids"],
                                                    bool(cleanup.get("fetch_ok")))
            settled = settled and prunable
            if cleanup.get("fetch_ok") and prunable:
                removed += _prune_removed_content(db, provider, media_type, cleanup["seen_ids"])
            else:
                # Incomplete picture: prune nothing, but what WAS served still
                # clears its mark (see _clear_provider_marks).
                _clear_provider_marks(db, provider, Model, cleanup["seen_ids"])
                db.commit()
        if removed:
            logger.info(f"Sync pruned {removed} item(s) removed upstream by provider {provider.name}")
        provider_addresses.end_probation(db, provider, settled)

        # Categories the provider could not be read for (#267): all of them is a
        # failed run, some a completed one with a warning. Pruning already
        # skipped them (fetch_ok).
        unread = [u for c in (m_cleanup, s_cleanup) if c for u in c.get("unread", ())]
        total_cats = sum(c.get("categories", 0) for c in (m_cleanup, s_cleanup) if c)
        run.status = "completed"
        run.error_message = None
        if unread:
            # Refused from some point on: that is the reason, not the first
            # refusals' plain "HTTP 403"
            reason = _refused_reason(client) or unread[0][1]
            summary = _unread_summary(unread, total_cats, reason)
            logger.warning(f"Sync of {provider.name}: {summary}")
            if len(unread) >= total_cats:
                run.status = "failed"
                run.error_message = (f"The provider could not be read for any of its {total_cats} "
                                     f"categor{'y' if total_cats == 1 else 'ies'} ({reason})")
            else:
                run.error_message = summary
        elif sync_type == "full":
            provider_relink.finish_m3u_pending(db, provider, client)
        run.category_stats = category_stats
        run.new_movies = new_movies_feed[:50]  # Keep last 50 for feed
        run.new_series = new_series_feed[:50]
        run.completed_at = datetime.utcnow()
        run.duration_seconds = int((run.completed_at - run.started_at).total_seconds())

        db.commit()
        pacer = getattr(client, "pacer", None)
        paced = (f"; {total_cats} categories, {len(unread)} unread, {pacer.retries} asked again "
                 f"({pacer.waited:.0f}s waiting), listings {pacer.gap:.0f}s apart at the end"
                 if isinstance(pacer, ListingPacer) else "")
        logger.info(f"Sync complete in {run.duration_seconds}s{paced}")
        _tell_provider_health(db, provider, client, run, unread, total_cats)
        if sync_type in ("full", "series"):
            # New VOD shows Sonarr already holds: one series, now rather than
            # at the next Sonarr scan (#889)
            try:
                from services import one_series
                one_series.unify(db)
            except Exception as e:
                db.rollback()
                logger.error(f"[One series] after the sync of {provider.name}: {e}")

    except SyncCancelledError as e:
        msg = str(e) or "Cancelled by user"
        logger.info(f"Sync cancelled: {msg}")
        run = _finish_run(db, run, "cancelled", msg)
    except SyncError as e:
        logger.error(f"Sync error: {e}")
        run = _finish_run(db, run, "failed", str(e))
    except ProviderConnectionError as e:
        logger.error(f"Sync failed — provider unreachable: {e}")
        run = _finish_run(db, run, "failed", str(e))
    except Exception as e:
        logger.error(f"Sync failed: {e}", exc_info=True)
        run = _finish_run(db, run, "failed", str(e))
    finally:
        if turn:
            _release_vod_sync_turn()

    return run


# A stored label starting with this was seen on the fixed/blocked stream and on
# another stream in one listing: not unique, so it never holds or follows.
SHARED_LABEL = "\x1f"


def _stream_label(stream: dict) -> str:
    """The provider's own label of a VOD stream, as stored on a MatchOverride /
    BlockedStream: its raw name and container, tab-separated."""
    return f"{(stream.get('name') or '').strip()}\t{(stream.get('container_extension') or '').strip().lower()}"


def _own_stream_map(index: "_MovieIndex"):
    """(plays, row_ref) from one read of each .strm of this provider's films:
    plays maps (kind, stream number) to the film whose .strm plays it (None
    when two rows do), row_ref a film to what its .strm plays. A file two rows
    share, or one playing another provider's stream, counts for nobody."""
    plays = {}
    row_ref = {}
    for tid, path in index.own_strm.items():
        if not path or path in index.shared:
            continue
        try:
            current = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        ref = _play_ref(current, unwrap=True)
        if ref is None or index.is_other_provider(_stream_origin(current, unwrap=True)):
            continue
        row_ref[tid] = ref
        plays[ref] = tid if plays.get(ref, tid) == tid else None   # two rows: nobody's
    return plays, row_ref


def _place_relisted_movies(db: Session, client, provider: Provider, index: "_MovieIndex", stats: dict,
                           seen_ids_all: set, unmatched: list, met_streams: dict, listed_refs: set,
                           fetch_ok: bool, may_restore) -> None:
    """After every category of a movie sync, two repairs by what each film's
    .strm plays (one read of each file of ours; the sync reads them anyway).

    #262: a stream no label placed (no TMDB match) that a film's .strm already
    plays is that film, relabelled by the provider (a year or name change):
    it keeps it, counted as existing and seen -- a stream never leaves the
    film whose .strm plays it (#185). Before, the film was pruned after two
    syncs although its stream was still listed.

    #263: a film whose .strm plays a stream of this provider that is no longer
    listed anywhere (a complete fetch only), met this sync under another
    stream id, is pointed at that stream in place (same path: the Jellyfin
    item and its user data stay). While both ids are listed nothing flips,
    as before. Not for M3U (its ids are made from the URL), an opted-out
    film, a file two rows share, or a stream another film's .strm plays.

    #1069: ids renumbered within the same range (the old id is still listed,
    as another film): _follow_renumbered_movies, two syncs in a row."""
    xtream = isinstance(client, XtreamClient)
    if not unmatched and not (fetch_ok and xtream and met_streams):
        if fetch_ok and xtream:
            _follow_renumbered_movies(db, client, provider, index, {}, {}, {}, None, None)  # clears the marks
        return
    plays, row_ref = _own_stream_map(index)

    def ref_of(stream):
        return _play_ref(client.movie_stream_url(stream.get("stream_id"), stream.get("container_extension", "mp4")))

    kept = 0
    for stream, tag in unmatched:
        tid = plays.get(ref_of(stream))
        if tid is None:
            # The provider's TMDB id names a film of ours with this title (a
            # relabel together with a re-upload under a new id, the year too
            # far off for the lookup): it is that film, and the #263 repoint
            # below points its file at this stream. Only for a stream the
            # lookup could not place: before the lookup, a copied hint on a
            # namesake would keep the real namesake out.
            hint = _provider_tmdb_hint(stream)
            meta = index.own_meta.get(hint) if hint is not None else None
            if not meta or index.own_strm.get(hint) in index.shared \
                    or _plain_title(clean_title(stream.get("name", ""))[0]) != _plain_title(meta.get("title")):
                continue
            logger.info(f"[Sync] '{stream.get('name')}' (stream {stream.get('stream_id')}) is "
                        f"'{meta.get('title')}' (TMDB {hint}) by the provider's TMDB id")
            _merge_source_tag(hint, "movie", tag, provider.id, db)
            seen_ids_all.add(hint)
            met_streams.setdefault(hint, []).append(stream)
            _repair_movie_strm(client, stream, hint, provider, db, restore=may_restore(stream, hint))
            stats["skipped"] -= 1
            stats["existing"] += 1
            kept += 1
            continue
        logger.info(f"[Sync] '{stream.get('name')}' (stream {stream.get('stream_id')}) is still "
                    f"'{(index.own_meta.get(tid) or {}).get('title')}' (TMDB {tid}): relabelled by the provider")
        _merge_source_tag(tid, "movie", tag, provider.id, db)
        seen_ids_all.add(tid)
        stats["skipped"] -= 1
        stats["existing"] += 1
        kept += 1

    repointed = 0
    if fetch_ok and xtream:
        for tid, streams in met_streams.items():
            have = row_ref.get(tid)
            if have is None or have in listed_refs or tid not in index.own_strm:
                continue
            target = next((st for st in streams
                           if plays.get(ref_of(st), tid) == tid and ref_of(st) != have and may_restore(st, tid)),
                          None)
            if target is None:
                continue
            record = db.query(Movie).filter(Movie.tmdb_id == tid, Movie.provider_id == provider.id).first()
            if record is None or record.strm_disabled or not record.strm_path:
                continue
            strm = Path(record.strm_path)
            expected = client.movie_stream_url(target.get("stream_id"), target.get("container_extension", "mp4"))
            try:
                _write_strm(strm, expected)
                chown_path(strm)
            except OSError as e:
                logger.warning(f"[Sync] Could not point {strm.name} at its new stream: {e}")
                continue
            plays[ref_of(target)] = tid
            record.date_updated = datetime.utcnow()
            repointed += 1
            logger.info(f"[Sync] {strm.name}: stream {have[1]} is no longer listed; "
                        f"now plays stream {target.get('stream_id')}")
    if fetch_ok and xtream:
        repointed += _follow_renumbered_movies(db, client, provider, index, met_streams, plays, row_ref,
                                               may_restore, ref_of)
    if kept or repointed:
        db.commit()
        logger.info(f"[Sync] {provider.name}: {kept} relabelled film(s) kept, "
                    f"{repointed} .strm file(s) moved to a re-listed stream")


def _follow_renumbered_movies(db: Session, client, provider: Provider, index: "_MovieIndex", met_streams: dict,
                              plays: dict, row_ref: dict, may_restore, ref_of) -> int:
    """#1069: the provider renumbered its films within the ids it already used
    (film A's .strm plays 102, and 102 is now film B). #263 leaves a .strm
    alone while its stream is still listed, so A kept playing B for good.

    Called after a complete Xtream fetch only. A film is a candidate when
    - the stream its .strm plays is listed as other film(s) of ours, each with
      another title, and not as this film; and
    - this film was listed under exactly one other stream, listed as no other
      film of ours.
    The first sync that finds it marks the film (renumbered_to/_since); a sync
    at least PRUNE_MIN_AGE later (the next night) that finds the same moves its
    .strm in place (same path: the Jellyfin item and its user data stay). Any
    complete sync that doesn't find it clears the mark. A target another
    film's .strm plays is taken only when that film moves away in the same run
    (films trading ids). Not for an opted-out film or a file two rows share.
    Returns how many .strm files moved."""
    met_by = {}
    for tid, streams in met_streams.items():
        for st in streams:
            ref = ref_of(st)
            if ref is not None:
                met_by.setdefault(ref, set()).add(tid)

    def title(tid):
        return _plain_title((index.own_meta.get(tid) or {}).get("title"))

    found = {}   # tmdb_id -> (old ref, new ref, stream)
    for tid, streams in met_streams.items():
        have = row_ref.get(tid)
        if have is None or tid not in index.own_strm or not title(tid):
            continue
        listed_as = met_by.get(have, set())
        if not listed_as or tid in listed_as or any(not title(o) or title(o) == title(tid) for o in listed_as):
            continue
        targets = {}
        for st in streams:
            ref = ref_of(st)
            if ref is not None and ref != have:
                targets.setdefault(ref, st)
        # Listed twice (another version, another category): the first of its own
        # streams, as for a new film; the one marked last time while it is listed.
        own = [(ref, st) for ref, st in targets.items() if met_by.get(ref) == {tid} and may_restore(st, tid)]
        if own:
            found[tid] = [(have, ref, st) for ref, st in own]

    now = datetime.utcnow()
    rows = {r.tmdb_id: r for r in db.query(Movie).filter(Movie.provider_id == provider.id,
                                                         Movie.renumbered_to.isnot(None))}
    ids = [t for t in found if t not in rows]
    for i in range(0, len(ids), 500):
        for r in db.query(Movie).filter(Movie.provider_id == provider.id, Movie.tmdb_id.in_(ids[i:i + 500])):
            rows[r.tmdb_id] = r
    def mark_of(hit):
        (have, ref, _) = hit
        return f"{have[0]}:{have[1]}->{ref[0]}:{ref[1]}"

    found = {tid: next((h for h in hits if tid in rows and rows[tid].renumbered_to == mark_of(h)), hits[0])
             for tid, hits in found.items()}
    confirmed = {}
    for tid, record in rows.items():
        hit = found.get(tid)
        if hit is None or record.strm_disabled or not record.strm_path:
            record.renumbered_to = record.renumbered_since = None
            continue
        have, ref, st = hit
        mark = mark_of(hit)
        if record.renumbered_to != mark or record.renumbered_since is None:
            record.renumbered_to, record.renumbered_since = mark, now
            logger.info(f"[Sync] '{record.title}': its .strm plays stream {have[1]}, now listed as another "
                        f"film; the film is listed as stream {ref[1]}. Moved if the next sync agrees")
        elif now - record.renumbered_since >= PRUNE_MIN_AGE:
            confirmed[tid] = hit

    # A target another film plays is free only if that film moves away too:
    # a film blocks the films that take its stream, and those the films that
    # take theirs (one pass from each blocked film, not one per link).
    takers = {}   # tmdb_id -> the films whose new stream it plays now
    blocked = []
    for tid, (have, ref, st) in confirmed.items():
        if ref not in plays:
            continue
        holder = plays[ref]
        if holder in confirmed:
            takers.setdefault(holder, []).append(tid)
        elif holder != tid:
            blocked.append(tid)

    def cascade(start, on_each=None):
        seen = set()
        todo = list(start)
        while todo:
            tid = todo.pop()
            if tid in seen:
                continue
            seen.add(tid)
            if on_each is not None:
                on_each(tid)
            todo.extend(takers.get(tid, ()))
        return seen

    for tid in cascade(blocked):
        del confirmed[tid]

    moved, failed = {}, []
    for tid, (have, ref, st) in confirmed.items():
        strm = Path(rows[tid].strm_path)
        try:
            old_url = strm.read_text(encoding="utf-8").strip()
            _write_strm(strm, client.movie_stream_url(st.get("stream_id"), st.get("container_extension", "mp4")))
            chown_path(strm)
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(f"[Sync] Could not point {strm.name} at its renumbered stream: {e}")
            failed.append(tid)
            continue
        moved[tid] = old_url

    def put_back(tid):
        # A film that took the stream of one that could not move would share
        # it: it plays its old stream again (and its mark stays for a retry).
        old_url = moved.pop(tid, None)
        if old_url is None:
            return
        try:
            _write_strm(Path(rows[tid].strm_path), old_url)
        except OSError as e:
            logger.warning(f"[Sync] Could not put {Path(rows[tid].strm_path).name} back: {e}")

    cascade(failed, put_back)
    for tid in moved:
        have, ref, st = confirmed[tid]
        record = rows[tid]
        plays[ref] = tid
        record.renumbered_to = record.renumbered_since = None
        record.date_updated = now
        logger.info(f"[Sync] {Path(record.strm_path).name}: stream {have[1]} is now listed as another film "
                    f"(two syncs in a row); now plays stream {st.get('stream_id')}")
    moved = len(moved)
    if rows:
        db.commit()
    return moved


def _decide_relisted(db: Session, client, provider: Provider, index: "_MovieIndex", stats: dict,
                     held: list, labels: dict, listed_keys: set, fetch_ok: bool, followed: set,
                     seen_ids_all: set, existing_ids: set, met_streams: dict, place) -> bool:
    """N1: streams held because they carry the exact label of a fixed
    (MatchOverride) or blocked (BlockedStream) stream of this provider, decided
    once the whole listing is known. Returns fetch_ok (False when a placement
    lookup failed: the seen set is then incomplete).

    - The labelled stream's own key is still listed (or two rows share the
      label): not a re-listing -- placed as usual.
    - Part of the listing is missing: still held (skipped tonight; nothing is
      pruned on such a night anyway).
    - Exactly one row with that label, its key gone from a complete listing,
      exactly one new stream with the label, played by no film of ours:
      a fix follows it (the override moves to the new key; #263's repoint
      then points the fixed film's .strm there, in place), with an Activity
      entry and a flag the admin can undo; a block does not move (a same-label
      re-upload is also how a provider replaces a bad file): the stream is
      placed as usual and flagged for the admin, and the block stops holding.
    """
    from models.database import MatchOverride, MatchSuspect, log_activity
    from services.wrong_match import stream_key_for_url
    ours = None

    def played_by_ours(stream):
        nonlocal ours
        if ours is None:
            ours = set()
            for path in index.own_strm.values():
                try:
                    ours.add(_play_ref(Path(path).read_text(encoding="utf-8").strip(), unwrap=True))
                except (OSError, UnicodeDecodeError, TypeError):
                    continue
        return _play_ref(client.movie_stream_url(stream.get("stream_id"),
                                                 stream.get("container_extension", "mp4"))) in ours

    def flag(tmdb_id, reason, title):
        s = db.query(MatchSuspect).filter(MatchSuspect.tmdb_id == tmdb_id,
                                          MatchSuspect.media_type == "movie").first()
        if s is None:
            db.add(MatchSuspect(tmdb_id=tmdb_id, media_type="movie", title=title, reason=reason))
        else:
            s.reason, s.dismissed = reason, False

    by_label, seen_ids = {}, set()
    for stream, tag, label in held:
        sid = str(stream.get("stream_id"))
        if (label, sid) in seen_ids:
            continue    # the same stream in two categories is one stream
        seen_ids.add((label, sid))
        by_label.setdefault(label, []).append((stream, tag))
    for label, entries in by_label.items():
        owners = labels.get(label, [])
        gone = [(kind, row) for kind, row in owners if row.stream_key not in listed_keys]
        name = label.split("\t")[0]
        if not gone or len(owners) != 1:
            if len(gone) < len(owners):
                # The fixed/blocked stream and another one carry this label in one
                # listing: when the fixed one goes, the other is no re-listing of
                # it. Remembered, so the label never holds or follows again.
                for _kind, row in owners:
                    row.label = SHARED_LABEL + label
                db.commit()
                logger.info(f"[Sync] '{name}': listed on a fixed/blocked stream and on another one; "
                            f"that label won't be followed")
            elif gone:
                logger.info(f"[Sync] '{name}': {len(owners)} fixed/blocked streams share this label; "
                            f"re-listed streams placed as usual")
            for stream, tag in entries:
                tid, failed = place(stream, tag)
                fetch_ok = fetch_ok and not failed
            continue
        if not (fetch_ok and isinstance(client, XtreamClient)):
            logger.info(f"[Sync] '{name}': the fixed/blocked stream is not listed, but part of the catalogue "
                        f"wasn't read; {len(entries)} stream(s) with its label held until a complete sync")
            stats["skipped"] += len(entries)
            continue
        kind, row = gone[0]
        stream, tag = entries[0]
        new_key = stream_key_for_url(client.movie_stream_url(stream.get("stream_id"),
                                                             stream.get("container_extension", "mp4")))
        if len(entries) != 1 or played_by_ours(stream) or db.query(MatchOverride.id).filter(
                MatchOverride.provider_id == provider.id, MatchOverride.media_type == "movie",
                MatchOverride.stream_key == new_key).first():
            logger.info(f"[Sync] '{name}': stream {row.stream_key} is gone, but {len(entries)} stream(s) carry "
                        f"its label (or one already plays a film); nothing follows, placed as usual")
            for s_, t_ in entries:
                tid, failed = place(s_, t_)
                fetch_ok = fetch_ok and not failed
            continue
        if kind == "override":
            old_key, tid = row.stream_key, row.tmdb_id
            row.moved_from, row.stream_key = old_key, new_key
            if tid in existing_ids:
                _merge_source_tag(tid, "movie", tag, provider.id, db)
                seen_ids_all.add(tid)
                met_streams.setdefault(tid, []).append(stream)
                followed.add((tid, str(stream.get("stream_id"))))
                stats["existing"] += 1
                flag(tid, "relist_followed", row.title)
            db.commit()
            logger.info(f"[Sync] Stream {old_key} (fixed: TMDB {tid}) was re-listed as {new_key} "
                        f"with the same label; the fix follows it")
            undo = (" If the new stream is another film, choose Undo under Possible wrong movies."
                    if tid in existing_ids else " The film is added from it on the next sync.")
            log_activity(db, "fix_it_followed",
                         f"Your provider re-listed the stream of '{row.title}' (fixed with Fix it) under a new "
                         f"id; the fix followed it.{undo}", {"tmdb_id": tid, "from": old_key, "to": new_key})
        else:
            tid, failed = place(stream, tag)
            fetch_ok = fetch_ok and not failed
            if not tid:
                # Not added (a lookup error, or no match): nothing to ask about
                # yet; the label stays, so it is held and decided again.
                continue
            flag(tid, "relist_blocked", row.title)
            row.label = None   # asked once, with the flag written; the admin decides from here
            db.commit()
            logger.info(f"[Sync] Stream {new_key} carries the label of blocked stream {row.stream_key}; "
                        f"imported and flagged for the admin")
            log_activity(db, "blocked_relisted",
                         f"Your provider re-listed a stream labelled like one you blocked ('{row.title}'). "
                         f"It was added and flagged under Possible wrong movies: remove it there if it is "
                         f"still the wrong film.", {"tmdb_id": tid, "blocked": row.stream_key, "new": new_key})
    return fetch_ok


def _sync_movies(
    provider: Provider,
    client: XtreamClient,
    tmdb: TMDBService,
    db: Session,
    output_dir: Path,
    recently_added_days: int,
    progress_callback=None,
    cancel_check=None,
    require_tmdb: bool = True,
) -> Tuple[dict, list, dict]:
    """Sync all whitelisted movie categories for a provider"""

    whitelisted_cats = db.query(ProviderCategory).filter(
        ProviderCategory.provider_id == provider.id,
        ProviderCategory.type == "movie",
        ProviderCategory.whitelisted == True
    ).all()

    logger.info(f"Movies: {len(whitelisted_cats)} whitelisted categories")
    failed_lookups = _FailedLookups(db, provider.id, "movie")
    lookup_now = datetime.utcnow()
    evidence_entries = []   # (stream key, label, provider's TMDB id) of every listed stream (#309)

    stats = {"new": 0, "existing": 0, "failed": 0, "skipped": 0}
    feed = []
    category_stats = {}

    # Track TMDB IDs seen this run to dedupe across categories
    seen_tmdb_ids = set()
    dup_ids = set()  # films another source owns, met this run (duplicate recorded)
    # Comprehensive set of every tmdb_id this provider still offers (new OR
    # existing). Used after a successful run to delete rows for content the
    # provider has dropped upstream.
    seen_ids_all = set()
    # True only if every whitelisted category was fetched successfully. If any
    # fetch failed, the seen set is incomplete and we must NOT prune.
    fetch_ok = True
    # Categories that could not be read, as (name, reason): reported on the run (#267)
    unread = []

    # Load existing TMDB IDs from this provider to avoid re-processing
    existing_provider_tmdb_ids = {
        m.tmdb_id for m in db.query(Movie.tmdb_id).filter(
            Movie.provider_id == provider.id
        ).all()
    }

    # Build title→tmdb_ids lookup so we can skip TMDB API for known items.
    # A list: two different films can share a title and year (#185).
    known_titles = {}
    for m in db.query(Movie.title, Movie.year, Movie.tmdb_id).filter(
            Movie.provider_id == provider.id).all():
        known_titles.setdefault((m.title.lower(), m.year), []).append(m.tmdb_id)

    index = _MovieIndex(db, provider)

    details_memo = {}

    def _details(i):
        """TMDB details, once per id per sync (TMDBService also caches them)."""
        if i not in details_memo:
            try:
                details_memo[i] = tmdb.get_movie_details(i)
            except Exception:
                details_memo[i] = None
        return details_memo[i]

    def _namesake_of(hint, row_id):
        other = _details(hint)
        row = index.own_meta.get(row_id)
        return bool(other and row and other.get("tmdb_id") == hint and _same_film_name(other, row))

    def _may_restore(stream, tmdb_id, guessed=False):
        """#185 E25: a missing .strm is restored only from the row's own stream:
        its provider id names the row, or the row is the only film with its
        title and year (any source) -- then there is no namesake to confuse it
        with, exactly as in 755ea67."""
        if index.own_strm.get(tmdb_id) in index.shared:
            return False  # a #155 legacy file two rows share: never rewritten (E18)
        if tmdb_id < 0:  # a provider-only title: its id is made from its own stream
            return tmdb_id == -(provider.id * NEGATIVE_ID_BLOCK + _stream_num(stream))
        return _provider_tmdb_hint(stream) == tmdb_id or index.only_one_with_title(tmdb_id)

    # #185 D6: a row created by its namesake's stream plays the wrong film. It
    # is only logged (once per row per sync): a panel that swaps two namesakes'
    # ids shows exactly the same signals, and rewriting would cross a right row.
    hinted_streams = {}   # (title key, provider id) -> first stream carrying it
    swap_suspects = {}    # row id -> (stream its .strm plays, that stream's id)
    swap_logged = set()

    def _log_suspected_swap(lookup_key, r, a, b, b_hint):
        if r in swap_logged or b_hint == r:
            return
        strm = index.own_strm.get(r)
        if not strm or strm in index.shared:
            return
        row, mine, theirs = index.own_meta.get(r), _details(r), _details(b_hint)
        if not (row and mine and theirs and mine.get("tmdb_id") == r and theirs.get("tmdb_id") == b_hint
                and _same_film_name(mine, row) and _same_film_name(theirs, row)):
            return
        if _nfo_tmdb_ids(Path(strm).parent, [Path(strm).with_suffix(".nfo").name]) != {r}:
            return
        swap_logged.add(r)
        logger.info(f"[Sync] Suspected swapped namesake ids: row TMDB {r} plays stream {b.get('stream_id')} "
                    f"(provider id {b_hint}); stream {a.get('stream_id')} has provider id {r}. "
                    f"Not changed: fix it with Wrong movie.")

    # #185 D2: namesake claims (a stream whose provider id names a namesake of
    # the film its name found), decided once every category has been seen.
    claims = []
    # Streams this sync did not place on a row of ours (another source's film,
    # or no match), by title: once a claim adds a film with that title, they
    # are placed the way the next sync's title map will place them (S4).
    unplaced = {}
    # #262/#263: what the provider lists this sync, by what a .strm would play;
    # streams with no match at all; the streams each existing film was met with.
    listed_refs = set()
    unmatched = []        # (stream, source tag)
    met_streams = {}      # tmdb_id -> [stream]

    def _import_movie(stream, metadata, source_tag, lookup_key, claim=False):
        """Write a new film's .strm/.nfo and add its row (committed with the
        category). "new", "duplicate" (another source owns it: nothing
        written) or "failed". A `claim` (a film found through a provider id)
        records a duplicate only and never takes a row over (#185 E26)."""
        tmdb_id = metadata["tmdb_id"]
        # Compute file path early so duplicate record has it
        title = metadata["title"]
        year_str = metadata.get("year")
        folder_name = _claim_vod_name(db, "movie", output_dir, title, year_str, tmdb_id)
        if folder_name == vod_folder_name(title, year_str) and \
                _folder_owned_elsewhere(index, output_dir / folder_name, tmdb_id, claim):
            # Another film owns that folder without a .strm row there (#185)
            folder_name = vod_folder_name(title, year_str, tag=f" [tmdbid-{tmdb_id}]" if tmdb_id > 0
                                          else f" [id-{abs(tmdb_id)}]")
        movie_dir = output_dir / folder_name
        strm_file = movie_dir / f"{folder_name}.strm"
        nfo_file = movie_dir / f"{folder_name}.nfo"

        # Check if exists from another provider (duplicate)
        if claim and db.query(Movie.id).filter(Movie.tmdb_id == tmdb_id).first():
            _record_duplicate_only(tmdb_id, f"provider_{provider.id}", str(strm_file), db)
            return "duplicate"
        dup_answer = check_and_record_duplicate(tmdb_id, "movie", f"provider_{provider.id}", str(strm_file),
                                                provider, db)
        if dup_answer == TAKEOVER:
            _take_over_files(db, "movie", tmdb_id, client, stream, provider)
        if dup_answer:
            return "duplicate"

        # Compute tags
        now = datetime.utcnow()
        list_tags = get_list_tags_for_tmdb_id(tmdb_id, "movie", db)
        tags = compute_tags(source_tag, now, list_tags, recently_added_days, media_type="movie")

        # Apply tag rules
        metadata["tags"] = tags
        rule_tags = apply_tag_rules({**metadata, "rating": imdb_score(db, "movie", tmdb_id, metadata.get("rating"))}, "movie",
                                    f"provider_{provider.id}", source_tag, db)
        for rt in rule_tags:
            if rt not in tags:
                tags.append(rt)

        try:
            movie_dir.mkdir(parents=True, exist_ok=True)
            chown_path(movie_dir)

            # Write strm
            stream_url = client.movie_stream_url(
                stream.get("stream_id"),
                stream.get("container_extension", "mp4")
            )
            _write_strm(strm_file, stream_url)
            chown_path(strm_file)

            # Write full NFO with all metadata
            write_movie_nfo(nfo_file, metadata, tags)
            chown_path(nfo_file)

            # Record in DB (batched — committed per category)
            movie_record = Movie(
                tmdb_id=tmdb_id,
                title=title,
                year=year_str,
                overview=metadata.get("overview"),
                runtime=metadata.get("runtime"),
                rating=metadata.get("rating"),
                genres=metadata.get("genres", []),
                poster_path=metadata.get("poster_path"),
                backdrop_path=metadata.get("backdrop_path"),
                source=f"provider_{provider.id}",
                provider_id=provider.id,
                strm_path=str(strm_file),
                nfo_path=str(nfo_file),
                source_tag=source_tag,
                tags=tags,
                date_added=now,
            )
            db.add(movie_record)

            existing_provider_tmdb_ids.add(tmdb_id)
            known_titles.setdefault(lookup_key, []).append(tmdb_id)
            index.add(tmdb_id, str(strm_file), title, year_str)

            # Add to feed
            if len(feed) < 100:
                feed.append({
                    "tmdb_id": tmdb_id,
                    "title": title,
                    "year": year_str,
                    "poster": metadata.get("poster_path"),
                    "tags": tags,
                    "type": "movie",
                    "added_at": now.isoformat(),
                })

            logger.debug(f"+ {folder_name} [{', '.join(tags)}]")
            return "new"
        except Exception as e:
            logger.error(f"Failed to create files for {title}: {e}")
            return "failed"

    def _place_released(stream, tag):
        """A held stream (N1) that is not a re-listing after all: placed the
        way a category places it -- the title map, else a TMDB lookup; an
        existing film is met, a new one imported. Returns (tmdb id or None,
        lookup failed)."""
        clean_name, year = clean_title(stream.get("name", ""))
        if not clean_name:
            unmatched.append((stream, tag))   # its .strm may still play it (#621)
            stats["skipped"] += 1
            return None, False
        lookup_key = (clean_name.lower(), year)
        kid, metadata = _known_id(lookup_key, stream), None
        if kid is None:
            try:
                metadata = tmdb.search_movie(clean_name, year, strict=True)
            except Exception:
                return None, True
            kid = metadata["tmdb_id"] if metadata else None
        if kid is None:
            unmatched.append((stream, tag))
            stats["skipped"] += 1
            return None, False
        if kid in existing_provider_tmdb_ids or kid in seen_tmdb_ids:
            _merge_source_tag(kid, "movie", tag, provider.id, db)
            seen_ids_all.add(kid)
            _repair_movie_strm(client, stream, kid, provider, db, restore=_may_restore(stream, kid))
            met_streams.setdefault(kid, []).append(stream)
            stats["existing"] += 1
            return kid, False
        metadata = metadata or _details(kid)
        if not metadata:
            stats["skipped"] += 1
            return None, False
        result = _import_movie(stream, metadata, tag, lookup_key)
        if result == "new":
            seen_tmdb_ids.add(kid)
            seen_ids_all.add(kid)
            stats["new"] += 1
            return kid, False
        stats["failed" if result == "failed" else "existing"] += 1
        return (kid if result == "duplicate" else None), False

    def _known_id(lookup_key, stream):
        ids = known_titles.get(lookup_key)
        if not ids:
            return None
        rivals = [t for t in index.own_by_title.get(_plain_title(lookup_key[0]), ())
                  if t not in ids and _in_library(t) and index.own_strm.get(t) not in index.shared]
        return _known_title_id(
            ids, stream,
            lambda i: _movie_row_plays_stream(client, stream, index.own_strm.get(i), index),
            _namesake_of, rivals)

    def _in_library(i):
        return i in existing_provider_tmdb_ids or i in seen_tmdb_ids

    def _relabelled_id(stream, clean_name):
        """The film of ours a stream with an unknown label already plays: the
        only row of this provider with the same title (any year), when its
        .strm plays this very stream. A relabel onto a year where TMDB has a
        namesake would otherwise be matched to that namesake, imported next to
        ours, and ours pruned (#262). Not when the provider's TMDB id names
        another film (a corrected label goes through the lookup, as before),
        nor when we have two films of that title: the lookup tells them apart
        by year, as before."""
        rows = [t for t in index.own_by_title.get(_plain_title(clean_name), ()) if _in_library(t)]
        if len(rows) != 1 or index.own_strm.get(rows[0]) in index.shared:
            return None
        if _movie_row_plays_stream(client, stream, index.own_strm.get(rows[0]), index) is not True:
            return None
        hint = _provider_tmdb_hint(stream)
        return rows[0] if hint is None or hint == rows[0] else None

    def _owning_row(stream, clean_name):
        """After the lookup matched a film we don't have: the one film of ours
        with the same title (any year) whose .strm plays this very stream,
        unless the provider's TMDB id names another film. With remakes of one
        title in the library, the label's year can name a TMDB namesake none
        of them is; the stream still stays with the film that plays it (#185)."""
        rows = [t for t in index.own_by_title.get(_plain_title(clean_name), ())
                if _in_library(t) and index.own_strm.get(t) not in index.shared
                and _movie_row_plays_stream(client, stream, index.own_strm.get(t), index) is True]
        if len(rows) != 1:
            return None
        hint = _provider_tmdb_hint(stream)
        return rows[0] if hint is None or hint == rows[0] else None

    own_plays = []  # [plays] of _own_stream_map, read once, on first need

    def _keeps_its_film(stream, clean_name, year, found_id):
        """#310: the film this stream's .strm already plays, when the search
        found another film the label still fits it: an existing row keeps its
        film (and its watched state, playlist entries), so a matcher change
        reaches new imports only; a wrong one is Fix it's. A stream the label
        no longer names (a provider reusing its number), or whose provider id
        names the new film, moves as before."""
        hint = _provider_tmdb_hint(stream)
        if hint is not None and hint == found_id:
            return None
        if found_id in index.own_strm and \
                _movie_row_plays_stream(client, stream, index.own_strm.get(found_id), index) is True:
            return None  # the usual case: one file read, no map
        if not own_plays:
            own_plays.append(_own_stream_map(index)[0])
        tid = own_plays[0].get(_play_ref(client.movie_stream_url(
            stream.get("stream_id"), stream.get("container_extension", "mp4"))))
        if tid is None or tid == found_id or not _in_library(tid) or (hint is not None and hint != tid):
            return None
        meta = index.own_meta.get(tid) or {}
        if not label_names_film(clean_name, year, meta.get("title"), meta.get("year"),
                                getattr(tmdb, "match_threshold", 0.7)):
            return None
        return tid

    # Streams an admin reported as mislabelled ("Wrong movie"): never imported
    # again, whatever the provider calls them and whichever category they're in.
    from services.wrong_match import blocked_keys, is_blocked, override_keys, override_for, stream_key_for_url
    blocked = blocked_keys(db, provider.id, "movie")
    blocked_skips = 0
    # Streams an admin re-matched ("this stream is really film X"): the label is
    # wrong, so the override is used instead of matching it.
    overrides = override_keys(db, provider.id, "movie")
    # N1: a fixed or blocked stream the provider re-lists under a new id. Their
    # rows by key (the label each one is listed with is stored as the sync
    # meets it), and the stored labels: a listed stream of no row whose label is
    # one of them is held until the whole listing is known, and decided at the
    # end (the fix follows it, the admin is asked about a block, or it is placed
    # as usual). Xtream only: an M3U key is made from the URL.
    relist_rows = {}      # stream key -> ("override" | "block", row)
    relist_labels = {}    # label -> [(kind, row)]
    relist_held = []      # (stream, source tag, label)
    listed_keys = set()
    listed_labels = {}    # label -> keys listed with it this sync (N1-D2)
    if isinstance(client, XtreamClient):
        from models.database import BlockedStream, MatchOverride
        for o in db.query(MatchOverride).filter(MatchOverride.provider_id == provider.id,
                                                MatchOverride.media_type == "movie").all():
            relist_rows[o.stream_key] = ("override", o)
        for b in db.query(BlockedStream).filter(BlockedStream.provider_id == provider.id,
                                                BlockedStream.media_type == "movie").all():
            relist_rows.setdefault(b.stream_key, ("block", b))
        for kind, row in relist_rows.values():
            if row.label and not row.label.startswith(SHARED_LABEL):
                relist_labels.setdefault(row.label, []).append((kind, row))

    def _key_of(stream):
        return stream_key_for_url(client.movie_stream_url(stream.get("stream_id"),
                                                          stream.get("container_extension", "mp4")))

    output_dir.mkdir(parents=True, exist_ok=True)

    for cat in whitelisted_cats:
        cat_new = 0
        cat_existing = 0
        cat_failed = 0
        cat_skipped = 0

        refused = _refused_reason(client)
        if refused:   # the provider refuses this server: no more requests, no waits (#149)
            fetch_ok = False
            unread.append((cat.category_name, refused))
            continue

        _pause_between_categories(client, db, progress_callback, "movies", cat.category_name, stats)
        logger.info(f"Processing category: {cat.category_name}")

        # Notify UI immediately so user sees which category is loading
        if progress_callback:
            progress_callback("movies", cat.category_name, stats,
                              item_title="Loading streams...", item_pos=0, item_total=0)

        try:
            streams = _read_category(client, client.get_vod_streams, cat, cancel_check)
        except SyncCancelledError:
            raise
        except Exception as e:
            logger.error(f"Failed to fetch streams for {cat.category_name}: {e}")
            fetch_ok = False  # a failed fetch means our "seen" set is incomplete
            unread.append((cat.category_name, _provider_error_reason(e)))
            continue

        _prev_count = cat.title_count
        # Some TMDB lookup in this category failed tonight (see the count below).
        cat_lookup_failed = False
        if _category_went_empty(db, cat, len(streams)):
            logger.warning(
                f"Category '{cat.category_name}' returned 0 titles but held "
                f"{_prev_count} last time — treating as a failed fetch, not as "
                f"an emptied category. Nothing will be pruned from this sync."
            )
            fetch_ok = False
            unread.append((cat.category_name, f"it returned no titles (it held {_prev_count} last time)"))
            continue

        total_in_cat = len(streams)
        for listed in streams:
            listed_url = client.movie_stream_url(listed.get("stream_id"), listed.get("container_extension", "mp4"))
            ref = _play_ref(listed_url)
            if ref:
                listed_refs.add(ref)
            # What the provider says about it, kept for the wrong-movie check (#309)
            evidence_entries.append((stream_key_for_url(listed_url), listed.get("name"),
                                     _provider_tmdb_hint(listed)))
            if relist_rows:
                listed_keys.add(_key_of(listed))
                listed_labels.setdefault(_stream_label(listed), set()).add(_key_of(listed))

        # Phase 1: Clean titles and split into known vs needs-TMDB
        cleaned = []
        for stream in streams:
            if relist_rows:
                key = _key_of(stream)
                owner = relist_rows.get(key)
                if owner is not None:
                    if owner[1].label not in (_stream_label(stream), SHARED_LABEL + _stream_label(stream)):
                        owner[1].label = _stream_label(stream)   # stored, or the provider renamed it
                elif relist_labels and _stream_label(stream) in relist_labels:
                    # Labelled exactly like a fixed or blocked stream: decided
                    # once every category has been listed (N1)
                    relist_held.append((stream, cat.source_tag, _stream_label(stream)))
                    continue
            if blocked and is_blocked(
                    blocked, stream.get("stream_id"),
                    client.movie_stream_url(stream.get("stream_id"), stream.get("container_extension", "mp4"))):
                blocked_skips += 1
                continue
            raw_name = stream.get("name", "")
            clean_name, year = clean_title(raw_name)
            cleaned.append((stream, raw_name, clean_name, year))

        # Phase 2: Batch TMDB lookups for items that need it
        # Pre-resolve: check which items we can skip entirely
        needs_tmdb = []  # (index, clean_name, year)
        tmdb_results = {}  # index → metadata
        failed_idx = set()  # indices whose lookup failed (not "no match", #377)
        known_by_idx = {}  # index → tmdb_id of an already-imported film (no lookup)

        for idx, (stream, raw_name, clean_name, year) in enumerate(cleaned):
            if not clean_name:
                continue
            if overrides and override_for(overrides, stream.get("stream_id"), client.movie_stream_url(
                    stream.get("stream_id"), stream.get("container_extension", "mp4"))) is not None:
                continue  # re-matched by an admin — no lookup of the (wrong) label

            # Check if we already know this title → skip TMDB API call
            lookup_key = (clean_name.lower(), year)
            tmdb_id = _known_id(lookup_key, stream)
            if tmdb_id is not None and _in_library(tmdb_id):
                known_by_idx[idx] = tmdb_id
                continue  # Will be counted as existing in phase 3
            if not known_titles.get(lookup_key):
                tmdb_id = _relabelled_id(stream, clean_name)
                if tmdb_id is not None:
                    logger.info(f"[Sync] '{stream.get('name')}' (stream {stream.get('stream_id')}) is still "
                                f"'{index.own_meta[tmdb_id].get('title')}' (TMDB {tmdb_id}): its .strm plays it")
                    known_by_idx[idx] = tmdb_id
                    continue
            needs_tmdb.append((idx, clean_name, year))

        # Parallel TMDB lookups for items that actually need it
        if needs_tmdb:
            logger.info(f"  {cat.category_name}: {len(needs_tmdb)} items need TMDB lookup (skipping {total_in_cat - len(needs_tmdb)} known)")

            def _tmdb_lookup(args):
                idx, name, yr = args
                try:
                    return idx, tmdb.search_movie(name, yr, strict=True), False
                except Exception:
                    return idx, None, True

            lookup_failed = 0
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {pool.submit(_tmdb_lookup, item): item for item in needs_tmdb}
                for future in as_completed(futures):
                    idx, metadata, failed = future.result()
                    if failed:
                        lookup_failed += 1
                        failed_idx.add(idx)
                    elif metadata:
                        tmdb_results[idx] = metadata
            if lookup_failed:
                cat_lookup_failed = True
                # A stream whose lookup errored is neither matched nor "seen", so
                # the seen set is incomplete — exactly like a failed category fetch.
                logger.warning(
                    f"  {cat.category_name}: {lookup_failed} TMDB lookup(s) failed — "
                    f"nothing will be pruned from this sync"
                )
                fetch_ok = False

        # Phase 3: Process all items sequentially (DB writes, file creation, progress)
        items_since_disk_check = 0
        for item_idx, (stream, raw_name, clean_name, year) in enumerate(cleaned, 1):
            if cancel_check and cancel_check():
                raise SyncCancelledError()

            items_since_disk_check += 1
            if items_since_disk_check >= DISK_CHECK_INTERVAL:
                _check_disk_during_sync(output_dir)
                items_since_disk_check = 0

            # Notify progress for every item
            if progress_callback:
                progress_callback("movies", cat.category_name, stats,
                                  item_title=clean_name or raw_name, item_pos=item_idx, item_total=total_in_cat)

            if not clean_name:
                # A label the cleaner rejects: a film whose .strm plays this
                # stream is still that film, relabelled (#621, as #262)
                unmatched.append((stream, cat.source_tag))
                cat_skipped += 1
                stats["skipped"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            # Try title-based skip first (no TMDB needed)
            lookup_key = (clean_name.lower(), year)
            idx = item_idx - 1  # 0-based index into cleaned

            # Get metadata: from parallel batch or title-based lookup
            metadata = tmdb_results.get(idx)
            known_id = None
            override_hit = overrides and override_for(overrides, stream.get("stream_id"), client.movie_stream_url(
                stream.get("stream_id"), stream.get("container_extension", "mp4"))) is not None
            if metadata and not override_hit and not _in_library(metadata["tmdb_id"]):
                owner = _owning_row(stream, clean_name)
                if owner is not None:
                    logger.info(f"[Sync] '{stream.get('name')}' (stream {stream.get('stream_id')}) is still "
                                f"'{index.own_meta[owner].get('title')}' (TMDB {owner}), not TMDB "
                                f"{metadata['tmdb_id']}: its .strm plays it")
                    metadata = None
                    known_by_idx[idx] = owner
            if metadata and not override_hit:
                kept = _keeps_its_film(stream, clean_name, year, metadata.get("tmdb_id"))
                if kept is not None:
                    logger.debug(f"[Sync] '{stream.get('name')}' (stream {stream.get('stream_id')}) stays "
                                f"'{index.own_meta[kept].get('title')}' (TMDB {kept}), the film its .strm "
                                f"plays; the search now finds TMDB {metadata.get('tmdb_id')}")
                    known_by_idx[idx] = kept
                    metadata = None
            if metadata and not override_hit:
                # Same name and year as another film: a claim, decided at the end (#185 D2)
                other = _namesake_claim(_details, client, stream, metadata, index)
                if other is not None:
                    claims.append({"stream": stream, "tag": cat.source_tag, "key": lookup_key,
                                   "x": metadata["tmdb_id"], "h": other})
                    cat_existing += 1
                    stats["existing"] += 1
                    continue
            guessed = False
            if not metadata and not override_hit:
                known_id = known_by_idx.get(idx)
                if known_id is None and known_titles.get(lookup_key):
                    # No lookup result: as before, the title map places it
                    known_id = _known_id(lookup_key, stream)
                    if known_id is None:
                        known_id = known_titles[lookup_key][-1]
                        guessed = True
            override_id = override_for(overrides, stream.get("stream_id"), client.movie_stream_url(
                stream.get("stream_id"), stream.get("container_extension", "mp4"))) if overrides else None
            if override_id is not None:
                # Already in the library under the fixed id → the existing path
                # below merges tags; otherwise fetch the right film's metadata.
                if override_id in existing_provider_tmdb_ids or override_id in seen_tmdb_ids:
                    metadata = {"tmdb_id": override_id}
                else:
                    tmdb_down = False
                    tl = getattr(tmdb, "_tl", None)
                    if tl is not None:
                        tl.failed = False  # get_movie_details doesn't reset it; a stale flag isn't this lookup's
                    try:
                        metadata = tmdb.get_movie_details(override_id)
                        failed = getattr(tmdb, "_lookup_failed", None)
                        tmdb_down = bool(not metadata and callable(failed) and failed())  # 429/5xx
                    except TMDBConnectionError:
                        metadata, tmdb_down = None, True
                    if not metadata:
                        # The right film's details didn't come. Skip the stream
                        # for tonight (never import it under its wrong label,
                        # never fail the sync). Only an unreachable TMDB makes
                        # the seen set doubtful enough to hold back pruning: a
                        # plain "no such film" (TMDB removed or merged the id)
                        # comes back every night and would stop this
                        # provider's pruning for good.
                        if tmdb_down:
                            fetch_ok = False
                            cat_lookup_failed = True
                        else:
                            logger.warning(f"[Sync] Stream {stream.get('stream_id')} is fixed to TMDB {override_id}, "
                                           f"which TMDB no longer has; skipped (fix it again to a film TMDB knows)")
                        cat_skipped += 1
                        stats["skipped"] += 1
                        continue
                known_id = None
            hint = _provider_tmdb_hint(stream) if (not metadata and known_id and override_id is None
                                                   and known_id > 0 and _in_library(known_id)) else None
            if hint is not None:
                if hint == known_id:
                    hinted_streams.setdefault((lookup_key, hint), stream)
                    if known_id in swap_suspects:
                        b, b_hint = swap_suspects[known_id]
                        _log_suspected_swap(lookup_key, known_id, stream, b, b_hint)
                elif _movie_row_plays_stream(client, stream, index.own_strm.get(known_id), index) is True:
                    swap_suspects.setdefault(known_id, (stream, hint))
                    a = hinted_streams.get((lookup_key, known_id))
                    if a is not None:
                        _log_suspected_swap(lookup_key, known_id, a, stream, hint)
            if not metadata and known_id:
                # Known title but not in batch — it's existing, merge tags
                if known_id in existing_provider_tmdb_ids or known_id in seen_tmdb_ids:
                    _merge_source_tag(known_id, "movie", cat.source_tag, provider.id, db)
                    seen_ids_all.add(known_id)
                    # Existing VOD movie — restore its .strm if it vanished from disk
                    _repair_movie_strm(client, stream, known_id, provider, db,
                                       restore=_may_restore(stream, known_id, guessed))
                    met_streams.setdefault(known_id, []).append(stream)
                    cat_existing += 1
                    stats["existing"] += 1
                    if item_idx % 10 == 0 or item_idx == total_in_cat:
                        logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                    continue

            if not metadata:
                if require_tmdb or (idx in failed_idx and failed_lookups.defer(lookup_key, lookup_now)):
                    unplaced.setdefault(lookup_key, []).append((stream, cat.source_tag))
                    unmatched.append((stream, cat.source_tag))
                    cat_skipped += 1
                    stats["skipped"] += 1
                    if item_idx % 10 == 0 or item_idx == total_in_cat:
                        logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                    continue
                # No TMDB match but require_tmdb is off — use provider title
                stream_id = int(stream.get("stream_id", 0))
                metadata = {
                    "tmdb_id": -(provider.id * NEGATIVE_ID_BLOCK + stream_id),
                    "title": clean_name,
                    "year": year,
                    "overview": None,
                    "runtime": None,
                    "rating": None,
                    "genres": [],
                    "poster_path": stream.get("stream_icon"),
                    "backdrop_path": None,
                }

            tmdb_id = metadata["tmdb_id"]
            seen_ids_all.add(tmdb_id)

            # Skip if already seen this run or in library from this provider — merge tags
            if tmdb_id in seen_tmdb_ids or tmdb_id in existing_provider_tmdb_ids or tmdb_id in dup_ids:
                if tmdb_id not in existing_provider_tmdb_ids:
                    unplaced.setdefault(lookup_key, []).append((stream, cat.source_tag))
                _merge_source_tag(tmdb_id, "movie", cat.source_tag, provider.id, db)
                # Existing VOD movie — restore its .strm if it vanished from disk
                _repair_movie_strm(client, stream, tmdb_id, provider, db,
                                   restore=_may_restore(stream, tmdb_id))
                met_streams.setdefault(tmdb_id, []).append(stream)
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            # Also check DB directly in case of prior partial sync — merge tags
            if db.query(Movie).filter(Movie.tmdb_id == tmdb_id, Movie.provider_id == provider.id).first():
                existing_provider_tmdb_ids.add(tmdb_id)
                _merge_source_tag(tmdb_id, "movie", cat.source_tag, provider.id, db)
                # Existing VOD movie — restore its .strm if it vanished from disk
                _repair_movie_strm(client, stream, tmdb_id, provider, db,
                                   restore=_may_restore(stream, tmdb_id))
                met_streams.setdefault(tmdb_id, []).append(stream)
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            result = _import_movie(stream, metadata, cat.source_tag, lookup_key)
            # "Seen" only once it is ours: a film another source owns must not
            # count as this provider's (#185 review cause A).
            if result == "new":
                seen_tmdb_ids.add(tmdb_id)
                cat_new += 1
                stats["new"] += 1
            elif result == "duplicate":
                dup_ids.add(tmdb_id)
                unplaced.setdefault(lookup_key, []).append((stream, cat.source_tag))
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue
            else:
                cat_failed += 1
                stats["failed"] += 1

            # Periodic progress log — every 10 items or last item
            if item_idx % 10 == 0 or item_idx == total_in_cat:
                logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")

        # Commit all new movies for this category at once
        # The count is also the guard's memory (_category_went_empty): a category
        # at 0 is not protected from an empty provider answer. On a night some
        # lookups failed, what matched undercounts what the category holds — a
        # TMDB outage could take it to 0, and two empty answers later every title
        # in it was pruned (#25). Keep the higher count then; the snapshot below
        # records what was really matched.
        cat.title_count = max(_prev_count or 0, cat_new + cat_existing) if cat_lookup_failed \
            else cat_new + cat_existing
        cat.last_sync_matched = cat_new + cat_existing
        cat.last_sync_skipped = cat_skipped
        snapshot = CategorySnapshot(
            category_id=cat.id,
            title_count=cat_new + cat_existing,
            new_count=cat_new,
        )
        db.add(snapshot)
        db.commit()

        category_stats[cat.category_name] = {
            "new": cat_new,
            "existing": cat_existing,
            "failed": cat_failed,
            "skipped": cat_skipped,
            "total": cat_new + cat_existing,
        }

        logger.info(
            f"  {cat.category_name}: +{cat_new} new, "
            f"{cat_existing} existing, {cat_skipped} skipped"
        )

    # #185 D2: namesake claims, decided once every category has been seen,
    # from the state at sync start plus this sync's plain matches -- never from
    # the order streams came in.
    if claims:
        held = set(seen_ids_all)  # films a plain (non-claim) stream resolved to this sync
        start_rows = set(existing_provider_tmdb_ids)
        for c in sorted(claims, key=lambda c: (c["h"]["tmdb_id"], _stream_num(c["stream"]))):
            h, x, stream = c["h"]["tmdb_id"], c["x"], c["stream"]
            logger.debug(f"[Sync] claim: stream {stream.get('stream_id')} names TMDB {h} (name: {x}); "
                         f"ours {h in existing_provider_tmdb_ids}/{x in start_rows}, held {x in held}, "
                         f"fetch_ok {fetch_ok}")
            if x in start_rows and x not in held:
                # Whatever the claim becomes, a row that existed at the start and
                # has no stream of its own this sync keeps counting this one:
                # a claim never leaves a row to the prune (S1).
                seen_ids_all.add(x)
            if h in existing_provider_tmdb_ids:
                # Another listing of a film we already have (or just imported)
                _merge_source_tag(h, "movie", c["tag"], provider.id, db)
                seen_ids_all.add(h)
                _repair_movie_strm(client, stream, h, provider, db, restore=True)
                continue
            other_owner = db.query(Movie.id).filter(Movie.tmdb_id == h).first()
            if other_owner:
                # Radarr or another provider has it: a duplicate record, never a takeover (E26)
                _record_duplicate_only(h, f"provider_{provider.id}", "", db)
                continue
            x_other = db.query(Movie.id).filter(Movie.tmdb_id == x, Movie.provider_id != provider.id).first()
            if fetch_ok and (x not in start_rows or x in held or x_other):
                logger.info(f"[Sync] '{stream.get('name')}' is TMDB {h}, not TMDB {x}: "
                            f"two films named '{c['h'].get('title')} ({c['h'].get('year')})'")
                result = _import_movie(stream, c["h"], c["tag"], c["key"], claim=True)
                seen_ids_all.add(h)
                if result == "new":
                    seen_tmdb_ids.add(h)
                    stats["existing"] -= 1
                    stats["new"] += 1
                continue
            # Undecided (the name's film is ours and has no stream of its own
            # this sync, or part of the catalogue was not seen): x is kept from
            # the prune (above) and nothing else changes.
        # A film a claim just added: streams of the same title that found no row
        # of ours are placed now as the title map will place them next sync.
        for key in {c["key"] for c in claims}:
            for stream, tag in unplaced.get(key, ()):
                kid = _known_id(key, stream)
                if kid is not None and kid in existing_provider_tmdb_ids:
                    _merge_source_tag(kid, "movie", tag, provider.id, db)
                    seen_ids_all.add(kid)
        db.commit()

    followed = set()   # (tmdb id, stream id) a fix followed this sync (N1)
    # N1-D2: a fixed/blocked stream listed tonight whose label another listed
    # stream also carries (also on the night the label is first learned)
    shared = 0
    for key, (_kind, row) in relist_rows.items():
        if key in listed_keys and row.label and not row.label.startswith(SHARED_LABEL) \
                and len(listed_labels.get(row.label, ())) > 1:
            row.label = SHARED_LABEL + row.label
            shared += 1
    if shared:
        db.commit()
    if relist_held:
        fetch_ok = _decide_relisted(db, client, provider, index, stats, relist_held, relist_labels,
                                    listed_keys, fetch_ok, followed, seen_ids_all, existing_provider_tmdb_ids,
                                    met_streams, _place_released)

    def _may_restore_or_followed(stream, tmdb_id, guessed=False):
        return (tmdb_id, str(stream.get("stream_id"))) in followed or _may_restore(stream, tmdb_id, guessed)

    _place_relisted_movies(db, client, provider, index, stats, seen_ids_all, unmatched,
                           met_streams, listed_refs, fetch_ok, _may_restore_or_followed)

    logger.info(
        f"Movies complete: {stats['new']} new, {stats['existing']} existing, "
        f"{stats['skipped']} skipped (no TMDB), {stats['failed']} failed"
    )

    if blocked_skips:
        logger.info(f"[Sync] Skipped {blocked_skips} blocked (mislabelled) stream(s) from {provider.name}")
    _save_failed_lookups(db, failed_lookups, "movie")
    return stats, feed, category_stats, {"seen_ids": seen_ids_all, "fetch_ok": fetch_ok,
                                          "categories": len(whitelisted_cats), "unread": unread,
                                          "evidence": evidence_entries}


def _episode_refs(client, episodes) -> set:
    """What a series listing's episodes play, as _play_ref gives it."""
    if isinstance(episodes, list):
        episodes = {"1": episodes}
    refs = set()
    for eps in (episodes or {}).values():
        if isinstance(eps, list) and eps and isinstance(eps[0], list):
            eps = eps[0]
        for ep in eps if isinstance(eps, list) else []:
            if isinstance(ep, dict) and _panel_id(ep.get("id")) is not None:
                ref = _play_ref(client.episode_stream_url(_panel_id(ep["id"]), _container_of(ep)))
                if ref is not None:
                    refs.add(ref)
    return refs


def _row_plays_listing(record: Series, refs: set):
    """True / False when the row's episode .strm files do / do not play one of
    the listing's episodes; None when that can't be told (no files of ours)."""
    if not refs or not record.strm_path or record.strm_disabled:
        return None
    told = False
    for strm in Path(record.strm_path).glob("Season */*.strm"):
        try:
            ref = _play_ref(strm.read_text(encoding="utf-8").strip(), unwrap=True)
        except (OSError, UnicodeDecodeError):
            continue
        if ref is None:
            continue
        if ref in refs:
            return True
        told = True
    return False if told else None


def _episodes_beyond(episodes, details) -> Optional[int]:
    """How many of a listing's episodes the TMDB show does not have (specials
    aside), or None when either side says nothing."""
    if isinstance(episodes, list):
        episodes = {"1": episodes}
    if not episodes or not details or details.get("seasons") is None:
        return None
    has = {s.get("season_number"): s.get("episode_count") or 0 for s in details["seasons"]}
    beyond = 0
    for season, eps in episodes.items():
        if isinstance(eps, list) and eps and isinstance(eps[0], list):
            eps = eps[0]
        for ep in eps if isinstance(eps, list) else []:
            try:
                season_num, num = int(season), int(ep.get("episode_num") or 0)
            except (TypeError, ValueError, AttributeError):
                continue
            if season_num > 0 and num > has.get(season_num, 0):
                beyond += 1
    return beyond


def _drop_moved_episodes(record: Series, refs: set, slots: "_EpisodeSlots", client) -> int:
    """Take a listing that turned out to be another show (which has its episodes
    now) out of this show's folder: a file playing it is repointed when a
    listing of this show offers that episode, else deleted, parked or not."""
    if not record.strm_path or record.strm_disabled or Path(record.strm_path) in slots.unsure:
        return 0
    def own_subtitles(strm):
        """The subtitles we wrote for the other show's episode, unless a download has them."""
        if strm.suffix == ".strm" and not any(f.stem == strm.stem and f.suffix.lower() in MEDIA_SUFFIXES - {".strm"}
                                              for f in strm.parent.iterdir()):
            _delete_subtitles(strm)

    dropped = 0
    for pattern in ("Season */*.strm", "Season */*.strm.parked"):
        for strm in list(Path(record.strm_path).glob(pattern)):
            try:
                ref = _play_ref(strm.read_text(encoding="utf-8").strip(), unwrap=True)
                if ref not in refs or _strm_plays_other_provider(strm, client):
                    continue
                offered = slots.offers.get(strm)
                if offered:
                    if not any(_play_ref(url) == ref for _, url in offered):
                        _write_strm(strm, offered[0][1])
                        chown_path(strm)
                        own_subtitles(strm)
                        dropped += 1
                    continue
                own_subtitles(strm)
                strm.unlink()
                dropped += 1
                if not any(strm.parent.iterdir()):
                    strm.parent.rmdir()
            except (OSError, UnicodeDecodeError) as e:
                logger.warning(f"[Sync] Could not remove {strm.name}: {e}")
    return dropped


def _place_relabelled_series(db: Session, client, provider: Provider, stats: dict, seen_ids_all: set,
                             unplaced: list, met: dict, slots: "_EpisodeSlots") -> None:
    """#621, the series counterpart of #262: a listing no label placed (no
    TMDB match, or a label the cleaner rejects) whose series id a row of ours
    recorded is that show, relabelled by the provider, when its episodes are
    the ones the row's .strm files play: kept (counted as existing and seen)
    and back-filled. A row whose files play none of them is another show
    under a reused id: left to the prune. A row with no files to tell by
    (opted out, or the listing can't be read) is kept but not written to:
    keeping a show on doubt is cheap, deleting it isn't.

    Only rows no listing met tonight are looked at, so the cost is one
    get_series_info per relabelled show (what its back-fill costs anyway)."""
    by_id, shared = {}, set()
    for tid, ids in db.query(Series.tmdb_id, Series.provider_series_ids).filter(
            Series.provider_id == provider.id).all():
        for sid in ids or []:
            if sid in by_id and by_id[sid] != tid:
                shared.add(sid)
            by_id[sid] = tid
    decided = {}   # series id -> tmdb_id kept, or None
    kept = 0
    for series, tag in unplaced:
        sid = str(series.get("series_id"))
        if sid not in decided:
            tid = by_id.get(sid) if sid not in shared else None
            if tid is None or tid in seen_ids_all:
                continue
            decided[sid] = None
            record = db.query(Series).filter(Series.tmdb_id == tid, Series.provider_id == provider.id).first()
            if record is None:
                continue
            try:
                info = client.get_series_info(series.get("series_id")) or {}
                plays = _row_plays_listing(record, _episode_refs(client, info.get("episodes")))
            except Exception as e:
                logger.debug(f"[Sync] Could not read series {sid} for '{record.title}': {e}")
                info, plays = None, None
            if plays is False:
                logger.info(f"[Sync] '{series.get('name')}' (series {sid}) was '{record.title}' (TMDB {tid}), "
                            f"but none of its episodes are that show's: left to the prune")
                continue
            decided[sid] = tid
            seen_ids_all.add(tid)
            if plays:
                _backfill_series_episodes(client, series, tid, provider, db, slots, series_info=info)
                logger.info(f"[Sync] '{series.get('name')}' (series {sid}) is still '{record.title}' "
                            f"(TMDB {tid}): relabelled by the provider")
            else:
                logger.info(f"[Sync] '{series.get('name')}' (series {sid}) is still listed for "
                            f"'{record.title}' (TMDB {tid}); its episodes can't be compared, kept as is")
        tid = decided.get(sid)
        if tid is None:
            continue
        _merge_source_tag(tid, "series", tag, provider.id, db)
        met.setdefault(tid, set()).add(sid)
        stats["skipped"] -= 1
        stats["existing"] += 1
        kept += 1
    if kept:
        db.commit()
        logger.info(f"[Sync] {provider.name}: {kept} relabelled series listing(s) kept")


def _record_series_listings(db: Session, provider: Provider, met: dict, fetch_ok: bool) -> None:
    """Remember which listings each series row of ours was met by tonight
    (#621): tonight's set after a complete fetch, added to the old one when
    part of the catalogue went unread. Rows not met keep theirs."""
    if not met:
        return
    changes = []
    for rid, tid, had in db.query(Series.id, Series.tmdb_id, Series.provider_series_ids).filter(
            Series.provider_id == provider.id).all():
        if tid not in met:
            continue
        ids = set(met[tid]) if fetch_ok else set(met[tid]) | set(had or [])
        ids = sorted(ids)
        if ids != (had or []):
            changes.append({"id": rid, "provider_series_ids": ids})
    if changes:
        db.bulk_update_mappings(Series, changes)
        db.commit()


def _sync_series(
    provider: Provider,
    client: XtreamClient,
    tmdb: TMDBService,
    db: Session,
    output_dir: Path,
    recently_added_days: int,
    progress_callback=None,
    cancel_check=None,
    require_tmdb: bool = True,
) -> Tuple[dict, list, dict]:
    """Sync all whitelisted series categories for a provider"""

    whitelisted_cats = db.query(ProviderCategory).filter(
        ProviderCategory.provider_id == provider.id,
        ProviderCategory.type == "series",
        ProviderCategory.whitelisted == True
    ).all()

    logger.info(f"Series: {len(whitelisted_cats)} whitelisted categories")

    stats = {"new": 0, "existing": 0, "failed": 0, "skipped": 0}
    feed = []
    category_stats = {}

    seen_tmdb_ids = set()
    # Comprehensive set of every tmdb_id this provider still offers (new OR
    # existing), and whether all categories fetched cleanly — see _sync_movies.
    seen_ids_all = set()
    fetch_ok = True
    unread = []
    existing_provider_tmdb_ids = {
        s.tmdb_id for s in db.query(Series.tmdb_id).filter(
            Series.provider_id == provider.id
        ).all()
    }

    # Build title→tmdb_id lookup so we can skip TMDB API for known items
    known_titles = {
        (s.title.lower(), s.year): s.tmdb_id
        for s in db.query(Series.title, Series.year, Series.tmdb_id).filter(
            Series.provider_id == provider.id
        ).all()
    }
    failed_lookups = _FailedLookups(db, provider.id, "series")
    lookup_now = datetime.utcnow()
    # What every listing offers at each episode file; settled after the loop (#376)
    slots = _EpisodeSlots()
    met = {}        # tmdb_id -> the series ids of the listings placed on it tonight (#621)
    unplaced = []   # (series, source tag): listings no label placed

    def _met(tid, series):
        met.setdefault(tid, set()).add(str(series.get("series_id")))

    # Which of our rows each listing was placed on before (#621 ids; ids two rows share are left out)
    listing_row, shared_listing = {}, set()
    listing_rows = {}   # series id -> every row of ours it was placed on
    moved = {}          # tmdb_id a listing left -> what that listing's episodes play
    for tid, ids in db.query(Series.tmdb_id, Series.provider_series_ids).filter(
            Series.provider_id == provider.id).all():
        for sid in ids or []:
            if sid in listing_row and listing_row[sid] != tid:
                shared_listing.add(sid)
            listing_row[sid] = tid
            listing_rows.setdefault(sid, set()).add(tid)

    def _named_by_provider(series, clean_name, year, found_id):
        """The show the provider's TMDB id names, when the label alone found
        another one, tonight or on the night it was imported: (metadata, series info, rows it leaves), else (None, info
        if read, False). "NICK - Rugrats" is the 2021 show by its id; the
        search, with no year to go by, answers the better known one of 1991.

        The id counts only when its show is titled exactly as the label (and is
        of the label's year, if it has one), and not when the listing holds
        episodes that show doesn't have and the found one does: ids are
        sometimes a namesake's. An imported listing moves too, as films do
        when the id names the new film (_keeps_its_film): its row plays the
        wrong show. Raises TMDBConnectionError when TMDB can't be asked."""
        hint = _provider_tmdb_hint(series)
        if hint is None or not isinstance(found_id, int) or found_id <= 0:
            return None, None, False
        rows = listing_rows.get(str(series.get("series_id")), set())
        if hint == found_id and not rows - {hint}:
            return None, None, False   # the usual case: the name and the id agree
        left = {t for t in rows | {found_id} if t != hint and t in existing_provider_tmdb_ids}
        settled = hint in rows and hint in existing_provider_tmdb_ids   # moved on an earlier night
        details = getattr(tmdb, "get_series_details", None)
        if not callable(details):
            return None, None, False
        named = {"tmdb_id": hint}
        if not settled:
            tl = getattr(tmdb, "_tl", None)
            if tl is not None:
                tl.failed = False  # get_series_details doesn't reset it
            named = details(hint)
            if not named:
                failed = getattr(tmdb, "_lookup_failed", None)
                if callable(failed) and failed():
                    raise TMDBConnectionError(f"TMDB lookup of show {hint} did not complete")
                return None, None, False
            if named.get("tmdb_id") != hint or _plain_title(named.get("title")) != _plain_title(clean_name) \
                    or (year and str(year) != str(named.get("year"))):
                return None, None, False
        try:
            info = client.get_series_info(series.get("series_id")) or {}
        except Exception:
            return ({"tmdb_id": hint}, None, False) if settled else (None, None, False)
        if not settled:
            beyond = _episodes_beyond(info.get("episodes"), named)
            others = [_episodes_beyond(info.get("episodes"), details(t))
                      for t in (rows | {found_id}) - {hint}] if beyond else []
            if any(n is not None and n < beyond for n in others):
                return None, info, False
        refs = _episode_refs(client, info.get("episodes"))
        for tid in left:
            moved.setdefault(tid, set()).update(refs)
        return named, info, bool(rows - {hint})

    def _keeps_its_show(series, found_id):
        """#796, the series twin of _keeps_its_film (#310): when TMDB now
        answers another show for a listing that one of our rows was placed on
        before, and that row's .strm files play this listing, the row keeps
        it (a new row would be a new Jellyfin series: everyone's watched
        state gone). Returns (tmdb id, series info) or (None, None)."""
        sid = str(series.get("series_id"))
        tid = listing_row.get(sid) if sid not in shared_listing else None
        if tid is None or tid == found_id or tid not in existing_provider_tmdb_ids:
            return None, None
        record = db.query(Series).filter(Series.tmdb_id == tid, Series.provider_id == provider.id).first()
        if record is None:
            return None, None
        try:
            info = client.get_series_info(series.get("series_id")) or {}
        except Exception:
            return None, None
        if _row_plays_listing(record, _episode_refs(client, info.get("episodes"))) is not True:
            return None, None
        logger.info(f"[Sync] '{series.get('name')}' (series {sid}) stays '{record.title}' (TMDB {tid}); "
                    f"TMDB now answers {found_id} for it")
        return tid, info

    output_dir.mkdir(parents=True, exist_ok=True)

    for cat in whitelisted_cats:
        cat_new = 0
        cat_existing = 0
        cat_skipped = 0
        cat_failed = 0

        refused = _refused_reason(client)
        if refused:   # the provider refuses this server: no more requests, no waits (#149)
            fetch_ok = False
            unread.append((cat.category_name, refused))
            continue

        _pause_between_categories(client, db, progress_callback, "series", cat.category_name, stats)
        logger.info(f"Processing category: {cat.category_name}")

        # Notify UI immediately so user sees which category is loading
        if progress_callback:
            progress_callback("series", cat.category_name, stats,
                              item_title="Loading streams...", item_pos=0, item_total=0)

        try:
            series_list = _read_category(client, client.get_series_list, cat, cancel_check)
        except SyncCancelledError:
            raise
        except Exception as e:
            logger.error(f"Failed to fetch series for {cat.category_name}: {e}")
            fetch_ok = False  # a failed fetch means our "seen" set is incomplete
            unread.append((cat.category_name, _provider_error_reason(e)))
            continue

        _prev_count = cat.title_count
        # Some TMDB lookup in this category failed tonight (see the count below).
        cat_lookup_failed = False
        if _category_went_empty(db, cat, len(series_list)):
            logger.warning(
                f"Category '{cat.category_name}' returned 0 series but held "
                f"{_prev_count} last time — treating as a failed fetch, not as "
                f"an emptied category. Nothing will be pruned from this sync."
            )
            fetch_ok = False
            unread.append((cat.category_name, f"it returned no series (it held {_prev_count} last time)"))
            continue

        total_in_cat = len(series_list)

        # Phase 1: Clean titles and split into known vs needs-TMDB
        cleaned = []
        for series in series_list:
            raw_name = series.get("name", "")
            clean_name, year = clean_title(raw_name)
            cleaned.append((series, raw_name, clean_name, year))

        # Phase 2: Batch TMDB lookups for items that need it
        needs_tmdb = []
        tmdb_results = {}
        failed_idx = set()  # indices whose lookup failed (not "no match", #377)

        for idx, (series, raw_name, clean_name, year) in enumerate(cleaned):
            if not clean_name:
                continue
            lookup_key = (clean_name.lower(), year)
            if lookup_key in known_titles:
                tmdb_id = known_titles[lookup_key]
                if tmdb_id in existing_provider_tmdb_ids or tmdb_id in seen_tmdb_ids:
                    continue
            needs_tmdb.append((idx, clean_name, year))

        if needs_tmdb:
            logger.info(f"  {cat.category_name}: {len(needs_tmdb)} items need TMDB lookup (skipping {total_in_cat - len(needs_tmdb)} known)")

            def _tmdb_lookup(args):
                idx, name, yr = args
                try:
                    return idx, tmdb.search_series(name, yr, strict=True), False
                except Exception:
                    return idx, None, True

            lookup_failed = 0
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {pool.submit(_tmdb_lookup, item): item for item in needs_tmdb}
                for future in as_completed(futures):
                    idx, metadata, failed = future.result()
                    if failed:
                        lookup_failed += 1
                        failed_idx.add(idx)
                    elif metadata:
                        tmdb_results[idx] = metadata
            if lookup_failed:
                cat_lookup_failed = True
                # A stream whose lookup errored is neither matched nor "seen", so
                # the seen set is incomplete — exactly like a failed category fetch.
                logger.warning(
                    f"  {cat.category_name}: {lookup_failed} TMDB lookup(s) failed — "
                    f"nothing will be pruned from this sync"
                )
                fetch_ok = False

        # Phase 3: Process all items sequentially (DB writes, file creation, progress)
        items_since_disk_check = 0
        for item_idx, (series, raw_name, clean_name, year) in enumerate(cleaned, 1):
            if cancel_check and cancel_check():
                raise SyncCancelledError()
            if _refused_reason(client):
                break   # refused mid-category: the rest would only fail (#149)

            items_since_disk_check += 1
            if items_since_disk_check >= DISK_CHECK_INTERVAL:
                _check_disk_during_sync(output_dir)
                items_since_disk_check = 0

            # Notify progress for every item
            if progress_callback:
                progress_callback("series", cat.category_name, stats,
                                  item_title=clean_name or raw_name, item_pos=item_idx, item_total=total_in_cat)

            if not clean_name:
                unplaced.append((series, cat.source_tag))
                cat_skipped += 1
                stats["skipped"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            lookup_key = (clean_name.lower(), year)
            known_id = known_titles.get(lookup_key)
            idx = item_idx - 1

            metadata = tmdb_results.get(idx)
            found_id = metadata.get("tmdb_id") if metadata else known_id
            try:
                named, listing_info, has_moved = _named_by_provider(series, clean_name, year, found_id)
            except TMDBConnectionError:
                named, listing_info, has_moved = None, None, False
                if found_id not in existing_provider_tmdb_ids:
                    # A new show, maybe under the wrong name: import it when TMDB can tell
                    fetch_ok = False
                    cat_lookup_failed = True
                    unplaced.append((series, cat.source_tag))
                    cat_skipped += 1
                    stats["skipped"] += 1
                    continue
            if named:
                metadata = named
                if named["tmdb_id"] not in existing_provider_tmdb_ids:
                    logger.info(f"[Sync] '{raw_name}' (series {series.get('series_id')}) is '{named.get('title')}' "
                                f"({named.get('year')}, TMDB {named['tmdb_id']}) by the provider's TMDB id, "
                                f"not TMDB {found_id}")
            if not metadata and known_id:
                if known_id in existing_provider_tmdb_ids or known_id in seen_tmdb_ids:
                    _merge_source_tag(known_id, "series", cat.source_tag, provider.id, db)
                    seen_ids_all.add(known_id)
                    _met(known_id, series)
                    # Existing VOD series — back-fill any new seasons/episodes
                    _backfill_series_episodes(client, series, known_id, provider, db, slots, series_info=listing_info)
                    cat_existing += 1
                    stats["existing"] += 1
                    if item_idx % 10 == 0 or item_idx == total_in_cat:
                        logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                    continue

            if not metadata:
                if require_tmdb or (idx in failed_idx and failed_lookups.defer(lookup_key, lookup_now)):
                    unplaced.append((series, cat.source_tag))
                    cat_skipped += 1
                    stats["skipped"] += 1
                    if item_idx % 10 == 0 or item_idx == total_in_cat:
                        logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                    continue
                # No TMDB match but require_tmdb is off — use provider title
                series_id = int(series.get("series_id", 0))
                metadata = {
                    "tmdb_id": -(provider.id * NEGATIVE_ID_BLOCK + series_id),
                    "title": clean_name,
                    "year": year,
                    "overview": None,
                    "genres": [],
                    "poster_path": series.get("cover"),
                    "backdrop_path": None,
                    "status": None,
                }

            tmdb_id = metadata["tmdb_id"]
            seen_ids_all.add(tmdb_id)

            if tmdb_id in seen_tmdb_ids or tmdb_id in existing_provider_tmdb_ids:
                _merge_source_tag(tmdb_id, "series", cat.source_tag, provider.id, db)
                _met(tmdb_id, series)
                # Existing VOD series — back-fill any new seasons/episodes
                _backfill_series_episodes(client, series, tmdb_id, provider, db, slots, series_info=listing_info)
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            kept_tid, kept_info = _keeps_its_show(series, tmdb_id) if not named else (None, None)
            if kept_tid is not None:
                seen_ids_all.add(kept_tid)
                _merge_source_tag(kept_tid, "series", cat.source_tag, provider.id, db)
                _met(kept_tid, series)
                _backfill_series_episodes(client, series, kept_tid, provider, db, slots, series_info=kept_info)
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            seen_tmdb_ids.add(tmdb_id)

            # Also check DB directly in case of prior partial sync — merge tags
            if db.query(Series).filter(Series.tmdb_id == tmdb_id, Series.provider_id == provider.id).first():
                existing_provider_tmdb_ids.add(tmdb_id)
                _merge_source_tag(tmdb_id, "series", cat.source_tag, provider.id, db)
                _met(tmdb_id, series)
                # Existing VOD series — back-fill any new seasons/episodes
                _backfill_series_episodes(client, series, tmdb_id, provider, db, slots, series_info=listing_info)
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            # Compute file path early so duplicate record has it
            title = metadata["title"]
            year_str = metadata.get("year")
            folder_name = _claim_vod_name(db, "series", output_dir, title, year_str, tmdb_id)
            show_dir = output_dir / folder_name

            dup_answer = check_and_record_duplicate(tmdb_id, "series", f"provider_{provider.id}", str(show_dir),
                                                    provider, db)
            if dup_answer == TAKEOVER:
                _take_over_files(db, "series", tmdb_id, client, series, provider, slots)
                _met(tmdb_id, series)
            adopted = db.query(Series).filter(Series.tmdb_id == tmdb_id).first() if dup_answer == ADOPT else None
            if dup_answer and adopted is None:
                cat_existing += 1
                stats["existing"] += 1
                if item_idx % 10 == 0 or item_idx == total_in_cat:
                    logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                continue

            now = datetime.utcnow()
            added = now
            if has_moved:   # not new to the library: it was there under the other show's name
                olds = [r[0] for r in db.query(Series.date_added).filter(
                    Series.tmdb_id.in_(listing_rows.get(str(series.get("series_id")), set()))).all() if r[0]]
                added = min(olds, default=now)
            list_tags = get_list_tags_for_tmdb_id(tmdb_id, "series", db)
            tags = compute_tags(cat.source_tag, added, list_tags, recently_added_days, media_type="series")

            # Apply tag rules
            metadata["tags"] = tags
            rule_tags = apply_tag_rules({**metadata, "rating": imdb_score(db, "series", tmdb_id, metadata.get("rating"))}, "series",
                                        f"provider_{provider.id}", cat.source_tag, db)
            for rt in rule_tags:
                if rt not in tags:
                    tags.append(rt)

            try:
                # Get episode info
                series_info = listing_info or client.get_series_info(series.get("series_id"))
                episodes = series_info.get("episodes", {})
                if isinstance(episodes, list):
                    episodes = {"1": episodes}
                if not episodes:
                    cat_skipped += 1
                    stats["skipped"] += 1
                    if item_idx % 10 == 0 or item_idx == total_in_cat:
                        logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")
                    continue

                show_dir.mkdir(parents=True, exist_ok=True)
                chown_path(show_dir)

                if adopted is not None:
                    # Its download's tags stay; it gains the provider's, but is
                    # not "recently added": the show was in the library already.
                    from services.sonarr import RECENTLY_ADDED_TV_TAG
                    tags = list(adopted.tags or []) + [t for t in tags if t not in (adopted.tags or [])
                                                       and t != RECENTLY_ADDED_TV_TAG]

                # Write show NFO
                nfo_file = show_dir / "tvshow.nfo"
                write_series_nfo(nfo_file, metadata, tags)
                chown_path(nfo_file)

                # Write episode strm files
                ep_count = _write_episode_strms(client, episodes, show_dir, folder_name, slots)

                if adopted is not None:
                    adopted.source = f"provider_{provider.id}"
                    adopted.provider_id = provider.id
                    adopted.strm_path = str(show_dir)
                    adopted.provider_series_ids = None
                    adopted.date_updated = now
                    adopted.nfo_path = str(nfo_file)
                    adopted.tags = tags
                    adopted.source_tag = adopted.source_tag or cat.source_tag
                    _met(tmdb_id, series)
                    existing_provider_tmdb_ids.add(tmdb_id)
                    if not named:   # the label alone doesn't name this show
                        known_titles[lookup_key] = tmdb_id
                    cat_existing += 1
                    stats["existing"] += 1
                    logger.info(f"[Sync] '{title}' was downloaded only; its {ep_count} VOD episode(s) are written "
                                f"beside it (one series, #889)")
                    continue

                # Record in DB
                series_record = Series(
                    tmdb_id=tmdb_id,
                    title=title,
                    year=year_str,
                    overview=metadata.get("overview"),
                    genres=metadata.get("genres", []),
                    poster_path=metadata.get("poster_path"),
                    backdrop_path=metadata.get("backdrop_path"),
                    status=metadata.get("status"),
                    source=f"provider_{provider.id}",
                    provider_id=provider.id,
                    strm_path=str(show_dir),
                    nfo_path=str(nfo_file),
                    source_tag=cat.source_tag,
                    tags=tags,
                    date_added=added,
                )
                db.add(series_record)
                _met(tmdb_id, series)

                existing_provider_tmdb_ids.add(tmdb_id)
                if not named:   # the label alone doesn't name this show
                    known_titles[lookup_key] = tmdb_id
                cat_new += 1
                stats["new"] += 1

                if len(feed) < 100:
                    feed.append({
                        "tmdb_id": tmdb_id,
                        "title": title,
                        "year": year_str,
                        "poster": metadata.get("poster_path"),
                        "tags": tags,
                        "type": "series",
                        "episodes": ep_count,
                        "added_at": now.isoformat(),
                    })

                logger.debug(f"+ {folder_name} ({ep_count} eps) [{', '.join(tags)}]")

            except Exception as e:
                logger.error(f"Failed to create series {title}: {e}")
                cat_failed += 1
                stats["failed"] += 1

            # Periodic progress log — every 10 items or last item
            if item_idx % 10 == 0 or item_idx == total_in_cat:
                logger.info(f"  {cat.category_name} ({item_idx}/{total_in_cat}) — {cat_new} new, {cat_existing} existing")

        refused = _refused_reason(client)
        if refused:
            # Part of this category's series went unread: keep what was done,
            # but not as the category's count (the empty-category guard's memory)
            fetch_ok = False
            unread.append((cat.category_name, refused))
            db.commit()
            continue

        # Commit all new series for this category at once
        # The count is also the guard's memory (_category_went_empty): a category
        # at 0 is not protected from an empty provider answer. On a night some
        # lookups failed, what matched undercounts what the category holds — a
        # TMDB outage could take it to 0, and two empty answers later every title
        # in it was pruned (#25). Keep the higher count then; the snapshot below
        # records what was really matched.
        cat.title_count = max(_prev_count or 0, cat_new + cat_existing) if cat_lookup_failed \
            else cat_new + cat_existing
        cat.last_sync_matched = cat_new + cat_existing
        cat.last_sync_skipped = cat_skipped
        snapshot = CategorySnapshot(
            category_id=cat.id,
            title_count=cat_new + cat_existing,
            new_count=cat_new,
        )
        db.add(snapshot)
        db.commit()

        category_stats[cat.category_name] = {
            "new": cat_new,
            "existing": cat_existing,
            "failed": cat_failed,
            "skipped": cat_skipped,
            "total": cat_new + cat_existing,
        }

        logger.info(
            f"  {cat.category_name}: +{cat_new} new, "
            f"{cat_existing} existing, {cat_skipped} skipped"
        )

    if unplaced and not _refused_reason(client):
        _place_relabelled_series(db, client, provider, stats, seen_ids_all, unplaced, met, slots)
    _record_series_listings(db, provider, met, fetch_ok)

    # A listing in an unread category may be the one an episode file plays:
    # repoint episodes only when every listing was read, as for films (#263).
    if fetch_ok:
        slots.settle(client)
        db.commit()   # the subtitles below are deleted through a session of their own
        # A show that lost a listing to its namesake but is still listed keeps
        # its own episodes only; one no listing is left of goes with the prune.
        for tid in set(moved) & set(met):
            record = db.query(Series).filter(Series.tmdb_id == tid, Series.provider_id == provider.id).first()
            dropped = _drop_moved_episodes(record, moved[tid], slots, client) if record else 0
            if dropped:
                logger.info(f"[Sync] '{record.title}' (TMDB {tid}): took out {dropped} episode(s) of another "
                            f"show with the same name")

    logger.info(
        f"Series complete: {stats['new']} new, {stats['existing']} existing, "
        f"{stats['skipped']} skipped, {stats['failed']} failed"
    )

    _save_failed_lookups(db, failed_lookups, "series")
    return stats, feed, category_stats, {"seen_ids": seen_ids_all, "fetch_ok": fetch_ok,
                                          "categories": len(whitelisted_cats), "unread": unread}
