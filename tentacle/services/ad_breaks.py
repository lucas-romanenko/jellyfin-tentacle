"""Skip ad break: where the ad breaks are in Live TV recordings (#875).

Ads exist only in Live TV recordings (a provider's films and episodes, and
downloads, have none), so only those are read. Nothing to set up and no
other program: Tentacle's own ffmpeg reads the recording, services/ad_detect
works out the breaks, the plugin publishes them as Jellyfin's Commercial
media segments, and every app that knows media segments offers "Skip" during
a break (or skips by itself, per person: services/watch_prefs `skip_ads`).

- Which: every finished recording whose after-recording check is done
  (services/recording_check: never one still written, never before its
  clock is fixed), newest first, one at a time. Already-finished ones too.
- How: its file is read once through Jellyfin (`/Items/{id}/File`, the key
  in a header, never on a command line) into one ffmpeg pass at idle CPU
  and disk priority (nice 19, ionice idle, 2 threads), which gives black
  frames, loudness every 0.1 s, a 320x180 grey picture every second (for the
  station logo) and an audio fingerprint. The file is never written.
- Never in the way: while anything plays or records (services/
  provider_activity.something_busy) the read stops and lets go of the file;
  it carries on from the same byte once all is quiet. A Tentacle restart
  reads that recording again from the start.
- What's kept: per recording its fingerprint (`<id>.fp`) and its series
  (`<id>.json`: blacks, silences, logo scores) in /data/cache/ad_breaks, so
  its breaks are worked out again in a second when newer recordings come
  (an ad that aired once is found when it airs again): after each read, the
  REDETECT newest recordings are worked out again against the PARTNERS newest
  others and the kept ad pieces.
- A recording Jellyfin no longer has (deleted by hand or by the recordings
  space limit): its rows and files go (when found out and in the weekly
  sweep), but the fingerprints of its breaks found by repetition are kept
  first as ad pieces (/data/cache/ad_breaks/ads, the MAX_PIECES newest), so
  those ads are still known in later recordings.
- `/api/segments/{item}` hands them to the plugin with the intros and
  credits, as {"type": "Commercial", ...}.
"""
import asyncio
import json
import logging
import os
import re
import resource
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from models.database import AdBreak, AdBreakJob, RecordingCheck, SessionLocal
from services import ad_detect as D

logger = logging.getLogger(__name__)

DETECTOR = 1                 # bump when ad_detect changes: every kept recording is worked out again
READY = ("ok", "retimed", "no_window")       # recording_check states after which a recording is read
PARTNERS = 30                # other recordings each one is compared with (newest)
REDETECT = 10                # recordings worked out again after each new read
MAX_PIECES = 2000            # kept ad pieces from deleted recordings
MAX_ATTEMPTS = 3
FAILED_RETRY_AFTER = timedelta(days=1)
LOOK_EVERY_S = 900           # new finished recordings looked for
BUSY_LOOK_S = 30             # while reading: how often "anything playing or recording?" is asked
QUIET_WAIT_S = 60            # paused: how often it asks again
FRAME = D.W * D.H
CHUNK = 256 * 1024
PRUNE_BATCH = 100
PRUNE_ALL_GUARD = 20

_worker_task: Optional[asyncio.Task] = None
_wake: Optional[asyncio.Event] = None


def _dir() -> Path:
    return Path(os.getenv("DATA_DIR", "/data")) / "cache" / "ad_breaks"


def _pieces_dir() -> Path:
    return _dir() / "ads"


