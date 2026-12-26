"""OpenSubtitles.com, asked by Tentacle itself (no Jellyfin plugin needed).

Why: a language a title's file doesn't carry used to come only through
Jellyfin's Open Subtitles plugin, which an admin had to install and sign in
to. Now Tentacle asks the site directly with its own app key (one key per
app, as the site's terms ask: never one per install, never the admin's
login shipped), so a fresh install gets subtitles with nothing to set up.

Limits (the site's, per home): searching is free; downloads with the app
key alone are 5 a day per internet address. An admin who signs in to an
OpenSubtitles account (Server > Settings > Services) gets that account's
allowance instead (10+ a day). When the day's downloads are used up, the
site is left alone until its reset time, and Jellyfin's plugin (when an
install has it) is used meanwhile (services/subtitle_fetch.py).

The site asks that "Subtitles provided by OpenSubtitles.com" is shown where
subtitles are picked: the words of every fetched subtitle say where it came
from, and the Subtitles & skipping page says it.
"""
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from services import watch_prefs

logger = logging.getLogger(__name__)

API = "https://api.opensubtitles.com/api/v1"
NAME = "OpenSubtitles.com"
# Tentacle's app key ("API consumer" on opensubtitles.com, made by the
# maintainer). It names the app, not a person: every install shares it, as
# the site's terms ask, and as Bazarr and subliminal ship theirs. Empty
# until the key exists: then Tentacle uses Jellyfin's plugin, as before.
APP_KEY = ""
USER_KEY = "opensubtitles_username"
PASSWORD_KEY = "opensubtitles_password"
# Languages whose site code isn't the plain two letters.
_SITE_CODE = {"por": "pt-pt", "chi": "zh-cn"}

_lock = threading.Lock()
# The signed-in session: {"token", "base", "user"}; reset when the login changes.
_session: dict = {}
# No downloads before this (epoch seconds): the day's allowance is used up.
_resting_until = 0.0


class Unavailable(Exception):
    """The site can't give a subtitle now (no app key, the day's downloads
    used up, a login it refused): another source is tried."""


def app_key() -> str:
    return APP_KEY


def available() -> bool:
    return bool(app_key()) and time.time() >= _resting_until


def site_code(lang: str) -> str:
    """ISO 639-2/B ("eng") as the site writes it ("en"); "" when it has none."""
    return _SITE_CODE.get(lang) or watch_prefs.TWO_LETTER.get(lang, "")


def _version() -> str:
    """"1.43.0": the site wants "AppName v1.2.3" (a bad User-Agent is refused)."""
    try:
        from services import versions
        v = (versions.current() or "").lstrip("vV").split("+")[0]
    except Exception:
        v = ""
    return v if v[:1].isdigit() else "1.0"


