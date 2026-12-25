"""YouTube source: admin CRUD plus the public playback endpoints.

The playback routes are deliberately unauthenticated, like /api/live/stream:
Jellyfin's ffmpeg fetches a .strm's contents with no Tentacle session. They are
not an open proxy — a video id must exist in youtube_videos, and segment URLs
are opaque tokens minted by our own playlist rewriter, so an arbitrary host can
never be requested through them.
"""
import logging
import threading
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session
from typing import Optional

from models.database import TentacleUser, YouTubeChannel, YouTubeVideo, get_db, get_setting
from routers.auth import get_user_from_request, require_admin
from services.youtube import client, follows, indexer, library, playlist, resolver, traffic
from services.youtube.sync import check_base_url, detect_base_url
from services.youtube.errors import YouTubeBlocked, YouTubeError
from services.secret_mask import is_shown_form, mask_url_login, restore_url_login

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/youtube", tags=["youtube"])

UPSTREAM_TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=10.0, pool=15.0)


# ── Playback (public) ───────────────────────────────────────────────────────

def _proxy_prefix(db: Session, video_id: str) -> str:
    """Absolute prefix for rewritten playlist URLs.

    Absolute on purpose. Root-relative paths only resolve correctly while the
    playlist is being read straight off this server — anything that relocates
    it (writes it to a temp file, hands it to a player with a different base)
    loses the host and every segment 404s. The .strm already carries an
    absolute URL for the same reason.
    """
    base = (get_setting(db, "youtube_base_url", "") or "").strip().rstrip("/")
    return f"{base}/api/youtube/v/{video_id}" if base else f"/api/youtube/v/{video_id}"


def _known_video(db: Session, video_id: str) -> YouTubeVideo:
    if not indexer.VIDEO_ID_RE.match(video_id or ""):
        raise HTTPException(400, "Invalid video id")
    video = db.query(YouTubeVideo).filter(YouTubeVideo.video_id == video_id).first()
    if not video:
        raise HTTPException(404, "Unknown video")
    return video


def effective_height(channel_cap: int, requested: Optional[int]) -> int:
    """The height to serve: the client's ask, never above the channel's cap."""
    cap = channel_cap or 1080
    return min(requested, cap) if requested else cap


@router.get("/v/{video_id}/master.m3u8")
@router.head("/v/{video_id}/master.m3u8")
def master_playlist(video_id: str,
                    request: Request,
                    h: Optional[int] = Query(None, ge=1, le=4320),
                    db: Session = Depends(get_db)):
    """What a .strm points at. Jellyfin re-probes this on every PlaybackInfo.

    `h` lets a client ask for a lower picture than the channel's setting — a
    device on a weak link can take YouTube's own 720p or 480p instead of
    making the server transcode. It is clamped to the channel's cap, so it can
    never pull more than the owner configured, and leaving it out serves
    exactly what the channel is set to. Still one variant either way.
    """
    video = _known_video(db, video_id)
    if request.method == "HEAD":
        # "Is it there?" is answered from the database. Resolving for a HEAD
        # was a YouTube page load plus a manifest for a probe that reads no body.
        return Response(media_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-cache"})
    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == video.channel_fk).first()
    max_height = effective_height(channel.max_height if channel else 1080, h)

    try:
        # The resolve and the master are both cached until shortly before
        # Google's URL expires, and survive a restart (see resolver).
        with traffic.purpose("playback"):
            resolved, text = resolver.master_text(video_id, max_height)
    except resolver.ResolveBackoff as e:
        # Already logged when it failed; Jellyfin re-probes far more often
        # than it is worth hearing about.
        logger.debug(f"[YouTube] {video_id} still backing off: {e}")
        raise HTTPException(502, "Could not resolve this video",
                            headers={"Retry-After": str(max(e.retry_in, 1))})
    except YouTubeBlocked as e:
        logger.warning(f"[YouTube] Blocked resolving {video_id}: {e}")
        raise HTTPException(503, "YouTube is rate-limiting this server; try again shortly")
    except (YouTubeError, httpx.HTTPError) as e:
        logger.warning(f"[YouTube] Could not resolve {video_id}: {e}")
        raise HTTPException(502, "Could not resolve this video")

    body = playlist.rewrite(text, resolved.master_url,
                            _proxy_prefix(db, video_id), max_height=max_height)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


@router.get("/v/{video_id}/r/{token}")
def proxied(video_id: str, token: str, request: Request, db: Session = Depends(get_db)):
    """Serve one upstream playlist or segment through Tentacle.

    Playlists are rewritten in turn; media is streamed straight through, byte
    ranges included, so seeking works.
    """
    _known_video(db, video_id)
    # The extension exists for ffmpeg's benefit (see playlist.rewrite); the
    # token itself is what identifies the upstream URL.
    for suffix in (".m3u8", ".ts", ".m4s", ".mp4"):
        if token.endswith(suffix):
            token = token[: -len(suffix)]
            break
    target = playlist.lookup(token)
    if not target:
        # Tokens are lost on restart; the client re-fetches the master and gets fresh ones.
        raise HTTPException(404, "Unknown or expired stream token")

    headers = {}
    try:
        with traffic.purpose("playback"):
            resolved = resolver.resolve(video_id)
    except YouTubeBlocked:
        raise HTTPException(503, "YouTube is rate-limiting this server; try again shortly")
    except YouTubeError as e:
        logger.debug(f"[YouTube] Could not resolve {video_id} for a segment: {e}")
        raise HTTPException(502, "Could not resolve this video")
    headers.update(resolved.headers or {})
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header

    # One shared client: segments reuse keep-alive connections instead of a new
    # connection (and DNS lookup) per segment, and the proxy setting applies.
    client_ = traffic.http_client()
    try:
        with traffic.purpose("playback"):
            req = client_.build_request("GET", target, headers=headers, timeout=UPSTREAM_TIMEOUT)
            upstream = client_.send(req, stream=True)
        upstream.raise_for_status()
    except httpx.HTTPError as e:
        try:
            upstream.close()
        except Exception:
            pass
        logger.warning(f"[YouTube] Upstream fetch failed for {video_id}: {e}")
        raise HTTPException(502, "Upstream fetch failed")

    content_type = upstream.headers.get("content-type", "")
    if "mpegurl" in content_type.lower() or target.endswith(".m3u8") or "/api/manifest/" in target:
        try:
            text = upstream.read().decode("utf-8", errors="replace")
        finally:
            upstream.close()
        body = playlist.rewrite(text, target, _proxy_prefix(db, video_id))
        return Response(content=body, media_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-cache"})

    def _stream():
        try:
            for chunk in upstream.iter_bytes(chunk_size=65536):
                yield chunk
        finally:
            upstream.close()

    passthrough = {k: v for k, v in upstream.headers.items()
                   if k.lower() in ("content-length", "content-range", "accept-ranges")}
    return StreamingResponse(_stream(), status_code=upstream.status_code,
                             media_type=content_type or "video/mp2t",
                             headers=passthrough)


@router.head("/live/{channel_id}/stream.ts")
def live_stream_head(channel_id: int, db: Session = Depends(get_db)):
    """Jellyfin validates a tuner URL with HEAD before it plays it. Answer from
    the database alone: resolving the stream and starting ffmpeg here would do
    all the work of a playback for a request whose body is thrown away."""
    from services.youtube import livetv as yt_livetv

    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == channel_id).first()
    if not channel or not channel.live_enabled:
        raise HTTPException(404, "Not a Live TV channel")
    if not yt_livetv.current_live_video(db, channel_id):
        raise HTTPException(503, f"{channel.title} is not streaming right now")
    return Response(status_code=200, headers={
        "Content-Type": "video/mp2t", "Connection": "close",
        "Cache-Control": "no-cache, no-store"})


