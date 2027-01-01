"""
Tentacle - Auth Router
Handles user authentication via Jellyfin, session management, and user listing.
"""

import logging
import threading
import time
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
import requests
from services.jellyfin_auth import jf_headers

from models.database import (
    get_db, TentacleUser, get_setting, set_setting,
    migrate_orphaned_data_to_user,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

COOKIE_NAME = "tentacle_session"
COOKIE_MAX_AGE = 30 * 24 * 60 * 60  # 30 days

# Cache mapping a Jellyfin access token → (normalized_jellyfin_user_id, expiry).
# The ?api_key= auth path resolves the token's owner from Jellyfin once and then
# trusts it for a short window, avoiding a /Users/Me round-trip on every request.
_token_cache: dict[str, tuple[str, float]] = {}
_TOKEN_CACHE_TTL = 300  # 5 minutes
# What /Users/Me said about each verified token owner (name, admin flag), so a
# Jellyfin user who has never opened the dashboard can be given a Tentacle row
# on their first plugin call instead of being refused.
_token_profiles: dict[str, dict] = {}

# Creating a user's Tentacle row is create-if-missing, and a new user's first
# page load fires several requests at once (the plugin's Sections, Toolbar,
# Hero, HeroConfig; the TV app's rows). Each saw no row, each inserted one, and
# all but the first failed on the unique jellyfin_user_id with a 500 (#212).
# So rows are created one at a time, and looked for again under the lock. It
# also makes "is this the first user?" a question only one login asks at once.
# The IntegrityError fallbacks cover what a lock in one process cannot.
_user_create_lock = threading.Lock()


def _user_row(db: Session, jellyfin_user_id: str) -> Optional[TentacleUser]:
    return db.query(TentacleUser).filter(TentacleUser.jellyfin_user_id == jellyfin_user_id).first()


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _build_playlists_for_new_user(user_id: int) -> None:
    """Create a just-created user's playlists in the background."""
    import threading

    def _run():
        from models.database import SessionLocal
        from services.smartlists import (
            _notify_jellyfin_plugin, bump_playlist_version, refresh_smartlist_playlists,
            sync_smartlists, write_home_config,
        )
        from models.database import TentacleUser
        from services.youtube import follows
        db = SessionLocal()
        try:
            # Someone made in Jellyfin sees nobody's YouTube channels (the
            # plugin blocks them too, at once); they add their own.
            row = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
            if row:
                follows.apply_person(db, row.jellyfin_user_id)
            sync_smartlists(db, user_id=user_id)
            refresh_smartlist_playlists(db, user_id=user_id)
            write_home_config(db, user_id=user_id)
            bump_playlist_version()
            _notify_jellyfin_plugin(db)
            logger.info(f"Built playlists for new user {user_id}")
        except Exception as e:
            logger.warning(f"Could not build playlists for new user {user_id}: {e}")
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name=f"new-user-playlists-{user_id}").start()


def follow_user_rename(db: Session, user_id: int, old_name: str, new_name: str) -> None:
    """Carry a user renamed in Jellyfin over to their new name (#454): their
    requested titles get the new "<name>'s Downloads" (rows, NFOs, Jellyfin),
    then the playlist sync renames their Downloads playlist in place, and the
    home config follows it by id."""
    from services.jellyfin import JellyfinService, sync_owned_tags
    from services.smartlists import (
        _notify_jellyfin_plugin, bump_playlist_version, sync_smartlists, write_home_config,
    )
    from services.tagger import move_downloads_tag
    changed = move_downloads_tag(db, user_id, old_name, new_name)
    db.commit()
    jf_url = get_setting(db, "jellyfin_url")
    jf_key = get_setting(db, "jellyfin_api_key")
    if jf_url and jf_key and (changed["Movie"] or changed["Series"]):
        # Before the playlist is touched, so it has the new tag to match.
        jf = JellyfinService(jf_url, jf_key, get_setting(db, "jellyfin_user_id", ""))
        counts = sync_owned_tags(db, jf, "Rename", only=changed)
        logger.info(f"Moved {old_name}'s Downloads to {new_name}'s on {counts['written']} Jellyfin items "
                    f"({counts['errors']} failed, {counts['not_found']} not in Jellyfin)")
    sync_smartlists(db, user_id=user_id)
    write_home_config(db, user_id=user_id)
    bump_playlist_version()
    _notify_jellyfin_plugin(db)