def _headers(token: str = "") -> dict:
    h = {"Api-Key": app_key(), "User-Agent": f"Tentacle v{_version()}", "Accept": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _login(db, login: Optional[tuple] = None) -> dict:
    """The signed-in session when an admin gave an account, else {} (the
    app key's own allowance). `login` (name, password): Test's, not stored."""
    import requests
    from models.database import get_setting
    user, password = login or ((get_setting(db, USER_KEY, "") or "").strip(), get_setting(db, PASSWORD_KEY, "") or "")
    if not user or not password:
        return {}
    with _lock:
        if login is None and _session.get("user") == user and _session.get("token"):
            return dict(_session)
    r = requests.post(f"{API}/login", json={"username": user, "password": password}, headers=_headers(), timeout=30)
    if r.status_code in (400, 401, 403):
        raise Unavailable("OpenSubtitles refused the account's name or password (Server > Settings > Services)")
    r.raise_for_status()
    body = r.json() or {}
    base = (body.get("base_url") or "api.opensubtitles.com").strip("/")
    if login is not None:
        return {"token": body.get("token") or "", "base": f"https://{base}/api/v1", "user": user}
    with _lock:
        _session.clear()
        _session.update({"token": body.get("token") or "", "base": f"https://{base}/api/v1", "user": user})
        return dict(_session)


def forget_login() -> None:
    """The account was changed or removed: sign in again next time."""
    with _lock:
        _session.clear()


def check_login(db, login: Optional[tuple] = None) -> str:
    """Server > Settings' Test: signs in (with what the form holds, else
    what is stored) and says the account's allowance."""
    import requests
    if not app_key():
        raise Unavailable("This Tentacle build has no OpenSubtitles app key yet")
    s = _login(db, login)
    if not s:
        return f"No account: {NAME} with Tentacle's own key (5 subtitles a day)"
    r = requests.get(f"{s['base']}/infos/user", headers=_headers(s["token"]), timeout=30)
    r.raise_for_status()
    data = (r.json() or {}).get("data") or {}
    allowed = data.get("allowed_downloads")
    return f"Signed in to {NAME}" + (f": {allowed} subtitles a day" if allowed else "")


def ids_for(item: dict, series: Optional[dict] = None) -> dict:
    """The search's title part from a Jellyfin item: IMDb or TMDB id (an
    episode by its show's id with season and episode), or the name and year
    when Jellyfin knows no id."""
    def num(v):
        return str(v).lower().replace("tt", "").lstrip("0") if v else ""
    own = {k.lower(): v for k, v in (item.get("ProviderIds") or {}).items()}
    if item.get("Type") == "Episode":
        show = {k.lower(): v for k, v in ((series or {}).get("ProviderIds") or {}).items()}
        season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
        if season is not None and episode is not None:
            if num(show.get("imdb")):
                return {"parent_imdb_id": num(show["imdb"]), "season_number": str(season), "episode_number": str(episode)}
            if num(show.get("tmdb")):
                return {"parent_tmdb_id": num(show["tmdb"]), "season_number": str(season), "episode_number": str(episode)}
        if num(own.get("imdb")):
            return {"imdb_id": num(own["imdb"])}
        return {}       # an episode by name alone would be any show's
    if num(own.get("imdb")):
        return {"imdb_id": num(own["imdb"])}
    if num(own.get("tmdb")):
        return {"tmdb_id": num(own["tmdb"])}
    if item.get("Name") and item.get("ProductionYear"):
        return {"query": item["Name"].lower(), "year": str(item["ProductionYear"]), "type": "movie"}
    return {}


def search(db, item: dict, lang: str, series: Optional[dict] = None) -> list:
    """The site's subtitles for the title in `lang`, as subtitle_fetch.rank
    reads them (Id, Format, DownloadCount, HearingImpaired, IsForced,
    ProviderName). Searching costs none of the day's downloads."""
    import requests
    if not app_key():
        raise Unavailable("no app key")
    code = site_code(lang)
    what = ids_for(item, series)
    if not code or not what:
        return []
    params = dict(what, languages=code)
    # The site wants the parameters sorted and lower case (else a redirect).
    params = {k: str(v).lower() for k, v in sorted(params.items())}
    r = requests.get(f"{API}/subtitles", params=params, headers=_headers(), timeout=30)
    r.raise_for_status()
    out = []
    for row in (r.json() or {}).get("data") or []:
        a = row.get("attributes") or {}
        files = a.get("files") or []
        if not files or a.get("machine_translated") or a.get("ai_translated"):
            continue
        out.append({"Id": f"os:{files[0].get('file_id')}", "Format": "srt", "ProviderName": NAME,
                    "DownloadCount": a.get("download_count") or 0, "HearingImpaired": bool(a.get("hearing_impaired")),
                    "IsForced": bool(a.get("foreign_parts_only")), "IsHashMatch": False})
    return out


def _rest_until(reset) -> None:
    global _resting_until
    until = time.time() + 6 * 3600
    try:
        if isinstance(reset, str) and reset:
            until = datetime.fromisoformat(reset.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        pass
    _resting_until = max(until, time.time() + 60)
    logger.info(f"[Subtitles] {NAME}: today's downloads are used up; asked again after "
                f"{datetime.fromtimestamp(_resting_until, timezone.utc):%H:%M} UTC")


def download(db, ref: str) -> bytes:
    """The subtitle file for a search answer's Id ("os:<file id>"): spends
    one of the day's downloads."""
    import requests
    if not available():
        raise Unavailable("resting")
    s = _login(db)
    base = s.get("base") or API
    r = requests.post(f"{base}/download", json={"file_id": int(ref.split(":", 1)[1])},
                      headers=_headers(s.get("token", "")), timeout=30)
    if r.status_code == 401 and s:
        forget_login()
        raise Unavailable("the account's sign-in ran out")
    if r.status_code in (406, 429):
        try:
            body = r.json() or {}
        except ValueError:
            body = {}
        if r.status_code == 406 or body.get("remaining") == 0:
            _rest_until(body.get("reset_time_utc") or "")
        raise Unavailable("today's downloads are used up" if r.status_code == 406 else "too many requests")
    r.raise_for_status()
    body = r.json() or {}
    link = body.get("link")
    if not link:
        raise Unavailable(body.get("message") or "no link")
    if body.get("remaining") == 0:
        _rest_until(body.get("reset_time_utc") or "")
    f = requests.get(link, headers={"User-Agent": _headers()["User-Agent"]}, timeout=60)
    f.raise_for_status()
    return f.content