@router.get("/live/{channel_id}/stream.ts")
def live_stream(channel_id: int, db: Session = Depends(get_db)):
    """What the HDHomeRun lineup points a YouTube Live TV channel at.

    Serves a continuous MPEG-TS byte stream, NOT an HLS playlist. Jellyfin's
    tuner opens this with SharedHttpStream, which reads the response body as
    video — hand it a playlist and it copies the playlist text as if it were
    video data, which is why playback stopped at 0 ms. The IPTV live path does
    the same thing for the same reason.

    ffmpeg does the muxing: YouTube's HLS variants are video-only with audio in
    a separate rendition, so concatenating one variant's segments would produce
    silent video. Remuxing is stream-copy only — no re-encoding.
    """
    import shutil
    import subprocess

    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == channel_id).first()
    if not channel or not channel.live_enabled:
        raise HTTPException(404, "Not a Live TV channel")

    from services.youtube import livetv as yt_livetv
    video = yt_livetv.current_live_video(db, channel_id)
    if not video:
        raise HTTPException(503, f"{channel.title} is not streaming right now")

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.error("[YouTube] ffmpeg is not installed; YouTube Live TV cannot stream")
        raise HTTPException(503, "ffmpeg is not available on the Tentacle server")

    try:
        with traffic.purpose("playback"):
            video_url, audio_url, headers = resolver.pick_tracks(
                video.video_id, channel.max_height or 1080)
    except YouTubeBlocked:
        raise HTTPException(503, "YouTube is rate-limiting this server; try again shortly")
    except YouTubeError as e:
        logger.warning(f"[YouTube] Live resolve failed for '{channel.title}': {e}")
        raise HTTPException(502, "Could not resolve the live stream")

    user_agent = headers.get("User-Agent", "Mozilla/5.0")
    # ffmpeg runs on this host, so Google's IP-signed URLs are valid for it —
    # no need to route the segments back through our own proxy.
    # With a proxy set, ffmpeg goes through it too: Google signs the URLs to the
    # address that resolved them.
    via = traffic.ffmpeg_proxy_args()
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-user_agent", user_agent, *via, "-i", video_url]
    if audio_url:
        cmd += ["-user_agent", user_agent, *via, "-i", audio_url,
                "-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
    cmd += [
        "-c", "copy",
        "-f", "mpegts",
        # Resend headers so a consumer joining mid-stream can still find the
        # program tables.
        "-mpegts_flags", "+resend_headers",
        "-muxdelay", "0", "-muxpreload", "0",
        "pipe:1",
    ]

    logger.info(f"[YouTube] Live TS stream for '{channel.title}' ({video.video_id})")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    # Drain stderr concurrently. Read only after stdout ends, a chatty ffmpeg
    # fills the 64 KiB pipe, blocks on its next stderr write, stops producing
    # stdout, and the stream hangs with nothing logged. Keep the tail for the log.
    import collections
    err_tail = collections.deque(maxlen=20)

    def _drain_stderr():
        for line in iter(proc.stderr.readline, b""):
            err_tail.append(line)

    threading.Thread(target=_drain_stderr, daemon=True).start()

    stopping = threading.Lock()

    def _stop():
        # Runs from the generator's finally AND as the response's background
        # task. The background task is what makes this deterministic: when the
        # client goes away Starlette abandons the generator without closing it,
        # and its finally would otherwise wait for the garbage collector —
        # leaving ffmpeg blocked on a full pipe until then.
        if not stopping.acquire(blocking=False):
            return
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        proc.wait(timeout=5)
        # The drain thread ends with the pipe; whatever it collected is the
        # tail of ffmpeg's complaints.
        proc.stderr.close()
        err = b"".join(err_tail).decode("utf-8", "replace").strip()
        if err:
            logger.warning(f"[YouTube] ffmpeg for '{channel.title}': {err[-400:]}")
            if produced[0] < 1_000_000:
                # It failed before it got going: the cached tracks are stale.
                resolver.forget_tracks(video.video_id)
        logger.info(f"[YouTube] Live stream ended for '{channel.title}'")

    produced = [0]

    def _stream():
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                produced[0] += len(chunk)
                yield chunk
        finally:
            _stop()

    class _ReapingResponse(StreamingResponse):
        # Starlette runs `background` after the response; a newer Starlette
        # raises ClientDisconnect on a disconnect and skips it. A `finally`
        # around the whole send runs on every path (compare livetv's
        # _SubscriberResponse), and _stop is idempotent.
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                _stop()

    return _ReapingResponse(
        _stream(),
        media_type="video/mp2t",
        headers={"Connection": "close", "Cache-Control": "no-cache, no-store"},
        background=BackgroundTask(_stop),
    )


@router.get("/live/{channel_id}/master.m3u8")
@router.head("/live/{channel_id}/master.m3u8")
def live_master(channel_id: int, db: Session = Depends(get_db)):
    """The same live stream as HLS, for players that prefer a playlist.

    Not what the tuner uses — see live_stream above. Kept for direct testing
    and for clients that handle HLS better than a raw TS pipe.
    """
    from services.youtube import livetv as yt_livetv

    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == channel_id).first()
    if not channel or not channel.live_enabled:
        raise HTTPException(404, "Not a Live TV channel")

    video = yt_livetv.current_live_video(db, channel_id)
    if not video:
        # Nothing is live. 503 rather than 404: the channel exists, it just has
        # nothing on right now, and Jellyfin retries rather than dropping it.
        raise HTTPException(503, f"{channel.title} is not streaming right now")

    try:
        # No failure back-off: a broadcast can start answering at any moment.
        with traffic.purpose("playback"):
            resolved = resolver.resolve(video.video_id, channel.max_height or 1080,
                                        backoff=False)
            r = traffic.http_client().get(resolved.master_url, headers=resolved.headers,
                                          timeout=UPSTREAM_TIMEOUT)
        r.raise_for_status()
        text = r.text
    except YouTubeBlocked:
        raise HTTPException(503, "YouTube is rate-limiting this server; try again shortly")
    except (YouTubeError, httpx.HTTPError) as e:
        logger.warning(f"[YouTube] Live resolve failed for '{channel.title}': {e}")
        raise HTTPException(502, "Could not resolve the live stream")

    body = playlist.rewrite(text, resolved.master_url,
                            _proxy_prefix(db, video.video_id),
                            max_height=channel.max_height or 1080)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


class LiveToggle(BaseModel):
    enabled: bool
    channel_number: Optional[str] = None


@router.post("/channels/{channel_id}/live", dependencies=[Depends(require_admin)])
def toggle_live(channel_id: int, body: LiveToggle, db: Session = Depends(get_db)):
    """Expose (or stop exposing) this channel's live streams as a Live TV channel."""
    from services.youtube import livetv as yt_livetv

    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == channel_id).first()
    if not channel:
        raise HTTPException(404, "Channel not found")
    if body.channel_number:
        # A number another Live TV channel already has would be merged with it
        # in Jellyfin (#179): say so rather than keep a pin the lineup must set aside.
        number = str(body.channel_number).strip()
        others = yt_livetv.lineup_numbers(db, [c for c in yt_livetv._lineup_channels(db) if c.id != channel.id])
        if number in yt_livetv.iptv_guide_numbers(db) or number in set(others.values()):
            raise HTTPException(409, f"Guide number {number} is already used by another Live TV channel")
        channel.channel_number = number
    channel.live_enabled = body.enabled
    db.commit()

    guide = 0
    if body.enabled:
        guide = yt_livetv.refresh_guide(db, channel)
        # Videos indexed before now were fetched with live streams skipped, so
        # go and look — and refresh Jellyfin's guide once that is done, since
        # the channel just joined the lineup.
        _start_refresh(channel_ids=[channel.id], guide=True)
    else:
        from models.database import EPGProgram
        db.query(EPGProgram).filter(
            EPGProgram.channel_id == yt_livetv.epg_channel_id(channel)
        ).delete(synchronize_session=False)
        db.commit()
        # It left the lineup; Jellyfin should stop listing it.
        yt_livetv.refresh_jellyfin_guide(db)

    logger.info(f"[YouTube] Live TV {'enabled' if body.enabled else 'disabled'} for '{channel.title}'")
    return {"success": True, "live_enabled": body.enabled,
            "guide_number": yt_livetv.number_for(db, channel),
            "programmes": guide}


# ── Admin ───────────────────────────────────────────────────────────────────

class ChannelCreate(BaseModel):
    """What the form sends: a URL, how many of the newest videos to keep, and
    two choices. Everything else is derived. Fields from the previous form
    (backfill, min_duration, include_videos, include_streams) are dropped on
    the floor rather than rejected, so an older client still works."""
    url: str
    keep_count: int = 10
    include_shorts: bool = False
    live: bool = False
    max_height: int = 1080
    rating: Optional[str] = None
    extra_tags: list = []
    # Who it is for (Jellyfin user ids): none = the admin adding it.
    people: list[str] = []


@router.get("/ping")
def ping():
    """Unauthenticated liveness marker, deliberately.

    This is what check_base_url probes, and it has to sit behind exactly the
    same (absence of) auth as the .strm endpoints — otherwise the check proves
    nothing about whether ffmpeg can fetch a video. Probing an admin route
    instead reported every correctly configured instance as needing a login,
    since ffmpeg has no session either. Carries no data beyond "Tentacle is
    here".
    """
    return {"tentacle": True, "youtube": True}


@router.get("/status", dependencies=[Depends(require_admin)])
def status(request: Request, db: Session = Depends(get_db)):
    """Whether the feature can run at all, plus a summary."""
    import os

    base = (get_setting(db, "youtube_base_url", "") or "").strip()
    # Whether the saved address actually answers as Tentacle, so any page
    # showing it can show a ✓ or the reason — not only the setup check.
    reachable = check_base_url(base, timeout=3) if base else None
    # When there is no address, or the saved one does not answer, work out
    # what it should be: Jellyfin's host on Tentacle's port, or the address
    # this request came in on — whichever answers as Tentacle. The page offers
    # it; enabling with an empty box uses it without asking.
    detected = None
    if not base or not reachable["ok"]:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        scheme = request.headers.get("x-forwarded-proto", "http")
        detected = detect_base_url(db, host, scheme)
    suggested = base or (detected or {}).get("url") or ""

    return {
        "enabled": get_setting(db, "youtube_enabled", "false") == "true",
        "base_url": base,
        "reachable": reachable,
        "detected": detected,
        "suggested_base_url": suggested,
        "media_root_mounted": os.path.isdir(str(library.YOUTUBE_MEDIA_ROOT)),
        "media_root": str(library.YOUTUBE_MEDIA_ROOT),
        "yt_dlp_available": client.available(),
        "yt_dlp_version": client.version(),
        "channels": db.query(YouTubeChannel).count(),
        "videos": db.query(YouTubeVideo).filter(YouTubeVideo.removed_at.is_(None)).count(),
        "resolver_cache": resolver.cache_size(),
        "resolver_backing_off": resolver.failure_count(),
    }


class TrafficSettings(BaseModel):
    """How Tentacle talks to YouTube. See services/youtube/traffic.py."""
    background_checks: bool = True
    interval_minutes: int = traffic.DEFAULT_INTERVAL_MINUTES
    # A masked key (as GET returns it) keeps the saved one; "" clears it.
    api_key: str = ""
    proxy: str = ""


def _mask(key: str) -> str:
    return (key[:4] + "..." + key[-4:]) if len(key) > 10 else ("..." if key else "")


