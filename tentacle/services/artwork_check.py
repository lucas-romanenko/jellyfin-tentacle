"""Logos in the household's language for titles Jellyfin already has (#888).

Jellyfin picks a title's logo once, when it first scans it: its TMDB image
fetcher prefers the library language but falls back to any language, saves
the file and never looks again. So a German film got a Chinese logo on the
home banner, though TMDB had German and English ones.

New .nfo files name the right logo (services/tmdb.py, services/nfo.py).
This pass fixes the ones Jellyfin saved before, for the titles Tentacle
manages (its movies and series; other titles are left as Jellyfin has
them):

  - TMDB's logos for the title (all languages, one request) tell which one
    Jellyfin saved: Jellyfin keeps a downloaded logo at its original size,
    and the sizes of one title's logos differ. A logo whose size matches
    none of them came from somewhere else (an admin's upload, another
    image source) and is left alone.
  - In the household's language, the title's own language or without text
    (services/artwork_language.py): kept.
  - In another language, or no logo at all: the best fitting logo is set
    (Jellyfin downloads it from TMDB); when none fits, the foreign one is
    removed, so the banner shows the title in words instead.

Each title is checked once per household language (ArtworkCheck). One that
got no logo in the household's language yet is checked again weekly while
it is new (NEW_DAYS), since better logos are often uploaded to TMDB after a
film comes out; and again when Jellyfin gave it a logo after Tentacle
removed one. A pass does at most PER_PASS titles, newest first, so a big
library catches up over a day or two without loading anything.

Runs from main.py's scheduler every PASS_MINUTES; never in tests.
"""
import logging
from datetime import datetime, timedelta
from typing import Optional

import requests

from models.database import ArtworkCheck, Movie, Series, SessionLocal, get_setting
from services import artwork_language as A

logger = logging.getLogger(__name__)

PASS_MINUTES = 15
PER_PASS = 200
NEW_DAYS = 60
RECHECK_DAYS = 7
FAILED_RETRY_DAYS = 1
PAGE = 2000
TMDB_IMAGE = "https://image.tmdb.org/t/p/original"
_KIND = {"Movie": "movie", "Series": "series"}
_TMDB_PATH = {"movie": "movie", "series": "tv"}


def _created(item: dict) -> Optional[datetime]:
    raw = (item.get("DateCreated") or "")[:19]
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _has_logo(item: dict) -> bool:
    return bool((item.get("ImageTags") or {}).get("Logo"))


def list_items(jf) -> list:
    """Jellyfin's movies and series with a TMDB id: [(kind, tmdb_id, item)].
    Not the ones an admin locked in Jellyfin ("Lock this item"): their
    pictures stay as they are."""
    out = []
    start = 0
    while True:
        page = jf.get("/Items", IncludeItemTypes="Movie,Series", Recursive="true",
                      Fields="ProviderIds,DateCreated,Settings", EnableImageTypes="Logo", ImageTypeLimit=1,
                      EnableUserData="false", Limit=PAGE, StartIndex=start) or {}
        items = page.get("Items") or []
        for it in items:
            kind = _KIND.get(it.get("Type"))
            tmdb = str((it.get("ProviderIds") or {}).get("Tmdb") or "")
            if kind and tmdb.isdigit() and not it.get("LockData"):      # LockData: a Settings field
                out.append((kind, int(tmdb), it))
        start += len(items)
        if not items or start >= (page.get("TotalRecordCount") or 0):
            return out


def is_due(row: Optional[ArtworkCheck], lang: str, items: list, now: datetime) -> bool:
    if row is None or row.language != lang:
        return True
    if row.action == "failed":
        return (row.checked_at or datetime.min) < now - timedelta(days=FAILED_RETRY_DAYS)
    if row.logo_language == "other" or row.logo_language == lang:
        return False
    if row.action == "removed" or row.logo_language is None:
        if any(_has_logo(it) for it in items):
            return True                # Jellyfin gave it a logo again
    newest = max((_created(it) or datetime.min for it in items), default=datetime.min)
    return newest > now - timedelta(days=NEW_DAYS) and \
        (row.checked_at or datetime.min) < now - timedelta(days=RECHECK_DAYS)


def decide(current: Optional[dict], logos: list, lang: str, original: Optional[str]) -> tuple:
    """What to do with one Jellyfin item's logo: (action, logo language,
    TMDB logo to set or None). `current` is Jellyfin's Logo image info
    (Width, Height) or None."""
    order = A.logo_order(lang, original)
    want = A.pick_logo(logos, lang, original)
    want_lang = (want.get("iso_639_1") or "") if want else None
    if current is None:
        return ("set", want_lang, want) if want else ("kept", None, None)
    size = (current.get("Width"), current.get("Height"))
    if not all(size):
        # Jellyfin didn't measure it: which one it is can't be told
        return ("set", want_lang, want) if want else ("left", "other", None)
    same = [l for l in logos or [] if (l.get("width"), l.get("height")) == size]
    if not same:
        return "left", "other", None
    ranks = [(r, l) for l in same for r in [A._rank(l.get("iso_639_1"), order)] if r is not None]
    if ranks and len(ranks) < len(same):
        # The size is a fitting logo's and a foreign one's alike (one
        # template, two languages): don't trust it, set the wanted one
        return "set", want_lang, want
    if ranks:
        rank, have = min(ranks, key=lambda t: t[0])
        if want is None or rank <= want["rank"]:
            return "kept", have.get("iso_639_1") or "", None
    if want:
        return "set", want_lang, want
    return "removed", None, None


