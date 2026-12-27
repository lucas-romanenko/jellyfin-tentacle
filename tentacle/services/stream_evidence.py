"""Possible wrong movies without anyone playing them (#309).

The nightly runtime check (wrong_match.check_runtime_mismatches) can only see
titles Jellyfin has probed, and Jellyfin probes a .strm on first play: on a
real install that was 0.1 % of the streamed films. Two facts that catch most
wrong matches already reach Tentacle and used to be dropped:

- the TMDB id XUI-style panels attach to each stream in get_vod_streams;
- the stream's real length in the get_vod_info answer the health sweep
  already asks for (info.duration_secs).

Both are kept here (StreamEvidence) from answers Tentacle gets anyway: zero
new provider requests. check_stream_evidence() then flags a streamed film only
when something contradicts it, says why on the Health card, and offers the
film the evidence points to first in Fix it. Nothing changes by itself.

Each check owns its flags: this one raises and clears only reason="evidence";
the runtime check takes a flag over (reason None) once a played length
confirms it, and leaves "evidence" flags alone otherwise.
"""
import logging
import re
import threading
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from models.database import MatchSuspect, Movie, StreamEvidence

logger = logging.getLogger(__name__)

REASON = "evidence"
TMDB_NIGHTLY_CAP = 3000     # details lookups a night (cached for 30 days by TMDBService)
TMDB_MANUAL_CAP = 100       # "Check now" answers within a request; the night does the rest
YEAR_APART = 2              # label year this far from the film's: contradicted
PROVIDER_YEAR_SLACK = 1     # the provider's film must be within this of the label's year
# A provider whose labels' years disagree with this many of its films is
# labelling with other years (release in its country, re-release): its years
# are no evidence, and flagging them would bury the real cases.
YEAR_NOISE_SHARE = 0.05
YEAR_NOISE_MIN = 20


# ── Keeping what the provider says ───────────────────────────────────────────

def _int(v) -> Optional[int]:
    try:
        if isinstance(v, bool):
            return None
        n = int(str(v).strip())
        return n if 0 < n < 2 ** 31 else None
    except (TypeError, ValueError):
        return None


def duration_seconds(info: dict) -> Optional[int]:
    """The length a get_vod_info "info" block gives: duration_secs, else
    "duration" as H:MM:SS. None when absent or nonsense (under 1 min, over 10 h)."""
    if not isinstance(info, dict):
        return None
    secs = _int(info.get("duration_secs"))
    if secs is None:
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2}):(\d{2})\s*", str(info.get("duration") or ""))
        if m:
            secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    return secs if secs and 60 <= secs <= 36000 else None


def _own_session(db: Session) -> Session:
    """A session of its own on the same database: evidence never shares the
    sync's batch commit, and a failure here never rolls the sync back."""
    return Session(bind=db.get_bind())


def record_listing(db: Session, provider_id: int, entries: list, complete: bool) -> dict:
    """Keep the label and the panel's TMDB id of every listed movie stream.
    entries: (stream_key, label, provider_tmdb_id). complete: the whole
    catalogue was read tonight, so rows of streams no longer listed go."""
    s = _own_session(db)
    try:
        rows = {r.stream_key: r for r in s.query(StreamEvidence).filter(
            StreamEvidence.provider_id == provider_id, StreamEvidence.media_type == "movie")}
        seen, added, changed = set(), 0, 0
        now = datetime.utcnow()
        for key, label, hint in entries:
            if not key or key in seen:
                continue
            seen.add(key)
            label = (label or "")[:300] or None
            r = rows.get(key)
            if r is None:
                s.add(StreamEvidence(provider_id=provider_id, media_type="movie", stream_key=key,
                                     label=label, provider_tmdb_id=hint, updated_at=now))
                added += 1
            elif r.label != label or (hint and r.provider_tmdb_id != hint):
                if r.label and r.label != label:
                    r.provider_seconds = r.played_seconds = None   # another stream now: its old length says nothing
                r.label, r.updated_at = label, now
                if hint:   # a listing without one keeps the id get_vod_info gave
                    r.provider_tmdb_id = hint
                changed += 1
        pruned = 0
        if complete:
            for key, r in rows.items():
                if key not in seen:
                    s.delete(r)
                    pruned += 1
        s.commit()
        with_id = sum(1 for _k, _l, h in entries if h)
        logger.info(f"[Evidence] provider {provider_id}: {len(seen)} movie stream(s) listed, "
                    f"{with_id} with a TMDB id from the provider; {added} new, {changed} changed, {pruned} gone")
        return {"listed": len(seen), "with_id": with_id, "added": added, "changed": changed, "pruned": pruned}
    except Exception as e:
        s.rollback()
        logger.warning(f"[Evidence] Could not keep provider {provider_id}'s listing: {type(e).__name__}: {e}")
        return {"error": str(e)}
    finally:
        s.close()


