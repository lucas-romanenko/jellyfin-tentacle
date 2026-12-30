"""Provider VOD (movies and series episodes) served through Tentacle.

Why: a `.strm` that points straight at the provider opens a connection
Tentacle never sees. On an account that tolerates one or two connections,
a movie started on the TV makes the provider answer the recording that is
already running with HTTP 509 -- the most common way a recording was cut
into pieces on the system this was written for. Played through here, a
title takes a "vod" lease from the same broker as live TV (routers.livetv:
a recording outranks it, a viewer outranks it), the account's credentials
never leave the server, and a dropped upstream is resumed from the byte it
stopped at, which is what a separate resume proxy used to do.

How a client plays a file: ffmpeg opens it with `Range: bytes=0-`, then
seeks are new requests (`Range: bytes=N-`) -- dozens per film, seconds
apart. So the lease belongs to the PLAYBACK, keyed by the token, and is
kept for as long as requests keep coming (`vod_lease_idle_seconds` after
the last one); a seek reuses it instead of fighting itself for a slot.

The URL is `/api/vod/{movie|series}/{provider}.{stream_id}.{sig}.{ext}`
(services.vod_tokens): public, like the tuner routes, because ffmpeg
presents no session; the signature is what makes it serve only what the
sync wrote. HLS is not involved: Xtream VOD is one file, and that is what
is streamed.

One person watching is one provider connection. Jellyfin pulls a title for
more than the picture: a browser direct-plays the file from its own address
while Jellyfin's ffmpeg extracts its subtitles from Jellyfin's, and that
extraction reads the whole file, for minutes after the player stopped. So a
title's requests share one playback (one connection, time-shared) unless
Jellyfin says more people are watching it than there are playbacks, and a
playback is closed a few seconds after the last Jellyfin session playing it
stopped (`_watch_viewers`). Within a playback the viewer's own requests
come first: a client Jellyfin lists as the session's address (a browser or
TV playing the file itself) takes the connection back whenever it wants
data, and Jellyfin's work for the title reads while the player does not.

A title downloaded to watch offline (Jellyfin's Download through the
plugin, Tentacle's Offline page: the request carries OFFLINE_HEADER) is not
a playback: it is one request, one provider connection on a "download"
lease, the lowest rank. It starts only on a free slot, and when someone
wants to watch, their play takes that slot: the download keeps its client's
connection open, sending nothing, until a slot is free again, then carries
on from the byte it stopped at (`_download_body`). A client that gives up
meanwhile asks again with a Range from where it got to.

Tentacle's own reads of a title ahead of time (its subtitles, read by
services.subtitles: the request carries BACKGROUND_HEADER) work the same
way on a "background" lease, below downloads. They are not tied to anyone
watching: someone starting to play takes the slot, the read waits and
carries on from its byte. A read of the very title someone is watching
doesn't wait for them to stop (#1063: the subtitle they picked came after
the film): it shares their playback as Jellyfin's work for the title
(`_ride`), reading only while the player isn't, and goes back to a slot of
its own when the playback ends.

Both unattended kinds keep to fewer connections than viewers (#996,
routers.livetv `unattended_cap`): the panel's max_connections, else 1. On a
default install they only run while nothing else pulls from the account,
and anyone else opening on it stops them first. A background read that
can't start waits with its request open (ffmpeg's -rw_timeout) rather than
answering 503.
"""
import asyncio
import hmac
import logging
import random
import re
import time
from typing import Optional
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from models.database import Provider, get_db, get_setting
from services import stream_problems, vod_index_cache, vod_tokens
from services.ssrf import check_url, is_safe_url, lan_origin_guard, refusal_text
from services.xtream_client import quote_cred
from routers import livetv
from routers.auth import get_user_from_request
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)
router = APIRouter()

DEFAULT_IDLE_SECONDS = 45.0     # a seek arrives within seconds; a stopped player never does
SWEEP_SECONDS = 10.0
# A request that ends without being superseded by a newer one and without
# reaching the end of its range is a player that went away; its slot is
# released after this grace, not after the idle window.
DISCONNECT_GRACE_SECONDS = 3.0
RECONNECT_ATTEMPTS = 6          # per request, reset by a connection that lasts or delivers
# A connection that delivered this much (or lasted 30 s) resets the reconnect
# budget: the provider cuts every 5-20 s after 60-160 MB, so a film is dozens
# of drops, each one a fresh start.
PROGRESS_RESET_BYTES = 8 << 20
# The first resume after a drop waits this long (then doubling, at most 5 s):
# the provider closes a film's connection every few minutes when several
# streams are open, and a player's buffer covers a second, not ten.
RESUME_FIRST_DELAY = 0.5
# While another request of the same playback waits, the holder keeps the one
# provider connection this long, then hands it over (time-sharing). Well under
# what ffmpeg and Jellyfin wait for data.
QUANTUM_SECONDS = 8.0
# A waiting request takes the connection from a holder that kept it this
# much past its quantum (a paused player blocks the holder's body).
PREEMPT_GRACE_SECONDS = 2.0
CLOSE_SETTLE_SECONDS = 2.0
# While a playback runs, Jellyfin's sessions are asked this often who is
# watching which title. A playback whose viewer has gone (stopped, or moved
# on to the next episode) for VIEWER_GONE_SECONDS is closed: what still pulls
# it then is Jellyfin's own work for the title, not a person.
VIEWER_CHECK_SECONDS = 2.0
VIEWER_GONE_SECONDS = 4.0
# An older answer says nothing about who is watching now.
VIEWERS_FRESH_SECONDS = 15.0
# After a title was closed for having no viewer, a request that carries on
# reading it (a Range past byte 0, nothing of the title running) is refused
# for this long unless Jellyfin shows a viewer again: ffmpeg answers a body
# that ended early by asking for the rest at once (measured, ffmpeg 7.1:
# "Stream ends prematurely", then `Range: bytes=<where it was>-`). A player
# starting the title reads its start first (byte 0), which lifts it.
GONE_REFUSE_SECONDS = 60.0
# How long a Jellyfin item's VOD address is remembered (a relink rewrites it).
ITEM_TITLES_SECONDS = 600.0
# How long a title's redirect target (the provider's edge address its panel
# URL redirects to) is reused before the panel is asked again. Every request
# of a play (Jellyfin's probe, the player's open, each seek) used to pay the
# panel's 302 plus a new edge's DNS and connect: 0.5-0.8 s to first bytes,
# against 0.15 s straight to the edge (measured Oct 2026). A target that
# fails (an expired token: 403/404, a refused or broken connection) is
# forgotten and the panel asked again at once, so a short life is only a
# bound on how stale it can get.
TARGET_SECONDS = 300.0
# Idle connections to the provider are kept this briefly: long enough for the
# next range of the same play, short of a connection the provider might count.
KEEPALIVE_SECONDS = 5.0
# The User-Agent the plugin's subtitle extraction sends (VodSubtitleExtractionPatch):
# Jellyfin's own work for a title, which reads while the player's request does not.
WORK_USER_AGENT = "Tentacle-JellyfinWork"
# Marks a request as a download to watch offline (the plugin's Download hook,
# routers.offline): its own "download" lease, never part of a playback.
OFFLINE_HEADER = "x-tentacle-offline"
# Marks Tentacle's own read of a title (services.subtitles): a "background"
# lease, the lowest rank, never part of a playback.
BACKGROUND_HEADER = "x-tentacle-background"
# How long a download whose slot someone took to watch waits for one to be
# free again (the client's connection stays open meanwhile), and how often
# it asks the broker while it waits.
DOWNLOAD_HOLD_SECONDS = 4 * 3600.0
DOWNLOAD_RETRY_SECONDS = 5.0
# A playback that nobody has asked anything of for this long (its film ended,
# the player closed) gives its slot to a download that waits for one.
DOWNLOAD_RECLAIM_SECONDS = 8.0
_UA_DEFAULT = "TiviMate/4.7.0 (Linux; Android 12)"
_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$")


