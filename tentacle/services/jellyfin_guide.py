"""Make Jellyfin pick up a changed Live TV lineup.

Shared by the IPTV Live TV page (which calls it after every EPG sync once
Tentacle's address is saved on its Jellyfin Setup tab) and by the YouTube
source, which used to leave this step to the user ("then refresh the guide in
Jellyfin") — the one manual step in an otherwise automatic flow.
"""
import json
import logging
import threading
import time
from datetime import datetime, timedelta

import requests
from services.jellyfin_auth import jf_headers

logger = logging.getLogger(__name__)


class GuideRefreshError(RuntimeError):
    """Jellyfin answered, but could not do what was asked."""


# One refresh at a time: every caller (the dashboard's refresh-guide route,
# the YouTube source) runs in this one process. Two at once both read the
# same provider, both re-created it and both deleted the old one, leaving
# two for good (#274).
_guide_lock = threading.Lock()


def _tentacle_providers(jf_url: str, headers: dict) -> list[dict]:
    """Jellyfin's XMLTV listing providers whose Path points at Tentacle's
    xmltv.xml, in Jellyfin's order."""
    livetv_cfg = requests.get(f"{jf_url}/System/Configuration/livetv",
                              headers=headers, timeout=10).json()
    found = []
    for lp in livetv_cfg.get("ListingProviders") or []:
        if lp.get("Type") != "xmltv":
            continue
        lp_path = (lp.get("Path") or "")
        if "xmltv.xml" not in lp_path.lower():
            logger.info(f"[LiveTV] Skipping non-Tentacle xmltv listing provider (Path={lp_path})")
            continue
        found.append(lp)
    return found


class GuideNotRead(requests.RequestException):
    """Jellyfin couldn't download Tentacle's guide: it keeps the source and
    the guide it had."""


def _guide_read(jf_url: str, headers: dict, provider_id: str) -> bool:
    """Have Jellyfin download the new source's guide now (its lineup list is
    read from the same file, kept for an hour, which the Refresh Guide task
    then uses). False: it couldn't. A few tries: the task that saving the
    source starts may be writing the same file at that moment. A slow failure
    isn't that, and isn't tried again."""
    started = time.monotonic()
    for attempt in range(3):
        if attempt:
            if time.monotonic() - started > 30:
                break
            time.sleep(5)
        try:
            r = requests.get(f"{jf_url}/LiveTv/ListingProviders/Lineups", headers=headers,
                             params={"Id": provider_id, "Type": "xmltv"}, timeout=(10, 120))
        except requests.RequestException as e:
            logger.info(f"[LiveTV] Jellyfin didn't say whether it could read the guide: {type(e).__name__}")
            continue
        if r.status_code < 500:
            return True     # read, or a Jellyfin that can't be asked this way: as before
    return False


