"""
Tentacle - XMLTV Generator & Parser

Generates XMLTV XML from EPG data in the database.
Parses XMLTV from provider URLs and stores programs.
"""

import gzip
import io
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Iterable, Iterator, Optional
from xml.sax.saxutils import escape as xml_escape

import requests

logger = logging.getLogger(__name__)

# Hardening limits for untrusted (provider-supplied) XMLTV input.
# stdlib ElementTree has no XXE / billion-laughs protection and defusedxml is
# not available, so we cap the decompressed/parsed size and block the actual
# entity-expansion vectors below.
MAX_XMLTV_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB hard cap on (decompressed) XML

# Real XMLTV feeds routinely start with an EXTERNAL DTD declaration, e.g.
#   <!DOCTYPE tv SYSTEM "xmltv.dtd">
# which is harmless: stdlib ElementTree/expat does not fetch external DTDs or
# resolve external entities by default. The genuine threats are (a) an internal
# <!ENTITY ...> declaration (billion-laughs / entity expansion) and (b) a DOCTYPE
# carrying an internal subset ("[ ... ]") where such entities live. We block
# those two and allow a bare external DOCTYPE, so legitimate provider EPGs parse
# (rejecting every DOCTYPE broke real feeds with "disallowed DOCTYPE").
_ENTITY_RE = re.compile(rb"<!ENTITY", re.IGNORECASE)
_DOCTYPE_INTERNAL_SUBSET_RE = re.compile(rb"<!DOCTYPE[^>]*\[", re.IGNORECASE)


class XMLTVSecurityError(ValueError):
    """Raised when XMLTV input contains a disallowed ENTITY / internal-subset DOCTYPE."""


def _reject_doctype_bytes(head: bytes):
    """Raise if the XML prologue contains an entity-expansion vector.

    An internal ``<!ENTITY ...>`` declaration, or a DOCTYPE with an internal
    subset (``[ ... ]``), is rejected; a bare external DOCTYPE (SYSTEM/PUBLIC
    reference) is allowed because expat does not resolve it. These only appear
    in the document prologue, so scanning the leading bytes is enough and cheap.
    """
    if _ENTITY_RE.search(head) or _DOCTYPE_INTERNAL_SUBSET_RE.search(head):
        raise XMLTVSecurityError(
            "XMLTV input contains a disallowed ENTITY or internal-subset DOCTYPE "
            "declaration (possible XXE / entity-expansion attack)"
        )


# Characters XML 1.0 does not allow, even escaped. ElementTree writes them
# through unchanged, and one in any channel name or programme text made the
# served guide not well-formed: Jellyfin then dropped the guide of EVERY
# channel (#260). Stripped at output, so every source (Xtream and M3U names,
# admin custom names, YouTube text) is covered; valid text is unchanged.
_INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _clean(text):
    return _INVALID_XML_CHARS.sub("", text) if isinstance(text, str) else text


# A programme's categories, all kept in the one epg_programs.category column,
# joined by U+001F: a character XML 1.0 can't carry (not even as &#31;), so
# the parser never returns it inside a category text. A comma or newline is
# not safe: category text can contain both. Jellyfin flags a programme as
# sports/news/kids/movie when ANY category is in its lists, so serving only
# the first lost "Hockey" + "Sports" (#521).
CATEGORY_SEP = "\x1f"


# What ElementTree escapes in an attribute value, beyond & < >.
_ATTR_ENTITIES = {'"': "&quot;", "\r": "&#13;", "\n": "&#10;", "\t": "&#09;"}


def _xml_text(tag: str, text) -> str:
    """One element with text, written as ElementTree writes it (empty = <tag />)."""
    text = _clean(text) if text else ""
    if not text:
        return f"<{tag} />"
    return f"<{tag}>{xml_escape(text)}</{tag}>"


def _xml_attr(value) -> str:
    return xml_escape(_clean(value), _ATTR_ENTITIES)


