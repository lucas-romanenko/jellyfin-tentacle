"""How Tentacle sends a key or access token to Jellyfin.

Jellyfin 12 turns legacy authorization off by default: it then refuses the
`X-Emby-Token` header and the `?api_key=` query (401) and takes only the
`Authorization: MediaBrowser Token="..."` header or the `?ApiKey=` query.
Jellyfin 10.11 takes those too, so every call to Jellyfin uses them (#1013).

This is only about calling Jellyfin. Tentacle's own routes keep taking
`?api_key=` from the plugin and the TV app (routers/auth.py).
"""
from typing import Optional


def jf_auth_value(token: Optional[str]) -> str:
    """The Authorization header's value for `token`."""
    return f'MediaBrowser Token="{token or ""}"'


def jf_headers(token: Optional[str]) -> dict:
    """Headers that let `token` in on Jellyfin 10.11 and 12 alike ({} without one).

    Jellyfin 12 reads the Authorization header. X-Emby-Token goes along with it
    (both together are let in on 12.4 and 10.11.11, measured) because `requests`
    drops Authorization when a redirect changes host, port or scheme, and never
    drops X-Emby-Token: a Jellyfin address that redirects keeps working on 10.11
    as it always did."""
    return {"Authorization": jf_auth_value(token), "X-Emby-Token": token} if token else {}
