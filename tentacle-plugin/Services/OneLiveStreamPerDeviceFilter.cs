using System.Collections.Concurrent;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.LiveTv;
using MediaBrowser.Controller.MediaEncoding;
using MediaBrowser.Controller.Session;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.MediaInfo;
using MediaBrowser.Model.Session;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// One device holds at most one Live TV stream: when a device opens a
/// channel, the live streams it opened before are closed first (their
/// transcodes stopped), so a channel switch never holds two provider
/// connections, not even for the seconds until the old player reports that
/// it stopped.
///
/// Why: many IPTV accounts allow one connection at a time. Jellyfin opens
/// the new channel's stream on <c>PlaybackInfo</c> and closes the old one
/// only when the client reports the old play stopped. Jellyfin Web opens
/// first and stops after; a player that is still retrying, or one left in
/// another tab of the same browser, may never report. Meanwhile the account
/// has two streams: the provider refuses or cuts the new one, Jellyfin
/// Web's retries restart it every couple of seconds (the "plays half a
/// second, then loading" loop) and the old one keeps playing unseen.
///
/// How: an MVC filter on <c>POST /Items/{id}/PlaybackInfo</c> (asked to
/// open the stream: AutoOpenLiveStream) and
/// <c>/LiveStreams/Open</c>. Before Jellyfin opens a channel for a device
/// (the device id of the caller's token), it kills that device's
/// transcodes of the streams it remembers for the device and closes those
/// streams; after Jellyfin answered, it remembers the live stream the
/// answer opened. A request that names a live stream it already has (a
/// retry with other settings, a seek) reuses that stream and closes
/// nothing, and so does a request for the channel the device already has
/// (the TV app asks afresh, without the stream's id, for an audio track or
/// subtitle change). A stream other devices share is only given up by this
/// one (its consumer count goes down once). API-key callers without a
/// device id are left alone. Devices are separate: two people, or one
/// person on two devices, each keep their own stream. Tabs of one browser
/// share a device id: the newest channel wins.
///
/// A tune given up before the picture (TV #176: Back, Home or standby while
/// the channel opens): Jellyfin finishes opening the stream anyway (it opens
/// with no cancellation) and the player never reports it, so nothing would
/// close it until that device opened another channel. Each stream the filter
/// remembers is looked at again <see cref="UnusedGrace"/> after it opened:
/// when no session of the device plays it and no transcode reads it, the
/// device's share is given back the same way (once; a recording sharing the
/// stream keeps it). While only a transcode reads it (a player that left
/// right after its transcode started, before reporting), it is looked at
/// again every <see cref="UnusedGrace"/> until a session reports it or the
/// transcode is gone. Done here rather than by the app so the share is only
/// ever given back by one party.
///
/// A share is given back only while the device still holds it (#794). A
/// player that reported its stop has already given its share back
/// (Jellyfin's stop closes the stream once): the filter sees the stop (the
/// stop request itself, and Jellyfin's PlaybackStopped for any other stop)
/// and from then on only asks the session manager, which releases nothing
/// it no longer holds. Otherwise the switch or the 45 s check took a second
/// share, and a stream shared with a recording of the channel or another TV
/// closed under it (the recording stops being written and still says
/// recording). And M3U live stream ids are one per channel, so a remembered
/// id also names any later stream of that channel: only the stream object
/// the device opened is ever given back.
///
/// Every open is a share of its own (#909). The TV app's guide preview and
/// its player are one Jellyfin session, and Jellyfin keeps one play session
/// per session and stream: when both hold the same channel (Back from the
/// player into the guide with focus on it), the first stop report releases
/// one share and the second releases nothing, so the stream ran for hours
/// with no viewer. A stop report that names its stream and released nothing
/// gives that play session's share back here; a channel switch gives back
/// every share the device still holds.
///
/// A player can also report late (flicking through channels): its start, its
/// progress and its stop arrive after this filter gave its share back. Jellyfin
/// ties the stream to the session on a start or progress report and releases a
/// share on the stop, so the second release took someone else's: a recording
/// of that channel ended the moment the TV flicked past it. A report of a play
/// session whose share was given back here therefore no longer names the
/// stream (the play itself is still reported).
/// </summary>
public sealed class OneLiveStreamPerDeviceFilter : IAsyncActionFilter
{
    private static readonly HashSet<(string Controller, string Action)> Actions = new()
    {
        ("MediaInfo", "GetPostedPlaybackInfo"),
        ("MediaInfo", "OpenLiveStream"),
    };