def record_vod_info(db: Session, provider_id: int, stream_key: str, info: dict) -> None:
    """Keep the length (and TMDB id) from a get_vod_info answer already in hand."""
    secs = duration_seconds(info)
    hint = _int((info or {}).get("tmdb_id")) if isinstance(info, dict) else None
    if not secs and not hint:
        return
    s = _own_session(db)
    try:
        r = s.query(StreamEvidence).filter(StreamEvidence.provider_id == provider_id,
                                           StreamEvidence.media_type == "movie",
                                           StreamEvidence.stream_key == str(stream_key)).first()
        if r is None:
            r = StreamEvidence(provider_id=provider_id, media_type="movie", stream_key=str(stream_key))
            s.add(r)
        if secs:
            r.provider_seconds = secs
        if hint and not r.provider_tmdb_id:
            r.provider_tmdb_id = hint
        r.updated_at = datetime.utcnow()
        s.commit()
    except Exception as e:
        s.rollback()
        logger.debug(f"[Evidence] Could not keep the length of stream {stream_key}: {type(e).__name__}")
    finally:
        s.close()


def record_played(db: Session, minutes_by_tmdb: dict) -> None:
    """The runtime check measured these films' streams (Jellyfin's probe):
    from now on their played length, not the provider's, speaks for the length."""
    if not minutes_by_tmdb:
        return
    from services.wrong_match import stream_key_from_strm
    try:
        rows = db.query(Movie.tmdb_id, Movie.provider_id, Movie.strm_path).filter(
            Movie.tmdb_id.in_(list(minutes_by_tmdb))).all()
        for tmdb_id, pid, strm in rows:
            key = stream_key_from_strm(strm) if strm and pid else None
            if not key:
                continue
            r = db.query(StreamEvidence).filter(StreamEvidence.provider_id == pid,
                                                StreamEvidence.media_type == "movie",
                                                StreamEvidence.stream_key == key).first()
            if r is not None:
                r.played_seconds = int(minutes_by_tmdb[tmdb_id] * 60)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[Evidence] Could not keep played lengths: {type(e).__name__}: {e}")


# ── What contradicts a match ─────────────────────────────────────────────────

def _norm(title: str) -> str:
    t = (title or "").lower().replace("&", "and")
    t = re.sub(r"^(the|a|an)\s+", "", t.strip())
    return re.sub(r"[^a-z0-9]", "", t)


def same_title(a: str, b: str) -> bool:
    from difflib import SequenceMatcher
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    return na == nb or SequenceMatcher(None, na, nb).ratio() >= 0.92


_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
_SEQUEL = re.compile(r"^(.*?\S)\s+(\d{1,2}|ii|iii|iv|v|vi)$", re.IGNORECASE)


def _sequel(title: str) -> tuple:
    """(base, number or None, has a subtitle): ("film", 2, True) for
    "Film 2: Subtitle", ("film", 2, False) for "Film II", ("film", None,
    False) for "Film"."""
    parts = re.split(r"\s*[:–—]\s*|\s+-\s+", (title or "").strip(), maxsplit=1)
    head, subtitle = parts[0].strip(), len(parts) > 1 and bool(parts[1].strip())
    m = _SEQUEL.match(head)
    if m and _norm(m.group(1)):
        n = m.group(2).lower()
        return _norm(m.group(1)), _ROMAN.get(n) or int(n), subtitle
    return _norm(head), None, subtitle


def sequel_conflict(label_title: str, film_title: str) -> bool:
    """The label and the film are different parts of the same series. Both
    numbered and different ("Film 2" / "Film 3"), or one numbered and the
    other the bare title ("Film 2" / "Film"). A sequel known by its subtitle
    ("Avatar 2" / "Avatar: The Way of Water") is no conflict."""
    (lb, ln, ls), (fb, fn, fs) = _sequel(label_title), _sequel(film_title)
    if not lb or lb != fb or ln == fn:
        return False
    if ln and fn:
        return True
    unnumbered_has_subtitle = fs if fn is None else ls
    return not unnumbered_has_subtitle


def stated_year(label: str, film_title: str) -> Optional[int]:
    """The release year the label states: in brackets ("Film (2019)") or
    after a separator ("Film - 2019"), never digits that are part of the
    title ("Wonder Woman 1984", "Death Race 2000")."""
    m = re.search(r"[(\[]\s*((?:19|20)\d{2})\s*[)\]]|(?:\s[-–|]\s*)((?:19|20)\d{2})\s*$", label or "")
    if not m:
        return None
    y = m.group(1) or m.group(2)
    return None if y in (film_title or "") else int(y)