def _safe(item_id: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{32}", item_id or ""))


def _id(value) -> str:
    return (value or "").replace("-", "").lower()


def save_features(item_id: str, duration: float, blacks: list, quiet: list, logo: list, fp_raw: bytes) -> None:
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{item_id}.fp"
    tmp.write_bytes(fp_raw)
    tmp.replace(d / f"{item_id}.fp")
    tmp = d / f".{item_id}.json"
    tmp.write_text(json.dumps({"duration": round(duration, 1),
                               "blacks": [[round(s, 2), round(e, 2)] for s, e in blacks],
                               "quiet": [[round(s, 1), round(e, 1)] for s, e in quiet],
                               "logo": logo}))
    tmp.replace(d / f"{item_id}.json")


def load_features(item_id: str) -> Optional[dict]:
    try:
        f = json.loads((_dir() / f"{item_id}.json").read_text())
        f["fp"] = D.points_of((_dir() / f"{item_id}.fp").read_bytes())
        return f
    except (OSError, ValueError):
        return None


# ── Which recordings ────────────────────────────────────────────────────────

def queue_new(db, recordings: list) -> int:
    """Queue every finished recording (Jellyfin items from the recordings
    libraries) whose after-recording check is done and that has no job yet.
    Returns how many were queued."""
    ready = {r.item_id for r in db.query(RecordingCheck.item_id, RecordingCheck.state)
             if r.state in READY}
    have = {r[0] for r in db.query(AdBreakJob.jellyfin_item_id)}
    n = 0
    for item in recordings:
        iid = _id(item.get("Id"))
        if not _safe(iid) or iid in have or iid not in ready:
            continue
        created = None
        try:
            created = datetime.strptime((item.get("DateCreated") or "")[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            pass
        db.add(AdBreakJob(jellyfin_item_id=iid, name=item.get("Name"), recorded_at=created, state="queued"))
        have.add(iid)
        n += 1
    if n:
        db.commit()
    return n


def recordings(jf) -> dict:
    """{item id: item} of every video in Jellyfin's recordings libraries."""
    from services.recording_art import job as J
    libs, _ = J.recordings_libraries(jf, any_library=True)
    out = {}
    for lib in libs:
        out.update((_id(i.get("Id")), i) for i in J._children(jf, lib["id"], folders=False))
    return out


def next_job(db) -> Optional[AdBreakJob]:
    """Newest recording first; one that failed only after FAILED_RETRY_AFTER."""
    now = datetime.utcnow()
    for job in (db.query(AdBreakJob).filter(AdBreakJob.state.in_(("queued", "failed")))
                .order_by(AdBreakJob.recorded_at.desc(), AdBreakJob.id.desc())):
        if job.state == "queued":
            return job
        if (job.attempts or 0) < MAX_ATTEMPTS and job.finished_at and job.finished_at + FAILED_RETRY_AFTER <= now:
            return job
    return None


# ── Reading one recording ───────────────────────────────────────────────────

class Stopped(Exception):
    """Tentacle is stopping: the read ends, the job is queued again."""


_BLACK = re.compile(r"black_start:([\d.]+) black_end:([\d.]+)")
_RMS = re.compile(r"RMS_level=(-?[\w.]+)")
_stop = threading.Event()


def ffmpeg_cmd(tmp: str, video: bool) -> list:
    """One pass: black frames (stderr), a grey 320x180 picture a second (stdout),
    loudness every 0.1 s (a file), the fingerprint (a file). Every branch
    ends in a real output (ffmpeg 7.1's nullsink filter can crash)."""
    nice = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil.which("ionice") else [])
    fc = ("[0:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=mono,asplit=2[a1][a2];"
          "[a1]asetnsamples=n=4800:p=0,astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
          f"ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file={tmp}/rms.txt[an]")
    if video:
        fc += (";[0:v:0]scale=320:180:flags=fast_bilinear,format=gray,split=2[v1][v2];"
               "[v1]blackdetect=d=0.04:pix_th=0.10:pic_th=0.97[vn];[v2]fps=1[gray]")
    cmd = nice + ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-y", "-threads", "2",
                  "-skip_loop_filter", "all", "-flags2", "+fast", "-i", "pipe:0", "-filter_complex", fc,
                  "-map", "[a2]", "-f", "chromaprint", "-fp_format", "raw", f"{tmp}/fp.raw"]
    if video:
        cmd += ["-map", "[gray]", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1", "-map", "[vn]"]
    cmd += ["-map", "[an]", "-f", "null", "-"]
    return cmd
