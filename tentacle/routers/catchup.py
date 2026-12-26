"""Live TV catch-up (#867): replay what a channel aired, or the programme on
now from its beginning (services/catchup.py has the provider side).

Signed-in people, for channels of their own lineup:

- GET  /api/live/catchup/channels          which of my channels have catch-up, and how many days
- GET  /api/live/catchup/programmes?item_id=  what such a channel aired that can be replayed
- POST /api/live/catchup                   {item_id, start, end, title?} -> a replay (its id)
- GET  /api/live/catchup/{id}/stream.ts?at=  the replay as MPEG-TS (the TV app)
- GET  /api/live/catchup/{id}/web.mp4?at=    the same as fragmented MP4 (a browser)

A replay's address is unguessable (the id), like multi-view's, because a
player can't send credentials. `at` (UTC epoch seconds) is where to read
from: panels address a replay by the minute, so it is floored to the
minute; seeking is a new read at a later `at`. A read takes one provider
connection through the same broker as films ("vod"): a recording outranks
it and stops it, and with recording protection on it waits for none.
Nothing to set: a channel whose provider keeps an archive has catch-up.
"""
import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from models.database import EPGProgram, LiveChannel, Provider, TentacleUser, get_db
from routers.auth import get_user_from_request
from services import catchup as C

logger = logging.getLogger(__name__)
router = APIRouter()

SESSION_SECONDS = 12 * 3600
PIECE = 188 * 512
_TS_HEADERS = {"Cache-Control": "no-cache, no-store"}


@dataclass
class Replay:
    id: str
    user_id: str
    channel_id: int
    start: int
    end: int
    days: int
    title: str
    created: float = field(default_factory=time.monotonic)
    read: "Optional[_Read]" = None   # the read now running (a seek replaces it)


_replays: "dict[str, Replay]" = {}


def _uid(user: TentacleUser) -> str:
    return (user.jellyfin_user_id or "").replace("-", "").lower()


def _sweep() -> None:
    now = time.monotonic()
    for k in [k for k, r in _replays.items() if now - r.created > SESSION_SECONDS]:
        _replays.pop(k, None)


def _now() -> int:
    return int(time.time())


