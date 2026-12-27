using System.Net.Http;
using System.Text.Json;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.LiveTv;
using MediaBrowser.Controller.MediaSegments;
using MediaBrowser.Model;
using MediaBrowser.Model.MediaSegments;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Skip intro / Skip credits: the intro and end credits Tentacle found
/// (services/segments.py: chapter marks, the same sound in two episodes,
/// credits on black) as Jellyfin media segments, so Jellyfin Web, the phone
/// apps and the TV app offer Skip intro / Skip credits and next-episode at
/// the credits. Jellyfin asks when it refreshes an item's segments; Tentacle
/// has that done (<c>/Tentacle/Segments/Refresh</c>) whenever it finds or
/// changes them. Per item: a stream and a download of one episode are two
/// items, each with its own times.
/// Skip ad break (#875): a Live TV recording's ad breaks (services/ad_breaks.py)
/// come the same way, as Commercial segments.
/// </summary>
public class SegmentProvider : IMediaSegmentProvider
{
    private static readonly HttpClient Client = new() { Timeout = TimeSpan.FromSeconds(10) };
    private readonly ILogger<SegmentProvider> _logger;
    // Asked for on first use, never in the constructor: Jellyfin builds its segment
    // providers while it builds IProviderManager, which IRecordingsManager needs too.
    // As a constructor argument that is a circular dependency and Jellyfin doesn't start.
    private readonly IServiceProvider _services;

    // Reads that failed since the last one that worked: Jellyfin's "Extract
    // media segments" task asks for every episode, so Tentacle down would be
    // one log line per episode (#1016). The first miss is logged, then one
    // line when Tentacle answers again.
    private static int _misses;

    public SegmentProvider(ILogger<SegmentProvider> logger, IServiceProvider services)
    {
        _logger = logger;
        _services = services;
    }

    /// <inheritdoc />
    public string Name => "Tentacle";

    /// <summary>Episodes (intros and credits) and Live TV recordings (ad breaks,
    /// #875) only: Tentacle looks for nothing in films (services/segments.py
    /// on_play), so asking for every film is a wasted call each (#1016).</summary>
    public ValueTask<bool> Supports(BaseItem item)
        => ValueTask.FromResult(item is Episode || RecordingFiles.IsRecording(item, _services.GetRequiredService<IRecordingsManager>()));

    /// <summary>Jellyfin 12 added this to IMediaSegmentProvider (#1013); without
    /// it the plugin fails to load there ("does not have an implementation").
    /// Public and virtual so the runtime maps it onto the interface even though
    /// the plugin is built against 10.11, where the member doesn't exist.
    /// Tentacle keeps no extracted data in Jellyfin: nothing to clean up.</summary>
    public virtual Task CleanupExtractedData(Guid itemId, CancellationToken cancellationToken) => Task.CompletedTask;

    /// <inheritdoc />
    public async Task<IReadOnlyList<MediaSegmentDto>> GetMediaSegments(MediaSegmentGenerationRequest request, CancellationToken cancellationToken)
    {
        var baseUrl = Plugin.Instance?.Configuration?.TentacleUrl?.TrimEnd('/');
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Array.Empty<MediaSegmentDto>();
        }

        try
        {
            var body = await Client.GetStringAsync($"{baseUrl}/api/segments/{request.ItemId:N}", cancellationToken).ConfigureAwait(false);
            var missed = Interlocked.Exchange(ref _misses, 0);
            if (missed > 0)
            {
                _logger.LogInformation("[Tentacle] Skip intro/credits/ad break times read from Tentacle again ({Missed} item(s) missed meanwhile)", missed);
            }

            return Parse(request.ItemId, body);
        }
        catch (Exception ex) when (!cancellationToken.IsCancellationRequested)   // the client's own timeout is a cancellation too
        {
            if (Interlocked.Increment(ref _misses) == 1)
            {
                _logger.LogInformation("[Tentacle] Skip intro/credits/ad break times for {Item} not read from Tentacle: {Error} (further misses are counted, not logged, until it answers)", request.ItemId, ex.Message);
            }

            // What Jellyfin already has: it takes an empty answer as "none left" and
            // deletes them, so a scan while Tentacle is away removed every Skip intro.
            return request.ExistingSegments;
        }
    }

    /// <summary>Tentacle's answer as Jellyfin segments.</summary>
    public static IReadOnlyList<MediaSegmentDto> Parse(Guid itemId, string json)
    {
        using var doc = JsonDocument.Parse(json);
        var list = new List<MediaSegmentDto>();
        if (!doc.RootElement.TryGetProperty("segments", out var segs) || segs.ValueKind != JsonValueKind.Array)
        {
            return list;
        }

        foreach (var s in segs.EnumerateArray())
        {
            var type = (s.TryGetProperty("type", out var t) ? t.GetString() : null) switch
            {
                "Intro" => MediaSegmentType.Intro,
                "Outro" => MediaSegmentType.Outro,
                "Commercial" => MediaSegmentType.Commercial,
                _ => (MediaSegmentType?)null,
            };
            if (type is null || !s.TryGetProperty("start_ms", out var a) || !s.TryGetProperty("end_ms", out var b))
            {
                continue;
            }

            var start = a.GetInt64() * TimeSpan.TicksPerMillisecond;
            var end = b.GetInt64() * TimeSpan.TicksPerMillisecond;
            if (end <= start)
            {
                continue;
            }

            list.Add(new MediaSegmentDto { ItemId = itemId, Type = type.Value, StartTicks = start, EndTicks = end });
        }

        return list;
    }
}
