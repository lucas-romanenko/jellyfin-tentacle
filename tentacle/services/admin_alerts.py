"""Problems go to the admin, plain words to the family (Roadmap 1c).

Every 10 minutes Tentacle looks at what can break for the household: an
IPTV provider failing, a Live TV guide not updating, Radarr/Sonarr
unreachable, a disk filling up, downloads stuck, Live TV not set up in
Jellyfin, Jellyfin itself down, recordings or a library on the disk with
Jellyfin's own data instead of the media disk. A new
problem is told to every admin once (a message in Jellyfin, plus Pushover
when it's set up), and once more when it's over. Nothing goes to the family:
they see one plain line where it matters ("Live TV is unavailable right now.
Lucas knows."), from family_messages().

Provider failures already reach Pushover from provider_health (with its own
confirm-and-retry logic); here they only become an alert and a message in
Jellyfin.
"""
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from models.database import AdminAlert, Provider, TentacleUser, create_notification

logger = logging.getLogger(__name__)

AREAS = ("livetv", "guide", "library", "requests", "downloads", "server")
# Areas for the admins only: nothing the family would notice, no plain line for them.
ADMIN_AREAS = ("storage", "recordings")


def _admins(db: Session) -> list:
    return db.query(TentacleUser).filter(TentacleUser.is_admin == True).all()  # noqa: E712


def _tell_admins(db: Session, title: str, message: str, push: bool) -> None:
    from services import live_updates, pushover
    from services.approvals import requests_link as _link
    live_updates.publish("health", admins=True)
    for admin in _admins(db):
        try:
            create_notification(db, admin.id, 0, "movie", title, message, kind="problem", force=True)
        except Exception as e:
            db.rollback()
            logger.warning(f"[Alerts] Could not tell {admin.display_name}: {e}")
    if push:
        link = _link(db).replace("/#requests", "/#health")
        pushover.send(db, f"Tentacle: {title}", message, link)


def raise_alert(db: Session, key: str, area: str, title: str, message: str, push: bool = True) -> bool:
    """A problem seen now. True when it's new (the admins were told)."""
    now = datetime.utcnow()
    row = db.query(AdminAlert).filter(AdminAlert.key == key).first()
    if row is not None and row.active:
        row.last_seen_at = now
        row.message = message[:500]
        db.commit()
        return False
    if row is None:
        row = AdminAlert(key=key)
        db.add(row)
    row.area, row.title, row.message = area, title[:200], message[:500]
    row.active, row.started_at, row.last_seen_at, row.resolved_at = True, now, now, None
    db.commit()
    logger.warning(f"[Alerts] {title}: {message}")
    _tell_admins(db, title, message, push)
    return True


def clear_alert(db: Session, key: str, fixed_message: str = "", push: bool = True, tell: bool = True) -> bool:
    """A problem gone. True when it was active (the admins were told, unless
    `tell` is False: nothing to say, e.g. a game nobody booked has started)."""
    row = db.query(AdminAlert).filter(AdminAlert.key == key, AdminAlert.active == True).first()  # noqa: E712
    if row is None:
        return False
    row.active, row.resolved_at = False, datetime.utcnow()
    db.commit()
    logger.info(f"[Alerts] Over: {row.title}")
    if tell:
        _tell_admins(db, f"Fixed: {row.title}", fixed_message or "It works again.", push)
    else:
        from services import live_updates
        live_updates.publish("health", admins=True)
    return True


def active(db: Session, area: Optional[str] = None) -> list:
    q = db.query(AdminAlert).filter(AdminAlert.active == True)  # noqa: E712
    if area:
        q = q.filter(AdminAlert.area == area)
    return q.order_by(AdminAlert.started_at).all()


# ── What is wrong now ───────────────────────────────────────────────────────

def _seen_providers(db: Session) -> dict:
    """key -> (area, title, message, push) for failing providers, titled by
    which kind of trouble it is (services/provider_status: down, refusing
    this home's connection, the account), and an account that ends within
    a week."""
    from services import provider_health, provider_status
    out = {}
    state = provider_health.load_state(db)
    now = provider_health._now()
    for p in db.query(Provider).all():
        entry = state.get(str(p.id)) or {}
        if not (p.active or p.live_tv_enabled):
            continue
        area = "livetv" if p.live_tv_enabled else "library"
        if entry.get("state") != "failing":
            soon = provider_status._expiry(p.name, entry, now)
            if soon:
                out[f"provider_expiry:{p.id}"] = (area, soon["title"], soon["text"], True)
            continue
        said = provider_status.describe(p.name, entry, now, admin=True) or {}
        title = {"down": f"{p.name} is down", "blocked": f"{p.name} is refusing this home's connection",
                 "account": said.get("title"), "offline": said.get("title")}.get(said.get("kind")) \
            or f"{p.name} is failing"
        message = said.get("text") or entry.get("reason") or "The provider doesn't answer."
        if entry.get("reason") and said.get("kind") != "other":
            message += f" ({entry['reason']})"
        out[f"provider:{p.id}"] = (area, title, message, False)
    return out


