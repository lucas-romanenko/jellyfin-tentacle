"""
Tentacle - Sonarr Scanner Service
Scans Sonarr library, records downloaded series in DB,
and writes NFO files with tags for Jellyfin.
"""

import logging
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
import requests
from sqlalchemy.orm import Session

from models.database import Series, Duplicate, DownloadRequest, TentacleUser, get_setting, DeletionLog, get_recently_added_days
from services.radarr import download_loss_looks_like_an_outage
from services.duplicates import series_has_real_download, droppable_duplicates

DOWNLOADED_TV_TAG = "Downloaded TV"
RECENTLY_ADDED_TV_TAG = "Recently Added TV"
from services.tmdb import TMDBService
from services.nfo import write_series_nfo, refresh_arr_nfo
from services import media_files
from services.media_files import is_vod_arr_path
from services.tagger import apply_tag_rules, imdb_score, get_list_tags_for_tmdb_id, detect_source_tag_from_studios
from services.exceptions import SonarrConnectionError
from services.logstream import emit_library_event
from services.arr_add import (
    ADD_TIMEOUT, READ_TIMEOUT, _poll_until_present, already_exists_in_body, explain_arr_error,
)

logger = logging.getLogger(__name__)

DOWNLOADED_TV_TAG = "Downloaded TV"

# Sonarr answers POST /series before it has set the series up: the refresh
# that creates the episodes and the scan that applies addOptions (a whole-row
# write of the series) run later, minutes later on a busy Sonarr. Picked
# episodes are monitored only after that, within this many seconds of the add
# being sent, and the calls after it finish within PICK_DONE_SECONDS, so the
# answer still reaches the Jellyfin plugin's 240 s add client.
SETUP_WAIT_SECONDS = 180
PICK_DONE_SECONDS = 220

# (Sonarr's address, episode id) -> when search_episodes() last asked for it.
SEARCHED_LATELY_SECONDS = 600
_searched: dict = {}

# How far back a scan reads Sonarr's import history for download dates: the
# first one after a start a year, the next ones from the last read on, with a
# day of overlap.
IMPORTS_FIRST_LOOK = timedelta(days=365)
IMPORTS_OVERLAP = timedelta(days=1)
_imports_read_at: dict = {}     # Sonarr address -> when a scan last read them


