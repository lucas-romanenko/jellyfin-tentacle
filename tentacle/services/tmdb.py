"""
Tentacle - TMDB Service
Full metadata fetching with caching.
Ported and expanded from xtream_to_jellyfin.py
"""

import re
import json
import hashlib
import logging
import threading
import requests
from pathlib import Path
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Optional, Tuple, Dict, Any
from services.exceptions import TMDBConnectionError

logger = logging.getLogger(__name__)

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

# Built-in TMDB API key for Tentacle (read-only, non-commercial open-source use)
# Users can override this in Settings with their own token
TMDB_DEFAULT_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiIzYTExMzFlMWZlOGQxODdiMzI2OGZkY2RkOWZjYWU0ZiIsIm5iZiI6MTc3NDU2MTU0Ny4zOSwic3ViIjoiNjljNWE5MGJjM2JjMTcwYjg5YWQ4OThjIiwic2NvcGVzIjpbImFwaV9yZWFkIl0sInZlcnNpb24iOjF9._Fi__rAY1Qd5PcpA0KNF6iN1mXLI0Rs2AvDZwmW53Rw"


# Characters that show as nothing (zero-width space, joiners, word joiner,
# BOM). TMDB titles carry them now and then ("The Birthday\u200b Gift\u200b"),
# and in a folder name, .nfo title or item name they stop a search for the
# words from finding it (#888).
# Bumped when what get_*_details picks as the trailer changes: details
# cached before are asked again (#933: original-language trailers).
TRAILER_VERSION = 1

_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))


def visible(text):
    """`text` without invisible characters (None stays None)."""
    return text.translate(_INVISIBLE).strip() if isinstance(text, str) else text


def get_tmdb_token(db) -> str:
    """Get TMDB token: user override from settings, or built-in default."""
    from models.database import get_setting
    token = get_setting(db, "tmdb_bearer_token")
    return token if token else TMDB_DEFAULT_TOKEN


def _year_within_one(a, b) -> bool:
    """Two years ("2020", "2021") at most one apart; False if either is unknown."""
    try:
        return abs(int(str(a)[:4]) - int(str(b)[:4])) <= 1
    except (TypeError, ValueError):
        return False


# A film from the label's year beats a far-year film exactly titled as the
# label only with at least this share of its TMDB votes (#310). On real
# answers remakes and sequels have 9.5 % or more (Psycho 1998: 9.5 %, Joker:
# Folie à Deux: 10.9 %), the namesakes a re-release label finds 1.6 % or less.
_CREDIBLE_VOTE_SHARE = 0.03


def _similarity(a: str, b: str) -> float:
    a = re.sub(r'[^a-z0-9]', '', (a or '').lower())
    b = re.sub(r'[^a-z0-9]', '', (b or '').lower())
    return SequenceMatcher(None, a, b).ratio()


def _match_score(title: str, year: Optional[str], tmdb_title: str, tmdb_year: Optional[str],
                 popularity: float = 0) -> float:
    score = _similarity(title, tmdb_title)
    if year and tmdb_year:
        if str(year) == str(tmdb_year):
            # Strongly prefer an exact-year match so two same-titled
            # candidates (remake / re-release) resolve to the right one.
            score += 0.20
        else:
            # Year known but mismatched — small penalty so a matching-year
            # candidate with comparable title similarity wins.
            score -= 0.10
    if (popularity or 0) > 50:
        score += 0.05
    return max(0.0, min(score, 1.0))


def label_names_film(title: str, year: Optional[str], film_title: str, film_year: Optional[str],
                     threshold: float = 0.7) -> bool:
    """Would the scorer accept this film (its title and year) for a provider
    label? (Without the popularity bonus: a row doesn't keep it.)"""
    return bool(film_title) and _match_score(title, year, film_title, film_year) >= threshold


def _far_exact(title: str, year: Optional[str], tmdb_title: str, tmdb_year: Optional[str]) -> bool:
    """Exactly the label's title, from two or more years away."""
    try:
        apart = abs(int(str(year)[:4]) - int(str(tmdb_year)[:4])) >= 2
    except (TypeError, ValueError):
        return False
    return apart and bool(re.sub(r'[^a-z0-9]', '', (title or '').lower())) \
        and _similarity(title, tmdb_title) == 1.0