def _epoch(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


# ── Which channels ────────────────────────────────────────────────────────

def _my_channels(db: Session, user: TentacleUser) -> list:
    """[(item_id, key, LiveChannel)] for each channel of this person's lineup
    that plays a LiveChannel now (networks: their chosen variant, for the
    person's place)."""
    import re
    from routers.my_livetv import my_lineup
    from services import livetv_lineups as L
    from services import livetv_tuners as T
    entries = my_lineup(db, user)
    url = T.all_tuner_url(db)
    item_of = {k: i for i, k in (L.item_ids_for(url, entries) if url else {}).items()}
    nets, places, direct = {}, set(), {}
    for e in entries:
        path = e.get("stream_path") or ""
        m = re.fullmatch(r"/api/live/stream/(\d+)", path)
        if m:
            direct[e["key"]] = int(m.group(1))
            continue
        m = re.fullmatch(r"/api/live/net/(\d+)(?:/at/([^/]+))?", path)
        if m:
            nets[e["key"]] = (int(m.group(1)), m.group(2))
            if m.group(2):
                places.add(m.group(2))
    if nets:
        from services import livetv_catalog as CAT
        CAT.ensure_fresh(db)
        chosen = CAT.chosen_variants(db)
        at = CAT.place_variants(db, sorted(places)) if places else {}
        for key, (nid, slug) in nets.items():
            cid = chosen.get(nid)
            if cid is not None and slug:
                cid = at.get(slug, {}).get(nid, cid)
            if cid is not None:
                direct[key] = cid
    rows = {}
    ids = sorted(set(direct.values()))
    for i in range(0, len(ids), 500):
        for ch in db.query(LiveChannel).filter(LiveChannel.id.in_(ids[i:i + 500])).all():
            rows[ch.id] = ch
    out = []
    for e in entries:
        ch = rows.get(direct.get(e["key"]))
        if ch is not None:
            out.append((item_of.get(e["key"], ""), e["key"], ch))
    return out


def _channel_for_item(db: Session, user: TentacleUser, item_id: str) -> LiveChannel:
    want = (item_id or "").replace("-", "").lower()
    for item, key, ch in _my_channels(db, user):
        if want and (item == want or key == item_id):
            return ch
    raise HTTPException(404, "This channel isn't in your Live TV")


@router.get("/api/live/catchup/channels")
def catchup_channels(user: TentacleUser = Depends(get_user_from_request), db: Session = Depends(get_db)):
    """My channels that have catch-up: [{item_id, key, days}]."""
    out = [{"item_id": item, "key": key, "days": ch.catchup_days}
           for item, key, ch in _my_channels(db, user) if ch.catchup_days]
    return {"channels": out}


# ── What can be replayed ──────────────────────────────────────────────────

def _guide_id(db: Session, ch: LiveChannel) -> Optional[str]:
    try:
        from services.livetv_catalog import variant_guides
        gid = variant_guides(db).get(ch.id)
    except Exception:
        gid = None
    return gid or ch.guide_epg_id


@router.get("/api/live/catchup/programmes")
def catchup_programmes(item_id: str, user: TentacleUser = Depends(get_user_from_request),
                       db: Session = Depends(get_db)):
    """What this channel aired that its archive still has, newest first (the
    programme on now first of all, with "now": true)."""
    ch = _channel_for_item(db, user, item_id)
    if not ch.catchup_days:
        return {"days": 0, "programmes": []}
    now = _now()
    oldest, newest = C.window(ch.catchup_days, now)
    gid = _guide_id(db, ch)
    progs = []
    if gid:
        rows = (db.query(EPGProgram)
                .filter(EPGProgram.channel_id == gid,
                        EPGProgram.stop > datetime.utcfromtimestamp(oldest + 60),
                        EPGProgram.start <= datetime.utcfromtimestamp(newest))
                .order_by(EPGProgram.start.desc()).limit(2000).all())
        seen = set()
        for p in rows:
            s, e = _epoch(p.start), _epoch(p.stop)
            if s in seen:
                continue
            seen.add(s)
            progs.append({"title": p.title or ch.guide_name, "sub_title": p.sub_title,
                          "description": p.description, "category": p.category,
                          "start": s, "end": e, "now": s <= now < e,
                          "partial": s < oldest})
    return {"days": ch.catchup_days, "oldest": oldest, "programmes": progs}


# ── A replay ──────────────────────────────────────────────────────────────

class OpenBody(BaseModel):
    item_id: str
    start: int            # UTC epoch seconds (ms accepted)
    end: int
    title: str = ""


def _secs(v: int) -> int:
    v = int(v)
    return v // 1000 if v > 10 ** 11 else v


@router.post("/api/live/catchup")
def open_replay(body: OpenBody, user: TentacleUser = Depends(get_user_from_request),
                db: Session = Depends(get_db)):
    """A replay of the programme body.start..body.end on a channel of my
    lineup: {id, start, end, oldest, at}. 409 when it isn't in the archive."""
    ch = _channel_for_item(db, user, body.item_id)
    if not ch.catchup_days:
        raise HTTPException(409, "This channel can't replay what it aired")
    start, end, now = _secs(body.start), _secs(body.end), _now()
    planned = C.plan(ch.catchup_days, start, end, None, now)
    if planned is None:
        raise HTTPException(409, "This programme can't be replayed: it hasn't started yet, "
                                 "or it's older than the channel keeps")
    _sweep()
    rid = secrets.token_urlsafe(24)
    _replays[rid] = Replay(rid, _uid(user), ch.id, start, max(end, start + 60), ch.catchup_days,
                           (body.title or "").strip()[:200] or ch.guide_name)
    oldest, _ = C.window(ch.catchup_days, now)
    logger.info(f"[CatchUp] {user.display_name or user.jellyfin_user_id}: {ch.guide_name} "
                f"from {datetime.utcfromtimestamp(planned['at']).isoformat()}Z")
    return {"id": rid, "start": start, "end": end, "oldest": oldest, "at": planned["at"],
            "title": _replays[rid].title, "channel": ch.guide_name}


def _replay(rid: str) -> Replay:
    r = _replays.get(rid)
    if r is None or time.monotonic() - r.created > SESSION_SECONDS:
        raise HTTPException(404, "This replay has ended")
    return r


def _clock(db: Session, provider: Provider, source: str):
    """The panel clock for an xc address: from the last login answer, else
    one login read now (an M3U provider never logs in on its own)."""
    from routers.livetv import panel_clock_of, _remember_output_formats
    clock = panel_clock_of(db, provider.id)
    if clock is not None or not (source or "xc").startswith("xc"):
        return clock
    if provider.provider_type == "xtream" or (provider.server_url and provider.username):
        try:
            from services.xtream_client import XtreamClient
            client = XtreamClient(provider.server_url, provider.username, provider.password or "",
                                  user_agent=provider.user_agent or "TiviMate/4.7.0 (Linux; Android 12)")
            try:
                info = client.authenticate() or {}
            finally:
                client.close()
            _remember_output_formats(db, provider.id, info)
            db.commit()
            clock = panel_clock_of(db, provider.id)
        except Exception as e:
            from services.log_redaction import redact
            logger.info(f"[CatchUp] panel clock not read: {redact(str(e))}")
    return clock


async def _open_upstream(url: str, user_agent: str, guard) -> "tuple[httpx.AsyncClient, httpx.Response]":
    from routers.livetv import _MAX_STREAM_REDIRECTS
    from services.ssrf import check_url, refusal_text
    from urllib.parse import urljoin
    client = httpx.AsyncClient(follow_redirects=False,
                               timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0))
    current = url
    try:
        for _ in range(_MAX_STREAM_REDIRECTS):
            allowed, why = await check_url(guard, current)
            if not allowed:
                raise HTTPException(502, refusal_text(why, "Replay address"))
            resp = await client.send(client.build_request("GET", current, headers={"User-Agent": user_agent}),
                                     stream=True)
            if resp.status_code not in (301, 302, 303, 307, 308):
                return client, resp
            location = resp.headers.get("location")
            await resp.aclose()
            if not location:
                raise HTTPException(502, "The provider's replay redirect had no address")
            current = urljoin(current, location)
        raise HTTPException(502, "Too many redirects")
    except BaseException:
        await client.aclose()
        raise


