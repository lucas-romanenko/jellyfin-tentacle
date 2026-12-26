"""Forget people whose Jellyfin account was deleted.

Jellyfin's DELETE /Users/{id} signs the person out everywhere and removes the
playlists they own (Jellyfin.Api UserController.DeleteUser, 10.11). Tentacle's
side stayed: their row, playlist settings, home layout, requests,
notifications, music imports, Live TV lists and files, and the nightly kept
rebuilding playlists for an account that no longer exists. People is the
admin's view of Jellyfin's accounts, so whoever Jellyfin no longer has is
forgotten when People is opened and in the nightly sync.

Never forgotten: the owner (the first Tentacle user) and the account
Tentacle reads Jellyfin as (`jellyfin_user_id`), and nobody at all when
Jellyfin's list is empty or unreadable.
"""
import logging
import shutil
from pathlib import Path

from sqlalchemy.orm import Session

from models.database import (
    AutoPlaylistToggle, DownloadHistory, DownloadRequest, HomeRowOrder, ListSubscription, LiveUserChannel,
    LiveUserLineup, MediaRequest, Movie, MusicImport, Notification, Series, TagRule, TentacleUser, YouTubeFollow,
    get_setting, log_activity,
)
from services import livetv_lineups as L

logger = logging.getLogger(__name__)

HOME_CONFIG_DIR = Path("/data/home-configs")
PER_PERSON = (TagRule, HomeRowOrder, AutoPlaylistToggle, Notification, DownloadRequest, DownloadHistory,
              MediaRequest, MusicImport)


def gone(db: Session, jf_users: list) -> list:
    """The Tentacle rows whose Jellyfin account is gone."""
    present = {L.norm_user_id(u.get("Id") or "") for u in (jf_users or [])}
    present.discard("")
    if not present:
        return []
    owner = db.query(TentacleUser).order_by(TentacleUser.id).first()
    reader = L.norm_user_id(get_setting(db, "jellyfin_user_id", "") or "")
    return [r for r in db.query(TentacleUser).order_by(TentacleUser.id).all()
            if r.jellyfin_user_id not in present
            and r.id != owner.id and r.jellyfin_user_id != reader]


def forget_gone(db: Session, jf_users: list) -> list:
    """Forget everyone Jellyfin no longer has. Returns their names."""
    names = []
    for row in gone(db, jf_users):
        try:
            names.append(forget(db, row))
        except Exception as e:
            db.rollback()
            logger.warning(f"[People] Could not forget {row.display_name} ({row.jellyfin_user_id}): {e}")
    if names:
        from services import live_updates
        live_updates.changed("people", admins=True)
        live_updates.changed("requests", admins=True, clients=True)
    return names


def _remove_unfollowed(db: Session, channel_ids: list) -> None:
    """Their YouTube channels nobody else follows go, as when the last
    follower leaves (routers/youtube.remove_channel)."""
    from models.database import YouTubeChannel
    from routers.youtube import remove_channel
    from services.youtube.follows import follower_ids
    for cid in channel_ids:
        channel = db.query(YouTubeChannel).filter(YouTubeChannel.id == cid).first()
        if channel and not follower_ids(db, cid):
            try:
                remove_channel(db, channel)
            except Exception as e:
                db.rollback()
                logger.warning(f"[People] Could not remove YouTube channel {cid} nobody follows now: {e}")