def _recreate(jf_url: str, headers: dict, path: str, same: list[dict]) -> None:
    """Re-create the listing provider for one Path from its first copy, then
    delete every other copy of that Path. Jellyfin 10.11 can save the provider
    and still answer 500 (it saves its config, then queueing RefreshGuide can
    throw), so whether it was created is read from its config, not the reply."""
    old_ids = {lp.get("Id") for lp in same}
    lp_new = {k: v for k, v in same[0].items() if k != "Id"}
    resp, error = None, None
    try:
        resp = requests.post(f"{jf_url}/LiveTv/ListingProviders", headers=headers,
                             json=lp_new, timeout=15)
    except requests.RequestException as e:
        error = e
    after = [lp for lp in _tentacle_providers(jf_url, headers) if lp.get("Path") == path]
    created = [lp for lp in after if lp.get("Id") not in old_ids]
    if not created:
        # Nothing was saved: the old provider(s) stay, so Jellyfin is never
        # left without one, and the caller hears why.
        if error is not None:
            raise error
        resp.raise_for_status()
        logger.warning("[LiveTV] Jellyfin accepted the listing provider but saved no new one")
        return
    reply_id = None
    if resp is not None and resp.ok:
        try:
            reply_id = resp.json().get("Id")
        except ValueError:
            pass
    keep = next((lp for lp in created if lp.get("Id") == reply_id), created[-1])
    saved_anyway = "" if resp is not None and resp.ok else " (Jellyfin saved it, then answered with an error)"
    logger.info(f"[LiveTV] Re-created Tentacle XMLTV listing provider as {keep.get('Id')}{saved_anyway}")
    if not _guide_read(jf_url, headers, keep["Id"]):
        # With only a source it can't read, Jellyfin's next refresh empties the
        # guide and deletes every timer. The old source still has its guide.
        for lp in created:
            requests.delete(f"{jf_url}/LiveTv/ListingProviders", params={"Id": lp["Id"]},
                            headers=headers, timeout=10)
        raise GuideNotRead("Jellyfin could not read Tentacle's guide; it keeps the guide it has")
    for lp in after:
        if lp.get("Id") and lp.get("Id") != keep.get("Id"):
            requests.delete(f"{jf_url}/LiveTv/ListingProviders", params={"Id": lp["Id"]},
                            headers=headers, timeout=10)
            logger.info(f"[LiveTV] Deleted old Tentacle XMLTV listing provider {lp['Id']}")


def refresh_jellyfin_guide(jf_url: str, jf_key: str, then_tag: bool = False) -> None:
    """Re-create Tentacle's XMLTV listing provider, then run RefreshGuide.

    Two steps because of a Jellyfin quirk: re-POSTing a listing provider with
    the same Id does NOT map newly appeared channels to their guide data. It
    has to be recreated. Safeguards on that:
      1. Only listing providers whose Path points at Tentacle's own xmltv.xml
         are touched — never an unrelated xmltv provider.
      2. The new one is created and confirmed (in Jellyfin's config) BEFORE
         the old one is deleted, so a failed recreate cannot leave Jellyfin
         with no listing provider.
      3. One provider per Path is kept: copies left by an earlier failure are
         deleted, not re-created, and refreshes never overlap (#274).

    then_tag: afterwards, have services/livetv_tuners.py tag the channels
    the refresh creates (which person may see them) once it is done.

    Raises requests.RequestException if Jellyfin cannot be reached, and
    GuideRefreshError if it has no RefreshGuide task.
    """
    headers = {**jf_headers(jf_key), "Content-Type": "application/json"}

    with _guide_lock:
        by_path: dict[str, list[dict]] = {}
        for lp in _tentacle_providers(jf_url, headers):
            by_path.setdefault(lp.get("Path") or "", []).append(lp)
        for path, same in by_path.items():
            _recreate(jf_url, headers, path, same)

        tasks = requests.get(f"{jf_url}/ScheduledTasks", headers=headers, timeout=10).json()
        guide_task = next((t for t in tasks if t.get("Key") == "RefreshGuide"), None)
        if not guide_task:
            raise GuideRefreshError("RefreshGuide task not found in Jellyfin")
        resp = requests.post(f"{jf_url}/ScheduledTasks/Running/{guide_task['Id']}",
                             headers=headers, timeout=10)
        resp.raise_for_status()

    # Recording rules book from Jellyfin's guide: look again once the
    # refresh has had time to finish (services/recording_rules/book.py).
    try:
        from services.recording_rules import book
        book.request_scan(delay=600)
    except Exception as e:   # never cost the refresh
        logger.debug(f"[Recordings] rescan after the guide refresh not set: {e}")

    if then_tag:
        # Channels the refresh creates get their tuner's tag (who may see
        # them) as soon as it is done: services/livetv_tuners.py.
        from services.livetv_tuners import schedule_sync
        schedule_sync("guide refreshed")


