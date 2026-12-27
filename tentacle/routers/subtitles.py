"""Subtitles & skipping: each person's choices, the household's starting
points (admins), and the subtitles Tentacle gets ready (services/subtitles.py)."""
import asyncio
import logging
import os
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from models.database import SubtitleFile, SubtitleJob, TentacleUser, get_db
from routers.auth import get_user_from_request, require_admin
from services import live_updates, subtitles, watch_prefs

logger = logging.getLogger(__name__)
router = APIRouter()

# How long the plugin's request for a subtitle that isn't ready waits here
# (Jellyfin's player waits on it; the plugin tells the person meanwhile).
WAIT_SECONDS = 20 * 60


class _Prefs(BaseModel):
    subtitle_languages: Optional[List[str]] = None
    subtitle_mode: Optional[str] = None
    skip_intro: Optional[str] = None
    skip_credits: Optional[str] = None
    skip_ads: Optional[str] = None
    audio_language: Optional[str] = None


def _set(body: _Prefs) -> dict:
    return {k: v for k, v in body.model_dump().items() if v is not None}


def _answer(db, user: TentacleUser) -> dict:
    return {**watch_prefs.for_person(db, user), "kid": bool(user.kids_level),
            "languages": [{"code": c, "name": n, "own_name": o} for c, n, o in watch_prefs.LANGUAGES]}


def _versions_wanted(db) -> tuple:
    """What the household's film versions depend on: everyone's "Films in",
    and the household's own language (its first subtitle language)."""
    from services.dub_versions import wanted_languages
    return wanted_languages(db), watch_prefs.defaults(db)["subtitle_languages"][0]


def _versions_follow(db, before: tuple) -> None:
    """The household's film languages changed: films get (or lose) those
    versions now, in the background, not at tonight's sync (#957)."""
    if _versions_wanted(db) != before:
        from services.dub_versions import refresh_soon
        refresh_soon()


def _tell(user: TentacleUser) -> None:
    """Their open apps pick the change up (the plugin's menus, the TV app, Jellyfin Web)."""
    live_updates.changed("watch", user_ids=[user.id], clients=True)


