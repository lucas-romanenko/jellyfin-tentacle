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
- Never too big: on the file's clock ffmpeg fills a leap ahead in the
  stream's clock with silence in one go (a recording whose clock leapt
  5287 s took 8.6 GB and the media server down), so the feeder stops at a
  leap over LEAP_S and the recording is read on ffmpeg's evened-out clock
  (shorter gaps keep the file's clock, so break times match the players').
  Whatever the cause, a watchdog kills ffmpeg once its memory passes
  MEM_CEILING_MB (a normal read: ~90-130 MB): a file-clock read is tried once
  on the even clock; stopped again, the job fails with that reason and isn't
  read again (attempts = MAX_ATTEMPTS).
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

DETECTOR = 2                 # bump when ad_detect changes: every kept recording is worked out again
READY = ("ok", "retimed", "no_window")       # recording_check states after which a recording is read
PARTNERS = 30                # other recordings each one is compared with (newest)
REDETECT = 10                # recordings worked out again after each new read
MAX_PIECES = 300             # deleted recordings whose ads are kept (one file each, ~50 KB)
PIECE_CAP = 200              # the kept ads hold one ad many times: a point may occur this often there
MAX_ATTEMPTS = 3
FAILED_RETRY_AFTER = timedelta(days=1)
LOOK_EVERY_S = 900           # new finished recordings looked for
START_DELAY_S = 120          # after Tentacle starts
BUSY_LOOK_S = 30             # while reading: how often "anything playing or recording?" is asked
QUIET_WAIT_S = 60            # paused: how often it asks again
FRAME = D.W * D.H
CHUNK = 256 * 1024
PRUNE_ALL_GUARD = 20
OFF_CLOCK_S = 60             # a read whose length differs more than this from Jellyfin's is on another clock
JUMP_SLACK_S = 900           # reading on the file's clock: this much longer than Jellyfin's length = its clock jumps
LEAP_S = 300                 # the clock stepping ahead more than this = it leaps: read evened out (a 600 s
                             # gap with 5.1 sound took 1.2 GB on the file clock)
                             # (a shorter gap, e.g. a signal drop, keeps the file's clock: ffmpeg fills it, ~0.4 MB/s)
MEM_CEILING_MB = 1024        # ffmpeg's memory (RSS) above this stops the read (a normal read: ~90-130 MB)
MEM_LOOK_S = 0.2             # how often ffmpeg's memory is looked at
DATA_LIMIT_MB = 3072         # the kernel refuses ffmpeg more data memory than this (normal VmData ~460 MB)

_worker_task: Optional[asyncio.Task] = None
_wake: Optional[asyncio.Event] = None
_loop: Optional[asyncio.AbstractEventLoop] = None


def _dir() -> Path:
    return Path(os.getenv("DATA_DIR", "/data")) / "cache" / "ad_breaks"


def _pieces_dir() -> Path:
    return _dir() / "ads"