def _unchanged_key(sent: str, stored: str) -> bool:
    """The page sent back exactly the masked key it was shown: keep the key.
    Anything else is a new key, even one that contains "..."."""
    return bool(stored) and (sent == _mask(stored) or is_shown_form(sent, stored))


@router.get("/traffic", dependencies=[Depends(require_admin)])
def traffic_status(db: Session = Depends(get_db)):
    """The traffic settings, the pause after a bot check, and request counts."""
    from services.youtube import feeds
    key = get_setting(db, "youtube_api_key", "") or ""
    return {
        "background_checks": get_setting(db, "youtube_background_checks", "true") != "false",
        "interval_minutes": traffic.interval_minutes(
            get_setting(db, "youtube_index_interval_minutes", str(traffic.DEFAULT_INTERVAL_MINUTES))),
        "min_interval_minutes": traffic.MIN_INTERVAL_MINUTES,
        "api_key": _mask(key),
        "api": feeds.api_state(),
        # The proxy's password is never sent back (a Save with the masked form
        # keeps the stored one).
        "proxy": mask_url_login(get_setting(db, "youtube_proxy", "") or ""),
        # What is really used, and why a saved one is not: YouTube requests
        # are held until it is fixed (#244).
        "proxy_in_use": mask_url_login(traffic.proxy()),
        "proxy_error": traffic.proxy_problem(),
        "pause": traffic.pause_state(),
        "this_hour": traffic.counts(),
        "last_hour": traffic.last_report(),
    }


@router.post("/traffic", dependencies=[Depends(require_admin)])
def save_traffic(body: TrafficSettings, db: Session = Depends(get_db)):
    from models.database import set_setting
    from services.youtube import feeds
    old_proxy = get_setting(db, "youtube_proxy", "") or ""
    old_key = get_setting(db, "youtube_api_key", "") or ""
    try:
        # The page shows the proxy with its password masked; sent back, it
        # means the stored password.
        proxy = traffic.normalize_proxy(restore_url_login(body.proxy or "", old_proxy))
    except ValueError as e:
        raise HTTPException(400, str(e))
    sent_key = (body.api_key or "").strip()
    key = old_key if _unchanged_key(sent_key, old_key) else sent_key

    set_setting(db, "youtube_background_checks", "true" if body.background_checks else "false")
    set_setting(db, "youtube_index_interval_minutes", str(traffic.interval_minutes(body.interval_minutes)))
    set_setting(db, "youtube_proxy", proxy)
    set_setting(db, "youtube_api_key", key)
    traffic.configure(proxy=proxy, api_key=key)
    if proxy != old_proxy:
        # A pause is about the address YouTube saw; a new route starts fresh.
        traffic.clear_pause()
    api_check = None
    if key and key != old_key:
        feeds.reset_api_state()
        ok, message = feeds.check_api_key()
        api_check = {"ok": ok, "detail": message}
    try:
        from main import reschedule_youtube_index
        reschedule_youtube_index()
    except Exception as e:
        logger.warning(f"[YouTube] Could not reschedule the background check: {e}")
    logger.info(f"[YouTube] Traffic settings saved: background checks "
                f"{'on' if body.background_checks else 'off'}, every "
                f"{traffic.interval_minutes(body.interval_minutes)} min, API key "
                f"{'set' if key else 'not set'}, proxy {mask_url_login(proxy) or 'none'}")
    return {**traffic_status(db), "api_check": api_check}


class SetupBody(BaseModel):
    enabled: bool
    base_url: str = ""


def wrong_base_url(base: str):
    """Why this cannot be Tentacle's own address, or None if it might be.

    Refuses only what is definitely wrong: a YouTube link (someone pasted the
    channel URL into the wrong box — every .strm then points at YouTube and
    nothing ever plays), something that is not an http(s) URL, or an address
    that answers and is plainly not Tentacle. An address that merely cannot
    be reached from inside this container is allowed with a warning, because
    the container's view of the network can differ from Jellyfin's.
    """
    from urllib.parse import urlparse
    try:
        parsed = urlparse(base)
    except ValueError:      # "http://[::1"
        return f"'{base}' is not a web address."
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return (f"'{base}' is not a web address. This is Tentacle's own address as the Jellyfin "
                f"server reaches it — for example http://192.168.1.10:8888.")
    host = (parsed.hostname or "").lower()
    if host.endswith("youtube.com") or host.endswith("youtu.be") or host.endswith("googlevideo.com"):
        return ("That is a YouTube link. This box wants Tentacle's own address — the one you "
                "opened this page at, as the Jellyfin server reaches it (for example "
                "http://192.168.1.10:8888). Channel links go in 'Add a channel' below.")
    probe = check_base_url(base)
    if not probe["ok"] and ("something other than Tentacle" in probe["detail"]
                            or "is not Tentacle" in probe["detail"]):
        return probe["detail"] + " Tentacle's own address is the one this page is open at."
    return None


@router.post("/setup", dependencies=[Depends(require_admin)])
def save_setup(body: SetupBody, request: Request, db: Session = Depends(get_db)):
    """Turn the feature on and set the address written into .strm files.

    An empty address with the feature being turned on means "work it out":
    the first candidate that answers as Tentacle is used. Nobody should have
    to know their LAN address for this to work.
    """
    from models.database import set_setting

    base = (body.base_url or "").strip().rstrip("/")
    detected = False
    if body.enabled and not base:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        found = detect_base_url(db, host, request.headers.get("x-forwarded-proto", "http"))
        if not found["url"]:
            tried = "; ".join(f"{t['url']} — {t['detail']}" for t in found["tried"]) or "nothing to try"
            raise HTTPException(
                400,
                "Could not work out Tentacle's address on its own. Tried: " + tried +
                ". Enter it: this dashboard's address as your Jellyfin server reaches it, "
                "for example http://192.168.1.10:8888.",
            )
        base, detected = found["url"], True
        logger.info(f"[YouTube] Detected Tentacle's address: {base}")
    if base:
        problem = wrong_base_url(base)
        if problem:
            raise HTTPException(400, problem)
    previous = (get_setting(db, "youtube_base_url", "") or "").strip().rstrip("/")
    set_setting(db, "youtube_enabled", "true" if body.enabled else "false")
    if base:
        set_setting(db, "youtube_base_url", base)
        # One Tentacle address (Settings → Services): IPTV files that carry
        # the old one follow it (at the next sync, which rewrites them). Files
        # made with an address of their own (how Jellyfin reached Tentacle
        # then) keep it; Services says which.
        vod = (get_setting(db, "vod_base_url", "") or "").strip().rstrip("/")
        if previous and vod == previous and base.rstrip("/") != previous:
            set_setting(db, "vod_base_url", base.rstrip("/"))
            logger.info(f"[YouTube] IPTV files follow Tentacle's new address {base} at the next sync")

    # Every existing .strm carries the old address. Leaving them alone means
    # changing this setting appears to do nothing — the videos keep pointing at
    # somewhere that no longer serves them, and playback keeps failing for a
    # reason the setting page claims to have fixed.
    rewritten = 0
    if base and previous and base != previous:
        for video in db.query(YouTubeVideo).filter(
            YouTubeVideo.removed_at.is_(None),
            YouTubeVideo.strm_path.isnot(None),
        ).all():
            if library.rewrite_strm(video, base):
                rewritten += 1
        if rewritten:
            logger.info(f"[YouTube] Repointed {rewritten} .strm file(s) at {base}")
            try:
                from services.jellyfin import JellyfinService
                url = get_setting(db, "jellyfin_url", "")
                key = get_setting(db, "jellyfin_api_key", "")
                if url and key:
                    JellyfinService(url, key,
                                    get_setting(db, "jellyfin_user_id", "")).trigger_library_scan()
            except Exception as e:
                logger.warning(f"[YouTube] Could not trigger a Jellyfin scan: {e}")

    logger.info(f"[YouTube] Source {'enabled' if body.enabled else 'disabled'} (base {base or 'unset'})")
    reachable = check_base_url(base) if base else None
    return {"success": True, "enabled": body.enabled, "base_url": base,
            "rewritten": rewritten, "reachable": reachable, "detected": detected}


