"""Skip intro and Skip credits: where they are, for streams and downloads.

Why: nothing found them on this server (no intro plugin, Jellyfin's
MediaSegments table empty), so no app ever offered Skip intro, and the
prompt late in the credits was Jellyfin's next-episode timer.

When someone starts an episode, it, the one before it and the next
episodes of its season (SEASON_AHEAD) are queued. For each, one title at a
time (`_worker`):
- ffprobe reads its chapters (the file's head): chapters named like an
  intro or the credits are used as they are.
- Its first minutes (HEAD_S) and last minutes (TAIL_S) are made into audio
  fingerprints, and the last minutes' keyframes into how dark each picture
  is. A provider title is read through the relay on the "background" slot
  (routers/vod.py BACKGROUND_HEADER): only those minutes (ffmpeg stops
  after the head, and seeks to the tail with a Range request), the lowest
  rank, a viewer takes the slot first. A downloaded file is read from disk.
  Fingerprints are kept in /data/cache/fingerprints, so each episode is read
  once and compared with every other.
- After each read, the whole season is worked out again, in a thread (a
  season of 50 random-sounding episodes took half a minute on the event
  loop, #998) (services/segment_detect.py): each episode is compared with
  its NEAREST episodes; its intro is the stretch of its opening the most of
  them share (a "Previously on" recap is shared with one episode only, the
  theme with all), the longest among equals; its credits likewise from its
  end, else where the end turns dark. Times are per copy (each Jellyfin item).
- A provider that refuses (503: every connection busy) doesn't cost the
  title an attempt; the worker waits RETRY_WAIT_S before the next title.
  A title that failed is read again when someone plays it after
  FAILED_RETRY_AFTER.
- What's kept for a title Jellyfin no longer knows (an id changed by a
  merged season folder or a parked stream, a title deleted or added again)
  goes: its rows and fingerprints, when its job finds out and in a weekly
  sweep (`prune`, #1016).
- The plugin publishes them as Jellyfin media segments
  (`/Tentacle/Segments/Refresh` → its IMediaSegmentProvider reads
  `/api/segments/{item}`), so Jellyfin Web, the phone apps and the TV app
  show Skip intro / Skip credits, and next-episode comes at the credits.
"""
import asyncio
import json
import logging
import os
import re
import math
import struct
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from models.database import MediaSegment, SegmentJob, SessionLocal, get_setting
from services import segment_detect as D
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)

HEAD_FRACTION, HEAD_MAX_S, HEAD_MIN_S = 0.25, 360, 90
TAIL_FRACTION, TAIL_MAX_S = 0.25, 360
SEASON_AHEAD = 6
WATCHING, SEASON = 1, 2
MAX_ATTEMPTS = 3
NEAREST = 6                      # episodes each one is compared with
AGREE_S = 3.0                    # two stretches whose edges are this close are the same one
# An intro longer than this share of the episode, or one running into its
# credits, is episodes that sound alike throughout (shorts under ~2 min,
# whose fingerprinted opening is nearly all of them; a silent track): no
# intro to tell, or Skip intro skips the episode (#1014).
INTRO_SHARE_MAX = 0.5
RETRY_WAIT_S = 120               # after a title that wasn't read, before the next one
FAILED_RETRY_AFTER = timedelta(days=1)
_BUSY = re.compile(r"\b503\b|Service Unavailable", re.I)
READ_TIMEOUT_SECONDS = 3600
PRUNE_BATCH = 100                # ids per Jellyfin question in the weekly sweep
PRUNE_ALL_GUARD = 20             # Jellyfin knowing none of at least this many ids: another Jellyfin, prune nothing
MAX_TRACKS = 3                   # audio tracks fingerprinted when no language tag says which one (#1006)
# Video black is luma 16; 20 leaves room for compression noise. 32 counted a
# night scene (luma ~24) as black: it became the end credits (#1006).
BLACK_LUMA = 20

_wake: Optional[asyncio.Event] = None
_worker_task: Optional[asyncio.Task] = None


def _dir() -> Path:
    return Path(os.getenv("DATA_DIR", "/data")) / "cache" / "fingerprints"


