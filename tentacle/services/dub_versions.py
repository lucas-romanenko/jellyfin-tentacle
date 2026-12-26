"""Other-language versions of provider films (#957).

A provider stream has one audio track, but an Xtream catalogue usually lists
the same films again in per-language categories ("FR - ACTION", "DE| KINO")
and in MULTI ones (several audio tracks), under the same TMDB id. A household
picks only its own-language categories, so those copies never reached
Jellyfin.

Each person picks the language they want films in on their own page
(Subtitles & skipping → "Films in", services/watch_prefs.py `audio_language`;
until they do, the household's starting point under Server → People). The
films' languages are the household's: every language anyone picked, except
the ones the household's own categories already are. For those, the VOD sync
writes each film's copies beside its .strm with Jellyfin's multi-version
naming:

    Heat (1995)/Heat (1995).strm            the version the household has
    Heat (1995)/Heat (1995) - French.strm   the provider's French copy
    Heat (1995)/Heat (1995) - Multi-language.strm

Jellyfin shows one title with a version picker; the bare name stays first,
so it plays unless someone picks another. The plugin puts a person's own
language first for them (VersionOrderFilter). Nobody picked a language:
nothing is read and nothing is written (the sync writes exactly what it did).

- A version is a link only: nothing is opened until someone plays it.
- Films only. Jellyfin 10.11 shows an episode's versions as separate
  episodes (one entry per title is the rule), so series get none.
- Xtream providers only: an M3U playlist's films carry no TMDB id.
- Matched by the TMDB id the provider gives the copy, never by title (a
  localized title would match the wrong film).
- Removed when nobody wants the language any more, when a complete read no
  longer lists the copy, and with the film's own .strm (media_files).
"""
import logging
import re
import threading
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

_soon_guard = threading.Lock()

MULTI = "multi"
MULTI_LABEL = "Multi-language"

# Codes in a category name ("FR - ACTION", "|DE| KINO", "[IT] FILM", "TR: ...")
# -> ISO 639-2/B, the codes people pick from (watch_prefs.LANGUAGES).
_CODES = {
    "EN": "eng", "ENG": "eng", "US": "eng", "USA": "eng",
    "FR": "fre", "FRA": "fre", "FRE": "fre", "VF": "fre",
    "DE": "ger", "GER": "ger", "DEU": "ger",
    "ES": "spa", "ESP": "spa", "SPA": "spa", "LAT": "spa",
    "IT": "ita", "ITA": "ita",
    "TR": "tur", "TUR": "tur",
    "NL": "dut", "NLD": "dut", "DUT": "dut",
    "PT": "por", "POR": "por", "BR": "por",
    "PL": "pol", "POL": "pol",
    "RU": "rus", "RUS": "rus",
    "UA": "ukr", "ARA": "ara",
    "GR": "gre", "GRE": "gre",
    "SE": "swe", "SWE": "swe", "NO": "nor", "NOR": "nor", "DK": "dan", "DAN": "dan", "FI": "fin", "FIN": "fin",
    "RO": "rum", "HU": "hun", "CZ": "cze", "SK": "slo", "BG": "bul", "HR": "hrv", "RS": "srp", "SI": "slv",
    "HI": "hin", "PK": "urd", "IR": "per", "IL": "heb",
    "CN": "chi", "JP": "jpn", "KR": "kor", "VN": "vie", "TH": "tha", "ID": "ind", "PH": "fil",
}
# Whole words in a category name ("FRENCH MOVIES", "CINE LATINO").
_WORDS = {
    "ENGLISH": "eng", "FRENCH": "fre", "FRANCAIS": "fre", "GERMAN": "ger", "DEUTSCH": "ger",
    "SPANISH": "spa", "ESPANOL": "spa", "LATINO": "spa", "CASTELLANO": "spa",
    "ITALIAN": "ita", "ITALIANO": "ita", "TURKISH": "tur", "TURK": "tur", "DUTCH": "dut",
    "PORTUGUESE": "por", "BRAZIL": "por", "BRASIL": "por", "POLISH": "pol", "POLSKI": "pol",
    "RUSSIAN": "rus", "ARABIC": "ara", "GREEK": "gre", "SWEDISH": "swe", "NORWEGIAN": "nor",
    "DANISH": "dan", "FINNISH": "fin", "HINDI": "hin", "ROMANIAN": "rum", "HUNGARIAN": "hun",
    "TAMIL": "tam", "TELUGU": "tel", "ARABIC": "ara", "UKRAINIAN": "ukr",
}
# Left out on purpose: country codes that don't say one language ("IN" India,
# "AR" Argentina or Arabic, "UK" Britain or Ukraine, "BE", "CH", "CA").
_LEAD_RE = re.compile(r"^[|\[(]?\s*([A-Z]{2,3})\s*(?:[|\]):]|\s+-\s|\s*-\s+|\s+\|)")
# Subtitled copies keep the original audio: they are no dub.
_SUBBED_RE = re.compile(r"\b(?:VOST\w*|SUBS?|SUBBED|SUBTITLED|SUBTITLES|MULTI[- ]?SUBS?)\b")
_MULTI_RE = re.compile(r"\bMULTI(?:[- ]?(?:AUDIO|LANG\w*|DUB\w*))?\b")


