"""IMDb and Rotten Tomatoes scores on every title Tentacle manages.

Every Tentacle client shows Jellyfin's CommunityRating as "IMDb" and its
CriticRating as "Rotten Tomatoes". Jellyfin fills CommunityRating from the
.nfo first and its fetchers only fill what is empty, TMDB before OMDb, so
before this it held TMDB's score. This pass keeps them right:

  - IMDb is asked for the score of every title with an IMDb id (batched,
    a few batches per pass, again weekly) and the score is kept in
    imdb_ratings.
  - A title whose Jellyfin CommunityRating isn't that score gets it as the
    .nfo's <rating> (services/nfo.set_nfo_rating; 0 when IMDb has none, so
    TMDB's fetcher can't fill it in; the clients hide 0), and the item is
    refreshed in Default mode: Jellyfin reads the changed .nfo and nothing
    else. A refresh that got lost is asked again a day later.
  - Rotten Tomatoes comes from Jellyfin's own OMDb fetcher, which only fills
    an empty CriticRating, so a film that had its metadata before OMDb was
    there never got one. A film with none gets one fill-only full refresh
    (existing fields and images stay as they are), once in RT_RETRY_DAYS.
    OMDb has no Rotten Tomatoes score for shows.

  - A title Tentacle didn't write (no .nfo of its own: a file Jellyfin
    found by itself) gets the score straight into Jellyfin through
    ItemUpdate. A later full refresh (the Rotten Tomatoes one below, at
    most once a month) may put TMDB's score back; the next pass sets it
    again within PASS_MINUTES.

Each pass does at most FETCH_PER_PASS IMDb lookups, APPLY_PER_PASS fixes
and RT_PER_PASS film refreshes, so Jellyfin and IMDb are never asked for
thousands at once. Newest titles (Jellyfin's DateCreated) go first in every
queue, so a title that just came in (VOD sync, Radarr/Sonarr, a file
dropped in a library) has its IMDb score one pass after Jellyfin added it,
ahead of any backlog. Runs from main.py's scheduler every PASS_MINUTES;
never in tests.
"""
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import requests
from sqlalchemy.exc import IntegrityError

from models.database import ImdbRating, Movie, Series, SessionLocal
from services.nfo import rating_value, set_nfo_rating

logger = logging.getLogger(__name__)

PASS_MINUTES = 5
FETCH_PER_PASS = 350
BATCH = 50
BATCH_PAUSE = 1.0
APPLY_PER_PASS = 100
RT_PER_PASS = 17
REFETCH_DAYS = 7
REAPPLY_DAYS = 1
RT_RETRY_DAYS = 30
DETAIL_TIMEOUT = 3
# Big pages: asked as a user, Jellyfin groups the whole library again for every
# page (27,000 titles: 4 s a page, 8 s on a busy server, however small), so
# 14 pages of 2,000 were one to two minutes of work in every five
PAGE = 20000
_KIND = {"Movie": "movie", "Series": "series"}
_IMDB_ID = re.compile(r"^tt\d{1,10}$")


# ── IMDb ────────────────────────────────────────────────────────────────────

# IMDb id → when IMDb last answered it with an error (a merged or removed
# id): not asked again for a day, so such ids can't hold up the others
_ERRORED = {}


def fetch_imdb(ids: list, timeout: float = 20) -> dict:
    """{imdb_id: score or None} for the ids IMDb answered for; an id missing
    from the answer (IMDb down, a refused batch) is not in the result.
    Raises requests.RequestException when the call fails."""
    from routers.lists import _imdb_gql
    ids = [i for i in ids if _IMDB_ID.match(i or "")]
    if not ids:
        return {}
    query = "{ " + " ".join(f'{i}: title(id: "{i}") {{ ratingsSummary {{ aggregateRating }} }}'
                            for i in ids) + " }"
    answer = _imdb_gql(query, timeout=timeout) or {}
    now = datetime.utcnow()
    data = answer.get("data") or {}
    # A title that errored comes back null with an `errors` entry naming it:
    # unknown, asked again next pass, never stored as "no score"
    errors = [e for e in answer.get("errors") or [] if isinstance(e, dict)]
    failed = {e["path"][0] for e in errors if isinstance(e.get("path"), list) and e["path"]}
    # An error naming no title (a throttled or partly failed batch): every
    # null title in it is unknown, not "no score"
    unnamed = any(not (isinstance(e.get("path"), list) and e["path"]) for e in errors)
    out = {}
    for i in ids:
        # Named in an error (the title or its score field failed), or a
        # score missing beside an error naming no title: unknown
        if i not in data or i in failed or (unnamed and not (data[i] or {}).get("ratingsSummary")):
            if i in failed:
                _ERRORED[i] = now   # asked again tomorrow, not every pass
            continue
        score = ((data.get(i) or {}).get("ratingsSummary") or {}).get("aggregateRating")
        try:
            out[i] = round(float(score), 1) if score else None
        except (TypeError, ValueError):
            out[i] = None
    return out