def _seen_guides(db: Session) -> dict:
    """A Live TV guide whose download keeps failing, or that has run out
    (routers.livetv.guide_problem, #709): the guide sync retries it by itself,
    this tells the admins when that hasn't helped for hours."""
    from routers.livetv import guide_problem, live_tv_providers
    out = {}
    for p in live_tv_providers(db):
        problem = guide_problem(db, p)
        if problem:
            out[f"guide:{p.id}"] = ("guide", f"The Live TV guide of {p.name} isn't updating", problem, True)
    return out


def _seen_arr(db: Session) -> dict:
    from services import arr_insight
    out = {}
    for prob in arr_insight.problems(db):
        if prob.get("kind") == "unreachable":
            out[f"arr:{prob['app'].lower()}"] = ("requests", f"{prob['app']} can't be reached",
                                                 prob.get("message") or "", True)
        elif prob.get("kind") == "disk" and prob.get("level") == "error":
            out[f"disk:{prob.get('disk')}"] = ("downloads", "A disk is almost full", prob.get("message") or "", True)
    return out


def _seen_downloads(db: Session) -> dict:
    from services import download_health as D
    stuck = 0
    stall_state = D.get_stall_state(db)
    for app in ("radarr", "sonarr"):
        url, key = D._arr_conn(db, app)
        if not url or not key:
            continue
        try:
            records = D.fetch_queue_records(url, key, app)
        except Exception:
            continue    # unreachable is its own alert
        stuck += sum(1 for r in records if D.classify_queue_item(r, stall_state)["status"] in ("stuck", "import_blocked"))
    if not stuck:
        return {}
    noun = "download is" if stuck == 1 else "downloads are"
    return {"downloads:stuck": ("downloads", f"{stuck} {noun} stuck",
                                "Open Tentacle → Health → Downloads to fix or remove them.", True)}


def _seen_livetv(db: Session) -> dict:
    from services import livetv_tuners
    st = livetv_tuners.last_status(db)
    if st.get("last_ok") is False and not st.get("running"):
        if st.get("last_unreachable"):
            # The last run only found Jellyfin not answering: that says nothing about the
            # setup. Fail this check so its alerts stay as they are (check()).
            raise RuntimeError("the last Live TV sync couldn't reach Jellyfin")
        return {"livetv:setup": ("livetv", "Live TV isn't set up in Jellyfin",
                                 st.get("last_message") or "Tentacle couldn't set the tuners up.", True)}
    return {}


# The last check's question to Jellyfin timed out (_seen_jellyfin)
_jellyfin_timed_out = False


def _seen_jellyfin(db: Session) -> dict:
    import requests
    from services.livetv_tuners import jellyfin_for
    jf = jellyfin_for(db)
    if jf is None:
        return {}
    global _jellyfin_timed_out
    before, _jellyfin_timed_out = _jellyfin_timed_out, False
    try:
        jf.get("/System/Info/Public")
        return {}
    except requests.ReadTimeout:
        # It took the request and didn't answer in time: as a rule busy, not down
        # (its nightly trickplay job). Only a second check in a row that says so
        # is an alert; until then this check fails, so an alert stays as it is.
        _jellyfin_timed_out = True
        if not before:
            raise RuntimeError("Jellyfin is slow to answer; the next check decides")
    except requests.RequestException:
        pass
    return {"jellyfin:down": ("server", "Jellyfin can't be reached",
                              "Nobody can watch anything until Jellyfin is back.", True)}


def _disk_size(f: dict) -> int:
    """Free + used bytes; 0 when Jellyfin couldn't read the folder (-1s: a
    missing folder, no permission, a share not mounted)."""
    free, used = f.get("FreeSpace") or 0, f.get("UsedSpace") or 0
    return free + used if free >= 0 and used >= 0 else 0


def _same_disk(a: dict, b: dict) -> bool:
    """Two folders of Jellyfin's /System/Info/Storage on one filesystem: the
    same size (free + used) and, read a moment apart, about the same free space
    (two equal drives aren't one). DeviceId is only the path there."""
    size_a, size_b = _disk_size(a), _disk_size(b)
    if size_a <= 0 or size_b <= 0 or size_a != size_b:
        return False
    return abs((a.get("FreeSpace") or 0) - (b.get("FreeSpace") or 0)) < 2 ** 30


def _gb(n) -> str:
    return f"{(n or 0) / 1e9:.0f} GB"