def _follow_user_rename(user_id: int, old_name: str, new_name: str) -> None:
    """follow_user_rename() in the background, off the sign-in."""
    def _run():
        from models.database import SessionLocal
        db = SessionLocal()
        try:
            follow_user_rename(db, user_id, old_name, new_name)
            logger.info(f"User {user_id} renamed from '{old_name}' to '{new_name}': playlists updated")
        except Exception as e:
            # The nightly sync does the same: its scans retag the titles and
            # the playlist sync renames the playlist.
            logger.warning(f"Could not follow the rename of user {user_id} to '{new_name}': {e}")
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name=f"user-rename-{user_id}").start()


def _get_session_secret(db: Session) -> str:
    return get_setting(db, "session_secret", "fallback-secret-change-me")


def _sign_session(user_id: int, secret: str, version: int = 0,
                  issued_at: Optional[int] = None) -> str:
    """Signed session token: user_id.issued_at.version.signature.

    The issue time lets the server enforce the cookie lifetime itself (a
    browser's max-age is only advice, and a copied cookie has none), and the
    version lets logout revoke tokens already handed out.
    """
    import hmac, hashlib
    issued_at = int(time.time()) if issued_at is None else int(issued_at)
    msg = f"{user_id}.{issued_at}.{version}"
    sig = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}.{sig}"


def _verify_session(token: str, secret: str) -> Optional[tuple]:
    """(user_id, issued_at, version) for a validly signed token, else None.

    Tokens in the old two-part format are refused: they carry no issue time,
    so there is no way to tell a fresh one from one copied a year ago. Their
    owners log in once more.
    """
    import hmac, hashlib
    if not token or token.count(".") != 3:
        return None
    try:
        msg, sig = token.rsplit(".", 1)
        expected = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        uid, iat, ver = (int(x) for x in msg.split("."))
        return uid, iat, ver
    except (ValueError, TypeError):
        return None


def _issue_session(db: Session, user: TentacleUser) -> str:
    return _sign_session(user.id, _get_session_secret(db), user.session_version or 0)


# How long a session trusts the admin / disabled state it last saw in Jellyfin.
_SESSION_RECHECK_SECONDS = 300
# After an answer that could not be used, ask Jellyfin again this much later.
_SESSION_RETRY_SECONDS = 60
# jellyfin_user_id -> monotonic time of the last good check (or the time that
# puts the next check _SESSION_RETRY_SECONDS away)
_session_checks: dict = {}
_session_checks_lock = threading.Lock()


def _refresh_from_jellyfin(db: Session, user: TentacleUser) -> bool:
    """Re-read the user's Jellyfin account at most every few minutes.

    False when Jellyfin says the account is gone or disabled. The admin flag is
    copied across either way, so rights removed in Jellyfin's dashboard are
    removed here too rather than lasting until the next login. When Jellyfin
    cannot be asked (down, no API key) the last known state stands: locking
    every user out of Tentacle because Jellyfin is restarting would be worse,
    and nothing Tentacle does needs Jellyfin to be up to be refused.
    """
    now = time.monotonic()
    with _session_checks_lock:
        last = _session_checks.get(user.jellyfin_user_id)
        if last is not None and now - last < _SESSION_RECHECK_SECONDS:
            return True
        # Until this check has an answer, and after one that can't be used
        # (Jellyfin down, timing out, an error status, a body that isn't a
        # user), ask again in a minute: the last known state stands meanwhile.
        # Every request used to ask for itself, up to the 5 s timeout each.
        # A good answer, a 404 or a disabled account replace this below.
        _session_checks[user.jellyfin_user_id] = now - _SESSION_RECHECK_SECONDS + _SESSION_RETRY_SECONDS
    jf_url = get_setting(db, "jellyfin_url")
    jf_key = get_setting(db, "jellyfin_api_key", "")
    if not jf_url or not jf_key:
        return True
    try:
        r = requests.get(f"{jf_url.rstrip('/')}/Users/{user.jellyfin_user_id}",
                         headers=jf_headers(jf_key), timeout=5)
    except requests.RequestException as e:
        logger.warning(f"Could not re-check {user.display_name} with Jellyfin: {e}")
        return True
    if r.status_code == 404:
        _session_checks.pop(user.jellyfin_user_id, None)
        return False
    if r.status_code != 200:
        logger.warning(f"Could not re-check {user.display_name}: Jellyfin answered HTTP {r.status_code}")
        return True
    try:
        body = r.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        # A login page from an SSO proxy, a truncated reply while Jellyfin
        # restarts: as good as "down". Keep the last known state, and don't
        # ask again on every request (ask again in a minute).
        logger.warning(f"Could not re-check {user.display_name}: Jellyfin answered HTTP 200 without a JSON user")
        return True
    policy = body.get("Policy")
    if not isinstance(policy, dict) or not isinstance(policy.get("IsAdministrator"), bool):
        # A JSON object that isn't a user ({"error": ...} from a gateway, a
        # cut or rewritten Policy): read as one, it removed a real admin's
        # rights, and "false" as a string would have granted them.
        logger.warning(f"Could not re-check {user.display_name}: Jellyfin's answer has no readable user policy")
        return True
    if policy.get("IsDisabled") is True:
        _session_checks.pop(user.jellyfin_user_id, None)
        return False
    is_admin = policy["IsAdministrator"]
    if bool(user.is_admin) != is_admin:
        logger.info(f"{user.display_name}: admin {'granted' if is_admin else 'removed'} in Jellyfin")
        user.is_admin = is_admin
        try:
            db.commit()
        except Exception:
            # Not saved (e.g. "database is locked"): ask again on the next
            # request instead of in a minute, so a removed admin isn't kept.
            db.rollback()
            _session_checks.pop(user.jellyfin_user_id, None)
            raise
    with _session_checks_lock:
        # max(): a check that took longer than a newer mark never moves it back.
        _session_checks[user.jellyfin_user_id] = max(now, _session_checks.get(user.jellyfin_user_id, now))
    return True


