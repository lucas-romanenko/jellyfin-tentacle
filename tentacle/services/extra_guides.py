"""Extra TV guides (#960): XMLTV addresses besides the providers' own.

A provider's guide often leaves out whole channels that stream fine (on one
install none of 24 national channels had a guide, and most of the household's
recordings came from one of them). Many households already run a scraper or
an EPG service that publishes an XMLTV for those channels. The admin adds its
address once (Server -> Sources -> Live TV -> More -> Extra TV guides) and
Tentacle reads it on the guide's schedule.

- Its programmes go into epg_programs under "guide<source id>:<feed id>", so
  they never mix with a provider's ids, and everything that reads a channel's
  guide (the served XMLTV, the guide grid, On Now, recording rules) sees them.
- A channel takes listings from an extra guide in two ways:
  * picked by the admin (the channel's guide id, LiveChannel.epg_id_override,
    set to one of the extra guide's channels);
  * automatically, only when its provider's guide has no programmes for it:
    the same matching as the provider's guide (services/epg_match: tvg-id,
    then the channel name), stored in LiveChannel.epg_name_match. The
    provider's guide sync keeps such a match until the provider has
    programmes for the channel again: the provider's guide always wins.
- A download that fails, or a feed with no programmes for the channels that
  use it, keeps the last good listings (as #709 does for the provider's).
- Several titles in different languages (<title lang="lt"> and <title
  lang="en">): the household's language (services/artwork_language) is the
  title, the others are kept in other_titles, which recording rules match.
"""
import logging
import os
import re
import shutil
import threading
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from models.database import EPGProgram, GuideSource, LiveChannel, SessionLocal, log_activity

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^guide(\d+):(.+)$", re.S)
URL_MAX = 2000
USER_AGENT = "Tentacle (XMLTV guide reader)"
RESYNC_AFTER = timedelta(hours=6)
RETRY_AFTER = (timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=30), timedelta(hours=1))
# A stale guide (its last good read this long ago) is a problem for the admin.
STALE_AFTER = timedelta(days=2)

# One read at a time. Reentrant: sync_in_background holds it while it takes
# its guide off the pending list, then sync() takes it again.
_sync_lock = threading.RLock()
_reading = {"id": None}
_pending: set = set()
_pending_lock = threading.Lock()
_refresh = {"timer": None}
# What each guide's last good read stored (programmes and matches), so a
# read that changes nothing doesn't make Jellyfin read the whole guide again.
_last_stored: dict = {}
_changed: dict = {}
_refresh_lock = threading.Lock()
# Several picks in a row make one Jellyfin guide refresh, this long after
# the last read: each one re-creates Jellyfin's listing provider.
REFRESH_AFTER = 20.0


class GuideSourceError(ValueError):
    pass


# ── Guide ids ───────────────────────────────────────────────────────────────

def guide_id(source_id: int, feed_id: str) -> str:
    return f"guide{source_id}:{feed_id}"


def source_of(gid) -> Optional[int]:
    m = _ID_RE.match(gid or "")
    return int(m.group(1)) if m else None


def feed_id_of(gid) -> Optional[str]:
    m = _ID_RE.match(gid or "")
    return m.group(2) if m else None


def is_extra(gid) -> bool:
    return source_of(gid) is not None


def _prefix_filter(source_id: int):
    return EPGProgram.channel_id.like(f"guide{source_id}:%")


# ── Sources ─────────────────────────────────────────────────────────────────

def _name_for(url: str) -> str:
    """The host alone: a path or query can hold a key, and the name goes into
    the activity feed, the logs and the dashboard."""
    return (urlparse(url).hostname or "").removeprefix("www.") or "TV guide"


def _check_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise GuideSourceError("Paste the TV guide's web address (http:// or https://)")
    if len(url) > URL_MAX:
        raise GuideSourceError("That address is too long")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise GuideSourceError("A TV guide address starts with http:// or https://")
    return url


def add(db: Session, url: str) -> GuideSource:
    url = _check_url(url)
    if db.query(GuideSource).filter(GuideSource.url == url).first():
        raise GuideSourceError("That TV guide is already added")
    name = _name_for(url)
    same = db.query(GuideSource).filter(GuideSource.name.like(name + "%")).count()
    src = GuideSource(name=f"{name} ({same + 1})" if same else name, url=url, failures=0)
    db.add(src)
    db.commit()
    log_activity(db, "guide_source_added", f"Extra TV guide added: {src.name}")
    db.commit()
    return src


