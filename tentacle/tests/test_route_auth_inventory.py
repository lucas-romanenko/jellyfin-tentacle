"""Every /api route must require authentication unless it is on the allowlist.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Walks the real router objects (no app start, no scheduler) and checks each
route's dependency tree for get_user_from_request / require_admin. A route
that authenticates in its body instead (webhooks, delete-download) or is
public by design (tuner, login picker, image proxy) must be listed in ALLOW
with a reason, so adding a new unauthenticated route fails this test instead
of shipping silently (#55, #74).
"""
import importlib
import unittest

from fastapi.routing import APIRoute

ROUTER_MODULES = [
    "auth", "settings", "providers", "sync", "library", "duplicates", "lists",
    "widget", "radarr", "sonarr", "tags", "collections", "smartlists",
    "discover", "activity", "livetv", "livetv_checker", "my_livetv", "multiview", "catchup", "family", "notifications", "health", "youtube", "vod", "music", "offline", "subtitles",
]

# (METHOD, path) -> reason. Keep this list short and justified.
ALLOW = {
    ("GET", "/api/auth/users"): "login picker, before anyone is signed in",
    ("POST", "/api/auth/login"): "login",
    ("POST", "/api/auth/logout"): "logout",
    ("POST", "/api/auth/app-session"): "sign in: a Jellyfin token verified with Jellyfin in the handler",
    ("POST", "/api/auth/quick-connect"): "sign in with a code: asks Jellyfin for one",
    ("GET", "/api/auth/quick-connect/{handle}"): "sign in with a code: polls it by an unguessable handle",
    ("GET", "/api/discover/config"): "constant feature flag",
    ("GET", "/api/discover/image-proxy/{cache_key}"): "<img> tags cannot send auth; guarded by cache_key (#37)",
    ("POST", "/api/radarr/webhook"): "authenticates in body (_check_webhook_auth)",
    ("POST", "/api/sonarr/webhook"): "authenticates in body (_check_webhook_auth)",
    ("POST", "/api/music/webhook"): "Lidarr's webhook: secret always required, checked in the handler",
    ("GET", "/api/music/status"): "monitoring: admin, internal secret or the music webhook secret (status_access)",
    ("DELETE", "/api/library/delete-download/{tmdb_id}"): "authenticates in body (get_user_from_request)",
    ("DELETE", "/api/library/item/{media_type}/{tmdb_id}"): "plugin ItemRemoved hook: internal secret, admin, "
                                                            "or confirmed by Jellyfin in the handler (#139)",
    ("GET", "/api/live/stream/{channel_id}"): "HDHomeRun tuner, Jellyfin cannot send credentials",
    ("GET", "/api/live/logo/{name}"): "a channel logo's copy for Jellyfin's guide (#137); hash names only",
    ("GET", "/api/live/playlist.m3u"): "M3U tuner",
    ("GET", "/api/live/tuner/all.m3u"): "M3U tuner Tentacle gives Jellyfin (everyone's channels)",
    ("GET", "/api/live/users/{user_id}/tuner.m3u"): "M3U tuner Tentacle gives Jellyfin (one person's channels)",
    ("GET", "/api/live/xmltv.xml"): "XMLTV guide for Jellyfin",
    ("GET", "/api/youtube/v/{video_id}/master.m3u8"): ".strm playback",
    ("GET", "/api/youtube/v/{video_id}/r/{token}"): ".strm playback, opaque token",
    ("GET", "/api/youtube/live/{channel_id}/stream.ts"): "tuner",
    ("GET", "/api/youtube/live/{channel_id}/master.m3u8"): "tuner",
    ("GET", "/api/youtube/ping"): "liveness",
    ("HEAD", "/api/live/stream/{channel_id}"): "tuner probe",
    ("GET", "/api/live/multiview/{session_id}/stream.ts"): "multi-view picture for a player; the session id is the secret",
    ("GET", "/api/live/multiview/{session_id}/hls/{audio}/index.m3u8"): "multi-view picture as HLS (web app); the session id is the secret",
    ("GET", "/api/live/multiview/{session_id}/hls/{audio}/{name}"): "its HLS segments; the session id is the secret",
    ("GET", "/api/live/multiview/{session_id}/web.mp4"): "the same picture for a browser (fMP4); the session id is the secret",
    ("GET", "/api/live/catchup/{rid}/stream.ts"): "a catch-up replay for a player (#867); the replay id is the secret",
    ("GET", "/api/live/catchup/{rid}/web.mp4"): "the same replay for a browser (fMP4); the replay id is the secret",
    ("GET", "/api/vod/{kind}/{token_file}"): ".strm playback; signed token (services.vod_tokens)",
    ("HEAD", "/api/vod/{kind}/{token_file}"): ".strm probe; signed token",
    ("POST", "/api/vod/link"): "the plugin's Download hook; answers only for an address carrying a provider's own login",
    ("GET", "/api/segments/{item_id}"): "the plugin's media segment provider (Jellyfin asks with no person); intro/credit/ad-break times only",
    ("HEAD", "/api/youtube/v/{video_id}/master.m3u8"): ".strm probe",
    ("HEAD", "/api/youtube/live/{channel_id}/stream.ts"): "tuner probe",
    ("HEAD", "/api/youtube/live/{channel_id}/master.m3u8"): "tuner probe",
    ("GET", "/api/widget/status"): "Homepage dashboard widget (counts only)",
    ("GET", "/api/smartlists/version"): "plugin poll (version number only)",
}

