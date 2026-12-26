"""Subtitles in a language the file doesn't carry, from a subtitle site.

Tentacle asks OpenSubtitles.com itself (services/opensubtitles.py: its own
app key, an admin's optional account under Server > Settings) by the
title's ids (IMDb/TMDB, an episode by its show's id with season and
episode). Where that can't answer (no app key in this build, the day's
downloads used up) and the install has Jellyfin's Open Subtitles plugin,
Jellyfin's remote subtitle search is used instead, as before. Tentacle picks
one, lines it up with the film's sound (services.subtitle_sync, from the
speech pattern the extraction kept) and writes it beside the title like its
own. "Subtitles wrong? Get another" (`another`) remembers the one that was
wrong and takes the next.
"""
import asyncio
import logging
from pathlib import Path
from typing import Optional

from models.database import SubtitleFile, SubtitleTried
from services import opensubtitles, watch_prefs
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)


def _jellyfin_search(db, item_id: str, lang: str) -> list:
    """Jellyfin's remote subtitle search: answers only where its Open
    Subtitles plugin is installed and signed in."""
    import requests
    from services.subtitles import _jellyfin
    url, key = _jellyfin(db)
    if not url or not key:
        return []
    r = requests.get(f"{url}/Items/{item_id}/RemoteSearch/Subtitles/{lang}", params={"isPerfectMatch": "false"},
                     headers=jf_headers(key), timeout=60)
    r.raise_for_status()
    return r.json() or []


def _series(db, item: dict) -> Optional[dict]:
    if item.get("Type") != "Episode" or not item.get("SeriesId"):
        return None
    from services.subtitles import jellyfin_items
    found = jellyfin_items(db, [item["SeriesId"]])
    return found[0] if found else None


def _search(db, item: dict, lang: str, own_site: bool = True) -> list:
    """The subtitles on offer: OpenSubtitles.com asked by Tentacle, else
    (no app key, the day's downloads used up, the site failing) Jellyfin's
    plugin where the install has one."""
    if own_site and opensubtitles.available():
        try:
            return opensubtitles.search(db, item, lang, _series(db, item))
        except Exception as e:
            logger.info(f"[Subtitles] {item.get('Name')}: {opensubtitles.NAME} not asked ({type(e).__name__}); "
                        f"Jellyfin's subtitle plugin, if it has one")
    try:
        return _jellyfin_search(db, item["Id"], lang)
    except Exception as e:
        logger.info(f"[Subtitles] {item.get('Name')}: Jellyfin's subtitle search failed ({type(e).__name__})")
        return []


def resting() -> bool:
    """True while Tentacle's own site can't be asked for now (the day's
    downloads used up): a language not fetched is asked for again later."""
    return bool(opensubtitles.app_key()) and not opensubtitles.available()


def _download(db, subtitle_id: str) -> bytes:
    if subtitle_id.startswith("os:"):
        return opensubtitles.download(db, subtitle_id)
    import requests
    from services.subtitles import _jellyfin
    url, key = _jellyfin(db)
    r = requests.get(f"{url}/Providers/Subtitles/Subtitles/{subtitle_id}", headers=jf_headers(key), timeout=60)
    r.raise_for_status()
    return r.content


def rank(results: list, tried: set, hearing_impaired: bool = False) -> list:
    """The site's answers worth trying, best first: SRT, not tried before,
    not forced-only, the kind asked for (plain or SDH) first, then the most downloaded."""
    ok = [r for r in results if str(r.get("Id")) not in tried and (r.get("Format") or "srt").lower() == "srt"
          and not r.get("IsForced")]
    return sorted(ok, key=lambda r: (bool(r.get("HearingImpaired")) != hearing_impaired,
                                     not r.get("IsHashMatch"), -(r.get("DownloadCount") or 0)))


def decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