def _seen_storage(db: Session) -> dict:
    """Recordings, or a library folder, on the disk with Jellyfin's own data
    (config, database, metadata) while other libraries are on another disk:
    media meant for the media disk is filling the system disk (Lucas,
    2026-11-09: Live TV recorded into Jellyfin's default folder, its
    container's disk lost 7 GB a day). One disk for everything says nothing.
    Jellyfin before 10.11 has no /System/Info/Storage: nothing to say."""
    import requests
    from services.livetv_tuners import jellyfin_for
    jf = jellyfin_for(db)
    if jf is None:
        return {}
    try:
        st = jf.get("/System/Info/Storage") or {}
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return {}
        raise
    system = st.get("ProgramDataFolder") or {}
    folders = [(lib, f) for lib in st.get("Libraries") or [] for f in lib.get("Folders") or []]
    # another disk = a folder Jellyfin could read that isn't on the system disk
    if not _disk_size(system) or not any(_disk_size(f) and not _same_disk(system, f) for _, f in folders):
        return {}
    cfg = jf.get("/System/Configuration/livetv") or {}
    rec_paths = {p.rstrip("/\\").casefold() for p in [cfg.get("RecordingPath"), cfg.get("MovieRecordingPath"),
                                                      cfg.get("SeriesRecordingPath")] + list(cfg.get("MediaLocationsCreated") or []) if p}
    free = _gb(system.get("FreeSpace"))
    out = {}
    for lib, f in folders:
        if not _same_disk(system, f):
            continue
        path = (f.get("Path") or "").rstrip("/\\")
        if path.casefold() in rec_paths:
            out["storage:recordings"] = (
                "storage", "Live TV recordings are filling Jellyfin's system disk",
                f"Jellyfin records into {path}, on the disk with its own data ({free} free), not on the disk "
                f"with your other media. In Jellyfin: Dashboard → Live TV → Recording path, choose a folder on "
                f"the media disk, then move the recordings there.", True)
        else:
            out[f"storage:library:{lib.get('Id')}:{path}"] = (
                "storage", f"“{lib.get('Name') or 'A library'}” is on Jellyfin's system disk",
                f"Its folder {path} is on the disk with Jellyfin's own data ({free} free), not on the disk with "
                f"your other media.", True)
    return out


CHECKS = (_seen_providers, _seen_guides, _seen_arr, _seen_downloads, _seen_livetv, _seen_jellyfin, _seen_storage)


def check(db: Session) -> dict:
    """Raise what is wrong, clear what was wrong and isn't any more. A check
    that fails itself leaves its alerts as they are."""
    seen, owned_prefixes = {}, set()
    for fn in CHECKS:
        try:
            found = fn(db)
        except Exception as e:
            logger.debug(f"[Alerts] {fn.__name__} failed: {e}")
            continue
        seen.update(found)
        owned_prefixes.add(fn.__name__)
    raised = sum(raise_alert(db, k, *v) for k, v in seen.items())
    prefix_of = {"_seen_providers": "provider:", "_seen_guides": "guide:", "_seen_arr": "arr:", "_seen_downloads": "downloads:",
                 "_seen_livetv": "livetv:", "_seen_jellyfin": "jellyfin:", "_seen_storage": "storage:"}
    checked = tuple(prefix_of[n] for n in owned_prefixes)
    cleared = 0
    for row in active(db):
        if row.key in seen:
            continue
        if row.key.startswith(checked) or (row.key.startswith("disk:") and "_seen_arr" in owned_prefixes):
            push = not row.key.startswith("provider:")
            fixed = "It works again." if row.key.startswith("provider:") else \
                "It's on the media disk now." if row.key.startswith("storage:") else ""
            cleared += clear_alert(db, row.key, fixed, push=push)
    return {"raised": raised, "cleared": cleared, "active": len(active(db))}


def run_check() -> None:
    """The scheduled job."""
    from models.database import SessionLocal
    db = SessionLocal()
    try:
        check(db)
    except Exception:
        logger.exception("[Alerts] Check failed")
    finally:
        db.close()


# ── Plain words for the family ──────────────────────────────────────────────

_FAMILY_TEXT = {
    "livetv": "Live TV is unavailable right now. {who} knows.",
    "guide": "The TV guide may be missing programmes right now. {who} knows.",
    "library": "Some movies and shows may not play right now. {who} knows.",
    "requests": "New requests will wait a little: downloads are paused for now. {who} knows.",
    "downloads": "New downloads are paused for now. {who} knows.",
    "server": "Tentacle is having trouble right now. {who} knows.",
}


def family_messages(db: Session) -> list:
    """One plain line per area with an active problem: no addresses, codes or
    app names. Same for everyone (admins see the details on Health).

    The provider's own lines come first and say which kind of trouble it is
    (services/provider_status: "IPTV Bears is down right now (their server
    isn't answering), since 6:30 PM. ..."), straight from provider health,
    so they show and go without waiting for the 10-minute alert check; a
    provider's alert never adds a general line on top."""
    from services.approvals import approver_name
    from services import provider_status
    who = approver_name(db)
    if who == "your admin":
        who = "Your admin"
    try:
        said = provider_status.messages(db)
    except Exception as e:
        logger.warning(f"[Alerts] Provider status not read: {e}")
        said = []
    out = []
    for m in said:
        text = m["text"]
        if m["kind"] in ("blocked", "account", "other"):
            text += f" {who} knows."
        out.append({**m, "text": text})
    areas = []
    for row in active(db):
        if row.key.startswith(("provider:", "provider_expiry:")):
            continue        # said above, in its own words, or over already
        if row.area in ADMIN_AREAS:
            continue
        if row.area not in areas:
            areas.append(row.area)
    return out + [{"area": a, "text": _FAMILY_TEXT[a].format(who=who)} for a in AREAS if a in areas]