def _save_points(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(raw[:len(raw) - len(raw) % 4])
    os.replace(tmp, path)


def _points(path: Path) -> list:
    try:
        b = path.read_bytes()
    except OSError:
        return []
    return list(struct.unpack(f"<{len(b) // 4}I", b[:len(b) - len(b) % 4]))


def queue(db, item_id: str, priority: int, season_id: Optional[str] = None, name: str = "") -> SegmentJob:
    item_id = item_id.replace("-", "").lower()
    job = db.query(SegmentJob).filter(SegmentJob.jellyfin_item_id == item_id).first()
    if job is None:
        job = SegmentJob(jellyfin_item_id=item_id, season_id=(season_id or "").replace("-", "").lower() or None,
                         name=name or None, priority=priority, state="queued")
        db.add(job)
    elif job.state == "failed" and (job.finished_at is None
                                    or datetime.utcnow() - job.finished_at >= FAILED_RETRY_AFTER):
        job.state, job.attempts, job.priority = "queued", 0, priority
    else:
        job.priority = min(job.priority, priority)
    db.commit()
    if _wake is not None:
        _wake.set()
    return job


def on_play(db, item: dict, season_items: list) -> int:
    """Someone started `item` (an episode: its season's other episodes in
    `season_items`, in order): it, the one before (a partner to compare
    with) and the next SEASON_AHEAD."""
    from services.subtitles import _episode_name
    if item.get("Type") != "Episode" or not item.get("SeasonId"):
        return 0
    queue(db, item["Id"], WATCHING, item["SeasonId"], _episode_name(item))
    ids = [e["Id"] for e in season_items]
    at = ids.index(item["Id"]) if item["Id"] in ids else 0
    n = 1
    for e in season_items[max(0, at - 1):at] + season_items[at + 1:at + 1 + SEASON_AHEAD]:
        queue(db, e["Id"], SEASON, item["SeasonId"], _episode_name(e))
        n += 1
    return n


_BLACK = re.compile(r"pblack:(\d+).*?\bt:([\d.]+)")


def audio_tracks(streams: list, languages: list) -> list:
    """The audio tracks to fingerprint, the same kind in every episode: the
    first in the household's languages. When no tag says which ("und" tracks
    of a season that mixes releases, some with the dub first), every track
    (up to MAX_TRACKS), the default one first: episodes are then compared on
    whichever pair of tracks shares the most (#1006)."""
    from services import watch_prefs
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio:
        return ["0:a:0"]
    for lang in languages:
        for s in audio:
            if watch_prefs.normalize((s.get("tags") or {}).get("language")) == lang:
                return [f"0:{s['index']}"]
    default = next((s for s in audio if (s.get("disposition") or {}).get("default")), audio[0])
    return [f"0:{s['index']}" for s in [default] + [s for s in audio if s is not default]][:MAX_TRACKS]


def audio_track(streams: list, languages: list) -> str:
    """The first track audio_tracks reads (the one in the household's language, else the default)."""
    return audio_tracks(streams, languages)[0]


def _track_file(item_id: str, end: str, n: int) -> Path:
    """Track n's fingerprint of one end; track 0 keeps the name it always had."""
    return _dir() / (f"{item_id}.{end}" if n == 0 else f"{item_id}.{end}.{n}")


def _track_points(item_id: str, end: str) -> list:
    """Every fingerprinted track's points of one end ([] for a track that's missing)."""
    out = [_points(_track_file(item_id, end, 0))]
    n = 1
    while _track_file(item_id, end, n).exists():
        out.append(_points(_track_file(item_id, end, n)))
        n += 1
    return out


async def read_ends(source: str, background: bool, duration: float, item_id: str, audio="0:a:0",
                    video: bool = True) -> tuple:
    """Fingerprint the first and last minutes (and how dark the last
    minutes' keyframes are). (head points, tail points, tail start s, [(t, dark %)]).
    `audio` one track ("0:1": head and tail are bytes) or a list of tracks,
    all read in the same pass (head and tail are lists of bytes, one per track)."""
    tracks = [audio] if isinstance(audio, str) else list(audio)
    from services.subtitles import _input_args
    head_s = max(HEAD_MIN_S, min(HEAD_MAX_S, duration * HEAD_FRACTION))
    tail_s = min(TAIL_MAX_S, duration * TAIL_FRACTION)
    tail_start = float(max(0, int(duration - tail_s)))      # whole seconds: kept as an integer (tail_start_s)
    work = _dir() / f"{item_id}.work"
    work.mkdir(parents=True, exist_ok=True)
    heads = [work / f"head.{n}.raw" for n in range(len(tracks))]
    tails = [work / f"tail.{n}.raw" for n in range(len(tracks))]
    try:
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-t", f"{head_s:.1f}"]
        cmd += _input_args(source, background)
        for track, head in zip(tracks, heads):
            cmd += ["-map", track, "-ac", "2", "-f", "chromaprint", "-fp_format", "raw", str(head)]
        await _ffmpeg(cmd, background)
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", "-y", "-ss", f"{tail_start:.1f}"]
        # -skip_frame is a video decoder option: on a file without video ffmpeg exits 234
        cmd += ["-skip_frame", "nokey"] if video else []
        cmd += _input_args(source, background)
        for track, tail in zip(tracks, tails):
            cmd += ["-map", track, "-ac", "2", "-f", "chromaprint", "-fp_format", "raw", str(tail)]
        if video:
            cmd += ["-map", "0:v:0", "-vf", f"blackframe=amount=0:threshold={BLACK_LUMA}", "-f", "null", "-"]
        log = await _ffmpeg(cmd, background)
        frames = [(tail_start + float(m.group(2)), int(m.group(1))) for m in _BLACK.finditer(log)]
        # ffmpeg's t: counts from where it started reading only when the seek is exact; keep it inside the window
        frames = [(min(t, duration), share) for t, share in frames]
        head_b, tail_b = [h.read_bytes() for h in heads], [t.read_bytes() for t in tails]
        if isinstance(audio, str):
            return head_b[0], tail_b[0], tail_start, frames
        return head_b, tail_b, tail_start, frames
    finally:
        for f in work.glob("*"):
            f.unlink(missing_ok=True)
        try:
            work.rmdir()
        except OSError:
            pass


async def _ffmpeg(cmd: list, background: bool = False) -> str:
    from services.subtitles import read_timeout
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), read_timeout(READ_TIMEOUT_SECONDS, background))
    except BaseException:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    text = (err or b"").decode(errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg exited {proc.returncode}: {text.strip()[-200:]}")
    return text


async def probe(source: str, background: bool) -> tuple:
    """(duration s, chapters [(start, end, title)], streams)."""
    from services import subtitles as S
    from services.subtitles import _input_args, _run
    code, out, err = await _run(["ffprobe", "-v", "error", "-show_format", "-show_chapters", "-show_streams", "-of", "json"]
                                + _input_args(source, background), S.read_timeout(600, background))
    if code != 0:
        raise RuntimeError(f"ffprobe failed: {(err or b'').decode(errors='replace').strip()[-200:]}")
    data = json.loads(out or b"{}")
    duration = float((data.get("format") or {}).get("duration") or 0)
    chapters = [(float(c.get("start_time") or 0), float(c.get("end_time") or 0), (c.get("tags") or {}).get("title") or "")
                for c in data.get("chapters") or []]
    return duration, chapters, data.get("streams") or []


def _save(db, item_id: str, kind: str, span: Optional[tuple], source: str) -> bool:
    """Keep one segment; True when it changed."""
    row = db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id == item_id, MediaSegment.kind == kind).first()
    if span is None:
        return False
    start_ms, end_ms = int(span[0] * 1000), int(span[1] * 1000)
    if row is not None and row.source == "chapters" and source != "chapters":
        return False                       # the file's own marks win
    if row is not None and abs(row.start_ms - start_ms) < 500 and abs(row.end_ms - end_ms) < 500 and row.source == source:
        return False
    if row is None:
        row = MediaSegment(jellyfin_item_id=item_id, kind=kind)
        db.add(row)
    row.start_ms, row.end_ms, row.source, row.created_at = start_ms, end_ms, source, datetime.utcnow()
    db.commit()
    return True