def _safe(item_id: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{32}", item_id or ""))


def _id(value) -> str:
    return (value or "").replace("-", "").lower()


def save_features(item_id: str, duration: float, blacks: list, quiet: list, logo: list, fp_raw: bytes,
                  clock: str = "file") -> None:
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{item_id}.fp"
    tmp.write_bytes(fp_raw)
    tmp.replace(d / f"{item_id}.fp")
    tmp = d / f".{item_id}.json"
    tmp.write_text(json.dumps({"duration": round(duration, 1), "clock": clock,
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


def requeue_off_clock(db, recordings: list) -> int:
    """Recordings read before the reads followed the file's own clock, and whose
    length came out different from Jellyfin's: their breaks are marked at the
    wrong times. Queued again, once each (a new read notes its clock)."""
    length = {_id(i.get("Id")): (i.get("RunTimeTicks") or 0) / 1e7 for i in recordings}
    n = 0
    for job in db.query(AdBreakJob).filter(AdBreakJob.state == "done"):
        real = length.get(job.jellyfin_item_id)
        if not real or not job.duration_s or abs(job.duration_s - real) <= OFF_CLOCK_S:
            continue
        kept = load_features(job.jellyfin_item_id)
        if kept is not None and kept.get("clock"):
            continue
        job.state, job.attempts = "queued", 0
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


class ClockJumps(RuntimeError):
    """The file's own clock leaps ahead: read again on ffmpeg's evened-out one."""


class MemoryCeiling(RuntimeError):
    """ffmpeg ran out of memory. final: the watchdog itself saw it pass
    MEM_CEILING_MB (the job is never read again); otherwise (killed by the
    kernel, ENOMEM) it may have been someone else's fault: normal retries."""

    def __init__(self, msg: str, final: bool = False):
        super().__init__(msg)
        self.final = final


def ffmpeg_cmd(tmp: str, video: bool, file_clock: bool = True) -> list:
    """One pass: black frames (stderr), a grey 320x180 picture a second (stdout),
    loudness every 0.1 s (a file), the fingerprint (a file). Every branch
    ends in a real output (ffmpeg 7.1's nullsink filter can crash).
    file_clock: times are the file's own (-copyts), as in every player and in
    Jellyfin. Without it ffmpeg evens the clock out: a stretch the provider sent
    twice (the clock steps back) counts twice, and every break after it is
    marked too late."""
    nice = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil.which("ionice") else [])
    fc = ("[0:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=mono,asplit=2[a1][a2];"
          "[a1]asetnsamples=n=4800:p=0,astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
          f"ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file={tmp}/rms.txt[an]")
    if video:
        fc += (";[0:v:0]scale=320:180:flags=fast_bilinear,format=gray,split=2[v1][v2];"
               "[v1]blackdetect=d=0.04:pix_th=0.10:pic_th=0.97[vn];[v2]fps=1[gray]")
    clock = ["-copyts", "-start_at_zero"] if file_clock else []
    cmd = nice + ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-y", *clock, "-threads", "2",
                  "-skip_loop_filter", "all", "-flags2", "+fast", "-i", "pipe:0", "-filter_complex", fc,
                  "-map", "[a2]", "-f", "chromaprint", "-fp_format", "raw", f"{tmp}/fp.raw"]
    if video:
        cmd += ["-map", "[gray]", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1", "-map", "[vn]"]
    cmd += ["-map", "[an]", "-f", "null", "-"]
    return cmd


def _open(jf, item_id: str, offset: int):
    """The recording's file from `offset` on, streamed (Jellyfin's own file
    route, the key in a header)."""
    import requests
    from services.recording_art import frames as F
    r = requests.get(f"{jf.url}/Items/{item_id}/File", headers={**jf.headers, "Range": f"bytes={offset}-"},
                     stream=True, timeout=F.READ_TIMEOUT)
    r.raise_for_status()
    if offset and r.status_code != 206:
        r.close()
        raise RuntimeError("Jellyfin didn't send the rest of the file")
    return r


PCR_WRAP = 2 ** 33             # the stream's clock (90 kHz ticks) wraps after 26.5 h
BACK_S = 6 * 3600              # the clock this far behind its highest mark: it leapt (maybe over half the wrap)
HOLD_MAX = 4 << 20             # held back waiting for a clock mark at most this long (then all sent as is)


_HAS_AF = bytes(1 if v & 0x20 else 0 for v in range(256))     # a packet with an adaptation field


def _in_step(buf: bytes, j: int) -> bool:
    return all(j + k < len(buf) and buf[j + k] == 0x47 for k in (0, 188, 376))


def _pcrs(buf: bytes, at: int) -> list:
    """Every program clock (PCR) in this piece of an MPEG-TS stream that starts
    `at` bytes into the file, in order: [(position, pid, ticks)]. Packets out of
    step (a byte lost, not 188-byte packets from byte 0) are found again; [] if
    it isn't TS."""
    out, i, n = [], (-at) % 188, len(buf)
    while i + 188 <= n:
        if buf[i] != 0x47 or (i + 188 < n and buf[i + 188] != 0x47):
            j = buf.find(b"G", i + 1)             # junk of any length before the next packet
            while j >= 0 and not _in_step(buf, j):
                j = buf.find(b"G", j + 1)
            if j < 0:
                break
            i = j
            continue
        sync = buf[i:n - 187:188]                  # the first byte of every whole packet from i
        run = len(sync) - len(sync.lstrip(b"G"))
        flags = buf[i + 3:i + 3 + run * 188:188].translate(_HAS_AF)
        k = flags.find(1)
        while k >= 0:
            p = i + k * 188
            if (buf[p + 4] >= 7 and buf[p + 5] & 0x10 and not buf[p + 1] & 0x80     # not a damaged packet
                    and (p + 188 >= n or buf[p + 188] == 0x47)):                    # nor one cut short
                c = buf[p + 6:p + 11]
                out.append((p, ((buf[p + 1] & 0x1F) << 8) | buf[p + 2],
                            (c[0] << 25) | (c[1] << 17) | (c[2] << 9) | (c[3] << 1) | (c[4] >> 7)))
            k = flags.find(1, k + 1)
        i += run * 188
    return out


class _Leaps:
    """The stream's clock as it is fed. On the file's clock ffmpeg fills a
    leap ahead with silence in one go (5287 s of 48 kHz stereo is 2 GB), so
    every clock mark is checked and nothing past a leap of more than LEAP_S is
    ever sent: ClockJumps, and the recording is read on the evened-out clock.
    What follows the last clock mark is held back until the next mark shows
    it's on the same clock. Steps are measured from the highest mark so far,
    so a step back (a stretch sent twice) and the way forward again are fine."""

    def __init__(self):
        self.high: dict = {}                       # pid → its highest ticks so far
        self.held, self.at = b"", 0                # bytes not sent yet, and where they start
        self.logged = False
        self.blind = False                         # HOLD_MAX went by and never a clock mark: not TS, sent as is

    def take(self, block: bytes, offset: int) -> bytes:
        """What may be sent now of what's held and this block (read at `offset`)."""
        if self.blind:
            return block
        if not self.held:
            self.at = offset
        buf, cut = self.held + block, None
        for pos, pid, ticks in _pcrs(buf, self.at):
            high = self.high.get(pid)
            step = (ticks - high) % PCR_WRAP if high is not None else 0
            ahead = step < PCR_WRAP // 2
            if (ahead and step > LEAP_S * 90000) or (not ahead and PCR_WRAP - step > BACK_S * 90000):
                raise ClockJumps(f"its clock leaps {(step if ahead else PCR_WRAP - step) // 90000} s "
                                 f"{'ahead' if ahead else 'back'} {self.at + pos} bytes in")
            if ahead:
                self.high[pid] = ticks
            cut = pos
        if not cut:                                # 0: only the mark already checked, held again
            if len(buf) < HOLD_MAX:
                self.held = buf
                return b""
            self.blind = not self.high             # had a clock (it stopped, packets damaged): look on after this
            if not self.logged:
                self.logged = True
                logger.info(f"[Ads] no stream clock in {len(buf) >> 20} MB at byte {self.at}, sent unchecked")
            cut = len(buf)
        self.held, self.at = buf[cut:], self.at + cut
        return buf[:cut]

    def rest(self) -> bytes:
        held, self.held = self.held, b""
        return held


def _feed(open_at: Callable, sink, busy: Callable, state: dict, leaps: bool = False) -> None:
    """Streams the file into ffmpeg's stdin. While busy() the response is let
    go (Jellyfin drops a stalled one anyway) and opened again at the same byte
    once all is quiet. leaps: stop at a leap in the stream's clock (_Leaps).
    Errors land in state["error"]; stdin is closed at the end."""
    offset, last = 0, time.monotonic()
    clock = _Leaps() if leaps else None
    try:
        while True:
            paused = False
            r = open_at(offset)
            try:
                for block in r.iter_content(CHUNK):
                    if _stop.is_set():
                        raise Stopped()
                    sink.write(clock.take(block, offset) if clock else block)
                    offset += len(block)
                    if time.monotonic() - last >= BUSY_LOOK_S:
                        last = time.monotonic()
                        if busy():
                            paused = True
                            break
            finally:
                r.close()
            if not paused:
                if clock:
                    sink.write(clock.rest())
                return
            state["pauses"] = state.get("pauses", 0) + 1
            while busy():
                if _stop.wait(QUIET_WAIT_S):
                    raise Stopped()
            last = time.monotonic()
    except BrokenPipeError:
        pass                                       # ffmpeg ended first: its exit code tells
    except BaseException as e:                     # noqa: BLE001 — handed to the reading thread
        state["error"] = e
    finally:
        state["read_bytes"] = offset
        try:
            sink.close()
        except OSError:
            pass


def _rss_mb(pid: int) -> Optional[int]:
    """A process's real memory (RSS) in MB; None once it's gone."""
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        return None
    return None


def _watch(pid: int, state: dict, done: threading.Event) -> None:
    """Looks at ffmpeg's memory every MEM_LOOK_S; above MEM_CEILING_MB it is
    killed and state["memory_mb"] says how big it got. The pid stays ffmpeg's:
    nothing reaps it before this thread has ended (see _reap)."""
    while not done.wait(MEM_LOOK_S):
        mb = _rss_mb(pid)
        if mb is None:
            return
        if mb > MEM_CEILING_MB:
            state["memory_mb"] = mb
            try:
                os.kill(pid, 9)
            except OSError:
                pass
            return


def _reap(proc, done: threading.Event, watcher: threading.Thread):
    """Waits for ffmpeg to end without reaping it, stops the watchdog, then
    reaps: (status, usage)."""
    try:
        if hasattr(os, "waitid"):                  # not on macOS before Python 3.13 (no /proc there either)
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
    except ChildProcessError:
        pass
    done.set()
    watcher.join()
    try:
        _, status, usage = os.wait4(proc.pid, 0)
    except ChildProcessError:                      # reaped elsewhere: the pid is no longer ffmpeg's, never kill it
        proc.returncode = -255
        return None
    proc.returncode = os.waitstatus_to_exitcode(status)
    return usage


def parse_rms(text: str) -> list:
    out = []
    for m in _RMS.finditer(text):
        try:
            v = float(m.group(1))
        except ValueError:
            v = -120.0
        out.append(v if v > -120 else -120.0)
    return out


def parse_blacks(text: str) -> list:
    return [(float(a), float(b)) for a, b in _BLACK.findall(text)]


def scan(open_at: Callable, duration: float, busy: Callable, video: bool = True, file_clock: bool = True) -> dict:
    """Reads one recording (open_at(offset) → a streamed response) and returns
    {"duration", "blacks", "quiet", "logo", "fp_raw", "cpu_s", "read_bytes", "pauses", "clock"}.
    Blocking: run it off the event loop."""
    base = _dir() / "tmp"
    base.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp(dir=base)
    py0 = time.thread_time()
    proc = done = watcher = None
    try:
        err = open(f"{tmp}/err.txt", "wb")
        proc = subprocess.Popen(ffmpeg_cmd(tmp, video, file_clock), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE if video else subprocess.DEVNULL, stderr=err)
        err.close()
        try:                                       # the kernel's backstop should the watchdog miss
            limit = DATA_LIMIT_MB << 20            # set from here: no preexec_fn in a threaded server
            resource.prlimit(proc.pid, resource.RLIMIT_DATA, (limit, limit))
        except (AttributeError, ProcessLookupError):
            pass                                   # not Linux, or ffmpeg already gone
        except (OSError, ValueError) as e:
            logger.warning(f"[Ads] couldn't limit ffmpeg's memory to {DATA_LIMIT_MB} MB: {e}")
        state: dict = {}
        done = threading.Event()
        watcher = threading.Thread(target=_watch, args=(proc.pid, state, done), daemon=True)
        watcher.start()
        feeder = threading.Thread(target=_feed, args=(open_at, proc.stdin, busy, state, file_clock), daemon=True)
        feeder.start()
        maps, samples = [], []
        step = max(1, int(duration) // D.LOGO_SAMPLES) if duration else 1
        if video:
            while True:
                frame = proc.stdout.read(FRAME)
                if len(frame) < FRAME:
                    break
                e = D.edges(frame)
                if len(maps) % step == 0 and len(samples) < D.LOGO_SAMPLES:
                    samples.append(e)
                maps.append(D.pack(e))
                if file_clock and duration and len(maps) > duration + JUMP_SLACK_S:
                    done.set()
                    watcher.join()
                    proc.kill()                    # it would fill the leap with hours of nothing
                    proc.wait()
                    feeder.join()
                    raise ClockJumps(f"over {len(maps)} s for a recording of {int(duration)} s")
            proc.stdout.close()
        usage = _reap(proc, done, watcher)
        feeder.join()
        if isinstance(state.get("error"), Stopped):
            raise Stopped()
        if state.get("memory_mb"):                 # (not ru_maxrss: it counts the server's own size at fork)
            raise MemoryCeiling(f"ffmpeg passed {MEM_CEILING_MB} MB of memory ({state['memory_mb']} MB) "
                                "and was stopped", final=True)
        if proc.returncode == -9:                  # killed, not by us: the kernel's out-of-memory killer
            raise MemoryCeiling("ffmpeg was killed (out of memory)")
        if state.get("error"):
            raise state["error"]
        stderr = Path(f"{tmp}/err.txt").read_text(errors="replace")
        if proc.returncode != 0:
            if re.search(r"Cannot allocate memory|std::bad_alloc|[Oo]ut of memory", stderr):  # DATA_LIMIT_MB
                raise MemoryCeiling(f"ffmpeg ran out of its {DATA_LIMIT_MB} MB of memory and ended")
            missing = re.search(r"specifier '(:[av]:0)'[^\n]*matches no streams", stderr)
            if missing:                            # ffmpeg 7.1 says it before its last line
                raise RuntimeError(f"ffmpeg ended with {proc.returncode}: [0{missing.group(1)}] matches no streams")
            last = [ln for ln in stderr.splitlines() if ln.strip()][-1:] or ["?"]
            raise RuntimeError(f"ffmpeg ended with {proc.returncode}: {last[0][:200]}")
        rms = parse_rms(Path(f"{tmp}/rms.txt").read_text(errors="replace"))
        mask = D.logo_mask(samples)
        logo = [D.logo_score(D.unpack(m), mask) for m in maps]
        return {"duration": len(rms) * D.RMS_STEP_S or duration, "blacks": parse_blacks(stderr),
                "quiet": D.silences(rms), "logo": logo, "fp_raw": Path(f"{tmp}/fp.raw").read_bytes(),
                "cpu_s": round((usage.ru_utime + usage.ru_stime if usage else 0) + time.thread_time() - py0, 1),
                "read_bytes": state.get("read_bytes", 0), "pauses": state.get("pauses", 0),
                "clock": "file" if file_clock else "even"}
    finally:
        try:
            if proc and proc.returncode is None:   # not reaped: the pid is still ffmpeg's
                try:
                    os.kill(proc.pid, 9)
                except OSError:
                    pass
            if done:                               # the watchdog ends before the pid is let go
                done.set()
                watcher.join()
            if proc and proc.returncode is None:
                proc.wait()
            if proc and proc.stdout:
                proc.stdout.close()
        except (OSError, ChildProcessError):
            pass
        shutil.rmtree(tmp, ignore_errors=True)


# ── Working out the breaks ──────────────────────────────────────────────────

def _pieces():
    """Every kept ad from deleted recordings, as one run of points."""
    out = D.points_of(b"")
    d = _pieces_dir()
    if d.is_dir():
        for f in sorted(d.glob("*.fp")):
            try:
                out.extend(D.points_of(f.read_bytes()))
            except OSError:
                pass
    return out


def work_out(db, item_id: str, pieces=None) -> bool:
    """The recording's breaks from its kept series, compared with the PARTNERS
    newest other recordings and the kept ads. Returns whether they changed."""
    f = load_features(item_id)
    if f is None:
        return False
    m = D.Matcher(item_id, f["fp"])
    others = [r[0] for r in db.query(AdBreakJob.jellyfin_item_id)
              .filter(AdBreakJob.state == "done", AdBreakJob.jellyfin_item_id != item_id)
              .order_by(AdBreakJob.recorded_at.desc(), AdBreakJob.id.desc()).limit(PARTNERS)]
    for other in others:
        try:
            m.add(other, D.points_of((_dir() / f"{other}.fp").read_bytes()))
        except OSError:
            continue
    pieces = _pieces() if pieces is None else pieces
    if len(pieces):
        m.add("kept ads", pieces, placed=False, cap=PIECE_CAP)
    found = D.detect(f["duration"], [tuple(b) for b in f["blacks"]], [tuple(q) for q in f["quiet"]],
                     f["logo"], m.runs, item_id)
    new = [(int(s * 1000), int(e * 1000), how) for s, e, how in found]
    rows = db.query(AdBreak).filter(AdBreak.jellyfin_item_id == item_id).order_by(AdBreak.start_ms).all()
    if [(r.start_ms, r.end_ms, r.how) for r in rows] == new:
        return False
    for r in rows:
        db.delete(r)
    db.add_all(AdBreak(jellyfin_item_id=item_id, start_ms=s, end_ms=e, how=how) for s, e, how in new)
    db.commit()
    return True


def redetect(db, ids: list) -> list:
    """work_out for each of these; the ones whose breaks changed."""
    pieces = _pieces()
    changed = []
    for iid in ids:
        if work_out(db, iid, pieces):
            changed.append(iid)
        job = db.query(AdBreakJob).filter(AdBreakJob.jellyfin_item_id == iid).first()
        if job is not None and job.detector != DETECTOR:
            job.detector = DETECTOR
            db.commit()
    return changed


def _newest_done(db, n: int) -> list:
    return [r[0] for r in db.query(AdBreakJob.jellyfin_item_id).filter(AdBreakJob.state == "done")
            .order_by(AdBreakJob.recorded_at.desc(), AdBreakJob.id.desc()).limit(n)]


# ── The job ─────────────────────────────────────────────────────────────────

def _busy() -> bool:
    from services.provider_activity import something_busy
    db = SessionLocal()
    try:
        return bool(something_busy(db))
    except Exception:
        return True                                # unknown: stand aside
    finally:
        db.close()


def read_one(db, job: AdBreakJob, jf, busy: Callable = _busy) -> list:
    """Reads the job's recording, keeps its series and works out its breaks
    and the REDETECT newest others again. Blocking. Returns the changed ids."""
    from services.recording_art import job as J
    iid = job.jellyfin_item_id
    item = J._item(jf, iid)
    if not item:
        forget(db, [iid])
        return []
    job.state, job.attempts, job.error = "running", (job.attempts or 0) + 1, None
    db.commit()
    duration = (item.get("RunTimeTicks") or 0) / 1e7

    def read(video: bool) -> dict:
        try:
            return scan(lambda off: _open(jf, iid, off), duration, busy, video=video)
        except (ClockJumps, MemoryCeiling) as e:     # a leap ffmpeg would fill: the evened-out clock
            logger.info(f"[Ads] “{job.name}”: {e}, reading it on the evened-out clock")
            return scan(lambda off: _open(jf, iid, off), duration, busy, video=video, file_clock=False)

    try:
        try:
            got = read(True)
        except RuntimeError as e:
            if isinstance(e, MemoryCeiling) or "[0:v:0] matches no streams" not in str(e):     # no picture
                raise
            got = read(False)                      # sound only
    except Stopped:
        job.state, job.attempts = "queued", max(0, job.attempts - 1)
        db.commit()
        raise
    except Exception as e:
        job.state, job.error, job.finished_at = "failed", f"{type(e).__name__}: {e}"[:300], datetime.utcnow()
        if isinstance(e, MemoryCeiling) and e.final:
            job.attempts = MAX_ATTEMPTS            # it would grow the same way again: never read again
        db.commit()
        logger.info(f"[Ads] couldn't read “{job.name}”: {job.error}")
        return []
    save_features(iid, got["duration"], got["blacks"], got["quiet"], got["logo"], got["fp_raw"], got["clock"])
    job.state, job.finished_at, job.detector = "done", datetime.utcnow(), DETECTOR
    job.duration_s, job.cpu_s, job.read_bytes = int(got["duration"]), int(got["cpu_s"]), got["read_bytes"]
    db.commit()
    ids = [iid] + [i for i in _newest_done(db, REDETECT) if i != iid]
    changed = redetect(db, ids)
    n = db.query(AdBreak).filter(AdBreak.jellyfin_item_id == iid).count()
    logger.info(f"[Ads] read “{job.name}”: {n} ad break(s), {job.cpu_s} CPU-s for {job.duration_s // 60} min"
                + (f", paused {got['pauses']}×" if got["pauses"] else ""))
    return changed


def look_for_new(db) -> int:
    """Queues finished recordings; forgets jobs of recordings Jellyfin no longer has."""
    from services.recording_art import job as J
    jf = J.jellyfin_for(db)
    if jf is None:
        return 0
    recs = recordings(jf)
    n = queue_new(db, list(recs.values())) + requeue_off_clock(db, list(recs.values()))
    if recs:
        jobs = [r[0] for r in db.query(AdBreakJob.jellyfin_item_id)]
        gone = [i for i in jobs if i not in recs]
        if gone and len(gone) < len(jobs):
            forget(db, gone)
    return n


def _requeue_cut(db) -> None:
    for job in db.query(AdBreakJob).filter(AdBreakJob.state == "running").all():
        job.state = "queued"
        job.attempts = max(0, (job.attempts or 1) - 1)
    db.commit()


def _alone(fn, *args):
    """fn(db, *args) with a session of its own (for asyncio.to_thread)."""
    db = SessionLocal()
    try:
        return fn(db, *args)
    finally:
        db.close()


def _start_up(db) -> list:
    """After a restart: cut reads queued again; recordings worked out by an
    older detector worked out again. Returns the changed ids."""
    _requeue_cut(db)
    old = [r[0] for r in db.query(AdBreakJob.jellyfin_item_id)
           .filter(AdBreakJob.state == "done", AdBreakJob.detector != DETECTOR)]
    return redetect(db, old) if old else []


def _next_id(db) -> Optional[int]:
    job = next_job(db)
    return job.id if job else None


def _read_next(db, job_id: int) -> list:
    from services.recording_art import job as J
    job = db.get(AdBreakJob, job_id)
    jf = J.jellyfin_for(db)
    if job is None or jf is None:
        return []
    return read_one(db, job, jf)


def _tell(db, ids: list) -> None:
    from services.segments import tell_jellyfin
    tell_jellyfin(db, ids)


async def _worker() -> None:
    global _wake
    _wake = asyncio.Event()
    await asyncio.sleep(START_DELAY_S)
    started, looked = False, 0.0
    while True:
        try:
            if not started:
                changed = await asyncio.to_thread(_alone, _start_up)
                if changed:
                    await asyncio.to_thread(_alone, _tell, changed)
                started = True
            if time.monotonic() - looked >= LOOK_EVERY_S:
                looked = time.monotonic()
                await asyncio.to_thread(_alone, look_for_new)
            job_id = await asyncio.to_thread(_alone, _next_id)
        except Exception as e:
            logger.error(f"[Ads] the queue couldn't be read, trying again: {type(e).__name__}: {e}")
            await asyncio.sleep(60)
            continue
        if job_id is None:
            _wake.clear()
            try:
                await asyncio.wait_for(_wake.wait(), LOOK_EVERY_S)
            except asyncio.TimeoutError:
                pass
            looked = 0.0                            # woken, or LOOK_EVERY_S went by: look now
            continue
        if await asyncio.to_thread(_busy):
            await asyncio.sleep(QUIET_WAIT_S)       # never begins while anything plays or records
            continue
        try:
            changed = await asyncio.to_thread(_alone, _read_next, job_id)
            if changed:
                await asyncio.to_thread(_alone, _tell, changed)
        except Stopped:
            return
        except Exception as e:
            logger.error(f"[Ads] job {job_id} failed: {type(e).__name__}: {e}")
            await asyncio.sleep(60)


def start() -> None:
    global _worker_task, _loop
    if _worker_task is None or _worker_task.done():
        _stop.clear()
        _loop = asyncio.get_running_loop()
        _worker_task = _loop.create_task(_worker())


def wake() -> None:
    """A recording's check just finished (any thread): look for it now."""
    if _wake is not None and _loop is not None and not _loop.is_closed():
        _loop.call_soon_threadsafe(_wake.set)


def for_item(db, item_id: str) -> list:
    """The recording's ad breaks, for the plugin's provider (/api/segments)."""
    item_id = _id(item_id)
    return [{"type": "Commercial", "start_ms": r.start_ms, "end_ms": r.end_ms, "source": r.how}
            for r in db.query(AdBreak).filter(AdBreak.jellyfin_item_id == item_id).order_by(AdBreak.start_ms)]


# ── Tidying ─────────────────────────────────────────────────────────────────

def keep_ads(db, item_id: str) -> bool:
    """Before a recording goes: the fingerprints of its breaks found by
    repetition (surely ads) are kept as one file in the kept ads; the
    MAX_PIECES newest such files stay. Returns whether something was kept."""
    rows = db.query(AdBreak).filter(AdBreak.jellyfin_item_id == item_id, AdBreak.how == "repeat").all()
    try:
        points = D.points_of((_dir() / f"{item_id}.fp").read_bytes()) if rows else None
    except OSError:
        points = None
    if not points:
        return False
    out = b"".join(D.piece(points, int(r.start_ms / 1000 / D.POINT_S), int(r.end_ms / 1000 / D.POINT_S))
                   for r in rows)
    if not out:
        return False
    d = _pieces_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{item_id}.fp").write_bytes(out)
    for old in sorted(d.glob("*.fp"), key=lambda f: f.stat().st_mtime, reverse=True)[MAX_PIECES:]:
        old.unlink(missing_ok=True)
    return True


def forget(db, item_ids) -> int:
    """Everything kept for these recordings (their ads kept first). Returns
    how many had something."""
    ids = sorted({_id(i) for i in item_ids if _safe(_id(i))})
    had = set()
    for iid in ids:
        keep_ads(db, iid)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        had |= {r[0] for r in db.query(AdBreak.jellyfin_item_id).filter(AdBreak.jellyfin_item_id.in_(chunk))}
        had |= {r[0] for r in db.query(AdBreakJob.jellyfin_item_id).filter(AdBreakJob.jellyfin_item_id.in_(chunk))}
        db.query(AdBreak).filter(AdBreak.jellyfin_item_id.in_(chunk)).delete(synchronize_session=False)
        db.query(AdBreakJob).filter(AdBreakJob.jellyfin_item_id.in_(chunk)).delete(synchronize_session=False)
    db.commit()
    for iid in ids:
        for name in (f"{iid}.fp", f"{iid}.json"):
            f = _dir() / name
            if f.exists():
                f.unlink()
                had.add(iid)
    return len(had)


def prune(db) -> int:
    """The weekly sweep: forget every recording Jellyfin doesn't know (the same
    guards as services/segments.prune: Jellyfin not answering or knowing none
    of many, nothing goes)."""
    from services.segments import _known_ids
    from services.subtitles import _jellyfin
    if not all(_jellyfin(db)):
        return 0
    ids = {r[0] for r in db.query(AdBreakJob.jellyfin_item_id)} | {r[0] for r in db.query(AdBreak.jellyfin_item_id)}
    if _dir().is_dir():
        ids |= {f.name.split(".")[0] for f in _dir().iterdir() if f.is_file()}
    ids = sorted(i for i in ids if _safe(i))
    if not ids:
        return 0
    try:
        known = _known_ids(db, ids)
    except Exception as e:
        logger.info(f"[Ads] sweep skipped: Jellyfin didn't answer ({type(e).__name__})")
        return 0
    if not known and len(ids) >= PRUNE_ALL_GUARD:
        logger.warning(f"[Ads] sweep skipped: Jellyfin knows none of {len(ids)} recordings (another Jellyfin?)")
        return 0
    gone = [i for i in ids if i not in known]
    n = forget(db, gone) if gone else 0
    if n:
        logger.info(f"[Ads] forgot {n} recording(s) Jellyfin no longer has")
    return n


def prune_job() -> None:
    """The scheduler's entry (its own session)."""
    db = SessionLocal()
    try:
        prune(db)
    except Exception as e:
        logger.warning(f"[Ads] sweep failed: {e}")
    finally:
        db.close()