def _user_from_cookie(request: Request, db: Session) -> Optional[TentacleUser]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    parsed = _verify_session(token, _get_session_secret(db))
    if parsed is None:
        return None
    user_id, issued_at, version = parsed
    if not (0 <= time.time() - issued_at <= COOKIE_MAX_AGE):
        return None
    user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
    if not user or version != (user.session_version or 0):
        return None
    if not _refresh_from_jellyfin(db, user):
        return None
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> TentacleUser:
    """Extract authenticated user from session cookie. Raises 401 if not logged in."""
    if not request.cookies.get(COOKIE_NAME):
        raise HTTPException(401, "Not authenticated")
    user = _user_from_cookie(request, db)
    if user is None:
        raise HTTPException(401, "Invalid session")
    return user


def get_current_user_optional(request: Request, db: Session = Depends(get_db)) -> Optional[TentacleUser]:
    """Get current user or None (no 401). For endpoints that support both cookie and query param auth."""
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None


def _resolve_token_user(db: Session, api_key: str) -> Optional[str]:
    """Return the normalized Jellyfin user id that owns `api_key`, or None.

    Calls Jellyfin's user-scoped /Users/Me with the token — only the real owner of
    a valid access token gets a 200 here, so this turns the api_key into proof of
    identity (not an unverified claim). Results are cached for `_TOKEN_CACHE_TTL`
    so high-frequency plugin polling does not hit Jellyfin on every request.
    """
    if not api_key:
        return None
    now = time.time()
    cached = _token_cache.get(api_key)
    if cached and cached[1] > now:
        return cached[0]
    jf_url = get_setting(db, "jellyfin_url")
    if not jf_url:
        return None
    try:
        r = requests.get(
            f"{jf_url.rstrip('/')}/Users/Me",
            headers=jf_headers(api_key),
            timeout=10,
        )
        if r.status_code != 200:
            return None
        profile = r.json() or {}
        token_uid = str(profile.get("Id", "")).replace("-", "")
        if token_uid:
            # Opportunistically prune expired entries to bound memory growth.
            if len(_token_cache) > 512:
                for k, (_, exp) in list(_token_cache.items()):
                    if exp <= now:
                        _token_cache.pop(k, None)
            _token_cache[api_key] = (token_uid, now + _TOKEN_CACHE_TTL)
            _token_profiles[token_uid] = {
                "name": profile.get("Name") or token_uid,
                "is_admin": (profile.get("Policy") or {}).get("IsAdministrator") is True,
                "image_tag": profile.get("PrimaryImageTag"),
            }
            return token_uid
    except Exception as e:
        logger.warning(f"Jellyfin token validation failed: {e}")
    return None