def _original_language(tmdb, kind: str, tmdb_id: int) -> Optional[str]:
    details = tmdb.get_movie_details(tmdb_id) if kind == "movie" else tmdb.get_series_details(tmdb_id)
    return (details or {}).get("original_language") or None


def check_title(jf, tmdb, kind: str, tmdb_id: int, items: list, lang: str) -> Optional[tuple]:
    """Check (and fix) the logo of every Jellyfin item of one title.
    (action, logo language) of the first item; None when TMDB couldn't
    answer (tried again next pass)."""
    tmdb._tl.status = None
    try:
        images = tmdb._request(f"{_TMDB_PATH[kind]}/{tmdb_id}/images")
    except Exception:
        return None
    if images is None:
        return None
    logos = images.get("logos") or []
    original = _original_language(tmdb, kind, tmdb_id)
    result = None
    for it in items:
        iid = it["Id"]
        infos = jf.get(f"/Items/{iid}/Images") or []
        current = next((i for i in infos if i.get("ImageType") == "Logo"), None)
        action, logo_lang, want = decide(current, logos, lang, original)
        if action == "set":
            jf.post(f"/Items/{iid}/RemoteImages/Download", None, Type="Logo", ProviderName="TheMovieDb",
                    ImageUrl=TMDB_IMAGE + want["file_path"])
            logger.info(f"[Artwork] {it.get('Name')}: logo in {logo_lang or 'no language'} set")
        elif action == "removed":
            jf.delete(f"/Items/{iid}/Images/Logo")
            logger.info(f"[Artwork] {it.get('Name')}: logo in another language removed (none in {lang})")
        result = result or (action, logo_lang)
    return result


def run_pass(db, jf, tmdb, now: Optional[datetime] = None, limit: int = PER_PASS) -> dict:
    """One pass: up to `limit` due titles, newest first. Counts by action."""
    now = now or datetime.utcnow()
    lang = A.refresh(db)
    managed = {("movie", t) for (t,) in db.query(Movie.tmdb_id).all()} | \
              {("series", t) for (t,) in db.query(Series.tmdb_id).all()}
    titles = {}
    for kind, tmdb_id, it in list_items(jf):
        if (kind, tmdb_id) in managed:
            titles.setdefault((kind, tmdb_id), []).append(it)
    rows = {(r.media_type, r.tmdb_id): r for r in db.query(ArtworkCheck).all()}
    due = [(k, v) for k, v in titles.items() if is_due(rows.get(k), lang, v, now)]
    due.sort(key=lambda kv: max((_created(i) or datetime.min for i in kv[1])), reverse=True)
    counts = {}
    for (kind, tmdb_id), items in due[:limit]:
        try:
            got = check_title(jf, tmdb, kind, tmdb_id, items, lang)
        except requests.RequestException as e:
            logger.debug(f"[Artwork] {kind} {tmdb_id}: {e}")
            got = ("failed", None)
        if got is None:
            # TMDB didn't answer: a 404 (an id TMDB dropped) waits a day like
            # a failure; anything else (down, too many requests) next pass
            if getattr(tmdb._tl, "status", None) != 404:
                continue
            got = ("failed", None)
        action, logo_lang = got
        row = rows.get((kind, tmdb_id))
        if row is None:
            row = ArtworkCheck(media_type=kind, tmdb_id=tmdb_id)
            db.add(row)
            rows[(kind, tmdb_id)] = row
        row.language, row.logo_language, row.action, row.checked_at = lang, logo_lang, action, now
        counts[action] = counts.get(action, 0) + 1
        db.commit()
    counts["due"] = max(0, len(due) - limit)
    return counts


def summary(db, lang: Optional[str] = None) -> dict:
    """For Server → Settings: how far the logo check got for the language."""
    lang = lang or A.content_language(db)
    rows = db.query(ArtworkCheck).filter(ArtworkCheck.language == lang).all()
    return {"checked": len(rows), "set": sum(1 for r in rows if r.action == "set"),
            "removed": sum(1 for r in rows if r.action == "removed"),
            "titles": db.query(Movie).count() + db.query(Series).count()}


def run_scheduled():
    from services.livetv_tuners import jellyfin_for
    from services.tmdb import TMDBService, get_tmdb_token
    db = SessionLocal()
    try:
        jf = jellyfin_for(db)
        if jf is None:
            return
        tmdb = TMDBService(get_tmdb_token(db), get_setting(db, "data_dir", "/data") or "/data")
        counts = run_pass(db, jf, tmdb)
        if counts.get("set") or counts.get("removed"):
            logger.info(f"[Artwork] Logo pass: {counts}")
    except Exception as e:
        logger.warning(f"[Artwork] Logo pass failed: {e}")
    finally:
        db.close()
