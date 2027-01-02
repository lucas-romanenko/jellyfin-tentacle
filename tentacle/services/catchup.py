"""Live TV catch-up (#867): replay what a channel aired, or the programme on
now from its beginning, from the provider's own archive.

Many IPTV panels keep what some channels aired for a few days. Which ones,
and for how long, comes with the channel list Tentacle already reads:

- Xtream: `tv_archive` (0/1) and `tv_archive_duration` (days) on each
  stream of get_live_streams.
- M3U: `catchup="xc|default|append|shift|flussonic"`, `catchup-days`,
  `catchup-source` (a URL template), and the older `tvg-rec` / `timeshift`
  (days, Xtream-style).

Stored per channel as `catchup_days` and `catchup_source` ("xc" or the
M3U mode plus its template, see `source_for_m3u`). Nothing to set anywhere:
a channel with an archive shows it, one without doesn't.

The replay address is built here, server-side only (it carries the login):

- xc: `{server}/timeshift/{user}/{pass}/{minutes}/{YYYY-MM-DD:HH-MM}/{id}.ts`,
  made from the channel's own stream URL (`/live/u/p/id.ext` or
  `/u/p/id`), so a provider's address switch carries over. The start is
  in the PANEL's local time: `panel_clock` reads it from the login answer
  (`server_info.timezone`, checked against `time_now` vs `timestamp_now`).
- default / append: `catchup-source` with its placeholders filled
  ({utc}, {lutc}, {start}, {end}, {duration}, {offset}, ${start}, ${end},
  {Y}{m}{d}{H}{M}{S}, {utcend}, ...); append adds it to the stream URL.
- shift: the stream URL plus `utc=<start>&lutc=<now>`.
- flussonic: `<stream>/archive-<start>-<seconds>.ts`.

Replays are read as MPEG-TS; a provider answering with an HLS playlist is
refused with a plain message (not supported yet).

Panels address a replay by the minute, so every start is floored to a whole
minute (`floor_minute`): a player knows where it is from that alone.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

# Programmes run over their guide slot (games above all): a replay asks for
# this much more than the slot, so the end is never cut off.
END_PAD_SECONDS = 15 * 60
# A replay is never shorter than this (a seek near the end still plays).
MIN_SECONDS = 5 * 60
# The newest minute a panel has archived is still being written.
LIVE_EDGE_SECONDS = 60
# Longest archive believed (some panels write 999 for "no limit").
MAX_DAYS = 14


def floor_minute(t: int) -> int:
    return int(t) // 60 * 60


def archive_days(value) -> Optional[int]:
    """A days count from a provider field, or None (no archive)."""
    try:
        n = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return min(n, MAX_DAYS)


def xtream_days(stream: dict) -> Optional[int]:
    """Archive days of an Xtream get_live_streams entry, or None."""
    if str(stream.get("tv_archive", "0")).strip() not in ("1", "true", "True"):
        return None
    return archive_days(stream.get("tv_archive_duration")) or 1


_M3U_MODES = ("xc", "default", "append", "shift", "flussonic", "fs")


def source_for_m3u(attrs: dict) -> tuple[Optional[int], Optional[str]]:
    """(days, source) from an M3U entry's #EXTINF attributes, or (None, None).
    source is "xc", "shift", "flussonic", or "default|<template>" /
    "append|<template>"."""
    mode = (attrs.get("catchup") or attrs.get("catchup-type") or "").strip().lower()
    days = archive_days(attrs.get("catchup-days"))
    template = (attrs.get("catchup-source") or "").strip()
    if not mode:
        old = archive_days(attrs.get("tvg-rec")) or archive_days(attrs.get("timeshift"))
        if old:
            return old, "xc"
        return None, None
    if mode not in _M3U_MODES:
        return None, None
    if mode == "fs":
        mode = "flussonic"
    if mode in ("default", "append"):
        if not template:
            if mode == "default":
                return None, None
            template = "?utc={utc}&lutc={lutc}"
        source = f"{mode}|{template}"
    else:
        source = mode
    return days or 1, source


# ── The panel's clock ─────────────────────────────────────────────────────

def panel_clock(info: dict, now: Optional[float] = None) -> Optional[dict]:
    """{"zone": name or None, "offset": seconds east of UTC} from an Xtream
    login answer's server_info, or None when it says nothing usable.

    The zone name is used when its offset now agrees with what the panel's
    own clock says (time_now vs timestamp_now): then a replay across a
    daylight-saving change is right too. A missing or wrong zone falls back
    to the measured offset, rounded to a quarter of an hour."""
    si = (info or {}).get("server_info") or {}
    measured = None
    try:
        local = datetime.strptime(str(si.get("time_now", "")).strip(), "%Y-%m-%d %H:%M:%S")
        stamp = int(si.get("timestamp_now"))
        utc = datetime.fromtimestamp(stamp, tz=timezone.utc).replace(tzinfo=None)
        measured = int(round((local - utc).total_seconds() / 900.0)) * 900
    except (TypeError, ValueError, OverflowError):
        measured = None
    zone = str(si.get("timezone") or "").strip() or None
    if zone:
        off = _zone_offset(zone, now)
        if off is None:
            zone = None
        elif measured is not None and off != measured:
            zone = None
        elif measured is None:
            measured = off
    if measured is None:
        return None
    if measured < -14 * 3600 or measured > 14 * 3600:
        return None
    return {"zone": zone, "offset": measured}


def _zone_offset(zone: str, at: Optional[float]) -> Optional[int]:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(zone)
    except Exception:
        return None
    t = datetime.fromtimestamp(at if at is not None else datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
    off = t.astimezone(tz).utcoffset()
    return int(off.total_seconds()) if off is not None else None


def panel_local(t: int, clock: Optional[dict]) -> datetime:
    """UTC epoch seconds as the panel's wall clock (naive)."""
    utc = datetime.fromtimestamp(int(t), tz=timezone.utc)
    if clock and clock.get("zone"):
        try:
            from zoneinfo import ZoneInfo
            return utc.astimezone(ZoneInfo(clock["zone"])).replace(tzinfo=None)
        except Exception:
            pass
    off = int((clock or {}).get("offset") or 0)
    return (utc + timedelta(seconds=off)).replace(tzinfo=None)


