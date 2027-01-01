"""The Tentacle web app at the server's one address.

The Tentacle client (the Flutter app the TV and phone run) also builds for
the web. When that build is in the web app folder (`webapp/` next to this
code, `/app/webapp` in the image; TENTACLE_WEB_APP_DIR overrides it), the
server's address becomes the one place people go:

- `/` is the web app, with its files next to it (`/main.dart.wasm`,
  `/assets/...`, `/canvaskit/...`).
- `/config.json` tells the app which Jellyfin to sign in to: the saved
  public Jellyfin address (Settings → Services), else the Jellyfin address.
  No key or secret, it is public.
- The dashboard (the settings pages) moves to `/settings/`. Old links keep
  working: `/#requests` is sent on by a line in the app's page (a fragment
  never reaches the server; the app's own routes are `#/...`), and any other
  old path is redirected to `/settings/`, fragment kept by the browser.
- The dashboard's `sw.js` stays the only service worker; the Flutter build's
  own worker file is never served.

Without the folder everything is as it was: every path is the dashboard.
`/settings/` works either way, so links to it are safe on any install.
"""
import os
from pathlib import Path
from typing import Callable, Optional

from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

NO_CACHE = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}

# The file names are the same in every build (no hashes), so the browser
# asks again each time and gets a 304 when nothing changed.
REVALIDATE = {"Cache-Control": "no-cache"}

# Flutter's worker would fight sw.js over the same pages.
NEVER_SERVED = {"flutter_service_worker.js"}

# Sends the dashboard's old links (/#requests, /#offline) on to /settings/
# (the app's own routes start with "#/"), and registers sw.js, the one
# service worker, from the app's page too (offline start, push).
OLD_LINKS = (
    "<script>(function(){var h=location.hash;"
    "if(h&&h.length>1&&h.charAt(1)!=='/'){location.replace('/settings/'+h);return;}"
    "if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js',{scope:'/'})"
    ".catch(function(){});}"
    "})();</script>"
)


def folder() -> Optional[Path]:
    """The web app build's folder, or None when this install has none."""
    root = Path(os.environ.get("TENTACLE_WEB_APP_DIR") or "webapp")
    return root if (root / "index.html").is_file() else None


def app_file(root: Path, path: str) -> Optional[Path]:
    """The build's file at `path`, or None (missing, a folder, outside the build)."""
    if not path or path.split("/")[-1] in NEVER_SERVED:
        return None
    base = root.resolve()
    try:
        f = (base / path).resolve()
        f.relative_to(base)
    except (OSError, ValueError):
        return None
    return f if f.is_file() else None


def config(settings: Callable[[str], str]) -> dict:
    """What the app reads at start: the one Jellyfin it signs in to."""
    jellyfin = (settings("jellyfin_public_url") or "").strip().rstrip("/") \
        or (settings("jellyfin_url") or "").strip().rstrip("/")
    out = {"schemaVersion": 1, "brandingName": "Tentacle", "pluginMode": True,
           "tentacleSettings": "/settings/"}
    if jellyfin:
        out["forcedServerUrl"] = jellyfin
    return out


def _saved_settings(key: str) -> str:
    from models.database import SessionLocal, get_setting
    db = SessionLocal()
    try:
        return get_setting(db, key) or ""
    finally:
        db.close()


def _app_index(root: Path) -> str:
    html = (root / "index.html").read_text(encoding="utf-8")
    return html.replace("<head>", "<head>\n  " + OLD_LINKS, 1)


def respond(full_path: str, dashboard: Callable[[], str],
            settings: Callable[[str], str] = _saved_settings) -> Response:
    """The answer to a GET nothing else claimed: the web app, one of its
    files, its config, or the dashboard."""
    root = folder()
    if root is None:
        return HTMLResponse(dashboard(), headers=NO_CACHE)
    if full_path == "settings" or full_path.startswith("settings/"):
        if full_path == "settings":
            return RedirectResponse("/settings/", status_code=307)
        return HTMLResponse(dashboard(), headers=NO_CACHE)
    if full_path in ("", "index.html"):
        return HTMLResponse(_app_index(root), headers=NO_CACHE)
    if full_path == "config.json":
        return JSONResponse(config(settings), headers=NO_CACHE)
    f = app_file(root, full_path)
    if f is not None:
        media = None
        if f.suffix == ".wasm":
            media = "application/wasm"
        elif f.suffix in (".js", ".mjs"):
            media = "text/javascript"
        return FileResponse(f, media_type=media, headers=REVALIDATE)
    # An old dashboard path (or a typo): the settings pages.
    return RedirectResponse("/settings/", status_code=307)

