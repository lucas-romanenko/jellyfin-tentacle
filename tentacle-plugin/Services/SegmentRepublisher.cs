using System.Collections.Concurrent;
using System.Threading.Channels;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.MediaSegments;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Skip intro / Skip credits come back after Jellyfin drops them (#1014).
/// When a file's modification time changes (a rewritten .strm: a provider
/// relink, a new VOD address or token secret), Jellyfin's next scan logs
/// "File changed, pruning extracted data" and deletes the item's media
/// segments, then raises ItemUpdated with MetadataImport. Tentacle's own
/// times haven't changed, so it never calls /Tentacle/Segments/Refresh for
/// the item again, and the buttons were gone until Jellyfin's 12-hourly
/// Media Segment Scan. Here an episode or film updated that way with no
/// segments left asks the segment providers again, one item at a time off
/// the scan's thread (the Tentacle provider is a local lookup).
/// </summary>
public sealed class SegmentRepublisher : IHostedService
{
    private readonly ILibraryManager _libraryManager;
    private readonly IMediaSegmentManager _segments;
    private readonly ILogger<SegmentRepublisher> _logger;
    private readonly Channel<Guid> _queue = Channel.CreateUnbounded<Guid>(new UnboundedChannelOptions { SingleReader = true });
    private readonly ConcurrentDictionary<Guid, byte> _queued = new();
    private readonly CancellationTokenSource _stop = new();
    private Task? _worker;

    public SegmentRepublisher(ILibraryManager libraryManager, IMediaSegmentManager segments, ILogger<SegmentRepublisher> logger)
    {
        _libraryManager = libraryManager;
        _segments = segments;
        _logger = logger;
    }

    /// <summary>An update that may have pruned the item's segments: an episode or film, real, MetadataImport.</summary>
    public static bool MayHaveLostSegments(BaseItem? item, ItemUpdateType reason)
        => item is Episode or Movie
           && !item.IsVirtualItem
           && !string.IsNullOrEmpty(item.Path)
           && reason.HasFlag(ItemUpdateType.MetadataImport);

    public Task StartAsync(CancellationToken cancellationToken)
    {
        _libraryManager.ItemUpdated += OnItemUpdated;
        _worker = Task.Run(() => WorkAsync(_stop.Token), CancellationToken.None);
        return Task.CompletedTask;
    }

    public async Task StopAsync(CancellationToken cancellationToken)
    {
        _libraryManager.ItemUpdated -= OnItemUpdated;
        _queue.Writer.TryComplete();
        _stop.Cancel();
        if (_worker is not null)
        {
            try
            {
                await _worker.WaitAsync(cancellationToken).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
            }
        }
    }

    private void OnItemUpdated(object? sender, ItemChangeEventArgs e)
    {
        try
        {
            if (MayHaveLostSegments(e.Item, e.UpdateReason) && !_segments.HasSegments(e.Item.Id) && _queued.TryAdd(e.Item.Id, 0))
            {
                _queue.Writer.TryWrite(e.Item.Id);
            }
        }
        catch (Exception ex)
        {
            _logger.LogDebug(ex, "[Tentacle] Skip intro/credits: {Item} not queued", e.Item?.Name);
        }
    }

    private async Task WorkAsync(CancellationToken ct)
    {
        try
        {
            await foreach (var id in _queue.Reader.ReadAllAsync(ct).ConfigureAwait(false))
            {
                _queued.TryRemove(id, out _);
                try
                {
                    if (_libraryManager.GetItemById(id) is not { } item || _segments.HasSegments(id))
                    {
                        continue;
                    }

                    await _segments.RunSegmentPluginProviders(item, _libraryManager.GetLibraryOptions(item), false, ct).ConfigureAwait(false);
                    if (_segments.HasSegments(id))
                    {
                        _logger.LogInformation("[Tentacle] Skip intro/credits: media segments of {Item} published again after its file changed", item.Name);
                    }
                }
                catch (Exception ex) when (ex is not OperationCanceledException)
                {
                    _logger.LogWarning(ex, "[Tentacle] Skip intro/credits: media segments of {Id} not published again", id);
                }
            }
        }
        catch (OperationCanceledException)
        {
        }
    }
}