def iter_xmltv(channels: Iterable[dict], programs: Iterable[dict], chunk_chars: int = 64 * 1024) -> Iterator[bytes]:
    """
    The XMLTV guide as UTF-8 chunks of about `chunk_chars`, written as it is read.

    channels: [{"id": "TSN1.ca", "name": "TSN 1 HD", "logo_url": "http://..."}]
    programs: [{"channel_id": "TSN1.ca", "title": "...", "sub_title": "...", "description": "...",
                "start": datetime, "stop": datetime, "category": "...", "icon_url": "..."}]
    category: one or more, joined by CATEGORY_SEP; each is one <category>.

    Both may be generators. The whole guide used to be built as one element
    tree and one string, about 2 KB per programme, so a large lineup with a
    long guide took gigabytes on every guide download. The output is the same
    bytes ElementTree wrote (same elements, attributes, order and escaping,
    XML-illegal characters stripped as before).
    """
    parts: list[str] = []
    size = 0
    empty = True
    for item in _xmltv_elements(channels, programs):
        if empty:
            parts.append('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-name="Tentacle">')
            empty = False
        parts.append(item)
        size += len(item)
        if size >= chunk_chars:
            yield "".join(parts).encode("utf-8")
            parts, size = [], 0
    if empty:
        parts.append('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-name="Tentacle" />')
    else:
        parts.append("</tv>")
    yield "".join(parts).encode("utf-8")


def _xmltv_elements(channels: Iterable[dict], programs: Iterable[dict]) -> Iterator[str]:
    for ch in channels:
        icon = f'<icon src="{_xml_attr(ch["logo_url"])}" />' if ch.get("logo_url") else ""
        yield (f'<channel id="{_xml_attr(ch["id"])}">'
               f'{_xml_text("display-name", ch["name"])}{icon}</channel>')

    for prog in programs:
        out = [
            f'<programme start="{prog["start"].strftime("%Y%m%d%H%M%S +0000")}" '
            f'stop="{prog["stop"].strftime("%Y%m%d%H%M%S +0000")}" '
            f'channel="{_xml_attr(prog["channel_id"])}">',
            _xml_text("title", prog.get("title")),
        ]
        if prog.get("sub_title"):
            out.append(_xml_text("sub-title", prog["sub_title"]))
        if prog.get("description"):
            out.append(_xml_text("desc", prog["description"]))
        if prog.get("category"):
            # Split before _xml_text: _clean strips the separator. A row an
            # older build stored holds one category and serves as one.
            out.extend(_xml_text("category", c) for c in prog["category"].split(CATEGORY_SEP) if c)
        if prog.get("icon_url"):
            out.append(f'<icon src="{_xml_attr(prog["icon_url"])}" />')
        out.append("</programme>")
        yield "".join(out)


def generate_xmltv(channels: list[dict], programs: list[dict]) -> str:
    """The whole XMLTV guide as one string (see iter_xmltv, which the route streams)."""
    return b"".join(iter_xmltv(channels, programs)).decode("utf-8")


def _lang_of(el) -> str:
    return (el.get("lang") or "").strip().lower().replace("_", "-").split("-")[0]


def _pick_lang(els: list, lang: str):
    """(the element in `lang`, else the first; the others' texts)."""
    if not els:
        return None, []
    with_text = [e for e in els if (e.text or "").strip()] or els
    chosen = next((e for e in with_text if _lang_of(e) == lang), with_text[0]) if lang else els[0]
    others = [t for t in dict.fromkeys((e.text or "").strip() for e in els if e is not chosen) if t]
    return chosen, others