class _Read:
    """One read of a replay: its provider connection, its lease, and when it stops."""

    def __init__(self, replay: Replay):
        self.replay = replay
        self.stop = asyncio.Event()
        self.done = asyncio.Event()
        self.lease = None
        self.client = None
        self.resp = None

    async def close(self):
        from routers import livetv as LT
        if self.done.is_set():
            return
        self.done.set()
        for c in (self.resp, self.client):
            if c is not None:
                try:
                    await c.aclose()
                except BaseException:
                    pass
        LT._stream_slots.release_lease(self.lease)
        self.lease = None


def _owner(rid: str, channel_id: int) -> str:
    """The lease's name (logged, shown on the dashboard): never the replay id,
    which is what lets a player open the replay."""
    import hashlib
    return f"catchup:{channel_id}:{hashlib.sha256(rid.encode()).hexdigest()[:8]}"


async def _start_read(rid: str, at: Optional[int], db: Session) -> _Read:
    from routers import livetv as LT
    r = _replay(rid)
    ch = db.get(LiveChannel, r.channel_id)
    if ch is None or not ch.catchup_days:
        raise HTTPException(404, "This channel no longer has catch-up")
    provider = db.get(Provider, ch.provider_id)
    if provider is None:
        raise HTTPException(404, "This channel's provider is gone")
    now = _now()
    planned = C.plan(ch.catchup_days, r.start, r.end, _secs(at) if at else None, now)
    if planned is None:
        raise HTTPException(409, "That part is no longer in the archive")
    clock = await asyncio.to_thread(_clock, db, provider, ch.catchup_source or "xc")
    url = C.replay_url(ch.stream_url, ch.catchup_source, planned["at"], planned["seconds"], clock, now)
    if not url:
        raise HTTPException(409, "This channel's replay address couldn't be made")

    # One read per replay: a seek ends the read before it (and gives its
    # connection back) before the new one asks for one.
    old = r.read
    if old is not None:
        old.stop.set()
        await old.close()
    read = _Read(r)
    r.read = read

    limit = LT.overall_stream_limit(db)
    provider_limit = LT.provider_stream_limit(db, provider)
    LT._stream_slots.set_protect(LT._protect_recordings(db))
    try:
        read.lease = await LT._stream_slots.acquire_lease(
            limit, LT._SLOT_WAIT_SECONDS, "vod", _owner(rid, ch.id), provider_id=provider.id,
            provider_limit=provider_limit, account=LT._account_key(provider))
    except LT.RecordingProtected:
        read.done.set()
        raise HTTPException(503, LT.PROTECTED_REFUSAL_DETAIL)
    if read.lease is None:
        read.done.set()
        LT._stream_slots.refused += 1
        raise HTTPException(503, "The provider is busy: a recording or live stream has the connection. "
                                 "Try again in a minute.")
    read.lease.provider_id, read.lease.channel_id = provider.id, ch.id
    read.lease.on_preempt = read.stop.set
    try:
        from services.m3u_source import guard_origin
        from services.ssrf import lan_origin_guard
        guard = await asyncio.to_thread(lan_origin_guard, guard_origin(provider))
        ua = provider.user_agent or "TiviMate/4.7.0 (Linux; Android 12)"
        read.client, read.resp = await _open_upstream(url, ua, guard)
        if read.resp.status_code != 200:
            code = read.resp.status_code
            logger.warning(f"[CatchUp] {ch.guide_name}: the provider answered {code} for the replay")
            raise HTTPException(502 if code < 500 else 503,
                                "The provider didn't play this replay" + (" (it may be too old)" if code == 404 else ""))
        ctype = (read.resp.headers.get("content-type") or "").lower()
        if "mpegurl" in ctype:
            logger.warning(f"[CatchUp] {ch.guide_name}: the provider answers replays as HLS (not supported)")
            raise HTTPException(502, "This provider's replays come in a format Tentacle can't play yet")
    except BaseException:
        await read.close()
        raise
    logger.info(f"[CatchUp] {ch.guide_name}: reading from "
                f"{datetime.utcfromtimestamp(planned['at']).isoformat()}Z for {planned['seconds'] // 60} min")
    return read