def vod_enabled(db) -> bool:
    """On unless the admin opted out (`vod_via_tentacle_enabled` "false"):
    an install that never set it, new or upgraded, streams VOD through
    Tentacle. A direct .strm ends the episode when the provider drops the
    connection (Jellyfin's ffmpeg reads the short body as the end of file)."""
    raw = (get_setting(db, "vod_via_tentacle_enabled", "") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def idle_seconds(db) -> float:
    raw = get_setting(db, "vod_lease_idle_seconds", "") or ""
    try:
        return max(5.0, float(raw)) if raw.strip() else DEFAULT_IDLE_SECONDS
    except ValueError:
        return DEFAULT_IDLE_SECONDS


def _leaf_exceptions(exc):
    subs = getattr(exc, "exceptions", None)
    if not subs:
        return [exc]
    return [leaf for sub in subs for leaf in _leaf_exceptions(sub)]


def is_early_range_end(exc) -> bool:
    """Whether `exc` is only the server refusing to finish a body that ended
    below its Content-Length: a VOD range ended on purpose (a seek superseded
    it, the playback was pre-empted, a resume was given up). The provider's
    Content-Length is passed on, so the server raises, and closing the
    connection is exactly what tells that player its range is over (#285).
    h11 says "Too little data for declared Content-Length"; httptools
    "Response content shorter than Content-Length"."""
    if exc is None:
        return False
    leaves = _leaf_exceptions(exc)
    return all("Too little data for declared Content-Length" in str(e)
               or "Response content shorter than Content-Length" in str(e) for e in leaves)


class EarlyRangeEndFilter(logging.Filter):
    """Drops uvicorn's "Exception in ASGI application" traceback for an early
    range end; the connection still closes (the exception still reaches it)."""

    def filter(self, record):
        exc = record.exc_info[1] if record.exc_info else None
        return not is_early_range_end(exc)


class _VodResponse(StreamingResponse):
    """A streaming response whose cleanup is tied to the RESPONSE, not to
    the generator's `finally` or a background task: when the client hangs
    up, Starlette cancels the send task, and if that lands before the body
    generator was entered neither of those runs -- but this coroutine's
    `finally` always does, cancelled or not."""

    def __init__(self, *args, finish, **kwargs):
        super().__init__(*args, **kwargs)
        self._finish = finish

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._finish()


class _Reader:
    """One request of a playback: Jellyfin's ffmpeg for the playback, a
    subtitle extraction next to it, a second transcode, the range a seek
    left. Only the playback's `holder` has a provider connection (`resp`);
    the others wait, parked, for their turn."""
    __slots__ = ("turn", "resp", "since", "client", "last_chunk", "waiting", "work")

    def __init__(self, client: str = "", work: bool = False):
        self.turn = asyncio.Event()
        self.resp = None
        self.since = 0.0
        self.client = client
        # Marked as Jellyfin's own work (WORK_USER_AGENT): a subtitle extraction.
        self.work = work
        # When it last passed bytes on (loop time): a holder whose player
        # stopped reading (paused, buffer full) passes nothing.
        self.last_chunk = 0.0
        # Asking for the connection right now (opening, or parked and its
        # player wants bytes) -- as opposed to parked while its player is
        # not reading, which wants nothing.
        self.waiting = True


class _Playback:
    """One title being played: its lease and when it was last asked for."""
    __slots__ = ("token", "title", "owner", "client", "lease", "last_used", "started", "idle", "stopped",
                 "active_bodies", "opening", "generation", "upstream", "holder", "waiters",
                 "closing", "open_lock", "size", "content_type", "watched_at")

    def __init__(self, token: str, owner: str, lease, idle: float, client: str = "", title: str = ""):
        self.token = token
        # `movie/<token file>`: the same for every client of the title (token is title@client)
        self.title = title or token.rsplit("@", 1)[0]
        self.owner = owner
        self.client = client
        self.lease = lease
        self.idle = idle
        self.started = self.last_used = asyncio.get_running_loop().time()
        self.stopped = asyncio.Event()
        self.active_bodies = 0
        # Requests between arriving and getting their upstream open. A slot
        # is never released while one is pending: a seek that arrives during
        # the disconnect grace and waits out a 509 on open would otherwise
        # end up streaming on a playback whose lease was given away.
        self.opening = 0
        # The provider response the holder is reading. Closed from outside
        # when another request takes the connection or the slot is taken: a
        # body whose player is paused is blocked sending to the player and
        # would otherwise keep the provider connection open indefinitely.
        self.upstream = None
        # Counts requests; the newest one's number says whether a request
        # that ends was replaced (a seek) or its player went away.
        self.generation = 0
        # One playback, one provider connection, however many requests
        # Jellyfin makes for the title (a subtitle extraction next to the
        # playback, a restart 0.1 s after a stop, two transcodes at once,
        # ffmpeg's seeks): the provider cuts an account that has two open,
        # and counts one that has just closed for a few seconds. The newest
        # request takes the connection; the one it parks waits and goes on
        # from its own byte when its turn comes back (the newer one ends, or
        # has had it for QUANTUM_SECONDS while others wait). Never two
        # opens at once (`open_lock`), and the old connection is closed
        # before the new one opens (`closing`, settle()).
        self.holder = None
        self.waiters = []
        self.closing = set()
        self.open_lock = asyncio.Lock()
        # The file's size and type, from the first open: a HEAD during the
        # playback is answered from them instead of a provider connection.
        self.size = None
        self.content_type = None
        # When Jellyfin last listed a session playing this title (loop time);
        # None until it has.
        self.watched_at = None

    def touch(self):
        self.last_used = asyncio.get_running_loop().time()

    def close_upstream(self, resp) -> None:
        task = asyncio.get_running_loop().create_task(resp.aclose())
        _pending_releases.add(task)
        task.add_done_callback(_pending_releases.discard)
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    async def settle(self) -> None:
        """Let the connections this playback just closed finish closing
        before a new one opens (briefly: a close never waits on the player)."""
        if self.closing:
            await asyncio.wait(set(self.closing), timeout=CLOSE_SETTLE_SECONDS)

    def take(self, reader: "_Reader") -> None:
        """`reader` gets the connection; the holder is parked, its connection closed."""
        cur = self.holder
        if cur is reader:
            return
        if cur is not None:
            if cur.resp is not None:
                self.close_upstream(cur.resp)
                cur.resp = None
            if cur not in self.waiters:
                self.waiters.append(cur)
        if reader in self.waiters:
            self.waiters.remove(reader)
        reader.since = asyncio.get_running_loop().time()
        self.holder = reader
        self.upstream = None
        reader.turn.set()

    def hand_on(self, reader: "_Reader") -> None:
        """`reader` is done (finished, or its player left): the request
        that has waited longest gets the connection, one that is asking for
        it before one whose player is not reading."""
        if reader in self.waiters:
            self.waiters.remove(reader)
        if self.holder is reader:
            self.holder = None
            self.upstream = None
            if self.waiters and not self.stopped.is_set():
                self.take(next((r for r in self.waiters if r.waiting), self.waiters[0]))

    def stop(self, why: str = "a recording or live stream needed its connection slot"):
        """Called by the broker when a recording or viewer takes the slot,
        and when nobody is watching the title any more."""
        if not self.stopped.is_set():
            logger.warning(f"[VOD] {self.owner}: playback stopped — {why}")
            self.stopped.set()
            if self.upstream is not None:
                self.close_upstream(self.upstream)
                self.upstream = None
            if self.holder is not None and self.holder.resp is not None:
                self.close_upstream(self.holder.resp)
                self.holder.resp = None
            for r in list(self.waiters):
                r.turn.set()           # parked requests end instead of waiting for a turn
            # Its slot is gone (the broker moved it to the newcomer), so it is
            # not a playback any more: off the list now, even if its request
            # is still stuck writing to a paused player. The player's next
            # request starts a new playback, which asks for a slot again.
            if _playbacks.get(self.token) is self:
                del _playbacks[self.token]


_playbacks: "dict[str, _Playback]" = {}
_sweeper: "asyncio.Task | None" = None
_viewer_watch: "asyncio.Task | None" = None
# What Jellyfin said last: {"titles": {title: [the address of each session
# playing it]} or None (unknown: no Jellyfin connection, an error), "at":
# loop time}.
_viewers: dict = {"titles": None, "at": 0.0}
# The Jellyfin server to ask, from the settings when a playback starts.
_jellyfin: dict = {"url": "", "key": ""}
# Jellyfin item id -> (monotonic time, the VOD titles its media sources play)
_item_titles: "dict[str, tuple]" = {}
# title -> loop time it was closed for having no viewer (GONE_REFUSE_SECONDS)
_gone: "dict[str, float]" = {}
_pending_releases: "set[asyncio.Task]" = set()
# Kept indexes being written to disk (services.vod_index_cache).
_index_writes: "set[asyncio.Task]" = set()
# provider URL of a title -> (its redirect target, monotonic time it expires)
_targets: "dict[str, tuple]" = {}
# The one provider client (connection pool) VOD requests share: (event loop,
# client factory, client). Per loop, because a client's connections belong to
# the loop that opened them.
_shared: dict = {"loop": None, "factory": None, "client": None}


def _client() -> httpx.AsyncClient:
    """The pooled client every VOD request uses (keep-alive to the provider,
    no new client and TLS/DNS per seek). It never follows redirects itself:
    _open does, re-validating each hop. Pooling adds no connection: a
    playback still has at most one open (open_lock, settle), and a body cut
    off mid-way closes its connection rather than returning it to the pool."""
    loop = asyncio.get_running_loop()
    factory = httpx.AsyncClient
    if _shared["client"] is None or _shared["loop"] is not loop or _shared["factory"] is not factory:
        _shared["client"] = factory(
            follow_redirects=False,
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=4,
                                keepalive_expiry=KEEPALIVE_SECONDS))
        _shared["loop"], _shared["factory"] = loop, factory
    return _shared["client"]


def _cached_target(url: str) -> Optional[str]:
    hit = _targets.get(url)
    if hit is None:
        return None
    if time.monotonic() >= hit[1]:
        del _targets[url]
        return None
    return hit[0]


def _remember_target(url: str, target: str) -> None:
    if len(_targets) > 1000:
        _targets.clear()
    _targets[url] = (target, time.monotonic() + TARGET_SECONDS)


def _forget_target(url: str) -> None:
    _targets.pop(url, None)


def _release(pb: _Playback):
    if _playbacks.get(pb.token) is pb:
        del _playbacks[pb.token]
    livetv._stream_slots.release_lease(pb.lease)
    logger.info(f"[VOD] {pb.owner}: playback ended, slot released")


def _release_soon(pb: _Playback, generation: int) -> None:
    """The player left mid-request: give the slot back after a short grace,
    unless a newer request (a seek that arrived late) has claimed it."""
    async def later():
        await asyncio.sleep(DISCONNECT_GRACE_SECONDS)
        if _playbacks.get(pb.token) is pb and pb.generation == generation \
                and pb.active_bodies == 0 and pb.opening == 0:
            logger.info(f"[VOD] {pb.owner}: the player went away")
            _release(pb)
    task = asyncio.get_running_loop().create_task(later())
    _pending_releases.add(task)
    task.add_done_callback(_pending_releases.discard)


def _sweep_once(now: float) -> int:
    """Release playbacks that were stopped, or that nobody asked for lately."""
    n = 0
    for pb in list(_playbacks.values()):
        if pb.active_bodies or pb.opening:
            continue
        if pb.stopped.is_set() or now - pb.last_used > pb.idle:
            _release(pb)
            n += 1
    return n


async def _sweep():
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        try:
            _sweep_once(asyncio.get_running_loop().time())
        except Exception as e:   # the sweeper must outlive any one bad entry
            logger.error(f"[VOD] sweep failed: {e}")


def _ensure_sweeper():
    global _sweeper, _viewer_watch
    if _sweeper is None or _sweeper.done():
        _sweeper = asyncio.get_running_loop().create_task(_sweep())
    if _viewer_watch is None or _viewer_watch.done():
        _viewer_watch = asyncio.get_running_loop().create_task(_watch_viewers())


def _address(endpoint) -> str:
    """A session's RemoteEndPoint as a request's client address."""
    text = str(endpoint or "").strip()
    return text[7:] if text.lower().startswith("::ffff:") else text


def _jellyfin_watched_titles(url: str, key: str) -> Optional[dict]:
    """{title: [the address of each Jellyfin session playing it]} for the
    Tentacle VOD titles being played now; None when Jellyfin can't say (not
    set up, not answering). Blocking: run in a worker thread."""
    if not url or not key:
        return None
    import requests
    headers = jf_headers(key)
    try:
        r = requests.get(f"{url}/Sessions", params={"activeWithinSeconds": 960}, headers=headers, timeout=5)
        r.raise_for_status()
        playing = [(str(s["NowPlayingItem"]["Id"]), _address(s.get("RemoteEndPoint"))) for s in r.json()
                   if isinstance(s, dict) and (s.get("NowPlayingItem") or {}).get("Id")]
        ids = [i for i, _ in playing]
        now = time.monotonic()
        missing = sorted({i for i in ids if i not in _item_titles
                          or now - _item_titles[i][0] > ITEM_TITLES_SECONDS})
        if missing:
            # A session's item carries no media sources; the item's do (its .strm address).
            r = requests.get(f"{url}/Items", params={"Ids": ",".join(missing), "Fields": "MediaSources"},
                             headers=headers, timeout=10)
            r.raise_for_status()
            found = {str(it.get("Id")): frozenset(t for ms in (it.get("MediaSources") or [])
                                                  if (t := vod_tokens.title_in_url(ms.get("Path") or "")))
                     for it in r.json().get("Items") or []}
            if len(_item_titles) > 5000:
                _item_titles.clear()
            for i in missing:
                _item_titles[i] = (now, found.get(i, frozenset()))
        watched: dict = {}
        for i, address in playing:
            for title in _item_titles.get(i, (0, frozenset()))[1]:
                watched.setdefault(title, []).append(address)
        return watched
    except Exception as e:
        # The error type only: a requests error's text can carry the address.
        logger.info(f"[VOD] Jellyfin sessions unknown ({type(e).__name__}): playbacks are left running")
        return None