def _let_go_of_tags(db: Session, row: TentacleUser) -> dict:
    """Their lists' and rules' tags and "<name>'s Downloads" stay known as
    Tentacle's, so the nightly refresh takes them off the titles, as when a
    list or rule is deleted. The Downloads one comes off now: a new person
    with this name would find these titles in their own My Downloads.
    Returns the titles changed, for the Jellyfin push. Does not commit."""
    from services.tagger import downloads_tag, retire_tag, set_row_tags, tentacle_owned_tags
    changed = {"Movie": set(), "Series": set()}
    tags = {t for (t,) in db.query(ListSubscription.tag).filter(ListSubscription.user_id == row.id)}
    tags |= {t for (t,) in db.query(TagRule.output_tag).filter(TagRule.user_id == row.id)}
    mine = downloads_tag(row.display_name)
    if not db.query(TentacleUser.id).filter(TentacleUser.display_name == row.display_name,
                                            TentacleUser.id != row.id).first():
        tags.add(mine)
    for tag in sorted(t for t in tags if t):
        retire_tag(db, tag)
        db.flush()
    if mine not in tags:
        return changed
    owned = tentacle_owned_tags(db)
    for request_type, media_type, model in (("movie", "Movie", Movie), ("series", "Series", Series)):
        asked = {t for (t,) in db.query(DownloadRequest.tmdb_id).filter(
            DownloadRequest.user_id == row.id, DownloadRequest.media_type == request_type)}
        for title in (db.query(model).filter(model.tmdb_id.in_(asked)) if asked else ()):
            if mine in (title.tags or []):
                try:
                    set_row_tags(title, [t for t in title.tags if t != mine], owned)
                except Exception as e:    # the row is right; the next scan rewrites the NFO
                    logger.warning(f"[People] Could not rewrite the NFO of '{title.title}': {e}")
                changed[media_type].add(title.tmdb_id)
    return changed


def forget(db: Session, row: TentacleUser) -> str:
    """Remove one person's Tentacle data: rows, files, caches, the defaults
    that named them."""
    from services import family as F
    from services import smartlists as S

    uid, name, pk = row.jellyfin_user_id, row.display_name, row.id
    pending = [rid for (rid,) in db.query(MediaRequest.id).filter(MediaRequest.user_id == pk,
                                                                  MediaRequest.status == "pending")]
    untagged = _let_go_of_tags(db, row)
    for sub in db.query(ListSubscription).filter(ListSubscription.user_id == pk).all():
        db.delete(sub)     # its cached list items go with it
    for model in PER_PERSON:
        db.query(model).filter(model.user_id == pk).delete(synchronize_session=False)
    for model in (LiveUserLineup, LiveUserChannel):
        db.query(model).filter(model.jellyfin_user_id == uid).delete(synchronize_session=False)
    left = [f.channel_fk for f in db.query(YouTubeFollow).filter(YouTubeFollow.jellyfin_user_id == uid).all()]
    db.query(YouTubeFollow).filter(YouTubeFollow.jellyfin_user_id == uid).delete(synchronize_session=False)
    db.delete(row)
    db.commit()
    _remove_unfollowed(db, left)
    from services import approvals
    for rid in pending:      # the admins' "asked for this": nothing left to answer
        approvals._answered(db, rid)
    if untagged["Movie"] or untagged["Series"]:
        from routers.lists import _follow_list_change
        _follow_list_change(db, set(), untagged)

    d = F.defaults(db)
    if pk in (d["home_from"], d["channels_from"]):
        F.save_defaults(db, None if d["home_from"] == pk else d["home_from"],
                        None if d["channels_from"] == pk else d["channels_from"])

    smartlists = Path(get_setting(db, "smartlists_path", "/data/smartlists")) / uid
    if len(uid) == 32 and smartlists.is_dir():
        shutil.rmtree(smartlists, ignore_errors=True)
    home = HOME_CONFIG_DIR / f"{uid}.json"
    home.unlink(missing_ok=True)
    if len(uid) == 32 and (HOME_CONFIG_DIR / "backups").is_dir():
        for b in (HOME_CONFIG_DIR / "backups").glob(f"{uid}-*.json"):
            b.unlink(missing_ok=True)

    F.forget_visible(uid)
    with S._home_version_lock:
        S._home_versions.pop(pk, None)
    try:
        from routers import auth
        auth._token_profiles.pop(uid, None)
    except Exception:
        pass

    logger.info(f"[People] {name} ({uid}) is no longer in Jellyfin: forgot their Tentacle data")
    log_activity(db, "person_removed", f"{name} was removed from Jellyfin, so Tentacle forgot them too",
                 {"jellyfin_user_id": uid})
    return name