async def _bytes(read: _Read):
    """The replay's bytes until the provider ends it, the player goes, a
    recording takes the connection, or a seek replaces the read."""
    it = read.resp.aiter_bytes(PIECE)
    try:
        while not read.stop.is_set():
            nxt = asyncio.ensure_future(it.__anext__())
            stop = asyncio.ensure_future(read.stop.wait())
            done, _ = await asyncio.wait({nxt, stop}, return_when=asyncio.FIRST_COMPLETED)
            if nxt not in done:
                nxt.cancel()
                stop.cancel()
                break
            stop.cancel()
            try:
                piece = nxt.result()
            except StopAsyncIteration:
                break
            yield piece
    except asyncio.CancelledError:
        pass
    except Exception as e:      # the connection closed under it (a seek), or the provider cut it
        logger.debug(f"[CatchUp] read ended: {type(e).__name__}")
    finally:
        await read.close()


class _ReadResponse(StreamingResponse):
    """Gives the read's connection back however the response ends (one
    cancelled before its generator ran included: see multiview._PreviewResponse)."""

    def __init__(self, body, read: _Read, media_type: str):
        super().__init__(body, media_type=media_type, headers=_TS_HEADERS)
        self._read = read

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                try:
                    await close()
                except BaseException:
                    pass
            await self._read.close()


@router.get("/api/live/catchup/{rid}/stream.ts")
async def replay_ts(rid: str, at: int = 0, db: Session = Depends(get_db)):
    read = await _start_read(rid, at or None, db)
    return _ReadResponse(_bytes(read), read, "video/mp2t")


def web_args(ffmpeg: str) -> list:
    """A replay (MPEG-TS on stdin) as fragmented MP4 a browser plays: the
    picture copied, the first sound track as stereo AAC."""
    from services.web_stream import FMP4
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-fflags", "+genpts+discardcorrupt", "-analyzeduration", "2000000", "-probesize", "3000000",
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "160k"] + FMP4


@router.get("/api/live/catchup/{rid}/web.mp4")
async def replay_web(rid: str, at: int = 0, db: Session = Depends(get_db)):
    from services import multiview as MV
    from services import web_stream as WS
    ffmpeg = MV._ffmpeg()
    if not ffmpeg:
        raise HTTPException(503, "Replays in a browser need ffmpeg on the Tentacle server.")
    read = await _start_read(rid, at or None, db)
    return _ReadResponse(WS.fmp4(_bytes(read), web_args(ffmpeg)), read, "video/mp4")