    // A player's stop report (Jellyfin gives the device's share back on it)
    private static readonly HashSet<(string Controller, string Action)> StopActions = new()
    {
        ("Playstate", "ReportPlaybackStopped"),
        ("Playstate", "OnPlaybackStopped"),
        ("Playstate", "OnPlaybackStoppedLegacy"),
    };

    // Every report of a player: each may name the live stream it plays
    private static readonly HashSet<(string Controller, string Action)> ReportActions = new(StopActions)
    {
        ("Playstate", "ReportPlaybackStart"),
        ("Playstate", "ReportPlaybackProgress"),
        ("Playstate", "OnPlaybackStart"),
        ("Playstate", "OnPlaybackStartLegacy"),
        ("Playstate", "OnPlaybackProgress"),
        ("Playstate", "OnPlaybackProgressLegacy"),
    };

    // The claim Jellyfin's authentication puts the caller's device id in
    // (Jellyfin.Api's InternalClaimTypes.DeviceId, not referenced by plugins).
    private const string DeviceIdClaim = "Jellyfin-DeviceId";

    private readonly ILibraryManager _libraryManager;
    private readonly IMediaSourceManager _mediaSourceManager;
    private readonly ISessionManager _sessionManager;
    private readonly ITranscodeManager _transcodeManager;
    private readonly IServerApplicationHost _appHost;
    private readonly ILogger<OneLiveStreamPerDeviceFilter> _logger;

    // device id → the shares of live streams Jellyfin opened for it, one per open
    private readonly ConcurrentDictionary<string, ConcurrentDictionary<Opened, byte>> _streams =
        new(StringComparer.OrdinalIgnoreCase);

    // device id → the shares this filter gave back (or found gone), newest last
    private readonly ConcurrentDictionary<string, ConcurrentQueue<Opened>> _givenBack = new(StringComparer.OrdinalIgnoreCase);

    // One channel open at a time per device (a double click opens two otherwise)
    private readonly ConcurrentDictionary<string, SemaphoreSlim> _locks = new(StringComparer.OrdinalIgnoreCase);

    public OneLiveStreamPerDeviceFilter(
        ILibraryManager libraryManager,
        IMediaSourceManager mediaSourceManager,
        ISessionManager sessionManager,
        ITranscodeManager transcodeManager,
        IServerApplicationHost appHost,
        ILogger<OneLiveStreamPerDeviceFilter> logger)
    {
        _libraryManager = libraryManager;
        _mediaSourceManager = mediaSourceManager;
        _sessionManager = sessionManager;
        _transcodeManager = transcodeManager;
        _appHost = appHost;
        _logger = logger;
        _sessionManager.PlaybackStopped += OnPlaybackStopped;
        _sessionManager.SessionEnded += OnSessionEnded;
    }

    // How long a device has to start playing a stream it opened
    internal static readonly TimeSpan UnusedGrace = TimeSpan.FromSeconds(45);

    // How many given back shares are kept per device for late reports
    private const int GivenBackKept = 50;

    // A share of a live stream a device opened: the stream's id, its play
    // session, its channel, the stream object Jellyfin opened, and whether
    // the player reported its stop
    private sealed class Opened(string liveStreamId, string playSessionId, Guid channelId, ILiveStream stream)
    {
        public string LiveStreamId { get; } = liveStreamId;

        public string PlaySessionId { get; } = playSessionId;

        public Guid ChannelId { get; } = channelId;

        public ILiveStream Stream { get; } = stream;

        public volatile bool Stopped;
    }

    /// <inheritdoc />
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        string? deviceId = null;
        var channelId = Guid.Empty;
        var playSessionId = string.Empty;
        try
        {
            if (context.ActionDescriptor is ControllerActionDescriptor report
                && ReportActions.Contains((report.ControllerName, report.ActionName)))
            {
                LeaveOutGivenBackStream(context);
            }

            if (context.ActionDescriptor is ControllerActionDescriptor stop
                && StopActions.Contains((stop.ControllerName, stop.ActionName)))
            {
                await OnStopRequest(context, next).ConfigureAwait(false);
                return;
            }

            if (context.ActionDescriptor is ControllerActionDescriptor action
                && Actions.Contains((action.ControllerName, action.ActionName)))
            {
                channelId = OpenedChannel(action.ActionName, context.ActionArguments, out playSessionId);
                deviceId = channelId == Guid.Empty ? null : context.HttpContext.User.FindFirst(DeviceIdClaim)?.Value;

                // An API key without a device id gets the server's own id:
                // all such callers would be one "device"
                if (string.Equals(deviceId, _appHost.SystemId, StringComparison.OrdinalIgnoreCase))
                {
                    deviceId = null;
                }
            }
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not check whether a play request opens a Live TV channel");
        }