class SonarrService:
    def __init__(self, url: str, api_key: str):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": api_key})
        # Why the last add_series() returned None. add_series() fails for five
        # materially different reasons and the caller can't tell them apart from
        # the return value alone, which is how every failure ended up reported
        # to the user as a bare "Failed to add".
        self.last_error = None

    def test(self) -> Optional[dict]:
        try:
            r = self.session.get(f"{self.url}/api/v3/system/status", timeout=10)
            r.raise_for_status()
            return r.json()
        except requests.ConnectionError as e:
            raise SonarrConnectionError(f"Cannot reach Sonarr at {self.url}: {e}")
        except Exception as e:
            logger.error(f"Sonarr connection failed: {e}")
            return None

    def get_all_series(self, raise_errors: bool = False) -> list:
        """Every series in Sonarr. With raise_errors=True a failed read raises
        instead of returning [] (which callers can't tell from "none")."""
        try:
            r = self.session.get(f"{self.url}/api/v3/series", timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logger.error(f"Failed to fetch Sonarr series: {e}")
            if raise_errors:
                raise
            return []

    def get_series_by_tvdb(self, tvdb_id: int) -> Optional[dict]:
        series = self.get_all_series()
        return next((s for s in series if s.get("tvdbId") == tvdb_id), None)

    def get_series_by_tmdb(self, tmdb_id: int, raise_errors: bool = False) -> Optional[dict]:
        # Sonarr ignores ?tmdbId= (it returns every series), so filter locally.
        series = self.get_all_series(raise_errors=raise_errors)
        return next((s for s in series if s.get("tmdbId") == tmdb_id), None)

    def delete_series(self, tmdb_id: int, delete_files: bool = True) -> bool:
        """Delete a series from Sonarr by TMDB ID. Optionally deletes files on disk."""
        series = self.get_series_by_tmdb(tmdb_id)
        if not series:
            logger.warning(f"Series tmdb:{tmdb_id} not found in Sonarr")
            return False
        sonarr_id = series.get("id")
        try:
            r = self.session.delete(
                f"{self.url}/api/v3/series/{sonarr_id}",
                params={"deleteFiles": str(delete_files).lower()},
                timeout=15,
            )
            r.raise_for_status()
            logger.info(f"Deleted series tmdb:{tmdb_id} (sonarr id:{sonarr_id}) from Sonarr (deleteFiles={delete_files})")
            return True
        except Exception as e:
            logger.error(f"Failed to delete series tmdb:{tmdb_id} from Sonarr: {e}")
            return False

    def get_episode_files(self, series_id: int) -> list:
        """Sonarr's episode files for one series. Sonarr 4 lists Tentacle's
        .strm files here too. Raises on failure: callers decide "downloaded"
        and delete files by this list, so "couldn't read" must not look like
        "none"."""
        r = self.session.get(f"{self.url}/api/v3/episodefile", params={"seriesId": series_id}, timeout=15)
        r.raise_for_status()
        return r.json()

    def get_history(self, series_id: int) -> list:
        """The series' history (grabs, imports), newest first. Raises on
        failure: the duplicates rule reads indexers and torrents from it."""
        r = self.session.get(f"{self.url}/api/v3/history/series", params={"seriesId": series_id}, timeout=15)
        r.raise_for_status()
        return r.json()

    def get_import_dates(self, since: datetime) -> dict:
        """{Sonarr series id: its newest episode import after `since`} (naive
        UTC), one call for every series. Raises on failure."""
        r = self.session.get(f"{self.url}/api/v3/history/since",
                             params={"date": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     "eventType": "downloadFolderImported"}, timeout=30)
        r.raise_for_status()
        newest = {}
        for event in r.json():
            when = _sonarr_date(event.get("date"))
            if when is None or event.get("eventType") != "downloadFolderImported":
                continue
            series_id = event.get("seriesId")
            newest[series_id] = max(newest.get(series_id, when), when)
        return newest

    def get_recycle_bin(self) -> str:
        """Sonarr's recycle bin folder ("" = deleted files are gone for good). Raises on failure."""
        r = self.session.get(f"{self.url}/api/v3/config/mediamanagement", timeout=10)
        r.raise_for_status()
        return (r.json() or {}).get("recycleBin") or ""

    def delete_episode_files(self, file_ids: list) -> None:
        """Delete these episode files (only the files, not their folders).
        Raises on failure."""
        if not file_ids:
            return
        r = self.session.delete(f"{self.url}/api/v3/episodefile/bulk",
                                json={"episodeFileIds": list(file_ids)}, timeout=60)
        r.raise_for_status()

    def get_quality_profiles(self) -> list:
        try:
            r = self.session.get(f"{self.url}/api/v3/qualityprofile", timeout=10)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logger.error(f"Failed to fetch quality profiles: {e}")
            return []

    def lookup_by_tmdb(self, tmdb_id: int) -> Optional[dict]:
        try:
            r = self.session.get(
                f"{self.url}/api/v3/series/lookup",
                params={"term": f"tmdb:{tmdb_id}"},
                timeout=15,
            )
            r.raise_for_status()
            results = r.json()
            # Skyhook can mis-resolve a tmdb: term as a TVDB id and return a
            # different show entirely — only trust a result that echoes the
            # requested tmdbId back.
            match = next((s for s in results if s.get("tmdbId") == tmdb_id), None)
            if results and not match:
                logger.warning(
                    f"Sonarr lookup for tmdb:{tmdb_id} returned unrelated series "
                    f"'{results[0].get('title')}' (tvdb:{results[0].get('tvdbId')}) — ignoring"
                )
            return match
        except Exception as e:
            logger.error(f"Sonarr lookup failed for tmdb:{tmdb_id}: {e}")
            return None

    def lookup_by_tvdb(self, tvdb_id: int) -> Optional[dict]:
        """Look a series up by TVDB id. Sets last_error when Sonarr is unreachable.

        A swallowed transport error used to be indistinguishable from "no such
        series", so a Sonarr outage was reported to the user as "not on
        TheTVDB yet" — sending them to look for a metadata problem that didn't
        exist.
        """
        try:
            r = self.session.get(
                f"{self.url}/api/v3/series/lookup",
                params={"term": f"tvdb:{tvdb_id}"},
                timeout=READ_TIMEOUT,
            )
            r.raise_for_status()
            results = r.json()
            return next((s for s in results if s.get("tvdbId") == tvdb_id), None)
        except requests.exceptions.RequestException as e:
            logger.error(f"Sonarr lookup failed for tvdb:{tvdb_id}: {e}")
            self.last_error = ("Could not reach Sonarr to look this series up. Check it is "
                               "running and the URL in Settings → Integrations.")
            return None
        except Exception as e:
            logger.error(f"Sonarr lookup failed for tvdb:{tvdb_id}: {e}")
            return None

    def lookup_by_term(self, query: str) -> list:
        """Search Sonarr/TheTVDB by free-text query. Returns list of lookup results."""
        try:
            r = self.session.get(
                f"{self.url}/api/v3/series/lookup",
                params={"term": query},
                timeout=15,
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logger.error(f"Sonarr text lookup failed for '{query}': {e}")
            return []

    def add_series(self, tmdb_id: int = None, quality_profile_id: int = None, root_folder: str = "",
                   monitor: str = "all", season_folder: bool = True,
                   selected_episodes: list = None,
                   series_path: str = None,
                   monitor_new: bool = False,
                   tvdb_id: int = None,
                   search: bool = True, monitored: bool = True) -> Optional[dict]:
        # search=False, monitored=False: a library folder Sonarr doesn't know
        # about, added as it is (series_path, #871): nothing is searched.
        # Prefer the exact TVDB lookup — Sonarr/Skyhook is TVDB-native, so it's
        # immune to the tmdb: term mis-resolution that can return the wrong show.
        self.last_error = None
        if not quality_profile_id:
            # No silent profile 1 ("Any"): callers go through services.media_requests,
            # which picks the configured default or refuses.
            self.last_error = "No quality profile was chosen for this request."
            return None
        lookup = None
        if tvdb_id:
            lookup = self.lookup_by_tvdb(tvdb_id)
        if not lookup and tmdb_id:
            lookup = self.lookup_by_tmdb(tmdb_id)
        if not lookup and self.last_error:
            # Sonarr was unreachable — keep that reason rather than blaming TVDB.
            return None
        if not lookup:
            logger.error(f"Sonarr: no lookup result for tmdb:{tmdb_id} tvdb:{tvdb_id}")
            self.last_error = (
                "Sonarr could not find this show in its TVDB metadata source"
                + (f" (tmdb:{tmdb_id}, no TVDB id on TMDB)" if tmdb_id and not tvdb_id else "")
                + ". It may be too new or not on TheTVDB yet."
            )
            return None
        # A failed TVDB lookup may have left a reason behind; the TMDB lookup
        # found the show, so it no longer applies.
        self.last_error = None
        payload = lookup
        payload["qualityProfileId"] = quality_profile_id
        if series_path:
            payload["path"] = series_path
        else:
            payload["rootFolderPath"] = root_folder
        payload["seasonFolder"] = season_folder

        # Custom episode selection: add with nothing monitored, then toggle
        # specific episodes once Sonarr has set the series up
        if selected_episodes:
            payload["monitored"] = True
            payload["monitorNewItems"] = "all" if monitor_new else "none"
            payload["addOptions"] = {
                "monitor": "none",
                "searchForMissingEpisodes": False,
            }
        else:
            # "all"/"future" want new seasons too; for the other presets
            # addOptions.monitor picks the episodes and Sonarr's post-add search
            # grabs them. The series stays monitored: that search rejects
            # every release of an unmonitored series.
            ongoing = monitor in ("all", "future")
            payload["monitored"] = monitored
            payload["monitorNewItems"] = "all" if ongoing else "none"
            payload["addOptions"] = {
                "monitor": monitor,
                "searchForMissingEpisodes": search,
            }

        sent_at = time.monotonic()
        try:
            r = self.session.post(
                f"{self.url}/api/v3/series",
                json=payload,
                timeout=ADD_TIMEOUT,
            )
        except requests.exceptions.Timeout:
            # Sonarr commonly finishes the add after we stop waiting (metadata
            # refresh + artwork + disk scan all happen before it answers), so
            # poll rather than reporting a failure.
            logger.warning(f"Sonarr add tmdb:{tmdb_id} tvdb:{tvdb_id} timed out after {ADD_TIMEOUT}s — verifying")
            existing = self._await_added_series(lookup.get("tvdbId"), sent_at=sent_at)
            if existing:
                logger.info(f"Sonarr add tmdb:{tmdb_id} completed despite the timeout")
                # The 2xx path below applies the episode selection; reaching the
                # series this way skipped it, so the user was told "downloading
                # N episodes" with nothing monitored or searched.
                self._apply_monitoring(existing, selected_episodes, monitor_new, sent_at)
                return existing
            self.last_error = (
                f"Sonarr did not finish adding within {ADD_TIMEOUT}s and the series is not in "
                f"its library — it may be busy. Please retry in a moment."
            )
            return None
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to add tmdb:{tmdb_id} to Sonarr: {e}")
            self.last_error = ("Could not reach Sonarr. Check it is running and the URL in "
                               "Settings → Integrations.")
            return None
        except Exception as e:
            logger.error(f"Failed to add tmdb:{tmdb_id} to Sonarr: {e}")
            self.last_error = f"Unexpected error talking to Sonarr: {e}"
            return None

        from services.arr_add import _redirect_dropped_the_post
        if _redirect_dropped_the_post(r):
            # See arr_add.add_movie_to_radarr: a 301/302/303 makes requests
            # re-send the POST as a GET, so a 2xx here is not Sonarr adding
            # anything. A 307/308 keeps the POST, so that add did land.
            hop = r.history[0]
            where = hop.headers.get("Location", "?")
            logger.error(f"Sonarr add tmdb:{tmdb_id} was redirected ({hop.status_code} -> {where}) — nothing was added")
            self.last_error = (f"Sonarr's address redirects ({hop.status_code} to {where}), so the add never "
                               f"reached Sonarr. Put the final address in Settings → Integrations.")
            return None

        if r.status_code < 400:
            try:
                series_data = r.json()
                if not isinstance(series_data, dict):
                    raise ValueError("not a series object")
            except ValueError:
                # A 2xx carrying a non-JSON body (a reverse proxy's HTML page,
                # say). Raising here surfaced as a 500 from the handler; report
                # it as a normal failure with a reason instead.
                logger.error(f"Sonarr returned a non-JSON {r.status_code} for tmdb:{tmdb_id}: {r.text[:200]}")
                self.last_error = ("Sonarr returned a response Tentacle could not read. "
                                   "Check whether a proxy sits in front of it.")
                return None

            self._apply_monitoring(series_data, selected_episodes, monitor_new, sent_at)
            return series_data

        # Sonarr says clearly when it already has the series. That is the
        # outcome the user wanted, not a failure — hand back a sentinel so the
        # caller can count it as already_exists.
        if r.status_code in (400, 409) and already_exists_in_body(r.text):
            logger.info(f"Sonarr: series already present (tmdb:{tmdb_id} tvdb:{tvdb_id})")
            return {"alreadyExists": True}

        logger.error(f"Sonarr rejected tmdb:{tmdb_id} tvdb:{tvdb_id} — HTTP {r.status_code}: {r.text}")
        self.last_error = explain_arr_error(r.status_code, r.text, "Sonarr")
        return None

    def _apply_monitoring(self, series_data: dict, selected_episodes: list, monitor_new: bool,
                          sent_at: Optional[float] = None) -> None:
        """Monitor and search the picked episodes of a freshly added series.

        Presets need nothing here: addOptions.monitor already makes Sonarr
        monitor and search only the chosen episodes. When the picks could not
        be applied, last_error says why (the series is in Sonarr either way).
        """
        series_id = series_data.get("id")
        if not series_id or not selected_episodes:
            return
        reason = self._monitor_selected_episodes(series_id, selected_episodes, sent_at=sent_at)
        if reason:
            logger.warning(f"Sonarr: series {series_id}: {reason}")
            self.last_error = reason
        elif not monitor_new:
            self._unmonitor_series(series_id, timeout=self._pick_timeout(sent_at))

    def _await_added_series(self, tvdb_id, sent_at: Optional[float] = None) -> Optional[dict]:
        """Poll for a series after an add timed out.

        Uses the targeted tvdbId filter rather than get_series_by_tvdb(), which
        pulls the ENTIRE series list — on a busy Sonarr that is the call most
        likely to time out itself, so it read as "not added".
        """
        if not tvdb_id:
            return None
        found = {}

        def _probe(timeout: float = READ_TIMEOUT) -> bool:
            r = self.session.get(
                f"{self.url}/api/v3/series",
                params={"tvdbId": tvdb_id},
                timeout=timeout,
            )
            r.raise_for_status()
            data = r.json()
            match = next((s for s in data if s.get("tvdbId") == tvdb_id), None) if isinstance(data, list) else None
            if match:
                found["series"] = match
                return True
            return False

        if _poll_until_present(_probe, f"sonarr tvdb:{tvdb_id}", sent_at=sent_at):
            return found.get("series")
        return None

    @staticmethod
    def _pick_timeout(sent_at: Optional[float]) -> float:
        """Timeout for a call after the setup wait: what is left of
        PICK_DONE_SECONDS, at most 10 s, at least 1 s."""
        if sent_at is None:
            return 10.0
        return max(1.0, min(10.0, sent_at + PICK_DONE_SECONDS - time.monotonic()))

    def _await_series_setup(self, series_id: int, sent_at: Optional[float], none_yet: bool = False) -> tuple:
        """Wait until Sonarr has set a new series up: its scan cleared
        addOptions (applied the add's monitor, queued its search) and the
        episodes exist. Returns (episodes, setup_done); episodes is None when
        the wait ran out. `none_yet`: a show that is set up and has no
        episodes answers [] at once."""
        seen = {"setup_done": False}

        def _probe(timeout: float) -> bool:
            r = self.session.get(f"{self.url}/api/v3/series/{series_id}", timeout=timeout)
            r.raise_for_status()
            series = r.json()
            if not isinstance(series, dict) or series.get("addOptions") is not None:
                return False
            seen["setup_done"] = True
            episodes = self.get_episodes(series_id, raise_errors=True, timeout=timeout)
            if not episodes and not none_yet:
                return False
            seen["episodes"] = episodes
            return True

        if _poll_until_present(_probe, f"sonarr series {series_id} setup",
                               total_seconds=SETUP_WAIT_SECONDS, sent_at=sent_at):
            return seen["episodes"], True
        return None, seen["setup_done"]

    def _monitor_selected_episodes(self, series_id: int, selected_episodes: list,
                                   sent_at: Optional[float] = None) -> Optional[str]:
        """Monitor and search specific episodes after adding a series.

        Waits for Sonarr's setup first: before it the episodes don't exist, and
        the scan's write of the add's `monitor: none` would undo the pick.
        Returns why the picks were not applied, or None.
        """
        sonarr_episodes, setup_done = self._await_series_setup(series_id, sent_at)
        if sonarr_episodes is None:
            if setup_done:
                return ("Added to Sonarr, but Sonarr has no episodes for this show, so the picked "
                        "episodes are not monitored or searched. Pick them in Manage Episodes "
                        "once Sonarr lists them.")
            return (f"Added to Sonarr, but Sonarr had not finished setting the show up after "
                    f"{SETUP_WAIT_SECONDS // 60} minutes, so the picked episodes are not monitored "
                    f"or searched. Pick them in Manage Episodes once it has.")

        ep_lookup = {(ep["seasonNumber"], ep["episodeNumber"]): ep["id"] for ep in sonarr_episodes}
        matched_ids = [ep_lookup[key] for key in
                       ((sel.get("season"), sel.get("episode")) for sel in selected_episodes)
                       if key in ep_lookup]
        if not matched_ids:
            return ("Added to Sonarr, but none of the picked episodes are in Sonarr's episode list, "
                    "so nothing is monitored or searched. Pick them in Manage Episodes.")

        if not self.set_episode_monitoring(matched_ids, True, timeout=self._pick_timeout(sent_at)):
            return ("Added to Sonarr, but Sonarr did not accept monitoring the picked episodes. "
                    "Pick them in Manage Episodes.")
        if not self.search_episodes(matched_ids, timeout=self._pick_timeout(sent_at)):
            return ("Added to Sonarr and the picked episodes are monitored, but Sonarr did not "
                    "start their search. Search them from Sonarr.")
        logger.info(f"Sonarr: monitored and searching {len(matched_ids)} episodes for series {series_id}")
        return None

    def get_episodes(self, series_id: int, raise_errors: bool = False, timeout: float = 10) -> list:
        """Fetch all episodes for a series from Sonarr."""
        try:
            r = self.session.get(
                f"{self.url}/api/v3/episode",
                params={"seriesId": series_id},
                timeout=timeout,
            )
            if raise_errors:
                r.raise_for_status()
            if r.status_code < 400:
                return [
                    {
                        "id": ep["id"],
                        "seasonNumber": ep.get("seasonNumber"),
                        "episodeNumber": ep.get("episodeNumber"),
                        "monitored": ep.get("monitored", False),
                        "title": ep.get("title", ""),
                        "hasFile": ep.get("hasFile", False),
                        # which file: a .strm in the show's folder is no download (#889)
                        "episodeFileId": ep.get("episodeFileId") or 0,
                        "airDateUtc": ep.get("airDateUtc"),
                    }
                    for ep in r.json()
                ]
            return []
        except Exception as e:
            logger.warning(f"Sonarr: failed to fetch episodes for series {series_id}: {e}")
            if raise_errors:
                raise
            return []

    def set_episode_monitoring(self, episode_ids: list, monitored: bool, timeout: float = 10) -> bool:
        """Bulk-set monitored state for specific episodes."""
        try:
            r = self.session.put(
                f"{self.url}/api/v3/episode/monitor",
                json={"episodeIds": episode_ids, "monitored": monitored},
                timeout=timeout,
            )
            return r.status_code < 400
        except Exception as e:
            logger.warning(f"Sonarr: failed to set episode monitoring: {e}")
            return False

    def search_episodes(self, episode_ids: list, timeout: float = 10) -> bool:
        """Trigger search for specific episodes."""
        try:
            r = self.session.post(
                f"{self.url}/api/v3/command",
                json={"name": "EpisodeSearch", "episodeIds": episode_ids},
                timeout=timeout,
            )
            if r.status_code < 400:
                now = time.monotonic()
                for old in [k for k, at in _searched.items() if now - at > SEARCHED_LATELY_SECONDS]:
                    _searched.pop(old, None)
                _searched.update({(self.url, i): now for i in episode_ids})
            return r.status_code < 400
        except Exception as e:
            logger.warning(f"Sonarr: failed to trigger episode search: {e}")
            return False

    def searched_lately(self, episode_id: int) -> bool:
        """Whether search_episodes() asked for this one minutes ago: that
        search may still be running."""
        at = _searched.get((self.url, episode_id))
        return at is not None and time.monotonic() - at < SEARCHED_LATELY_SECONDS

    def search_series(self, series_id: int) -> bool:
        """Ask Sonarr to search for every monitored episode of a series."""
        try:
            r = self.session.post(
                f"{self.url}/api/v3/command",
                json={"name": "SeriesSearch", "seriesId": series_id},
                timeout=10,
            )
            return r.status_code < 400
        except Exception as e:
            logger.warning(f"Sonarr: failed to trigger series search for {series_id}: {e}")
            return False

    def delete_series_by_id(self, series_id: int, delete_files: bool = True) -> bool:
        """Delete a series by Sonarr id (the caller already looked it up)."""
        try:
            r = self.session.delete(
                f"{self.url}/api/v3/series/{series_id}",
                params={"deleteFiles": str(delete_files).lower(), "addImportListExclusion": "false"},
                timeout=15,
            )
            r.raise_for_status()
            logger.info(f"Deleted series sonarr id:{series_id} from Sonarr (deleteFiles={delete_files})")
            return True
        except Exception as e:
            logger.error(f"Failed to delete series sonarr id:{series_id} from Sonarr: {e}")
            return False

    def _unmonitor_series(self, series_id: int, timeout: float = 10):
        """Set series monitored=false so Sonarr stops watching for new episodes."""
        try:
            r = self.session.get(f"{self.url}/api/v3/series/{series_id}", timeout=timeout)
            if r.status_code >= 400:
                logger.warning(f"Sonarr: failed to fetch series {series_id} for unmonitor")
                return
            series = r.json()
            series["monitored"] = False
            r = self.session.put(
                f"{self.url}/api/v3/series/{series_id}",
                json=series,
                timeout=timeout,
            )
            if r.status_code < 400:
                logger.info(f"Sonarr: unmonitored series {series_id} ({series.get('title', '?')})")
            else:
                logger.warning(f"Sonarr: failed to unmonitor series {series_id} — HTTP {r.status_code}")
        except Exception as e:
            logger.warning(f"Sonarr: failed to unmonitor series {series_id}: {e}")

    def set_follow(self, tmdb_id: int, follow: bool) -> bool:
        """Enable or disable following for new episodes on a series in Sonarr."""
        series = self.get_series_by_tmdb(tmdb_id)
        if not series:
            logger.warning(f"Sonarr: cannot set follow for tmdb:{tmdb_id} — not found")
            return False
        series_id = series["id"]
        series["monitorNewItems"] = "all" if follow else "none"
        # Sonarr grabs nothing for an unmonitored series, so following turns it
        # on. Unfollowing leaves it as it is: re-monitoring an unmonitored show
        # would make Sonarr grab its missing episodes (#821).
        if follow:
            series["monitored"] = True
        try:
            r = self.session.put(
                f"{self.url}/api/v3/series/{series_id}",
                json=series,
                timeout=10,
            )
            if r.status_code < 400:
                logger.info(f"Sonarr: set follow={'on' if follow else 'off'} for tmdb:{tmdb_id} ({series.get('title', '?')})")
                return True
            logger.warning(f"Sonarr: failed to set follow for tmdb:{tmdb_id} — HTTP {r.status_code}")
            return False
        except Exception as e:
            logger.warning(f"Sonarr: failed to set follow for tmdb:{tmdb_id}: {e}")
            return False

    def get_root_folders(self, required: bool = False) -> list:
        """Sonarr's root folders.

        With required=True a read failure raises instead of returning [] — the
        add paths must not fall back to a guessed path, because a guess is
        almost never a configured root and turns a transient blip into a
        guaranteed rejection the user can't diagnose.
        """
        try:
            r = self.session.get(f"{self.url}/api/v3/rootfolder", timeout=READ_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            logger.error(f"Failed to fetch Sonarr root folders: {e}")
            if required:
                raise RuntimeError(
                    "Could not read Sonarr's root folders (Sonarr may be busy or down). "
                    "Nothing was added — please retry in a moment."
                ) from e
            return []


# One Sonarr scan at a time, like Radarr's (#268): the webhook worker, the
# nightly scan and "Scan now" could overlap and both insert a new series.
_scan_lock = threading.Lock()


def _dismiss_strm_only_duplicates(db: Session, sonarr: "SonarrService", all_series: list) -> int:
    """Dismiss (keep_both) pending series duplicates that Sonarr only holds
    Tentacle's .strm files for: nothing was downloaded, and Keep Downloaded
    would delete the whole VOD show. Recorded by scans before this check
    existed. Nothing is deleted; a duplicate Sonarr can't be asked about
    stays pending."""
    pending = db.query(Duplicate).filter(Duplicate.media_type == "series",
                                         Duplicate.resolution == "pending").all()
    if not pending:
        return 0
    by_tmdb = {s.get("tmdbId"): s for s in all_series if s.get("tmdbId")}
    dismissed = 0
    for dup in pending:
        show = by_tmdb.get(dup.tmdb_id)
        if not show or series_has_real_download(sonarr, show.get("id")) is not False:
            continue
        dup.resolution = "keep_both"
        dup.resolved_at = datetime.utcnow()
        dismissed += 1
        logger.info(f"Sonarr scan: dismissed the duplicate of '{show.get('title')}' (tmdb:{dup.tmdb_id}): "
                    f"Sonarr only lists Tentacle's VOD .strm files for it, nothing was downloaded")
    return dismissed


def series_download_kind(series) -> str:
    """The kind of download a row holds: "sonarr" (downloaded-only) or "vod"
    (a VOD show Sonarr downloaded too), keyed like services.radarr.download_kind."""
    return "sonarr" if series.source == "sonarr" else "vod"


def downloaded_series_rows(db: Session):
    """Rows that hold a Sonarr download: the downloaded-only ones, and VOD
    shows Sonarr downloaded too (#617). A VOD show counts by its download
    date, not its sonarr_path: Add to Sonarr sets the path before anything is
    downloaded, and only a Sonarr download dates a VOD row. That also finds
    rows an older SeriesDelete left with the date but no path."""
    from sqlalchemy import or_
    return db.query(Series).filter(or_(Series.source == "sonarr", Series.downloaded_at.isnot(None)))


def holds_series_download(row) -> bool:
    """True when a VOD show's row claims a Sonarr download (its date, or the
    "Downloaded TV" tag), not only a request Sonarr is still searching for."""
    return row.downloaded_at is not None or DOWNLOADED_TV_TAG in (row.tags or [])


def release_vod_series_download(db: Session, row: Series, owned: Optional[set] = None,
                                keep_sonarr_path: bool = False, drop_duplicate: bool = True) -> None:
    """A VOD show's Sonarr download is gone: the row goes back to a plain VOD
    show, as services.radarr.release_vod_download does for films (#617). Its
    download date and the download's Jellyfin item id go, its NFO is the VOD
    show's tvshow.nfo again, and "Downloaded TV" and "<name>'s Downloads" come
    off the row and that NFO, so the next tag push takes them off the VOD show
    in Jellyfin. keep_sonarr_path: Sonarr still lists the show, so it stays an
    intentional add (a later download is no duplicate). A pending duplicate
    for the pair is dismissed (drop_duplicate=False: Keep VOD, which records
    it itself). The VOD files stay. Does not commit."""
    from services.tagger import set_row_tags, tentacle_owned_tags, current_downloads_tags
    drop = {DOWNLOADED_TV_TAG} | current_downloads_tags(db)
    if not keep_sonarr_path:
        row.sonarr_path = None
    row.downloaded_at = None
    row.last_downloaded_episode = None
    row.jellyfin_item_id = None   # the deleted download's item; re-matched on use
    if row.strm_path:             # a VOD show's folder; the scan pointed nfo_path at the download's
        row.nfo_path = str(Path(row.strm_path) / "tvshow.nfo")
    row.date_updated = datetime.utcnow()
    set_row_tags(row, [t for t in (row.tags or []) if t not in drop],
                 owned if owned is not None else tentacle_owned_tags(db))
    if not drop_duplicate:
        return
    droppable_duplicates(db, "series", row.tmdb_id).filter(
        Duplicate.resolution == "pending").delete(synchronize_session=False)


def _sonarr_date(value) -> Optional[datetime]:
    """Sonarr's "2026-09-18T08:00:00Z" as naive UTC, None when it is none."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except (AttributeError, ValueError, TypeError):
        return None


def _import_dates(sonarr: "SonarrService", url: str, now: datetime) -> Optional[dict]:
    """Each series' newest import since the last scan that read them; None
    when Sonarr didn't answer (the dates stay as they are)."""
    last = _imports_read_at.get(url)
    try:
        return sonarr.get_import_dates(last - IMPORTS_OVERLAP if last else now - IMPORTS_FIRST_LOOK)
    except Exception as e:
        logger.warning(f"Sonarr scan: couldn't read the import history ({type(e).__name__}); "
                       f"download dates stay as they are")
        return None


def scan_sonarr_library(db: Session, follow_up=None) -> dict:
    """
    Scan Sonarr library and:
    1. Record downloaded series in Tentacle DB with full TMDB metadata
    2. Write NFO files with tags for Jellyfin to read
    3. Detect duplicates with VOD content
    4. Check every series' tags in Jellyfin

    follow_up() runs before step 4 when the scan found no new series: that
    check lists the whole library (seconds, or up to its timeouts while Jellyfin
    is busy), and the episode the scan is for needs nothing from it. A new series does: the
    Jellyfin library scan that finds it is asked for at the end of step 4 (#819).
    """
    with _scan_lock:
        stats = _scan_sonarr_library(db)
    if "error" in stats:
        return stats
    if follow_up and not stats["new"]:
        follow_up()
    with _scan_lock:
        _push_series_tags(db, stats)
    logger.info(
        f"Sonarr scan complete: {stats['new']} new, {stats['updated']} updated, "
        f"{stats['enriched']} enriched from TMDB, "
        f"{stats['nfo_written']} NFOs written, {stats['duplicates']} duplicates found"
    )
    return stats


def _scan_sonarr_library(db: Session) -> dict:
    sonarr_url = get_setting(db, "sonarr_url")
    sonarr_key = get_setting(db, "sonarr_api_key")

    if not sonarr_url or not sonarr_key:
        return {"error": "Sonarr not configured", "scanned": 0, "new": 0, "nfo_written": 0}

    sonarr = SonarrService(sonarr_url, sonarr_key)

    from services.tmdb import for_scan, get_tmdb_token
    bearer_token = get_tmdb_token(db)
    data_dir = get_setting(db, "data_dir", "/data")
    tmdb = TMDBService(bearer_token, data_dir) if bearer_token else None

    all_series = sonarr.get_all_series()
    if not all_series:
        return {"error": "No series found in Sonarr", "scanned": 0, "new": 0, "nfo_written": 0}

    # Filter to series that have at least one downloaded episode
    downloaded = [
        s for s in all_series
        if s.get("statistics", {}).get("episodeFileCount", 0) > 0
    ]
    logger.info(f"Sonarr scan: {len(downloaded)} series with downloaded episodes")

    stats = {"scanned": len(downloaded), "new": 0, "updated": 0, "nfo_written": 0, "duplicates": 0, "enriched": 0}

    # Pre-load ALL existing series by tmdb_id to handle VOD overlap (UNIQUE constraint)
    all_series_by_tmdb = {
        row.tmdb_id: row for row in db.query(Series).all()
    }
    existing_dup_tmdb_ids = {
        row.tmdb_id for row in db.query(Duplicate.tmdb_id).filter(
            Duplicate.media_type == "series"
        ).all()
    }

    # A "recently downloaded" row sorts by downloaded_at. The Download webhook
    # sets it; an import whose webhook never came is found here.
    scan_started = datetime.utcnow()
    import_dates = _import_dates(sonarr, sonarr_url, scan_started)

    # Collect series that need NFO writing
    series_needing_nfo = []

    # Track monitoring state for ALL series
    # Following = monitorNewItems="all" (will definitely grab new episodes when they air)
    sonarr_monitor_map = {}
    for s in all_series:
        tid = s.get("tmdbId") or 0
        if tid:
            sonarr_monitor_map[tid] = s.get("monitorNewItems", "none") == "all"

    # Map resolved tmdb_id -> Sonarr tvdbId so the NFO writer can include <tvdbid>.
    series_tvdb_by_tmdb: dict = {}
    # Every show with episode files, by its resolved tmdb id.
    resolved_tmdb_ids: set = set()
    # Shows with files TMDB failed to resolve this scan (not "no match") (#795).
    unresolved = 0
    stats["strm_only"] = 0
    stats["strm_only_released"] = 0
    owned_tags = None

    for show in downloaded:
        tmdb_id = show.get("tmdbId") or 0
        title = show.get("title", "")
        year = str(show.get("year", "")) if show.get("year") else None
        series_path = show.get("path", "")

        # If no TMDB ID from Sonarr, resolve it. Prefer the exact TheTVDB->TMDB
        # cross-reference (Sonarr is TVDB-native, so tvdbId is always present), then
        # fall back to a fuzzy title search. This recovers TVDB-first shows that TMDB
        # only listed later — otherwise they sit in the library with no metadata.
        lookup_failed = False
        if not tmdb_id and tmdb:
            sonarr_tvdb_id = show.get("tvdbId") or 0
            if sonarr_tvdb_id:
                tmdb_id = for_scan(tmdb, tmdb.find_by_tvdb_id, sonarr_tvdb_id) or 0
                lookup_failed = tmdb.lookup_failed()
            if not tmdb_id and title:
                details = for_scan(tmdb, tmdb.search_series, title, year)
                lookup_failed = lookup_failed or tmdb.lookup_failed()
                if details:
                    tmdb_id = details.get("tmdb_id", 0)

        if not tmdb_id:
            if lookup_failed:
                unresolved += 1
            logger.debug(f"Sonarr: skipping '{title}' — no TMDB ID (tvdb:{show.get('tvdbId')})")
            continue
        resolved_tmdb_ids.add(tmdb_id)

        # Remember the TVDB id for this resolved series (for <tvdbid> in the NFO).
        if show.get("tvdbId"):
            series_tvdb_by_tmdb[tmdb_id] = show.get("tvdbId")

        existing = all_series_by_tmdb.get(tmdb_id)
        details = None

        if existing:
            changed = False
            # Sync monitoring state from Sonarr
            is_following = sonarr_monitor_map.get(tmdb_id, False)
            if existing.sonarr_monitored != is_following:
                existing.sonarr_monitored = is_following
                changed = True
            # Whether the row ALREADY knew a Sonarr path says whether this was an
            # intentional add ("Download More Episodes"). Read it before the line
            # below overwrites it: testing it afterwards could only ever be true
            # when Sonarr reported an empty path, so no overlap was ever recorded.
            had_sonarr_path = bool(existing.sonarr_path)
            if series_path and existing.sonarr_path != series_path:
                existing.sonarr_path = series_path
                changed = True
            # Sonarr 4 counts Tentacle's own .strm files as episode files, so
            # a VOD show Sonarr holds at its VOD folder has episodeFileCount > 0
            # without a single download (#255, #682). Asked once, for VOD rows
            # only; None (Sonarr didn't answer) keeps the download path below.
            real = None
            is_vod_row = bool(existing.source and existing.source.startswith("provider_"))
            if is_vod_row:
                real = series_has_real_download(sonarr, show.get("id"))
            sonarr_date = _sonarr_date(show.get("added"))
            imported_at = (import_dates or {}).get(show.get("id"))
            # Backfill date_added from Sonarr's added date if more accurate
            if sonarr_date and existing.source == "sonarr" and existing.date_added != sonarr_date:
                existing.date_added = sonarr_date
                changed = True
            # First download date for a row that had none (a VOD series later
            # added to Sonarr), and the newest import when it is later. Never
            # moved BACK: the Download webhook bumps it to the newest episode
            # import, which is what a "recently downloaded" row should sort by.
            if real is not False:
                newest = existing.downloaded_at or sonarr_date
                if imported_at and (newest is None or imported_at > newest):
                    newest = imported_at
                if newest != existing.downloaded_at:
                    existing.downloaded_at = newest
                    changed = True
            # If this was a VOD-only row, create a duplicate record
            # Skip if sonarr_path already set (intentional add via "Download More Episodes").
            # Only .strm files: no duplicate (Keep Downloaded would delete the
            # whole VOD show). Unknown (Sonarr didn't answer) is recorded as
            # before; resolving it checks again.
            if (is_vod_row and not had_sonarr_path
                    and tmdb_id not in existing_dup_tmdb_ids
                    and real is not False):
                db.add(Duplicate(
                    tmdb_id=tmdb_id,
                    media_type="series",
                    sources=[
                        {"source": "sonarr", "path": series_path},
                        {"source": existing.source, "path": existing.strm_path or ""},
                    ],
                    resolution="pending"
                ))
                existing_dup_tmdb_ids.add(tmdb_id)
                stats["duplicates"] += 1
            # Backfill TMDB metadata if missing
            if tmdb and not existing.poster_path:
                details = for_scan(tmdb, tmdb.get_series_details, tmdb_id)
                if details:
                    existing.overview = details.get("overview") or existing.overview
                    existing.rating = details.get("rating") or existing.rating
                    existing.genres = details.get("genres") or existing.genres
                    existing.poster_path = details.get("poster_path") or existing.poster_path
                    existing.backdrop_path = details.get("backdrop_path") or existing.backdrop_path
                    existing.status = details.get("status") or existing.status
                    changed = True
                    stats["enriched"] += 1
            # Detect streaming service from TMDB studios
            if tmdb and not existing.source_tag:
                if not details:
                    details = for_scan(tmdb, tmdb.get_series_details, tmdb_id)
                if details:
                    detected = detect_source_tag_from_studios(details.get("studios") or [])
                    if detected:
                        existing.source_tag = detected
                        changed = True
            if real is False:
                # No download: the tag/NFO step below would give it "Downloaded
                # TV" and write that into its NFO. Take off what an older scan
                # gave it; "Recently Added TV" follows the VOD row's own date,
                # as the nightly recency pass has it.
                stats["strm_only"] += 1
                if holds_series_download(existing):
                    from services.tagger import set_row_tags, tentacle_owned_tags
                    if owned_tags is None:
                        owned_tags = tentacle_owned_tags(db)
                    release_vod_series_download(db, existing, owned_tags,
                                                keep_sonarr_path=True, drop_duplicate=False)
                    cutoff = datetime.utcnow() - timedelta(days=get_recently_added_days(db))
                    if not (existing.date_added and existing.date_added >= cutoff):
                        set_row_tags(existing, [t for t in (existing.tags or []) if t != RECENTLY_ADDED_TV_TAG],
                                     owned_tags)
                    stats["strm_only_released"] += 1
                    logger.info(f"Sonarr scan: '{existing.title}' (tmdb:{tmdb_id}) is no download any more: "
                                f"Sonarr only lists Tentacle's VOD .strm files for it; its download tags "
                                f"and date came off")
                    changed = True
            if changed:
                existing.date_updated = datetime.utcnow()
                stats["updated"] += 1
            if real is False:
                continue

            series_needing_nfo.append((tmdb_id, existing))
        else:
            # Use Sonarr's added date for accurate chronological ordering
            sonarr_date = _sonarr_date(show.get("added"))
            new_series = Series(
                tmdb_id=tmdb_id,
                title=title,
                year=year,
                source="sonarr",
                sonarr_path=series_path,
                sonarr_monitored=sonarr_monitor_map.get(tmdb_id, False),
                tags=[],
                date_added=sonarr_date or datetime.utcnow(),
                downloaded_at=(import_dates or {}).get(show.get("id")) or sonarr_date or datetime.utcnow(),
            )
            # Fetch full TMDB metadata for new series
            if tmdb:
                details = for_scan(tmdb, tmdb.get_series_details, tmdb_id)
                if details:
                    new_series.title = details.get("title") or title
                    new_series.year = details.get("year") or year
                    new_series.overview = details.get("overview")
                    new_series.rating = details.get("rating")
                    new_series.genres = details.get("genres") or []
                    new_series.poster_path = details.get("poster_path")
                    new_series.backdrop_path = details.get("backdrop_path")
                    new_series.status = details.get("status")
                    # Detect streaming service from production companies
                    detected = detect_source_tag_from_studios(details.get("studios") or [])
                    if detected:
                        new_series.source_tag = detected
                    stats["enriched"] += 1
            db.add(new_series)
            all_series_by_tmdb[tmdb_id] = new_series
            stats["new"] += 1

            emit_library_event("series_added", {
                "tmdb_id": tmdb_id,
                "title": new_series.title,
                "year": new_series.year,
                "poster_path": new_series.poster_path,
                "source": "sonarr",
                "source_tag": new_series.source_tag,
                "tags": new_series.tags or [],
                "media_type": "series",
                "in_library": True,
            })

            series_needing_nfo.append((tmdb_id, new_series))

    stats["false_duplicates_dismissed"] = _dismiss_strm_only_duplicates(db, sonarr, all_series)

    # Remove series no longer in Sonarr. "With files" by the ids the loop
    # above resolved: a show Sonarr lists without a tmdbId (found by TVDB or
    # title) would otherwise lose the row the same scan just tagged.
    sonarr_tmdb_ids = resolved_tmdb_ids
    listed_tmdb_ids = {s.get("tmdbId") for s in all_series if s.get("tmdbId")} | sonarr_tmdb_ids
    # VOD shows with a download count too: they lose it the same way (#617).
    rows = downloaded_series_rows(db).all()
    # Still in Sonarr, but Sonarr says it has no episode files (see
    # services.radarr.file_loss_looks_like_an_outage), judged over all of
    # them and over each kind alone (#505).
    lost_file = [r for r in rows if r.tmdb_id not in sonarr_tmdb_ids and r.tmdb_id in listed_tmdb_ids]
    refused = 0
    keep = set()
    if download_loss_looks_like_an_outage(Counter(series_download_kind(r) for r in lost_file),
                                          Counter(series_download_kind(r) for r in rows)):
        refused = len(lost_file)
        keep = {r.tmdb_id for r in lost_file}
        # Which still have episodes on disk: Sonarr may have only lost track (#913).
        on_disk = [r.title for r in lost_file if media_files.arr_folder_has_media(
            r.sonarr_path, media_files.SONARR_MEDIA_ROOT, "/data/shows")]
        logger.error(
            f"Sonarr scan: REFUSING to remove {refused} of {len(rows)} downloaded series that "
            f"Sonarr still lists but reports as having no episode files. That many at once looks "
            f"like Sonarr's media storage being unavailable, not a clean-up. Rows kept. "
            + media_files.lost_track_advice(on_disk, refused - len(on_disk), "Sonarr", "series"))
    # A row Sonarr doesn't list by tmdbId may be a show TMDB failed to
    # resolve this scan: kept until a scan can tell (#795).
    if unresolved:
        unsure = {r.tmdb_id for r in rows if r.tmdb_id not in listed_tmdb_ids}
        if unsure:
            logger.warning(f"Sonarr scan: TMDB couldn't resolve {unresolved} show(s) Sonarr lists; "
                           f"{len(unsure)} row(s) that may be one of them kept until a scan can tell")
            keep |= unsure
    removed = 0
    released = 0
    owned = None
    for series in rows:
        if series.tmdb_id in sonarr_tmdb_ids or series.tmdb_id in keep:
            continue
        if series.source != "sonarr":
            # A VOD show: only its download goes, the row stays. Its request
            # and duplicate tombstones go as below. While Sonarr still lists
            # the show it keeps sonarr_path: an intentional add, as when it
            # was requested and nothing was downloaded yet.
            db.query(DownloadRequest).filter(
                DownloadRequest.tmdb_id == series.tmdb_id,
                DownloadRequest.media_type == "series",
            ).delete()
            droppable_duplicates(db, "series", series.tmdb_id).delete(synchronize_session=False)
            if owned is None:
                from services.tagger import tentacle_owned_tags
                owned = tentacle_owned_tags(db)
            release_vod_series_download(db, series, owned,
                                        keep_sonarr_path=series.tmdb_id in listed_tmdb_ids)
            released += 1
            logger.info(f"Sonarr scan: '{series.title}' (tmdb:{series.tmdb_id}) lost its download "
                        f"({'no episode files' if series.tmdb_id in listed_tmdb_ids else 'no longer in Sonarr'}); "
                        f"the VOD show stays")
            continue
        emit_library_event("series_removed", {
            "tmdb_id": series.tmdb_id,
            "title": series.title,
            "media_type": "series",
        })
        # Same transaction as the delete: the scan commits once, at the end.
        db.add(DeletionLog(
            kind="sonarr-scan", media_type="series", reason="removed-from-sonarr", name=series.title,
            detail="no longer in Sonarr" if series.tmdb_id not in listed_tmdb_ids
            else "Sonarr reports no episode files"))
        db.query(DownloadRequest).filter(
            DownloadRequest.tmdb_id == series.tmdb_id,
            DownloadRequest.media_type == "series",
        ).delete()
        # Its duplicate tombstones too, as SeriesDelete does: a "keep
        # downloaded" one would keep the VOD episodes away for good (#334).
        # Not while Keep VOD holds them, nor one holding saved watched
        # state (#515).
        droppable_duplicates(db, "series", series.tmdb_id).delete(synchronize_session=False)
        db.delete(series)
        removed += 1
    if removed:
        logger.info(f"Sonarr scan: removed {removed} series no longer in Sonarr")
    stats["removed"] = removed
    stats["released"] = released
    stats["removals_refused"] = refused
    from services.duplicates import drop_orphan_tombstones
    stats["tombstones_dropped"] = drop_orphan_tombstones(db, "series")
    if stats["tombstones_dropped"]:
        logger.info(f"Sonarr scan: dropped {stats['tombstones_dropped']} keep-downloaded resolutions "
                    f"whose download is gone; the VOD episodes can come back")

    # Sync monitoring state for ALL series in DB (not just those processed above)
    # Covers: VOD series added to Sonarr, series with no downloads yet, etc.
    downloaded_tmdb_ids = {s.get("tmdbId") for s in downloaded if s.get("tmdbId")}
    follow_updated = 0
    for series in db.query(Series).all():
        if series.tmdb_id not in downloaded_tmdb_ids:
            is_following = sonarr_monitor_map.get(series.tmdb_id, False)
            if series.sonarr_monitored != is_following:
                logger.info(f"Sonarr follow sync: '{series.title}' (tmdb:{series.tmdb_id}) → following={is_following}")
                series.sonarr_monitored = is_following
                follow_updated += 1
    if follow_updated:
        logger.info(f"Sonarr follow sync: updated {follow_updated} series")

    # Single commit for all DB changes
    db.commit()
    if import_dates is not None:
        _imports_read_at[sonarr_url] = scan_started

    # Compute tags and write NFO files for all downloaded series
    from services.tagger import tentacle_owned_tags
    owned = tentacle_owned_tags(db)
    # The recency window and tag forms of the tag refresh (refresh_recently_added_tags):
    # with others, each scan and the next refresh rewrote the same NFOs back and forth.
    from models.database import recently_added_cutoff
    from services.tagger import _recency_pass
    recent_cutoff = recently_added_cutoff(db, Series)
    not_found = 0
    found = 0
    first_not_found = ""
    for tmdb_id, db_series in series_needing_nfo:
        try:
            # Build tag list: built-in + source tag + rule tags + list tags + user attribution
            tags = [DOWNLOADED_TV_TAG]

            # Recently added (within rolling window)
            is_recent = bool(db_series.date_added and db_series.date_added >= recent_cutoff)
            if is_recent:
                tags.append(RECENTLY_ADDED_TV_TAG)

            if db_series.source_tag:
                tags.append(db_series.source_tag)

            metadata = {
                "genres": db_series.genres or [],
                "rating": imdb_score(db, "series", db_series.tmdb_id, db_series.rating),
                "year": db_series.year,
                "runtime": 0,
                "tags": tags,
            }
            rule_tags = apply_tag_rules(metadata, "series", "sonarr", db_series.source_tag, db)
            for rt in rule_tags:
                if rt not in tags:
                    tags.append(rt)

            list_tags = get_list_tags_for_tmdb_id(tmdb_id, "series", db)
            for lt in list_tags:
                if lt not in tags:
                    tags.append(lt)

            # Attribution: tag with the user who requested the download
            # (everyone who asked for it, #959)
            for (req_name,) in db.query(TentacleUser.display_name).join(
                    DownloadRequest, DownloadRequest.user_id == TentacleUser.id).filter(
                    DownloadRequest.tmdb_id == tmdb_id, DownloadRequest.media_type == "series").all():
                user_tag = f"{req_name}'s Downloads"
                if user_tag not in tags:
                    tags.append(user_tag)

            # The source tag as the refresh keeps it ("Netflix" -> "Netflix TV",
            # plus "Netflix Recently Added TV" while recent)
            tags = _recency_pass(tags, is_recent, db_series.source_tag, "TV",
                                 set(rule_tags) | set(list_tags))

            # Update tags on DB record
            db_series.tags = tags

            # Write NFO if series folder exists on disk
            if not db_series.sonarr_path:
                continue
            # Sonarr's folder under Tentacle's mount, by path or by name (#649)
            series_folder = media_files.local_arr_folder(db_series.sonarr_path, media_files.SONARR_MEDIA_ROOT, "/data/shows")
            if series_folder is None:
                if not is_vod_arr_path(db_series.sonarr_path):
                    not_found += 1
                    first_not_found = first_not_found or f"{db_series.title} (Sonarr's {db_series.sonarr_path})"
                continue
            found += 1

            # Build NFO metadata from DB record
            nfo_metadata = {
                "title": db_series.title,
                "tmdb_id": tmdb_id,
                "tvdb_id": series_tvdb_by_tmdb.get(tmdb_id),
                "year": db_series.year,
                "overview": db_series.overview,
                "rating": db_series.rating,
                "genres": db_series.genres or [],
                "poster_path": db_series.poster_path,
                "backdrop_path": db_series.backdrop_path,
                "status": db_series.status,
                # A new NFO for an old download keeps its date (#266)
                "date_added": db_series.downloaded_at or db_series.date_added,
            }

            # tvshow.nfo goes in the series root folder
            nfo_path = series_folder / "tvshow.nfo"
            if refresh_arr_nfo(nfo_path, write_series_nfo, nfo_metadata, tags, owned):
                stats["nfo_written"] += 1
            if nfo_path.exists():
                db_series.nfo_path = str(nfo_path)

        except Exception as e:
            logger.debug(f"NFO/tag processing failed for {db_series.title}: {e}")

    if not_found:
        root = media_files.SONARR_MEDIA_ROOT
        logger.warning(
            f"Sonarr scan: {not_found} downloads not found under {root} (first: "
            f"{first_not_found}); no NFO or tags written beside them. "
            # Others were found: the mount works, these sit somewhere else (#913).
            + (f"The other {found} were found, so the mount works: check where Sonarr "
               f"keeps these." if found else
               f"Mount the folder Sonarr downloads to at {root} (Settings → Library Paths)."))

    db.commit()

    # One series per show (#889): Sonarr's copy of a VOD show goes into its
    # VOD folder, and episodes both copies have play the download.
    try:
        from services import one_series
        stats["one_series"] = one_series.unify(db, sonarr, all_series)
    except Exception as e:
        db.rollback()
        logger.error(f"Sonarr scan: putting shows into one series failed: {e}")
    return stats


def _push_series_tags(db: Session, stats: dict) -> None:
    """Push tags to Jellyfin, then trigger a library scan so it picks up new NFOs"""
    jellyfin_url = get_setting(db, "jellyfin_url")
    jellyfin_key = get_setting(db, "jellyfin_api_key")
    jellyfin_uid = get_setting(db, "jellyfin_user_id", "")
    if jellyfin_url and jellyfin_key:
        from services.jellyfin import JellyfinService, library_scan_left_to_caller
        jf = JellyfinService(jellyfin_url, jellyfin_key, jellyfin_uid)

        # Push tags to Jellyfin via API for all downloaded series.
        # NFO tags are ignored by Jellyfin for real video files — API is the only way.
        try:
            jf_lookup, jf_title_lookup = jf.get_tmdb_lookup_with_fallback("Series")
            if not jf_lookup and not jf_title_lookup:
                logger.warning("Jellyfin tag sync (series): Jellyfin's series listing came back empty, "
                               "no tags pushed")
            tags_pushed = 0
            tags_failed = 0       # writes Jellyfin refused
            tags_not_found = 0    # tagged titles Jellyfin hasn't listed (not scanned yet)
            all_series = db.query(Series).all()
            for db_series in all_series:
                tmdb_id = db_series.tmdb_id
                if not db_series.tags:
                    continue
                jf_item = jf_lookup.get(tmdb_id)
                if not jf_item and db_series.title:
                    norm_title = jf._normalize_title(db_series.title)
                    year_str = str(db_series.year or "")
                    jf_item = jf_title_lookup.get((norm_title, year_str))
                    if not jf_item:
                        jf_item = jf_title_lookup.get((norm_title, ""))
                if jf_item:
                    existing_tags = set(jf_item.get("Tags", []))
                    desired_tags = set(db_series.tags)
                    if not desired_tags.issubset(existing_tags):
                        merged = list(existing_tags | desired_tags)
                        if jf.set_item_tags(jf_item["Id"], merged):
                            tags_pushed += 1
                        else:
                            tags_failed += 1
                    # Refresh metadata for items missing poster/info
                    if not jf_item.get("ImageTags", {}).get("Primary"):
                        if jf.refresh_item_metadata(jf_item["Id"]):
                            logger.info(f"Triggered metadata refresh for '{db_series.title}' (missing poster)")
                else:
                    tags_not_found += 1
            stats["jf_tags_pushed"] = tags_pushed
            stats["jf_tags_failed"] = tags_failed
            stats["jf_tags_not_found"] = tags_not_found
            logger.info(
                f"Jellyfin tag sync (series): {tags_pushed} pushed, {tags_failed} failed, "
                f"{tags_not_found} not in Jellyfin yet, "
                f"{len(all_series)} total series checked"
            )
        except Exception as e:
            logger.warning(f"Jellyfin tag push failed (series): {e}")

        # Only now ask Jellyfin to scan in the new NFOs/files: while it scans every
        # library, the full listing above doesn't answer within its timeout and
        # nothing would be pushed (#819). A title new in this scan isn't in
        # Jellyfin yet either way.
        if stats["nfo_written"] > 0 or stats["new"] > 0 or stats["strm_only_released"] > 0:
            if library_scan_left_to_caller():
                logger.info("Jellyfin library scan after Sonarr NFO updates left to the nightly job's scan")
            else:
                try:
                    if jf.scan_library_without_cancelling():
                        logger.info("Triggered Jellyfin library scan after Sonarr NFO updates")
                    else:
                        logger.info("Jellyfin is scanning its library already: not cancelling it, "
                                    "one scan after it ends")
                except Exception as e:
                    logger.warning(f"Failed to trigger Jellyfin scan: {e}")