def get_user_from_request(request: Request, db: Session = Depends(get_db)) -> TentacleUser:
    """Get user from session cookie OR from a *verified* ?api_key= access token.

    The userId is only a claim — identity is established by resolving the api_key
    (the caller's Jellyfin access token) to its real owner via Jellyfin. Without a
    valid token, anyone who could reach the backend could impersonate any user or
    admin simply by passing their userId, so a bare userId is never trusted. When
    a userId is also supplied it must match the token's owner. The cookie path
    remains HMAC-verified.
    """
    # Try cookie first (HMAC-signed session)
    try:
        return get_current_user(request, db)
    except HTTPException:
        pass
    # Query-param path: identity comes from the verified Jellyfin access token
    api_key = request.query_params.get("api_key")
    token_uid = _resolve_token_user(db, api_key) if api_key else None
    if token_uid:
        # If a userId was also claimed, it must belong to the same token owner.
        jf_user_id = request.query_params.get("userId")
        if jf_user_id and jf_user_id.replace("-", "") != token_uid:
            raise HTTPException(401, "Not authenticated")
        user = db.query(TentacleUser).filter(TentacleUser.jellyfin_user_id == token_uid).first()
        if user is None:
            user = _provision_plugin_user(db, token_uid)
        if user:
            # Same re-check as the cookie path (#80): the token proves who the
            # caller is, but admin rights removed in Jellyfin — or an account
            # disabled there — must stop working here too, not only in a browser.
            if not _refresh_from_jellyfin(db, user):
                raise HTTPException(401, "Not authenticated")
            return user
    raise HTTPException(401, "Not authenticated")


