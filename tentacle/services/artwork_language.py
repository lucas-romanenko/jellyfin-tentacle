"""The household's artwork language (#888): which language the logos,
posters and backdrops of titles should be in.

Artwork is shared (one library for everyone), so this is one choice for
the household, set by an admin under Server → Settings ("Artwork
language"). Until an admin picks one it is Jellyfin's own server language
(Dashboard → General → "Preferred metadata language"), so nobody has to set
anything; English when Jellyfin can't say.

The order a picture is chosen in:

  logo:     the household's language, then the title's own language (a
            German logo is fine for a German film, a Chinese one never is),
            then a logo with no language; never another language.
  backdrop: one without text first, then the household's language, then
            the title's own.
  poster:   the household's language, then one without text, then the
            title's own.

Used by services/tmdb.py (the details the .nfo files are written from) and
services/artwork_check.py (logos Jellyfin already saved).
"""
import logging
import threading
import time
from typing import Optional

from models.database import get_setting

logger = logging.getLogger(__name__)

SETTING = "artwork_language"
DEFAULT = "en"
_JF_TTL = 3600
_JF_RETRY = 300

_lock = threading.Lock()
_current = DEFAULT
_jf_cache = {"lang": "", "at": 0.0}


def _two(code: Optional[str]) -> str:
    """A language tag ("en", "eng", "en-US", "fra") as ISO 639-1 ("en");
    "" when unknown."""
    from services.watch_prefs import TWO_LETTER, normalize
    c = (code or "").strip().lower().replace("_", "-").split("-")[0]
    if len(c) == 2 and c.isalpha():
        return c
    return TWO_LETTER.get(normalize(c), "")


def choices() -> list:
    """[(code, English name, own name)] an admin picks from (two-letter codes)."""
    from services.watch_prefs import LANGUAGES, TWO_LETTER
    return [(TWO_LETTER[c], n, own) for c, n, own in LANGUAGES if c in TWO_LETTER]


def jellyfin_language(db) -> str:
    """Jellyfin's server "Preferred metadata language" as two letters; ""
    when Jellyfin can't be reached or has none. Asked at most hourly."""
    now = time.time()
    if _jf_cache["at"] and now - _jf_cache["at"] < _JF_TTL:
        return _jf_cache["lang"]
    lang = ""
    try:
        from services.livetv_tuners import jellyfin_for
        jf = jellyfin_for(db)
        if jf is not None:
            lang = _two((jf.get("/System/Configuration") or {}).get("PreferredMetadataLanguage"))
    except Exception as e:
        logger.debug(f"[Artwork] Jellyfin's metadata language not read: {e}")
        # Not asked again for a while (each try waits out a timeout); the
        # last answer stands meanwhile
        _jf_cache.update(at=now - _JF_TTL + _JF_RETRY)
        return _jf_cache["lang"]
    _jf_cache.update(lang=lang, at=now)
    return lang


def chosen(db) -> str:
    """What an admin picked; "" = follow Jellyfin's server language."""
    return _two(get_setting(db, SETTING, "") or "")


def content_language(db) -> str:
    """The household's artwork language (two letters)."""
    return chosen(db) or jellyfin_language(db) or DEFAULT


def refresh(db) -> str:
    """Work the language out again and keep it for current() (start-up, a
    save, every artwork pass and sync)."""
    global _current
    lang = content_language(db)
    with _lock:
        _current = lang
    return lang


def start(db) -> None:
    """At start-up: an admin's pick right away; following Jellyfin, its
    language once a background read gets it."""
    global _current
    picked = chosen(db)
    with _lock:
        _current = picked or DEFAULT
    if picked:
        return

    def _read():
        from models.database import SessionLocal
        s = SessionLocal()
        try:
            refresh(s)
        except Exception as e:
            logger.debug(f"[Artwork] language at start-up: {e}")
        finally:
            s.close()
    threading.Thread(target=_read, name="artwork-language", daemon=True).start()


def current() -> str:
    """The last language refresh() found (code without a database at hand,
    such as the TMDB client)."""
    return _current


def status(db) -> dict:
    """For Server → Settings: what is picked, and what "Same as Jellyfin" is."""
    jf = jellyfin_language(db)
    picked = chosen(db)
    return {"language": picked, "jellyfin_language": jf or DEFAULT, "effective": picked or jf or DEFAULT,
            "choices": [{"code": c, "name": n, "own": o} for c, n, o in choices()]}


# ── Picking a picture out of TMDB's list ────────────────────────────────────

def _rank(lang: Optional[str], order: list) -> Optional[int]:
    lang = lang or None
    for i, want in enumerate(order):
        if lang == want:
            return i
    return None


def _usable(img: dict) -> bool:
    return bool(isinstance(img, dict) and img.get("file_path")
                and not str(img["file_path"]).lower().endswith(".svg"))


def _best(images, order: list) -> Optional[dict]:
    """The best image whose language is in `order` (earlier wins; then
    TMDB's votes, then width). Each image gets "rank"."""
    found = []
    for img in images or []:
        if not _usable(img):
            continue
        r = _rank(img.get("iso_639_1"), order)
        if r is not None:
            found.append((r, -(img.get("vote_average") or 0), -(img.get("width") or 0), img))
    if not found:
        return None
    found.sort(key=lambda t: t[:3])
    return {**found[0][3], "rank": found[0][0]}


def _order(*langs) -> list:
    out = []
    for lang in langs:
        if lang not in out:
            out.append(lang)
    return out


def logo_order(lang: str, original: Optional[str]) -> list:
    return _order(lang, _two(original) or lang, None)


def pick_logo(logos, lang: str, original: Optional[str]) -> Optional[dict]:
    return _best(logos, logo_order(lang, original))


def pick_backdrop(backdrops, lang: str, original: Optional[str]) -> Optional[dict]:
    return _best(backdrops, _order(None, lang, _two(original) or lang))


def pick_poster(posters, lang: str, original: Optional[str]) -> Optional[dict]:
    return _best(posters, _order(lang, None, _two(original) or lang))
