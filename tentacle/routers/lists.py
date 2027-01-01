"""
Tentacle - Lists Router
Trakt, Letterboxd, IMDb RSS list subscriptions
"""

import json
import re
import logging
import threading
import requests
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel

from models.database import get_db, SessionLocal, ListSubscription, ListItem, Movie, Series, TentacleUser, DownloadRequest, get_setting, log_activity
from routers.auth import get_user_from_request
from services.cleaner import clean_list_title
from services.ssrf import is_safe_url
from services.nfo import update_nfo_tags
from services.tmdb import TMDBService
from services import approvals, media_requests
from services.media_requests import RequestRefused
from pathlib import Path

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/lists", tags=["lists"])


def _via(request: Optional[Request]) -> str:
    """Who is asking, for the request log. The plugin authenticates with ?api_key=."""
    if request is None:
        return "the API"
    if request.query_params.get("api_key") or request.query_params.get("userId"):
        return "the Jellyfin plugin (web or Android TV)"
    return "Tentacle's dashboard"


def _refused(e: RequestRefused, user) -> HTTPException:
    return HTTPException(e.status, e.for_user(user))


def _profiles_with_default(db: Session, service: str, url: str, key: str) -> list:
    """The *arr's profiles, the configured default marked so pickers can offer it as "Default"."""
    r = requests.get(f"{url.rstrip('/')}/api/v3/qualityprofile",
                     headers={"X-Api-Key": key}, timeout=10)
    r.raise_for_status()
    default = media_requests.default_quality_profile(db, service)
    return [{"id": p["id"], "name": p["name"], "is_default": p["id"] == default} for p in r.json()]


