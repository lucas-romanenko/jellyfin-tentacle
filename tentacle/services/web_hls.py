"""Live pictures for iPhones: HLS.

Safari on an iPhone can't play a live fragmented MP4 from a plain address
(services/web_stream.py, what Jellyfin Web and Chromium use) and has no
Media Source Extensions before iOS 17.1, but it plays HLS natively. So the
Tentacle web app gets the guide's preview and the multi-view picture as HLS
too: the same ffmpeg, writing short segments into a folder instead of one
fragmented MP4 to a pipe. This packages Tentacle's own output; no HLS is
taken from a provider.

A job runs while it is asked for: every playlist or segment request keeps
it alive, IDLE seconds without one (or an explicit stop) ends ffmpeg,
removes the folder and runs `done` (a preview gives its channel back).
"""
import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
from typing import AsyncIterator, Awaitable, Callable, Dict, Optional

from services import web_stream as WS

logger = logging.getLogger(__name__)

IDLE = 15.0          # seconds without a request before a job ends
FIRST_WAIT = 20.0    # how long a first playlist request waits for ffmpeg's first segments
SEGMENT = "1"        # seconds per segment (a keyframe a second in both pictures)
LIST_SIZE = "6"
PLAYLIST = "index.m3u8"
_SEGMENT_NAME = re.compile(r"^seg\d{1,9}\.ts$")


def _hls(out_dir: str) -> list:
    return ["-f", "hls", "-hls_time", SEGMENT, "-hls_list_size", LIST_SIZE,
            "-hls_flags", "delete_segments+independent_segments+omit_endlist+temp_file",
            "-hls_segment_type", "mpegts",
            "-hls_segment_filename", os.path.join(out_dir, "seg%d.ts"),
            os.path.join(out_dir, PLAYLIST)]


def _strip_fmp4(args: list) -> list:
    """web_stream's args without their fMP4 output (`-f mp4 ... pipe:1`)."""
    return args[:args.index("-f", args.index("pipe:0") + 1)]


def multiview_args(ffmpeg: str, audio: int, out_dir: str) -> list:
    """The multi-view picture with only tile `audio`'s sound, copied, as HLS.
    MPEG-TS segments carry the ADTS AAC as it is (no bitstream filter)."""
    args = _strip_fmp4(WS.multiview_args(ffmpeg, audio))
    args = [a for a in args if a not in ("-bsf:a", "aac_adtstoasc")]
    return args + _hls(out_dir)


def preview_args(ffmpeg: str, out_dir: str) -> list:
    """The preview's small silent encode, as HLS."""
    return _strip_fmp4(WS.preview_args(ffmpeg)) + _hls(out_dir)


class Job:
    """One ffmpeg writing HLS into its own folder, fed from `source`."""

    def __init__(self, key: str, owner: str, source: AsyncIterator[bytes],
                 make_args: Callable[[str], list], done: Optional[Callable[[], Awaitable[None]]] = None):
        self.key = key
        self.owner = owner
        self.dir = tempfile.mkdtemp(prefix="tentacle-hls-")
        self._args = make_args(self.dir)
        self._source = source
        self._done = done
        self._proc = None
        self._tasks = []
        self.last = time.monotonic()
        self.ended = False

    def touch(self) -> None:
        self.last = time.monotonic()

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self._args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, preexec_fn=WS._nice)
        self._tasks = [asyncio.create_task(self._feed()), asyncio.create_task(self._errors()),
                       asyncio.create_task(self._watch())]

    async def _feed(self) -> None:
        proc = self._proc
        try:
            async for piece in self._source:
                proc.stdin.write(piece)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception as e:
            logger.info(f"[WebHls] {self.key}: source ended: {e}")
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    async def _errors(self) -> None:
        try:
            async for line in self._proc.stderr:
                text = line.decode("utf-8", "replace").strip()
                if text:
                    logger.debug(f"[WebHls] ffmpeg: {text[:200]}")
        except Exception:
            pass

    async def _watch(self) -> None:
        """Ends the job once nobody asked for IDLE seconds or ffmpeg stopped."""
        try:
            while True:
                await asyncio.sleep(1)
                if self._proc.returncode is not None or time.monotonic() - self.last > IDLE:
                    break
        except asyncio.CancelledError:
            return
        asyncio.get_running_loop().create_task(_end(self))

    def playlist(self) -> Optional[str]:
        """The playlist once it names a segment, else None."""
        try:
            with open(os.path.join(self.dir, PLAYLIST), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return None
        return text if ".ts" in text else None

    def segment_path(self, name: str) -> Optional[str]:
        if not _SEGMENT_NAME.match(name or ""):
            return None
        path = os.path.join(self.dir, name)
        return path if os.path.isfile(path) else None

    async def stop(self) -> None:
        if self.ended:
            return
        self.ended = True
        current = asyncio.current_task()
        for t in self._tasks:
            if t is not current:
                t.cancel()
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        if proc is not None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass
        for t in self._tasks:
            if t is not current:
                try:
                    await t
                except BaseException:
                    pass
        close = getattr(self._source, "aclose", None)
        if close is not None:
            try:
                await close()
            except BaseException:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)
        if self._done is not None:
            try:
                await self._done()
            except Exception as e:
                logger.info(f"[WebHls] {self.key}: closing: {e}")


_jobs: Dict[str, Job] = {}
_lock = asyncio.Lock()


def get(key: str) -> Optional[Job]:
    job = _jobs.get(key)
    if job is None or job.ended:
        return None
    job.touch()
    return job


async def start(job: Job) -> Job:
    """Registers and starts `job`; an older job on the same key ends first."""
    async with _lock:
        old = _jobs.get(job.key)
        _jobs[job.key] = job
    if old is not None:
        await old.stop()
    try:
        await job.start()
    except Exception:
        await _end(job)
        raise
    return job


async def _end(job: Job) -> None:
    if _jobs.get(job.key) is job:
        _jobs.pop(job.key, None)
    await job.stop()


async def stop(key: str) -> bool:
    job = _jobs.get(key)
    if job is None:
        return False
    await _end(job)
    return True


async def first_playlist(job: Job, wait: float = FIRST_WAIT) -> Optional[str]:
    """The playlist, waiting up to `wait` seconds for ffmpeg's first segment."""
    deadline = time.monotonic() + wait
    while True:
        text = job.playlist()
        if text is not None or job.ended:
            return text
        if time.monotonic() >= deadline:
            return None
        job.touch()
        await asyncio.sleep(0.25)