def _drop(db, item_id: str, kind: str, source: str) -> bool:
    """Take back a segment found by `source` (never the file's own chapter marks); True when one went."""
    n = db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id == item_id, MediaSegment.kind == kind,
                                      MediaSegment.source == source).delete()
    db.commit()
    return n > 0


def _vote(found: list) -> Optional[tuple]:
    """The stretch the most other episodes share: found [(other episode, (start, end))];
    among stretches as many share, the longest."""
    best = None
    for _, span in found:
        votes = len({o for o, (s, e) in found if abs(s - span[0]) <= AGREE_S and abs(e - span[1]) <= AGREE_S})
        key = (votes, span[1] - span[0])
        if best is None or key > best[0]:
            best = (key, span)
    return best[1] if best else None


def _best_pair(mine: list, theirs: list, between) -> list:
    """What two episodes share, on the pair of their tracks that shares the
    longest stretch (one track each: the same as comparing those two)."""
    best, best_len = [], 0.0
    for a in mine:
        for b in theirs:
            spans = between(a, b) if a and b else []
            longest = max((e - s for s, e in spans), default=0.0)
            if longest > best_len:
                best, best_len = spans, longest
    return best


def work_out_season(db, season_id: str) -> list:
    """Every read episode of a season compared with its NEAREST others; the items whose times changed.
    Seconds of work on a long season: run it in a thread (work_out_season_alone)."""
    jobs = [j for j in db.query(SegmentJob).filter(SegmentJob.season_id == season_id, SegmentJob.state == "done").all()
            if (_dir() / f"{j.jellyfin_item_id}.head").exists()]
    heads = {j.jellyfin_item_id: _track_points(j.jellyfin_item_id, "head") for j in jobs}
    tails = {j.jellyfin_item_id: _track_points(j.jellyfin_item_id, "tail") for j in jobs}
    changed = []
    for j in jobs:
        me = j.jellyfin_item_id
        # Nearest episodes (queued in order: ids by job id)
        others = sorted((o for o in jobs if o.jellyfin_item_id != me), key=lambda o: (abs(o.id - j.id), o.id))[:NEAREST]
        intros, credits = [], []
        for o in others:
            other = o.jellyfin_item_id
            intros += [(other, span) for span in _best_pair(heads[me], heads[other], D.intros_between)]
            credits += [(other, span) for span in _best_pair(
                tails[me], tails[other], lambda a, b: D.all_credits_between(a, float(j.tail_start_s or 0), b))]
        intro, cred = _vote(intros), _vote(credits)
        duration = float(j.duration_s or 0)
        ch = False
        if intro and ((cred and intro[1] > cred[0]) or (duration and intro[1] - intro[0] > duration * INTRO_SHARE_MAX)):
            intro = None
            ch |= _drop(db, me, "intro", "audio")      # one saved before this check (#1014)
        if intro:
            ch |= _save(db, me, "intro", intro, "audio")
        if cred:
            ch |= _save(db, me, "credits", D.credits_end(cred, float(j.duration_s or cred[1])), "audio")
        if ch:
            changed.append(me)
    return changed