def refresh_scores(db, ids: list, now: datetime, limit: int = FETCH_PER_PASS,
                   fetch=fetch_imdb, pause: float = BATCH_PAUSE) -> int:
    """Ask IMDb for the ids never asked or asked more than REFETCH_DAYS ago,
    at most `limit`. How many scores were stored."""
    rows = {r.imdb_id: r for r in db.query(ImdbRating).all()}
    stale = now - timedelta(days=REFETCH_DAYS)
    due = [i for i in dict.fromkeys(ids)
           if (i not in rows or (rows[i].fetched_at or datetime.min) < stale)
           and _ERRORED.get(i, datetime.min) < now - timedelta(days=1)]
    due.sort(key=lambda i: (i in rows, rows[i].fetched_at if i in rows else datetime.min))
    stored = 0
    for n in range(0, min(len(due), limit), BATCH):
        batch = due[n:n + BATCH]
        if n and pause:
            time.sleep(pause)
        try:
            scores = fetch(batch)
        except (requests.RequestException, ValueError) as e:
            logger.warning(f"[Ratings] IMDb lookup failed: {e}")
            break
        if not scores:
            logger.warning(f"[Ratings] IMDb answered none of {len(batch)} titles")
        try:
            for i, score in scores.items():
                row = rows.get(i)
                if row is None:
                    row = rows[i] = ImdbRating(imdb_id=i)
                    db.add(row)
                row.rating, row.fetched_at = score, now
            db.commit()
            stored += len(scores)
        except IntegrityError:
            # A Discover modal stored one of these ids meanwhile: the next
            # pass asks this batch again
            db.rollback()
            rows = {r.imdb_id: r for r in db.query(ImdbRating).all()}
    return stored


# ── Jellyfin ────────────────────────────────────────────────────────────────

def list_items(jf, user_id: str = "") -> list:
    """Jellyfin's movies and series with a TMDB id: [(kind, tmdb_id, item)].
    Asked as the user when there is one, like the clients: right after a
    refresh Jellyfin's no-user list can still give a title's old score from
    another in-memory copy (seen live on 10.11.8) while every user-scoped
    call gives the new one. Few big pages, and no total: counting goes
    through the whole library once more."""
    out = []
    start = 0
    scope = {"userId": user_id} if user_id else {}
    while True:
        page = jf.get("/Items", IncludeItemTypes="Movie,Series", Recursive="true", **scope,
                      Fields="ProviderIds,DateCreated", EnableImages="false", EnableUserData="false",
                      EnableTotalRecordCount="false", Limit=PAGE, StartIndex=start) or {}
        items = page.get("Items") or []
        for it in items:
            kind = _KIND.get(it.get("Type"))
            tmdb = str((it.get("ProviderIds") or {}).get("Tmdb") or "")
            if kind and tmdb.isdigit():
                out.append((kind, int(tmdb), it))
        start += len(items)
        if len(items) < PAGE:
            return out


def imdb_id(item: dict) -> Optional[str]:
    i = str((item.get("ProviderIds") or {}).get("Imdb") or "").strip()
    return i if _IMDB_ID.match(i) else None


def _shown(item: dict) -> str:
    """Jellyfin's CommunityRating as the .nfo would say it."""
    return rating_value(item.get("CommunityRating"))