@router.get("/diagnose", dependencies=[Depends(require_admin)])
def diagnose(request: Request, db: Session = Depends(get_db)):
    """Walk the whole chain and report the first thing that is actually wrong.

    Playback and home rows depend on a long chain — image, mount, settings,
    index, files, Jellyfin library, Jellyfin scan, playlist, home row — and a
    break anywhere shows up to the user as "nothing happened" or a bare
    playback error. This names the link.
    """
    import os
    from routers.auth import get_user_from_request

    checks = []

    def add(ok, name, detail, fix=None):
        checks.append({"ok": bool(ok), "name": name, "detail": detail, "fix": fix})

    # First of all: is this even the code the image was built with? A bind
    # mount of a modified checkout over /app makes every page report the new
    # version while running old files, and nothing else here can tell.
    try:
        from main import code_drift
        drift = code_drift()
    except Exception:
        drift = None
    if drift is not None:
        changed = drift["modified"] + drift["missing"]
        add(drift["matches"], "Running code matches the image",
            "yes" if drift["matches"] else f"{len(changed)} file(s) differ: {', '.join(changed[:6])}"
            + (" …" if len(changed) > 6 else ""),
            "Something is layering other files over this container's /app — usually a "
            "bind mount of a modified checkout in docker-compose. Remove that mount (or "
            "re-apply your changes on top of the current files) and recreate the container. "
            "Until then, pulling a new image changes the version number and nothing else.")

    add(client.available(), "yt-dlp installed",
        client.version() or "missing",
        "Pull a newer Tentacle image.")

    root = str(library.YOUTUBE_MEDIA_ROOT)
    mounted = os.path.isdir(root)
    writable = mounted and os.access(root, os.W_OK)
    add(writable, "Media folder mounted and writable", root,
        f"Add '- /your/host/path:{root}' to Tentacle's volumes and recreate the container.")

    base = (get_setting(db, "youtube_base_url", "") or "").strip()
    enabled = get_setting(db, "youtube_enabled", "false") == "true"
    add(enabled, "YouTube source turned on", "on" if enabled else "off",
        "It turns on by itself the moment a channel is added. Add one above.")
    add(bool(base), "Tentacle address set", base or "not set",
        "It is worked out when a channel is added — from the Jellyfin plugin's own "
        "configuration first. If it is still empty, point the plugin at Tentacle, or set "
        "it under Advanced on this page or in Settings → Integrations.")
    if base:
        # The single most common way playback fails, and the least visible: the
        # address answers a browser fine and answers ffmpeg with a login page.
        probe = check_base_url(base)
        add(probe["ok"], "Tentacle address serves media directly", probe["detail"],
            None if probe["ok"] else
            "A .strm is fetched by Jellyfin's ffmpeg, which cannot log in. Use the "
            "address Jellyfin reaches on your own network, with no proxy login in "
            "front of it. Changing it here repoints every existing video.")

    channels = db.query(YouTubeChannel).all()
    add(channels, "Channels added", f"{len(channels)} channel(s)", "Paste a channel URL above.")

    videos = db.query(YouTubeVideo).filter(YouTubeVideo.removed_at.is_(None)).count()
    add(videos, "Videos indexed", f"{videos} video(s)",
        "Press 'Refresh now'. The first index takes a few minutes.")

    # Library items are what a home row is built from. A channel can be
    # indexed yet contribute nothing, most often because a setting excluded
    # every upload — which used to be entirely invisible.
    for ch in channels:
        lib = db.query(YouTubeVideo).filter(
            YouTubeVideo.channel_fk == ch.id,
            YouTubeVideo.removed_at.is_(None),
            indexer.is_library_status(YouTubeVideo.live_status),
        ).count()
        skips = ch.last_skips or {}
        listing = ch.last_listing or {}
        detail = f"{lib} video(s) available for its home row"
        if listing:
            detail += " — YouTube listed " + ", ".join(
                f"{n} on /{tab}" for tab, n in listing.items())
        if skips:
            detail += "; skipped " + "; ".join(f"{v}× {k}" for k, v in skips.items())
        fix = None
        if not lib:
            # "Nothing to show" has two opposite causes. Say which one this is
            # rather than listing every setting and leaving the user to guess.
            if not ch.include_videos:
                # Set on add for a channel with no Videos tab on YouTube (#277).
                fix = (f"'{ch.title}' has no Videos tab on YouTube (it only streams, or only "
                       f"posts Shorts), so its finished streams are its library. If none have "
                       f"been found yet, press 'Check for new videos'.")
            elif not listing.get("videos"):
                fix = (f"YouTube's Videos tab for '{ch.title}' returned nothing — the channel "
                       f"may only ever broadcast live. Its finished streams are kept instead "
                       f"when that is the case; if none have been found yet, press "
                       f"'Check for new videos'.")
            elif skips:
                fix = (f"Every upload was skipped. Reason(s) above. The minimum length is "
                       f"{ch.min_duration}s — if uploads were skipped for being too short, "
                       f"lower it and press 'Refresh now'.")
            else:
                fix = "Press 'Refresh now'. The first index takes a few minutes."
        add(lib, f"'{ch.title}' has videos for a row", detail, fix)

    on_disk = 0
    for v in db.query(YouTubeVideo).filter(YouTubeVideo.strm_path.isnot(None)).all():
        if v.strm_path and os.path.isfile(v.strm_path):
            on_disk += 1
    add(on_disk, "Pointer files written to disk", f"{on_disk} .strm file(s) under {root}",
        "Press 'Refresh now'.")

    # ── Jellyfin's side ──
    jf_url = get_setting(db, "jellyfin_url", "")
    jf_key = get_setting(db, "jellyfin_api_key", "")
    jf_items = {}
    if jf_url and jf_key:
        try:
            from services.jellyfin import JellyfinService
            jf = JellyfinService(jf_url, jf_key, get_setting(db, "jellyfin_user_id", ""))

            # The two things creating a playlist needs, checked outright. A
            # bad key or an unknown account failed silently before: the
            # playlist simply never existed, with nothing on screen to say why.
            add(jf.test_connection(), "Jellyfin answers with this API key",
                jf_url, "Check Jellyfin's URL and API key in Settings.")
            try:
                me = get_user_from_request(request, db)
            except Exception:
                me = None
            if me is not None:
                jf_me = jf._get(f"/Users/{me.jellyfin_user_id}") if me.jellyfin_user_id else None
                add(bool(jf_me), "Your Jellyfin account is known to Tentacle",
                    (jf_me or {}).get("Name") or (me.jellyfin_user_id or "no account id"),
                    "Playlists are created in Jellyfin as your account, and Jellyfin does not "
                    "recognise the account Tentacle has for you. Log out of Tentacle and log "
                    "back in with your Jellyfin account.")

            for ch in channels:
                tag = f"yt:{ch.slug}"
                found = jf.query_items(include_types=["Movie"], tags=[tag]) or []
                jf_items[ch.title] = len(found)
            total = sum(jf_items.values())
            add(total, "Jellyfin can see the videos",
                ", ".join(f"{k}: {v}" for k, v in jf_items.items()) or "none",
                "Add a Jellyfin library of type Movies pointing at the same host folder "
                f"you mounted at {root} (metadata fetchers OFF), then scan it. Jellyfin "
                "reads the tags from the NFO files, so nothing appears until it has scanned.")
        except Exception as e:
            add(False, "Jellyfin reachable", str(e)[:200], "Check Jellyfin's URL and API key in Settings.")
    else:
        add(False, "Jellyfin configured", "URL or API key missing", "Set them in Settings.")

    # ── Live TV ──
    live_channels = [c for c in channels if c.live_enabled]
    if live_channels:
        live_now = db.query(YouTubeVideo).filter(
            YouTubeVideo.live_status == "is_live",
            YouTubeVideo.removed_at.is_(None)).count()
        add(live_now, "A stream is live right now", f"{live_now} live",
            "Nothing is streaming, so the Live TV channel has nothing to play — Jellyfin "
            "shows that as a playback error. Press 'Check for new videos' to re-check, "
            "and note that many channels never stream at all.")

    # ── Playlists and home rows, for whoever is asking ──
    # A channel's playlist exists for every user; putting it on the home screen
    # is the one per-user choice, so "it isn't on my home screen" is usually
    # just that it was never added there — not a fault.
    try:
        user = get_user_from_request(request, db)
        if user and channels:
            from routers.smartlists import _read_home_json
            from services.smartlists import _get_smartlists_with_playlist_ids, get_desired_smartlists
            names = {c.title for c in channels}

            # Before "does it exist": is it even on the list to be created?
            # The list is built from everything that makes a playlist, and a
            # channel can drop off it — by sharing a name with another
            # playlist, most plausibly — without any error anywhere.
            try:
                wanted = get_desired_smartlists(db, user_id=user.id)
                wanted_names = {w["name"] for w in wanted}
                not_listed = names - wanted_names
                add(not not_listed, "Channel playlists are on the list to be created",
                    f"{len(names & wanted_names)}/{len(names)} listed"
                    + (f" (not listed: {', '.join(sorted(not_listed))})" if not_listed else ""),
                    "A channel is left off the list only when another playlist already has "
                    "its exact name (a custom playlist, a list, a provider source). Rename or "
                    "remove that other playlist, then press 'Check for new videos'.")
            except Exception as e:
                add(False, "Channel playlists are on the list to be created", str(e)[:200],
                    "Building the playlist list failed; that is a Tentacle bug — report the text above.")

            have = {p["name"] for p in _get_smartlists_with_playlist_ids(db, user_id=user.id)}
            missing = names - have
            add(not missing, "Channel playlists exist in Jellyfin",
                f"{len(names & have)}/{len(names)} created"
                + (f" (missing: {', '.join(sorted(missing))})" if missing else ""),
                "They are created in Jellyfin as your account. If the two Jellyfin checks "
                "above pass, press 'Check for new videos' and wait for it to finish; if "
                "one fails, fix that first — a playlist Jellyfin refuses to create is "
                "logged as 'Could not create Jellyfin playlist' with the reason.")
            # ...and whether each one actually holds the videos. Empty with
            # Jellyfin showing the videos means the publish step's wait ran out
            # before Jellyfin had imported them; the top-up fills it in, and
            # the link under this panel does it right now.
            if jf_url and jf_key:
                try:
                    from services.jellyfin import JellyfinService
                    # As the playlists' owner: Jellyfin answers 404 to anyone else.
                    jfc = JellyfinService(jf_url, jf_key, user.jellyfin_user_id)
                    ids = {p["name"]: p["playlist_id"]
                           for p in _get_smartlists_with_playlist_ids(db, user_id=user.id)}
                    for c in channels:
                        pid = ids.get(c.title)
                        if not pid:
                            continue
                        items = jfc.get_playlist_items(pid)
                        if items is None:
                            add(False, f"'{c.title}' playlist holds its videos",
                                "Jellyfin did not answer when asked for this playlist",
                                "Jellyfin may be busy (a library scan or guide refresh). Check again in a minute.")
                            continue
                        held = len(items)
                        want = db.query(YouTubeVideo).filter(
                            YouTubeVideo.channel_fk == c.id,
                            YouTubeVideo.removed_at.is_(None),
                            indexer.is_library_status(YouTubeVideo.live_status),
                        ).count()
                        seen = jf_items.get(c.title, 0)
                        add(held >= want or want == 0,
                            f"'{c.title}' playlist holds its videos",
                            f"{held} of {want} in the playlist; Jellyfin has {seen}",
                            ("Jellyfin has the videos but the playlist was filled before they "
                             "arrived. Press 'Refill playlists now' under this panel."
                             if seen >= want else
                             "Jellyfin has not imported all of them yet. Give it a minute, then "
                             "press 'Refill playlists now' under this panel."))
                except Exception as e:
                    add(False, "Channel playlists hold their videos", str(e)[:200], None)

            config = _read_home_json(user) or {}
            rows = {r.get("display_name") for r in (config.get("rows") or [])}
            on_home = names & rows
            add(True, "On your home screen",
                (", ".join(sorted(on_home)) if on_home else "none yet")
                + " — add or remove rows on the Home Screen tab, under YouTube Channels")
    except Exception:
        pass

    first_bad = next((c for c in checks if not c["ok"]), None)
    return {"checks": checks, "blocking": first_bad}


