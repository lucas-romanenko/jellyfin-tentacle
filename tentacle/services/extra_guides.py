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
import re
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

_sync_lock = threading.Lock()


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


def feed_channels(source: GuideSource) -> list:
    """The channels the guide's last good download listed: [{"guide_id",
    "feed_id", "names", "icon"}]; [] before the first one."""
    import os
    from services.xmltv import _get_cache_path, read_feed_channels
    path = _get_cache_path(source.url)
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
    from services.xmltv import one_schedule, stream_parse_xmltv
    with _sync_lock:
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
                programs = stream_parse_xmltv(src.url, channel_ids=explicit, user_agent=USER_AGENT,
                                              timeout=300, force_download=fresh,
                                              resolve_channels=_resolve, title_lang=lang,
                                              log_name=f"extra TV guide {src.id}")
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
            # What the household uses it for: picks and the matches it
            # already fills. A read with no programmes for any of them is a
            # broken feed, not the end of its listings. (A new match whose
            # channel has no programmes in it is just not a match.)
            used = explicit | {feed_id_of(r.epg_name_match) for r in candidates
                               if source_of(r.epg_name_match) == source_id}
            programs = [p for p in programs if p["channel_id"] in keep]
            if used and not programs:
                return _fail(db, src, "it has no programmes for your channels")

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
            return True
        finally:
            db.close()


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
            synced = sync(sid) or synced
        except Exception as e:
            logger.error(f"[Guide] Extra TV guide {sid} failed: {type(e).__name__}")
    return synced


def sync_in_background(source_id: int, fresh: bool = True) -> None:
    """Read it now, then refresh Jellyfin's guide (an admin added it, pressed
    Update, or pointed a channel at it)."""
    def _run():
        try:
            if sync(source_id, fresh=fresh):
                db = SessionLocal()
                try:
                    from routers.livetv import refresh_jellyfin_guide_after_sync
                    refresh_jellyfin_guide_after_sync(db)
                finally:
                    db.close()
        except Exception as e:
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
            "reading": _sync_lock.locked(),
        })
    return out
