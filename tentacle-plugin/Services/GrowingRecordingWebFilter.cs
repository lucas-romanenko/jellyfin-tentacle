using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.LiveTv;
using MediaBrowser.Controller.Net;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Jellyfin Web plays a recording in progress from Tentacle's byte-range list of its file
/// (<c>/Tentacle/Recordings/{id}/growing.m3u8</c>, #929) instead of Jellyfin's 10× remux.
///
/// How: an MVC filter on <c>POST /Items/{id}/PlaybackInfo</c> and <c>/LiveStreams/Open</c>. When Jellyfin answered for a
/// recording it is still writing, the infinite media source's TranscodingUrl (Jellyfin's
/// <c>live.m3u8</c>) becomes the list's; the player (hls.js, or Safari's own HLS) reads it
/// as it would Jellyfin's. Only when a browser can play the file as it is: H.264 video and
/// AAC LC audio (what hls.js and every browser take), and only when Jellyfin itself would
/// have copied the streams (<see cref="GrowingCopyRule"/>: no bitrate cap under the file's
/// rate, the first audio track, no burned-in subtitle). Anything else (HEVC, AC-3, MPEG audio,
/// AAC Main, a file not read yet) keeps Jellyfin's remux, which re-encodes what it must.
/// Only Jellyfin Web: other clients keep Jellyfin's answer and may ask for the list themselves.
/// Never fails a play: any problem leaves Jellyfin's answer as it was.
/// </summary>
public sealed class GrowingRecordingWebFilter : IAsyncActionFilter
{
    private const string WebClient = "Jellyfin Web";
    private const string ClientClaim = "Jellyfin-Client";

    private readonly ILibraryManager _libraryManager;
    private readonly IRecordingsManager _recordingsManager;
    private readonly IAuthorizationContext _authContext;
    private readonly GrowingRecordings _lists;
    private readonly ILogger<GrowingRecordingWebFilter> _logger;

    public GrowingRecordingWebFilter(
        ILibraryManager libraryManager,
        IRecordingsManager recordingsManager,
        IAuthorizationContext authContext,
        GrowingRecordings lists,
        ILogger<GrowingRecordingWebFilter> logger)
    {
        _libraryManager = libraryManager;
        _recordingsManager = recordingsManager;
        _authContext = authContext;
        _lists = lists;
        _logger = logger;
    }

    /// <summary>Whether a browser plays a file with this video and these audio streams as it is.</summary>
    public static bool BrowserPlays(string? video, IReadOnlyList<string> audio)
        => video == "h264" && audio.Count > 0 && audio.All(a => a == "aac-lc");

    /// <summary>The list's address for a recording, with the caller's token (hls.js sends no header).</summary>
    public static string ListUrl(Guid itemId, string? token)
        => "/Tentacle/Recordings/" + itemId.ToString("N") + "/growing.m3u8"
           + (string.IsNullOrEmpty(token) ? string.Empty : "?ApiKey=" + Uri.EscapeDataString(token));

    // The player's bitrate cap, as PlaybackInfo / LiveStreams/Open were asked (query or body); 0 = none.
    private static long MaxBitrate(ActionExecutingContext context)
    {
        foreach (var (k, v) in context.ActionArguments)
        {
            if (k.Equals("maxStreamingBitrate", StringComparison.OrdinalIgnoreCase) && v is int q && q > 0)
            {
                return q;
            }

            if (v is not null && v.GetType().GetProperty("MaxStreamingBitrate")?.GetValue(v) is int b && b > 0)
            {
                return b;
            }
        }

        return 0;
    }

    // PlaybackInfo names the item in its route; LiveStreams/Open in its query or its body.
    private static Guid ItemId(ActionExecutingContext context)
    {
        var args = context.ActionArguments;
        if (args.TryGetValue("itemId", out var id) && id is Guid fromArg && fromArg != Guid.Empty)
        {
            return fromArg;
        }

        return args.TryGetValue("openLiveStreamDto", out var body) && body is not null
               && body.GetType().GetProperty("ItemId")?.GetValue(body) is Guid fromBody ? fromBody : Guid.Empty;
    }

    /// <inheritdoc />
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        if (context.ActionDescriptor is not ControllerActionDescriptor action
            || action.ControllerName != "MediaInfo"
            || action.ActionName is not ("GetPostedPlaybackInfo" or "OpenLiveStream")
            || !string.Equals(context.HttpContext.User.FindFirst(ClientClaim)?.Value, WebClient, StringComparison.Ordinal))
        {
            await next().ConfigureAwait(false);
            return;
        }

        var executed = await next().ConfigureAwait(false);
        try
        {
            var sources = executed.Result is ObjectResult { Value: { } value } ? value switch
            {
                PlaybackInfoResponse info => info.MediaSources ?? Array.Empty<MediaSourceInfo>(),
                LiveStreamResponse { MediaSource: { } live } => new[] { live },
                _ => Array.Empty<MediaSourceInfo>(),
            } : Array.Empty<MediaSourceInfo>();
            var itemId = ItemId(context);
            if (sources.Count == 0 || itemId == Guid.Empty
                || _libraryManager.GetItemById(itemId) is not Video item
                || !RecordingFiles.IsRecording(item, _recordingsManager)
                || !_lists.IsActive(item.Path))
            {
                return;
            }

            var idx = _lists.Get(item.Path, active: true);
            if (idx is null)
            {
                return;
            }

            if (idx.Video is null)
            {
                idx.Pump(8L << 20);       // the PMT and the first audio packets
            }

            if (!BrowserPlays(idx.Video, idx.Audio))
            {
                _logger.LogInformation(
                    "[Tentacle] Recording in progress {Id}: {Video} / {Audio}, Jellyfin's remux plays it",
                    itemId, idx.Video ?? "unknown", string.Join(",", idx.Audio));
                return;
            }

            var token = (await _authContext.GetAuthorizationInfo(context.HttpContext).ConfigureAwait(false)).Token;
            var seconds = idx.Seconds;
            var fileBitrate = seconds > 30 ? (long)(idx.Indexed * 8 / seconds) : 0;
            var maxBitrate = MaxBitrate(context);
            foreach (var source in sources)
            {
                if (source.IsInfiniteStream && !string.IsNullOrEmpty(source.TranscodingUrl)
                    && string.Equals(source.TranscodingSubProtocol.ToString(), "hls", StringComparison.OrdinalIgnoreCase))
                {
                    var firstAudio = source.MediaStreams?.Where(m => m.Type == MediaStreamType.Audio).OrderBy(m => m.Index)
                        .Select(m => (int?)m.Index).FirstOrDefault();
                    if (!GrowingCopyRule.MayUseList(source.TranscodingUrl, firstAudio, fileBitrate, maxBitrate))
                    {
                        _logger.LogInformation(
                            "[Tentacle] Recording in progress {Id}: Jellyfin changes a stream for this player, its remux plays it", itemId);
                        continue;
                    }

                    source.TranscodingUrl = ListUrl(itemId, token);
                    source.TranscodingContainer = "ts";
                }
            }
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not offer the byte-range list of a recording in progress");
        }
    }
}