@router.get("/channels", dependencies=[Depends(require_admin)])
def list_channels(db: Session = Depends(get_db)):
    from models.database import EPGProgram
    from services.youtube import livetv as yt_livetv

    out = []
    numbers = yt_livetv.lineup_numbers(db)
    taken = yt_livetv.iptv_guide_numbers(db) | set(numbers.values())
    people = {u.jellyfin_user_id: u for u in db.query(TentacleUser).all()}
    by_channel = follows.followers_by_channel(db)
    for ch in db.query(YouTubeChannel).order_by(YouTubeChannel.title).all():
        # Guide entries this channel has in Tentacle's own EPG — what the
        # Live TV page shows next to it, and what Jellyfin's guide is built from.
        guide_programmes = db.query(EPGProgram).filter(
            EPGProgram.channel_id == yt_livetv.epg_channel_id(ch)).count() if ch.live_enabled else 0
        out.append({
            "guide_number": numbers.get(ch.id) or yt_livetv.guide_number(ch, taken),
            "guide_programmes": guide_programmes,
            "id": ch.id, "title": ch.title, "slug": ch.slug, "kind": ch.kind,
            "input_url": ch.input_url, "avatar_url": ch.avatar_url,
            "enabled": ch.enabled,
            "video_count": db.query(YouTubeVideo).filter(
                YouTubeVideo.channel_fk == ch.id,
                YouTubeVideo.removed_at.is_(None)).count(),
            "last_checked": ch.last_checked, "last_error": ch.last_error,
            "blocked_until": ch.blocked_until,
            "include_streams": ch.include_streams, "include_shorts": ch.include_shorts,
            "keep_count": ch.keep_count, "max_height": ch.max_height,
            "rating": ch.rating, "extra_tags": ch.extra_tags or [],
            "live_enabled": ch.live_enabled,
            "last_skips": ch.last_skips or {},
            "last_listing": ch.last_listing or {},
            "library_count": db.query(YouTubeVideo).filter(
                YouTubeVideo.channel_fk == ch.id,
                YouTubeVideo.removed_at.is_(None),
                indexer.is_library_status(YouTubeVideo.live_status),
            ).count(),
            "live_now": db.query(YouTubeVideo).filter(
                YouTubeVideo.channel_fk == ch.id,
                YouTubeVideo.live_status == "is_live",
                YouTubeVideo.removed_at.is_(None)).count(),
            "upcoming": db.query(YouTubeVideo).filter(
                YouTubeVideo.channel_fk == ch.id,
                YouTubeVideo.live_status == "is_upcoming",
                YouTubeVideo.removed_at.is_(None)).count(),
            # Who sees it (services/youtube/follows.py)
            "followers": sorted(({"id": uid, "name": people[uid].display_name if uid in people else "Someone",
                                  "kids": bool(people[uid].kids_level) if uid in people else False}
                                 for uid in by_channel.get(ch.id, ())), key=lambda f: f["name"].lower()),
        })
    return out


# A bound on "<title> (n)" numbering, so a naming bug can only ever fail an
# add, never spin a request thread.
_MAX_TITLE_NUMBER = 1000


@router.post("/channels", dependencies=[Depends(require_admin)])
def add_channel(body: ChannelCreate, request: Request, db: Session = Depends(get_db),
                admin: TentacleUser = Depends(get_user_from_request)):
    """Add a channel for the admin, or for the people chosen (a kid's
    channels are added this way). This is the only step; the rest is
    automatic: indexing starts in the background, the videos are written
    and Jellyfin is asked to scan, its followers' playlists are made, and if
    Live TV was chosen the guide is refreshed. A channel someone has
    already added is not fetched twice: the people chosen follow it."""
    if not isinstance(admin, TentacleUser):   # called directly, not as a route
        from services.family import admin_of
        admin = admin_of(db)
    known = {u.jellyfin_user_id for u in db.query(TentacleUser).all()}
    people = [follows.norm(p) for p in body.people] or ([admin.jellyfin_user_id] if admin else [])
    if any(p not in known for p in people):
        raise HTTPException(400, "Pick people who have signed in to Tentacle")
    channel, new = create_channel(db, body, request, existing_ok=True)
    added = [p for p in people
             if follows.follow(db, channel, p, None if p == admin.jellyfin_user_id else admin.display_name)]
    if not new and not added:
        raise HTTPException(409, f"'{channel.title}' is already added")
    after_follow(db, channel, added, new, live=body.live)
    return {"id": channel.id, "title": channel.title, "slug": channel.slug,
            "keep_count": channel.keep_count, "live_enabled": channel.live_enabled,
            "indexing": bool(new), "existing": not new, "followers": len(follows.follower_ids(db, channel.id))}


def create_channel(db: Session, body: ChannelCreate, request: Request, existing_ok: bool = False):
    """Read the channel from YouTube and add it (not fetched yet: after_follow
    starts that). Returns (channel, True), or with `existing_ok` the channel
    someone already added and False."""
    if not client.available():
        raise HTTPException(400, "yt-dlp is not installed in this image")

    # No separate "turn on" step. Adding a channel is the decision, so the
    # source comes on here, and Tentacle's address — what every .strm will
    # carry — is worked out here too: the plugin's own TentacleUrl first,
    # then Jellyfin's host, then how this page was opened. Only if none of
    # those answers as Tentacle does anyone have to type anything.
    from models.database import set_setting
    from services.youtube.sync import base_url
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if not base_url(db, host, request.headers.get("x-forwarded-proto", "http")):
        raise HTTPException(
            400,
            "Could not work out Tentacle's address — the one your Jellyfin server reaches "
            "it at, which every video's pointer file has to carry. Point the Jellyfin "
            "plugin at Tentacle (Dashboard → Plugins → Tentacle), or set the address in "
            "Settings → Integrations.",
        )
    if get_setting(db, "youtube_enabled", "false") != "true":
        set_setting(db, "youtube_enabled", "true")
        logger.info("[YouTube] Source turned on by adding a channel")

    try:
        info = indexer.resolve_channel(body.url)
    except YouTubeBlocked:
        raise HTTPException(503, "YouTube is rate-limiting this server; try again shortly")
    except (YouTubeError, ValueError) as e:
        raise HTTPException(400, f"Could not read that channel: {e}")

    # A playlist is its own source: its listing carries its OWNER's
    # channel_id, so matching on that refused a playlist next to the channel
    # it comes from (or a second playlist of the same owner) as "already
    # added". Videos in both are handled by the indexer ("already indexed
    # under another channel or playlist").
    existing = None
    if info.get("kind") == "playlist" and info.get("playlist_id"):
        existing = db.query(YouTubeChannel).filter(
            YouTubeChannel.playlist_id == info["playlist_id"]).first()
    elif info.get("channel_id"):
        existing = db.query(YouTubeChannel).filter(
            YouTubeChannel.channel_id == info["channel_id"],
            or_(YouTubeChannel.kind.is_(None), YouTubeChannel.kind != "playlist")).first()
    if existing:
        if existing_ok:
            return existing, False
        raise HTTPException(409, f"'{existing.title}' is already added")

    # The title names the source's folder, playlist and home row, and the
    # playlist builder skips a second source of the same name. A playlist is
    # often named like its channel ("Bluey") or generically ("Favorites"), so
    # a clash is told apart by the owner, then by a number.
    # The name space is shared with every other SmartList (lists, tag rules,
    # source and built-in playlists, Downloads): a YouTube "Christmas" next
    # to a "Christmas" rule displaced the rule's playlist. And two titles that
    # differ only past the 120 characters safe_name() keeps would share one
    # folder, so the folder name has to be free too.
    from services.tagger import name_key, smartlist_names_in_use
    taken = smartlist_names_in_use(db)
    taken_folders = {name_key(library.safe_name(t)) for (t,) in db.query(YouTubeChannel.title).all() if t}

    def _clash(t):
        return name_key(t) in taken or name_key(library.safe_name(t)) in taken_folders

    title = info["title"]
    owner = info.get("owner")
    if _clash(title) and info.get("kind") == "playlist" and owner \
            and name_key(owner) != name_key(title):
        title = f"{title} ({owner})"
    base_title, n = title, 2
    while _clash(title):
        if n > _MAX_TITLE_NUMBER:
            raise HTTPException(409, f"Could not find a free name for '{info['title']}': "
                                     f"{_MAX_TITLE_NUMBER - 1} numbered copies already exist")
        # Keep the number inside what the folder name keeps: safe_name() cuts
        # at 120 characters AND at 255 bytes. Sized in characters only, a long
        # CJK or emoji title lost its " (n)" to the byte cut, the folder name
        # never changed, and this loop never ended.
        suffix = f" ({n})"
        cut = base_title[:120 - len(suffix)]
        cut = library._fit_bytes(cut, library.MAX_NAME_BYTES - len(suffix.encode("utf-8")))
        title = cut.rstrip() + suffix
        n += 1
    info["title"] = title

    slug = indexer.slugify(info["title"])
    if db.query(YouTubeChannel).filter(YouTubeChannel.slug == slug).first():
        slug = f"{slug}-{int(datetime.utcnow().timestamp()) % 10000}"

    # Clamped, not rejected: a stray 0 or 5000 means "the fewest" or "the most",
    # and bouncing the whole add over it would be pedantic.
    keep = max(1, min(int(body.keep_count), indexer.MAX_KEEP))
    channel = YouTubeChannel(
        input_url=body.url, kind=info["kind"], channel_id=info.get("channel_id"),
        handle=info.get("handle"), playlist_id=info.get("playlist_id"),
        title=title, slug=slug,
        avatar_url=info.get("avatar_url"), banner_url=info.get("banner_url"),
        # A channel that only streams or only posts Shorts has no Videos tab at
        # all; asking for it on every refresh would only ever list nothing (#277).
        include_videos=info.get("has_videos_tab", True),
        # A channel that only ever broadcasts live has no uploads; keeping its
        # finished streams is the only way it has a library at all.
        # Decided here so nobody has to know such channels exist.
        include_streams=not info.get("has_uploads", True),
        include_shorts=body.include_shorts,
        min_duration=0,
        keep_count=keep, max_height=body.max_height,
        rating=body.rating, extra_tags=body.extra_tags,
        live_enabled=body.live,
    )
    db.add(channel)
    db.commit()
    db.refresh(channel)
    logger.info(f"[YouTube] Added channel '{channel.title}' ({channel.slug}), keeping newest {keep}"
                f"{', Live TV' if body.live else ''}")
    return channel, True