def _provision_plugin_user(db: Session, token_uid: str) -> Optional[TentacleUser]:
    """Create the Tentacle row for a Jellyfin user the token has just proved.

    Every route the plugin proxies needs a session, and a session needs a
    TentacleUser row — which only the dashboard login used to create. A
    household member who only ever uses Jellyfin therefore got "No results" in
    the Jellyfin search and an empty Discover tab. Their identity is exactly as
    verified as a login (Jellyfin answered /Users/Me for their token), so give
    them the row the login would have, with the admin flag Jellyfin reports.

    Never on an install with no users yet: the first Tentacle login becomes the
    owner and inherits the pre-multi-user data, and that must stay a deliberate
    dashboard login, not whichever TV happened to poll first.
    """
    with _user_create_lock:
        existing = _user_row(db, token_uid)
        if existing is not None:
            return existing     # a request that got here first created it (#212)
        if db.query(TentacleUser).count() == 0:
            return None
        profile = _token_profiles.get(token_uid) or {}
        user = TentacleUser(
            jellyfin_user_id=token_uid,
            display_name=profile.get("name") or token_uid,
            is_admin=bool(profile.get("is_admin", False)),
            profile_image_tag=profile.get("image_tag"),
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            # Created outside this process's lock in the meantime: that row is
            # the user, and whoever made it builds the playlists.
            db.rollback()
            return _user_row(db, token_uid)
        db.refresh(user)
    logger.info(f"Created Tentacle user '{user.display_name}' from a verified Jellyfin token")
    _build_playlists_for_new_user(user.id)
    return user


def require_admin(request: Request, db: Session = Depends(get_db)) -> Optional[TentacleUser]:
    """Require admin role. Allows access in bootstrap mode (no users yet).
    Supports both session cookie and ?userId= query param (for plugin API calls)."""
    # Bootstrap mode: if no users exist, allow unauthenticated access
    if db.query(TentacleUser).count() == 0:
        return None
    user = get_user_from_request(request, db)
    if not user.is_admin:
        raise HTTPException(403, "Admin access required")
    return user


def _has_internal_secret(request: Request, db: Session) -> bool:
    """True if the request carries the shared internal secret (header or ?secret=).

    Used to authenticate trusted server-to-server callers — the Jellyfin plugin's
    delete/plugin-keys calls and Radarr/Sonarr webhooks — which cannot present a
    user session. Constant-time compared against the stored secret.
    """
    import hmac
    provided = request.headers.get("X-Tentacle-Secret") or request.query_params.get("secret")
    if not provided:
        return False
    secret = get_setting(db, "internal_secret", "")
    return bool(secret) and hmac.compare_digest(provided.encode(), secret.encode())


def require_internal_or_admin(request: Request, db: Session = Depends(get_db)):
    """Allow trusted server-to-server callers (valid internal secret) OR an admin.

    Bootstrap mode (no users yet) is allowed so first-run setup is not blocked.
    """
    if db.query(TentacleUser).count() == 0:
        return None
    if _has_internal_secret(request, db):
        return None
    return require_admin(request, db)


# How Tentacle introduces itself to Jellyfin when it signs someone in.
_JF_CLIENT = 'MediaBrowser Client="Tentacle", Device="Server", DeviceId="tentacle", Version="1.0"'


# ─── Models ──────────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    username: str
    password: str = ""


class AppSessionRequest(BaseModel):
    token: str


# ─── Endpoints ───────────────────────────────────────────────────────────────

@router.get("/users")
def get_jellyfin_users(request: Request, db: Session = Depends(get_db)):
    """The sign-in screen: who to show, and whether codes work. No auth required.

    People come from the unauthenticated /Users/Public, which only returns
    accounts Jellyfin itself shows on its login screen (an admin hides or
    shows someone on the People page). The privileged /Users endpoint is NOT
    used here — calling it (with the server API key) over an unauthenticated
    route enumerated every account including admin-hidden ones plus their ids,
    which is exactly the data an attacker needs.

    Names go only to a browser on the home network (services/sign_in.py):
    from the internet the list is empty and people type their name.
    """
    from services import sign_in
    jf_url = get_setting(db, "jellyfin_url")
    if not jf_url:
        raise HTTPException(400, "Jellyfin URL not configured")
    home = sign_in.at_home(request)
    try:
        browser_url = (get_setting(db, "jellyfin_public_url") or "").strip().rstrip("/") or jf_url.rstrip("/")
        r = requests.get(f"{jf_url.rstrip('/')}/Users/Public", timeout=10)
        r.raise_for_status()
        users = r.json() if home else []
        people = [
            {
                "id": u["Id"],
                "name": u["Name"],
                # HasPassword is part of Jellyfin's own public login payload and the
                # picker needs it to decide whether to prompt for a password.
                "has_password": u.get("HasPassword", True),
                "image_tag": u.get("PrimaryImageTag"),
                # The BROWSER loads the avatar from this, so it has to be the address a
                # browser can reach: jellyfin_url is often a docker-internal name.
                "jellyfin_url": browser_url,
            }
            for u in users
        ]
    except Exception as e:
        if db.query(TentacleUser).count() == 0:
            # Nobody has signed in yet, so nobody can open Settings to correct
            # the address: a 400 sends the dashboard back to the setup wizard,
            # whose routes stay open until the first sign-in anyway.
            logger.warning(f"Failed to fetch Jellyfin users before the first sign-in: {e}")
            raise HTTPException(400, "Could not reach Jellyfin at the saved address. "
                                     "Check the address, then continue.")
        logger.error(f"Failed to fetch Jellyfin users: {e}")
        raise HTTPException(502, f"Could not reach Jellyfin ({type(e).__name__})")
    try:
        codes = requests.get(f"{jf_url.rstrip('/')}/QuickConnect/Enabled", timeout=5).json() is True
    except Exception:
        codes = False
    return {"people": people, "at_home": home, "quick_connect": codes}


@router.post("/login")
def login(body: LoginRequest, response: Response, request: Request, db: Session = Depends(get_db)):
    """Authenticate with Jellyfin and create a Tentacle session."""
    jf_url = get_setting(db, "jellyfin_url")
    if not jf_url:
        raise HTTPException(400, "Jellyfin URL not configured")

    # Authenticate via Jellyfin
    try:
        r = requests.post(
            f"{jf_url.rstrip('/')}/Users/AuthenticateByName",
            headers={
                "Authorization": _JF_CLIENT,
                "Content-Type": "application/json",
            },
            json={"Username": body.username, "Pw": body.password},
            timeout=10,
        )
        r.raise_for_status()
    except requests.HTTPError as e:
        # Only Jellyfin's 401 is a refused password. It answers 503 for the
        # first seconds of its startup (the wizard has it restart for the
        # plugin), and an address that isn't Jellyfin answers 404 or 5xx (#392).
        status = e.response.status_code if e.response is not None else None
        if status == 401:
            raise HTTPException(401, "Invalid username or password")
        if status == 503:
            raise HTTPException(503, "Jellyfin is starting up, try again in a moment")
        raise HTTPException(502, f"Jellyfin answered HTTP {status}, check the Jellyfin address")
    except Exception as e:
        logger.error(f"Login: could not reach Jellyfin: {e}")
        raise HTTPException(502, f"Could not reach Jellyfin ({type(e).__name__})")

    return _finish_sign_in(r.json(), response, request, db)


def _finish_sign_in(data: dict, response: Response, request: Request, db: Session) -> dict:
    """Make or update the Tentacle user Jellyfin just authenticated (by
    password or Quick Connect code) and give the browser its session."""
    jf_user_id = data["User"]["Id"]
    jf_user_name = data["User"]["Name"]
    jf_image_tag = data["User"].get("PrimaryImageTag")
    jf_is_admin = (data["User"].get("Policy") or {}).get("IsAdministrator") is True

    renamed_from = None

    def _update(existing: TentacleUser) -> None:
        nonlocal renamed_from
        if existing.display_name and jf_user_name and existing.display_name != jf_user_name:
            # Renamed in Jellyfin. Their "<old name>'s Downloads" stays
            # Tentacle's tag, so it comes off the titles, and it is how the
            # playlist sync recognises the playlist to rename (#454).
            from services.tagger import downloads_tag, retire_tag
            retire_tag(db, downloads_tag(existing.display_name))
            renamed_from = existing.display_name
        existing.display_name = jf_user_name
        existing.profile_image_tag = jf_image_tag
        existing.is_admin = jf_is_admin  # Sync admin status on every login

    # Create or update TentacleUser -- one login at a time (#212), so the same
    # new user logging in twice at once gets one row, and only one of two new
    # users on a fresh install becomes the owner that inherits the old data.
    with _user_create_lock:
        user = _user_row(db, jf_user_id)
        is_first_user = db.query(TentacleUser).count() == 0
        if is_first_user and not jf_is_admin:
            # The first user is the owner: it inherits the existing data and
            # becomes the account Tentacle reads Jellyfin as (jellyfin_user_id).
            # That has to be a Jellyfin administrator, so a non-admin who signs
            # in first is turned away and the install waits for one.
            raise HTTPException(403, "The first sign-in must be a Jellyfin administrator")

        try:
            if not user:
                user = TentacleUser(
                    jellyfin_user_id=jf_user_id,
                    display_name=jf_user_name,
                    is_admin=jf_is_admin,  # Sync admin status from Jellyfin
                    profile_image_tag=jf_image_tag,
                )
                db.add(user)
                db.flush()

                if is_first_user:
                    # Migrate existing data from before multi-user to this admin
                    migrate_orphaned_data_to_user(db, user.id)
                    # Also update the legacy settings for backwards compat
                    set_setting(db, "jellyfin_user_id", jf_user_id)
                    set_setting(db, "jellyfin_user_name", jf_user_name)
                    logger.info(f"First user '{jf_user_name}' set as admin, orphaned data migrated")
                created = True
            else:
                _update(user)
                created = False
            db.commit()
        except IntegrityError:
            # Created outside this process's lock in the meantime (the insert
            # loses on the unique id). The rollback undoes this login's
            # first-user migration too: that is the other login's to do. Log
            # in to the row that won.
            db.rollback()
            user = _user_row(db, jf_user_id)
            if user is None:
                raise
            _update(user)
            db.commit()
            created = False

    if created:
        # Give the new user their playlists now. Playlists are per-user and are
        # created for the users that exist when something publishes; a user who
        # logs in afterwards used to have none until the nightly sync — a day
        # with an empty "add row" list on a fresh install, where the channel
        # was typically added before anyone had logged in at all.
        _build_playlists_for_new_user(user.id)
    elif renamed_from:
        _follow_user_rename(user.id, renamed_from, jf_user_name)

    # Set session cookie. Mark Secure when the request reached us over HTTPS
    # (Cloudflare tunnel sets X-Forwarded-Proto) so the session token is not sent
    # in cleartext over the public domain — but stay non-Secure for plain-HTTP LAN
    # access (http://<ip>:8888) so local logins keep working.
    token = _issue_session(db, user)
    _session_checks[user.jellyfin_user_id] = time.monotonic()
    forwarded_proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=(forwarded_proto == "https"),
        path="/",
    )

    return {
        "id": user.id,
        "jellyfin_user_id": user.jellyfin_user_id,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "profile_image_tag": user.profile_image_tag,
    }