def _refresh(jf, item_id: str, full: bool = False) -> None:
    if full:
        # Fill-only: OMDb puts Rotten Tomatoes into the empty CriticRating;
        # every field and image that has a value keeps it
        jf.post(f"/Items/{item_id}/Refresh", None, MetadataRefreshMode="FullRefresh",
                ImageRefreshMode="Default", ReplaceAllMetadata="false", ReplaceAllImages="false")
    else:
        # Default for images too: a Series refresh also creates new episodes,
        # which would keep no images with image refresh off (#677)
        jf.post(f"/Items/{item_id}/Refresh", None, MetadataRefreshMode="Default",
                ImageRefreshMode="Default", ReplaceAllMetadata="false", ReplaceAllImages="false")


def _nfo_paths(db) -> dict:
    """{(kind, tmdb_id): [nfo paths]}: the title's .nfo, and the streamed
    copy's own one when a film or show is both downloaded and streamed."""
    out = {}
    for kind, model in (("movie", Movie), ("series", Series)):
        for tmdb_id, nfo, strm in db.query(model.tmdb_id, model.nfo_path, model.strm_path).all():
            paths = [nfo] if nfo else []
            if strm:
                s = Path(strm)
                other = str(s.with_suffix(".nfo") if s.suffix == ".strm" else s / "tvshow.nfo")
                if other not in paths:
                    paths.append(other)
            out[(kind, tmdb_id)] = paths
    return out


# (title, score) → when its .nfo was brought to that score, or first found
# right while Jellyfin showed another: after REAPPLY_DAYS the score goes in
# through ItemUpdate (locked metadata, a copy with no .nfo of ours). Kept
# here, not as the file's mtime: other writes (tags, sync) touch the file.
_WAITING = {}


def apply_score(jf, items: list, nfo_paths: list, expected: str, now: datetime,
                key=None) -> Optional[str]:
    """Bring one title's .nfo files and Jellyfin items to `expected`. The
    action, None when there was nothing to do yet."""
    nfos = [Path(p) for p in nfo_paths or [] if p and Path(p).is_file()]
    actions = [set_nfo_rating(n, expected) for n in nfos]
    nfos = [n for n, a in zip(nfos, actions) if a != "skipped"]
    if not nfos:
        return "no_nfo"
    if "written" not in actions:
        # Written before and Jellyfin still shows another score: wait a day
        # for the refresh, then the caller sets it through ItemUpdate
        since = _WAITING.setdefault((key, expected), now)
        return None if since > now - timedelta(days=REAPPLY_DAYS) else "no_nfo"
    _WAITING[(key, expected)] = now
    for it in items:
        _refresh(jf, it["Id"])
    return "written"


def update_item_score(svc, item: dict, expected: str) -> str:
    """A title with no .nfo Tentacle can change: CommunityRating set through
    ItemUpdate (services/jellyfin.set_item_community_rating; Jellyfin's
    fetchers only fill an empty one, so it stays)."""
    if svc is None:
        return "no_user"
    from services.jellyfin import JellyfinUnavailable
    try:
        ok = svc.set_item_community_rating(item["Id"], float(expected))
    except JellyfinUnavailable:
        ok = False
    return "updated" if ok else "failed"


# Jellyfin item id → when setting its score last failed (user can't see it,
# Jellyfin refused): not tried again for a day, so failures can't hold up
# the titles behind them
_FAILED = {}


def _newest(items: list) -> str:
    return max((it.get("DateCreated") or "") for it in items)