def after_follow(db: Session, channel: YouTubeChannel, people: list, new: bool, live: bool = False) -> None:
    """What follows someone following a channel: a new channel is fetched
    (its followers' playlists come with it); an existing one is theirs in
    Jellyfin at once (blocked tags), with their playlist made in the
    background; Live TV asked for is switched on for it (only its followers
    see it anyway). A kid's channel is rated for them (follows.rate_for_kids)."""
    kids = {u.jellyfin_user_id for u in db.query(TentacleUser).filter(TentacleUser.kids_level.isnot(None)).all()}
    if any(follows.norm(p) in kids for p in people):
        follows.rate_for_kids(db, channel)
    if new:
        # Before Jellyfin has any of it: everyone else blocks its tags already.
        follows.apply_everyone_soon("a channel was added")
        _start_refresh(channel_ids=[channel.id], guide=channel.live_enabled)
        return
    if live and not channel.live_enabled:
        toggle_live(channel.id, LiveToggle(enabled=True), db)
    for uid in people:
        follows.apply_person(db, uid)
    if people:
        _publish_for(people)
        _live_followers_changed(db, channel)


def _live_followers_changed(db: Session, channel: YouTubeChannel) -> None:
    """Open guides re-read their channels; a channel a kid follows now (or
    no longer) is a kids channel, which the Live TV sync tags."""
    follows.tell_clients(db, live=bool(channel.live_enabled))
    if channel.live_enabled:
        from services import livetv_tuners
        livetv_tuners.schedule_sync("who follows a YouTube channel changed")


def _publish_for(user_ids: list) -> None:
    """Make (or drop) these people's YouTube playlists and home rows in the
    background, and tell their open apps."""
    def _run():
        from models.database import SessionLocal
        from services.smartlists import refresh_smartlist_playlists, sync_smartlists, write_home_config
        db = SessionLocal()
        try:
            for user in db.query(TentacleUser).filter(TentacleUser.jellyfin_user_id.in_(list(user_ids))).all():
                try:
                    sync_smartlists(db, user_id=user.id)
                    refresh_smartlist_playlists(db, user_id=user.id)
                    write_home_config(db, user_id=user.id)
                except Exception as e:
                    db.rollback()
                    logger.warning(f"[YouTube] Playlists for {user.display_name} not updated: {e}")
            follows.tell_clients(db)
        finally:
            db.close()
    threading.Thread(target=_run, daemon=True, name="youtube-follow-publish").start()


def leave_channel(db: Session, channel: YouTubeChannel, user_id: str) -> dict:
    """Someone stops following a channel: it is gone from their Jellyfin
    (blocked, their row and playlist removed); the last one to leave
    removes it with its files (remove_channel)."""
    uid = follows.norm(user_id)
    if not follows.unfollow(db, channel.id, uid):
        raise HTTPException(404, "Not one of their channels")
    if not follows.follower_ids(db, channel.id):
        return {**remove_channel(db, channel), "removed": True}
    follows.apply_person(db, uid)
    title, slug = channel.title, channel.slug
    user = db.query(TentacleUser).filter(TentacleUser.jellyfin_user_id == uid).first()
    if user:
        threading.Thread(target=_cleanup_for_people, args=(title, slug, [user.id]), daemon=True,
                         name="youtube-unfollow-cleanup").start()
    _live_followers_changed(db, channel)
    return {"success": True, "removed": False}


class Followers(BaseModel):
    people: list


@router.get("/people", dependencies=[Depends(require_admin)])
def youtube_people(db: Session = Depends(get_db), admin: TentacleUser = Depends(get_user_from_request)):
    """Who a channel can be for (admins): everyone who has signed in to Tentacle."""
    return [{"id": u.jellyfin_user_id, "name": u.display_name, "kids": bool(u.kids_level),
             "me": u.jellyfin_user_id == admin.jellyfin_user_id}
            for u in db.query(TentacleUser).order_by(TentacleUser.display_name).all()]


@router.put("/channels/{channel_id}/followers", dependencies=[Depends(require_admin)])
def set_followers(channel_id: int, body: Followers, db: Session = Depends(get_db),
                  admin: TentacleUser = Depends(get_user_from_request)):
    """Who follows a channel (admins: Sources → YouTube). Nobody = removed
    with its files."""
    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == channel_id).first()
    if not channel:
        raise HTTPException(404, "Channel not found")
    known = {u.jellyfin_user_id for u in db.query(TentacleUser).all()}
    want = {follows.norm(p) for p in body.people}
    if want - known:
        raise HTTPException(400, "Pick people who have signed in to Tentacle")
    if not want:
        return {**remove_channel(db, channel), "removed": True}
    now = follows.follower_ids(db, channel.id)
    added = [p for p in want - now
             if follows.follow(db, channel, p, None if p == admin.jellyfin_user_id else admin.display_name)]
    for p in now - want:
        leave_channel(db, channel, p)
    after_follow(db, channel, added, new=False)
    return {"success": True, "followers": sorted(follows.follower_ids(db, channel.id))}


# Indexing runs in the background and is polled. It cannot be a plain request:
# YouTube rate-limits guest extraction, so details are fetched ~5s apart, and a
# first index of 30 videos takes several minutes — far longer than a browser or
# a reverse proxy will wait.
_refresh_state: dict = {
    "running": False, "started_at": None, "finished_at": None,
    "channel": None, "channels_done": 0, "channels_total": 0,
    "new": 0, "written": 0, "retired": 0, "errors": 0, "error_detail": None,
    "channel_total": 0,
    # The current channel's "keep newest N", so progress can say what the
    # entries being looked at are for.
    "keep": None, "kept": 0,
    # True when the run ended with a playlist still shorter than its library:
    # Jellyfin is still importing, and a background loop tops the playlist up
    # as the videos land. The finish toast says so instead of "done".
    "filling": False,
    # Work asked for while a run was in progress. A run that is already
    # under way has its channel list fixed, so a channel added during it is
    # queued and picked up the moment it finishes — never dropped.
    "pending": [], "pending_all": False,
    # Ask Jellyfin to refresh its Live TV guide once the run is done. Set when
    # a channel joined or left the lineup; the streams themselves are found by
    # the index, so the refresh has to come after it.
    "guide_after": False,
}
_refresh_lock = threading.Lock()


def _start_refresh(channel_ids=None, guide: bool = False) -> bool:
    """Index in the background. Returns True if started now, False if queued.

    Either way the work happens: if a run is in progress the request is
    recorded and served as soon as it ends. Callers never have to retry.
    """
    with _refresh_lock:
        if guide:
            _refresh_state["guide_after"] = True
        if _refresh_state["running"]:
            if channel_ids:
                _refresh_state["pending"] = list(
                    set(_refresh_state["pending"]) | set(channel_ids))
            else:
                _refresh_state["pending_all"] = True
            return False
        _refresh_state.update({
            "running": True, "started_at": datetime.utcnow().isoformat(),
            "finished_at": None, "channel": None, "channels_done": 0,
            "channels_total": 0, "new": 0, "written": 0, "retired": 0,
            "errors": 0, "error_detail": None, "channel_total": 0,
            "keep": None, "kept": 0, "filling": False,
            "pending": [], "pending_all": False,
        })
    threading.Thread(target=_run_refresh, args=(channel_ids,), daemon=True,
                     name="youtube-refresh").start()
    return True