@router.post("/app-session")
def app_session(body: AppSessionRequest, response: Response, request: Request,
                  db: Session = Depends(get_db)):
    """A Jellyfin access token the app already holds -> a Tentacle session.

    The web app (and the phone app's settings pages) sign in to Jellyfin once;
    this gives the same browser Tentacle's cookie, so the settings pages open
    signed in. Jellyfin answering /Users/Me for the token is the proof, asked
    fresh (no cache), then it is the same sign-in as a password. The token
    comes in a JSON body, never the address (it would be in the access log),
    and only as application/json: a form post from another site can't send
    that without CORS allowing it, so no one can sign a browser in as
    someone else.
    """
    if "application/json" not in (request.headers.get("content-type") or "").lower():
        raise HTTPException(415, "Send the token as JSON")
    token = (body.token or "").strip()
    if not token:
        raise HTTPException(401, "Not authenticated")
    try:
        r = requests.get(f"{_jf_url(db)}/Users/Me", headers=jf_headers(token), timeout=10)
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not reach Jellyfin ({type(e).__name__})")
    if r.status_code in (401, 403):
        raise HTTPException(401, "Not authenticated")
    if r.status_code == 503:
        raise HTTPException(503, "Jellyfin is starting up, try again in a moment")
    if not r.ok:
        raise HTTPException(502, f"Jellyfin answered HTTP {r.status_code}")
    profile = r.json() or {}
    if not profile.get("Id") or (profile.get("Policy") or {}).get("IsDisabled") is True:
        raise HTTPException(401, "Not authenticated")
    return _finish_sign_in({"User": profile}, response, request, db)