def remove(db: Session, source_id: int) -> bool:
    """The guide, its programmes, and every channel's use of it (they go back
    to matching automatically)."""
    src = db.get(GuideSource, source_id)
    if src is None:
        return False
    prefix = f"guide{source_id}:"
    db.query(EPGProgram).filter(_prefix_filter(source_id)).delete(synchronize_session=False)
    for ch in db.query(LiveChannel).filter(
            (LiveChannel.epg_id_override.like(prefix + "%")) | (LiveChannel.epg_name_match.like(prefix + "%"))):
        if source_of(ch.epg_id_override) == source_id:
            ch.epg_id_override = None
        if source_of(ch.epg_name_match) == source_id:
            ch.epg_name_match = None
    name = src.name
    db.delete(src)
    db.commit()
    for path in (cache_path(source_id), good_path(source_id)):
        try:
            os.remove(path)
        except OSError:
            pass
    log_activity(db, "guide_source_removed", f"Extra TV guide removed: {name}")
    db.commit()
    _forget_guide_facts()
    return True


def _forget_guide_facts() -> None:
    try:
        from services.livetv_catalog import _invalidate
        _invalidate()
    except Exception:   # pragma: no cover - a cache, never the sync's outcome
        pass


def cache_path(source_id: int) -> str:
    """Where a guide's download is kept: its own folder, not the providers'
    shared cache (whose <channel> icons feed the logo pass)."""
    from services import xmltv
    return os.path.join(xmltv.XMLTV_CACHE_DIR, "extra", f"guide{source_id}.xml")


def good_path(source_id: int) -> str:
    """The last download that read well: the picker's channel list, and what
    a bad read is rolled back to."""
    from services import xmltv
    return os.path.join(xmltv.XMLTV_CACHE_DIR, "extra", f"guide{source_id}.good.xml")


def _keep_good(source_id: int) -> None:
    src, dst = cache_path(source_id), good_path(source_id)
    tmp = dst + ".tmp"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
        try:
            os.link(src, tmp)          # the cache is replaced whole, never written in place
        except OSError:
            shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except OSError as e:
        logger.warning(f"[Guide] Extra TV guide {source_id}: last good copy not kept: {e}")


def _roll_back_cache(source_id: int) -> None:
    """A bad read must not stay in the cache: the last good copy goes back
    (or nothing, before the first good one)."""
    src, dst = good_path(source_id), cache_path(source_id)
    try:
        if os.path.exists(src):
            tmp = dst + ".tmp"
            try:
                os.link(src, tmp)
            except OSError:
                shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        elif os.path.exists(dst):
            os.remove(dst)
    except OSError as e:
        logger.warning(f"[Guide] Extra TV guide {source_id}: cache not rolled back: {e}")


def feed_channels(source: GuideSource) -> list:
    """The channels the guide's last good download listed: [{"guide_id",
    "feed_id", "names", "icon"}]; [] before the first one."""
    from services.xmltv import read_feed_channels
    path = good_path(source.id)
    if not os.path.exists(path):
        return []
    try:
        listed = read_feed_channels(path)
    except Exception as e:
        logger.warning(f"[Guide] Extra TV guide {source.id}: its channel list could not be read: {e}")
        return []
    return [{"guide_id": guide_id(source.id, c["id"]), "feed_id": c["id"], "names": c["names"],
             "icon": c.get("icon")} for c in listed if c.get("id")]


def search_channels(db: Session, q: str = "", limit: int = 40) -> list:
    """Channels of every extra guide whose id or a name holds every word of q."""
    words = [w for w in (q or "").casefold().split() if w]
    out = []
    for src in db.query(GuideSource).order_by(GuideSource.id).all():
        for c in feed_channels(src):
            hay = " ".join([c["feed_id"], *c["names"]]).casefold()
            if all(w in hay for w in words):
                out.append({"guide_id": c["guide_id"], "name": (c["names"] or [c["feed_id"]])[0],
                            "names": c["names"][:4], "feed_id": c["feed_id"], "source": src.name})
                if len(out) >= limit:
                    return out
    return out