def _plain(text: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in t if not unicodedata.combining(c)).upper().strip()


def category_language(name: str) -> Optional[str]:
    """The audio language a VOD category is in: an ISO 639-2/B code, MULTI for
    several audio tracks, None when the name doesn't say (or says subtitles)."""
    text = _plain(name)
    if not text:
        return None
    multi = _MULTI_RE.search(text)
    if _SUBBED_RE.search(text) and not (multi and not re.search(r"MULTI[- ]?SUBS?", text)):
        return None
    if multi:
        return MULTI
    # A language word says more than a country code ("IN | TAMIL MOVIES")
    for word in re.findall(r"[A-Z]+", text):
        if word in _WORDS:
            return _WORDS[word]
    m = _LEAD_RE.match(text)
    if m and m.group(1) in _CODES:
        return _CODES[m.group(1)]
    return None


def label(code: str) -> Optional[str]:
    """What the version is called in Jellyfin's picker ("French")."""
    if code == MULTI:
        return MULTI_LABEL
    from services.watch_prefs import NAMES
    return NAMES.get(code)


def _labels() -> dict:
    from services.watch_prefs import NAMES
    out = {name.casefold(): code for code, name in NAMES.items()}
    out[MULTI_LABEL.casefold()] = MULTI
    return out


def version_path(strm: Path, code: str) -> Path:
    return strm.with_name(f"{strm.stem} - {label(code)}.strm")


def version_files(strm) -> dict:
    """code -> path of the versions Tentacle wrote beside this .strm (only
    names it would write: anyone else's files are never touched)."""
    if not strm:
        return {}
    strm = Path(strm)
    prefix = f"{strm.stem} - "
    known = _labels()
    out = {}
    try:
        for f in strm.parent.iterdir():
            if f.suffix != ".strm" or not f.name.startswith(prefix) or f == strm:
                continue
            code = known.get(f.name[len(prefix):-len(".strm")].casefold())
            if code and _holds_stream_link(f):
                out[code] = f
    except OSError:
        pass
    return out


def _holds_stream_link(f: Path) -> bool:
    """Only a file holding a provider stream's link (as Tentacle writes them)
    counts as a version: a person's own "Heat (1995) - Spanish.strm" with
    anything else in it is never touched."""
    from services.sync import _play_ref
    try:
        if f.stat().st_size > 4096:
            return False
        return _play_ref(f.read_text(encoding="utf-8").strip()) is not None
    except (OSError, UnicodeDecodeError):
        return False


def remove_versions(strm, keep: Iterable[str] = ()) -> int:
    """Delete this film's language versions except `keep`; how many went."""
    keep = set(keep)
    n = 0
    for code, f in version_files(strm).items():
        if code in keep:
            continue
        try:
            f.unlink()
            n += 1
        except OSError as e:
            logger.warning(f"[Versions] Could not remove {f.name}: {e}")
    return n


def _remove_every_version(strm) -> tuple:
    """(removed, True when the folder was read and every one went)."""
    if not strm:
        return 0, True
    strm = Path(strm)
    try:
        list(strm.parent.iterdir())   # a folder that isn't there (mount down) is no clean removal
    except OSError:
        return 0, False
    files = version_files(strm)
    n = remove_versions(strm)
    return n, n == len(files)


def wanted_languages(db) -> set:
    """Every language someone in the household wants films in (codes)."""
    from models.database import TentacleUser
    from services import watch_prefs
    out = set()
    users = db.query(TentacleUser).all()
    for user in users:
        code = watch_prefs.for_person(db, user).get("audio_language")
        if code and code != watch_prefs.ORIGINAL:
            out.add(code)
    if not users:
        code = watch_prefs.defaults(db).get("audio_language")
        if code and code != watch_prefs.ORIGINAL:
            out.add(code)
    return out