def _year(v) -> Optional[int]:
    m = re.match(r"\s*(\d{4})", str(v or ""))
    return int(m.group(1)) if m else None


def provider_minutes(ev: StreamEvidence, copied_runtime: Optional[int] = None) -> Optional[int]:
    """The stream's length in minutes, as a measurement. A whole number of
    minutes equal to a TMDB runtime is the panel's metadata, not a measurement."""
    secs = ev.provider_seconds
    if not secs:
        return None
    mins = round(secs / 60)
    if secs % 60 == 0 and copied_runtime and mins == copied_runtime:
        return None
    return mins


# ── The nightly check ────────────────────────────────────────────────────────

def _cached(tmdb, tmdb_id: int) -> bool:
    """TMDBService already holds this film's details: no request, no cap."""
    try:
        return bool(tmdb is not None and tmdb._cache_lookup(f"movie_details:{tmdb_id}")[0])
    except Exception:
        return False


def _strm_keys(movies: list) -> dict:
    from services.wrong_match import stream_key_from_strm
    out = {}
    for m in movies:
        key = stream_key_from_strm(m.strm_path) if m.strm_path else None
        if key:
            out[m.tmdb_id] = key
    return out


_run_lock = threading.Lock()   # one check at a time: the nightly and "Check now" never add the same flag


def check_stream_evidence(db: Session, tmdb=None, cap: int = TMDB_NIGHTLY_CAP, wait: bool = True) -> dict:
    """Flag streamed films the provider's own data contradicts. Returns counts;
    {"busy": True} when another run holds the check and wait is False."""
    if not _run_lock.acquire(blocking=wait):
        return {"busy": True, "flagged": 0}
    try:
        return _check(db, tmdb, cap)
    finally:
        _run_lock.release()