def _programme_dict(prog_el, channel_id: str, title_lang: Optional[str] = None) -> Optional[dict]:
    """One <programme> element as a dict, or None when its times are unusable.

    `<title></title>` has text None, and epg_programs.title is NOT NULL: one
    such programme in a feed failed the whole EPG sync for every channel of the
    provider (#176), so an empty title stays an empty string. The provider's
    <sub-title> and programme <icon> are kept (#148): Jellyfin shows the
    sub-title as the episode title and saves the icon as the programme's art.
    """
    start = _parse_xmltv_time(prog_el.get("start", ""))
    stop = _parse_xmltv_time(prog_el.get("stop", ""))
    if not (start and stop):
        return None
    if title_lang is None:
        title_el = prog_el.find("title")
        sub_el = prog_el.find("sub-title")
        desc_el = prog_el.find("desc")
        other_titles = []
    else:
        # An extra guide (#960): the household's language when the feed has
        # several (<title lang="lt"> and <title lang="en">), the rest kept
        # for matching.
        title_el, other_titles = _pick_lang(prog_el.findall("title"), title_lang)
        sub_el, _ = _pick_lang(prog_el.findall("sub-title"), title_lang)
        desc_el, _ = _pick_lang(prog_el.findall("desc"), title_lang)
    # Every non-empty category in feed order, an exact repeat once (#521).
    categories = dict.fromkeys(t for t in ((c.text or "").strip() for c in prog_el.findall("category")) if t)
    # The first web (http/https) icon: a feed can list others first
    # (file:, data:), which are never art Jellyfin can fetch.
    icon_url = next((src for src in ((i.get("src") or "").strip() for i in prog_el.findall("icon"))
                     if src.lower().startswith(("http://", "https://"))), None)
    # a rerun or a first showing, when the feed says (recording rules skip reruns)
    previously_shown = (True if prog_el.find("previously-shown") is not None
                        else False if prog_el.find("new") is not None or prog_el.find("premiere") is not None
                        else None)
    out = {
        "channel_id": channel_id,
        "title": (title_el.text if title_el is not None else "") or "",
        "sub_title": ((sub_el.text or "").strip() or None) if sub_el is not None else None,
        "description": desc_el.text if desc_el is not None else None,
        "start": start,
        "stop": stop,
        "category": CATEGORY_SEP.join(categories) or None,
        "icon_url": icon_url,
        "previously_shown": previously_shown,
    }
    if title_lang is not None:
        out["other_titles"] = CATEGORY_SEP.join(t for t in other_titles if t != out["title"]) or None
    return out


def parse_xmltv(content: str) -> tuple[list[dict], list[dict]]:
    """
    Parse XMLTV XML string into channels and programs.

    Returns (channels, programs) where:
        channels: [{"id": str, "name": str, "logo_url": str|None}]
        programs: [{"channel_id": str, "title": str, "sub_title": str|None,
                     "description": str|None, "start": datetime, "stop": datetime,
                     "category": str|None, "icon_url": str|None}]
        category: one or more, joined by CATEGORY_SEP.
    """
    # Harden against XXE / entity-expansion: reject DOCTYPE/ENTITY in prologue.
    _reject_doctype_bytes(content[:4096].encode("utf-8", errors="ignore"))
    root = ET.fromstring(content)
    channels = []
    programs = []

    for ch_el in root.findall("channel"):
        ch_id = ch_el.get("id", "")
        name_el = ch_el.find("display-name")
        icon_el = ch_el.find("icon")
        channels.append({
            "id": ch_id,
            "name": name_el.text if name_el is not None else ch_id,
            "logo_url": icon_el.get("src") if icon_el is not None else None,
        })

    for prog_el in root.findall("programme"):
        prog = _programme_dict(prog_el, prog_el.get("channel", ""))
        if prog:
            programs.append(prog)

    return channels, programs


XMLTV_CACHE_DIR = "/data/xmltv_cache"
XMLTV_CACHE_MAX_AGE = 8 * 3600  # 8 hours


def _get_cache_path(url: str) -> str:
    """Get cache file path for a given XMLTV URL."""
    import hashlib, os
    os.makedirs(XMLTV_CACHE_DIR, exist_ok=True)
    url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
    return os.path.join(XMLTV_CACHE_DIR, f"xmltv_{url_hash}.xml")


def _is_cache_fresh(cache_path: str) -> bool:
    """Check if cached XMLTV file exists and is fresh enough."""
    import os, time
    if not os.path.exists(cache_path):
        return False
    age = time.time() - os.path.getmtime(cache_path)
    return age < XMLTV_CACHE_MAX_AGE