# ─── Quick Connect: sign in with a code ──────────────────────────────────────

def _jf_url(db: Session) -> str:
    jf_url = get_setting(db, "jellyfin_url")
    if not jf_url:
        raise HTTPException(400, "Jellyfin URL not configured")
    return jf_url.rstrip("/")


@router.post("/quick-connect")
def quick_connect_start(db: Session = Depends(get_db)):
    """Ask Jellyfin for a sign-in code. The browser shows the code and gets a
    handle to poll with; Jellyfin's secret never leaves Tentacle."""
    from services import sign_in
    try:
        r = requests.post(f"{_jf_url(db)}/QuickConnect/Initiate", headers={"Authorization": _JF_CLIENT}, timeout=10)
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not reach Jellyfin ({type(e).__name__})")
    if r.status_code == 401:
        raise HTTPException(409, "Sign-in codes are switched off. An admin can turn them on in Settings → People.")
    if not r.ok:
        raise HTTPException(502, f"Jellyfin answered HTTP {r.status_code}")
    data = r.json()
    return {"code": data["Code"], "handle": sign_in.remember(data["Secret"])}


@router.get("/quick-connect/{handle}")
def quick_connect_poll(handle: str, response: Response, request: Request, db: Session = Depends(get_db)):
    """Whether the code has been approved yet; once it has, sign in."""
    from services import sign_in
    secret = sign_in.secret_for(handle)
    if not secret:
        raise HTTPException(410, "This code has run out. Get a new one.")
    jf = _jf_url(db)
    try:
        r = requests.get(f"{jf}/QuickConnect/Connect", params={"secret": secret}, timeout=10)
        if r.status_code == 404:
            sign_in.forget(handle)
            raise HTTPException(410, "This code has run out. Get a new one.")
        r.raise_for_status()
        if not r.json().get("Authenticated"):
            return {"approved": False}
        a = requests.post(f"{jf}/Users/AuthenticateWithQuickConnect", json={"Secret": secret},
                          headers={"Authorization": _JF_CLIENT}, timeout=10)
        a.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not reach Jellyfin ({type(e).__name__})")
    sign_in.forget(handle)
    return {"approved": True, "user": _finish_sign_in(a.json(), response, request, db)}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    """Clear the session cookie and revoke the sessions it came from.

    Bumping the user's session version ends every session they hold, on every
    device — the only way to end the one a copied cookie is using. Logging out
    of one browser signing out the others is the usual price of that.
    """
    user = _user_from_cookie(request, db)
    if user is not None:
        user.session_version = (user.session_version or 0) + 1
        db.commit()
        _session_checks.pop(user.jellyfin_user_id, None)
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"success": True}


@router.get("/me")
def get_me(user: TentacleUser = Depends(get_current_user), db: Session = Depends(get_db)):
    """Return the currently authenticated user."""
    jf_url = get_setting(db, "jellyfin_url", "")
    return {
        "id": user.id,
        "jellyfin_user_id": user.jellyfin_user_id,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "profile_image_tag": user.profile_image_tag,
        "jellyfin_url": jf_url.rstrip("/") if jf_url else "",
    }