def _check(db: Session, tmdb, cap: int) -> dict:
    from services.wrong_match import _tmdb, _tmdb_call, is_mismatch, WrongMatchError
    from services.cleaner import clean_title

    movies = db.query(Movie).filter(Movie.source.like("provider_%"), Movie.provider_id.isnot(None),
                                    Movie.tmdb_id > 0).all()
    by_id = {m.tmdb_id: m for m in movies}
    evidence = {(e.provider_id, e.stream_key): e for e in
                db.query(StreamEvidence).filter(StreamEvidence.media_type == "movie")}
    existing = {s.tmdb_id: s for s in db.query(MatchSuspect).filter(MatchSuspect.media_type == "movie")}
    stats = {"compared": 0, "with_id": 0, "with_length": 0, "whole_minutes": 0,
             "by_provider_id": 0, "by_length": 0, "by_sequel": 0, "by_year": 0,
             "flagged": 0, "cleared": 0, "tmdb_lookups": 0, "years_ignored_for": []}
    if not evidence:
        return stats

    tmdb_ok = True
    if tmdb is None:
        try:
            tmdb = _tmdb(db)
        except WrongMatchError:
            tmdb, tmdb_ok = None, False

    found = {}          # tmdb_id -> (reasons, suggested, expected, actual)
    undecided = set()   # provider id not checked tonight (TMDB down, cap): keep its flag
    compared = set()    # films with evidence read tonight; the others' flags stay (a mount hiccup)
    year_only = {}      # provider_id -> [tmdb_id]
    labelled = {}       # provider_id -> films with a label year

    from services.wrong_match import override_keys
    fixed = {}   # provider_id -> stream keys an admin fixed: the label is known to be wrong there
    for tmdb_id, key in _strm_keys(movies).items():
        m = by_id[tmdb_id]
        if m.provider_id not in fixed:
            fixed[m.provider_id] = set(override_keys(db, m.provider_id))
        if key in fixed[m.provider_id]:
            continue
        ev = evidence.get((m.provider_id, key))
        if ev is None:
            continue
        stats["compared"] += 1
        compared.add(tmdb_id)
        label_title, label_year = clean_title(ev.label) if ev.label else (None, None)
        label_year = _year(label_year)
        stated = stated_year(ev.label, m.title) if label_year else None
        reasons, kinds, suggested, copied = [], [], None, None

        if ev.provider_tmdb_id:
            stats["with_id"] += 1
        if ev.provider_tmdb_id and ev.provider_tmdb_id != tmdb_id and label_title and label_year:
            cached = _cached(tmdb, ev.provider_tmdb_id)
            if tmdb is None or (not cached and (not tmdb_ok or stats["tmdb_lookups"] >= cap)):
                undecided.add(tmdb_id)
            else:
                stats["tmdb_lookups"] += 0 if cached else 1
                details, failed = _tmdb_call(tmdb, tmdb.get_movie_details, ev.provider_tmdb_id)
                if failed:
                    tmdb_ok = False     # 429/5xx: stop for tonight, never read as "no such film"
                    undecided.add(tmdb_id)
                elif details:
                    copied = details.get("runtime")   # a whole-minute length equal to it is its metadata
                    py = _year(details.get("year"))
                    if (same_title(label_title, details.get("title") or "") and py
                            and abs(py - label_year) <= PROVIDER_YEAR_SLACK):
                        suggested = ev.provider_tmdb_id
                        reasons.append(f"Your provider says this stream is “{details.get('title')}” ({py})")
                        kinds.append("provider_id")

        actual = None
        if ev.provider_seconds and not ev.played_seconds:
            # Once Jellyfin has measured it, the runtime check owns the length
            stats["with_length"] += 1
            if ev.provider_seconds % 60 == 0:
                stats["whole_minutes"] += 1
            actual = provider_minutes(ev, copied)
            if actual and m.runtime and is_mismatch(m.runtime, actual):
                reasons.append(f"Plays {actual} min — this film is {m.runtime} min")
                kinds.append("length")

        if label_title and sequel_conflict(label_title, m.title):
            reasons.append(f"Your provider calls it “{label_title}”")
            kinds.append("sequel")

        fy = _year(m.year)
        if stated and fy:
            labelled.setdefault(m.provider_id, 0)
            labelled[m.provider_id] += 1
            if abs(stated - fy) >= YEAR_APART:
                if not kinds:
                    year_only.setdefault(m.provider_id, []).append(tmdb_id)
                reasons.append(f"Your provider's label says {stated}, this film is {fy}")
                kinds.append("year")

        if reasons:
            found[tmdb_id] = (reasons, kinds, suggested, actual)

    # A provider labelling with other years everywhere: its years are no evidence.
    for pid, ids in year_only.items():
        n = labelled.get(pid, 0)
        if len(ids) >= YEAR_NOISE_MIN and n and len(ids) / n > YEAR_NOISE_SHARE:
            stats["years_ignored_for"].append(pid)
            logger.info(f"[Evidence] provider {pid}: {len(ids)} of {n} labels give another year than the "
                        f"film; its years are not used as evidence")
            for tmdb_id in ids:
                found.pop(tmdb_id, None)
                undecided.add(tmdb_id)   # an existing flag stays: no clear-and-tell-again near the threshold

    for tmdb_id, (reasons, kinds, suggested, actual) in found.items():
        for k in kinds:
            stats[f"by_{k}"] += 1
        m = by_id[tmdb_id]
        detail = " · ".join(reasons)[:500]
        s = existing.get(tmdb_id)
        if s is None:
            db.add(MatchSuspect(tmdb_id=tmdb_id, media_type="movie", title=m.title, reason=REASON,
                                detail=detail, suggested_tmdb_id=suggested, expected_minutes=m.runtime,
                                actual_minutes=actual if "length" in kinds else None,
                                jellyfin_item_id=m.jellyfin_item_id))
            stats["flagged"] += 1
            logger.warning(f"[Evidence] '{m.title}' may be the wrong film: {detail}")
        elif s.reason == REASON:
            if tmdb_id in undecided and s.suggested_tmdb_id and not suggested:
                # Not looked up tonight: the provider's id still says what it said
                kept = [p for p in (s.detail or "").split(" · ") if p.startswith("Your provider says this stream is")]
                detail, suggested = " · ".join(kept + reasons)[:500], s.suggested_tmdb_id
            s.detail, s.suggested_tmdb_id = detail, suggested
            s.expected_minutes = m.runtime
            s.actual_minutes = actual if "length" in kinds else None
        # Another check's flag (played length, re-listing) stands as it is.

    for tmdb_id, s in existing.items():
        if s.reason != REASON:
            continue
        gone = tmdb_id not in by_id
        if gone or (tmdb_id in compared and tmdb_id not in found and tmdb_id not in undecided
                    and not s.dismissed):
            db.delete(s)
            stats["cleared"] += 1
    db.commit()
    logger.info(
        f"[Evidence] {stats['compared']} streamed film(s) compared: {stats['with_id']} with the provider's "
        f"TMDB id, {stats['with_length']} with a length ({stats['whole_minutes']} whole minutes); contradicted "
        f"by provider id {stats['by_provider_id']}, length {stats['by_length']}, sequel number "
        f"{stats['by_sequel']}, year {stats['by_year']}; {stats['flagged']} newly flagged, "
        f"{stats['cleared']} cleared; {stats['tmdb_lookups']} TMDB lookup(s)"
        + ("" if tmdb_ok else " (TMDB unavailable: the rest waits for tomorrow)"))
    return stats