def resume_unfinished_channels() -> list:
    """Index again the channels whose first index never finished. Returns their ids.

    The refresh queue lives in memory, so a restart during a channel's first
    index (an update, a crash) left it half-added: rows but no files, no
    playlist, and a card saying its videos were being fetched, until the next
    scheduled check, or for good with background checks off (#288). Run once
    after start-up. So is a channel listed in full whose library videos have no
    files yet: the listing is saved before they are written. Anything else is
    never queued, so a normal restart sends nothing; a pause after a bot check
    still applies.
    """
    from models.database import SessionLocal
    db = SessionLocal()
    try:
        if get_setting(db, "youtube_enabled", "false") != "true" or not client.available():
            return []
        # Never checked at all, not "never listed in full": last_full_check came
        # with the feed checks, so on the first start after an upgrade from an
        # older build it is empty on every channel, and all of them were
        # listed and published again a minute after start-up.
        # The listing is saved before the files are written and the playlists
        # made, so a restart in that stretch left library videos with no files,
        # on a channel already marked as listed. Those are finished too.
        unwritten = db.query(YouTubeVideo.channel_fk).filter(
            YouTubeVideo.removed_at.is_(None),
            YouTubeVideo.strm_path.is_(None),
            indexer.is_library_status(YouTubeVideo.live_status))
        ids = [c.id for c in db.query(YouTubeChannel.id).filter(
            YouTubeChannel.enabled == True,  # noqa: E712
            or_(YouTubeChannel.last_checked.is_(None),
                YouTubeChannel.id.in_(unwritten))).all()]
    finally:
        db.close()
    if ids:
        logger.info(f"[YouTube] {len(ids)} channel(s) were not finished (a restart cut their "
                    f"first index or the writing of their files short); indexing them now")
        _start_refresh(channel_ids=ids)
    return ids


def _note_channel_error(db: Session, channel: YouTubeChannel, exc: Exception, title: str = None) -> None:
    """Record a failed sync on the channel as well as on the run.

    The run's copy lives in a toast that is gone a few seconds later, and only
    listing failures inside index_channel ever reached the channel itself — so a
    crash anywhere after indexing (writing files, the guide, retention) left
    "indexed with 1 error" on screen and nothing anywhere to say what it was.

    The channel may have been removed meanwhile: then there is nothing to record
    on it. Reading its title for the message used to raise ObjectDeletedError
    here and end the whole run (#278).
    """
    from sqlalchemy import inspect as sa_inspect
    detail = f"{type(exc).__name__}: {exc}" if not str(exc) else str(exc)
    if title is None:
        from services.youtube.sync import channel_ref
        title = (channel_ref(channel) or (None, "a removed channel"))[1]
    _refresh_state["errors"] += 1
    _refresh_state["error_detail"] = f"{title}: {detail}"
    try:
        db.rollback()
        identity = sa_inspect(channel).identity
        live = db.get(YouTubeChannel, identity[0]) if identity else None
        if live is None:
            return
        live.last_error = detail[:400]
        live.error_count = (live.error_count or 0) + 1
        db.commit()
    except Exception:                       # never let bookkeeping mask the real error
        logger.debug("[YouTube] Could not record the channel error", exc_info=True)


def _run_refresh(channel_ids=None):
    """The background runner. Keeps going while work was queued behind it."""
    while True:
        try:
            _run_refresh_once(channel_ids)
        except Exception as e:                  # the loop's state must always be reset
            logger.error(f"[YouTube] Refresh run crashed: {e}", exc_info=True)
        with _refresh_lock:
            pending, pending_all = _refresh_state["pending"], _refresh_state["pending_all"]
            _refresh_state["pending"], _refresh_state["pending_all"] = [], False
            if not pending and not pending_all:
                _refresh_state["channel"] = None
                _refresh_state["finished_at"] = datetime.utcnow().isoformat()
                _refresh_state["running"] = False
                logger.info(f"[YouTube] Refresh finished: {_refresh_state['new']} new video(s)")
                return
            _refresh_state.update({"channels_done": 0, "channels_total": 0, "channel_total": 0})
        channel_ids = None if pending_all else pending


# Seconds between two channels in a refresh someone started (random in range).
MANUAL_CHANNEL_GAP_SECONDS = (2.0, 6.0)


def _run_refresh_once(channel_ids=None):
    """Index the given channels (or every enabled one) with its own session."""
    from models.database import SessionLocal
    from services.youtube import livetv as yt_livetv
    from services.youtube.sync import base_url, channel_ref, publish_to_jellyfin, sync_channel

    db = SessionLocal()
    try:
        base = base_url(db)
        query = db.query(YouTubeChannel).filter(YouTubeChannel.enabled == True)  # noqa: E712
        if channel_ids:
            query = query.filter(YouTubeChannel.id.in_(channel_ids))
        channels = query.all()
        _refresh_state["channels_total"] = len(channels)
        changed = []
        for i, channel in enumerate(channels):
            if traffic.paused():
                problem = traffic.proxy_problem()
                logger.info(f"[YouTube] Refresh stopped: the saved proxy can't be used ({problem})" if problem
                            else "[YouTube] Refresh stopped: YouTube requests are paused after a bot check")
                if problem:
                    _refresh_state["errors"] += 1
                    _refresh_state["error_detail"] = f"The saved proxy can't be used: {problem}"
                break
            if i:
                # A few seconds apart, never at a fixed beat: someone waits on
                # this, but a burst of listings is what YouTube flags.
                import time as _time
                _time.sleep(traffic.spacing(*MANUAL_CHANNEL_GAP_SECONDS))
            ref = channel_ref(channel)
            if ref is None:
                # Removed from the page while this run was on an earlier one.
                _refresh_state["channels_done"] += 1
                continue
            title = ref[1]
            _refresh_state["channel"] = title
            _refresh_state["keep"] = channel.keep_count or 10
            _refresh_state["kept"] = 0
            channel_base = _refresh_state["new"]

            def _progress(kept, keep):
                # In the user's terms: how many of the newest N are in hand.
                _refresh_state["kept"] = kept
                _refresh_state["keep"] = keep

            r_written = 0
            try:
                r = sync_channel(db, channel, base, on_progress=_progress)
                _refresh_state["new"] = channel_base + r.get("new", 0)
                _refresh_state["written"] += r.get("written", 0)
                _refresh_state["retired"] += r.get("retired", 0)
                r_written = r.get("written", 0) + r.get("retired", 0)
            except YouTubeError as e:
                _note_channel_error(db, channel, e, title)
                logger.warning(f"[YouTube] Refresh failed for '{title}': {e}")
            except Exception as e:
                db.rollback()
                if channel_ref(channel) is None:
                    # Removed while it was being indexed: its work simply ends.
                    logger.info(f"[YouTube] '{title}' was removed during its refresh")
                else:
                    _note_channel_error(db, channel, e, title)
                    logger.error(f"[YouTube] Refresh crashed for '{title}': {e}", exc_info=True)
            if r_written:
                changed.append(channel)
            _refresh_state["channels_done"] += 1
        # A channel removed during the run is not published either.
        changed = [c for c in changed if channel_ref(c)]
        channels = [c for c in channels if channel_ref(c)]

        # Publish when something changed — or whenever specific channels were
        # asked for, which is what a newly added one is: its playlist has to
        # exist even if every video it listed turned out to be excluded.
        if changed or channel_ids:
            try:
                _refresh_state["channel"] = "publishing to Jellyfin"
                _refresh_state["keep"] = None
                # The stage is shown in the toast, so a wait says what it is
                # waiting for rather than sitting on "publishing".
                result = publish_to_jellyfin(
                    db, changed or list(channels),
                    on_stage=lambda msg: _refresh_state.__setitem__("channel", msg))
                _refresh_state["filling"] = bool((result or {}).get("short"))
            except Exception as e:
                logger.warning(f"[YouTube] Publish to Jellyfin failed: {e}")

        with _refresh_lock:
            guide = _refresh_state["guide_after"]
            _refresh_state["guide_after"] = False
        if guide:
            _refresh_state["channel"] = "refreshing the Jellyfin guide"
            _refresh_state["keep"] = None
            yt_livetv.refresh_jellyfin_guide(db)

        # Whatever else happened, make sure every user has every channel's
        # playlist and that none is behind its library. This is what "Check
        # for new videos" is for when something looks missing.
        try:
            from services.youtube.sync import reconcile_playlists
            _refresh_state["channel"] = "checking playlists"
            _refresh_state["keep"] = None
            reconcile_playlists(db)
        except Exception as e:
            logger.warning(f"[YouTube] Playlist check failed: {e}")
    finally:
        db.close()


@router.post("/refill", dependencies=[Depends(require_admin)])
def refill(db: Session = Depends(get_db)):
    """Fill any channel playlist that holds fewer videos than the library.

    The state this fixes: Jellyfin took longer to import the videos than the
    publish step waited, so the playlist was filled with nothing and is being
    topped up in the background. That top-up runs on its own, but "it will
    fill in eventually" is not an answer anyone should have to accept when
    Jellyfin already has the videos — this fills it now.
    """
    from services.youtube.sync import reconcile_playlists
    fixed, behind = reconcile_playlists(db, report=True)
    return {"refilled": fixed, "still_behind": behind}


@router.post("/reprobe", dependencies=[Depends(require_admin)])
def reprobe(db: Session = Depends(get_db)):
    """Make Jellyfin re-read every YouTube video's streams.

    Jellyfin probes a .strm once and reuses the result, so an item scanned while
    Tentacle was serving something different keeps playing by the old
    description — which surfaces as a playback error with nothing wrong on
    either side now. This bumps each file's modified time and asks for a scan,
    which is what makes Jellyfin probe it again.
    """
    from services.jellyfin import JellyfinService

    # An explicit re-probe should really try again, not hit a back-off.
    resolver.clear_failures()
    touched = 0
    for video in db.query(YouTubeVideo).filter(
        YouTubeVideo.removed_at.is_(None),
        YouTubeVideo.strm_path.isnot(None),
    ).all():
        if library.touch_strm(video):
            touched += 1

    scanned = False
    url = get_setting(db, "jellyfin_url", "")
    key = get_setting(db, "jellyfin_api_key", "")
    if url and key:
        try:
            JellyfinService(url, key, get_setting(db, "jellyfin_user_id", "")).trigger_library_scan()
            scanned = True
        except Exception as e:
            logger.warning(f"[YouTube] Could not trigger a Jellyfin scan: {e}")

    logger.info(f"[YouTube] Marked {touched} video(s) for re-probe; scan={scanned}")
    return {"touched": touched, "scan_triggered": scanned}