@router.get("/radarr-profiles")
def radarr_profiles(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Get Radarr quality profiles (accessible to all users for Add to Radarr modal)."""
    radarr_url = get_setting(db, "radarr_url")
    radarr_key = get_setting(db, "radarr_api_key")
    if not radarr_url or not radarr_key:
        raise HTTPException(400, "Radarr not configured")
    try:
        return _profiles_with_default(db, "radarr", radarr_url, radarr_key)
    except Exception as e:
        logger.warning(f"Radarr quality profiles: {e}")
        raise HTTPException(502, f"Failed to fetch Radarr profiles ({type(e).__name__})")


@router.get("/sonarr-profiles")
def sonarr_profiles(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Get Sonarr quality profiles (accessible to all users for Add to Sonarr modal)."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        raise HTTPException(400, "Sonarr not configured")
    try:
        return _profiles_with_default(db, "sonarr", sonarr_url, sonarr_key)
    except Exception as e:
        logger.warning(f"Sonarr quality profiles: {e}")
        raise HTTPException(502, f"Failed to fetch Sonarr profiles ({type(e).__name__})")


@router.get("/radarr-folders")
def radarr_folders(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Get Radarr root folders (accessible to all users for Add to Radarr modal)."""
    radarr_url = get_setting(db, "radarr_url")
    radarr_key = get_setting(db, "radarr_api_key")
    if not radarr_url or not radarr_key:
        raise HTTPException(400, "Radarr not configured")
    try:
        r = requests.get(f"{radarr_url.rstrip('/')}/api/v3/rootfolder",
                         headers={"X-Api-Key": radarr_key}, timeout=10)
        r.raise_for_status()
        return [{"path": f["path"], "freeSpace": f["freeSpace"]} for f in r.json()]
    except Exception as e:
        logger.warning(f"Radarr root folders: {e}")
        raise HTTPException(502, f"Failed to fetch Radarr folders ({type(e).__name__})")


@router.get("/sonarr-folders")
def sonarr_folders(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Get Sonarr root folders (accessible to all users for Add to Sonarr modal)."""
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")
    if not sonarr_url or not sonarr_key:
        raise HTTPException(400, "Sonarr not configured")
    try:
        r = requests.get(f"{sonarr_url.rstrip('/')}/api/v3/rootfolder",
                         headers={"X-Api-Key": sonarr_key}, timeout=10)
        r.raise_for_status()
        return [{"path": f["path"], "freeSpace": f["freeSpace"]} for f in r.json()]
    except Exception as e:
        logger.warning(f"Sonarr root folders: {e}")
        raise HTTPException(502, f"Failed to fetch Sonarr folders ({type(e).__name__})")


class ListCreate(BaseModel):
    name: str
    type: str
    url: str
    tag: str
    auto_add_radarr: bool = False
    active: bool = True


class AddMissingBody(BaseModel):
    tmdb_ids: Optional[list[int]] = None
    tvdb_ids: Optional[list[int]] = None  # For TheTVDB-only content (no TMDB entry)
    # An explicit profile the user picked for this one request. Anything else
    # uses the default from settings (services.media_requests).
    quality_profile_override: Optional[int] = None
    # Ignored (logged): older clients always filled it in with the *arr's first
    # profile, usually "Any", whether or not the user chose it.
    quality_profile_id: Optional[int] = None
    monitor: Optional[str] = None
    season_folder: Optional[bool] = None
    selected_episodes: Optional[list] = None  # [{season, episode}] for custom episode picker
    monitor_new: Optional[bool] = None  # Auto-monitor future episodes in Sonarr
    # "Add to my favourites too" (#956): the person's own favourite in
    # Jellyfin, set when the title is there (services/pending_favourites.py)
    favourite: Optional[bool] = None
    # "Get a better copy" (#906, services/better_copy.py): one film that plays
    # from a provider stream; the download then replaces the stream and stays.
    better_copy: Optional[bool] = None


# Hosts each list type is allowed to point at. A subscription URL is supplied by
# any logged-in (non-admin) user and is re-fetched by the nightly scheduler, so
# it is attacker-controlled input to a server-side fetch. Pinning the host stops
# both the SSRF (internal hosts/ports) and the credential leak (the Trakt branch
# sends the real trakt-api-key to whatever host the URL names).
LIST_ALLOWED_HOSTS = {
    "letterboxd": {"letterboxd.com"},
    "trakt": {"trakt.tv", "api.trakt.tv"},
}


def _as_fetch(items) -> "ListFetch":
    return items if isinstance(items, ListFetch) else ListFetch(items or [])


def list_url_is_allowed(list_type: str, url: str) -> bool:
    """True if `url` is a public http(s) URL on a host this list type may use."""
    allowed = LIST_ALLOWED_HOSTS.get(list_type)
    if allowed is None:
        return True  # types that never fetch the user URL (imdb_* use fixed hosts)
    return is_safe_url(url, allowed_hosts=allowed)


def fetch_list_tmdb_ids(lst: ListSubscription, bearer_token: str = "", trakt_client_id: str = "") -> "ListFetch":
    """Fetch TMDB IDs from a list URL"""
    if not list_url_is_allowed(lst.type, lst.url or ""):
        logger.error(
            f"Refusing to fetch list {lst.id} ({lst.type}): URL is not a public "
            f"{'/'.join(sorted(LIST_ALLOWED_HOSTS.get(lst.type, set())))} address"
        )
        return ListFetch([], complete=False, note="Not refreshed: the list's address is not allowed.")
    if lst.type == "imdb_rss":
        return _as_fetch(fetch_imdb_rss(lst.url, bearer_token=bearer_token))
    elif lst.type == "letterboxd":
        return _as_fetch(fetch_letterboxd_rss(lst.url))
    elif lst.type == "trakt":
        return _as_fetch(fetch_trakt_list(lst.url, client_id=trakt_client_id))
    return ListFetch([], complete=False)


class ListFetch(list):
    """Fetched list items, plus how much of the list they actually are.

    A plain list cannot say "this is only part of it", and every refresh
    replaces the stored items with what it is given and strips the list's tag
    from anything missing. So a source that could only return part of a list
    (IMDb's GraphQL refusing page 2, or the movies-only Servarr fallback)
    silently deleted the rest (#145). Callers that do not care still get an
    ordinary list.

    complete:      False when the fetch stopped part-way, so anything not in
                   it may still be on the list.
    missing_types: media types the source cannot return at all; Servarr only
                   knows movies, so {"series"}.
    note:          what to tell the user when either applies.
    """

    def __init__(self, items=(), source="", complete=True, missing_types=(), note=""):
        super().__init__(items)
        self.source = source
        self.complete = complete
        self.missing_types = set(missing_types)
        self.note = note

    @property
    def partial(self) -> bool:
        return not self.complete or bool(self.missing_types)


_IMDB_GQL_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
# Since about 10 Dec 2026 graphql.imdb.com answers 403 to any request that does
# not name the client; IMDb's own web pages send this header (#1045).
_IMDB_GQL_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": _IMDB_GQL_UA,
    "x-imdb-client-name": "imdb-web-next",
}


def _imdb_gql(query: str, variables: Optional[dict] = None, timeout: float = 20) -> dict:
    body = {"query": query}
    if variables:
        body["variables"] = variables
    r = requests.post("https://graphql.imdb.com/", json=body,
                      headers=_IMDB_GQL_HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json() or {}


# GraphQL error codes that are IMDb's final word on a list: falling back to
# Radarr's movies-only copy would not make it readable.
_IMDB_REFUSALS = {
    "FORBIDDEN": "IMDb says this list is private; make it public on IMDb to refresh it",
    "RESOURCE_NOT_FOUND": "IMDb could not find this list (deleted, or the address is wrong)",
}


def _imdb_gql_error_code(data: dict, key: str) -> str:
    """The error code IMDb gave for this list's own field (`key`), if any.

    Only an error whose path starts at the list counts: a refusal of the
    whole request is not a private list."""
    for err in (data or {}).get("errors") or []:
        path = (err or {}).get("path") or []
        code = ((err or {}).get("extensions") or {}).get("code")
        if code and path and path[0] == key:
            return code
    return ""

# Map IMDb chart URL slugs → GraphQL ChartTitleType enum values
_IMDB_CHART_MAP = {
    "top": "TOP_RATED_MOVIES",
    "moviemeter": "MOST_POPULAR_MOVIES",
    "toptv": "TOP_RATED_TV_SHOWS",
    "tvmeter": "MOST_POPULAR_TV_SHOWS",
    "bottom": "LOWEST_RATED_MOVIES",
    "top-english-movies": "TOP_RATED_ENGLISH_MOVIES",
}


def _parse_imdb_url(url: str) -> dict:
    """Parse an IMDb URL and return its type and identifier.
    Returns: {"type": "list"|"chart"|"user", "id": str, "chart_type": str|None}
    """
    # /list/ls055592025/
    m = re.search(r'/list/(ls\d+)', url)
    if m:
        return {"type": "list", "id": m.group(1)}
    # /chart/moviemeter/, /chart/top/, /chart/toptv/
    m = re.search(r'/chart/([\w-]+)', url)
    if m:
        slug = m.group(1)
        chart_type = _IMDB_CHART_MAP.get(slug)
        return {"type": "chart", "id": slug, "chart_type": chart_type}
    # /user/ur62440355/watchlist or /user/ur62440355/ratings, and IMDb's
    # newer profile addresses /user/p.<profile id>/watchlist
    m = re.search(r'/user/(ur\d+|p\.[a-z0-9]+)(?:/([\w-]+))?', url)
    if m:
        # /user/ur…/ and /user/ur…/watchlist are the watchlist; anything
        # else (ratings) only Radarr's movies-only service ever read.
        page = (m.group(2) or "watchlist").lower()
        return {"type": "user", "id": m.group(1), "page": page}
    return {"type": "unknown", "id": ""}


def _fetch_imdb_graphql_chart(chart_type: str) -> list:
    """Fetch an IMDb chart via GraphQL. Works for all chart types."""
    tv_types = {"tvSeries", "tvMiniSeries", "tvMovie", "tvSpecial"}
    query = (
        '{ chartTitles(chart: {chartType: %s}, first: 250) { '
        'edges { node { id titleText { text } titleType { id } releaseYear { year } } } '
        'total } }' % chart_type
    )
    try:
        data = _imdb_gql(query)
        edges = ((data.get("data") or {}).get("chartTitles") or {}).get("edges") or []
        result = []
        for edge in edges:
            node = (edge or {}).get("node") or {}
            imdb_id = node.get("id", "")
            if not imdb_id:
                continue
            title_type = (node.get("titleType") or {}).get("id", "movie")
            media_type = "series" if title_type in tv_types else "movie"
            year = node.get("releaseYear") or {}
            result.append({
                "imdb_id": imdb_id,
                "title": (node.get("titleText") or {}).get("text", ""),
                "year": str(year.get("year", "")) if year else "",
                "media_type": media_type,
            })
        logger.info(f"IMDb GraphQL chart {chart_type}: {len(result)} items")
        return ListFetch(result)
    except Exception as e:
        logger.error(f"IMDb GraphQL chart {chart_type} failed: {e}")
        return ListFetch([], complete=False, note=f"IMDb did not answer ({_short(e)}).")


def _short(e: Exception) -> str:
    text = str(e) or type(e).__name__
    return text if len(text) <= 80 else text[:77] + "..."


def _fetch_imdb_graphql_list(list_id: str) -> "ListFetch":
    """An IMDb user list (ls…) via GraphQL."""
    return _fetch_imdb_graphql_items(f'list(id: "{list_id}")', "list", list_id)


def _fetch_imdb_graphql_watchlist(user_id: str) -> "ListFetch":
    """A user's IMDb watchlist (ur…) via GraphQL: films and shows, like a list.

    It used to be read only through Radarr's list service, which knows only
    films and has answered 503 since December (#1045)."""
    return _fetch_imdb_graphql_items(
        f'predefinedList(classType: WATCH_LIST, userId: "{user_id}")',
        "predefinedList", user_id)


def _imdb_user_id_of_profile(profile_id: str) -> tuple:
    """(ur… id, "") for a p.… profile id, or ("", what to tell the user).

    `profile_id` is p.[a-z0-9]+ only (the URL parser), so it is safe in the
    query text."""
    try:
        data = _imdb_gql('{ userProfile(input: {profileId: "%s"}) { userId } }' % profile_id)
    except Exception as e:
        logger.warning(f"IMDb profile {profile_id} failed: {e}")
        return "", f"Not refreshed: IMDb did not answer ({_imdb_error_text(e)})."
    user_id = ((data.get("data") or {}).get("userProfile") or {}).get("userId") or ""
    if re.fullmatch(r"ur\d+", user_id):
        return user_id, ""
    return "", ("Not refreshed: IMDb could not find this profile "
                "(deleted, or the address is wrong).")


def _fetch_imdb_graphql_items(root: str, key: str, label: str) -> "ListFetch":
    """Read every page of an IMDb list-shaped GraphQL field.

    A page that fails is not the end of the list: the result is marked
    incomplete, so what came before it is not stored as the whole list.
    `root` is built from ids the URL parser matched as ls\\d+ / ur\\d+ only."""
    tv_types = {"tvSeries", "tvMiniSeries", "tvMovie", "tvSpecial"}
    result = []
    after = ""
    read = 0        # entries, also those that are no title
    error = ""
    refusal = ""

    while True:
        # The cursor goes in as a variable, never into the query text.
        query = (
            'query ($after: ID) { %s { items(first: 250, after: $after) { '
            'total edges { node { item { ... on Title { '
            'id titleText { text } titleType { id } releaseYear { year } '
            '} } } cursor } pageInfo { hasNextPage endCursor } } } }'
            % root
        )

        try:
            data = _imdb_gql(query, {"after": after} if after else None)
            items_data = ((data.get("data") or {}).get(key) or {}).get("items") or {}
            edges = items_data.get("edges") or []
            if not edges:
                code = _imdb_gql_error_code(data, key)
                if code in _IMDB_REFUSALS:
                    refusal = _IMDB_REFUSALS[code]
                elif code:
                    error = f"IMDb error {code}"
                elif after and read < (items_data.get("total") or read + 1):
                    # The page before said there is more: not the list's end.
                    error = "an empty page"
                break
            read += len(edges)

            for edge in edges:
                item = (edge.get("node") or {}).get("item") or {}
                imdb_id = item.get("id", "")
                if not imdb_id:
                    continue
                title_type = (item.get("titleType") or {}).get("id", "movie")
                media_type = "series" if title_type in tv_types else "movie"
                year = item.get("releaseYear") or {}
                result.append({
                    "imdb_id": imdb_id,
                    "title": (item.get("titleText") or {}).get("text", ""),
                    "year": str(year.get("year", "")) if year else "",
                    "media_type": media_type,
                })

            page_info = items_data.get("pageInfo") or {}
            if page_info.get("hasNextPage") and page_info.get("endCursor"):
                after = page_info["endCursor"]
            else:
                break
        except Exception as e:
            logger.warning(f"IMDb GraphQL {key} {label} failed: {e}")
            error = _imdb_error_text(e)
            break

    movies = sum(1 for i in result if i["media_type"] == "movie")
    series = sum(1 for i in result if i["media_type"] == "series")
    logger.info(f"IMDb GraphQL {key}: {len(result)} items ({movies} movies, {series} series)")
    if (error or refusal) and result:
        # A later page failed. What came back is the start of the list, not
        # all of it — never let it stand in for the whole list.
        return ListFetch(result, source="imdb", complete=False, note=(
            f"Only the first {len(result)} items could be read: IMDb stopped "
            f"answering ({error or refusal}). The rest of the list was kept as it was."))
    if refusal:
        fetched = ListFetch([], source="imdb", complete=False, note=f"Not refreshed: {refusal}.")
        fetched.refused = True
        return fetched
    fetched = ListFetch(result, source="imdb")
    fetched.error = error
    return fetched


def _imdb_error_text(e: Exception) -> str:
    """A short reason for the list card: "HTTP 403" rather than a traceback."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status:
        return f"HTTP {status}"
    return type(e).__name__


def _servarr_fallback(servarr_id: str, reason: str) -> list:
    """The Servarr fallback, marked as the movies-only view it is."""
    items = _fetch_imdb_servarr(servarr_id)
    if not items:
        why = getattr(items, "note", "")
        fallback = (f"did not answer either ({why})" if why else "returned no titles")
        return ListFetch([], complete=False, note=(
            f"Not refreshed: {reason}, and Radarr's list service, the fallback, {fallback}."))
    return ListFetch(items, source="servarr", missing_types={"series"}, note=(
        f"TV shows unavailable: {reason}, so only movies were read. "
        f"TV shows already on this list were kept."))

def _fetch_imdb_servarr(list_id: str) -> "ListFetch":
    """Last-resort fallback: fetch via Servarr API (movie-only, limited chart support).

    It can only ever see movies: _servarr_fallback marks its answer so, and a
    refresh keeps the list's stored TV shows instead of deleting them (#145)."""
    if not list_id:
        return ListFetch([], complete=False)
    try:
        api_url = f"https://radarrapi.servarr.com/v1/list/imdb/{list_id}"
        r = requests.get(api_url, timeout=20)
        r.raise_for_status()
        data = r.json()
        result = []
        for item in data:
            # Said here, not left to TMDB: an untyped title whose film isn't in
            # the library tagged the show with the same TMDB number.
            entry = {"media_type": "movie"}
            if item.get("ImdbId"):
                entry["imdb_id"] = item["ImdbId"]
            if item.get("TmdbId"):
                entry["tmdb_id"] = item["TmdbId"]
            if item.get("Title"):
                entry["title"] = item["Title"]
            if item.get("Year"):
                entry["year"] = str(item["Year"])
            if entry.get("imdb_id") or entry.get("tmdb_id"):
                result.append(entry)
        logger.info(f"IMDb Servarr fallback: {len(result)} items (movies only)")
        return result
    except Exception as e:
        logger.error(f"Servarr API failed for {list_id}: {e}")
        return ListFetch([], complete=False, note=_imdb_error_text(e))


def fetch_imdb_rss(url: str, bearer_token: str = "") -> list:
    """Fetch any IMDb URL — charts, lists, user pages. All via GraphQL, Servarr as fallback."""
    parsed = _parse_imdb_url(url)

    if parsed["type"] == "chart":
        if parsed.get("chart_type"):
            # Known chart → use GraphQL chartTitles query
            items = _fetch_imdb_graphql_chart(parsed["chart_type"])
            if items:
                return items
        # Unknown chart or GraphQL failed → try Servarr
        servarr_id = "top250" if parsed["id"] == "top" else parsed["id"]
        return _servarr_fallback(servarr_id, "IMDb did not answer the chart request")

    if parsed["type"] == "list":
        # User list → GraphQL list query, Servarr fallback. A partial GraphQL
        # read is still better than the movies-only fallback.
        items = _fetch_imdb_graphql_list(parsed["id"])
        if items or getattr(items, "refused", False):
            return items
        error = getattr(items, "error", "")
        return _servarr_fallback(parsed["id"], f"IMDb blocked the request ({error})" if error
                                 else "IMDb returned no items")

    if parsed["type"] == "user" and parsed.get("page") == "watchlist":
        user_id = parsed["id"]
        if user_id.startswith("p."):
            user_id, note = _imdb_user_id_of_profile(user_id)
            if not user_id:
                return ListFetch([], source="imdb", complete=False, note=note)
            parsed["id"] = user_id
        items = _fetch_imdb_graphql_watchlist(user_id)
        if items or getattr(items, "refused", False):
            return items
        error = getattr(items, "error", "")
        return _servarr_fallback(parsed["id"], f"IMDb blocked the request ({error})" if error
                                 else "IMDb returned no items")

    if parsed["type"] == "user":
        # Ratings and other user pages: nothing reads them. Radarr's service
        # takes only the ur… id and answers with the watchlist, which would
        # have been stored as the ratings.
        return ListFetch([], complete=False, note=(
            "Not refreshed: only IMDb lists, charts and watchlists can be read, "
            "not this user page."))

    logger.error(f"Unrecognized IMDb URL format: {url}")
    return ListFetch([], complete=False, note="Not an IMDb list, chart or user address.")


def _fetch_letterboxd_film(slug: str, session: requests.Session) -> dict:
    """Fetch TMDB ID from a single Letterboxd film page."""
    r = session.get(f"https://letterboxd.com/film/{slug}/", timeout=10)
    r.raise_for_status()
    tmdb_match = re.search(r'data-tmdb-id="(\d+)"', r.text)
    if not tmdb_match:
        # A bot challenge answered with 200 is a film the list still has, not
        # a page without a TMDB id: dropping it silently made the read look
        # complete, and the film was removed from the list (#164).
        if _looks_like_challenge(r.text):
            raise RuntimeError("Letterboxd served a challenge page instead of the film")
        return None
    tmdb_type = re.search(r'data-tmdb-type="(\w+)"', r.text)
    title_match = re.search(r'<meta property="og:title" content="([^"]+)"', r.text)
    year_match = re.search(r'<small><a href="/films/year/(\d{4})/', r.text)
    return {
        "tmdb_id": int(tmdb_match.group(1)),
        "title": title_match.group(1) if title_match else slug.replace("-", " ").title(),
        "year": year_match.group(1) if year_match else None,
        "media_type": "series" if tmdb_type and tmdb_type.group(1) == "tv" else "movie",
    }


def _looks_like_challenge(html: str) -> bool:
    text = (html or "")[:20000].lower()
    return "challenge-platform" in text or "just a moment" in text or "cf-chl" in text


def fetch_letterboxd_rss(url: str) -> "ListFetch":
    """Fetch Letterboxd list via HTML scraping (RSS blocked by Cloudflare)"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    _UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    session = requests.Session()
    session.headers.update({"User-Agent": _UA})

    if not is_safe_url(url, allowed_hosts=LIST_ALLOWED_HOSTS["letterboxd"]):
        logger.error("Refusing to fetch Letterboxd list: URL is not a public letterboxd.com address")
        return ListFetch([], complete=False, note="Not a Letterboxd address.")
    try:
        # Without its query or fragment: "/page/2/" after a "?" is part of the
        # query, so every page read was the first.
        base = urlparse(url)._replace(params="", query="", fragment="").geturl().rstrip("/")
        # Collect all film slugs across pages
        all_slugs = []
        page = 1
        cut_short = False
        while True:
            page_url = f"{base}/page/{page}/"
            r = session.get(page_url, timeout=15)
            if r.status_code == 404 and page > 1:
                break
            r.raise_for_status()

            slugs = re.findall(r'data-target-link="/film/([^/]+)/"', r.text)
            if not slugs:
                # Page N+1 was linked from page N, so an empty one is not the
                # end of the list but a page that did not render (a Cloudflare
                # challenge answers 200) — what came before is only part of it.
                cut_short = page > 1
                break
            all_slugs.extend(slugs)

            if f'/page/{page + 1}/' not in r.text:
                break
            page += 1

        logger.info(f"Letterboxd: found {len(all_slugs)} film slugs, fetching TMDB IDs...")

        # Fetch film pages in parallel
        items = []
        failed = 0
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = {pool.submit(_fetch_letterboxd_film, slug, session): slug for slug in all_slugs}
            for future in as_completed(futures):
                slug = futures[future]
                try:
                    result = future.result()
                    if result:
                        items.append(result)
                except Exception as e:
                    failed += 1
                    logger.debug(f"Letterboxd: failed to fetch film '{slug}': {e}")

        logger.info(f"Letterboxd: resolved {len(items)} films with TMDB IDs"
                    + (f", {failed} film page(s) failed" if failed else ""))
        if failed or cut_short:
            # A film page that failed (ten at a time, so a 429 is likely on a
            # long list) is a film still on the list, not one that left it.
            reasons = []
            if cut_short:
                reasons.append(f"page {page} of the list did not load")
            if failed:
                reasons.append(f"{failed} film page(s) did not load")
            return ListFetch(items, source="letterboxd", complete=False, note=(
                f"Letterboxd was only partly read ({'; '.join(reasons)}). "
                f"Films already on this list were kept."))
        return items
    except Exception as e:
        logger.error(f"Failed to fetch Letterboxd {url}: {e}")
        return ListFetch([], complete=False, note=f"Letterboxd did not answer ({_short(e)}).")


_trakt_unconfigured_logged = False


TRAKT_PAGE_SIZE = 250       # Trakt's own maximum


def fetch_trakt_list(url: str, client_id: str = "") -> list:
    """Fetch Trakt list via API"""
    if not client_id:
        # A setup gap, not a failure: said once per run of the process at
        # WARNING, not at ERROR on every refresh, and shown on the list card.
        global _trakt_unconfigured_logged
        if not _trakt_unconfigured_logged:
            logger.warning("Trakt client ID not configured — Trakt lists are not refreshed. "
                           "Add it in Settings → Connections")
            _trakt_unconfigured_logged = True
        return ListFetch([], source="trakt", note=(
            "Not refreshed: no Trakt client ID is configured (Settings → Connections). "
            "The previous items were kept."))
    try:
        # Convert URL to API endpoint: the pasted URL's path on api.trakt.tv,
        # whatever trakt.tv host it came from (www., app., api.), without its
        # query or fragment (#681).
        # e.g. https://app.trakt.tv/users/username/lists/listname?sort=rank,asc
        # → https://api.trakt.tv/users/username/lists/listname/items
        path = urlparse(url).path.rstrip('/')
        if path.endswith('/items'):
            path = path[:-len('/items')]
        api_url = f"https://api.trakt.tv{path}/items"
        # Checked again post-transform: the request below carries the real
        # trakt-api-key, so it must never be sent to a caller-chosen host.
        if not is_safe_url(api_url, allowed_hosts=LIST_ALLOWED_HOSTS["trakt"]):
            logger.error("Refusing to fetch Trakt list: URL is not a public trakt.tv address")
            return []
        result = []
        page = pages = 1
        while True:
            # Page by page: asked without page and limit, Trakt answers with the
            # first 100 items only (since April 2026), and that looks like the
            # whole list. It may give less than the limit asked for (250 is the
            # most), so its own page count says when the list is read.
            try:
                r = requests.get(api_url, timeout=15, params={"page": page, "limit": TRAKT_PAGE_SIZE}, headers={
                    "Content-Type": "application/json",
                    "trakt-api-version": "2",
                    "trakt-api-key": client_id,
                })
                r.raise_for_status()
                items = r.json()
                pages = int(r.headers.get("X-Pagination-Page-Count") or pages)
                if not items and 1 < page <= pages:
                    raise ValueError("an empty page")
            except Exception as e:
                if page == 1:
                    raise
                logger.warning(f"Trakt list {url}: page {page} failed: {e}")
                return ListFetch(result, source="trakt", complete=False, note=(
                    f"Only the first {len(result)} items could be read: Trakt stopped "
                    f"answering ({_short(e)}). The rest of the list was kept as it was."))
            for item in items:
                if item.get("movie"):
                    m = item["movie"]
                    ids = m.get("ids", {})
                    if ids.get("tmdb"):
                        result.append({"tmdb_id": ids["tmdb"], "title": m.get("title"), "media_type": "movie"})
                elif item.get("show"):
                    s = item["show"]
                    ids = s.get("ids", {})
                    if ids.get("tmdb"):
                        result.append({"tmdb_id": ids["tmdb"], "title": s.get("title"), "media_type": "series"})
            if not items or page >= pages:
                break
            page += 1
        logger.info(f"Trakt: found {len(result)} items")
        return ListFetch(result)
    except Exception as e:
        logger.error(f"Failed to fetch Trakt list {url}: {e}")
        return ListFetch([], complete=False, note=f"Trakt did not answer ({_short(e)}).")


def store_list_items(lst: ListSubscription, items: list, db: Session) -> dict:
    """Store fetched items in ListItem table (replace old entries).
    Returns stats: {stored, new, removed, skipped_no_tmdb, skipped_duplicate}.

    Items are keyed on (tmdb_id, media_type): TMDB numbers films and shows
    separately, so a film and a show with the same number are two items (#365).
    An item without a type is a film."""
    # Snapshot existing items before replacing
    old = {
        (row.tmdb_id, row.media_type or "movie"): row for row in
        db.query(ListItem.tmdb_id, ListItem.media_type, ListItem.poster_path, ListItem.year)
        .filter(ListItem.list_id == lst.id).all()
    }
    old_keys = set(old)
    db.query(ListItem).filter(ListItem.list_id == lst.id).delete()
    seen = set()
    stored = 0
    skipped_no_tmdb = 0
    skipped_duplicate = 0
    for item in items:
        tmdb_id = item.get("tmdb_id")
        imdb_id = item.get("imdb_id")
        if not tmdb_id:
            skipped_no_tmdb += 1
            title = item.get("title", "unknown")
            logger.debug(f"Skipping '{title}' — no TMDB match")
            continue
        media_type = item.get("media_type") or "movie"
        # Skip duplicates (same title with different IMDb entries)
        if (tmdb_id, media_type) in seen:
            skipped_duplicate += 1
            continue
        seen.add((tmdb_id, media_type))
        # Clean HTML entities + trailing " (YYYY)" from list-sourced titles
        clean_name, clean_year = clean_list_title(item.get("title"), item.get("year"))
        # Letterboxd and Trakt give no poster: it comes from TMDB, and when that
        # doesn't answer the one we had stays (Discover's "From My Lists" shows
        # only titles with a poster).
        was = old.get((tmdb_id, media_type))
        db.add(ListItem(
            list_id=lst.id,
            tmdb_id=tmdb_id,
            imdb_id=imdb_id,
            media_type=media_type,
            title=clean_name,
            year=clean_year or (was.year if was else None),
            poster_path=item.get("poster_path") or (was.poster_path if was else None),
        ))
        stored += 1
    db.flush()
    new_count = len(seen - old_keys)
    removed_count = len(old_keys - seen)
    if skipped_no_tmdb or skipped_duplicate:
        logger.info(f"List '{lst.name}': stored {stored}, skipped {skipped_no_tmdb} (no TMDB match), {skipped_duplicate} (duplicate)")
    return {"stored": stored, "new": new_count, "removed": removed_count, "skipped_no_tmdb": skipped_no_tmdb, "skipped_duplicate": skipped_duplicate}


def keep_unread_items(lst: ListSubscription, items: list, db: Session) -> list:
    """Add back the stored items a partial fetch could not have seen.

    Storing a fetch replaces the list and strips its tag from everything not in
    it, which is only right when the fetch read the whole list. After a page
    failure nothing not re-read can be judged gone, so every stored item stays;
    after a movies-only fallback, the stored TV shows do. Items are matched on
    (tmdb_id, media_type), the key store_list_items de-duplicates on.
    """
    missing = getattr(items, "missing_types", set())
    complete = getattr(items, "complete", True)
    if complete and not missing:
        return items
    merged = ListFetch(items, source=getattr(items, "source", ""),
                       complete=complete, missing_types=missing,
                       note=getattr(items, "note", ""))
    have = {(i.get("tmdb_id"), i.get("media_type") or "movie") for i in items if i.get("tmdb_id")}
    kept = 0
    for row in db.query(ListItem).filter(ListItem.list_id == lst.id).all():
        key = (row.tmdb_id, row.media_type or "movie")
        if not row.tmdb_id or key in have:
            continue
        if complete and key[1] not in missing:
            continue
        merged.append({
            "tmdb_id": row.tmdb_id, "imdb_id": row.imdb_id,
            "media_type": row.media_type, "title": row.title,
            "year": row.year, "poster_path": row.poster_path,
        })
        have.add(key)
        kept += 1
    if kept:
        logger.info(f"List '{lst.name}': kept {kept} stored item(s) the partial fetch could not see")
    return merged


def refresh_list(lst: ListSubscription, db: Session, bearer_token: str = "",
                 trakt_client_id: str = "", tmdb: Optional[TMDBService] = None):
    """Fetch, enrich, store and tag one list. The one path every refresh takes.

    Returns (items, store_stats), or (None, None) when the fetch came back
    empty — which is never stored, because an empty answer is far more often a
    failure than a list that was emptied. Either way lst.last_fetch_note says
    what the user needs to know about the last attempt.
    """
    items = fetch_list_tmdb_ids(lst, bearer_token=bearer_token, trakt_client_id=trakt_client_id)
    if not items:
        note = getattr(items, "note", "")
        if not note:
            note = "The last refresh returned nothing, so the previous items were kept."
        elif lst.last_fetched and "kept" not in note:
            note = f"{note} The titles from the last refresh were kept."
        lst.last_fetch_note = note
        return None, None
    if tmdb:
        enrich_items_with_tmdb(items, tmdb)
        failed = sum(1 for i in items if i.get("_lookup_failed"))
        if failed:
            # Those items cannot be matched this time, so nothing not
            # re-matched can be judged gone: keep the stored list as it was.
            note = getattr(items, "note", "")
            items = ListFetch(items, source=getattr(items, "source", ""), complete=False,
                              missing_types=getattr(items, "missing_types", ()),
                              note=" ".join(filter(None, [note, (
                                  f"TMDB did not answer for {failed} item(s); the rest of the "
                                  f"list was kept as it was.")])))
    items = keep_unread_items(lst, items, db)
    store_stats = store_list_items(lst, items, db)
    changed = {"Movie": set(), "Series": set()}
    store_stats["tagged"] = apply_list_tags_to_library(items, lst.tag, db, changed=changed)
    store_stats["changed"] = changed
    lst.last_fetched = datetime.utcnow()
    lst.last_item_count = store_stats["stored"]
    lst.last_fetch_note = getattr(items, "note", "") or None
    return items, store_stats


def apply_list_tags_to_library(items: list, tag: str, db: Session, changed: dict = None) -> int:
    """Match list items to library content and apply/remove tags via NFO update.

    Respects media_type from list items to avoid cross-type TMDB ID collisions
    (e.g. a TV series TMDB ID matching a movie with the same numeric ID).

    Also removes the tag from any library items that are no longer on the list,
    so stale tags get cleaned up on every list refresh.

    `changed` ({"Movie": set(), "Series": set()}), when given, gets the TMDB
    id of every row whose tags this changed: what the tag push must write.
    """
    from services.tagger import tentacle_owned_tags
    if changed is None:
        changed = {"Movie": set(), "Series": set()}
    owned = tentacle_owned_tags(db)   # an NFO's other tags stay (#165)
    # Build set of (tmdb_id, media_type) that should have this tag
    valid_ids = set()
    for item in items:
        tmdb_id = item.get("tmdb_id")
        media_type = item.get("media_type", "")
        if tmdb_id:
            valid_ids.add((tmdb_id, media_type))
    # Every other list with the same tag wants its titles tagged too. Tags are
    # library-wide while lists are per user, and the suggested tag is the list
    # name, so two users' "Watchlist" lists share one tag: judged on this list
    # alone, each refresh stripped the tag from everything on the other list,
    # and the other list's refresh stripped it back.
    others = db.query(ListItem.tmdb_id, ListItem.media_type).join(
        ListSubscription, ListItem.list_id == ListSubscription.id
    ).filter(ListSubscription.tag == tag, ListItem.tmdb_id.isnot(None)).all()
    for tmdb_id, media_type in others:
        valid_ids.add((tmdb_id, media_type or "movie"))

    tagged = 0
    cleaned = 0

    # An active tag rule with the same output tag gives titles this tag too (a
    # user may point a list and a rule at one playlist). A title the rule
    # matches is not stale just because it is not on the list: stripping it
    # here only for the nightly rule pass to add it back hours later meant
    # every such title left the tag, its NFO and its playlist each night.
    from services.tagger import rule_gives, rules_giving
    sharing_rules = rules_giving(tag, db)

    # --- Strip stale tags from items that no longer belong ---
    for movie in db.query(Movie).all():
        if not movie.tags or tag not in movie.tags:
            continue
        if (movie.tmdb_id, "movie") in valid_ids or (movie.tmdb_id, "") in valid_ids:
            continue
        if sharing_rules and rule_gives(sharing_rules, movie, "movie", tag):
            continue
        tags = [t for t in movie.tags if t != tag]
        movie.tags = tags
        if movie.nfo_path:
            update_nfo_tags(Path(movie.nfo_path), tags, owned)
        changed["Movie"].add(movie.tmdb_id)
        cleaned += 1

    for series in db.query(Series).all():
        if not series.tags or tag not in series.tags:
            continue
        if (series.tmdb_id, "series") in valid_ids or (series.tmdb_id, "") in valid_ids:
            continue
        if sharing_rules and rule_gives(sharing_rules, series, "series", tag):
            continue
        tags = [t for t in series.tags if t != tag]
        series.tags = tags
        if series.nfo_path:
            update_nfo_tags(Path(series.nfo_path), tags, owned)
        changed["Series"].add(series.tmdb_id)
        cleaned += 1

    if cleaned:
        logger.info(f"List tag '{tag}': removed stale tag from {cleaned} items")

    # --- Apply tag to matching items ---
    for item in items:
        tmdb_id = item.get("tmdb_id")
        media_type = item.get("media_type", "")

        if not tmdb_id:
            continue

        if media_type == "series":
            series = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
            if series:
                tags = list(series.tags or [])
                if tag not in tags:
                    tags.append(tag)
                    series.tags = tags
                    if series.nfo_path:
                        update_nfo_tags(Path(series.nfo_path), tags, owned)
                    changed["Series"].add(series.tmdb_id)
                    tagged += 1
        elif media_type == "movie":
            movie = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
            if movie:
                tags = list(movie.tags or [])
                if tag not in tags:
                    tags.append(tag)
                    movie.tags = tags
                    if movie.nfo_path:
                        update_nfo_tags(Path(movie.nfo_path), tags, owned)
                    changed["Movie"].add(movie.tmdb_id)
                    tagged += 1
        else:
            movie = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
            if movie:
                tags = list(movie.tags or [])
                if tag not in tags:
                    tags.append(tag)
                    movie.tags = tags
                    if movie.nfo_path:
                        update_nfo_tags(Path(movie.nfo_path), tags, owned)
                    changed["Movie"].add(movie.tmdb_id)
                    tagged += 1
                continue

            series = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
            if series:
                tags = list(series.tags or [])
                if tag not in tags:
                    tags.append(tag)
                    series.tags = tags
                    if series.nfo_path:
                        update_nfo_tags(Path(series.nfo_path), tags, owned)
                    changed["Series"].add(series.tmdb_id)
                    tagged += 1

    db.commit()
    return tagged


def _users_on_tags(db: Session, tags: set, owner_id: int) -> set:
    """The owner plus every other user whose list or tag rule gives one of
    these tags (shared tags from before the conflict check, #162): their
    playlists match the same titles."""
    from models.database import TagRule
    users = {owner_id}
    if tags:
        users |= {u for (u,) in db.query(ListSubscription.user_id).filter(
            ListSubscription.tag.in_(tags)) if u is not None}
        users |= {u for (u,) in db.query(TagRule.user_id).filter(
            TagRule.output_tag.in_(tags)) if u is not None}
    return users


def _follow_list_change(db: Session, user_ids: set, changed: Optional[dict], removed: bool = False) -> None:
    """Carry a list change to Jellyfin and its users' playlists (#679).

    The rows and NFOs are already right, but Jellyfin keeps tags set through
    its API: the changed titles' tags are pushed first, then each user's
    playlists are refreshed (for a deleted list synced, so its playlist goes)
    and their home config written. Runs in the background, started after the
    endpoint's last commit; a Jellyfin that fails leaves it to the nightly."""
    jf_url = get_setting(db, "jellyfin_url")
    jf_key = get_setting(db, "jellyfin_api_key")
    if not jf_url or not jf_key:
        return
    jf_user_id = get_setting(db, "jellyfin_user_id", "")
    changed = {k: set(v) for k, v in (changed or {}).items() if v}
    user_ids = sorted(user_ids)

    def _run():
        from services.jellyfin import JellyfinService, sync_owned_tags
        import services.smartlists as sl
        bg = SessionLocal()
        try:
            if changed:
                # Before the playlists, so they match the new tags.
                jf = JellyfinService(jf_url, jf_key, jf_user_id)
                counts = sync_owned_tags(bg, jf, "Lists", only=changed)
                logger.info(f"[Lists] Pushed the tags of {sum(len(v) for v in changed.values())} title(s) "
                            f"to Jellyfin: {counts['written']} written, {counts['unchanged']} unchanged, "
                            f"{counts['not_found']} not in Jellyfin, {counts['errors']} failed")
            for uid in user_ids:
                gone = frozenset()
                if removed:
                    before = {p["playlist_id"] for p in sl._get_smartlists_with_playlist_ids(bg, user_id=uid)}
                    sl.sync_smartlists(bg, user_id=uid)
                    after = {p["playlist_id"] for p in sl._get_smartlists_with_playlist_ids(bg, user_id=uid)}
                    gone = frozenset(before - after)
                sl.refresh_smartlist_playlists(bg, user_id=uid)
                sl.write_home_config(bg, user_id=uid, dropped_ids=gone)
            sl.bump_playlist_version()
            sl._notify_jellyfin_plugin(bg)
        except Exception as e:
            logger.warning(f"[Lists] Could not carry the list change to Jellyfin's tags and playlists: {e} "
                           f"(the nightly sync will catch up)")
        finally:
            bg.close()

    threading.Thread(target=_run, daemon=True, name="list-change").start()


@router.get("")
def get_lists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    lists = db.query(ListSubscription).filter(
        ListSubscription.user_id == user.id,
    ).order_by(ListSubscription.created_at.desc()).all()
    return [
        {
            "id": l.id,
            "name": l.name,
            "type": l.type,
            "url": l.url,
            "tag": l.tag,
            "active": l.active,
            "auto_add_radarr": l.auto_add_radarr,
            "playlist_enabled": l.playlist_enabled,
            "last_fetched": l.last_fetched,
            "last_item_count": l.last_item_count,
            "last_fetch_note": l.last_fetch_note,
            "created_at": l.created_at,
        }
        for l in lists
    ]


@router.post("")
def create_list(body: ListCreate, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    if not list_url_is_allowed(body.type, body.url or ""):
        raise HTTPException(400, f"A {body.type} list URL must be a public "
                                 f"{'/'.join(sorted(LIST_ALLOWED_HOSTS[body.type]))} address")
    tag = (body.tag or "").strip()
    if tag:
        # A list's tag is library-wide and its refresh removes the tag from
        # every title not on the list, so it must not be a tag something else
        # sets: another user's list (each refresh would undo the other's, and
        # both users' playlists would show both lists), a tag rule's output, a
        # provider source tag or a built-in like "Recently Added Movies".
        from models.database import TagRule
        from services.tagger import tentacle_owned_tags
        # The user's own list and rule tags are not "taken": one user may
        # feed one playlist from a list and a rule, and stripping is
        # producer-aware for both.
        own = {t for (t,) in db.query(ListSubscription.tag).filter(
            ListSubscription.user_id == user.id)}
        own |= {t for (t,) in db.query(TagRule.output_tag).filter(TagRule.user_id == user.id)}
        from services.tagger import name_key, youtube_title_taken
        # A deleted list's or rule's tag is free again (#542).
        taken = {name_key(t) for t in tentacle_owned_tags(db, include_retired=False) - own}
        if name_key(tag) in taken or youtube_title_taken(db, tag):
            raise HTTPException(400, f"The tag '{tag}' is already used by Tentacle or by another "
                                     f"user's list — choose a different tag")
    parsed_imdb = _parse_imdb_url(body.url or "") if body.type == "imdb_rss" else {}
    if parsed_imdb.get("type") == "user" and parsed_imdb.get("page") != "watchlist":
        raise HTTPException(400, "Only IMDb lists, charts and watchlists can be read, not "
                                 "this user page (for example https://www.imdb.com/user/ur12345678/watchlist)")
    if body.type == "imdb_rss" and parsed_imdb["type"] == "unknown":
        # Otherwise accepted and then never fetched: every refresh logs
        # "Unrecognized IMDb URL" and the list stays empty (#145) — most often
        # the name and URL fields swapped.
        raise HTTPException(400, "Not an IMDb list, chart or user URL "
                                 "(for example https://www.imdb.com/list/ls055592025/)")
    lst = ListSubscription(
        name=body.name,
        type=body.type,
        url=body.url,
        tag=body.tag,
        auto_add_radarr=body.auto_add_radarr,
        active=body.active,
        user_id=user.id,
    )
    db.add(lst)
    db.commit()
    db.refresh(lst)
    return {"id": lst.id, "success": True}


@router.post("/add-to-radarr")
def add_to_radarr(body: AddMissingBody, db: Session = Depends(get_db),
                  user: TentacleUser = Depends(get_user_from_request), request: Request = None):
    """Add specific TMDB IDs to Radarr (standalone, no list required).

    The dashboard, the Jellyfin plugin (web and Android TV) and API callers all
    land here. Profile and root folder come from settings (media_requests).
    """
    if not body.tmdb_ids:
        raise HTTPException(400, "No tmdb_ids provided")
    if body.better_copy:
        from services import better_copy
        if len(body.tmdb_ids) != 1:
            raise HTTPException(400, "A better copy is asked for one film at a time")
        if not better_copy.offerable(db, body.tmdb_ids[0]):
            raise HTTPException(409, "This film doesn't play from a stream without a download, "
                                     "or a better copy is already being looked for")
    if approvals.needs_approval(user):
        # A family member's request waits for an admin (services/approvals.py).
        if body.better_copy:
            # Their request for this film already waiting becomes this one.
            from models.database import MediaRequest
            waiting = db.query(MediaRequest).filter(
                MediaRequest.user_id == user.id, MediaRequest.kind == "movie",
                MediaRequest.tmdb_id == body.tmdb_ids[0], MediaRequest.status == "pending").first()
            if waiting is not None:
                payload = json.loads(waiting.payload or "{}")
                payload["better_copy"] = True
                if body.quality_profile_override is not None:
                    # "Default" keeps the profile they picked before (review).
                    payload["quality_profile_override"] = body.quality_profile_override
                waiting.payload = json.dumps(payload)
                db.commit()
                return _favourite_too(db, user, "movie", body, approvals._held_response(db, 1))
        held = approvals.hold(db, user, "movie", body.model_dump(), tmdb_ids=body.tmdb_ids)
        return _favourite_too(db, user, "movie", body, held)

    def downloaded(tmdb_id):
        # Only an already-DOWNLOADED copy blocks the add. A VOD (.strm) copy
        # must not: adding to Radarr is exactly how users get a proper download
        # of a VOD title (the duplicate system then tracks the overlap). Radarr
        # itself rejects true duplicates via MovieExistsValidator.
        existing = db.query(Movie).filter(Movie.tmdb_id == tmdb_id).first()
        return bool(existing and existing.source == "radarr")

    try:
        outcome = media_requests.request_movies(
            db, body.tmdb_ids, user_id=user.id, via=_via(request),
            quality_profile_override=body.quality_profile_override,
            legacy_profile_id=body.quality_profile_id,
            already_owned=downloaded, want_release_date=len(body.tmdb_ids) == 1, join=True)
    except RequestRefused as e:
        raise _refused(e, user)
    if body.better_copy and (outcome.added or outcome.report.already_exists):
        from services import better_copy
        better_copy.start(db, body.tmdb_ids[0], user, already_in_radarr=not outcome.added,
                          profile_id=body.quality_profile_override)
    return _favourite_too(db, user, "movie", body, outcome.as_response())


@router.post("/add-to-sonarr")
def add_to_sonarr(body: AddMissingBody, db: Session = Depends(get_db),
                  user: TentacleUser = Depends(get_user_from_request), request: Request = None):
    """Add specific TMDB or TVDB IDs to Sonarr (same callers as add-to-radarr)."""
    if not body.tmdb_ids and not body.tvdb_ids:
        raise HTTPException(400, "No tmdb_ids or tvdb_ids provided")
    if approvals.needs_approval(user):
        held = approvals.hold(db, user, "series", body.model_dump(),
                              tmdb_ids=body.tmdb_ids or [], tvdb_ids=body.tvdb_ids or [])
        return _favourite_too(db, user, "series", body, held)

    def downloaded(tmdb_id):
        existing = db.query(Series).filter(Series.tmdb_id == tmdb_id).first()
        return bool(existing and existing.source == "sonarr")

    try:
        outcome = media_requests.request_series(
            db, tmdb_ids=body.tmdb_ids or [], tvdb_ids=body.tvdb_ids or [],
            user_id=user.id, via=_via(request),
            quality_profile_override=body.quality_profile_override,
            legacy_profile_id=body.quality_profile_id,
            monitor=body.monitor or "all",
            season_folder=body.season_folder if body.season_folder is not None else True,
            selected_episodes=body.selected_episodes, monitor_new=body.monitor_new or False,
            already_owned=downloaded, join=True)
    except RequestRefused as e:
        raise _refused(e, user)
    return _favourite_too(db, user, "series", body, outcome.as_response())


def _favourite_too(db: Session, user: TentacleUser, media_type: str, body: AddMissingBody, resp):
    """"Add to my favourites too" (#956): keep the wish and try it at once (a
    title whose stream is already in Jellyfin becomes a favourite now). Only
    TMDB ids: a TVDB-only show has no TMDB id to find it by later."""
    if not body.favourite or not body.tmdb_ids or not isinstance(resp, dict):
        return resp
    went = (resp.get("added") or 0) > 0 or (resp.get("already_exists") or 0) > 0 \
        or (resp.get("pending") or 0) > 0 or resp.get("in_library")
    if not went:
        return resp   # not sent (refused, failed, too many waiting): no wish either
    from services import pending_favourites
    pending_favourites.want(db, user.id, media_type, body.tmdb_ids)
    pending_favourites.settle_soon()
    resp = dict(resp)
    resp["favourite"] = True
    return resp


@router.delete("/{list_id}")
def delete_list(list_id: int, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    lst = db.query(ListSubscription).filter(
        ListSubscription.id == list_id,
        ListSubscription.user_id == user.id,
    ).first()
    if not lst:
        raise HTTPException(404, "List not found")
    from services.tagger import retire_tag
    tag = lst.tag
    retire_tag(db, tag)
    db.delete(lst)
    db.commit()
    # With the list gone, this strips its tag from the titles it gave it,
    # keeping those another list on the tag or a sharing rule still gives:
    # left on them, a user who takes the freed tag (#542) got these titles.
    changed = {"Movie": set(), "Series": set()}
    apply_list_tags_to_library([], tag, db, changed=changed)
    _follow_list_change(db, _users_on_tags(db, {tag}, user.id), changed, removed=True)
    return {"success": True}


@router.post("/{list_id}/playlist-toggle")
def toggle_list_playlist(list_id: int, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Toggle whether this list generates a per-user Jellyfin playlist"""
    lst = db.query(ListSubscription).filter(
        ListSubscription.id == list_id,
        ListSubscription.user_id == user.id,
    ).first()
    if not lst:
        raise HTTPException(404, "List not found")
    lst.playlist_enabled = not lst.playlist_enabled
    db.commit()

    # Per-user sync in background
    target_user_id = user.id

    def _bg_sync():
        from services.smartlists import sync_smartlists
        bg_db = SessionLocal()
        try:
            sync_smartlists(bg_db, user_id=target_user_id)
        except Exception as e:
            logging.getLogger(__name__).error(f"Background smartlist sync failed: {e}")
        finally:
            bg_db.close()

    threading.Thread(target=_bg_sync, daemon=True).start()

    return {"success": True, "playlist_enabled": lst.playlist_enabled}


@router.post("/refresh-all")
def refresh_all_lists(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Re-fetch all active per-user lists with TMDB enrichment. Fixes missing metadata."""
    active_lists = db.query(ListSubscription).filter(
        ListSubscription.active == True,
        ListSubscription.user_id == user.id,
    ).all()
    if not active_lists:
        return {"success": True, "refreshed": 0, "message": "No active lists"}

    from services.tmdb import get_tmdb_token
    bearer = get_tmdb_token(db)
    trakt_cid = get_setting(db, "trakt_client_id") or ""
    tmdb = _get_tmdb_service(db)

    refreshed = 0
    errors = []
    warnings = []
    changed = {"Movie": set(), "Series": set()}
    for lst in active_lists:
        try:
            items, store_stats = refresh_list(lst, db, bearer, trakt_cid, tmdb)
            if items is None:
                errors.append(f"{lst.name}: empty or failed")
                continue
            for media_type, ids in (store_stats.get("changed") or {}).items():
                changed.setdefault(media_type, set()).update(ids)
            if lst.last_fetch_note:
                warnings.append(f"{lst.name}: {lst.last_fetch_note}")
            refreshed += 1
            logger.info(f"Refreshed list '{lst.name}': {store_stats['stored']} items")
        except Exception as e:
            errors.append(f"{lst.name}: {e}")
            logger.warning(f"Failed to refresh list '{lst.name}': {e}")

    db.commit()
    log_activity(db, "lists_refresh", f"Refreshed {refreshed} lists")
    if refreshed:
        # One push and one playlist refresh for every list, not one per list.
        _follow_list_change(db, _users_on_tags(db, {l.tag for l in active_lists}, user.id), changed)
    return {"success": True, "refreshed": refreshed, "errors": errors, "warnings": warnings}


@router.post("/{list_id}/fetch")
def fetch_list(list_id: int, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Fetch list items and apply tags to matching library content"""
    lst = db.query(ListSubscription).filter(
        ListSubscription.id == list_id,
        ListSubscription.user_id == user.id,
    ).first()
    if not lst:
        raise HTTPException(404, "List not found")

    from services.tmdb import get_tmdb_token
    bearer_token = get_tmdb_token(db)
    trakt_client_id = get_setting(db, "trakt_client_id") or ""
    tmdb = _get_tmdb_service(db)
    items, store_stats = refresh_list(lst, db, bearer_token, trakt_client_id, tmdb)
    if items is None:
        db.commit()
        # The same words the list card shows, not a generic failure (#1045).
        raise HTTPException(400, lst.last_fetch_note or "Failed to fetch list or list is empty")
    tagged = store_stats.get("tagged", 0)
    db.commit()

    # Auto-add missing movies to Radarr
    radarr_added = 0
    radarr_error = None
    # A list of someone whose requests wait for an admin never grabs by itself.
    if (lst.auto_add_radarr and not approvals.needs_approval(user)
            and get_setting(db, "radarr_url") and get_setting(db, "radarr_api_key")):
        # Movies only: a series' TMDB id names a different title (or nothing)
        # in Radarr's movie namespace.
        movie_ids = [item["tmdb_id"] for item in items
                     if item.get("tmdb_id") and item.get("media_type", "movie") != "series"]
        # The list items are already committed at this point, so a Radarr
        # problem must not fail a fetch that otherwise succeeded — skip the
        # optional auto-add and report why.
        try:
            outcome = media_requests.request_movies(
                db, movie_ids, user_id=user.id, via=f"list '{lst.name}' auto-add",
                already_owned=lambda tid: db.query(Movie).filter(Movie.tmdb_id == tid).first() is not None)
            radarr_added = outcome.report.added
            radarr_error = outcome.report.detail
        except RequestRefused as e:
            radarr_error = e.for_user(user)
            logger.warning(f"Auto-add to Radarr skipped for '{lst.name}': {e.message}")

    log_activity(db, "list_fetch", f"Fetched '{lst.name}' — {store_stats['stored']} items stored")

    # Clear plugin discover cache so "From My Lists" appears immediately
    try:
        from services.smartlists import _notify_jellyfin_plugin
        _notify_jellyfin_plugin(db)
    except Exception:
        pass
    _follow_list_change(db, _users_on_tags(db, {lst.tag}, user.id), store_stats.get("changed"))

    return {
        "success": True,
        "fetched": len(items),
        "stored": store_stats["stored"],
        "skipped_no_tmdb": store_stats["skipped_no_tmdb"],
        "skipped_duplicate": store_stats["skipped_duplicate"],
        "tagged": tagged,
        "note": lst.last_fetch_note,
        "radarr_added": radarr_added,
        "radarr_error": radarr_error,
    }


def _get_tmdb_service(db: Session) -> Optional[TMDBService]:
    from services.tmdb import get_tmdb_token
    token = get_tmdb_token(db)
    if not token:
        return None
    cache_dir = get_setting(db, "data_dir", "/data")
    return TMDBService(bearer_token=token, cache_dir=cache_dir)


def enrich_items_with_tmdb(items: list, tmdb: TMDBService) -> int:
    """Enrich list items with TMDB metadata (poster, title, year).
    Modifies items in-place. Reusable by both the fetch endpoint and scheduled sync.

    Returns how many IMDb-only items TMDB did not answer for (429/5xx/timeout).
    Those items have no TMDB id, and without the count they read as "TMDB has
    no such title": dropped from the list, their tag stripped (#163)."""
    failed = 0
    for item in items:
        tid = item.get("tmdb_id")
        imdb_id = item.get("imdb_id")

        if not tid and imdb_id:
            details = tmdb.find_by_imdb_id(imdb_id)
            if not details and getattr(tmdb, "lookup_failed", lambda: False)():
                # TMDB did not answer: not the same as "no TMDB entry".
                item["_lookup_failed"] = True
            if details:
                item["tmdb_id"] = details.get("tmdb_id")
                item.setdefault("title", details.get("title"))
                item.setdefault("year", str(details.get("year", "") or ""))
                item["poster_path"] = details.get("poster_path")
                item["media_type"] = details.get("media_type", "movie")
            continue

        if tid and not item.get("poster_path"):
            if item.get("media_type") == "series":
                details = tmdb.get_series_details(tid)
            else:
                details = tmdb.get_movie_details(tid)
            if details:
                item.setdefault("title", details.get("title"))
                item.setdefault("year", str(details.get("year", "") or ""))
                item["poster_path"] = details.get("poster_path")
                item.setdefault("media_type", details.get("media_type", "movie"))
    return failed


@router.get("/{list_id}/coverage")
def get_list_coverage(list_id: int, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """Get coverage breakdown: VOD / Radarr / Missing for a list"""
    lst = db.query(ListSubscription).filter(
        ListSubscription.id == list_id,
        ListSubscription.user_id == user.id,
    ).first()
    if not lst:
        raise HTTPException(404, "List not found")

    items = db.query(ListItem).filter(ListItem.list_id == list_id).all()
    if not items:
        return {"list_id": list_id, "name": lst.name, "total": 0, "vod": [], "radarr": [], "missing": []}

    # Batch-load all movies/series matching tmdb_ids in the list
    tmdb_ids = [item.tmdb_id for item in items if item.tmdb_id]
    movie_map = {}
    series_map = {}
    if tmdb_ids:
        movies = db.query(Movie).filter(Movie.tmdb_id.in_(tmdb_ids)).all()
        movie_map = {m.tmdb_id: m for m in movies}
        series = db.query(Series).filter(Series.tmdb_id.in_(tmdb_ids)).all()
        series_map = {s.tmdb_id: s for s in series}

    vod = []
    radarr = []
    sonarr = []
    missing = []

    for item in items:
        tid = item.tmdb_id
        # TMDB numbers movies and shows separately: a list's film is looked up only
        # among movies, its show only among series, as Add Missing sends them (#264).
        is_series = item.media_type == "series"
        movie = movie_map.get(tid) if tid and not is_series else None
        serie = series_map.get(tid) if tid and is_series else None

        if movie:
            entry = {"tmdb_id": tid, "title": movie.title, "year": movie.year, "poster_path": movie.poster_path, "media_type": "movie"}
            if movie.source.startswith("provider_"):
                vod.append(entry)
            elif movie.source == "radarr":
                radarr.append(entry)
            else:
                vod.append(entry)
        elif serie:
            entry = {"tmdb_id": tid, "title": serie.title, "year": serie.year, "poster_path": serie.poster_path, "media_type": "series"}
            if serie.source == "sonarr":
                sonarr.append(entry)
            else:
                vod.append(entry)
        else:
            # Use cached metadata from ListItem (clean pre-fix rows at serving time)
            clean_name, clean_year = clean_list_title(item.title, item.year)
            missing.append({
                "tmdb_id": tid,
                "imdb_id": item.imdb_id,
                "title": clean_name or (f"TMDB {tid}" if tid else f"IMDb {item.imdb_id}"),
                "year": clean_year,
                "poster_path": item.poster_path,
                "media_type": item.media_type or "movie",
            })

    vod.sort(key=lambda x: (x.get("title") or "").lower())
    radarr.sort(key=lambda x: (x.get("title") or "").lower())
    sonarr.sort(key=lambda x: (x.get("title") or "").lower())
    missing.sort(key=lambda x: (x.get("title") or "").lower())

    # Count missing by type: what Add Missing sends (an item without a TMDB id
    # can't be sent, so it is listed as missing but not counted).
    missing_movies = sum(1 for m in missing if m.get("tmdb_id") and m.get("media_type") != "series")
    missing_series = sum(1 for m in missing if m.get("tmdb_id") and m.get("media_type") == "series")

    return {
        "list_id": list_id,
        "name": lst.name,
        "total": len(items),
        "vod_count": len(vod),
        "radarr_count": len(radarr),
        "sonarr_count": len(sonarr),
        "missing_count": len(missing),
        "missing_movies": missing_movies,
        "missing_series": missing_series,
        "vod": vod,
        "radarr": radarr,
        "sonarr": sonarr,
        "missing": missing,
    }



@router.post("/{list_id}/add-missing-to-radarr")
def add_missing_to_radarr(list_id: int, body: AddMissingBody = None, db: Session = Depends(get_db),
                          user: TentacleUser = Depends(get_user_from_request), request: Request = None):
    """Add missing list items to Radarr"""
    lst = db.query(ListSubscription).filter(
        ListSubscription.id == list_id,
        ListSubscription.user_id == user.id,
    ).first()
    if not lst:
        raise HTTPException(404, "List not found")

    # Determine which tmdb_ids to add
    if body and body.tmdb_ids:
        target_ids = body.tmdb_ids
    else:
        # Get all missing: the list's movies not in Movie table. A show's TMDB
        # id names a different film (or none) in Radarr's movie namespace (#264).
        items = db.query(ListItem).filter(ListItem.list_id == list_id).all()
        all_ids = [item.tmdb_id for item in items
                   if item.tmdb_id and (item.media_type or "movie") != "series"]
        existing = {m.tmdb_id for m in db.query(Movie.tmdb_id).filter(Movie.tmdb_id.in_(all_ids)).all()}
        target_ids = [tid for tid in all_ids if tid not in existing]

    # A movie Radarr already owns but Tentacle's Movie table doesn't know
    # (added in Radarr's own UI, an import list, a watchlist sync) comes back
    # from Radarr as already_exists, not as a failure.
    try:
        outcome = media_requests.request_movies(
            db, target_ids, user_id=user.id, via=f"list '{lst.name}' add missing",
            quality_profile_override=body.quality_profile_override if body else None,
            legacy_profile_id=body.quality_profile_id if body else None,
            already_owned=lambda tid: db.query(Movie).filter(Movie.tmdb_id == tid).first() is not None)
    except RequestRefused as e:
        raise _refused(e, user)
    return outcome.as_response()


@router.post("/{list_id}/add-missing-to-sonarr")
def add_missing_to_sonarr(list_id: int, body: AddMissingBody = None, db: Session = Depends(get_db),
                          user: TentacleUser = Depends(get_user_from_request), request: Request = None):
    """Add missing list items to Sonarr"""
    lst = db.query(ListSubscription).filter(
        ListSubscription.id == list_id,
        ListSubscription.user_id == user.id,
    ).first()
    if not lst:
        raise HTTPException(404, "List not found")

    if body and body.tmdb_ids:
        target_ids = body.tmdb_ids
    else:
        items = db.query(ListItem).filter(ListItem.list_id == list_id).all()
        all_ids = [item.tmdb_id for item in items if item.tmdb_id and item.media_type == "series"]
        existing = {s.tmdb_id for s in db.query(Series.tmdb_id).filter(Series.tmdb_id.in_(all_ids)).all()}
        target_ids = [tid for tid in all_ids if tid not in existing]

    season_folder = body.season_folder if body else None
    try:
        outcome = media_requests.request_series(
            db, tmdb_ids=target_ids, user_id=user.id, via=f"list '{lst.name}' add missing",
            quality_profile_override=body.quality_profile_override if body else None,
            legacy_profile_id=body.quality_profile_id if body else None,
            monitor=(body.monitor if body else None) or "all",
            season_folder=True if season_folder is None else season_folder,
            already_owned=lambda tid: db.query(Series).filter(Series.tmdb_id == tid).first() is not None)
    except RequestRefused as e:
        raise _refused(e, user)
    return outcome.as_response()