def run_pass(db, jf, now: Optional[datetime] = None, fetch=fetch_imdb, pause: float = BATCH_PAUSE,
             fetch_limit: int = FETCH_PER_PASS, apply_limit: int = APPLY_PER_PASS,
             rt_limit: int = RT_PER_PASS, svc=None) -> dict:
    """One pass over Jellyfin's films and shows. `svc` (a JellyfinService
    with the admin user) sets the score on titles with no .nfo Tentacle can
    change. Counts by action."""
    now = now or datetime.utcnow()
    nfos = _nfo_paths(db)
    titles = {}
    for kind, tmdb_id, it in list_items(jf, getattr(svc, "user_id", "") or ""):
        # A title Tentacle wrote is one title however many copies it has;
        # any other item stands alone
        key = (kind, tmdb_id) if (kind, tmdb_id) in nfos else (kind, tmdb_id, it.get("Id"))
        titles.setdefault(key, []).append(it)
    # Newest first: a title that just came in jumps every queue
    titles = dict(sorted(titles.items(), key=lambda kv: _newest(kv[1]), reverse=True))
    ids = [i for items in titles.values() for i in (imdb_id(it) for it in items) if i]
    counts = {"fetched": refresh_scores(db, ids, now, limit=fetch_limit, fetch=fetch, pause=pause)}
    rows = {r.imdb_id: r for r in db.query(ImdbRating).all()}

    applied = 0
    rt_due = []
    for key, items in titles.items():
        ids = [i for i in (imdb_id(it) for it in items) if i]
        row = next((rows[i] for i in ids if i in rows), None)
        if ids and row is None:
            if not all(i in _ERRORED for i in ids):
                continue                  # not asked yet: a later pass
            # IMDb answers only errors for it (a merged or removed id): no
            # score, so TMDB's isn't left there labelled IMDb; asked again
            # tomorrow
        expected = rating_value(row.rating if row else None)
        managed = len(key) == 2
        # One IMDb id on two managed titles: the link stays with the first
        linked = (row.media_type, row.tmdb_id) if row is not None else None
        if row is not None and linked != key[:2] and (not row.media_type or (managed and linked not in nfos)):
            row.media_type, row.tmdb_id = key[:2]
        if row is not None:               # Rotten Tomatoes as Jellyfin has it, for Tentacle's pages
            critic = [int(it["CriticRating"]) for it in items if it.get("CriticRating")]
            row.rt_score = max(critic) if critic else None
        if any(_shown(it) != expected for it in items):
            if all(_FAILED.get(it["Id"], datetime.min) > now - timedelta(days=1) for it in items):
                counts["failed_wait"] = counts.get("failed_wait", 0) + 1
                continue
            if applied >= apply_limit:
                counts["apply_due"] = counts.get("apply_due", 0) + 1
                continue
            try:
                action = apply_score(jf, items, nfos[key], expected, now, key) if managed else "no_nfo"
                # No .nfo of ours on disk: straight into Jellyfin. Titles
                # Tentacle doesn't manage too, and 0 when IMDb has no score:
                # every client labels CommunityRating IMDb, so a TMDB score
                # left there would be shown as IMDb's (Lucas, 30 Dec: IMDb and
                # Rotten Tomatoes only, everywhere; the clients hide 0)
                if action == "no_nfo":
                    acts = [update_item_score(svc, it, expected) for it in items if _shown(it) != expected]
                    action = next((a for a in ("failed", "no_user") if a in acts), "updated")
            except requests.RequestException as e:
                logger.debug(f"[Ratings] {key}: {e}")
                action = "failed"
            if action:
                counts[action] = counts.get(action, 0) + 1
                applied += 1        # failures too: a title that keeps failing can't flood a pass
                if action in ("failed", "no_user"):
                    _FAILED.update((it["Id"], now) for it in items)
            continue
        if key[0] == "movie" and row is not None and not row.rt_score:
            if (row.rt_tried_at or datetime.min) < now - timedelta(days=RT_RETRY_DAYS):
                rt_due.append((row, items))
    db.commit()

    for row, items in rt_due[:rt_limit]:
        try:
            for it in items:
                if not it.get("CriticRating"):
                    _refresh(jf, it["Id"], full=True)
        except requests.RequestException as e:
            logger.debug(f"[Ratings] RT {row.imdb_id}: {e}")
            continue
        row.rt_tried_at = now
        counts["rt_asked"] = counts.get("rt_asked", 0) + 1
        db.commit()
    counts["rt_due"] = max(0, len(rt_due) - rt_limit)
    return counts


def scores_for(db, media_type: str, tmdb_id) -> dict:
    """{"imdb_rating", "rt_score"} for Tentacle's own pages; a score Tentacle
    doesn't have is None (the page hides it)."""
    row = db.query(ImdbRating).filter(ImdbRating.media_type == media_type,
                                      ImdbRating.tmdb_id == tmdb_id).first() if tmdb_id else None
    rating = row.rating if row and row.rating and row.rating > 0 else None
    rt = row.rt_score if row and row.rt_score and media_type == "movie" else None
    return {"imdb_rating": rating, "rt_score": rt}