def _fresh_viewers() -> Optional[dict]:
    titles, at = _viewers["titles"], _viewers["at"]
    if titles is None or asyncio.get_running_loop().time() - at > VIEWERS_FRESH_SECONDS:
        return None
    return titles


def _viewer_count(title: str) -> Optional[int]:
    """How many Jellyfin sessions are playing `title`, per the last fresh
    answer; None when unknown."""
    titles = _fresh_viewers()
    return None if titles is None else len(titles.get(title) or ())


def _is_viewer(title: str, client: str) -> bool:
    """Whether requests from `client` are the viewer's own: Jellyfin lists a
    session playing `title` from that address (a browser or TV playing the
    file itself). Jellyfin's ffmpeg comes from Jellyfin's address."""
    titles = _fresh_viewers()
    return bool(titles and client and client in (titles.get(title) or ()))


def _first(pb: "_Playback", reader: "_Reader") -> bool:
    """Whether `reader` comes before Jellyfin's work for the title: the
    viewer's own request (_is_viewer) or, while a request marked as that work
    shares the playback, any request that is not marked -- Jellyfin's
    transcode for a player that does not read the file itself (a TV app),
    which comes from Jellyfin's address like the extraction does."""
    if _is_viewer(pb.title, reader.client):
        return True
    return not reader.work and any(r.work for r in [pb.holder, *pb.waiters] if r is not None)


def _next_turn(pb: "_Playback", holder: "_Reader", now: float) -> "Optional[_Reader]":
    """Who the holder hands the connection to now, if anyone: a viewer that
    wants data at once when the holder is Jellyfin's own work; otherwise the
    longest waiting after a quantum -- but a viewer that keeps reading is
    never timed out for Jellyfin's work (that reads while the player doesn't)."""
    if not pb.waiters:
        return None
    holder_is_viewer = _first(pb, holder)
    viewers = [r for r in pb.waiters if r.waiting and _first(pb, r)]
    if viewers and not holder_is_viewer:
        return viewers[0]
    if now - holder.since < QUANTUM_SECONDS:
        return None
    if holder_is_viewer:
        return viewers[0] if viewers else None
    return pb.waiters[0]


def _enforce_viewers(titles: Optional[dict], now: float) -> int:
    """Close the playbacks whose Jellyfin viewer has gone. A playback no
    session has played yet is left alone (the player reports playing only
    after Jellyfin probed and started the title, and a client that never
    reports is still a person), and so is everything while Jellyfin can't say."""
    if titles is None:
        return 0
    n = 0
    for pb in list(_playbacks.values()):
        if pb.stopped.is_set():
            continue
        if titles.get(pb.title):
            pb.watched_at = now
        elif pb.watched_at is not None and now - pb.watched_at >= VIEWER_GONE_SECONDS:
            pb.stop("nobody is watching it in Jellyfin any more (what still read it was Jellyfin's own "
                    "work for the title, such as a subtitle extraction)")
            _release(pb)
            _gone[pb.title] = now
            n += 1
    return n


async def _watch_viewers():
    """While any playback runs: ask Jellyfin who is watching, close what
    nobody watches any more."""
    loop = asyncio.get_running_loop()
    while _playbacks:
        try:
            titles = None
            if _jellyfin["url"] and _jellyfin["key"]:
                titles = await asyncio.to_thread(_jellyfin_watched_titles, _jellyfin["url"], _jellyfin["key"])
            now = loop.time()
            _viewers["titles"], _viewers["at"] = titles, now
            _enforce_viewers(titles, now)
        except Exception as e:   # the watch must outlive any one bad answer
            logger.error(f"[VOD] viewer check failed: {e}")
        await asyncio.sleep(VIEWER_CHECK_SECONDS)


def _refuse_continuation(title: str, start: int) -> bool:
    """Whether this request is Jellyfin's own work coming back for a title
    that was closed for having no viewer: it carries on from past byte 0,
    nothing of the title runs, and Jellyfin shows nobody watching it."""
    gone = _gone.get(title)
    if gone is None:
        return False
    loop = asyncio.get_running_loop()
    if loop.time() - gone > GONE_REFUSE_SECONDS or start == 0:
        del _gone[title]                # a player (re)starting the title reads its start first
        return False
    if any(pb.title == title and not pb.stopped.is_set() for pb in _playbacks.values()):
        return False
    viewers = _viewer_count(title)
    if viewers:
        del _gone[title]
    return viewers == 0


def _shared_playback(title: str, token: str) -> "Optional[_Playback]":
    """The running playback a request for `title` from this client joins:
    its own, else another client's of the same title while Jellyfin shows
    no more people watching the title than there are playbacks of it (the
    browser that direct-plays a film and Jellyfin's subtitle extraction of
    it are one person, one connection). Unknown viewers: per client, as before."""
    own = _playbacks.get(token)
    if own is not None and not own.stopped.is_set():
        return own
    others = [pb for pb in _playbacks.values() if pb.title == title and not pb.stopped.is_set()]
    if not others:
        return None
    viewers = _viewer_count(title)
    if viewers is None or viewers > len(others):
        return None
    return max(others, key=lambda pb: pb.last_used)


async def _playback_for(db, title: str, owner: str, client: str = "") -> _Playback:
    token = f"{title}@{client}"
    pb = _shared_playback(title, token)
    if pb is not None:
        pb.touch()
        return pb
    await _refuse_if_account_off(owner)
    _jellyfin["url"] = (get_setting(db, "jellyfin_url", "") or "").rstrip("/")
    _jellyfin["key"] = get_setting(db, "jellyfin_api_key", "") or ""
    limit = livetv.overall_stream_limit(db)
    # owner is vod:<kind>:<provider id>:<stream id> (_resolve)
    try:
        provider_id = int(owner.split(":")[2])
    except (IndexError, ValueError):
        provider_id = None
    provider = db.get(livetv.Provider, provider_id) if provider_id is not None else None
    provider_limit = livetv.provider_stream_limit(db, provider) if provider is not None else 0
    livetv._stream_slots.set_protect(livetv._protect_recordings(db))
    try:
        lease = await livetv._stream_slots.acquire_lease(limit, livetv._SLOT_WAIT_SECONDS, "vod", owner,
                                                         provider_id=provider.id if provider else None,
                                                         provider_limit=provider_limit,
                                                         account=livetv._account_key(provider))
    except livetv.RecordingProtected:
        stream_problems.note(owner, "busy", provider_id, by="recording")
        raise HTTPException(503, livetv.PROTECTED_REFUSAL_DETAIL)
    if lease is None:
        stream_problems.note(owner, "busy", provider_id,
                             by=stream_problems.busy_by(provider_id, livetv._stream_slots.leases))
        livetv._stream_slots.refused += 1
        logger.warning(f"[VOD] {owner}: refused — at capacity ({limit}) and every slot is held by "
                       f"a recording or live stream")
        raise HTTPException(503, "The provider is busy: a recording or live stream has the connection. "
                                 "Try again in a minute.")
    existing = _shared_playback(title, token)
    if existing is not None:
        # A concurrent first request for the same title got there while we
        # waited for the slot: one playback, one lease -- give this one back.
        livetv._stream_slots.release_lease(lease)
        existing.touch()
        return existing
    pb = _Playback(token, owner, lease, idle_seconds(db), client, title)
    lease.on_preempt = pb.stop
    _playbacks[token] = pb
    _ensure_sweeper()
    return pb


_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(?:\d+|\*)$")