async def fetch(db, item: dict, media: Path, lang: str, another: bool = False) -> Optional[str]:
    """Fetch, line up and write the `lang` subtitle for a title; what it
    wrote, in words ("English from Open Subtitles, moved 2.4 s"), or None."""
    from services import subtitle_sync
    from services.subtitles import _record, own_path, ours, place_own, sidecar_path
    item_id = item["Id"].replace("-", "")
    plain = sidecar_path(media, lang)
    if not another and plain.exists() and not ours(db, plain, item_id):
        return None     # another tool's (Bazarr's) appeared since the title was looked at: no download spent
    current = (db.query(SubtitleFile).filter(SubtitleFile.jellyfin_item_id == item_id, SubtitleFile.language == lang,
                                             SubtitleFile.forced.is_(False)).first())
    if another and current is not None and current.source != "embedded" and current.source_ref:
        db.add(SubtitleTried(jellyfin_item_id=item_id, language=lang, source_ref=current.source_ref))
        db.commit()
    tried = {t.source_ref for t in db.query(SubtitleTried).filter(SubtitleTried.jellyfin_item_id == item_id,
                                                                    SubtitleTried.language == lang).all()}
    try:
        results = await asyncio.to_thread(_search, db, item, lang)
    except Exception as e:
        logger.info(f"[Subtitles] {item.get('Name')}: the subtitle site search failed ({type(e).__name__})")
        return None
    choices = rank(results, tried)
    if not choices:
        logger.info(f"[Subtitles] {item.get('Name')}: no {watch_prefs.name(lang)} subtitles on the subtitle sites"
                    + (" that weren't tried already" if tried else ""))
        return None
    speech_file = subtitle_sync.speech_path(item_id)
    speech = speech_file.read_bytes() if speech_file.exists() else b""
    fell_back, tries = False, 0
    while choices and tries < 3:      # at most 3 downloads per source: each may count against the day's allowance
        choice = choices.pop(0)
        tries += 1
        try:
            text = decode(await asyncio.to_thread(_download, db, str(choice["Id"])))
        except opensubtitles.Unavailable as e:
            logger.info(f"[Subtitles] {item.get('Name')}: {opensubtitles.NAME} gave none now ({e})")
            if fell_back:
                return None
            fell_back = True        # once: Jellyfin's plugin, where the install has one
            try:
                more = await asyncio.to_thread(_search, db, item, lang, False)
            except Exception:
                more = []
            choices, tries = rank(more, tried), 0
            continue
        except Exception as e:
            logger.info(f"[Subtitles] {item.get('Name')}: subtitle {choice.get('Id')} not downloaded ({type(e).__name__})")
            continue
        cues = subtitle_sync.parse_srt(text)
        if not cues:
            continue
        if not subtitle_sync.belongs(cues, speech):
            logger.info(f"[Subtitles] {item.get('Name')}: subtitle {choice.get('Id')} runs past the end of the film; "
                        f"it's for another cut, the next one is tried")
            continue
        lined, shifted = subtitle_sync.line_up(text, speech) if speech else (text, None)
        dest = own_path(db, plain, item_id)     # never over Bazarr's or a person's file (#997)
        mine = ours(db, dest, item_id)
        tmp = dest.with_name("." + dest.name + ".fetched")
        tmp.write_text(lined, encoding="utf-8")
        try:
            placed = await asyncio.to_thread(place_own, tmp, dest, mine)
        finally:
            tmp.unlink(missing_ok=True)
        if not placed:
            logger.info(f"[Subtitles] {item.get('Name')}: {dest.name} appeared meanwhile; kept, not replaced")
            return None
        if current is not None and current.path != str(dest):
            Path(current.path).unlink(missing_ok=True)
            db.delete(current)
            db.commit()
        _record(db, item_id, dest, (lang, False, False), (choice.get("ProviderName") or "site").lower().replace(" ", ""),
                str(choice["Id"]), shifted)
        where = choice.get("ProviderName") or "a subtitle site"
        moved = f", moved {abs(shifted) / 1000:.1f} s {'earlier' if shifted < 0 else 'later'}" if shifted else ""
        return f"{watch_prefs.name(lang)} from {where}{moved}"
    return None
