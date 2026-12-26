"""A trailer for titles Jellyfin already has without one (#933).

Jellyfin's own TMDB lookup takes only videos of type Trailer in the
library's language, so about 1 in 5 films and 1 in 3 shows had no Trailer
button although TMDB had a trailer in the film's own language, or a teaser.

New .nfo files name the trailer (services/tmdb.py picks it: a trailer, then
a teaser; in the household's language, then one without a language, then
the title's own; services/nfo.py writes it). This pass adds it to the .nfo
of the titles Tentacle manages that Jellyfin has no trailer for, streamed
and downloaded alike (other titles, such as the YouTube library, are left
as Jellyfin has them), then asks Jellyfin to read that one item again:

  - Jellyfin lists a trailer for the title: nothing to do.
  - TMDB has a trailer or teaser: it goes into the .nfo (only a <trailer>
    line is added; nothing else in the file changes), and the item is
    refreshed (Default mode: Jellyfin reads the changed .nfo, keeps its
    own trailers, and adds this one).
  - TMDB has none: nothing is written (no empty <trailer/>). Checked again
    weekly while the title is new (NEW_DAYS), since trailers are often
    uploaded to TMDB after a film comes out.

A pass does at most PER_PASS titles, newest first, so a big library
catches up over a day or two and Jellyfin never re-reads thousands of .nfo
files at once.

Runs from main.py's scheduler every PASS_MINUTES; never in tests.
"""
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import requests

from models.database import Movie, Series, SessionLocal, TrailerCheck, get_setting
from services.nfo import add_nfo_trailer

logger = logging.getLogger(__name__)

PASS_MINUTES = 15
PER_PASS = 100
NEW_DAYS = 60
RECHECK_DAYS = 7
FAILED_RETRY_DAYS = 1
PAGE = 2000
_KIND = {"Movie": "movie", "Series": "series"}


def _created(item: dict) -> Optional[datetime]:
    raw = (item.get("DateCreated") or "")[:19]
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def list_items(jf) -> list:
    """Jellyfin's movies and series with a TMDB id: [(kind, tmdb_id, item)]."""
    out = []
    start = 0
    while True:
        page = jf.get("/Items", IncludeItemTypes="Movie,Series", Recursive="true",
                      Fields="ProviderIds,DateCreated,RemoteTrailers", EnableImages="false",
                      EnableUserData="false", Limit=PAGE, StartIndex=start) or {}
        items = page.get("Items") or []
        for it in items:
            kind = _KIND.get(it.get("Type"))
            tmdb = str((it.get("ProviderIds") or {}).get("Tmdb") or "")
            if kind and tmdb.isdigit():
                out.append((kind, int(tmdb), it))
        start += len(items)
        if not items or start >= (page.get("TotalRecordCount") or 0):
            return out


def is_due(row: Optional[TrailerCheck], items: list, now: datetime) -> bool:
    if any(it.get("RemoteTrailers") for it in items):
        return False
    if row is None:
        return True
    checked = row.checked_at or datetime.min
    if row.action == "failed":
        return checked < now - timedelta(days=FAILED_RETRY_DAYS)
    if row.action in ("written", "has"):
        # Jellyfin hasn't taken it yet (busy, or the refresh was lost): once more a week later
        return checked < now - timedelta(days=RECHECK_DAYS)
    newest = max((_created(it) or datetime.min for it in items), default=datetime.min)
    return newest > now - timedelta(days=NEW_DAYS) and checked < now - timedelta(days=RECHECK_DAYS)


def _refresh(jf, item_id: str) -> None:
    # Default for images too: a Series refresh also creates new episodes,
    # which would keep no images with image refresh off (#677)
    jf.post(f"/Items/{item_id}/Refresh", None, MetadataRefreshMode="Default", ImageRefreshMode="Default",
            ReplaceAllMetadata="false", ReplaceAllImages="false")


def check_title(jf, tmdb, kind: str, tmdb_id: int, items: list, nfo_path: Optional[str],
                fresh: bool = False) -> Optional[str]:
    """Add the TMDB trailer to one title's .nfo and have Jellyfin read it.
    The action; None when TMDB couldn't answer (tried again next pass).
    `fresh`: TMDB is asked again rather than the cached details (a new
    title with no trailer last week)."""
    if fresh:
        tmdb._cache_path(f"{kind}_details:{tmdb_id}").unlink(missing_ok=True)
    tmdb._tl.status = None
    tmdb._tl.failed = False
    details = tmdb.get_movie_details(tmdb_id) if kind == "movie" else tmdb.get_series_details(tmdb_id)
    if not details:
        # TMDB down or busy: next pass; anything else (an id TMDB dropped,
        # no key): a day later, so it doesn't hold a place in every pass
        return None if tmdb._lookup_failed() else "failed"
    key = details.get("nfo_trailer")
    if not key:
        return "none"
    nfo = Path(nfo_path) if nfo_path else None
    if nfo is None or not nfo.is_file():
        return "no_nfo"
    action = add_nfo_trailer(nfo, key)
    if action == "skipped":
        return "no_nfo"
    for it in items:
        _refresh(jf, it["Id"])
    if action == "written":
        logger.info(f"[Trailers] {items[0].get('Name')}: trailer added")
    return action


def _nfo_paths(db) -> dict:
    out = {}
    for kind, model in (("movie", Movie), ("series", Series)):
        for tmdb_id, nfo in db.query(model.tmdb_id, model.nfo_path).all():
            out[(kind, tmdb_id)] = nfo
    return out


def run_pass(db, jf, tmdb, now: Optional[datetime] = None, limit: int = PER_PASS) -> dict:
    """One pass: up to `limit` due titles, newest first. Counts by action."""
    now = now or datetime.utcnow()
    nfos = _nfo_paths(db)
    titles = {}
    for kind, tmdb_id, it in list_items(jf):
        if (kind, tmdb_id) in nfos:
            titles.setdefault((kind, tmdb_id), []).append(it)
    rows = {(r.media_type, r.tmdb_id): r for r in db.query(TrailerCheck).all()}
    due = [(k, v) for k, v in titles.items() if is_due(rows.get(k), v, now)]
    due.sort(key=lambda kv: max((_created(i) or datetime.min for i in kv[1])), reverse=True)
    counts = {}
    for (kind, tmdb_id), items in due[:limit]:
        try:
            row = rows.get((kind, tmdb_id))
            action = check_title(jf, tmdb, kind, tmdb_id, items, nfos[(kind, tmdb_id)],
                                 fresh=row is not None and row.action == "none")
        except requests.RequestException as e:
            logger.debug(f"[Trailers] {kind} {tmdb_id}: {e}")
            action = "failed"
        if action is None:
            continue
        row = rows.get((kind, tmdb_id))
        if row is None:
            row = TrailerCheck(media_type=kind, tmdb_id=tmdb_id)
            db.add(row)
            rows[(kind, tmdb_id)] = row
        row.action, row.checked_at = action, now
        counts[action] = counts.get(action, 0) + 1
        db.commit()
    counts["due"] = max(0, len(due) - limit)
    return counts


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
        if counts.get("written"):
            logger.info(f"[Trailers] Trailer pass: {counts}")
    except Exception as e:
        logger.warning(f"[Trailers] Trailer pass failed: {e}")
    finally:
        db.close()