def _error_text(e) -> str:
    """A failed read in a few words: never the address (it can hold a key)."""
    import requests
    from xml.etree.ElementTree import ParseError
    from services.xmltv import XMLTVSecurityError
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status:
        return f"the address answered {status}"
    if isinstance(e, requests.exceptions.Timeout):
        return "the address didn't answer in time"
    if isinstance(e, requests.exceptions.ConnectionError):
        return "the address couldn't be reached"
    if isinstance(e, (ParseError, XMLTVSecurityError)):
        return "it isn't a TV guide (XMLTV) file"
    return "it couldn't be read"


def _ids_with_programmes(db: Session, now: datetime) -> set:
    return {row[0] for row in db.query(EPGProgram.channel_id).filter(EPGProgram.stop > now).distinct()}


def _fail(db: Session, src: GuideSource, error: str) -> bool:
    _roll_back_cache(src.id)
    src.failures = (src.failures or 0) + 1
    src.last_error = error
    db.commit()
    log_activity(db, "guide_source_failed", f"Extra TV guide {src.name}: {error}; kept its last listings")
    db.commit()
    logger.warning(f"[Guide] Extra TV guide {src.id} not read: {error}")
    return False


def sync(source_id: int, fresh: bool = True) -> bool:
    """Read one extra guide and store its programmes for the channels that
    use it. fresh=False reads the copy on disk when it is still recent (a
    channel just pointed at it). One at a time."""
    from services.epg_match import resolve_guide_ids
    from services.xmltv import stream_parse_xmltv
    with _sync_lock:
        _reading["id"] = source_id
        db = SessionLocal()
        try:
            src = db.get(GuideSource, source_id)
            if src is None:
                return False
            now = datetime.utcnow()
            src.last_try_at = now
            db.commit()
            try:
                from services.artwork_language import content_language
                lang = content_language(db) or "en"
            except Exception:
                lang = "en"

            rows = db.query(LiveChannel).all()
            with_programmes = _ids_with_programmes(db, now)
            explicit = {feed_id_of(r.epg_id_override) for r in rows
                        if source_of((r.epg_id_override or "").strip()) == source_id}
            candidates = []
            for r in rows:
                if (r.epg_id_override or "").strip():
                    continue           # the admin's pick, whatever it is
                cur = r.epg_name_match
                cur_src = source_of(cur)
                if cur_src is not None and cur_src != source_id and cur in with_programmes:
                    continue           # an earlier extra guide fills it
                own = (r.epg_channel_id or "").strip() if cur_src is not None else r.guide_epg_id
                if own and own in with_programmes:
                    continue           # the provider's guide has it: that one wins
                candidates.append(r)

            # The matches it fills now: read too, to tell a broken feed
            # from one that dropped a channel.
            filling = {feed_id_of(r.epg_name_match) for r in candidates
                       if source_of(r.epg_name_match) == source_id}
            listed: list = []
            resolved: dict = {}

            def _resolve(feed):
                listed[:] = feed
                info = [{"id": r.id, "name": r.name, "tvg_id": r.epg_channel_id, "override": None}
                        for r in candidates]
                resolved.update(resolve_guide_ids(info, feed) if info else {})
                return {g for v in resolved.values() if v.get("method") in ("tvg-id", "name")
                        for g in (v.get("guide_id"), v.get("fallback")) if g}

            try:
                programs = stream_parse_xmltv(src.url, channel_ids=explicit | filling, user_agent=USER_AGENT,
                                              timeout=300, force_download=fresh,
                                              resolve_channels=_resolve, title_lang=lang,
                                              log_name=f"extra TV guide {src.id}",
                                              cache_path=cache_path(source_id))
            except Exception as e:
                return _fail(db, src, _error_text(e))
            if not listed:
                return _fail(db, src, "it lists no channels")

            in_feed = {p["channel_id"] for p in programs}
            matches = {}
            for r in candidates:
                v = resolved.get(r.id) or {}
                if v.get("method") not in ("tvg-id", "name"):
                    continue
                g = v.get("guide_id")
                if g not in in_feed and v.get("fallback") in in_feed:
                    g = v["fallback"]
                if g in in_feed:
                    matches[r.id] = g
            keep = explicit | set(matches.values())
            # What it already fills: the picks and matches it has listings
            # stored for. A read with no programmes for any of them is a
            # broken feed, not the end of its listings. A pick or match with
            # nothing in the feed yet ("Nothing on in it yet") isn't.
            stored = {feed_id_of(g) for (g,) in db.query(EPGProgram.channel_id)
                      .filter(_prefix_filter(source_id)).distinct()}
            used = stored & (explicit | filling)
            programs = [p for p in programs if p["channel_id"] in keep]
            if used and not used & in_feed:
                return _fail(db, src, "it has no programmes for your channels")
            try:
                return _store(db, src, rows, candidates, matches, explicit, programs, listed)
            except Exception as e:
                db.rollback()
                logger.error(f"[Guide] Extra TV guide {source_id} not stored: {type(e).__name__}: {e}")
                src = db.get(GuideSource, source_id)
                if src is None:
                    return False
                return _fail(db, src, "its listings couldn't be saved; trying again soon")
        finally:
            _reading["id"] = None
            try:
                gone = db.query(GuideSource.id).filter(GuideSource.id == source_id).first() is None
            except Exception:
                gone = False
            db.close()
            if gone:
                # Removed while it was read: what the read wrote to disk goes too.
                for path in (cache_path(source_id), good_path(source_id)):
                    try:
                        os.remove(path)
                    except OSError:
                        pass


