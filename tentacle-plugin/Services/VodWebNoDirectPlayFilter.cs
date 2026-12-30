using System.Text.RegularExpressions;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Makes Jellyfin Web play Tentacle's VOD through Jellyfin instead of
/// straight from Tentacle.
///
/// Why: a Tentacle VOD source the browser can play as it is (an MKV or MP4
/// of H.264 and AAC) comes back from PlaybackInfo as direct play, with
/// <c>Path</c> = Tentacle's own address (<c>http://&lt;lan ip&gt;:8888/api/vod/…</c>).
/// Jellyfin Web direct-plays a remote HTTP source by loading that
/// <c>Path</c> in the browser: on an https Jellyfin the browser blocks it as
/// mixed content, and away from home the address doesn't answer at all.
/// The player sits on a black screen; Tentacle never even sees a request.
/// Titles that need converting (AC3 audio) were fine: they go through
/// Jellyfin's HLS.
///
/// How: an MVC filter on <c>/Items/{id}/PlaybackInfo</c>. After Jellyfin
/// answered, for a client that plays with Jellyfin Web's player, each
/// Tentacle VOD source offered as direct play gets
/// <c>SupportsDirectPlay = false</c>. Jellyfin offers direct stream exactly
/// when it chose direct play (and builds no TranscodingUrl then), so the
/// player takes its direct-stream path: <c>/Videos/{id}/stream.mkv?Static=true</c>,
/// which Jellyfin serves by passing Tentacle's stream through (seeks
/// included: it forwards the Range header). Same file, no conversion,
/// reached at Jellyfin's own address. If that fails, Jellyfin Web asks again
/// without direct play and gets HLS (re-encoded, VodNoVideoCopyFilter).
/// Only apps playing with Jellyfin Web's player (and the Android phone app)
/// are changed: the Tentacle TV app direct-plays
/// Tentacle's address on purpose, and native Jellyfin apps already play a
/// direct-play source through Jellyfin's /Videos/{id}/stream (the Android
/// TV one would find no stream at all with direct play off and no
/// TranscodingUrl). Library files, recordings and .strm files pointing
/// straight at a provider are untouched.
///
/// Casting (Dec 2026): a cast TV fetches the stream itself, from wherever
/// it is. Jellyfin's Chromecast receiver (client "Chromecast", sent the
/// server address the phone uses) loads <c>Path</c> on direct play exactly
/// like Jellyfin Web, so a friend's TV got Tentacle's LAN address and
/// nothing played. The Tentacle app (phones, web, desktops) builds its
/// cast, AirPlay and DLNA links from this same answer, for a device on
/// another network than the phone's. Both are on the list: they now get
/// Jellyfin's <c>/Videos/{id}/stream</c> at the server's public address,
/// the same file passed through, no conversion. The TV apps stay off it.
/// Tentacle Live TV gets the same: a channel Jellyfin offers as direct
/// play (a tuner with no tuner limit, TunerCount 0) carries Tentacle's
/// <c>/api/live/…</c> address, in PlaybackInfo and in
/// <c>/LiveStreams/Open</c>'s answer. Such a channel opened as a shared
/// tuner stream has Jellyfin's own local address instead
/// (<c>/LiveTv/LiveStreamFiles/&lt;id&gt;/stream.ts</c>, no sign-in needed):
/// it gets the address the client reached Jellyfin at.
/// </summary>
public sealed class VodWebNoDirectPlayFilter : IActionFilter
{
    private static readonly HashSet<(string Controller, string Action)> Actions = new()
    {
        ("MediaInfo", "GetPostedPlaybackInfo"),
        ("MediaInfo", "GetPlaybackInfo"),
        ("MediaInfo", "OpenLiveStream"),
    };