def work_out_season_alone(season_id: str) -> list:
    """work_out_season with a session of its own (for asyncio.to_thread)."""
    db = SessionLocal()
    try:
        return work_out_season(db, season_id)
    finally:
        db.close()


class _Gone(Exception):
    """Jellyfin doesn't know the title any more."""


def forget(db, item_ids) -> int:
    """Everything kept for these Jellyfin items: their segments, read jobs and
    fingerprint files (#1016). Returns how many items had something."""
    ids = sorted(set(item_ids))
    had = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        had |= {r[0] for r in db.query(MediaSegment.jellyfin_item_id).filter(MediaSegment.jellyfin_item_id.in_(chunk))}
        had |= {r[0] for r in db.query(SegmentJob.jellyfin_item_id).filter(SegmentJob.jellyfin_item_id.in_(chunk))}
        db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id.in_(chunk)).delete(synchronize_session=False)
        db.query(SegmentJob).filter(SegmentJob.jellyfin_item_id.in_(chunk)).delete(synchronize_session=False)
    db.commit()
    for item_id in ids:
        if not re.fullmatch(r"[0-9a-fA-F-]+", item_id):
            continue                               # never a pattern of anyone else's files
        for f in _dir().glob(f"{item_id}.*"):
            f.unlink(missing_ok=True)
            had.add(item_id)
    return len(had)


def _known_ids(db, ids: list) -> set:
    """Which of these ids Jellyfin has; raises when it doesn't answer."""
    import requests
    from services.subtitles import _jellyfin
    url, key = _jellyfin(db)
    out = set()
    for i in range(0, len(ids), PRUNE_BATCH):
        r = requests.get(f"{url}/Items", params={"Ids": ",".join(ids[i:i + PRUNE_BATCH]), "EnableImages": "false",
                                                 "EnableUserData": "false"},
                         headers=jf_headers(key), timeout=30)
        r.raise_for_status()
        out |= {(it.get("Id") or "").replace("-", "") for it in r.json().get("Items") or []}
    return out