def _store(db: Session, src: GuideSource, rows: list, candidates: list, matches: dict, explicit: set,
           programs: list, listed: list) -> bool:
    from services.xmltv import one_schedule
    source_id = src.id
    url = src.url
    # Removed (or replaced) while it downloaded: nothing of it is written.
    if db.query(GuideSource).filter(GuideSource.id == source_id, GuideSource.url == url).first() is None:
        return False

    programs, _ = one_schedule(programs)
    db.query(EPGProgram).filter(_prefix_filter(source_id)).delete(synchronize_session=False)
    db.flush()
    batch = []
    for p in programs:
        batch.append(EPGProgram(
            channel_id=guide_id(source_id, p["channel_id"]), title=p["title"] or "",
            sub_title=p.get("sub_title"), description=p.get("description"),
            start=p["start"], stop=p["stop"], category=p.get("category"),
            icon_url=p.get("icon_url"), previously_shown=p.get("previously_shown"),
            other_titles=p.get("other_titles")))
        if len(batch) >= 5000:
            db.add_all(batch)
            db.flush()
            batch = []
    if batch:
        db.add_all(batch)
        db.flush()

    # The download took a while: a provider's guide sync may have
    # matched a channel or stored its programmes meanwhile. A row
    # that changed since it was read is left as it is now, and a
    # channel whose provider guide now has programmes keeps that.
    snapshot = {r.id: (r.epg_name_match, r.epg_id_override) for r in rows}
    current = {cid: (m, o) for cid, m, o in db.query(
        LiveChannel.id, LiveChannel.epg_name_match, LiveChannel.epg_id_override)}
    now_with = {g for g in _ids_with_programmes(db, datetime.utcnow()) if source_of(g) != source_id}
    cand_ids = {r.id for r in candidates}
    for r in rows:
        if current.get(r.id) != snapshot[r.id]:
            continue
        if r.id in cand_ids and r.id in matches:
            own = ((r.epg_channel_id or "").strip() if source_of(r.epg_name_match) is not None
                   else r.guide_epg_id)
            if not (own and own in now_with):
                r.epg_name_match = guide_id(source_id, matches[r.id])
                continue
        if source_of(r.epg_name_match) == source_id:
            # Not filled by this guide any more (the provider has it,
            # the admin picked something, the feed dropped it): a
            # match left behind would point at listings not stored.
            r.epg_name_match = None

    import hashlib
    fp = hashlib.sha256(repr((
        sorted((p["channel_id"], p["start"], p["stop"], p["title"] or "", p.get("sub_title") or "")
               for p in programs),
        sorted((r.id, r.epg_name_match) for r in rows if source_of(r.epg_name_match) == source_id),
    )).encode()).hexdigest()
    _changed[source_id] = _last_stored.get(source_id) != fp
    _last_stored[source_id] = fp

    src.last_ok_at = datetime.utcnow()
    src.failures = 0
    src.last_error = None
    src.feed_channels = len(listed)
    src.programmes = len(programs)
    src.filled = sum(1 for r in rows if source_of(r.guide_epg_id) == source_id)
    db.commit()
    log_activity(db, "guide_source_synced",
                 f"Extra TV guide {src.name}: {len(programs)} programmes for {src.filled} channel(s)")
    db.commit()
    _forget_guide_facts()
    logger.info(f"[Guide] Extra TV guide {source_id}: {len(listed)} channels listed, "
                f"{len(programs)} programmes for {src.filled} channel(s)")
    _keep_good(source_id)
    return True