# ── A guide Jellyfin lost ───────────────────────────────────────────────────
# A Jellyfin guide refresh that can't read Tentacle's guide (Tentacle was being
# updated or restarted at that moment; after a restart of Jellyfin, any one
# source that doesn't answer) still "completes": the guide is empty and every
# timer whose programme is gone is deleted (#1188). Tentacle had the guide all
# along, but nothing asked Jellyfin to read it again until the next nightly or
# morning refresh, and a rule's game in between stayed "not in Jellyfin's guide
# yet". Only a guide seen whole before counts as lost: a Jellyfin that never
# takes Tentacle's guide isn't asked over and over.

_SEEN_KEY = "jellyfin_guide_seen"   # {"whole": bool, "tries": n, "at": UTC of the last try}
_SAMPLE = 40
_MAX_TRIES = 5                      # 1, 2, 3, 4 h apart: another guide source may still be down


def _on_now(db) -> list:
    """Jellyfin ids of up to _SAMPLE lineup channels, spread over the lineup,
    that have a programme on now in Tentacle's guide."""
    from models.database import EPGProgram, LiveChannel
    from services import livetv_lineups as L
    from services import livetv_tuners as T
    url = T.all_tuner_url(db)
    if not url:
        return []
    now = datetime.utcnow()
    on = {r[0] for r in db.query(EPGProgram.channel_id).filter(
        EPGProgram.start <= now, EPGProgram.stop > now).distinct()}
    if not on:
        return []
    rows = {c.id: c.guide_epg_id for c in db.query(LiveChannel).filter(LiveChannel.enabled == True)}  # noqa: E712

    def guide_of(e):        # a folded network's ("n18") is the channel it plays
        cid = e.get("channel_id") or (e["key"][1:] if e["key"][:1] == "c" else None)
        return rows.get(int(cid)) if str(cid or "").isdigit() else None
    entries = [e for e in L.lineup(db) if guide_of(e) in on]
    step = max(1, len(entries) // _SAMPLE)
    return list(L.item_ids_for(url, entries[::step][:_SAMPLE]))


def refresh_if_lost(db) -> bool:
    """Have Jellyfin read the guide again when it had it and has lost it.
    One small request (what is on now on a few channels); with the guide there,
    that is all. True when a refresh was started."""
    from models.database import get_setting, set_setting
    from services import livetv_tuners as T
    jf = T.jellyfin_for(db)
    ids = _on_now(db) if jf is not None else []
    if not ids:
        return False
    try:
        seen = json.loads(get_setting(db, _SEEN_KEY, "") or "{}")
    except ValueError:
        seen = {}
    got = (jf.get("/LiveTv/Programs", channelIds=",".join(ids), isAiring="true", enableImages="false",
                  enableTotalRecordCount="false", limit=_SAMPLE * 3) or {}).get("Items") or []
    have = len({p.get("ChannelId") for p in got})

    def keep(state: dict) -> None:
        if state != seen:
            set_setting(db, _SEEN_KEY, json.dumps(state))
            db.commit()

    if have * 2 >= len(ids):
        keep({"whole": True})
        return False
    # Not "none": another guide source's channels may still have theirs.
    if have * 10 > len(ids) or not seen.get("whole"):
        return False
    tries, now = int(seen.get("tries") or 0), datetime.utcnow()
    if tries >= _MAX_TRIES or (tries and now - datetime.fromisoformat(seen["at"]) < timedelta(hours=tries)):
        return False
    if (T._guide_task(jf) or {}).get("State") != "Idle":
        return False        # it is reading it now: the next check sees
    keep({"whole": True, "tries": tries + 1, "at": now.isoformat(timespec="seconds")})
    logger.warning(f"[LiveTV] Jellyfin lost its guide ({have} of {len(ids)} channels have a programme now, "
                   f"Tentacle's guide has all): it is asked to read it again")
    refresh_jellyfin_guide(jf.url, jf.key, then_tag=True)
    return True