@router.get("/managed-users")
def get_managed_users(admin: TentacleUser = Depends(require_admin), db: Session = Depends(get_db)):
    """List all Jellyfin users with their admin status. Admin only."""
    jf_url = get_setting(db, "jellyfin_url")
    jf_key = get_setting(db, "jellyfin_api_key", "")
    if not jf_url or not jf_key:
        raise HTTPException(400, "Jellyfin not configured")
    first_user = db.query(TentacleUser).order_by(TentacleUser.id).first()
    first_jf_id = first_user.jellyfin_user_id if first_user else None
    try:
        r = requests.get(
            f"{jf_url.rstrip('/')}/Users",
            headers=jf_headers(jf_key),
            timeout=10,
        )
        if r.status_code == 401:
            raise HTTPException(502, "Jellyfin API key is invalid — generate a new one in Jellyfin Dashboard → API Keys")
        r.raise_for_status()
        users = r.json()
        return [
            {
                "id": u["Id"],
                "name": u["Name"],
                "is_admin": u.get("Policy", {}).get("IsAdministrator", False),
                "image_tag": u.get("PrimaryImageTag"),
                "has_logged_in": db.query(TentacleUser).filter(
                    TentacleUser.jellyfin_user_id == u["Id"]
                ).first() is not None,
                "is_owner": u["Id"] == first_jf_id,
            }
            for u in users
        ]
    except HTTPException:
        raise
    except requests.ConnectionError:
        raise HTTPException(502, f"Cannot reach Jellyfin at {jf_url} — check the URL and ensure Jellyfin is running")
    except requests.Timeout:
        raise HTTPException(504, "Jellyfin connection timed out — the server may be under heavy load")
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not reach Jellyfin: {e}")


class SetAdminRequest(BaseModel):
    jellyfin_user_id: str
    is_admin: bool


@router.post("/set-admin")
def set_user_admin(body: SetAdminRequest, admin: TentacleUser = Depends(require_admin), db: Session = Depends(get_db)):
    """Toggle a Jellyfin user's admin status. Updates both Jellyfin and Tentacle."""
    jf_url = get_setting(db, "jellyfin_url")
    jf_key = get_setting(db, "jellyfin_api_key", "")
    if not jf_url or not jf_key:
        raise HTTPException(400, "Jellyfin not configured")

    # Prevent removing your own admin
    if body.jellyfin_user_id == admin.jellyfin_user_id and not body.is_admin:
        raise HTTPException(400, "Cannot remove your own admin status")

    # Prevent removing admin from the initial setup user (lowest ID = first login)
    if not body.is_admin:
        first_user = db.query(TentacleUser).order_by(TentacleUser.id).first()
        if first_user and first_user.jellyfin_user_id == body.jellyfin_user_id:
            raise HTTPException(400, "Cannot remove admin from the initial setup user")

    try:
        # Fetch current user policy from Jellyfin
        r = requests.get(
            f"{jf_url.rstrip('/')}/Users/{body.jellyfin_user_id}",
            headers=jf_headers(jf_key),
            timeout=10,
        )
        r.raise_for_status()
        jf_user = r.json()
        policy = jf_user.get("Policy", {})
        logger.info(f"Setting admin={body.is_admin} for user {body.jellyfin_user_id} (was {policy.get('IsAdministrator')})")
        policy["IsAdministrator"] = body.is_admin

        # Update policy in Jellyfin
        pr = requests.post(
            f"{jf_url.rstrip('/')}/Users/{body.jellyfin_user_id}/Policy",
            headers={**jf_headers(jf_key), "Content-Type": "application/json"},
            json=policy,
            timeout=10,
        )
        logger.info(f"Jellyfin policy update response: {pr.status_code}")
        pr.raise_for_status()

        # Update TentacleUser if they've logged in before
        tentacle_user = db.query(TentacleUser).filter(
            TentacleUser.jellyfin_user_id == body.jellyfin_user_id
        ).first()
        if tentacle_user:
            tentacle_user.is_admin = body.is_admin
            db.commit()

        return {"success": True, "is_admin": body.is_admin}
    except requests.HTTPError as e:
        raise HTTPException(502, f"Jellyfin API error: {e}")
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not reach Jellyfin: {e}")