# ── Replay addresses ──────────────────────────────────────────────────────

# /live/<user>/<pass>/<id>.<ext>, or the short form /<user>/<pass>/<id>[.ext]
_XC_LONG = re.compile(r"^(?P<base>.*?)/live/(?P<u>[^/]+)/(?P<p>[^/]+)/(?P<id>\d+)(?:\.\w+)?$")
_XC_SHORT = re.compile(r"^(?P<base>.*?)/(?P<u>[^/]+)/(?P<p>[^/]+)/(?P<id>\d+)(?:\.\w+)?$")


def _xc_parts(stream_url: str) -> Optional[tuple[str, str, str, str]]:
    parts = urlsplit(stream_url or "")
    if not parts.scheme or not parts.netloc:
        return None
    path = parts.path.rstrip("/")
    m = _XC_LONG.match(path) or _XC_SHORT.match(path)
    if not m:
        return None
    base = urlunsplit((parts.scheme, parts.netloc, m.group("base"), "", ""))
    return base, m.group("u"), m.group("p"), m.group("id")


def xc_url(stream_url: str, start: int, seconds: int, clock: Optional[dict]) -> Optional[str]:
    xc = _xc_parts(stream_url)
    if xc is None:
        return None
    base, user, pw, sid = xc
    minutes = max(1, -(-int(seconds) // 60))
    when = panel_local(floor_minute(start), clock).strftime("%Y-%m-%d:%H-%M")
    return f"{base}/timeshift/{user}/{pw}/{minutes}/{when}/{sid}.ts"


_DATE_CODES = {"YYYY": "%Y", "MM": "%m", "DD": "%d", "HH": "%H", "mm": "%M", "SS": "%S",
               "Y": "%Y", "m": "%m", "d": "%d", "H": "%H", "M": "%M", "S": "%S"}
_DATE_TOKEN = re.compile("|".join(sorted(_DATE_CODES, key=len, reverse=True)))
_PLACEHOLDER = re.compile(r"\$?\{([A-Za-z]+)(?::([^}]*))?\}")


def fill_template(template: str, start: int, seconds: int, now: int, clock: Optional[dict] = None) -> str:
    """A catch-up-source template with its placeholders filled."""
    end = start + seconds
    local = panel_local(start, clock) if clock else datetime.fromtimestamp(start, tz=timezone.utc).replace(tzinfo=None)
    local_end = panel_local(end, clock) if clock else datetime.fromtimestamp(end, tz=timezone.utc).replace(tzinfo=None)

    def fmt(dt: datetime, spec: Optional[str]) -> str:
        return _DATE_TOKEN.sub(lambda t: dt.strftime(_DATE_CODES[t.group(0)]), spec)

    values = {
        "utc": str(start), "start": str(start), "timestamp": str(start), "utcstart": str(start),
        "lutc": str(now), "now": str(now), "utcnow": str(now),
        "end": str(end), "utcend": str(end), "stop": str(end),
        "duration": str(int(seconds)), "offset": str(max(0, now - start)),
        "Y": local.strftime("%Y"), "m": local.strftime("%m"), "d": local.strftime("%d"),
        "H": local.strftime("%H"), "M": local.strftime("%M"), "S": local.strftime("%S"),
    }

    def sub(m: re.Match) -> str:
        key, spec = m.group(1), m.group(2)
        if key in ("start", "utc") and spec:
            return fmt(local, spec)
        if key in ("end", "utcend", "stop") and spec:
            return fmt(local_end, spec)
        if key == "duration" and spec:
            try:
                return str(int(seconds) // max(1, int(spec)))
            except ValueError:
                return str(int(seconds))
        return values.get(key, m.group(0))

    return _PLACEHOLDER.sub(sub, template)


def flussonic_url(stream_url: str, start: int, seconds: int) -> Optional[str]:
    """Flussonic's archive as MPEG-TS: <stream>/archive-<start>-<seconds>.ts,
    whatever form the live address has (index.m3u8, video.m3u8, mpegts, ...)."""
    parts = urlsplit(stream_url or "")
    path = parts.path
    m = re.match(r"^(?P<dir>.*/)(?:[^/]*\.m3u8|mpegts|[^/]*\.ts)$", path)
    stem = m.group("dir") if m else path.rstrip("/") + "/"
    new = f"{stem}archive-{int(start)}-{int(seconds)}.ts"
    return urlunsplit((parts.scheme, parts.netloc, new, parts.query, ""))


def replay_url(stream_url: str, source: Optional[str], start: int, seconds: int,
               clock: Optional[dict], now: int) -> Optional[str]:
    """The provider address that plays `seconds` from `start` (UTC epoch,
    floored to the minute here) on a channel with this catch-up `source`,
    or None when it can't be built."""
    start = floor_minute(start)
    source = source or "xc"
    mode, _, template = source.partition("|")
    if mode == "xc":
        return xc_url(stream_url, start, seconds, clock)
    if mode == "default":
        return fill_template(template, start, seconds, now, None) if template else None
    if mode == "append":
        return (stream_url or "") + fill_template(template, start, seconds, now, None)
    if mode == "shift":
        sep = "&" if "?" in (stream_url or "") else "?"
        return f"{stream_url}{sep}utc={start}&lutc={now}"
    if mode == "flussonic":
        return flussonic_url(stream_url, start, seconds)
    return None


# ── What may be replayed ──────────────────────────────────────────────────

def window(days: int, now: int) -> tuple[int, int]:
    """(oldest, newest) start a replay may have on a channel keeping `days`."""
    return now - int(days) * 86400, now - LIVE_EDGE_SECONDS


def plan(days: Optional[int], start: int, end: int, at: Optional[int], now: int) -> Optional[dict]:
    """Where a replay of the programme start..end opens, read from `at`
    (None = its start), on a channel keeping `days`: {"at", "seconds"}, or
    None when it is outside the archive (not started yet, or too old)."""
    if not days:
        return None
    oldest, newest = window(days, now)
    start, end = int(start), int(end)
    if end <= start:
        end = start + 3600
    at = start if at is None else int(at)
    if start > newest or end <= oldest:
        return None
    at = floor_minute(min(max(at, start, oldest), newest))
    if at < oldest:
        at += 60
    seconds = max(MIN_SECONDS, end + END_PAD_SECONDS - at)
    return {"at": at, "seconds": int(seconds)}