def due(src: GuideSource, now: Optional[datetime] = None) -> bool:
    now = now or datetime.utcnow()
    if src.failures:
        wait = RETRY_AFTER[min(src.failures, len(RETRY_AFTER)) - 1]
        return src.last_try_at is None or now - src.last_try_at >= wait
    return src.last_ok_at is None or now - src.last_ok_at >= RESYNC_AFTER


def sync_due(db: Session) -> bool:
    """Every extra guide whose read is due (the guide top-up's check, every
    few minutes). True when any was read."""
    ids = [s.id for s in db.query(GuideSource).order_by(GuideSource.id).all() if due(s)]
    synced = False
    for sid in ids:
        try:
            synced = (sync(sid) and changed(sid)) or synced
        except Exception as e:
            logger.error(f"[Guide] Extra TV guide {sid} failed: {type(e).__name__}")
    return synced


def changed(source_id: int) -> bool:
    """Whether the guide's last good read stored anything new."""
    return _changed.get(source_id, True)


def reading(source_id: int) -> bool:
    return _reading["id"] == source_id or source_id in _pending


def _refresh_jellyfin_soon() -> None:
    """One Jellyfin guide refresh REFRESH_AFTER after the last read: picks
    made one after another don't each re-create Jellyfin's listing provider
    (which cancels the guide refresh the one before started)."""
    def _go():
        db = SessionLocal()
        try:
            from routers.livetv import _recording_starts_soon, refresh_jellyfin_guide_after_sync
            from services.provider_activity import recording_protected
            if recording_protected(db) or _recording_starts_soon(db):
                # As the guide top-up does: a moved listing must not make
                # Jellyfin drop a timer about to fire. Later.
                db.close()
                db = None
                with _refresh_lock:
                    t = threading.Timer(300.0, _go)
                    t.daemon = True
                    _refresh["timer"] = t
                    t.start()
                return
            refresh_jellyfin_guide_after_sync(db)
        except Exception as e:
            logger.error(f"[Guide] Jellyfin guide refresh after an extra TV guide failed: {type(e).__name__}")
        finally:
            if db is not None:
                db.close()
    with _refresh_lock:
        if _refresh["timer"] is not None:
            _refresh["timer"].cancel()
        t = threading.Timer(REFRESH_AFTER, _go)
        t.daemon = True
        _refresh["timer"] = t
        t.start()


def sync_in_background(source_id: int, fresh: bool = True) -> None:
    """Read it soon, then refresh Jellyfin's guide (an admin added it, pressed
    Update, or pointed a channel at it). A read already waiting for the same
    guide covers this one too."""
    with _pending_lock:
        if source_id in _pending:
            return
        _pending.add(source_id)

    def _run():
        try:
            with _sync_lock:
                with _pending_lock:
                    _pending.discard(source_id)
                ok = sync(source_id, fresh=fresh) and changed(source_id)
            if ok:
                _refresh_jellyfin_soon()
        except Exception as e:
            with _pending_lock:
                _pending.discard(source_id)
            logger.error(f"[Guide] Extra TV guide {source_id} failed: {type(e).__name__}")
    threading.Thread(target=_run, daemon=True, name=f"guide-source-{source_id}").start()


def status(db: Session) -> list:
    out = []
    now = datetime.utcnow()
    for s in db.query(GuideSource).order_by(GuideSource.id).all():
        out.append({
            "id": s.id, "name": s.name,
            "last_ok_at": s.last_ok_at.isoformat() + "Z" if s.last_ok_at else None,
            "failures": s.failures or 0, "error": s.last_error,
            "channels": s.feed_channels, "programmes": s.programmes, "filled": s.filled,
            "stale": bool(s.last_ok_at and now - s.last_ok_at > STALE_AFTER),
            "reading": reading(s.id),
        })
    return out