def household_versions(db, provider) -> set:
    """The versions this provider's films get: the wanted languages its
    chosen categories aren't already in, plus MULTI when there is one."""
    from models.database import ProviderCategory
    wanted = wanted_languages(db)
    if not wanted:
        return set()
    own = set()
    for (name,) in db.query(ProviderCategory.category_name).filter(
            ProviderCategory.provider_id == provider.id, ProviderCategory.type == "movie",
            ProviderCategory.whitelisted == True).all():  # noqa: E712
        code = category_language(name)
        if code and code != MULTI:
            own.add(code)
    if not own:
        # Its categories don't name a language ("ACTION", "4K"): the
        # household's own is its first subtitle language (Server → People).
        from services.watch_prefs import defaults
        own.add(defaults(db)["subtitle_languages"][0])
    codes = wanted - own
    return codes | {MULTI} if codes else set()


def _stream_number(strm: Path) -> Optional[int]:
    from services.sync import _play_ref
    try:
        ref = _play_ref(strm.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeDecodeError):
        return None
    return ref[1] if ref else None


# Set once a version was written: with nobody picking a language, the sync
# looks for versions to remove only while this says there may be some.
WRITTEN_SETTING = "dub_versions_written_{}"   # per provider id
# Other-language categories that have listed copies before (per provider): an
# empty answer from one of them is no complete read.
SEEN_SETTING = "dub_versions_seen_{}"


def _plays_provider(f: Path, provider, others: tuple) -> bool:
    """Does this version's link play a stream of `provider`? Only a link that
    names another configured provider (its id, or its account) is someone
    else's: an older address of this one is still this one (#185 D3)."""
    from services.sync import _stream_origin
    other_ids, other_pairs = others
    try:
        origin = _stream_origin(f.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeDecodeError):
        return True
    if origin is None:
        return True
    if origin[0] == "pid":
        return origin[1] == provider.id    # another one's, or one since deleted
    return (origin[1], origin[2]) not in other_pairs


def _other_providers(db, provider) -> tuple:
    from models.database import Provider
    from services.sync import _account_of
    mine = _account_of(provider)
    ids, pairs = set(), set()
    for p in db.query(Provider).filter(Provider.id != provider.id).all():
        ids.add(p.id)
        pair = _account_of(p)
        if pair and pair != mine:
            pairs.add(pair)
    return ids, pairs


_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def _names_the_film(stream: dict, row) -> bool:
    """A copy is the film its TMDB id says only when its label agrees: the
    same title, or a year within one of the film's (a dub's title is often
    translated). Panels get ids wrong; a copy that says neither is skipped."""
    from services.sync import _plain_title
    name = str(stream.get("name") or "")
    label = re.sub(r"[(\[][^)\]]*[)\]]", " ", _YEAR_RE.sub("", _LEAD_STRIP.sub("", name)))   # "(VF)", "[4K]"
    plain = _plain_title(label)
    title = _plain_title(row.title)
    # The whole label, or a long title inside it ("Heat (VF)"): a short one
    # ("Up", "It") is inside far too many labels to say anything.
    if title and (plain == title or (len(title) >= 6 and title in plain)):
        return True
    years = [int(y) for y in _YEAR_RE.findall(name)]
    y = str(stream.get("year") or "").strip()[:4]
    if y.isdigit():
        years.append(int(y))
    try:
        film = int(str(row.year or "")[:4])
    except ValueError:
        return False
    return any(abs(v - film) <= 1 for v in years)


_LEAD_STRIP = re.compile(r"^\s*[|\[(]?\s*[A-Za-z]{2,3}\s*(?:[|\]):]|\s+-\s)\s*")