def prune(db) -> int:
    """The weekly sweep: forget every item Jellyfin doesn't know. Jellyfin not
    set up or not answering, or knowing none of many (pointed at another
    Jellyfin): nothing goes. Returns how many items were forgotten."""
    from services.subtitles import _jellyfin
    if not all(_jellyfin(db)):
        return 0
    ids = {r[0] for r in db.query(SegmentJob.jellyfin_item_id)} | {r[0] for r in db.query(MediaSegment.jellyfin_item_id)}
    if _dir().is_dir():
        ids |= {f.name.split(".")[0] for f in _dir().iterdir() if f.is_file()}
    ids = sorted(i for i in ids if i and re.fullmatch(r"[0-9a-fA-F]{32}", i))
    if not ids:
        return 0
    try:
        known = _known_ids(db, ids)
    except Exception as e:
        logger.info(f"[Skip] sweep skipped: Jellyfin didn't answer ({type(e).__name__})")
        return 0
    gone = [i for i in ids if i.replace("-", "") not in known]
    if not known and len(ids) >= PRUNE_ALL_GUARD:
        logger.warning(f"[Skip] sweep skipped: Jellyfin knows none of {len(ids)} items (another Jellyfin?)")
        return 0
    n = forget(db, gone) if gone else 0
    if n:
        logger.info(f"[Skip] forgot {n} item(s) Jellyfin no longer has")
    return n


def prune_job() -> None:
    """The scheduler's entry (its own session)."""
    db = SessionLocal()
    try:
        prune(db)
    except Exception as e:
        logger.warning(f"[Skip] sweep failed: {e}")
    finally:
        db.close()


async def run_job(job_id: int) -> list:
    """Read one title's ends; returns the items whose segments changed."""
    from services import subtitles as S
    db = SessionLocal()
    changed = []
    try:
        job = db.get(SegmentJob, job_id)
        job.state, job.attempts = "running", (job.attempts or 0) + 1
        db.commit()
        me = job.jellyfin_item_id
        try:
            items = await asyncio.to_thread(S.jellyfin_items, db, [me])
            if not items:
                if not all(S._jellyfin(db)):
                    raise RuntimeError("Jellyfin isn't set up")
                raise _Gone()
            item = items[0]
            media = S.local_path(item.get("Path") or "")
            if media is None:
                raise RuntimeError(f"its file isn't where Tentacle can see it ({item.get('Path')})")
            src = ((item.get("MediaSources") or [{}])[0].get("Path") or "")
            title = S.relay_title(src, db) if media.suffix.lower() == ".strm" else None
            if media.suffix.lower() == ".strm" and title is None:
                raise RuntimeError("a .strm that doesn't play through Tentacle")
            source = f"{S.RELAY_BASE}/api/vod/{title}" if title else str(media)
            duration, chapters, streams = await probe(source, title is not None)
            if duration <= 0:
                raise RuntimeError("its length is unknown")
            job.duration_s = math.ceil(duration)       # never before the real end (credits_end)
            marks = D.from_chapters(chapters, duration)
            for kind, span in marks.items():
                if _save(db, me, kind, D.credits_end(span, duration) if kind == "credits" else span, "chapters"):
                    changed.append(me)
            if not ({"intro", "credits"} <= set(marks)):
                from services import watch_prefs
                audio = audio_tracks(streams, watch_prefs.household_languages(db))
                video = any(s.get("codec_type") == "video" for s in streams)
                heads, tails, tail_start, frames = await read_ends(source, title is not None, duration, me, audio,
                                                                   video=video)
                for end, points in (("head", heads), ("tail", tails)):
                    for n, raw in enumerate(points):
                        _save_points(_track_file(me, end, n), raw)
                    n = len(points)
                    while _track_file(me, end, n).exists():         # a track an earlier read had and this one hasn't
                        _track_file(me, end, n).unlink(missing_ok=True)
                        n += 1
                job.tail_start_s = int(tail_start)
                black = D.credits_from_black(frames, duration)
                if black and "credits" not in marks:
                    existing = db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id == me,
                                                             MediaSegment.kind == "credits").first()
                    if existing is None and _save(db, me, "credits", black, "black"):
                        changed.append(me)
            job.state, job.error, job.finished_at = "done", None, datetime.utcnow()
            db.commit()
            if job.season_id:
                changed += await asyncio.to_thread(work_out_season_alone, job.season_id)
            found = {r.kind: (r.start_ms / 1000, r.end_ms / 1000, r.source)
                     for r in db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id == me).all()}
            logger.info(f"[Skip] {job.name or me}: " + (", ".join(f"{k} {a:.0f}-{b:.0f} s ({s})" for k, (a, b, s) in found.items())
                                                       or "nothing found yet (needs another episode to compare)"))
        except _Gone:
            db.rollback()
            label = job.name or me
            n = forget(db, [me])
            logger.info(f"[Skip] {label}: Jellyfin doesn't know this title any more; "
                        f"{'its times and fingerprints are removed' if n else 'nothing kept for it'}")
        except Exception as e:
            job.error = (str(e) or type(e).__name__)[:300]
            if _BUSY.search(job.error):
                job.attempts = max(0, (job.attempts or 1) - 1)     # the provider was busy: not this title's fault
            job.state = "failed" if (job.attempts or 0) >= MAX_ATTEMPTS else "queued"
            job.finished_at = datetime.utcnow()
            db.commit()
            logger.warning(f"[Skip] {job.name or me}: not read ({job.error})")
        return sorted(set(changed))
    finally:
        db.close()