def _content_range(header: Optional[str]) -> tuple:
    """(first, last) byte of a 206's Content-Range; (None, None) otherwise."""
    m = _CONTENT_RANGE_RE.match((header or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def _range_bounds(range_header: Optional[str]) -> tuple:
    """(start, end) of a `bytes=start-[end]` header; (0, None) otherwise."""
    m = _RANGE_RE.match((range_header or "").strip())
    if not m:
        return 0, None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def _range_start(range_header: Optional[str]) -> int:
    return _range_bounds(range_header)[0]


def _made_progress(since_open: int, seconds: float) -> bool:
    """Whether a connection that ended had served the player, so the next drop
    starts a new budget of attempts. One that sent nothing never does: it is
    given up by the read timeout, which is itself as long as "it lasted", and
    a provider that accepts and then says nothing was asked for ever, its
    connection slot held for as long as the player waited."""
    return since_open >= PROGRESS_RESET_BYTES or (since_open > 0 and seconds >= 30.0)


# A page is never the film: a real file sent with a wrong type is still big.
_PAGE_MAX_BYTES = 1 << 20


def _not_the_file(resp: httpx.Response, method: str = "GET") -> Optional[str]:
    """Why a 200/206 answer is not the video, or None when it may be. A
    provider whose file is gone but still listed answers 200 `text/html`
    with an empty body (#1011); passed on, the player's ffmpeg fails with
    "Invalid data found when processing input" and the TV app retries for
    minutes. An HTML answer counts unless its size says it is a real file."""
    if resp.status_code not in (200, 206):
        return None
    length = (resp.headers.get("content-length") or "").strip()
    if method == "GET" and length == "0":
        return f"answered {resp.status_code} with no body"
    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype not in ("text/html", "application/xhtml+xml"):
        return None
    total = _SIZE_RE.search(resp.headers.get("content-range") or "")
    size = int(total.group(1)) if total else (int(length) if length.isdigit() else None)
    if size is not None and size >= _PAGE_MAX_BYTES:
        return None
    return f"answered {resp.status_code} {ctype}, " + (f"{size} bytes" if size is not None else "no length")


async def _open(client: httpx.AsyncClient, method: str, url: str, headers: dict, guard) -> httpx.Response:
    """One request, redirects followed by hand and re-validated (services.ssrf).
    The title's last redirect target is tried first (TARGET_SECONDS); one that
    does not answer 200/206 is forgotten and the panel asked again, in the same
    call (one connection at a time: the failed answer is closed first)."""
    target = _cached_target(url)
    if target is not None:
        try:
            resp = await client.send(client.build_request(method, target, headers=headers), stream=True)
            if resp.status_code in (200, 206) and _not_the_file(resp, method) is None:
                return resp
            await resp.aclose()
        except httpx.TransportError:
            pass
        _forget_target(url)
    current = url
    for _ in range(livetv._MAX_STREAM_REDIRECTS):
        req = client.build_request(method, current, headers=headers)
        resp = await client.send(req, stream=True)
        if resp.status_code not in (301, 302, 303, 307, 308):
            if current != url and resp.status_code in (200, 206) and _not_the_file(resp, method) is None:
                _remember_target(url, current)
            return resp
        location = resp.headers.get("location")
        await resp.aclose()
        if not location:
            raise HTTPException(502, "Redirect without Location header")
        current = urljoin(current, location)
        stem = _placeholder_stem(current)
        if stem:
            raise _Placeholder(stem)
        # The guard resolves DNS with a blocking getaddrinfo: off the event
        # loop, so a resolver that hangs doesn't freeze every stream (#464).
        # A name that didn't resolve is asked again before giving up.
        allowed, why = await check_url(guard, current)
        if not allowed:
            logger.warning(f"[VOD] Blocked redirect ({why or 'non-public host'}): {current}")
            raise HTTPException(502, refusal_text(why, "Stream redirect"))
    raise HTTPException(502, "Too many redirects")


class _Placeholder(httpx.TransportError):
    """The provider sent the request on to its "unavailable" clip (black.ts,
    user_connections_exhausted.mp4 ...) instead of the title: waited out like
    a refusal (an "account expired" one is final), never played as the film.
    `stem` names the clip."""

    def __init__(self, stem: str):
        super().__init__(f"the provider sent its \"{stem}\" clip")
        self.stem = stem


def _placeholder_stem(url: str) -> str:
    stem = urlsplit(url).path.rsplit("/", 1)[-1].lower().rpartition(".")[0]
    return stem if stem in livetv._PLACEHOLDER_STEMS else ""


def _is_placeholder(url: str) -> bool:
    return bool(_placeholder_stem(url))


# The database engine the relay's requests use: the account check after a
# provider's clip runs inside a playback's body, when the request's own
# session may be closed (_refuse_if_account_off).
_bind: dict = {"engine": None}


def _remember_bind(db) -> None:
    try:
        _bind["engine"] = db.get_bind()
    except Exception:
        pass


async def _refuse_if_account_off(owner: str, force: bool = False) -> None:
    """503 at once, with the reason noted (services/stream_problems), when
    the title's provider account is known to be expired or off: no
    connection, no 20 s of retries."""
    pid = stream_problems.provider_of(owner)
    try:
        block, _ = await asyncio.to_thread(stream_problems.account_block_for, _bind["engine"], pid, force, owner)
    except Exception as e:
        logger.info(f"[VOD] {owner}: account check skipped ({type(e).__name__})")
        return
    if block:
        stream_problems.note(owner, block["reason"], pid, **{k: v for k, v in block.items() if k != "reason"})
        logger.warning(f"[VOD] {owner}: refused at once, the provider account can't stream "
                       f"({block['reason']}{' ' + block['date'] if block.get('date') else ''})")
        raise HTTPException(503, stream_problems.wording(block)["text"])


# What a title that was playing a moment ago can answer for a few seconds
# without being gone (a panel restarting, an address block, its clip).
_ODD_ON_RESUME = {401, 403, 404, 410}


def _worth_waiting(resp: httpx.Response, resuming: bool, asked: int) -> Optional[str]:
    """Why this answer is not the title's now but may be in a moment, or None.
    Any 5xx and 407 (livetv._raw_retryable, as for channels). `resuming`: the
    title's bytes came a moment ago, so "no such file" or a page is waited
    out too. `asked`: the byte the request starts at."""
    status = resp.status_code
    if livetv._raw_retryable(status):
        return f"HTTP {status}"
    if not resuming:
        return None
    if status in _ODD_ON_RESUME:
        return f"HTTP {status}"
    if status == 416:
        total = _SIZE_RE.search(resp.headers.get("content-range") or "")
        # Asked for what follows the last byte: that is the end of the file,
        # when the provider had declared it longer. A shorter one is not ours.
        return "HTTP 416 for another file" if total and int(total.group(1)) < asked else None
    return _not_the_file(resp)


def _note_dead(owner: str) -> None:
    """Tell stream health (in a worker thread: it reads .strm files)."""
    try:
        _, kind, pid, sid = owner.split(":")
        from services import stream_health
        asyncio.get_running_loop().run_in_executor(None, stream_health.note_dead_at_play, int(pid), kind, int(sid))
    except (ValueError, RuntimeError):
        pass


async def _open_with_retry(client, method, url, headers, guard, owner: str, player_left=None,
                           stopped=None, resuming: bool = False) -> httpx.Response:
    """Open, waiting out a provider that is momentarily refusing (429/509,
    5xx, timeouts) on the live path's terms: a growing delay, a bounded
    budget. Anything else is final, except for a title that is `resuming`
    after a drop (_worth_waiting). `player_left` (async, -> bool) stops the
    waiting when the request's client has gone: Starlette does not cancel a
    handler on disconnect, and a slot must not be held for a player that is
    no longer there."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    backoff = 1.0
    pid = stream_problems.provider_of(owner)
    noted = False           # a reason was noted on this open (services/stream_problems)
    asked_account = False
    while True:
        if stopped is not None and stopped():
            raise HTTPException(503, "The connection slot was needed by a recording or live stream")
        try:
            resp = await _open(client, method, url, headers, guard)
            if stopped is not None and stopped():
                await resp.aclose()     # lost the slot while this attempt was in flight
                raise HTTPException(503, "The connection slot was needed by a recording or live stream")
            wait_for = _worth_waiting(resp, resuming, _range_start(headers.get("Range")))
            dead = _not_the_file(resp, method) if wait_for is None else None
            if dead is not None:
                await resp.aclose()
                logger.warning(f"[VOD] provider has no file for {owner} ({dead}): "
                               f"the title is listed but its file is gone")
                _note_dead(owner)
                raise HTTPException(404, "The provider has no file for this title")
            if resp.status_code in (200, 206) and wait_for is None:
                stream_problems.clear(owner)
                return resp
            status = resp.status_code
            await resp.aclose()
            if wait_for is None:
                raise HTTPException(502 if status >= 500 else 404, f"The provider answered {status}")
            reason = wait_for
        except _Placeholder as e:
            reason = str(e)
            if e.stem.endswith("_connections_exhausted"):
                stream_problems.note(owner, "busy", pid, clip=e.stem,
                                     by=stream_problems.busy_by(pid, livetv._stream_slots.leases, owner))
                noted = True
            elif e.stem == "user_account_expired":
                # The provider says it outright: final, on any try
                logger.warning(f"[VOD] {owner}: the provider sent its \"{e.stem}\" clip")
                stream_problems.note(owner, "expired", pid, clip=e.stem)
                if not asked_account:
                    asked_account = True
                    await _refuse_if_account_off(owner, force=True)    # the date, if a check can tell
                raise HTTPException(503, stream_problems.wording({"reason": "expired"})["text"])
            elif not asked_account:
                # A clip that an ended account gets for every title (Dec
                # 2026): one login check (cached) says whether that's it
                asked_account = True
                await _refuse_if_account_off(owner, force=True)
                stream_problems.note(owner, "unavailable", pid, clip=e.stem)
                noted = True
        except httpx.TransportError as e:
            reason = str(e) or type(e).__name__
        waited = loop.time() - started
        if waited + backoff > livetv._OPEN_RETRY_BUDGET:
            logger.error(f"[VOD] {owner}: could not open after {waited:.0f}s: {reason}")
            if not noted:
                stream_problems.note(owner, "unreachable", pid)
            problem = stream_problems.noted(owner) or {"reason": "unreachable"}
            raise HTTPException(503, stream_problems.wording(problem)["text"])
        if stopped is not None and stopped():
            raise HTTPException(503, "The connection slot was needed by a recording or live stream")
        if player_left is not None and await player_left():
            logger.info(f"[VOD] {owner}: the player left while the provider was refusing ({reason})")
            raise HTTPException(503, "The player went away")
        logger.warning(f"[VOD] {owner}: open refused (retry in {backoff:.0f}s, {waited:.0f}s so far): {reason}")
        await asyncio.sleep(backoff * (0.8 + random.random() * 0.4))
        backoff = min(backoff * 2, 5.0)


def _resolve(db, kind: str, token_file: str):
    """The stream's URL, guard, user agent and owner. Resolves DNS (twice)
    with a blocking getaddrinfo: callers run it in a worker thread (#464)."""
    parsed = vod_tokens.parse(kind, token_file)
    # Read, never create: the secret is made by the sync that writes the
    # links. An install that never turned VOD-through-Tentacle on has none,
    # and an anonymous request must not make one.
    secret = (get_setting(db, vod_tokens.SECRET_SETTING, "") or "").strip()
    if not parsed or not secret or not vod_tokens.verify(secret, kind, parsed):
        raise HTTPException(404, "Unknown stream")
    provider = db.query(Provider).filter(Provider.id == parsed["provider_id"]).first()
    # An Xtream provider, or an M3U one whose films are its panel's
    # (services/m3u_source.py keeps that panel's login the same way)
    if not provider or not provider.server_url:
        raise HTTPException(404, "Unknown stream")
    path = "movie" if kind == "movie" else "series"
    login = f"{quote_cred(provider.username)}/{quote_cred(provider.password)}"
    url = f"{provider.server_url.rstrip('/')}/{path}/{login}/{parsed['stream_id']}.{parsed['container']}"
    from services.m3u_source import guard_origin
    guard = lan_origin_guard(guard_origin(provider))
    owner = f"vod:{kind}:{provider.id}:{parsed['stream_id']}"
    return url, guard, (provider.user_agent or _UA_DEFAULT), owner


async def _resolve_checked(db, kind: str, token_file: str):
    """_resolve() off the event loop, then the SSRF check of the provider's
    URL (_resolve itself doesn't check it). A name that did not resolve is
    asked again (check_url) before the play is refused."""
    url, guard, ua, owner = await asyncio.to_thread(_resolve, db, kind, token_file)
    _remember_bind(db)
    allowed, why = await check_url(guard, url)
    if not allowed:
        logger.warning(f"[VOD] Blocked stream URL ({why or 'non-public host'})")
        raise HTTPException(502, refusal_text(why))
    return url, guard, ua, owner


class _DirectLink(BaseModel):
    url: str


_DIRECT_RE = re.compile(r"^(https?://[^/]+(?:/[^?#]*?)?)/(movie|series)/([^/]+)/([^/]+)/(\d+)\.([A-Za-z0-9]+)$")


def relay_path_for(db, url: str) -> Optional[str]:
    """The relay's path (`/api/vod/{kind}/{token}.{ext}`) for a .strm that
    points straight at a provider (`{server}/{movie|series}/{user}/{pass}/
    {id}.{ext}`), or None when it is not one of this install's providers'.
    Its account's login must be in the address: whoever has it could open
    the title at the provider anyway; through here it counts and gives way."""
    from urllib.parse import unquote, urlsplit
    m = _DIRECT_RE.match((url or "").strip())
    if not m:
        return None
    base, kind, user, password, stream_id, ext = m.groups()
    host = (urlsplit(base).hostname or "").lower()
    for provider in db.query(Provider).filter(Provider.server_url.isnot(None)).all():
        if (urlsplit(provider.server_url).hostname or "").lower() != host:
            continue
        if (hmac.compare_digest(unquote(user).encode(), (provider.username or "").encode())
                and hmac.compare_digest(unquote(password).encode(), (provider.password or "").encode())):
            secret = vod_tokens.token_secret(db)
            token = vod_tokens.mint(secret, provider.id, kind, int(stream_id), ext.lower())
            return f"/api/vod/{kind}/{token}.{ext.lower()}"
    return None


@router.post("/api/vod/link", dependencies=[Depends(get_user_from_request)])
def vod_link(body: _DirectLink, db: Session = Depends(get_db)):
    """For the plugin's Download hook: a .strm with a provider's own address
    is downloaded through the relay instead (relay_path_for). Only for a
    signed-in caller (the plugin forwards the downloader's Jellyfin token as
    ?api_key=): open to anyone, it would tell whether a guessed provider
    login is right and hand out a relay address on the household's account."""
    path = relay_path_for(db, body.url)
    if path is None:
        raise HTTPException(404, "Not a provider address Tentacle knows")
    return {"path": path}


@router.get("/api/stream/problem")
async def stream_problem(item: str = "", user=Depends(get_user_from_request), db: Session = Depends(get_db)):
    """Why a Jellyfin item's stream can't open, in plain words, for the
    clients to show instead of a dead spinner (services/stream_problems):
    {"problem": {"reason", "title", "text"}} or {"problem": null} when
    nothing is known. An admin's words name the provider and what to do."""
    problem = await asyncio.to_thread(stream_problems.explain, db, item, bool(getattr(user, "is_admin", False)),
                                      getattr(user, "jellyfin_user_id", "") or "")
    return {"problem": problem}


@router.head("/api/vod/{kind}/{token_file}")
async def vod_head(kind: str, token_file: str, request: Request, db: Session = Depends(get_db)):
    """Headers only; no lease -- a probe, not a play. Still a provider
    connection, so with recording protection on it is refused while a
    recording runs, like a play would be. During a playback of the title
    from the same client it is answered from what the playback already
    knows: a second connection is what makes the provider cut the first."""
    url, guard, ua, owner = await _resolve_checked(db, kind, token_file)
    who = request.client.host if request is not None and request.client else "unknown"
    pb = _shared_playback(f"{kind}/{token_file}", f"{kind}/{token_file}@{who}")
    if pb is not None and pb.size is not None:
        pb.touch()
        return Response(status_code=200, headers={"content-length": str(pb.size), "accept-ranges": "bytes",
                                                  "content-type": pb.content_type or "video/mp4"})
    slots = livetv._stream_slots
    slots.set_protect(livetv._protect_recordings(db))
    if slots.protect:
        try:
            head_pid = int(owner.split(":")[2])      # vod:<kind>:<provider id>:<stream id>
        except (IndexError, ValueError):
            head_pid = None
        head_provider = db.get(livetv.Provider, head_pid) if head_pid is not None else None
        head_account = livetv._account_key(head_provider)
    if slots.protect and slots.holds(head_pid, head_account):
        try:
            slots._refuse_protected("vod", f"{owner} (HEAD)")
        except livetv.RecordingProtected:
            raise HTTPException(503, livetv.PROTECTED_REFUSAL_DETAIL)
    await _refuse_if_account_off(owner)
    client = _client()
    try:
        resp = await _open(client, "HEAD", url, {"User-Agent": ua}, guard)
        try:
            dead = _not_the_file(resp, "HEAD")
            if dead is not None:
                logger.warning(f"[VOD] provider has no file for {owner} ({dead}): "
                               f"the title is listed but its file is gone")
                _note_dead(owner)
                return Response(status_code=404)
            passthrough = {k: v for k, v in resp.headers.items()
                           if k.lower() in ("content-length", "content-range", "accept-ranges", "content-type")}
            return Response(status_code=resp.status_code, headers=passthrough)
        finally:
            await resp.aclose()
    except _Placeholder as e:
        logger.warning(f"[VOD] {owner} (HEAD): {e}")
        pid = stream_problems.provider_of(owner)
        if e.stem.endswith("_connections_exhausted"):
            # The account's connection is in use: no login next to it (#709)
            stream_problems.note(owner, "busy", pid, clip=e.stem,
                                 by=stream_problems.busy_by(pid, livetv._stream_slots.leases, owner))
        elif e.stem == "user_account_expired":
            stream_problems.note(owner, "expired", pid, clip=e.stem)
        else:
            await _refuse_if_account_off(owner, force=True)
            stream_problems.note(owner, "unavailable", pid, clip=e.stem)
        raise HTTPException(503, stream_problems.wording(stream_problems.noted(owner) or {})["text"])
    except httpx.HTTPError as e:
        # The error type only: an httpx error's text can carry the request
        # URL, whose path holds the provider account.
        raise HTTPException(502, f"The provider did not answer: {type(e).__name__}")


_SIZE_RE = re.compile(r"/(\d+)\s*$")


async def _wait_turn(pb: _Playback, reader: _Reader) -> bool:
    """Wait, parked, until `reader` holds the playback's connection again.
    A holder that keeps it past its quantum (a paused player blocks its body
    where it cannot notice) is parked from here. False once the playback was
    stopped."""
    loop = asyncio.get_running_loop()
    while pb.holder is not reader:
        if pb.stopped.is_set():
            return False
        reader.turn.clear()
        holder = pb.holder
        me_viewer = _first(pb, reader)
        holder_viewer = holder is not None and _first(pb, holder)
        # Between a viewer and Jellyfin's work, the one waiting looks again
        # soon: a viewer to take over from a holder that cannot hand over (its
        # consumer stopped reading), Jellyfin's work to read while the viewer's
        # player is not reading.
        wait = PREEMPT_GRACE_SECONDS if holder is not None and me_viewer != holder_viewer \
            else QUANTUM_SECONDS + PREEMPT_GRACE_SECONDS
        try:
            await asyncio.wait_for(reader.turn.wait(), wait)
        except asyncio.TimeoutError:
            async with pb.open_lock:
                holder = pb.holder
                if holder is reader or pb.stopped.is_set():
                    continue
                now = loop.time()
                if holder is None:
                    pb.take(reader)
                elif _first(pb, holder) and not _first(pb, reader):
                    # The viewer's player has stopped reading for a while (or
                    # was handed the connection and has not asked for it):
                    # read meanwhile. Not while it is (re)opening its connection.
                    idle = now - max(holder.last_chunk, holder.since) >= PREEMPT_GRACE_SECONDS
                    if idle and (holder.resp is not None or not holder.waiting):
                        pb.take(reader)
                elif _first(pb, reader) and not _first(pb, holder):
                    pb.take(reader)         # Jellyfin's work did not hand over: its consumer is stuck
                elif now - holder.since >= QUANTUM_SECONDS:
                    pb.take(reader)
    return not pb.stopped.is_set()


async def _open_first(pb: _Playback, reader: _Reader, client, url, headers, guard, owner, player_left,
                      start, end, title, kept):
    """Open a request's provider connection (parking the request that held
    it) and work out what the response says: (resp, headers to pass on,
    content type, status, first byte, last byte asked for, last byte the
    body carries, the Tap that keeps the film's moov from it)."""
    pb.opening += 1
    try:
        async with pb.open_lock:
            # The request that holds the connection (the range a seek left, a
            # subtitle extraction, a stopped transcode) is parked and its
            # connection closed BEFORE this one opens.
            pb.take(reader)
            await pb.settle()
            resp = await _open_with_retry(client, "GET", url, headers, guard, owner, player_left=player_left,
                                          stopped=pb.stopped.is_set)
            reader.resp = resp
            reader.since = asyncio.get_running_loop().time()
            reader.waiting = False
            pb.upstream = resp
    except BaseException:
        pb.opening -= 1
        pb.hand_on(reader)
        # The player has gone (or the provider refused for good): nothing is
        # streaming for this playback, so give the slot back now instead of
        # holding it for the idle window.
        if pb.active_bodies == 0 and pb.opening == 0:
            _release(pb)
        raise
    pb.opening -= 1
    passthrough = {k: v for k, v in resp.headers.items()
                   if k.lower() in ("content-length", "content-range", "accept-ranges")}
    content_type = resp.headers.get("content-type") or "video/mp4"
    status = resp.status_code
    # Where the bytes we forward actually start and end is what the PROVIDER
    # says (a 206's Content-Range), not what the client asked for: a suffix
    # range (`bytes=-500`) has no start until the provider names it, and a
    # provider that answers a Range request with 200 is sending byte 0 and
    # cannot be asked to resume from anywhere.
    # Either way the byte a drop stopped at is known, so a drop is always
    # resumed with a Range request; only a 206 that starts at exactly that
    # byte is spliced in (a provider that ignores ranges ends the body
    # instead of replaying bytes the player already has). The provider
    # behind this answers a request from byte 0 with a 200 that names no
    # Accept-Ranges, then serves `bytes=N-` with a 206: such a film used to
    # "give up" at its first drop, every few minutes with several streams open.
    length = resp.headers.get("content-length", "")
    if status == 206:
        cr_start, cr_end = _content_range(resp.headers.get("content-range"))
        start = cr_start if cr_start is not None else start
        end = cr_end if cr_end is not None else end
        m = _SIZE_RE.search(resp.headers.get("content-range") or "")
        if m:
            pb.size = int(m.group(1))
    else:
        asked_from_zero = "Range" in headers and start == 0 and end is None
        start, end = 0, None
        if length.isdigit():
            pb.size = int(length)
        # The same provider names its Accept-Ranges as the file's span
        # ("0-3414635241"), no unit. A browser playing the film through
        # Jellyfin's /Videos/{id}/stream?static=true (which passes both on
        # as they are) takes that first answer for a file it cannot seek
        # in: seekable 0-0, and a seek restarts the film. The 200 holds
        # exactly what `bytes=0-` asked for, so it goes out as that 206.
        if asked_from_zero and pb.size:
            status = 206
            passthrough = {k: v for k, v in passthrough.items() if k.lower() != "content-range"}
            passthrough["content-range"] = f"bytes 0-{pb.size - 1}/{pb.size}"
    # Ranges work (a drop is resumed with one): say so in the unit HTTP
    # knows, unless the provider says it has none.
    said = next((v for k, v in passthrough.items() if k.lower() == "accept-ranges"), "")
    if said.strip().lower() != "none":
        passthrough = {k: v for k, v in passthrough.items() if k.lower() != "accept-ranges"}
        passthrough["accept-ranges"] = "bytes"
    pb.content_type = content_type
    # The last byte the provider said this body carries: a body that ends
    # cleanly before it is a drop, not the end of the file.
    last = end
    if last is None and length.isdigit():
        last = start + int(length) - 1
    if kept is not None and pb.size is not None and pb.size != kept.size:
        await asyncio.to_thread(vod_index_cache.forget, title)     # the file changed
    tap = vod_index_cache.Tap(title, start, pb.size, content_type) if kept is None else None
    return resp, passthrough, content_type, status, start, end, last, tap


@router.get("/api/vod/{kind}/{token_file}")
async def vod_stream(kind: str, token_file: str, request: Request, db: Session = Depends(get_db)):
    """Stream one provider file through Tentacle: byte ranges passed through
    (so seeking works), resumed from where it stopped if the upstream drops
    or ends short, counted and ranked against live TV and recordings, and
    one provider connection per playback however many requests share it."""
    url, guard, ua, owner = await _resolve_checked(db, kind, token_file)
    if request.headers.get(OFFLINE_HEADER) == "1" or request.headers.get(BACKGROUND_HEADER):
        await _refuse_if_account_off(owner)
    if request.headers.get(OFFLINE_HEADER) == "1":
        return await _download(db, request, kind, token_file, url, guard, ua, owner)
    if request.headers.get(BACKGROUND_HEADER):
        return await _download(db, request, kind, token_file, url, guard, ua, owner, lease_kind="background")
    # One playback per title per PERSON: two TVs on the same film are two
    # playbacks (two provider connections, two slots), not one that they
    # keep taking from each other; a second client of a title only one
    # person watches (Jellyfin's subtitle extraction next to a browser that
    # plays the file itself) joins the playback (_shared_playback).
    who = request.client.host if request.client else "unknown"
    range_header = request.headers.get("range")
    start, end = _range_bounds(range_header)
    if _refuse_continuation(f"{kind}/{token_file}", start):
        logger.info(f"[VOD] {owner}: refused a pull from byte {start} of a title nobody watches any more "
                    f"(Jellyfin's own work coming back for the rest, such as a subtitle extraction)")
        raise HTTPException(503, "Nobody is watching this title any more")
    title = f"{kind}/{token_file}"
    # The film's moov, when an earlier play kept it (services.vod_index_cache):
    # a request that starts inside it gets those bytes from here, and only
    # the rest (if it asks for more) from the provider.
    kept = None
    if vod_index_cache.applies(title) and (range_header is None or _RANGE_RE.match(range_header.strip())):
        kept = await asyncio.to_thread(vod_index_cache.lookup, title)
    pb = await _playback_for(db, title, owner, who)
    headers = {"User-Agent": ua}
    if range_header:
        headers["Range"] = range_header
    client = _client()
    index = None
    if kept is not None and kept.start <= start < kept.end and (end is None or start <= end):
        index = kept
        end = min(end, kept.size - 1) if end is not None else kept.size - 1

    async def player_left() -> bool:
        try:
            return await request.is_disconnected()
        except RuntimeError:            # no receive channel (a test, or an unusual server)
            return False

    reader = _Reader(who, work=(request.headers.get("user-agent") or "").startswith(WORK_USER_AGENT))
    if index is not None:
        resp = None
        cached_to = min(index.end, end + 1)
        if cached_to <= end:
            # The rest comes from the provider: this request takes the
            # connection now (a newer request parks the one before it), and
            # the rest is opened while the kept bytes go out.
            async with pb.open_lock:
                pb.take(reader)
        status = 206 if range_header else 200
        passthrough = {"content-length": str(end - start + 1), "accept-ranges": "bytes"}
        if status == 206:
            passthrough["content-range"] = f"bytes {start}-{end}/{index.size}"
        content_type = index.content_type
        pb.size, pb.content_type = index.size, content_type
        last = end
        tap = None
    else:
        resp, passthrough, content_type, status, start, end, last, tap = \
            await _open_first(pb, reader, client, url, headers, guard, owner, player_left, start, end,
                              title, kept)
    pb.active_bodies += 1
    pb.generation += 1
    my_generation = pb.generation
    state = {"finished": False, "complete": False, "opener": None}

    def finish():
        """Runs exactly once per request, however it ends (the generator's
        `finally`, or the response's own `finally` when the generator was
        never entered). Synchronous on purpose: it may run while the task
        is being cancelled, when every `await` would be cancelled again --
        so the bookkeeping is immediate and the closes go to a task of
        their own."""
        if state["finished"]:
            return
        state["finished"] = True
        if state["opener"] is not None and not state["opener"].done():
            state["opener"].cancel()
        pb.active_bodies -= 1
        pb.touch()
        if pb.upstream is not None and pb.upstream is reader.resp:
            pb.upstream = None
        if reader.resp is not None:
            pb.close_upstream(reader.resp)
            reader.resp = None
        pb.hand_on(reader)
        # Replaced by a newer request (a seek), or the end of the range: the
        # player is still there and will ask again -- keep the slot for the
        # idle window. Otherwise the player went away.
        if not state["complete"] and pb.generation == my_generation and pb.active_bodies == 0 \
                and not pb.stopped.is_set():
            _release_soon(pb, my_generation)

    async def open_rest():
        """The provider connection for what follows the kept bytes. None
        when a newer request took the connection meanwhile (this one then
        waits its turn like any parked request)."""
        async with pb.open_lock:
            if pb.holder is not reader:
                return None
            await pb.settle()
            got = await _open_with_retry(client, "GET", url, dict(headers, Range=f"bytes={index.end}-{end}"),
                                         guard, owner, stopped=pb.stopped.is_set)
            first = _content_range(got.headers.get("content-range"))[0]
            m = _SIZE_RE.search(got.headers.get("content-range") or "")
            if got.status_code != 206 or first != index.end or not m or int(m.group(1)) != index.size:
                pb.close_upstream(got)
                await asyncio.to_thread(vod_index_cache.forget, title)
                raise HTTPException(502, f"the provider's file is not the one whose index was kept "
                                         f"(answered {got.status_code} {got.headers.get('content-range')})")
            reader.resp = got
            reader.since = reader.last_chunk = asyncio.get_running_loop().time()
            reader.waiting = False
            pb.upstream = got
            return got

    def keep_index(data: bytes) -> None:
        logger.info(f"[VOD] {owner}: kept its index ({len(data) / 1e6:.1f} MB) for the next play")
        task = asyncio.get_running_loop().create_task(
            asyncio.to_thread(vod_index_cache.store, title, tap.start, data, pb.size, content_type))
        _index_writes.add(task)
        task.add_done_callback(_index_writes.discard)

    async def body():
        sent = 0
        attempts = 0
        loop = asyncio.get_running_loop()
        opened_at = loop.time()
        since_open = 0
        resumed_from = None
        try:
            if index is not None:
                if cached_to <= end:
                    opener = state["opener"] = loop.create_task(open_rest())
                    opener.add_done_callback(lambda t: t.cancelled() or t.exception())
                try:
                    pieces = await asyncio.to_thread(index.read, start, cached_to)
                except OSError as e:
                    await asyncio.to_thread(vod_index_cache.forget, title)
                    logger.error(f"[VOD] {owner}: its kept index could not be read: {type(e).__name__}")
                    return
                for piece in pieces:
                    if pb.stopped.is_set():
                        return
                    sent += len(piece)
                    pb.touch()
                    yield piece
                    reader.last_chunk = loop.time()
                if start + sent > end:
                    state["complete"] = True
                    return
                try:
                    await state["opener"]
                except HTTPException as e:
                    logger.error(f"[VOD] {owner}: could not open the rest after its kept index: {e.detail}")
                    return
                opened_at = loop.time()
            while True:
                if pb.stopped.is_set():
                    return
                if reader.resp is None:
                    # Parked (another request had the connection), or after a drop.
                    reader.waiting = True
                    if not await _wait_turn(pb, reader):
                        return
                    if end is not None and start + sent > end:
                        state["complete"] = True
                        return
                    resume = f"bytes={start + sent}-" + (str(end) if end is not None else "")
                    async with pb.open_lock:
                        if pb.holder is not reader:
                            continue            # taken again while waiting for the lock
                        await pb.settle()
                        try:
                            # No player_left here: while the body streams, Starlette
                            # owns the disconnect listener and cancels this generator
                            # itself; a second reader of the ASGI receive is not ours.
                            again = await _open_with_retry(client, "GET", url, dict(headers, Range=resume),
                                                           guard, owner, stopped=pb.stopped.is_set,
                                                           resuming=True)
                        except HTTPException as e:
                            logger.error(f"[VOD] {owner}: could not resume: {e.detail}")
                            return
                        got = _content_range(again.headers.get("content-range"))[0]
                        if again.status_code != 206 or got not in (None, start + sent):
                            pb.close_upstream(again)
                            answer = again.status_code if again.status_code != 206 else f"206 from byte {got}"
                            logger.error(f"[VOD] {owner}: the provider would not resume from byte {start + sent} "
                                         f"(answered {answer})")
                            return
                        if resumed_from is not None:
                            logger.info(f"[VOD] {owner}: resumed from byte {resumed_from} after the provider "
                                        f"dropped the connection")
                            resumed_from = None
                        reader.resp = again
                        reader.since = reader.last_chunk = loop.time()
                        reader.waiting = False
                        pb.upstream = again
                        opened_at, since_open = loop.time(), 0
                resp = reader.resp
                reason = "the provider closed the connection early"
                try:
                    # No chunk_size: aiter_bytes(chunk_size=) keeps its partial
                    # batch to itself when the connection breaks, and the
                    # bytes received just before every drop would be lost --
                    # then re-fetched from the wrong offset.
                    async for chunk in resp.aiter_bytes():
                        if pb.stopped.is_set():
                            return
                        if reader.resp is not resp:
                            break               # handed to another request (closed from outside)
                        if tap is not None and not tap.done:
                            kept_bytes = tap.feed(start + sent, chunk)
                            if kept_bytes is not None:
                                keep_index(kept_bytes)
                        sent += len(chunk)
                        since_open += len(chunk)
                        pb.touch()
                        yield chunk
                        reader.last_chunk = loop.time()
                        if pb.waiters and pb.holder is reader:
                            # Time-share: another request of this playback is
                            # waiting; it gets the connection for a while (a
                            # viewer at once, _next_turn).
                            nxt = _next_turn(pb, reader, reader.last_chunk)
                            if nxt is not None:
                                pb.take(nxt)
                                break
                    else:
                        if last is None or start + sent > last:
                            state["complete"] = True
                            return              # the provider finished the file/range
                        # A body that ends cleanly short of its Content-Length
                        # or range is a drop ("Stream ends prematurely at X,
                        # should be Y" in Jellyfin's ffmpeg), not the end.
                        reason = f"the body ended at byte {start + sent}, before byte {last}"
                except (httpx.HTTPError, httpx.StreamError) as e:
                    reason = str(e) or type(e).__name__
                if reader.resp is not resp or pb.holder is not reader:
                    continue                    # handed to another request: wait for the turn back
                if pb.stopped.is_set():
                    return                      # pre-empted
                pb.close_upstream(resp)
                reader.resp = None
                if pb.upstream is resp:
                    pb.upstream = None
                if _made_progress(since_open, loop.time() - opened_at):
                    attempts = 0                # a connection that lasted or delivered resets the budget
                if attempts >= RECONNECT_ATTEMPTS:
                    logger.error(f"[VOD] {owner}: stream lost after {sent} bytes, giving up: {reason}")
                    return
                if end is not None and start + sent > end:
                    state["complete"] = True
                    return                  # the requested range was delivered in full
                attempts += 1
                delay = min(5.0, RESUME_FIRST_DELAY * 2 ** (attempts - 1)) * (0.8 + random.random() * 0.4)
                resumed_from = start + sent
                logger.warning(f"[VOD] {owner}: upstream dropped after {sent} bytes; resuming from byte "
                               f"{start + sent} in {delay:.1f}s: {reason}")
                await asyncio.sleep(delay)
        finally:
            finish()

    return _VodResponse(body(), status_code=status, media_type=content_type, headers=passthrough,
                        finish=finish)


class _Download:
    """One title being downloaded to watch offline (or read by Tentacle in
    the background: `kind`): one request, its own provider connection on a
    lease of that kind (`lease` None while someone watching has the slot and
    it waits for another)."""
    __slots__ = ("owner", "client", "lease", "resp", "lost", "started", "last_used", "waits", "kind", "superseded")

    def __init__(self, owner: str, client: str, kind: str = "download"):
        self.owner = owner
        self.client = client
        self.kind = kind
        # A newer background read of the same title took over (ffmpeg seeking
        # opens the new range before it closes the old one): this one ends.
        self.superseded = False
        self.lease = None
        self.resp = None
        # The slot was taken (someone wants to watch): stop pulling, wait for another.
        self.lost = False
        self.started = self.last_used = asyncio.get_running_loop().time()
        self.waits = 0

    def preempt(self):
        """The broker gave this download's slot to someone who watches. Its
        provider connection is closed before theirs opens (the broker awaits
        what this returns): a provider counts a connection for a moment after
        it closed, and two at once is what makes it refuse."""
        self.lost = True
        self.lease = None
        resp, self.resp = self.resp, None
        return _close_within(resp) if resp is not None else None


async def _close_within(resp) -> None:
    try:
        await asyncio.wait_for(resp.aclose(), CLOSE_SETTLE_SECONDS)
    except Exception:       # closing is all it is for: never fail the newcomer
        pass


def _reclaim_idle_playback(provider_id) -> bool:
    """A download waiting for a connection takes back the slot of a playback
    on its provider that nobody has asked anything of for DOWNLOAD_RECLAIM_SECONDS
    (the film ended or the player was closed: a playback keeps its slot for
    `vod_lease_idle_seconds` in case of a seek). If that viewer comes back,
    their play outranks the download and takes the slot again at once."""
    now = asyncio.get_running_loop().time()
    for pb in list(_playbacks.values()):
        if pb.active_bodies or pb.opening or pb.stopped.is_set():
            continue
        if now - pb.last_used < DOWNLOAD_RECLAIM_SECONDS:
            continue
        if provider_id is not None and pb.lease is not None and pb.lease.provider_id not in (None, provider_id):
            continue
        logger.info(f"[VOD] {pb.owner}: its idle slot goes to a download waiting for one")
        _release(pb)
        return True
    return False


# The downloads running now (for the live streams list and the tests).
_downloads: "list[_Download]" = []
# The last download refused because every connection was in use: when
# (monotonic), and what it asked the broker for (_download's slot_args).
_download_refused: dict = {"at": float("-inf"), "args": None}


def _note_download_refused(slot_args: tuple) -> None:
    _download_refused.update(at=time.monotonic(), args=slot_args)


def download_refused_since(t: float) -> bool:
    """Whether a download was refused for want of a free connection at or
    after `t` (time.monotonic()). For Save offline: its ffmpeg reads a title
    through Jellyfin and only sees "5XX", which is also what a title that is
    broken for good answers."""
    return _download_refused["at"] >= t


def download_has_room() -> bool:
    """Whether the download refused last would get a connection now."""
    return _download_refused["args"] is None or _room_for_download(*_download_refused["args"])


def downloading() -> bool:
    """A download has a connection now (one more copy comes in)."""
    return any(d.kind == "download" and d.lease is not None for d in list(_downloads))


def _room_for_download(limit: int, pid, provider_limit: int, _protect: bool, account_max, account) -> bool:
    """Whether a download with these slot_args (_download) would get a
    connection now (a look at the books: nothing is opened)."""
    slots = livetv._stream_slots
    if slots.protect and slots.recording_active(pid, account):     # downloads wait for any recording (#948)
        return False
    ahead = [l for l in list(slots.leases.values()) if l.kind != "background"]     # that one gives way
    if limit > 0 and len(ahead) >= limit:
        return False
    if pid is None:
        return True
    mine = sum(1 for l in ahead if l.provider_id == pid)
    return mine < livetv.unattended_cap(provider_limit, account_max)


async def _take_over_seek(dl: _Download, slot_args: tuple) -> bool:
    """`dl` starts part way into a title that the same client is downloading:
    ffmpeg jumping (to an MP4's index at the end of the file, and back), which
    opens the new range before it closes the old one. On an account with no
    connection to spare the new range gets the old one's. The old request is
    parked like one that gave way to a viewer: if it was another reader's after
    all, it carries on when there is a connection again."""
    if _room_for_download(*slot_args):
        return False
    old = next((d for d in reversed(_downloads) if d.kind == "download" and d.owner == dl.owner
                and d.client == dl.client and d.lease is not None), None)
    if old is None:
        return False
    lease, old.lease, old.lost = old.lease, None, True
    dl.lease = lease
    lease.on_preempt = dl.preempt
    resp, old.resp = old.resp, None
    if resp is not None:
        try:
            await _close_within(resp)
        except BaseException:       # the client went away meanwhile
            livetv._stream_slots.release_lease(dl.lease)
            dl.lease = None
            raise
    return True


async def _download_slot(dl: _Download, limit: int, provider_id, provider_limit: int, protect: bool,
                         account_max, account, wait: float):
    """A "download" lease for `dl`, or None if no slot came free within `wait`.
    `account_max`: the panel's max_connections (#996: an unattended pull
    keeps to it, else has the account to itself)."""
    slots = livetv._stream_slots
    slots.set_protect(protect)
    try:
        lease = await slots.acquire_lease(limit, wait, dl.kind, dl.owner, provider_id=provider_id,
                                          provider_limit=provider_limit, account_max=account_max,
                                          account=account)
    except livetv.RecordingProtected:
        await asyncio.sleep(wait)
        return None
    if lease is not None:
        dl.lost = False
        dl.lease = lease
        lease.on_preempt = dl.preempt
    return lease


def _playing(owner: str) -> "Optional[_Playback]":
    """A running playback of this title (`owner` names it) that Tentacle's own
    read of it can share (#1063); None when nobody plays it or its first
    answer (the file's size) isn't in yet."""
    for pb in _playbacks.values():
        if pb.owner == owner and not pb.stopped.is_set() and pb.size:
            return pb
    return None


async def _ride(pb: _Playback, dl: "_Download", client, url, guard, headers, pos: int, end, last):
    """Tentacle's own read of a title someone is watching, through their
    playback (#1063): its one provider connection, as Jellyfin's work for the
    title (`_Reader.work`), so the player comes first and this reads only
    while the player is not reading (its buffer full). Yields the bytes from
    `pos`; returns at the end of the range, or when the playback has ended
    (its viewer stopped: the read then carries on on a slot of its own).

    Why: on an account that carries one stream, a background read waited for
    the account to be free (#996), so a subtitle someone picked while
    watching a converted film arrived only after they stopped."""
    loop = asyncio.get_running_loop()
    reader = _Reader(dl.client, work=True)
    reader.waiting = False      # it wants the connection only while the player doesn't
    pb.waiters.append(reader)
    pb.active_bodies += 1       # a playback isn't given up for idle while this reads through it

    def alive() -> bool:
        return not pb.stopped.is_set() and _playbacks.get(pb.token) is pb and not dl.superseded

    logger.info(f"[VOD] {dl.owner}: background read shares the playback from byte {pos} "
                f"(someone is watching it)")
    try:
        while alive():
            if last is not None and pos > last:
                return
            if reader.resp is None:
                if not await _wait_turn(pb, reader) or not alive():
                    return
                async with pb.open_lock:
                    if pb.holder is not reader:
                        continue
                    await pb.settle()
                    rng = f"bytes={pos}-" + (str(end) if end is not None else "")
                    try:
                        again = await _open_with_retry(client, "GET", url, dict(headers, Range=rng), guard,
                                                       dl.owner, stopped=lambda: not alive())
                    except HTTPException:
                        return                      # carries on on a slot of its own
                    got = _content_range(again.headers.get("content-range"))[0]
                    if again.status_code != 206 or got not in (None, pos) or pb.holder is not reader:
                        pb.close_upstream(again)
                        return
                    reader.resp = again
                    reader.since = reader.last_chunk = loop.time()
                    pb.upstream = again
            resp = reader.resp
            try:
                async for chunk in resp.aiter_bytes():
                    if not alive() or reader.resp is not resp:
                        break
                    pos += len(chunk)
                    yield chunk
                    reader.last_chunk = loop.time()
                    if pb.waiters and pb.holder is reader:
                        nxt = _next_turn(pb, reader, reader.last_chunk)
                        if nxt is not None:
                            pb.take(nxt)            # the player wants data: it goes first
                            break
            except (httpx.HTTPError, httpx.StreamError):
                pass
            if reader.resp is resp and pb.holder is reader:
                # The body ended or dropped: the next pass reopens from `pos`.
                pb.close_upstream(resp)
                reader.resp = None
                if pb.upstream is resp:
                    pb.upstream = None
                if last is None or pos <= last:
                    await asyncio.sleep(RESUME_FIRST_DELAY)
    finally:
        if reader.resp is not None:
            if pb.upstream is reader.resp:
                pb.upstream = None
            pb.close_upstream(reader.resp)
            reader.resp = None
        pb.active_bodies -= 1
        pb.hand_on(reader)


async def _download(db, request: Request, kind: str, token_file: str, url: str, guard, ua: str, owner: str,
                    lease_kind: str = "download"):
    """A title downloaded to watch offline, or read by Tentacle in the
    background (`lease_kind`): see the module's doc."""
    who = request.client.host if request.client else "unknown"
    try:
        provider_id = int(owner.split(":")[2])
    except (IndexError, ValueError):
        provider_id = None
    provider = db.get(livetv.Provider, provider_id) if provider_id is not None else None
    limit = livetv.overall_stream_limit(db)
    provider_limit = livetv.provider_stream_limit(db, provider) if provider is not None else 0
    protect = livetv._protect_recordings(db)
    pid = provider.id if provider else None
    account_max = getattr(provider, "max_connections", None) if provider is not None else None
    dl = _Download(owner, who, lease_kind)
    if lease_kind == "background":
        # One provider connection per title for Tentacle's own reads: the
        # range ffmpeg is leaving is closed before the new one opens.
        for old in [d for d in _downloads if d.kind == "background" and d.owner == owner]:
            old.superseded = True
            resp, old.resp = old.resp, None
            if resp is not None:
                await _close_within(resp)
            if old.lease is not None:
                livetv._stream_slots.release_lease(old.lease)
                old.lease = None
    slot_args = (limit, pid, provider_limit, protect, account_max, livetv._account_key(provider))
    start, end = _range_bounds(request.headers.get("range"))
    if lease_kind == "download" and start > 0 and await _take_over_seek(dl, slot_args):
        got = dl.lease          # None: someone wanted to watch at that very moment
    else:
        got = await _download_slot(dl, *slot_args, livetv._SLOT_WAIT_SECONDS)
    shared = None
    if got is None and lease_kind == "background":
        # Tentacle's own read (#996): it waits, its request open, while the
        # account is in use (ffmpeg's -rw_timeout covers it), instead of
        # being refused while someone watches. When that someone watches
        # this very title, it shares their playback instead (#1063, _ride).
        shared = _playing(owner)
        if shared is None:
            logger.info(f"[VOD] {owner}: background read waits — the provider connection is in use")
        held = asyncio.get_running_loop().time()
        while got is None and shared is None and not dl.superseded \
                and asyncio.get_running_loop().time() - held < DOWNLOAD_HOLD_SECONDS:
            if await request.is_disconnected():
                break
            got = await _download_slot(dl, *slot_args, DOWNLOAD_RETRY_SECONDS)
            if got is None:
                shared = _playing(owner)
        if got is not None and dl.superseded:
            livetv._stream_slots.release_lease(got)
            dl.lease = got = None
        if dl.superseded:
            shared = None
    if got is None and shared is None:
        logger.info(f"[VOD] {owner}: download not started — every connection is in use for watching or recording")
        _note_download_refused(slot_args)
        raise HTTPException(503, "Every connection to the provider is in use for watching right now. "
                                 "The download can start when one is free.")
    range_header = request.headers.get("range")
    headers = {"User-Agent": ua}
    if range_header:
        headers["Range"] = range_header
    client = _client()
    state = {"done": False}

    def finish():
        if state["done"]:
            return
        state["done"] = True
        if dl in _downloads:
            _downloads.remove(dl)
        if dl.resp is not None:
            task = asyncio.get_running_loop().create_task(dl.resp.aclose())
            _pending_releases.add(task)
            task.add_done_callback(_pending_releases.discard)
            dl.resp = None
        if dl.lease is not None:
            livetv._stream_slots.release_lease(dl.lease)
            dl.lease = None

    if got is None:
        # Through the playback (the body rides it from the first byte): the
        # answer comes from what the playback's first open said.
        size = shared.size
        if start >= size or (end is not None and end < start):
            raise HTTPException(416, "Range not satisfiable")
        end = size - 1 if end is None else min(end, size - 1)
        status = 206 if range_header else 200
        passthrough = {"content-length": str(end - start + 1), "accept-ranges": "bytes"}
        if status == 206:
            passthrough["content-range"] = f"bytes {start}-{end}/{size}"
        _downloads.append(dl)
        return _VodResponse(_download_body(dl, client, url, guard, headers, start, end, end,
                                           slot_args, finish),
                            status_code=status, media_type=shared.content_type or "video/mp4",
                            headers=passthrough, finish=finish)
    try:
        resp = await _open_with_retry(client, "GET", url, headers, guard, owner, stopped=lambda: dl.lost)
    except BaseException:
        if dl.lost:
            _note_download_refused(slot_args)       # someone wanted to watch while it was opening
        livetv._stream_slots.release_lease(dl.lease)
        raise
    dl.resp = resp
    status = resp.status_code
    passthrough = {k: v for k, v in resp.headers.items() if k.lower() in ("content-length", "content-range")}
    content_type = resp.headers.get("content-type") or "video/mp4"
    length = resp.headers.get("content-length", "")
    size = None
    if status == 206:
        cr_start, cr_end = _content_range(resp.headers.get("content-range"))
        start = cr_start if cr_start is not None else start
        end = cr_end if cr_end is not None else end
        m = _SIZE_RE.search(resp.headers.get("content-range") or "")
        size = int(m.group(1)) if m else None
    else:
        asked_from_zero = "Range" in headers and start == 0 and end is None
        start, end = 0, None
        size = int(length) if length.isdigit() else None
        if asked_from_zero and size:
            status = 206
            passthrough["content-range"] = f"bytes 0-{size - 1}/{size}"
    passthrough["accept-ranges"] = "bytes"
    last = end
    if last is None and length.isdigit():
        last = start + int(length) - 1
    _downloads.append(dl)
    what = "downloading to watch offline" if lease_kind == "download" else "read in the background"
    logger.info(f"[VOD] {owner}: {what} from byte {start}" + (f" of {size}" if size else ""))

    return _VodResponse(_download_body(dl, client, url, guard, headers, start, end, last,
                                       slot_args, finish),
                        status_code=status, media_type=content_type, headers=passthrough, finish=finish)


async def _download_body(dl: _Download, client, url, guard, headers, start, end, last, slot_args, finish):
    sent = 0
    dl_failed_on = None      # a playback whose ride gave nothing (#1063): not ridden again
    attempts = 0
    loop = asyncio.get_running_loop()
    opened_at = loop.time()
    since_open = 0
    try:
        while True:
            if dl.superseded:
                return
            if dl.resp is None:
                if dl.lease is None:
                    # Someone wants to watch: wait, the client's connection
                    # open, for a slot to be free again.
                    logger.info(f"[VOD] {dl.owner}: download waits at byte {start + sent} — "
                                f"its connection is needed for watching")
                    dl.waits += 1
                    held = loop.time()
                    while dl.lease is None:
                        pb = _playing(dl.owner) if dl.kind == "background" else None
                        if pb is not None and pb is not dl_failed_on:
                            # Someone watches this title: read through their playback (#1063).
                            before = sent
                            async for chunk in _ride(pb, dl, client, url, guard, headers, start + sent, end, last):
                                sent += len(chunk)
                                dl.last_used = loop.time()
                                yield chunk
                            await pb.settle()       # its connection closed before one of our own opens
                            if dl.superseded or (last is not None and start + sent > last):
                                return
                            if sent == before and _playing(dl.owner) is pb:
                                dl_failed_on = pb   # it wouldn't serve this read: wait for a slot instead
                            held = loop.time()
                            continue
                        if loop.time() - held > DOWNLOAD_HOLD_SECONDS:
                            logger.warning(f"[VOD] {dl.owner}: download gave up waiting for a free connection")
                            return
                        if await _download_slot(dl, *slot_args, DOWNLOAD_RETRY_SECONDS) is None:
                            _reclaim_idle_playback(slot_args[1])
                    logger.info(f"[VOD] {dl.owner}: download carries on from byte {start + sent} "
                                f"after {loop.time() - held:.0f}s")
                    attempts = 0
                resume = f"bytes={start + sent}-" + (str(end) if end is not None else "")
                try:
                    again = await _open_with_retry(client, "GET", url, dict(headers, Range=resume), guard,
                                                   dl.owner, stopped=lambda: dl.lost, resuming=True)
                except HTTPException as e:
                    if dl.lost:
                        continue                    # taken again while opening: wait once more
                    logger.error(f"[VOD] {dl.owner}: download could not resume: {e.detail}")
                    return
                got = _content_range(again.headers.get("content-range"))[0]
                if again.status_code != 206 or got not in (None, start + sent):
                    await again.aclose()
                    logger.error(f"[VOD] {dl.owner}: the provider would not resume the download from byte "
                                 f"{start + sent} (answered {again.status_code})")
                    return
                if dl.lost:
                    await again.aclose()
                    continue
                dl.resp = again
                opened_at, since_open = loop.time(), 0
            resp = dl.resp
            reason = "the provider closed the connection early"
            try:
                async for chunk in resp.aiter_bytes():
                    if dl.lost or dl.superseded or dl.resp is not resp:
                        break
                    sent += len(chunk)
                    since_open += len(chunk)
                    dl.last_used = loop.time()
                    yield chunk
                else:
                    if last is None or start + sent > last:
                        logger.info(f"[VOD] {dl.owner}: {'download' if dl.kind == 'download' else 'background read'} "
                                    f"finished ({sent} bytes sent)")
                        return
                    reason = f"the body ended at byte {start + sent}, before byte {last}"
            except (httpx.HTTPError, httpx.StreamError) as e:
                reason = str(e) or type(e).__name__
            except Exception:
                if not (dl.lost or dl.superseded):
                    raise                           # closed from outside only when pre-empted or superseded
            if dl.resp is resp:
                dl.resp = None
                await resp.aclose()
            if dl.superseded:
                return                              # a newer read of the title took over
            if dl.lost:
                continue                            # pre-empted: wait for a slot (top of the loop)
            if end is not None and start + sent > end:
                return
            if _made_progress(since_open, loop.time() - opened_at):
                attempts = 0
            if attempts >= RECONNECT_ATTEMPTS:
                logger.error(f"[VOD] {dl.owner}: download lost after {sent} bytes, giving up: {reason}")
                return
            attempts += 1
            delay = min(5.0, RESUME_FIRST_DELAY * 2 ** (attempts - 1)) * (0.8 + random.random() * 0.4)
            logger.warning(f"[VOD] {dl.owner}: download dropped after {sent} bytes; resuming from byte "
                           f"{start + sent} in {delay:.1f}s: {reason}")
            await asyncio.sleep(delay)
    finally:
        finish()