def sync_versions(db, provider, client, cancel_check=None, progress_callback=None,
                  progress_stats: dict = None, stand_aside: bool = False) -> dict:
    """Write and prune the language versions of this provider's films.
    Never raises for a provider error: a category that can't be read (or
    answers with nothing) keeps the versions it gave; only a complete read
    removes one. `progress_stats`: the film counts shown while it waits.
    `stand_aside` (the pass a "Films in" change starts): live TV or a
    recording ends the pass instead of waiting with the sync lock held; what
    it wrote stays, the nightly sync does the rest."""
    from models.database import Movie, ProviderCategory, get_setting, set_setting
    from services.sync import (_read_category, _pause_between_categories, _refused_reason,
                               _provider_tmdb_hint, _write_strm, chown_path)
    stats = {"written": 0, "removed": 0, "categories": 0, "unread": 0}
    codes = household_versions(db, provider)
    flag = WRITTEN_SETTING.format(provider.id)
    rows = db.query(Movie).filter(Movie.provider_id == provider.id, Movie.strm_path.isnot(None)).all()

    def main_of(row) -> Optional[Path]:
        p = Path(row.strm_path)
        return None if row.strm_disabled or row.tmdb_id <= 0 or not p.is_file() else p

    if not codes:
        if (get_setting(db, flag, "") or "") != "1":
            return stats
        clean = True
        for row in rows:
            n, ok = _remove_every_version(row.strm_path)
            stats["removed"] += n
            clean = clean and ok
        if clean:
            set_setting(db, flag, "")
        if stats["removed"]:
            logger.info(f"[Versions] {provider.name}: {stats['removed']} language version(s) removed "
                        f"(nobody picks another language)")
        return stats

    cats = [c for c in db.query(ProviderCategory).filter(
        ProviderCategory.provider_id == provider.id, ProviderCategory.type == "movie").all()
        if category_language(c.category_name) in codes]
    ours = {row.tmdb_id: row for row in rows if main_of(row)}
    seen_key = SEEN_SETTING.format(provider.id)
    seen = set(filter(None, (get_setting(db, seen_key, "") or "").split(",")))
    seen_before = set(seen)
    if not ours:
        cats = []      # no film of this provider: nothing to read
    # A stream the admin blocked never comes back as a version; one they
    # fixed is the film they said, not the one the provider claims.
    from services.wrong_match import blocked_keys, override_keys
    blocked = blocked_keys(db, provider.id, "movie")
    overrides = override_keys(db, provider.id, "movie")
    others = _other_providers(db, provider)
    found = {}   # tmdb_id -> code -> [stream]
    complete = True
    for cat in cats:
        if cancel_check and cancel_check():
            from services.exceptions import SyncCancelledError
            raise SyncCancelledError("Cancelled by user")
        if _refused_reason(client):
            complete = False
            break
        pause = getattr(client, "job_pause", None)
        if stand_aside and pause is not None and pause.would_wait():
            complete = False
            stats["stood_aside"] = True
            break
        _pause_between_categories(client, db, progress_callback, "movies",
                                  f"Other languages: {cat.category_name}", progress_stats or {})
        try:
            streams = _read_category(client, client.get_vod_streams, cat, cancel_check)
        except Exception as e:
            if type(e).__name__ == "SyncCancelledError":
                raise
            complete = False
            stats["unread"] += 1
            logger.info(f"[Versions] {cat.category_name}: not read ({type(e).__name__})")
            continue
        if not streams:
            # One empty answer from a category known to hold titles is no
            # proof the copies are gone (the films' own sync guards the same
            # way): nothing is removed this time. One that is always empty
            # counts as read.
            if cat.title_count or cat.category_id in seen:
                complete = False
                stats["unread"] += 1
            continue
        seen.add(cat.category_id)
        stats["categories"] += 1
        code = category_language(cat.category_name)
        from services.sync import _panel_id
        for s in streams:
            num = _panel_id(s.get("stream_id")) if isinstance(s, dict) else None
            if num is None:
                continue
            s["stream_id"] = int(num)
            key = str(num)
            if key in blocked:
                continue
            fixed = overrides.get(key)
            tid = fixed or _provider_tmdb_hint(s)
            if tid in ours and (fixed or _names_the_film(s, ours[tid])):
                found.setdefault(tid, {}).setdefault(code, []).append(s)

    # Two rows on one .strm (a layout from before #155): which film the
    # versions would be is unclear, so they are left as they are.
    counts = {}
    for row in rows:
        counts[row.strm_path] = counts.get(row.strm_path, 0) + 1
    if seen != seen_before:
        set_setting(db, seen_key, ",".join(sorted(seen)))
    for row in rows:
        if counts.get(row.strm_path, 0) > 1:
            continue
        main = main_of(row)
        if main is None:
            stats["removed"] += remove_versions(row.strm_path)
            continue
        have = version_files(main)
        main_num = _stream_number(main)
        written = set()
        for code, streams in (found.get(row.tmdb_id) or {}).items():
            streams = [s for s in streams if int(s["stream_id"]) != main_num]
            if not streams:
                continue
            current = _stream_number(have[code]) if code in have else None
            pick = next((s for s in streams if int(s["stream_id"]) == current), None) or \
                min(streams, key=lambda s: int(s["stream_id"]))
            from services.sync import _container_of
            url = client.movie_stream_url(pick["stream_id"], _container_of(pick))
            path = version_path(main, code)
            if len(path.name.encode("utf-8")) > 255:
                continue   # a long title's name has no room for " - <language>"
            try:
                if not (path.is_file() and path.read_text(encoding="utf-8").strip() == url):
                    if (get_setting(db, flag, "") or "") != "1":
                        set_setting(db, flag, "1")
                    _write_strm(path, url)
                    chown_path(path)
                    stats["written"] += 1
                written.add(code)
            except (OSError, UnicodeDecodeError) as e:
                logger.warning(f"[Versions] Could not write {path.name}: {e}")
                if code in have:
                    written.add(code)
        # A version left by another provider (the film was taken over) is
        # never kept unless this pass wrote it.
        theirs = {c for c, f in have.items() if not _plays_provider(f, provider, others)}
        theirs |= {c for c, f in have.items() if str(_stream_number(f)) in blocked}
        keep = written if complete else written | ((set(have) & codes) - theirs)
        stats["removed"] += remove_versions(main, keep)
    logger.info(f"[Versions] {provider.name}: {len(cats)} other-language categories "
                f"({stats['unread']} unread), {stats['written']} version(s) written, "
                f"{stats['removed']} removed")
    return stats