        if (string.IsNullOrEmpty(deviceId))
        {
            await next().ConfigureAwait(false);
            return;
        }

        var gate = _locks.GetOrAdd(deviceId, _ => new SemaphoreSlim(1, 1));
        await gate.WaitAsync().ConfigureAwait(false);
        try
        {
            await CloseStreamsOf(deviceId, channelId).ConfigureAwait(false);
            var executed = await next().ConfigureAwait(false);
            Remember(deviceId, channelId, playSessionId, executed);
        }
        finally
        {
            gate.Release();
        }
    }

    // The channel the request opens a stream of, or Guid.Empty: the item is
    // a channel, PlaybackInfo is asked to open it (AutoOpenLiveStream), and
    // the request doesn't name a live stream it already has.
    private Guid OpenedChannel(string actionName, IDictionary<string, object?> args, out string playSessionId)
    {
        playSessionId = string.Empty;
        var body = args.TryGetValue("playbackInfoDto", out var b) ? b
            : args.TryGetValue("openLiveStreamDto", out var o) ? o : null;

        var liveStreamId = args.TryGetValue("liveStreamId", out var q) ? q as string : null;
        if (string.IsNullOrEmpty(liveStreamId) && body is not null)
        {
            liveStreamId = body.GetType().GetProperty("LiveStreamId")?.GetValue(body) as string;
        }

        if (!string.IsNullOrEmpty(liveStreamId))
        {
            return Guid.Empty;
        }

        if (actionName == "GetPostedPlaybackInfo")
        {
            // only asked about the channel: nothing opens
            var autoOpen = (args.TryGetValue("autoOpenLiveStream", out var a) && a is true)
                || body?.GetType().GetProperty("AutoOpenLiveStream")?.GetValue(body) is true;
            if (!autoOpen)
            {
                return Guid.Empty;
            }
        }
        else
        {
            // LiveStreams/Open names its play session (PlaybackInfo's comes with the answer)
            playSessionId = (args.TryGetValue("playSessionId", out var ps) ? ps as string : null)
                ?? body?.GetType().GetProperty("PlaySessionId")?.GetValue(body) as string
                ?? string.Empty;
        }

        Guid itemId = Guid.Empty;
        if (args.TryGetValue("itemId", out var id) && id is Guid fromRoute)
        {
            itemId = fromRoute;
        }
        else if (body?.GetType().GetProperty("ItemId")?.GetValue(body) is Guid fromBody)
        {
            itemId = fromBody;
        }

        return itemId != Guid.Empty && _libraryManager.GetItemById(itemId) is LiveTvChannel ? itemId : Guid.Empty;
    }

    private async Task CloseStreamsOf(string deviceId, Guid channelId)
    {
        if (!_streams.TryGetValue(deviceId, out var open) || open.IsEmpty)
        {
            return;
        }

        foreach (var opened in open.Keys.ToArray())
        {
            // The same channel again (the TV app asks afresh for an audio
            // track or subtitle change): Jellyfin shares the open stream
            if (opened.ChannelId == channelId)
            {
                continue;
            }

            open.TryRemove(opened, out _);
            await CloseOne(deviceId, opened, "opens another channel").ConfigureAwait(false);
        }
    }

    // Give back a device's share of a live stream it opened (already taken
    // off the device's list): its transcode stopped, its consumer once.
    private async Task CloseOne(string deviceId, Opened opened, string why)
    {
        var liveStreamId = opened.LiveStreamId;
        // First: a report of this play that arrives from now on is late
        KeepGivenBack(deviceId, opened);

        // Already closed (the player stopped), or a later stream of the
        // channel under the same id: not this device's
        var stream = _mediaSourceManager.GetLiveStreamInfo(liveStreamId);
        if (stream is null || !ReferenceEquals(stream, opened.Stream))
        {
            return;
        }

        try
        {
            _logger.LogInformation(
                "[Tentacle] Device {Device} {Why}: closing its live stream {LiveStream}",
                deviceId,
                why,
                liveStreamId);
            if (!string.IsNullOrEmpty(opened.PlaySessionId))
            {
                await _transcodeManager.KillTranscodingJobs(deviceId, opened.PlaySessionId, _ => true).ConfigureAwait(false);
            }

            // This device's share of the stream, once: through the session
            // manager when a player reported it (it then won't close it a
            // second time on its stop), else straight away. A stream
            // others share stays open for them. After a reported stop only
            // the session manager: the stop gave the share back already.
            var consumers = stream.ConsumerCount;
            if (!string.IsNullOrEmpty(opened.PlaySessionId))
            {
                await _sessionManager.CloseLiveStreamIfNeededAsync(liveStreamId, opened.PlaySessionId).ConfigureAwait(false);
            }

            if (!opened.Stopped
                && ReferenceEquals(_mediaSourceManager.GetLiveStreamInfo(liveStreamId), stream)
                && stream.ConsumerCount == consumers)
            {
                await _mediaSourceManager.CloseLiveStream(liveStreamId).ConfigureAwait(false);
            }

            _logger.LogInformation(
                "[Tentacle] Live stream {LiveStream}: consumer count {Before} -> {After}",
                liveStreamId,
                consumers,
                ReferenceEquals(_mediaSourceManager.GetLiveStreamInfo(liveStreamId), stream) ? stream.ConsumerCount : 0);
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not close live stream {LiveStream}", liveStreamId);
        }
    }

    private void KeepGivenBack(string deviceId, Opened opened)
    {
        if (string.IsNullOrEmpty(opened.PlaySessionId))
        {
            return;
        }

        var given = _givenBack.GetOrAdd(deviceId, _ => new ConcurrentQueue<Opened>());
        given.Enqueue(opened);
        while (given.Count > GivenBackKept && given.TryDequeue(out _))
        {
        }
    }

    // A late report of a play session whose share of the stream was given
    // back: without the stream's id Jellyfin neither ties the stream to the
    // session again nor releases another share of it.
    private void LeaveOutGivenBackStream(ActionExecutingContext context)
    {
        var deviceId = context.HttpContext.User.FindFirst(DeviceIdClaim)?.Value;
        if (string.IsNullOrEmpty(deviceId) || !_givenBack.TryGetValue(deviceId, out var given))
        {
            return;
        }

        var args = context.ActionArguments;
        var body = args.Values.FirstOrDefault(a => a is PlaybackProgressInfo or PlaybackStopInfo);
        var (playSessionId, liveStreamId) = body switch
        {
            PlaybackProgressInfo progress => (progress.PlaySessionId, progress.LiveStreamId),
            PlaybackStopInfo stopped => (stopped.PlaySessionId, stopped.LiveStreamId),
            _ => (args.TryGetValue("playSessionId", out var ps) ? ps as string : null,
                  args.TryGetValue("liveStreamId", out var ls) ? ls as string : null),
        };
        if (string.IsNullOrEmpty(playSessionId) || string.IsNullOrEmpty(liveStreamId)
            || !given.Any(o => Same(o, playSessionId, liveStreamId))
            || (_streams.TryGetValue(deviceId, out var open) && open.Keys.Any(o => Same(o, playSessionId, liveStreamId))))
        {
            return;     // never given back, or opened again under the same play session
        }

        switch (body)
        {
            case PlaybackProgressInfo progress:
                progress.LiveStreamId = null;
                break;
            case PlaybackStopInfo stopped:
                stopped.LiveStreamId = null;
                break;
            default:
                args["liveStreamId"] = null;
                break;
        }

        _logger.LogInformation(
            "[Tentacle] Device {Device}: late report of play session {PlaySession}, its share of live stream {LiveStream} was given back already",
            deviceId,
            playSessionId,
            liveStreamId);
    }

    private static bool Same(Opened opened, string playSessionId, string liveStreamId)
        => string.Equals(opened.PlaySessionId, playSessionId, StringComparison.OrdinalIgnoreCase)
            && string.Equals(opened.LiveStreamId, liveStreamId, StringComparison.OrdinalIgnoreCase);

    private void Remember(string deviceId, Guid channelId, string playSessionId, ActionExecutedContext executed)
    {
        if (executed.Result is not ObjectResult { Value: { } value })
        {
            return;
        }

        var opened = new List<(string LiveStreamId, string PlaySessionId)>();
        switch (value)
        {
            case PlaybackInfoResponse info:
                foreach (var source in info.MediaSources ?? Array.Empty<MediaSourceInfo>())
                {
                    if (!string.IsNullOrEmpty(source.LiveStreamId))
                    {
                        opened.Add((source.LiveStreamId, info.PlaySessionId ?? string.Empty));
                    }
                }

                break;
            case LiveStreamResponse live when !string.IsNullOrEmpty(live.MediaSource?.LiveStreamId):
                opened.Add((live.MediaSource.LiveStreamId, playSessionId));
                break;
        }

        if (opened.Count == 0)
        {
            return;
        }

        var open = _streams.GetOrAdd(deviceId, _ => new ConcurrentDictionary<Opened, byte>());
        foreach (var (liveStreamId, session) in opened)
        {
            var stream = _mediaSourceManager.GetLiveStreamInfo(liveStreamId);
            if (stream is null)
            {
                continue;
            }

            // Each open is a consumer of its own, also the same channel again
            // while the device still plays it (#909); stopped shares and
            // older streams under the same id go, they're no longer its own
            foreach (var had in open.Keys)
            {
                if (had.LiveStreamId == liveStreamId && (had.Stopped || !ReferenceEquals(had.Stream, stream)))
                {
                    open.TryRemove(had, out _);
                }
            }

            var entry = new Opened(liveStreamId, session, channelId, stream);
            if (open.TryAdd(entry, 0))
            {
                _ = CloseIfUnusedLater(deviceId, entry);
            }
        }
    }

    // The stop request ran (Jellyfin gave the device's share back): its play
    // session's streams are no longer this device's to give back. Marked
    // before the answer, so the next channel the player opens already sees it.
    //
    // #909: Jellyfin releases a stream on a stop only through the one play
    // session it keeps per session and stream, so the second of two shares
    // one device holds (the TV's guide preview and player) is released by
    // nobody. A stop naming its stream whose count didn't move gives this
    // play session's share back once.
    private async Task OnStopRequest(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        string? deviceId = null;
        string? playSessionId = null;
        var held = new List<Opened>();
        try
        {
            var args = context.ActionArguments;
            var body = args.TryGetValue("playbackStopInfo", out var b) ? b : null;
            playSessionId = (args.TryGetValue("playSessionId", out var ps) ? ps as string : null)
                ?? body?.GetType().GetProperty("PlaySessionId")?.GetValue(body) as string;
            var liveStreamId = (args.TryGetValue("liveStreamId", out var q) ? q as string : null)
                ?? body?.GetType().GetProperty("LiveStreamId")?.GetValue(body) as string;
            deviceId = context.HttpContext.User.FindFirst(DeviceIdClaim)?.Value;
            if (!string.IsNullOrEmpty(deviceId) && !string.IsNullOrEmpty(playSessionId) && !string.IsNullOrEmpty(liveStreamId)
                && _streams.TryGetValue(deviceId, out var open))
            {
                foreach (var share in open.Keys)
                {
                    if (!share.Stopped
                        && string.Equals(share.PlaySessionId, playSessionId, StringComparison.OrdinalIgnoreCase)
                        && string.Equals(share.LiveStreamId, liveStreamId, StringComparison.OrdinalIgnoreCase))
                    {
                        held.Add(share);
                    }
                }
            }
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not check a Live TV stop");
        }

        if (held.Count == 0)
        {
            await next().ConfigureAwait(false);
            MarkStoppedSafely(deviceId ?? context.HttpContext.User.FindFirst(DeviceIdClaim)?.Value, playSessionId);
            return;
        }

        // Under the device's lock, so its own opens don't move the count meanwhile
        var gate = _locks.GetOrAdd(deviceId!, _ => new SemaphoreSlim(1, 1));
        await gate.WaitAsync().ConfigureAwait(false);
        try
        {
            var counts = held.Select(share => (Share: share, Before: share.Stream.ConsumerCount)).ToList();
            await next().ConfigureAwait(false);
            MarkStoppedSafely(deviceId, playSessionId);
            foreach (var (share, before) in counts)
            {
                try
                {
                    if (ReferenceEquals(_mediaSourceManager.GetLiveStreamInfo(share.LiveStreamId), share.Stream)
                        && share.Stream.ConsumerCount == before)
                    {
                        _logger.LogInformation(
                            "[Tentacle] Device {Device} stopped play session {PlaySession}, which released nothing: giving back its share of live stream {LiveStream}",
                            deviceId,
                            playSessionId,
                            share.LiveStreamId);
                        await _mediaSourceManager.CloseLiveStream(share.LiveStreamId).ConfigureAwait(false);
                    }
                }
                catch (Exception ex)
                {
                    _logger.LogWarning(ex, "[Tentacle] Could not close live stream {LiveStream}", share.LiveStreamId);
                }
            }
        }
        finally
        {
            gate.Release();
        }
    }

    private void MarkStoppedSafely(string? deviceId, string? playSessionId)
    {
        try
        {
            MarkStopped(deviceId, playSessionId);
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not check a Live TV stop");
        }
    }

    // Any other stop (a session that ended, a stop over the websocket)
    private void OnPlaybackStopped(object? sender, PlaybackStopEventArgs e)
    {
        try
        {
            MarkStopped(e.DeviceId, e.PlaySessionId);
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not check a Live TV stop");
        }
    }

    // A session that ended: Jellyfin gave back the stream its play state
    // named, and which share that was isn't known, so none of the device's
    // shares is given back by a stop report again (#909: never twice). A
    // session that never reported a stream gave back nothing (Jellyfin closes
    // only the play state's stream, #991): its shares stay for the 45 s check.
    private void OnSessionEnded(object? sender, SessionEventArgs e)
    {
        try
        {
            var deviceId = e.SessionInfo?.DeviceId;
            if (string.IsNullOrEmpty(deviceId) || string.IsNullOrEmpty(e.SessionInfo?.PlayState?.LiveStreamId))
            {
                return;
            }

            if (_streams.TryGetValue(deviceId, out var open))
            {
                foreach (var opened in open.Keys)
                {
                    opened.Stopped = true;
                }
            }
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not check a Live TV stop");
        }
    }

    private void MarkStopped(string? deviceId, string? playSessionId)
    {
        if (string.IsNullOrEmpty(deviceId) || string.IsNullOrEmpty(playSessionId)
            || !_streams.TryGetValue(deviceId, out var open))
        {
            return;
        }

        foreach (var opened in open.Keys)
        {
            if (string.Equals(opened.PlaySessionId, playSessionId, StringComparison.OrdinalIgnoreCase))
            {
                opened.Stopped = true;
            }
        }
    }

    // TV #176: a stream the device opened but never played is given back.
    // A transcode alone doesn't make it played for good: a player that left
    // right after the transcode started (Jellyfin Web on a phone, gone 15 s
    // after opening a channel, 30 Nov 2026) leaves one running until
    // Jellyfin's kill timer stops it, a minute or two later, so the stream is
    // looked at again every UnusedGrace while only a transcode reads it.
    private async Task CloseIfUnusedLater(string deviceId, Opened opened)
    {
        var liveStreamId = opened.LiveStreamId;
        try
        {
            while (true)
            {
                await Task.Delay(UnusedGrace).ConfigureAwait(false);
                var gate = _locks.GetOrAdd(deviceId, _ => new SemaphoreSlim(1, 1));
                await gate.WaitAsync().ConfigureAwait(false);
                try
                {
                    // Still this device's (not closed by a channel switch meanwhile,
                    // not stopped: played and given back), still the stream it
                    // opened, and unplayed
                    if (!_streams.TryGetValue(deviceId, out var open)
                        || !open.ContainsKey(opened)
                        || opened.Stopped
                        || !ReferenceEquals(_mediaSourceManager.GetLiveStreamInfo(liveStreamId), opened.Stream)
                        || Reported(deviceId, liveStreamId, opened))
                    {
                        return;
                    }

                    if (Transcoding(opened))
                    {
                        continue;
                    }

                    open.TryRemove(opened, out _);
                    await CloseOne(deviceId, opened, "never played the channel it opened").ConfigureAwait(false);
                    return;
                }
                finally
                {
                    gate.Release();
                }
            }
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not check whether live stream {LiveStream} is played", liveStreamId);
        }
    }

    // Played: a session of the device reports the stream or the channel.
    private bool Reported(string deviceId, string liveStreamId, Opened opened)
    {
        foreach (var session in _sessionManager.Sessions)
        {
            if (!string.Equals(session.DeviceId, deviceId, StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            if (string.Equals(session.PlayState?.LiveStreamId, liveStreamId, StringComparison.OrdinalIgnoreCase)
                || (session.NowPlayingItem is { } item && item.Id == opened.ChannelId))
            {
                return true;
            }
        }

        return false;
    }

    // A transcode of its play session still runs (it may yet be reported)
    private bool Transcoding(Opened opened)
        => !string.IsNullOrEmpty(opened.PlaySessionId) && _transcodeManager.GetTranscodingJob(opened.PlaySessionId) is not null;
}