def tell_jellyfin(db, item_ids: list) -> None:
    """The plugin publishes these items' segments to Jellyfin (its provider reads /api/segments)."""
    import requests
    url, key = ((get_setting(db, "jellyfin_url", "") or "").rstrip("/"), get_setting(db, "jellyfin_api_key", "") or "")
    if not url or not key or not item_ids:
        return
    try:
        requests.post(f"{url}/Tentacle/Segments/Refresh", params={"itemIds": ",".join(item_ids)},
                      headers=jf_headers(key), timeout=30)
    except Exception as e:
        logger.info(f"[Skip] Jellyfin not told about new segments: {type(e).__name__}")


def _requeue_cut() -> None:
    """A read cut short by a restart: queued again, not an attempt."""
    db = SessionLocal()
    try:
        for job in db.query(SegmentJob).filter(SegmentJob.state == "running").all():
            job.state = "queued"
            job.attempts = max(0, (job.attempts or 1) - 1)
        db.commit()
    finally:
        db.close()


async def _worker() -> None:
    global _wake
    _wake = asyncio.Event()
    started = False
    while True:
        # As services/subtitles.py: a queue that can't be read for a moment
        # is looked at again, the worker goes on.
        try:
            if not started:
                _requeue_cut()
                started = True
            db = SessionLocal()
            try:
                job = (db.query(SegmentJob).filter(SegmentJob.state == "queued")
                       .order_by(SegmentJob.priority, SegmentJob.queued_at, SegmentJob.id).first())
                job_id = job.id if job else None
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[Skip] the queue couldn't be read, trying again: {type(e).__name__}: {e}")
            await asyncio.sleep(30)
            continue
        if job_id is None:
            _wake.clear()
            try:
                await asyncio.wait_for(_wake.wait(), 600)
            except asyncio.TimeoutError:
                pass
            continue
        try:
            changed = await run_job(job_id)
            if changed:
                db = SessionLocal()
                try:
                    await asyncio.to_thread(tell_jellyfin, db, changed)
                finally:
                    db.close()
            db = SessionLocal()
            try:
                job = db.get(SegmentJob, job_id)
                not_read = job is not None and job.state != "done"
            finally:
                db.close()
            if not_read:
                await asyncio.sleep(RETRY_WAIT_S)          # a busy provider gets a moment before the next title
        except Exception as e:
            logger.error(f"[Skip] job {job_id} failed: {e}")
            await asyncio.sleep(5)


def start() -> None:
    global _worker_task
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.get_running_loop().create_task(_worker())


def for_item(db, item_id: str) -> list:
    """The item's segments, for the plugin's provider."""
    item_id = item_id.replace("-", "").lower()
    return [{"type": "Intro" if r.kind == "intro" else "Outro", "start_ms": r.start_ms, "end_ms": r.end_ms,
             "source": r.source}
            for r in db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id == item_id).order_by(MediaSegment.start_ms)]