# ── a person picked a language: their films get it now, not tomorrow ──────

_soon = {"running": False, "again": False}
PASS_GAP_SECONDS = 120


def refresh_soon() -> None:
    """Run the versions pass for every Xtream provider in the background
    (one at a time, after any VOD sync running now), then have Jellyfin scan
    for the files it added or removed. Called when the household's film
    languages change; a change during a pass runs one more pass."""
    import threading
    with _soon_guard:
        if _soon["running"]:
            _soon["again"] = True
            return
        _soon["running"] = True

    def work():
        while True:
            with _soon_guard:
                _soon["again"] = False
            changed = 0
            try:
                changed = _run_all()
            except Exception as e:
                logger.warning(f"[Versions] {type(e).__name__}")
            if changed:
                _scan_jellyfin()
            with _soon_guard:
                if not _soon["again"]:
                    _soon["running"] = False
                    return
            # Several changes in a row: one pass at most every PASS_GAP
            # seconds, gentle on the provider.
            import time
            time.sleep(PASS_GAP_SECONDS)

    threading.Thread(target=work, name="tentacle-versions", daemon=True).start()


def _scan_jellyfin() -> None:
    import models.database as mdb
    from services.jellyfin import JellyfinService
    db = mdb.SessionLocal()
    try:
        url = mdb.get_setting(db, "jellyfin_url", "") or ""
        key = mdb.get_setting(db, "jellyfin_api_key", "") or ""
        if url and key:
            JellyfinService(url, key).scan_library_without_cancelling()
    except Exception as e:
        logger.warning(f"[Versions] Jellyfin wasn't asked to scan: {type(e).__name__}")
    finally:
        db.close()


def _run_all() -> int:
    """Files written or removed, over every provider."""
    import models.database as mdb
    from services import sync
    changed = 0
    db = mdb.SessionLocal()
    try:
        if sync._vod_root_unavailable(sync.VOD_MOVIES_ROOT):
            logger.info("[Versions] The films folder isn't there (not mounted): nothing done")
            return 0
        providers = [p for p in db.query(mdb.Provider).all()
                     if p.active and (p.provider_type or "xtream") == "xtream" and p.server_url]
        for provider in providers:
            with sync._vod_sync_lock:
                sync._vod_sync_holder = f"{provider.name} (other-language versions)"
                try:
                    client = sync.make_provider_client(provider)
                    if not isinstance(client, sync.XtreamClient):
                        continue
                    from services.provider_activity import JobPause
                    client.job_pause = JobPause(db, "the other-language versions", None)
                    client.job_pause.provider = provider
                    client.vod_links = sync.vod_links_for(db, provider)
                    s = sync_versions(db, provider, client, stand_aside=True)
                    changed += s["written"] + s["removed"]
                    if s.get("stood_aside"):
                        _soon["again"] = True   # live TV: tried again after PASS_GAP_SECONDS
                except Exception as e:
                    db.rollback()
                    # The type only: a requests error's text can carry the login
                    logger.warning(f"[Versions] {provider.name}: {type(e).__name__}")
                finally:
                    sync._vod_sync_holder = None
    finally:
        db.close()
    return changed