@router.get("/api/watch/prefs")
def my_prefs(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    return _answer(db, user)


@router.put("/api/watch/prefs")
async def save_my_prefs(body: _Prefs, db: Session = Depends(get_db),
                        user: TentacleUser = Depends(get_user_from_request)):
    before = _versions_wanted(db)
    try:
        watch_prefs.save_person(db, user, _set(body))
    except ValueError as e:
        raise HTTPException(400, str(e))
    _versions_follow(db, before)
    await asyncio.to_thread(watch_prefs.sync_to_jellyfin, db, user)
    _tell(user)
    return _answer(db, user)


@router.post("/api/watch/prefs/reset")
async def reset_my_prefs(db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    before = _versions_wanted(db)
    watch_prefs.reset_person(db, user)
    _versions_follow(db, before)
    await asyncio.to_thread(watch_prefs.sync_to_jellyfin, db, user, True)
    _tell(user)
    return _answer(db, user)


class _Defaults(BaseModel):
    grownups: Optional[_Prefs] = None
    kids: Optional[_Prefs] = None


@router.get("/api/watch/defaults", dependencies=[Depends(require_admin)])
def get_defaults(db: Session = Depends(get_db)):
    return {"grownups": watch_prefs.defaults(db), "kids": watch_prefs.defaults(db, kids=True),
            "languages": [{"code": c, "name": n, "own_name": o} for c, n, o in watch_prefs.LANGUAGES]}


@router.put("/api/watch/defaults", dependencies=[Depends(require_admin)])
async def save_defaults(body: _Defaults, db: Session = Depends(get_db)):
    before = _versions_wanted(db)
    try:
        if body.grownups is not None:
            watch_prefs.save_defaults(db, _set(body.grownups))
        if body.kids is not None:
            watch_prefs.save_defaults(db, _set(body.kids), kids=True)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _versions_follow(db, before)
    # Everyone who never chose follows the starting point.
    await asyncio.to_thread(watch_prefs.sync_everyone, db)
    live_updates.changed("watch", everyone=True, clients=True)
    return get_defaults(db)


# ── the subtitles themselves ────────────────────────────────────────────────

async def _theirs(db, user: TentacleUser, item_id: str) -> str:
    """The item id, when Jellyfin shows this title to the caller; 404
    otherwise (#1004: never another person's title first in line, or the
    subtitle site's quota spent on it)."""
    try:
        ok = await asyncio.to_thread(subtitles.visible_to, db, user, item_id)
    except Exception as e:
        logger.info(f"[Subtitles] {item_id}: Jellyfin not asked about it ({type(e).__name__})")
        raise HTTPException(503, "Jellyfin didn't answer; try again")
    if not ok:
        raise HTTPException(404, "No such title")
    return item_id.replace("-", "").lower()


@router.post("/api/subtitles/playing/{item_id}")
async def playing(item_id: str, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    """The plugin: someone started this title (its season's next episodes follow)."""
    await _theirs(db, user, item_id)
    try:
        n = await asyncio.to_thread(subtitles.on_play, db, item_id, user)
    except Exception as e:
        logger.info(f"[Subtitles] {item_id} not queued: {type(e).__name__}")
        n = 0
    return {"queued": n}


@router.get("/api/subtitles/{item_id}/status")
async def status(item_id: str, db: Session = Depends(get_db), user: TentacleUser = Depends(get_user_from_request)):
    return subtitles.status(db, await _theirs(db, user, item_id))


@router.get("/api/subtitles/{item_id}/embedded")
async def embedded_tracks(item_id: str, wait: int = 0, want: str = "", db: Session = Depends(get_db),
                          user: TentacleUser = Depends(get_user_from_request)):
    """The plugin, when Jellyfin is asked for a title's embedded subtitle it
    doesn't have: which of its tracks (stream indexes) Tentacle has a copy
    of. A title not read yet, still being read, or read before the household
    added a language goes first in line and is waited for (at most `wait`
    seconds), unless every track asked for (`want`, the plugin's list of
    the tracks someone picked) is already among the copies: then the copies
    answer at once and a language added since is read in the background."""
    item_id = await _theirs(db, user, item_id)

    def tracks():
        return sorted(int(f.source_ref) for f in db.query(SubtitleFile).filter(
            SubtitleFile.jellyfin_item_id == item_id, SubtitleFile.source == "embedded").all()
            if (f.source_ref or "").isdigit() and os.path.exists(f.path))
    have = tracks()
    job = db.query(SubtitleJob).filter(SubtitleJob.jellyfin_item_id == item_id).first()
    asked = {int(i) for i in want.split(",") if i.strip().isascii() and i.strip().isdigit()}
    covered = job is not None and set(subtitles._codes(job.languages)) >= set(watch_prefs.household_languages(db))
    reading = job is not None and job.state in ("queued", "running")
    if asked:
        # The plugin says what was picked: waited for only when it isn't
        # among the copies and the title is being read or not read for
        # every household language yet.
        hold = not asked <= set(have) and (reading or not covered)
    else:
        # Not said (an older plugin, a background extraction): as before,
        # copies of a title read once answer unless it is being read now.
        hold = reading
    if not have or job is None or not job.languages or hold:
        # First in line and waited for, so Jellyfin never reads the whole
        # stream itself for a track Tentacle is about to have.
        job = await subtitles.wait_for(db, item_id, min(max(wait, 0), WAIT_SECONDS))
        db.expire_all()
        have = tracks()
    elif job is not None and job.state == "done" and not covered:
        # What was picked is here and answers now; a language added since
        # is read behind what people watch (a re-read that failed isn't
        # put back in line from here on every pick).
        subtitles.queue(db, item_id, subtitles.WATCHING)
    return {"state": job.state if job else "none", "tracks": have}


@router.get("/api/subtitles/{item_id}/stream/{index}.srt")
async def embedded(item_id: str, index: int, wait: int = 0, db: Session = Depends(get_db),
                   user: TentacleUser = Depends(get_user_from_request)):
    """The plugin, when Jellyfin is asked for an embedded subtitle of a
    title: Tentacle's copy of that track, first in line if it isn't ready
    (waiting up to `wait` seconds). 404 when the title has no such text track
    in the household's languages, 503 while it is still being read."""
    item_id = await _theirs(db, user, item_id)

    def found():
        return (db.query(SubtitleFile).filter(SubtitleFile.jellyfin_item_id == item_id,
                                              SubtitleFile.source == "embedded",
                                              SubtitleFile.source_ref == str(index)).first())
    row = found()
    if row is None:
        job = await subtitles.wait_for(db, item_id, min(max(wait, 0), WAIT_SECONDS))
        db.expire_all()
        row = found()
        if row is None:
            if job is not None and job.state in ("queued", "running"):
                raise HTTPException(503, "Still reading this title's subtitles")
            raise HTTPException(404, "Tentacle has no copy of that subtitle track")
    try:
        text = await asyncio.to_thread(lambda: open(row.path, "rb").read())
    except OSError:
        db.delete(row)
        db.commit()
        raise HTTPException(404, "That subtitle file is gone")
    return Response(content=text, media_type="application/x-subrip")


class _Another(BaseModel):
    language: str


@router.post("/api/subtitles/{item_id}/another")
async def another(item_id: str, body: _Another, db: Session = Depends(get_db),
                  user: TentacleUser = Depends(get_user_from_request)):
    """"Subtitles wrong? Get another": the next one from the subtitle site,
    lined up with the sound. Answers when it is in place (or there is none)."""
    lang = watch_prefs.normalize(body.language)
    if not lang:
        raise HTTPException(400, "Which language?")
    item_id = await _theirs(db, user, item_id)
    result = await subtitles.get_another(db, item_id, lang)
    if result is None:
        raise HTTPException(404, f"No other {watch_prefs.name(lang)} subtitles were found for this title.")
    live_updates.changed("watch", user_ids=[user.id], clients=True)
    return {"done": result}


@router.get("/api/subtitles/queue", dependencies=[Depends(require_admin)])
def queue_list(db: Session = Depends(get_db)):
    rows = (db.query(SubtitleJob).order_by(SubtitleJob.state.desc(), SubtitleJob.priority, SubtitleJob.queued_at)
            .limit(200).all())
    return [{"item_id": j.jellyfin_item_id, "name": j.name, "state": j.state, "priority": j.priority,
             "method": j.method, "error": j.error, "languages": j.languages,
             "finished_at": j.finished_at.isoformat() if j.finished_at else None} for j in rows]


# ── Skip intro / Skip credits (services/segments.py) ────────────────────────

@router.post("/api/segments/opened/{item_id}")
async def segments_opened(item_id: str, db: Session = Depends(get_db),
                          user: TentacleUser = Depends(get_user_from_request)):
    """The plugin: someone opened this show's, season's or episode's page.
    The episode they'd play next is read ahead, below every play
    (services/segments.py read_ahead), so Skip intro is there when they press play."""
    from services import segments
    try:
        n = await asyncio.to_thread(segments.read_ahead, db, user.jellyfin_user_id, item_id)
    except Exception as e:
        logger.info(f"[Skip] {item_id}: not read ahead ({type(e).__name__})")
        raise HTTPException(503, "Jellyfin didn't answer; try again")   # the plugin tells it again on the next open
    return {"queued": n}


@router.get("/api/segments/{item_id}")
def segments_for(item_id: str, db: Session = Depends(get_db)):
    """The plugin's media segment provider (Jellyfin calls it with no person
    behind it): where this item's intro and end credits are, and a Live TV
    recording's ad breaks (services/ad_breaks.py). Times only."""
    from services import ad_breaks, segments
    return {"segments": segments.for_item(db, item_id) + ad_breaks.for_item(db, item_id)}