# require_internal_or_admin: a trusted server-side caller with the shared
# internal secret (constant-time compared), or an admin session.
AUTH_DEPS = {"get_user_from_request", "require_admin", "get_current_user", "require_internal_or_admin"}


def _dep_names(dependant):
    out = set()
    for d in dependant.dependencies:
        if d.call is not None:
            out.add(getattr(d.call, "__name__", repr(d.call)))
        out |= _dep_names(d)
    return out


def _routes():
    for name in ROUTER_MODULES:
        mod = importlib.import_module(f"routers.{name}")
        for attr in ("router", "plugin_router", "webhook_router"):
            r = getattr(mod, attr, None)
            if r is None:
                continue
            for route in r.routes:
                if isinstance(route, APIRoute) and route.path.startswith("/api/"):
                    for m in route.methods:
                        yield m, route.path, route


class RouteAuthInventory(unittest.TestCase):
    def test_every_api_route_is_authenticated_or_allowlisted(self):
        missing = []
        for method, path, route in _routes():
            if (method, path) in ALLOW:
                continue
            if not (_dep_names(route.dependant) & AUTH_DEPS):
                missing.append(f"{method} {path}")
        self.assertEqual(sorted(missing), [], "routes answering without authentication")

    def test_allowlist_has_no_stale_entries(self):
        seen = {(m, p) for m, p, _ in _routes()}
        self.assertEqual(sorted(set(ALLOW) - seen), [], "allowlisted routes that no longer exist")


# Routes declared on the app itself in main.py (not on a router). Importing
# main would start the app, so these are read from the source.
MAIN_PUBLIC = {
    ("GET", "/api/health"): "liveness probe: status, commit, build date",
    ("GET", "/api/version"): "build identity, no configuration or data",
    ("GET", "/api/provider-status"): "monitor (rmnk): ok / failing and the reasons, no provider names, URLs or logins",
    ("API_ROUTE", "/api/{full_path:path}"): "404 for unknown /api paths",
}


def _main_api_routes():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name) and dec.func.value.id == "app"
                    and dec.args and isinstance(dec.args[0], ast.Constant)
                    and str(dec.args[0].value).startswith("/api")):
                yield dec.func.attr.upper(), dec.args[0].value


class MainAppRoutes(unittest.TestCase):
    def test_main_api_routes_are_the_known_public_ones(self):
        self.assertEqual(sorted(_main_api_routes()), sorted(MAIN_PUBLIC),
                         "an /api route was added to main.py outside a router: give it auth "
                         "or list it here with a reason")

    def test_anonymous_writes_are_all_accounted_for(self):
        # Every allowlisted route that is not a read must authenticate in its
        # body; this list is the whole set, so a new anonymous write fails here.
        writes = sorted((m, p) for m, p in ALLOW if m not in ("GET", "HEAD"))
        self.assertEqual(writes, sorted([
            ("DELETE", "/api/library/delete-download/{tmdb_id}"),
            ("DELETE", "/api/library/item/{media_type}/{tmdb_id}"),
            ("POST", "/api/auth/login"),
            ("POST", "/api/auth/logout"),
            ("POST", "/api/auth/quick-connect"),
            ("POST", "/api/auth/app-session"),
            ("POST", "/api/music/webhook"),
            ("POST", "/api/radarr/webhook"),
            ("POST", "/api/sonarr/webhook"),
            # Writes nothing but the VOD signing secret, made once; answers only
            # for an address that carries a provider's own login (a POST so
            # that login stays out of the access log)
            ("POST", "/api/vod/link"),
        ]))


if __name__ == "__main__":
    unittest.main()