_DETAIL_TRIED = {}


def detail_scores(db, media_type: str, tmdb_id, imdb_id: Optional[str] = None,
                  fetch=None) -> dict:
    """scores_for(), and for a title Tentacle hasn't asked IMDb about this
    week (Discover: not in the library, so the pass never sees it) IMDb
    asked now and kept, so its modal shows the IMDb score too. IMDb down =
    the score kept before, never an error."""
    found = scores_for(db, media_type, tmdb_id)
    if not _IMDB_ID.match(imdb_id or ""):
        return found
    row = db.query(ImdbRating).filter(ImdbRating.imdb_id == imdb_id).first()
    now = datetime.utcnow()
    if row is not None and (row.fetched_at or datetime.min) > now - timedelta(days=REFETCH_DAYS):
        # asked this week (the row may be linked to another TMDB id: its
        # score is still this IMDb title's)
        return {**found, "imdb_rating": found["imdb_rating"] or (row.rating if row.rating and row.rating > 0 else None)}
    if row is None and found["imdb_rating"]:
        return found        # the pass keeps it fresh
    if _DETAIL_TRIED.get(imdb_id, datetime.min) > now - timedelta(minutes=10):
        return found        # IMDb failed for it a moment ago: no 20 s wait again
    try:
        # short: the plugin gives the whole modal 15 s
        score = (fetch or (lambda ids: fetch_imdb(ids, timeout=DETAIL_TIMEOUT)))([imdb_id])
    except Exception:
        _DETAIL_TRIED[imdb_id] = now
        return found
    if imdb_id not in score:
        return found
    try:
        if row is None:
            row = ImdbRating(imdb_id=imdb_id, media_type=media_type, tmdb_id=tmdb_id)
            db.add(row)
        row.rating, row.fetched_at = score[imdb_id], now
        db.commit()
    except Exception:       # stored at the same moment by another request
        db.rollback()
    return {**found, "imdb_rating": score[imdb_id] or None}


def scores_map(db, keys) -> dict:
    """{(media_type, tmdb_id): {"imdb_rating", "rt_score"}} for many titles
    at once (library and list pages); titles Tentacle has no score for are
    left out."""
    out = {}
    for kind in ("movie", "series"):
        ids = sorted({t for k, t in keys if k == kind and t})
        for i in range(0, len(ids), 500):
            for row in db.query(ImdbRating).filter(ImdbRating.media_type == kind,
                                                   ImdbRating.tmdb_id.in_(ids[i:i + 500])):
                rating = row.rating if row.rating and row.rating > 0 else None
                rt = row.rt_score if row.rt_score and kind == "movie" else None
                if rating or rt:
                    out[(kind, row.tmdb_id)] = {"imdb_rating": rating, "rt_score": rt}
    return out


def attach_scores(db, items: list) -> list:
    """Add imdb_rating and rt_score (None when unknown) to page items that
    carry media_type and tmdb_id."""
    found = scores_map(db, [(i.get("media_type") or "movie", i.get("tmdb_id")) for i in items])
    for i in items:
        got = found.get((i.get("media_type") or "movie", i.get("tmdb_id"))) or {}
        for k in ("imdb_rating", "rt_score"):
            # a score already on the item (a Radarr lookup's) stays
            if i.get(k) is None:
                i[k] = got.get(k)
    return items


def run_scheduled():
    from services.livetv_tuners import jellyfin_for
    db = SessionLocal()
    try:
        jf = jellyfin_for(db)
        if jf is None:
            return
        from models.database import get_setting
        from services.jellyfin import JellyfinService
        user = get_setting(db, "jellyfin_user_id", "")
        svc = JellyfinService(jf.url, jf.key, user) if user else None
        counts = run_pass(db, jf, svc=svc)
        if counts.get("failed") or counts.get("no_user"):
            logger.warning(f"[Ratings] IMDb/Rotten Tomatoes pass could not set every score: {counts}")
        elif counts.get("written") or counts.get("updated") or counts.get("rt_asked"):
            logger.info(f"[Ratings] IMDb/Rotten Tomatoes pass: {counts}")
    except Exception as e:
        logger.warning(f"[Ratings] IMDb/Rotten Tomatoes pass failed: {e}")
    finally:
        db.close()