class TMDBService:
    def __init__(self, bearer_token: str, cache_dir: str, match_threshold: float = 0.7):
        self.bearer_token = bearer_token
        self.match_threshold = match_threshold
        self.cache_dir = Path(cache_dir) / "tmdb_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {bearer_token}",
            "Content-Type": "application/json"
        })
        self.enabled = bool(bearer_token)
        # Per-thread flag: did a request in the current lookup fail transiently
        # (429/5xx/timeout/unreachable)? The sync runs lookups on a thread pool.
        self._tl = threading.local()
        # Discover sets fail_fast: once TMDB can't be reached (or doesn't
        # answer), the rest of that page load reads the cache only, instead of
        # waiting out a timeout per section (#273). Nothing else sets it
        # (a library scan: for_scan()).
        self.fail_fast = False
        self._offline = False

    def _lookup_failed(self) -> bool:
        return getattr(self._tl, "failed", False)

    # ── Cache ──────────────────────────────────────────────────────────────

    def _cache_path(self, key: str) -> Path:
        return self.cache_dir / f"{hashlib.md5(key.encode()).hexdigest()}.json"

    # Negative matches (no TMDB result) shouldn't be cached for the full 30
    # days — the title may match later (new TMDB entry, fixed metadata).
    NEGATIVE_TTL_SECONDS = 3 * 86400  # 3 days
    # A details lookup TMDB answered 404 (the id is gone or never existed). Kept
    # briefly so a burst of scans does not ask again for every row (#182).
    MISSING_DETAILS_TTL_SECONDS = 6 * 3600

    def _cache_get(self, key: str, ttl_seconds: int = 30 * 86400) -> Optional[Any]:
        path = self._cache_path(key)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
            # An entry can carry its own TTL (e.g. short TTL for negative
            # matches); fall back to the caller-supplied default otherwise.
            effective_ttl = data.get("ttl", ttl_seconds)
            if data.get("ts", 0) > datetime.now().timestamp() - effective_ttl:
                return data.get("v")
        except Exception:
            pass
        return None

    def _cache_lookup(self, key: str, ttl_seconds: int = 30 * 86400) -> tuple:
        """(hit, value). A stored negative (None) is a hit: _cache_get cannot
        tell it from a miss, so the negative cache was never used (#163, #182)."""
        path = self._cache_path(key)
        if not path.exists():
            return False, None
        try:
            data = json.loads(path.read_text())
            if data.get("ts", 0) > datetime.now().timestamp() - data.get("ttl", ttl_seconds):
                return True, data.get("v")
        except Exception:
            pass
        return False, None

    def _cache_set(self, key: str, value: Any, ttl_seconds: Optional[int] = None):
        # Cache negative results (None) for a shorter window so they expire and
        # get re-checked sooner than positive matches.
        if ttl_seconds is None and value is None:
            ttl_seconds = self.NEGATIVE_TTL_SECONDS
        try:
            payload = {"ts": datetime.now().timestamp(), "v": value}
            if ttl_seconds is not None:
                payload["ttl"] = ttl_seconds
            self._cache_path(key).write_text(json.dumps(payload))
        except Exception:
            pass

    def cleanup_cache(self):
        """Remove expired cache files (older than 30 days)"""
        if not self.cache_dir.exists():
            return 0
        cutoff = datetime.now().timestamp() - (30 * 86400)
        removed = 0
        for path in self.cache_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text())
                if data.get("ts", 0) < cutoff:
                    path.unlink()
                    removed += 1
            except Exception:
                path.unlink(missing_ok=True)
                removed += 1
        logger.info(f"TMDB cache cleanup: removed {removed} expired entries")
        return removed

    # ── API ────────────────────────────────────────────────────────────────

    @staticmethod
    def _valid_id(value) -> bool:
        """A real, positive TMDB id. Rows without one (None, 0, or the negative
        ids given to provider-only titles) used to be requested as tv/None or
        movie/-12 — a 422 that also flagged the lookup as a TMDB failure (#120)."""
        try:
            return int(value) > 0
        except (TypeError, ValueError):
            return False

    def _request(self, endpoint: str, params: dict = None) -> Optional[dict]:
        if not self.enabled:
            return None
        if self._offline:
            raise TMDBConnectionError("TMDB could not be reached earlier in this request")
        try:
            r = self.session.get(
                f"{TMDB_BASE}/{endpoint}",
                params=params or {},
                timeout=10
            )
            self._tl.status = r.status_code
            r.raise_for_status()
            return r.json()
        except requests.ConnectionError as e:
            self._tl.status = None
            self._tl.failed = True
            self._offline = self.fail_fast
            raise TMDBConnectionError(f"Cannot reach TMDB API: {e}")
        except requests.Timeout as e:
            self._tl.status = None
            self._tl.failed = True
            if self.fail_fast:
                self._offline = True
                raise TMDBConnectionError(f"TMDB did not answer: {e}")
            logger.debug(f"TMDB request failed {endpoint}: {e}")
            return None
        except requests.HTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            self._tl.status = status
            # Only a 404 says anything about the title. A refused key (401/403),
            # a rate limit or a server error says nothing — treating those as
            # "no match" cached a negative result for 30 days and let the
            # provider prune remove titles that were never gone.
            if status != 404:
                self._tl.failed = True
            logger.warning(f"TMDB HTTP error {endpoint}: {e}")
            return None
        except Exception as e:
            self._tl.failed = True
            logger.debug(f"TMDB request failed {endpoint}: {e}")
            return None

    # ── Matching ───────────────────────────────────────────────────────────

    def _similarity(self, a: str, b: str) -> float:
        return _similarity(a, b)

    def _find_best_match(self, results: list, title: str, year: Optional[str],
                          title_key: str, year_key: str) -> Optional[Tuple]:
        scored = []  # (score, result, tmdb_title, tmdb_year), TMDB's order
        for result in results[:10]:
            tmdb_title = result.get(title_key, '')
            tmdb_year_raw = result.get(year_key, '')
            tmdb_year = tmdb_year_raw[:4] if tmdb_year_raw else None
            score = _match_score(title, year, tmdb_title, tmdb_year, result.get('popularity', 0))
            scored.append((score, result, tmdb_title, tmdb_year))

        # TMDB's year filter matches ANY release date, re-releases included, so
        # "Dune (2024)" also brings back Dune (2021), and "Alien (2019)" Alien
        # (1979) (#310). Between a film exactly titled as the label from 2+
        # years away and one from the label's year (±1), the near one wins only
        # if it is credible next to it (_CREDIBLE_VOTE_SHARE of its votes).
        # A sequel listed under its base title (Dune: Part Two, Top Gun:
        # Maverick) is; a namesake nobody watched (a 2-vote "Alien" of 2019)
        # isn't, and the re-release label keeps the film it names.
        far = [s for s in scored if _far_exact(title, year, s[2], s[3])]
        if far:
            votes = max(s[1].get('vote_count') or 0 for s in far)
            near = [s for s in scored if _year_within_one(year, s[3])
                    and (s[1].get('vote_count') or 0) >= votes * _CREDIBLE_VOTE_SHARE]
            pick = [s for s in near if s[0] >= self.match_threshold]
            if not pick:
                pick = [s for s in scored if not _year_within_one(year, s[3])]
            scored = pick

        best = None
        best_score = 0
        for score, result, tmdb_title, tmdb_year in scored:
            if score > best_score:
                best_score = score
                best = (result.get('id'), tmdb_title, tmdb_year, score)

        if best and best_score >= self.match_threshold:
            return best
        return None

    # ── Search ─────────────────────────────────────────────────────────────

    def search_movie(self, title: str, year: Optional[str] = None, strict: bool = False) -> Optional[dict]:
        """Search for movie, return full metadata dict or None.

        None means "TMDB has no acceptable match". With ``strict``, a lookup that
        could not complete (429/5xx/timeout/unreachable) raises
        TMDBConnectionError instead, so callers can tell the two apart. A failed
        lookup is never cached as a negative match.
        """
        if not self.enabled:
            return None
        self._tl.failed = False

        cache_key = f"movie_search:{title.lower()}:{year}"
        hit, cached = self._cache_lookup(cache_key)
        if hit:
            return self._fresh_details(cached) if cached else None

        # With the year, then without it (#265)
        for params, results in self._search_passes("search/movie", title, year, "year", "release_date"):
            match = self._find_best_match(results, title, year, "title", "release_date")
            if match:
                tmdb_id, tmdb_title, tmdb_year, score = match
                # Fetch full details
                full = self.get_movie_details(tmdb_id)
                if full:
                    self._cache_set(cache_key, full)
                    return full
                break

        return self._no_match(cache_key, title, strict)

    def _search_passes(self, endpoint: str, title: str, year: Optional[str], year_param: str, date_key: str):
        """(params, results) of each search pass, in order, for search_movie /
        search_series: with the provider's year, then (only when that found
        nothing good enough) once without it. Providers often label a title
        with a local or streaming release year one off from TMDB's, which the
        year filter then never finds (#265). The year-less pass keeps only
        results within one year of the provider's, so a namesake decades
        apart (Heat 1986 vs Heat 1995) is never taken for it. No year: one
        search. A request that failed (429/5xx) stops here, as before."""
        attempts = [{"query": title, year_param: year}, {"query": title}] if year else [{"query": title}]
        for n, params in enumerate(attempts):
            data = self._request(endpoint, params)
            if self._lookup_failed():
                return
            results = (data or {}).get("results") or []
            if n and year:
                results = [r for r in results if _year_within_one(year, (r.get(date_key) or "")[:4])]
            if results:
                yield params, results

    def _no_match(self, cache_key: str, title: str, strict: bool):
        if self._lookup_failed():
            if strict:
                raise TMDBConnectionError(f"TMDB lookup for '{title}' did not complete")
            return None
        self._cache_set(cache_key, None)
        return None

    def search_series(self, title: str, year: Optional[str] = None, strict: bool = False) -> Optional[dict]:
        """Search for series, return full metadata dict or None (see search_movie)."""
        if not self.enabled:
            return None
        self._tl.failed = False

        cache_key = f"series_search:{title.lower()}:{year}"
        hit, cached = self._cache_lookup(cache_key)
        if hit:
            return self._fresh_details(cached) if cached else None

        for params, results in self._search_passes("search/tv", title, year, "first_air_date_year",
                                                   "first_air_date"):
            match = self._find_best_match(results, title, year, "name", "first_air_date")
            if match:
                tmdb_id, tmdb_title, tmdb_year, score = match
                full = self.get_series_details(tmdb_id)
                if full:
                    self._cache_set(cache_key, full)
                    return full
                break

        return self._no_match(cache_key, title, strict)

    # ── Full Details ───────────────────────────────────────────────────────

    @staticmethod
    def _pick_video(videos_data: dict, lang: str = "", original: Optional[str] = None,
                    types=("Trailer", "Teaser")) -> Optional[dict]:
        """The best YouTube video of `types` (earlier wins; None = any) from TMDB's
        videos answer: within a type, the household's language, then one
        without a language, then the title's own (#933), then any other;
        official ones before the rest. None when there is none."""
        from services.artwork_language import _two
        results = (videos_data or {}).get("results") or []
        langs = [lang or None, None, _two(original) or None]
        best = None
        for v in results:
            if not isinstance(v, dict) or v.get("site") != "YouTube" or not v.get("key"):
                continue
            if types is not None and v.get("type") not in types:
                continue
            vl = v.get("iso_639_1") or None
            rank = (types.index(v["type"]) if types else 0, langs.index(vl) if vl in langs else len(langs),
                    not v.get("official"))
            if best is None or rank < best[0]:
                best = (rank, v)
        return best[1] if best else None

    @classmethod
    def _extract_trailer_url(cls, videos_data: dict, lang: str = "", original: Optional[str] = None) -> Optional[str]:
        """The best YouTube trailer URL (Discover's Trailer button): a
        trailer, then a teaser, then any YouTube video."""
        v = cls._pick_video(videos_data, lang, original) or cls._pick_video(videos_data, lang, original, types=None)
        return f"https://www.youtube.com/watch?v={v['key']}" if v else None

    def _apply_trailer(self, result: dict, data: dict, path: str) -> None:
        """trailer_url and nfo_trailer (#933). The videos appended to the
        details are the household language's and those without one; with no
        trailer or teaser among them and a title in another language, one
        more request adds its own language's (a Turkish film's Turkish
        trailer). nfo_trailer is the YouTube key of a trailer or teaser only
        (never a clip or a featurette), or None."""
        from services import artwork_language as A
        lang = A.current()
        videos = data.get("videos") or {}
        original = data.get("original_language")
        own = A._two(original)
        answered = True
        if own and own != lang and "videos" in data and not self._pick_video(videos, lang, original) \
                and data.get("id"):
            try:
                more = self._request(f"{path}/{int(data['id'])}/videos", {"include_video_language": own})
            except TMDBConnectionError:
                more = None
            answered = more is not None
            videos = {"results": list(videos.get("results") or []) + list((more or {}).get("results") or [])}
        result["trailer_url"] = self._extract_trailer_url(videos, lang, original)
        nfo = self._pick_video(videos, lang, original)
        result["nfo_trailer"] = nfo["key"] if nfo else None
        if answered or nfo:
            # Without it (TMDB didn't answer the extra request) the cached
            # details are asked again next time, never kept as "no trailer"
            result["trailer_v"] = TRAILER_VERSION

    RELATED_TTL_SECONDS = 7 * 86400

    def get_related(self, media_type: str, tmdb_id: int) -> Optional[dict]:
        """TMDB's titles related to one ("More Like This", #292): ids only,
        {"collection": the other films of its collection by release date,
        "recommendations": [...], "similar": [...]} in TMDB's order. One
        details request (recommendations and similar appended) plus one for
        a film's collection; kept 7 days. None when TMDB could not answer
        (not kept: the next open asks again); empty lists for an id TMDB
        doesn't know."""
        if media_type not in ("movie", "tv") or not self._valid_id(tmdb_id):
            return None
        cache_key = f"related:{media_type}:{int(tmdb_id)}"
        hit, cached = self._cache_lookup(cache_key, ttl_seconds=self.RELATED_TTL_SECONDS)
        if hit and cached is not None:
            return cached
        empty = {"collection": [], "recommendations": [], "similar": []}
        self._tl.status = None
        data = self._request(f"{media_type}/{int(tmdb_id)}", {"append_to_response": "recommendations,similar"})
        if not data:
            if getattr(self._tl, "status", None) == 404:
                self._cache_set(cache_key, empty, ttl_seconds=self.MISSING_DETAILS_TTL_SECONDS)
                return empty
            return None

        def ids(block):
            return [r["id"] for r in ((data.get(block) or {}).get("results") or [])
                    if isinstance(r, dict) and self._valid_id(r.get("id")) and r["id"] != int(tmdb_id)]
        out = {**empty, "recommendations": ids("recommendations"), "similar": ids("similar")}
        ttl = self.RELATED_TTL_SECONDS
        coll = data.get("belongs_to_collection") or {}
        if media_type == "movie" and self._valid_id(coll.get("id")):
            answer = self._request(f"collection/{int(coll['id'])}")
            if answer is None:
                ttl = 3600     # the collection didn't answer: ask again soon
            parts = [p for p in ((answer or {}).get("parts") or [])
                     if isinstance(p, dict) and self._valid_id(p.get("id")) and p["id"] != int(tmdb_id)]
            out["collection"] = [p["id"] for p in sorted(parts, key=lambda p: (p.get("release_date") or "9999", p["id"]))]
        self._cache_set(cache_key, out, ttl_seconds=ttl)
        return out

    # ── Artwork in the household's language (#888) ──────────────────────

    @staticmethod
    def _details_params() -> dict:
        """Credits, videos (the household's language, none, English) and
        the images in the household's language or without text, in the one
        details request (a few KB more)."""
        from services.artwork_language import current
        return {"append_to_response": "credits,videos,images",
                "include_image_language": f"{current()},null",
                # English last: the one language most titles have a trailer in
                "include_video_language": ",".join(dict.fromkeys([current(), "null", "en"]))}

    @staticmethod
    def _other_art_language(cached) -> bool:
        """A cached details answer whose pictures were picked for another
        household language (an admin changed it), or before artwork
        languages (no logo in it): asked again. "No such title" stays."""
        from services.artwork_language import current
        return isinstance(cached, dict) and bool(cached) and (
            cached.get("art_lang") != current() or cached.get("trailer_v") != TRAILER_VERSION)

    def _fresh_details(self, cached: dict) -> Optional[dict]:
        """A search or IMDb hit kept with its details: those details again
        through get_*_details when their pictures are stale."""
        if not self._other_art_language(cached) or not self._valid_id(cached.get("tmdb_id")):
            return cached
        if cached.get("media_type") == "series":
            return self.get_series_details(cached["tmdb_id"]) or cached
        return self.get_movie_details(cached["tmdb_id"]) or cached

    def _apply_artwork(self, result: dict, data: dict, path: str) -> None:
        """Poster, backdrop and logo out of the appended images, in the
        order services/artwork_language.py gives; TMDB's own poster and
        backdrop stay when no image fits. The appended images are only the
        household language and textless ones (the title's own language isn't
        known before the answer): with no logo among them, one more request
        adds the title's own language's (a German logo for a German film)."""
        from services import artwork_language as A
        lang = A.current()
        images = data.get("images") or {}
        original = data.get("original_language")
        own = A._two(original)
        if own and own != lang and not A.pick_logo(images.get("logos"), lang, None) and data.get("id"):
            try:
                more = self._request(f"{path}/{int(data['id'])}/images", {"include_image_language": own}) or {}
            except TMDBConnectionError:
                more = {}
            images = {k: list(images.get(k) or []) + list(more.get(k) or []) for k in ("logos", "posters", "backdrops")}
        result["art_lang"] = lang
        poster = A.pick_poster(images.get("posters"), lang, original)
        if poster:
            result["poster_path"] = poster["file_path"]
        backdrop = A.pick_backdrop(images.get("backdrops"), lang, original)
        if backdrop:
            result["backdrop_path"] = backdrop["file_path"]
        logo = A.pick_logo(images.get("logos"), lang, original)
        result["logo_path"] = logo["file_path"] if logo else None
        result["logo_lang"] = (logo.get("iso_639_1") or "") if logo else None

    def get_movie_details(self, tmdb_id: int) -> Optional[dict]:
        if not self._valid_id(tmdb_id):
            return None
        cache_key = f"movie_details:{tmdb_id}"
        hit, cached = self._cache_lookup(cache_key)
        if hit and not self._other_art_language(cached):
            return cached or None

        self._tl.status = None
        data = self._request(f"movie/{tmdb_id}", self._details_params())
        if not data:
            if getattr(self._tl, "status", None) == 404:
                self._cache_set(cache_key, None, ttl_seconds=self.MISSING_DETAILS_TTL_SECONDS)
            return None

        result = {
            "tmdb_id": data.get("id"),
            "title": visible(data.get("title", "")),
            "year": data.get("release_date", "")[:4] if data.get("release_date") else None,
            "overview": data.get("overview", ""),
            "runtime": data.get("runtime"),
            "rating": round(data.get("vote_average", 0), 1),
            "vote_count": data.get("vote_count", 0),
            "genres": [g["name"] for g in data.get("genres", [])],
            "poster_path": data.get("poster_path"),
            "backdrop_path": data.get("backdrop_path"),
            "imdb_id": data.get("imdb_id"),
            "tagline": data.get("tagline", ""),
            "status": data.get("status", ""),
            "original_language": data.get("original_language", ""),
            "cast": [
                {"name": c["name"], "character": c["character"]}
                for c in data.get("credits", {}).get("cast", [])[:10]
            ],
            "directors": [
                c["name"] for c in data.get("credits", {}).get("crew", [])
                if c.get("job") == "Director"
            ][:3],
            "studios": [s["name"] for s in data.get("production_companies", [])[:3]],
            "media_type": "movie",
        }
        self._apply_artwork(result, data, "movie")
        self._apply_trailer(result, data, "movie")

        self._cache_set(cache_key, result)
        return result

    def get_series_details(self, tmdb_id: int) -> Optional[dict]:
        if not self._valid_id(tmdb_id):
            return None
        cache_key = f"series_details:{tmdb_id}"
        hit, cached = self._cache_lookup(cache_key, ttl_seconds=7 * 86400)
        if hit and cached is None:
            return None  # TMDB said 404 a moment ago
        # "imdb_id": answers cached before it was asked for are fetched again
        if hit and "seasons" in cached and "imdb_id" in cached and not self._other_art_language(cached):
            return cached

        self._tl.status = None
        params = self._details_params()
        params["append_to_response"] += ",external_ids"
        data = self._request(f"tv/{tmdb_id}", params)
        if not data:
            if getattr(self._tl, "status", None) == 404:
                self._cache_set(cache_key, None, ttl_seconds=self.MISSING_DETAILS_TTL_SECONDS)
            return None

        result = {
            "tmdb_id": data.get("id"),
            "title": visible(data.get("name", "")),
            "year": data.get("first_air_date", "")[:4] if data.get("first_air_date") else None,
            "overview": data.get("overview", ""),
            "rating": round(data.get("vote_average", 0), 1),
            "vote_count": data.get("vote_count", 0),
            "genres": [g["name"] for g in data.get("genres", [])],
            "poster_path": data.get("poster_path"),
            "backdrop_path": data.get("backdrop_path"),
            "status": data.get("status", ""),
            "number_of_seasons": data.get("number_of_seasons"),
            "number_of_episodes": data.get("number_of_episodes"),
            "original_language": data.get("original_language", ""),
            "cast": [
                {"name": c["name"], "character": c["character"]}
                for c in data.get("credits", {}).get("cast", [])[:10]
            ],
            "creators": [c["name"] for c in data.get("created_by", [])[:3]],
            "studios": [s["name"] for s in data.get("production_companies", [])[:3]],
            "media_type": "series",
            "imdb_id": (data.get("external_ids") or {}).get("imdb_id"),
            "seasons": [
                {
                    "season_number": s.get("season_number"),
                    "name": s.get("name", ""),
                    "episode_count": s.get("episode_count", 0),
                    "air_date": s.get("air_date"),
                    "poster_path": s.get("poster_path"),
                }
                for s in data.get("seasons", [])
            ],
        }
        self._apply_artwork(result, data, "tv")
        self._apply_trailer(result, data, "tv")

        self._cache_set(cache_key, result)
        return result

    def get_season_episodes(self, tmdb_id: int, season_number: int) -> Optional[list]:
        """Fetch episodes for a specific season. Cached for 7 days."""
        if not self.enabled or not self._valid_id(tmdb_id):
            return None

        cache_key = f"season_episodes:{tmdb_id}:{season_number}"
        cached = self._cache_get(cache_key, ttl_seconds=7 * 86400)
        if cached is not None:
            return cached

        data = self._request(f"tv/{tmdb_id}/season/{season_number}")
        if not data:
            return None

        episodes = [
            {
                "episode_number": ep.get("episode_number"),
                "name": ep.get("name", ""),
                "overview": ep.get("overview", ""),
                "air_date": ep.get("air_date"),
                "runtime": ep.get("runtime"),
                "still_path": ep.get("still_path"),
            }
            for ep in data.get("episodes", [])
        ]

        self._cache_set(cache_key, episodes)
        return episodes

    def find_by_imdb_id(self, imdb_id: str) -> Optional[dict]:
        """Look up a movie or series by IMDb ID using TMDB's /find endpoint.

        Returns the same metadata dict as get_movie_details/get_series_details,
        or None if not found. A lookup that could not complete (429/5xx/timeout)
        also returns None but is never cached as "not found", and leaves
        lookup_failed() True so the caller can tell the two apart — the same
        rule search_movie follows. Without it a list refresh during a TMDB
        hiccup could not tell a failure from a title TMDB lacks, dropped the
        title from the list and stripped the list's tag from it.
        """
        if not self.enabled or not imdb_id:
            return None
        self._tl.failed = False

        # "find_imdb2": versions before #163 cached a failed /find (429, 5xx) as
        # None too. Those entries could not be told from a real "no such title"
        # and, read now, would drop list items for up to three days.
        cache_key = f"find_imdb2:{imdb_id}"
        hit, cached = self._cache_lookup(cache_key)
        if hit:
            return self._fresh_details(cached) if cached else None

        try:
            data = self._request(f"find/{imdb_id}", {"external_source": "imdb_id"})
        except TMDBConnectionError:
            return None  # the flag is set
        if not data:
            return self._no_match(cache_key, imdb_id, False)

        # Check movie results first, then TV
        movie_results = data.get("movie_results", [])
        if movie_results:
            tmdb_id = movie_results[0].get("id")
            if tmdb_id:
                result = self.get_movie_details(tmdb_id)
                if result is None:
                    return self._no_match(cache_key, imdb_id, False)
                self._cache_set(cache_key, result)
                return result

        tv_results = data.get("tv_results", [])
        if tv_results:
            tmdb_id = tv_results[0].get("id")
            if tmdb_id:
                result = self.get_series_details(tmdb_id)
                if result is None:
                    return self._no_match(cache_key, imdb_id, False)
                self._cache_set(cache_key, result)
                return result

        self._cache_set(cache_key, None)
        return None

    def lookup_failed(self) -> bool:
        """Whether the last lookup on this thread failed rather than found nothing."""
        return self._lookup_failed()

    def find_images_by_tvdb_id(self, tvdb_id: int) -> Optional[dict]:
        """Look up TMDB poster/backdrop by TheTVDB ID. Returns {'poster': '/path.jpg', 'backdrop': '/path.jpg'} or None."""
        if not self.enabled or not tvdb_id:
            return None

        cache_key = f"tvdb_images:{tvdb_id}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            if not cached:
                return None
            try:
                return json.loads(cached) if isinstance(cached, str) else cached
            except (json.JSONDecodeError, TypeError):
                return None

        self._tl.failed = False
        data = self._request(f"find/{tvdb_id}", {"external_source": "tvdb_id"})
        for key in ("tv_results", "movie_results"):
            results = (data or {}).get(key, [])
            if results:
                result = {"poster": results[0].get("poster_path"), "backdrop": results[0].get("backdrop_path")}
                self._cache_set(cache_key, result)
                return result

        # A failed request says nothing about the show: not cached (#795).
        if not self._lookup_failed():
            self._cache_set(cache_key, "", ttl_seconds=self.NEGATIVE_TTL_SECONDS)
        return None

    def find_by_tvdb_id(self, tvdb_id: int) -> Optional[int]:
        """Resolve a TheTVDB id to its TMDB id via /find. Returns the TMDB id or None.

        Sonarr is TheTVDB-native, so brand-new shows often have a tvdbId before TMDB
        lists them. Once TMDB catches up, this exact cross-reference recovers the TMDB
        id so the show picks up metadata — more reliable than a fuzzy title search.
        """
        if not self.enabled or not tvdb_id:
            return None

        cache_key = f"tvdb_to_tmdb:{tvdb_id}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            try:
                return int(cached) if cached else None
            except (ValueError, TypeError):
                return None

        self._tl.failed = False
        data = self._request(f"find/{tvdb_id}", {"external_source": "tvdb_id"})
        if data:
            for key in ("tv_results", "movie_results"):
                results = data.get(key, [])
                if results and results[0].get("id"):
                    tmdb_id = results[0]["id"]
                    self._cache_set(cache_key, str(tmdb_id))
                    return tmdb_id

        # A 5xx, 429, refused key or timeout says nothing about the show:
        # not cached, asked again next time; lookup_failed() tells the caller
        # (#795). A real no-match is asked again after NEGATIVE_TTL_SECONDS.
        if not self._lookup_failed():
            self._cache_set(cache_key, "", ttl_seconds=self.NEGATIVE_TTL_SECONDS)
        return None

    def get_tvdb_id(self, tmdb_id: int) -> Optional[int]:
        """Resolve a TMDB series id to its TheTVDB id via /tv/{id}/external_ids.

        Sonarr is TheTVDB-native — adding by exact tvdb id avoids Skyhook's
        tmdb: term lookup, which can mis-resolve the number as a TVDB id and
        return a completely different series (e.g. TMDB 295780 "Life, Larry..."
        colliding with TVDB 295780 "Code Black").
        """
        if not self.enabled or not tmdb_id or tmdb_id <= 0:
            return None

        cache_key = f"tmdb_to_tvdb:{tmdb_id}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            try:
                return int(cached) if cached else None
            except (ValueError, TypeError):
                return None

        # Never let a TMDB outage break the add flow — callers fall back to
        # the (validated) Sonarr tmdb: lookup when this returns None.
        try:
            data = self._request(f"tv/{tmdb_id}/external_ids")
        except Exception as e:
            logger.warning(f"TMDB external_ids lookup failed for tv:{tmdb_id}: {e}")
            return None

        tvdb_id = (data or {}).get("tvdb_id")
        if tvdb_id:
            self._cache_set(cache_key, str(tvdb_id))
        else:
            # New shows may not have their TVDB mapping on TMDB yet — cache the
            # miss briefly so it gets re-checked soon
            self._cache_set(cache_key, "", ttl_seconds=self.NEGATIVE_TTL_SECONDS)
        return tvdb_id

    # ── Trending / Discover ──────────────────────────────────────────────

    def get_trending(self, media_type: str = "movie", pages: int = 5) -> list:
        """Fetch trending movies or TV shows for the week (multiple pages). Cached for 2 hours."""
        if not self.enabled:
            return []

        cache_key = f"trending:{media_type}:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=7200)
        if cached is not None:
            return cached

        endpoint = f"trending/{'tv' if media_type == 'series' else 'movie'}/week"
        all_results = []
        seen_ids = set()
        for page in range(1, pages + 1):
            data = self._request(endpoint, {
                "page": page,
                "language": "en-US",
                "with_original_language": "en",
            })
            items = self._parse_results(data, media_type)
            for m in items:
                if m["tmdb_id"] not in seen_ids:
                    seen_ids.add(m["tmdb_id"])
                    all_results.append(m)
            if not items:
                break
        if all_results:
            self._cache_set(cache_key, all_results)
            logger.info(f"TMDB trending {media_type} {pages} pages: {len(all_results)} items")
        return all_results

    def _parse_results(self, data: dict, media_type: str) -> list:
        """Parse TMDB results into our standard item format."""
        if not data or not data.get("results"):
            return []
        is_tv = media_type == "series"
        result = []
        for item in data["results"]:
            result.append({
                "tmdb_id": item["id"],
                "title": item.get("name", "") if is_tv else item.get("title", ""),
                "year": (item.get("first_air_date" if is_tv else "release_date") or "")[:4],
                "overview": item.get("overview", ""),
                "rating": round(item.get("vote_average", 0), 1),
                "poster_path": item.get("poster_path"),
                "backdrop_path": item.get("backdrop_path"),
                "media_type": media_type,
                "popularity": item.get("popularity", 0),
            })
        return result

    def get_popular(self, media_type: str = "movie", pages: int = 5) -> list:
        """Fetch popular movies or TV shows (multiple pages). Cached for 6 hours."""
        if not self.enabled:
            return []

        cache_key = f"popular:{media_type}:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=21600)
        if cached is not None:
            return cached

        endpoint = f"{'tv' if media_type == 'series' else 'movie'}/popular"
        all_results = []
        seen_ids = set()
        for page in range(1, pages + 1):
            data = self._request(endpoint, {
                "page": page,
                "language": "en-US",
                "with_original_language": "en",
            })
            items = self._parse_results(data, media_type)
            for m in items:
                if m["tmdb_id"] not in seen_ids:
                    seen_ids.add(m["tmdb_id"])
                    all_results.append(m)
            if not items:
                break
        if all_results:
            self._cache_set(cache_key, all_results)
            logger.info(f"TMDB popular {media_type} {pages} pages: {len(all_results)} items")
        return all_results

    def get_now_playing(self, pages: int = 5) -> list:
        """Fetch movies currently in theaters (multiple pages). Cached for 6 hours."""
        if not self.enabled:
            return []

        cache_key = f"now_playing:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=21600)
        if cached is not None:
            return cached

        cutoff_year = datetime.now().year - 1
        all_results = []
        seen_ids = set()
        for page in range(1, pages + 1):
            data = self._request("movie/now_playing", {
                "page": page,
                "language": "en-US",
                "region": "US",
                "with_original_language": "en",
            })
            items = self._parse_results(data, "movie")
            for m in items:
                year_str = m.get("year", "")
                year_int = int(year_str) if year_str else 0
                if year_int >= cutoff_year and m["tmdb_id"] not in seen_ids:
                    seen_ids.add(m["tmdb_id"])
                    all_results.append(m)
            if not items:
                break
        if all_results:
            self._cache_set(cache_key, all_results)
            logger.info(f"TMDB now_playing {pages} pages: {len(all_results)} items")
        return all_results

    def get_upcoming(self, pages: int = 5) -> list:
        """Fetch upcoming movies not yet released (multiple pages). Cached for 6 hours.
        Filters out movies with release dates more than 14 days in the past."""
        if not self.enabled:
            return []

        cache_key = f"upcoming_v4:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=21600)
        if cached is not None:
            return cached

        cutoff_date = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
        all_results = []
        seen_ids = set()
        for page in range(1, pages + 1):
            data = self._request("movie/upcoming", {
                "page": page,
                "language": "en-US",
                "region": "US",
                "with_original_language": "en",
            })
            items = self._parse_results(data, "movie")
            if data and data.get("results"):
                date_lookup = {
                    item["id"]: (item.get("release_date") or "")
                    for item in data["results"]
                }
                for m in items:
                    rd = date_lookup.get(m["tmdb_id"], "")
                    if m["tmdb_id"] not in seen_ids and (rd >= cutoff_date or not rd):
                        seen_ids.add(m["tmdb_id"])
                        all_results.append(m)
            if not items:
                break
        if all_results:
            self._cache_set(cache_key, all_results)
            logger.info(f"TMDB upcoming {pages} pages: {len(all_results)} items")
        return all_results

    def get_genres(self, media_type: str) -> list:
        """TMDB genre list for movies or TV: [{id, name}]. Cached 30 days."""
        if not self.enabled:
            return []
        is_tv = media_type == "series"
        cache_key = f"genres:{'tv' if is_tv else 'movie'}"
        cached = self._cache_get(cache_key, ttl_seconds=30 * 86400)
        if cached is not None:
            return cached
        data = self._request(f"genre/{'tv' if is_tv else 'movie'}/list", {"language": "en-US"})
        genres = [{"id": g["id"], "name": g["name"]} for g in (data or {}).get("genres", [])]
        if genres:
            self._cache_set(cache_key, genres)
        return genres

    def get_by_genre(self, media_type: str, genre_id: int, mode: str = "top_rated",
                     pages: int = 3) -> list:
        """Titles in a genre. Cached 12h.

        mode='top_rated' — the all-time best in the genre (high vote average with
        enough votes to be a real title, not a brigaded obscurity).
        mode='new' — the most recently released/aired in the genre.
        """
        if not self.enabled:
            return []
        is_tv = media_type == "series"
        cache_key = f"genre_items:{media_type}:{genre_id}:{mode}:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=12 * 3600)
        if cached is not None:
            return cached
        endpoint = "discover/tv" if is_tv else "discover/movie"
        date_field = "first_air_date" if is_tv else "primary_release_date"
        base = {"language": "en-US", "with_original_language": "en", "with_genres": str(genre_id)}
        if mode == "new":
            from datetime import timedelta
            today = datetime.now().date()
            base.update({
                "sort_by": f"{date_field}.desc",
                f"{date_field}.lte": today.isoformat(),
                f"{date_field}.gte": (today - timedelta(days=18 * 30)).isoformat(),
                "vote_count.gte": 5,
            })
        else:  # top_rated (all time)
            base.update({
                "sort_by": "vote_average.desc",
                "vote_count.gte": 300 if is_tv else 1000,
            })
        all_results = []
        seen = set()
        self._tl.failed = False
        for page in range(1, pages + 1):
            params = dict(base, page=page)
            data = self._request(endpoint, params)
            for m in self._parse_results(data, media_type):
                if not m.get("poster_path") or m["tmdb_id"] in seen:
                    continue
                seen.add(m["tmdb_id"])
                all_results.append(m)
            if not data or not data.get("results"):
                break
        # A rate limit or server error is not an empty genre: keep it out of
        # the 12 h cache so the next visit asks again.
        if not self._lookup_failed():
            self._cache_set(cache_key, all_results)
        return all_results

    def get_new_on_provider(self, media_type: str, provider_id: int, region: str = "CA",
                            months: int = 18, pages: int = 3) -> list:
        """Recently released titles available on a streaming provider in a region.

        Uses TMDB Discover with the JustWatch-sourced watch-provider data:
        flatrate (subscription) titles on `provider_id` in `region`, released in
        the last `months`, newest first. TMDB has no true "date added to the
        service" field, so this is the reliable proxy for "new on <service>".
        Cached 12h. Returns the standard item shape (with a `provider_id`).
        """
        if not self.enabled:
            return []
        is_tv = media_type == "series"
        cache_key = f"provider_new:{media_type}:{provider_id}:{region}:{months}:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=12 * 3600)
        if cached is not None:
            return cached

        from datetime import timedelta
        today = datetime.now().date()
        floor = (today - timedelta(days=months * 30)).isoformat()
        date_field = "first_air_date" if is_tv else "primary_release_date"
        endpoint = "discover/tv" if is_tv else "discover/movie"

        all_results = []
        seen = set()
        self._tl.failed = False
        for page in range(1, pages + 1):
            params = {
                "page": page,
                "language": "en-US",
                "watch_region": region,
                "with_watch_providers": str(provider_id),
                "with_watch_monetization_types": "flatrate",
                "sort_by": f"{date_field}.desc",
                f"{date_field}.gte": floor,
                f"{date_field}.lte": today.isoformat(),
                "vote_count.gte": 3,
            }
            data = self._request(endpoint, params)
            items = self._parse_results(data, media_type)
            for m in items:
                # Skip posterless junk; keep the row clean.
                if not m.get("poster_path"):
                    continue
                if m["tmdb_id"] in seen:
                    continue
                seen.add(m["tmdb_id"])
                m["provider_id"] = provider_id
                all_results.append(m)
            if not items:
                break
        if not self._lookup_failed():  # a failed page is not the end of the row
            self._cache_set(cache_key, all_results)
        logger.info(f"TMDB new-on-provider {provider_id} {media_type} ({region}): {len(all_results)} items")
        return all_results

    def get_on_the_air(self, pages: int = 5) -> list:
        """Fetch TV shows currently on the air (multiple pages). Cached for 6 hours."""
        if not self.enabled:
            return []

        cache_key = f"on_the_air:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=21600)
        if cached is not None:
            return cached

        all_results = []
        seen_ids = set()
        for page in range(1, pages + 1):
            data = self._request("tv/on_the_air", {
                "page": page,
                "language": "en-US",
                "with_original_language": "en",
            })
            items = self._parse_results(data, "series")
            for m in items:
                if m["tmdb_id"] not in seen_ids:
                    seen_ids.add(m["tmdb_id"])
                    all_results.append(m)
            if not items:
                break
        if all_results:
            self._cache_set(cache_key, all_results)
            logger.info(f"TMDB on_the_air {pages} pages: {len(all_results)} items")
        return all_results

    def get_top_rated(self, media_type: str = "series", pages: int = 5) -> list:
        """Fetch top rated TV shows (multiple pages). Cached for 6 hours."""
        if not self.enabled:
            return []

        cache_key = f"top_rated:{media_type}:{pages}"
        cached = self._cache_get(cache_key, ttl_seconds=21600)
        if cached is not None:
            return cached

        endpoint = f"{'tv' if media_type == 'series' else 'movie'}/top_rated"
        all_results = []
        seen_ids = set()
        for page in range(1, pages + 1):
            data = self._request(endpoint, {
                "page": page,
                "language": "en-US",
                "with_original_language": "en",
            })
            items = self._parse_results(data, media_type)
            for m in items:
                if m["tmdb_id"] not in seen_ids:
                    seen_ids.add(m["tmdb_id"])
                    all_results.append(m)
            if not items:
                break
        if all_results:
            self._cache_set(cache_key, all_results)
            logger.info(f"TMDB top_rated {media_type} {pages} pages: {len(all_results)} items")
        return all_results

    def search_multi_results(self, query: str, media_type: str = "all") -> list:
        """Search TMDB and return multiple results in standard item format.
        media_type: 'all', 'movie', or 'series'.
        Results sorted by popularity descending so movies and series are interleaved."""
        if not self.enabled or not query or not query.strip():
            return []

        results = []
        if media_type in ("all", "movie"):
            data = self._request("search/movie", {"query": query, "language": "en-US"})
            results.extend(self._parse_results(data, "movie"))
        if media_type in ("all", "series"):
            data = self._request("search/tv", {"query": query, "language": "en-US"})
            results.extend(self._parse_results(data, "series"))

        # Sort by popularity descending so most relevant results appear first
        results.sort(key=lambda x: x.get("popularity", 0), reverse=True)
        return results

    def poster_url(self, path: str, size: str = "w500") -> Optional[str]:
        if not path:
            return None
        return f"{TMDB_IMAGE_BASE}/{size}{path}"


def for_scan(tmdb: "TMDBService", lookup, *args):
    """A lookup made during a library scan (Sonarr, Radarr), None when TMDB
    can't be reached. The scan needs TMDB for details only: ended by one
    failed lookup, a webhook's scan lost the download it was for (no date,
    tags, playlists or notification), whichever title the lookup was about.
    What is missing is looked up by the next scan. Once unreachable, this scan
    reads the cache only: a first one has a lookup for every title, each with
    its own timeout."""
    try:
        return lookup(*args)
    except TMDBConnectionError as e:
        tmdb._tl.failed = True          # lookup_failed(): not "no such title" (#795)
        if not tmdb._offline:
            tmdb._offline = True
            logger.warning(f"This library scan goes on without TMDB: {str(e)[:150]}")
        return None
