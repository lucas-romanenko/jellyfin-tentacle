"""Jellyfin Web plays Tentacle VOD through Jellyfin, never from Tentacle's address.

A provider film the browser could play as it is (MKV, H.264 + AAC) came back
from PlaybackInfo as direct play with Path = Tentacle's LAN http address.
Jellyfin Web direct-plays a remote Http source by loading that Path in the
browser: on an https Jellyfin it is blocked as mixed content (and away from
home it doesn't answer), so the player sat on a black screen and Tentacle
never saw a request. Titles that need converting went through HLS and played.

The plugin's `VodWebNoDirectPlayFilter` turns direct play off for those
sources, for Jellyfin Web's player only, so it takes Jellyfin's direct
stream (/Videos/{id}/stream.mkv?Static=true). There is no C# test host in
this repo, so this reads the filter's source the way
test_vod_hls_no_video_copy.py does.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import re
import unittest
from pathlib import Path

FILTER = Path("../tentacle-plugin/Services/VodWebNoDirectPlayFilter.cs")
REGISTRATOR = Path("../tentacle-plugin/PluginServiceRegistrator.cs")


def method(src: str, signature: str) -> str:
    start = src.index(signature)
    rest = src[start:]
    end = re.search(r"\n    (?:private|public|protected|internal|/// )", rest[1:])
    return rest[: end.start() + 1] if end else rest


class TestVodWebNoDirectPlayFilter(unittest.TestCase):
    def setUp(self):
        self.src = re.sub(r"//[^\n]*", "", FILTER.read_text(encoding="utf-8"))
        self.executed = method(self.src, "public void OnActionExecuted(")
        self.needs = method(self.src, "public static bool NeedsJellyfinStream(")

    def test_it_changes_playback_info_and_open_live_stream_answers_only(self):
        actions = set(re.findall(r'\("(\w+)",\s*"(\w+)"\)', self.src))
        self.assertEqual(actions, {("MediaInfo", "GetPostedPlaybackInfo"), ("MediaInfo", "GetPlaybackInfo"),
                                   ("MediaInfo", "OpenLiveStream")})
        self.assertIn("ObjectResult { Value: PlaybackInfoResponse info }", self.executed)
        self.assertIn("ObjectResult { Value: LiveStreamResponse live }", self.executed)
        self.assertEqual(method(self.src, "public void OnActionExecuting(").count(";"), 0,
                         "nothing changes before Jellyfin decides")

    def test_players_that_load_path_are_changed_tv_apps_are_not(self):
        clients = re.search(r"WebPlayerClients = new\(StringComparer\.Ordinal\)\s*\{([^}]*)\}", self.src)
        self.assertIsNotNone(clients)
        names = set(re.findall(r'"([^"]+)"', clients.group(1)))
        self.assertEqual(names, {
            "Jellyfin Web", "Jellyfin Media Player", "Jellyfin Desktop",
            "Jellyfin iOS", "Jellyfin iPadOS", "Jellyfin for Android",
            # Jellyfin's Chromecast receiver: it loads Path on direct play, from the TV's own network.
            "Chromecast",
            # The Tentacle app (Moonfin-Core fork) on phones, the web and desktops: its cast,
            # AirPlay and DLNA links are built from this answer for a device somewhere else.
            "Tentacle for Android", "Tentacle for iOS", "Tentacle for Web", "Tentacle on Github",
            "Tentacle for macOS", "Tentacle for Windows", "Tentacle for Linux",
        })
        for tv in ("Tentacle", "Tentacle Android TV", "Tentacle for Android TV", "Tentacle for tvOS",
                   "Jellyfin Android TV"):
            self.assertNotIn(tv, names,
                             f"{tv}: TV apps direct-play Tentacle's address at home on purpose; Jellyfin's Android TV"
                             " app finds no stream without direct play and a TranscodingUrl")
        self.assertRegex(self.src, r'ClientClaim\s*=\s*"Jellyfin-Client"')
        guard = self.executed.index("IsWebPlayer(")
        self.assertLess(guard, self.executed.index("Turn("), "the client check comes before any change")

    def test_only_tentacle_vod_and_live_offered_as_direct_play_with_direct_stream(self):
        for part in ("source.SupportsDirectPlay", "source.SupportsDirectStream",
                     "source.Protocol == MediaProtocol.Http",
                     "VodNoVideoCopyFilter.IsTentacleVodUrl(source.Path)",
                     "IsTentacleLiveUrl(source.Path)"):
            self.assertIn(part, self.needs)
        self.assertNotIn("!source.SupportsDirectStream", self.needs,
                         "without direct stream to fall back on, direct play is all the player has")
        self.assertEqual(self.executed.count("Turn(source, publicBase)"), 1, "PlaybackInfo's sources")
        self.assertIn("Turn(live.MediaSource, publicBase)", self.executed)
        turn = method(self.src, "private void Turn(")
        self.assertRegex(turn, r"if \(!NeedsJellyfinStream\(source\)\)\s*\{\s*return;")
        self.assertLess(turn.index("!NeedsJellyfinStream(source)"), turn.index("SupportsDirectPlay = false"))

    def test_tentacle_live_url(self):
        m = re.search(r'TentacleLiveUrl\s*=\s*new\(\s*@"((?:[^"]|"")*)"', FILTER.read_text(encoding="utf-8"))
        self.assertIsNotNone(m, "TentacleLiveUrl is a verbatim-string Regex")
        rx = re.compile(m.group(1).replace('""', '"'), re.IGNORECASE)
        for url in ("http://192.0.2.5:8888/api/live/stream/123",
                    "http://192.0.2.5:8888/api/live/net/7",
                    "http://192.0.2.5:8888/api/live/net/7/at/toronto",
                    "https://tentacle.example.com/sub/api/live/stream/9?x=1",
                    "http://tentacle:8888/api/youtube/live/42/stream.ts"):
            self.assertRegex(url, rx)
        for url in ("http://192.0.2.5:8888/api/live/logo/a.png",
                    "http://192.0.2.5:8888/api/live/tuner/all.m3u",
                    "http://192.0.2.5:8096/LiveTv/LiveStreamFiles/abc/stream.ts",
                    "http://provider.example.com/live/user/pass/123.ts",
                    "/api/live/stream/123"):
            self.assertIsNone(rx.search(url), url)

    def test_a_shared_live_stream_gets_the_address_the_client_used(self):
        # A tuner with no limit (TunerCount 0) offers direct play; with stream sharing Jellyfin's
        # opened source has Path = its own local address (/LiveTv/LiveStreamFiles/<id>/stream.ts,
        # anonymous), which a TV on another network can't reach.
        rebase = method(self.src, "public static string? RebasedLiveStreamFile(")
        self.assertIn('"/LiveTv/LiveStreamFiles/"', rebase)
        self.assertIn("StringComparison.OrdinalIgnoreCase", rebase)
        public = method(FILTER.read_text(encoding="utf-8"), "public static string PublicBase(")
        for part in ('"X-Forwarded-Proto"', '"X-Forwarded-Host"', "request.PathBase"):
            self.assertIn(part, public)
        self.assertIn("PublicBase(context.HttpContext.Request)", self.executed)
        self.assertIn("RebasedLiveStreamFile(", method(self.src, "private void Turn("))

    def test_it_only_turns_direct_play_off(self):
        writes = re.findall(r"source\.(\w+)\s*=\s*([^;=]+);", self.executed + method(self.src, "private void Turn("))
        self.assertEqual(sorted(writes), [("Path", "rebased"), ("SupportsDirectPlay", "false")],
                         "direct stream, transcoding and the TranscodingUrl stay Jellyfin's")

    def test_a_failure_never_breaks_the_play(self):
        self.assertRegex(self.executed, r"(?s)try\s*\{.*\}\s*catch \(Exception ex\)")
        self.assertNotRegex(self.executed, r"\bthrow\b")
        self.assertNotRegex(self.src, r"context\.Result\s*=", "the filter never replaces Jellyfin's answer")

    def test_it_is_registered_as_a_global_mvc_filter(self):
        reg = REGISTRATOR.read_text(encoding="utf-8")
        self.assertRegex(reg, r"AddSingleton<VodWebNoDirectPlayFilter>\(\)")
        self.assertRegex(reg, r"Configure<MvcOptions>\(\s*options\s*=>\s*options\.Filters\.AddService<VodWebNoDirectPlayFilter>\(\)\s*\)")


if __name__ == "__main__":
    unittest.main()