def stream_parse_xmltv(
    url: str,
    channel_ids: set[str],
    user_agent: str = "TiviMate/4.7.0 (Linux; Android 12)",
    timeout: int = 600,
    on_progress: callable = None,
    force_download: bool = False,
    resolve_channels: callable = None,
    title_lang: Optional[str] = None,
    log_name: Optional[str] = None,
    cache_path: Optional[str] = None,
) -> list[dict]:
    """
    Download XMLTV (cached to disk for 8h), then stream-parse for matching channels.
    Uses iterparse to avoid loading full XML tree into memory.

    `resolve_channels`, when given, is called with the feed's own channel list
    ([{"id", "names"}], see read_feed_channels) before any programme is read,
    and returns further channel ids to keep: how channels are matched by name.

    `title_lang` (an extra guide, #960): take each programme's title in this
    language when it has several, and keep the others as "other_titles".
    `log_name`: what the log calls the feed instead of its address (an extra
    guide's address can carry a key in its path).
    `cache_path`: where the download is kept instead of the shared cache
    (an extra guide keeps its own, outside the provider feeds' icons).
    """
    import os, time

    logger.info(f"[XMLTV] Looking for channel IDs: {channel_ids}")
    if cache_path is None:
        cache_path = _get_cache_path(url)
    else:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)

    # Use cached file if fresh
    if not force_download and _is_cache_fresh(cache_path):
        cache_age_min = int((time.time() - os.path.getmtime(cache_path)) / 60)
        cache_size_mb = os.path.getsize(cache_path) / (1024 * 1024)
        logger.info(f"[XMLTV] Using cached file ({cache_size_mb:.1f}MB, {cache_age_min}min old): {cache_path}")
        if on_progress:
            on_progress(30, f"Using cached XMLTV ({cache_size_mb:.1f}MB, {cache_age_min}min old)")
    else:
        # Download to disk with progress
        logger.info(f"[XMLTV] Downloading XMLTV from {log_name or url[:80]}...")
        if on_progress:
            on_progress(5, "Downloading XMLTV from provider...")

        resp = requests.get(
            url,
            headers={"User-Agent": user_agent},
            timeout=(30, timeout),
            stream=True,
        )
        resp.raise_for_status()
        resp.raw.decode_content = True

        # Download to a temp file first so an interrupted download never
        # poisons the 8h cache (M16). Only os.replace() into the final path
        # once the download + decompress + validation all succeed.
        tmp_path = cache_path + ".tmp"
        try:
            total_bytes = 0
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > MAX_XMLTV_BYTES:
                            raise XMLTVSecurityError(
                                f"XMLTV download exceeded {MAX_XMLTV_BYTES} bytes — aborting"
                            )
                        if total_bytes % (1024 * 1024) < 65536:  # ~every 1MB
                            mb = total_bytes / (1024 * 1024)
                            logger.info(f"[XMLTV] Downloaded {mb:.1f}MB...")
                            if on_progress:
                                on_progress(5 + min(25, int(mb)), f"Downloading... {mb:.1f}MB")

            # Decompress gzip if needed — stream-decompress in chunks with a
            # size cap so a malicious/huge payload can't exhaust memory (M15).
            with open(tmp_path, "rb") as f:
                magic = f.read(2)
            if magic == b'\x1f\x8b':
                logger.info("[XMLTV] Decompressing gzipped XMLTV...")
                if on_progress:
                    on_progress(28, "Decompressing...")
                decompressed_tmp = cache_path + ".dec.tmp"
                try:
                    written = 0
                    with gzip.open(tmp_path, "rb") as gz, open(decompressed_tmp, "wb") as out:
                        while True:
                            block = gz.read(1024 * 1024)
                            if not block:
                                break
                            written += len(block)
                            if written > MAX_XMLTV_BYTES:
                                raise XMLTVSecurityError(
                                    f"Decompressed XMLTV exceeded {MAX_XMLTV_BYTES} bytes — aborting"
                                )
                            out.write(block)
                    os.replace(decompressed_tmp, tmp_path)
                finally:
                    if os.path.exists(decompressed_tmp):
                        os.remove(decompressed_tmp)

            # Validate prologue: reject DOCTYPE/ENTITY before promoting to cache (M3).
            with open(tmp_path, "rb") as f:
                _reject_doctype_bytes(f.read(4096))

            os.replace(tmp_path, cache_path)
            size_mb = os.path.getsize(cache_path) / (1024 * 1024)
            logger.info(f"[XMLTV] Saved to cache: {size_mb:.1f}MB")
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    if on_progress:
        on_progress(30, "Parsing guide data...")

    # Validate the (possibly cached) file before parsing — guards against a
    # cache written by an older build or a DOCTYPE/ENTITY-bearing payload (M3).
    with open(cache_path, "rb") as f:
        _reject_doctype_bytes(f.read(4096))

    if resolve_channels is not None:
        channel_ids = set(channel_ids) | set(resolve_channels(read_feed_channels(cache_path)) or ())

    # Stream-parse from cached file — only keep matching channels
    programs = []
    total_seen = 0
    parse_start = time.time()

    with open(cache_path, "rb") as f:
        # A cleared element is still a child of <tv>, so clearing only the
        # programme kept one empty element per programme read (plus every
        # <channel> whole) and memory grew with the feed (#178). The root comes
        # from the first "start" event and is emptied after each programme.
        root = None
        for event, elem in ET.iterparse(f, events=("start", "end")):
            if event == "start":
                if root is None:
                    root = elem
                continue
            if elem.tag == "programme":
                total_seen += 1
                ch_id = elem.get("channel", "")

                if ch_id in channel_ids:
                    prog = _programme_dict(elem, ch_id, title_lang)
                    if prog:
                        programs.append(prog)

                elem.clear()
                root.clear()

                if total_seen % 50000 == 0:
                    logger.info(f"[XMLTV] Parsed {total_seen} programmes, {len(programs)} matched")
                    if on_progress:
                        on_progress(30 + min(60, total_seen // 5000), f"Parsing... {total_seen} scanned, {len(programs)} matched")

    elapsed = time.time() - parse_start
    logger.info(f"[XMLTV] Done: {total_seen} total, kept {len(programs)} for {len(channel_ids)} channels in {elapsed:.1f}s")
    return programs


def read_feed_channels(path: str) -> list[dict]:
    """The <channel> elements of a cached feed: [{"id", "names": [display-names],
    "icon": the first <icon src> or None}].

    The DTD puts every <channel> before the first <programme>, so reading stops
    there: a pass over the head of the file, not the whole guide.
    """
    out = []
    root = None
    with open(path, "rb") as f:
        for event, elem in ET.iterparse(f, events=("start", "end")):
            if event == "start":
                if root is None:
                    root = elem
                elif elem.tag == "programme":
                    break
                continue
            if elem.tag == "channel":
                names = [(n.text or "").strip() for n in elem.findall("display-name")]
                icon = next((src for src in ((i.get("src") or "").strip() for i in elem.findall("icon"))
                             if src.lower().startswith(("http://", "https://"))), None)
                out.append({"id": elem.get("id", ""), "names": [n for n in names if n], "icon": icon})
                root.clear()
    return out


def one_schedule(programs: list[dict]) -> tuple[list[dict], int]:
    """The programmes with one schedule per guide id: no two overlap.

    Some providers' feeds merge several guide sources under one id: their
    MLBNetwork.us came as four blocks that disagree ("Live: MLB Baseball"
    16:30-19:30 beside "Live: MLB Central" 17:00-20:00 and 18:00-20:00), and
    Jellyfin draws every one of them, on top of each other. The feed's first
    word on a time wins: a later programme that runs into kept ones keeps the
    largest free stretch of its time when that is at least half of it (a
    programme running a few minutes into the next), else it is left out, as
    is one that ends before it starts. Returns the kept programmes in feed
    order and how many were left out or shortened.
    """
    import bisect
    from datetime import timedelta
    kept_at: dict = {}   # guide id -> (starts, stops) of what is kept, sorted
    out, changed = [], 0
    for p in programs:
        s, e = p["start"], p["stop"]
        if e <= s:
            changed += 1
            continue
        starts, stops = kept_at.setdefault(p["channel_id"], ([], []))
        i = bisect.bisect_right(starts, s)
        if i and stops[i - 1] > s:
            i -= 1
        j = bisect.bisect_left(starts, e)
        if i < j:
            # The free stretches of [s, e) between the kept programmes it meets.
            best, at = timedelta(0), None
            edge = s
            for k in range(i, j + 1):
                end = starts[k] if k < j else e
                if end - edge > best:
                    best, at = end - edge, (edge, end)
                if k < j:
                    edge = max(edge, stops[k])
            changed += 1
            if at is None or best * 2 < e - s:
                continue
            s, e = at
            p = {**p, "start": s, "stop": e}
            i = bisect.bisect_right(starts, s)
        starts.insert(i, s)
        stops.insert(i, e)
        out.append(p)
    return out, changed


def download_xmltv(
    url: str,
    user_agent: str = "TiviMate/4.7.0 (Linux; Android 12)",
    timeout: int = 600,
) -> str:
    """Download XMLTV data from a URL. Returns raw XML string. Handles gzip."""
    logger.info(f"Downloading XMLTV from {url[:80]}...")
    resp = requests.get(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept-Encoding": "gzip, deflate",
        },
        timeout=timeout,
        stream=True,
    )
    resp.raise_for_status()

    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        if chunk:
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_XMLTV_BYTES:
                raise XMLTVSecurityError(
                    f"XMLTV download exceeded {MAX_XMLTV_BYTES} bytes — aborting"
                )

    content = b"".join(chunks)
    logger.info(f"Downloaded XMLTV: {total // 1024}KB")

    if content[:2] == b'\x1f\x8b':
        logger.info("Decompressing gzipped XMLTV...")
        # Stream-decompress with a size cap so a small gzip can't expand into
        # an unbounded payload (billion-laughs-style amplification).
        decompressed = io.BytesIO()
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as gz:
            while True:
                block = gz.read(1024 * 1024)
                if not block:
                    break
                if decompressed.tell() + len(block) > MAX_XMLTV_BYTES:
                    raise XMLTVSecurityError(
                        f"Decompressed XMLTV exceeded {MAX_XMLTV_BYTES} bytes — aborting"
                    )
                decompressed.write(block)
        content = decompressed.getvalue()
        logger.info(f"Decompressed XMLTV: {len(content) // 1024}KB")

    # Harden against XXE / entity-expansion: reject DOCTYPE/ENTITY in prologue.
    _reject_doctype_bytes(content[:4096])

    for encoding in ("utf-8", "latin-1", "iso-8859-1"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


_XMLTV_TIME_RE = re.compile(r"^\s*(\d{4,14})\s*(?:([+-])(\d{2}):?(\d{2})?)?")
# What may follow the digits: nothing, an offset (+0100, -05:00, +01) or Z,
# then optionally a zone name ("+0100 BST", or a name alone).
_XMLTV_TZ_TAIL = re.compile(r"^\s*(?:[+-]\d{2}(?::?\d{2})?|Z)?(?:\s+[A-Za-z][A-Za-z0-9/_+-]*)?\s*$")


def _parse_xmltv_time(time_str: str) -> Optional[datetime]:
    """Parse an XMLTV time ("20260324060000 +0100") into naive UTC.

    The XMLTV DTD allows any initial substring of YYYYMMDDhhmmss (its own
    example is "200007281733 BST"), and some generators write minute
    precision. Slicing a fixed 14 characters turned "202609241800 +0200" into
    "202609241800 +", which failed to parse, so such a guide came out empty
    (#177). Missing digits are padded as Jellyfin's own XMLTV reader does
    (from 20000101000000), and a zone that is not a numeric offset counts as
    UTC, as it does there.
    """
    if not time_str:
        return None
    m = _XMLTV_TIME_RE.match(time_str)
    if not m:
        return None
    digits, sign, hh, mm = m.groups()
    # Whole fields only (YYYY, YYYYMM, ... YYYYMMDDhhmmss), and nothing after
    # them but a zone: a cut field ("2026092") would be padded into another
    # date, and an ISO "2026-09-25T18:00:00Z" read as 1 January plus an
    # offset. A time that cannot be read exactly is dropped, never stored
    # wrong (#177).
    rest = time_str.strip()[len(digits):]
    if len(digits) % 2 or not _XMLTV_TZ_TAIL.match(rest):
        return None
    # No zone on Earth is further than 14:00 from UTC, and an offset's
    # minutes are under 60: anything else is a broken feed.
    if sign and (int(mm or 0) >= 60 or int(hh) * 60 + int(mm or 0) > 14 * 60):
        return None
    digits += "20000101000000"[len(digits):]
    try:
        dt = datetime.strptime(digits, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    if sign:
        from datetime import timedelta
        offset = timedelta(hours=int(hh), minutes=int(mm or 0))
        dt = dt - offset if sign == "+" else dt + offset
    return dt