@router.post("/refresh", dependencies=[Depends(require_admin)])
def refresh_now(db: Session = Depends(get_db)):
    """Start indexing in the background. Poll /refresh/status for progress."""
    if not client.available():
        raise HTTPException(400, "yt-dlp is not installed in this image")
    from services.youtube.sync import base_url
    if not base_url(db):
        raise HTTPException(
            400,
            "Could not work out Tentacle's address. Point the Jellyfin plugin at Tentacle, "
            "or set the address in Settings → Integrations.",
        )

    started = _start_refresh()
    return {"started": started, "queued": not started}


@router.get("/refresh/status", dependencies=[Depends(require_admin)])
def refresh_status():
    state = {k: v for k, v in _refresh_state.items() if k not in ("pending", "pending_all")}
    state["queued"] = len(_refresh_state["pending"]) + (1 if _refresh_state["pending_all"] else 0)
    return state


@router.delete("/channels/{channel_id}", dependencies=[Depends(require_admin)])
def delete_channel(channel_id: int, db: Session = Depends(get_db)):
    """Remove a channel for everyone (admins), and everything that came from it."""
    channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == channel_id).first()
    if not channel:
        raise HTTPException(404, "Channel not found")
    return remove_channel(db, channel)


def remove_channel(db: Session, channel: YouTubeChannel) -> dict:
    """Remove a channel and everything that came from it (also when its
    last follower leaves).

    The files go, so Jellyfin's scan drops the items; the playlist stops being
    desired, so the next sync removes it and its home rows. Leaving any of that
    behind — the old opt-in "also delete files?" — meant a channel that was
    gone from this page but still all over Jellyfin.
    """
    channel_id = channel.id
    removed = 0
    for video in db.query(YouTubeVideo).filter(YouTubeVideo.channel_fk == channel.id).all():
        removed += library.remove_video(video)
    # ...and the channel's own folder, which the per-video removals leave empty.
    library.remove_channel_folder(channel.title)
    title, was_live, channel_slug = channel.title, bool(channel.live_enabled), channel.slug
    if was_live:
        from models.database import EPGProgram
        from services.youtube import livetv as yt_livetv
        db.query(EPGProgram).filter(
            EPGProgram.channel_id == yt_livetv.epg_channel_id(channel)
        ).delete(synchronize_session=False)
    from models.database import YouTubeFollow
    db.query(YouTubeFollow).filter(YouTubeFollow.channel_fk == channel_id).delete(synchronize_session=False)
    db.delete(channel)   # cascades to videos
    db.flush()
    # ...and any row a running refresh committed after the videos above were
    # read. SQLite does not enforce the foreign key, so it would outlive the
    # channel and block that video for the channel added again (#278).
    db.query(YouTubeVideo).filter(YouTubeVideo.channel_fk == channel_id).delete(synchronize_session=False)
    db.commit()
    logger.info(f"[YouTube] Removed channel '{title}' ({removed} file(s) deleted)")

    threading.Thread(target=_cleanup_after_remove, args=(title, was_live, channel_slug), daemon=True,
                     name="youtube-remove-cleanup").start()
    return {"success": True, "files_deleted": removed}


def _cleanup_after_remove(title: str, was_live: bool, slug: str = None) -> None:
    """Take a removed channel out of Jellyfin entirely: rows, playlist, items, guide.

    Every step stands on its own and is logged, because a removal that stops
    halfway is the worst outcome — gone from this page, still all over
    Jellyfin. Two of these steps are deliberate rather than left to the
    regular sync: a home row whose playlist vanishes is normally kept for
    days (right for a blip, wrong for a removal), and the playlist is deleted
    by the id Tentacle recorded for it, never by name, so a user's own
    playlist that happens to share the channel's name is never touched.
    """
    from models.database import SessionLocal
    from services.jellyfin import JellyfinService
    from services.smartlists import _notify_jellyfin_plugin, bump_playlist_version
    from services.youtube import livetv as yt_livetv
    from services.youtube.sync import youtube_library_id

    db = SessionLocal()
    try:
        url = get_setting(db, "jellyfin_url", "")
        key = get_setting(db, "jellyfin_api_key", "")
        jf = JellyfinService(url, key, get_setting(db, "jellyfin_user_id", "")) if url and key else None

        _drop_for_people(db, jf, title, slug, db.query(TentacleUser).all())

        try:
            bump_playlist_version()
            _notify_jellyfin_plugin(db)
        except Exception as e:
            logger.warning(f"[YouTube] Could not notify clients: {e}")

        # 4. The items: their files are gone, so a scan drops them from the library.
        if jf:
            try:
                jf.trigger_library_scan(youtube_library_id(jf))
            except Exception as e:
                logger.warning(f"[YouTube] Could not trigger a Jellyfin scan: {e}")

        # 5. The Live TV channel: it left the lineup, so the guide has to be re-read.
        if was_live:
            yt_livetv.refresh_jellyfin_guide(db)
        logger.info(f"[YouTube] Cleanup after removing '{title}' finished")
    finally:
        db.close()


def _cleanup_for_people(title: str, slug: str, user_ids: list) -> None:
    """Take a channel out of these people's Jellyfin (they stopped following
    it): their home row, hero and playlist, and tell their apps."""
    from models.database import SessionLocal
    from services.jellyfin import JellyfinService
    db = SessionLocal()
    try:
        url = get_setting(db, "jellyfin_url", "")
        key = get_setting(db, "jellyfin_api_key", "")
        jf = JellyfinService(url, key, get_setting(db, "jellyfin_user_id", "")) if url and key else None
        _drop_for_people(db, jf, title, slug,
                         db.query(TentacleUser).filter(TentacleUser.id.in_(list(user_ids))).all())
        follows.tell_clients(db)
    except Exception as e:
        logger.warning(f"[YouTube] Cleanup after unfollowing '{title}' failed: {e}")
    finally:
        db.close()


def _drop_for_people(db: Session, jf, title: str, slug: str, users: list) -> None:
    """A channel's home row, hero and playlist out of each person's Jellyfin.
    Every step stands on its own and is logged (see _cleanup_after_remove)."""
    from routers.smartlists import _read_home_json, _write_home_json
    from services.smartlists import (
        _get_smartlists_with_playlist_ids, home_config_lock, sync_smartlists, write_home_config,
    )
    for user in users:
        # The playlist id Tentacle recorded, captured before the sync below
        # removes the folder that holds it.
        # Found by the channel's own tag ("yt:<slug>"), never by name: a
        # user's own playlist called "Cooking" is not the YouTube channel
        # "Cooking", and matching by name deleted it, with its home row and
        # hero (#52). Without a slug (an older caller), only YouTube
        # playlists are considered.
        smartlists = _get_smartlists_with_playlist_ids(db, user_id=user.id)
        if slug:
            recorded = next((p["playlist_id"] for p in smartlists
                             if f"yt:{slug}" in (p.get("yt_tags") or [])), None)
        else:
            recorded = next((p["playlist_id"] for p in smartlists
                             if p.get("is_youtube") and p["name"] == title), None)

        # 1. The home row and, if it pointed here, the hero — explicitly.
        try:
            with home_config_lock:
                config = _read_home_json(user) or {}
                rows = config.get("rows") or []
                # By playlist id only. No recorded playlist means there is no
                # row of this channel to find, and a same-named row is someone
                # else's.
                kept = [r for r in rows if not (recorded and r.get("playlist_id") == recorded)]
                hero = config.get("hero") or {}
                hero_hit = bool(recorded) and hero.get("playlist_id") == recorded
                if len(kept) != len(rows) or hero_hit:
                    for i, r in enumerate(kept, start=1):
                        r["order"] = i
                    config["rows"] = kept
                    if hero_hit:
                        config["hero"] = {"enabled": False, "playlist_id": "", "display_name": ""}
                    _write_home_json(user, config)
                    logger.info(f"[YouTube] Removed '{title}' from user {user.id}'s home screen")
        except Exception as e:
            logger.warning(f"[YouTube] Could not remove '{title}' row for user {user.id}: {e}")

        # 2. The playlist: no longer desired, so the sync's orphan cleanup
        #    deletes it and its folder.
        try:
            sync_smartlists(db, user_id=user.id)
        except Exception as e:
            logger.warning(f"[YouTube] Playlist cleanup for user {user.id} failed: {e}")

        # 3. If Jellyfin still has the playlist Tentacle recorded, delete it.
        if jf and recorded:
            try:
                if any(p.get("Id") == recorded for p in jf.get_playlists(user.jellyfin_user_id) or []):
                    # Only a playlist Tentacle made (#152).
                    if jf.delete_tentacle_playlist(recorded, user.jellyfin_user_id):
                        logger.info(f"[YouTube] Deleted leftover Jellyfin playlist {recorded} ('{title}')")
            except Exception as e:
                logger.warning(f"[YouTube] Could not check Jellyfin playlists for user {user.id}: {e}")

        try:
            write_home_config(db, user_id=user.id)
        except Exception as e:
            logger.warning(f"[YouTube] Home config rewrite for user {user.id} failed: {e}")