    // A Tentacle Live TV channel's stream (services/livetv_lineups.py
    // stream_path_of_key), under any address and path prefix.
    private static readonly Regex TentacleLiveUrl = new(
        @"^https?://[^/?#]+(?:/[^?#]*)?/api/(?:live/(?:stream/[^/?#]+|net/[^/?#]+(?:/at/[^/?#]+)?)|youtube/live/[^/?#]+/stream\.ts)(?:[?#]|$)",
        RegexOptions.Compiled | RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

    // The client names of the apps that play with Jellyfin Web's player
    // (playbackmanager.js direct-plays a remote HTTP source from its Path):
    // the browser, the desktop apps (old and new name), the iOS app
    // ("Jellyfin " + the OS) and the Android phone app, whose ExoPlayer
    // also loads Path on direct play and Jellyfin's /Videos/{id}/stream on
    // direct stream. Jellyfin's Chromecast receiver, which loads Path on
    // direct play from the TV's own network. The Tentacle app on phones, the
    // web and desktops, whose cast/AirPlay/DLNA links come from this answer
    // (it plays /Videos/{id}/stream itself then: same file, through Jellyfin).
    // Not the TV apps (Jellyfin's and Tentacle's, old and new).
    private static readonly HashSet<string> WebPlayerClients = new(StringComparer.Ordinal)
    {
        "Jellyfin Web",
        "Jellyfin Media Player",
        "Jellyfin Desktop",
        "Jellyfin iOS",
        "Jellyfin iPadOS",
        "Jellyfin for Android",
        "Chromecast",
        "Tentacle for Android",
        "Tentacle for iOS",
        "Tentacle for Web",
        "Tentacle on Github",
        "Tentacle for macOS",
        "Tentacle for Windows",
        "Tentacle for Linux",
    };

    // The claim Jellyfin's authentication puts the caller's client name in
    // (Jellyfin.Api's InternalClaimTypes.Client, not referenced by plugins).
    private const string ClientClaim = "Jellyfin-Client";

    private readonly ILogger<VodWebNoDirectPlayFilter> _logger;

    public VodWebNoDirectPlayFilter(ILogger<VodWebNoDirectPlayFilter> logger)
    {
        _logger = logger;
    }

    /// <inheritdoc />
    public void OnActionExecuting(ActionExecutingContext context)
    {
    }

    /// <inheritdoc />
    public void OnActionExecuted(ActionExecutedContext context)
    {
        if (context.ActionDescriptor is not ControllerActionDescriptor action
            || !Actions.Contains((action.ControllerName, action.ActionName))
            || !IsWebPlayer(context.HttpContext.User.FindFirst(ClientClaim)?.Value))
        {
            return;
        }

        try
        {
            var publicBase = PublicBase(context.HttpContext.Request);
            switch (context.Result)
            {
                case ObjectResult { Value: PlaybackInfoResponse info }:
                    foreach (var source in info.MediaSources ?? Array.Empty<MediaSourceInfo>())
                    {
                        Turn(source, publicBase);
                    }

                    break;
                case ObjectResult { Value: LiveStreamResponse live }:
                    Turn(live.MediaSource, publicBase);
                    break;
            }
        }
        catch (Exception ex)
        {
            // Never fail a play over this: Jellyfin's answer goes out as it was.
            _logger.LogWarning(ex, "[Tentacle] Could not check {Action} for a Tentacle source", action.ActionName);
        }
    }

    // Direct play off for a Tentacle source, so the player takes Jellyfin's stream;
    // a shared live stream offered as direct play gets the address the client used.
    private void Turn(MediaSourceInfo? source, string publicBase)
    {
        if (source is null)
        {
            return;
        }

        var rebased = source.SupportsDirectPlay && source.Protocol == MediaProtocol.Http
            ? RebasedLiveStreamFile(source.Path, publicBase)
            : null;
        if (rebased is not null)
        {
            source.Path = rebased;
            _logger.LogInformation("[Tentacle] {Name}: live stream at the address the client reached Jellyfin at", source.Name);
            return;
        }

        if (!NeedsJellyfinStream(source))
        {
            return;
        }

        source.SupportsDirectPlay = false;
        _logger.LogInformation(
            "[Tentacle] {Name}: Tentacle source, the player gets it through Jellyfin (direct stream) instead of Tentacle's address",
            source.Name);
    }

    /// <summary>Whether the client plays with Jellyfin Web's player.</summary>
    public static bool IsWebPlayer(string? client)
        => client is not null && WebPlayerClients.Contains(client);

    /// <summary>
    /// Whether a media source is Tentacle VOD or a Tentacle Live TV channel
    /// offered as direct play, with Jellyfin's direct stream to fall back on.
    /// </summary>
    public static bool NeedsJellyfinStream(MediaSourceInfo source)
        => source.SupportsDirectPlay
           && source.SupportsDirectStream
           && source.Protocol == MediaProtocol.Http
           && (VodNoVideoCopyFilter.IsTentacleVodUrl(source.Path) || IsTentacleLiveUrl(source.Path));

    /// <summary>
    /// A shared live stream's address (Jellyfin's own, for local access) on
    /// <paramref name="publicBase"/> instead; null when it isn't one.
    /// </summary>
    public static string? RebasedLiveStreamFile(string? path, string publicBase)
    {
        const string Marker = "/LiveTv/LiveStreamFiles/";
        if (string.IsNullOrEmpty(path)
            || !(path.StartsWith("http://", StringComparison.OrdinalIgnoreCase) || path.StartsWith("https://", StringComparison.OrdinalIgnoreCase)))
        {
            return null;
        }

        var at = path.IndexOf(Marker, StringComparison.OrdinalIgnoreCase);
        return at < 0 ? null : publicBase + path[at..];
    }

    /// <summary>The address the client reached Jellyfin at, as a reverse proxy passed it on.</summary>
    public static string PublicBase(HttpRequest request)
    {
        static string? First(string? v) => string.IsNullOrWhiteSpace(v) ? null : v.Split(',')[0].Trim();
        var proto = First(request.Headers["X-Forwarded-Proto"]) ?? request.Scheme;
        var host = First(request.Headers["X-Forwarded-Host"]) ?? request.Host.Value;
        return $"{proto}://{host}{request.PathBase}".TrimEnd('/');
    }

    /// <summary>Whether the address is a Tentacle Live TV channel's stream.</summary>
    public static bool IsTentacleLiveUrl(string? url)
        => !string.IsNullOrEmpty(url) && TentacleLiveUrl.IsMatch(url.Trim());
}
