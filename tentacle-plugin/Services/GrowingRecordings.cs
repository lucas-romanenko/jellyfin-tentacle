using System.Collections.Concurrent;
using MediaBrowser.Controller.LiveTv;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// The byte-range lists of recordings in progress (#929, see <see cref="GrowingIndex"/>).
/// Every few seconds it follows each recording Jellyfin is writing (a .ts in its recording
/// folders, written in the last minutes, that <see cref="IRecordingsManager.GetActiveRecordingInfo"/>
/// knows), reading what was added since (still in the page cache), so a player's list is
/// ready at once, also for Watch live on a long game. A list nobody asked for in
/// <see cref="Idle"/> whose recording ended is closed.
/// </summary>
public sealed class GrowingRecordings : BackgroundService
{
    /// <summary>How long a finished recording's list stays open after its last use.</summary>
    public static readonly TimeSpan Idle = TimeSpan.FromMinutes(10);

    private const long Step = 64L << 20;          // read at most this much under the lock at a time

    private static readonly TimeSpan Every = TimeSpan.FromSeconds(4);
    private static readonly TimeSpan Fresh = TimeSpan.FromMinutes(3);

    private readonly ConcurrentDictionary<string, GrowingIndex> _lists = new(StringComparer.Ordinal);
    private readonly IRecordingsManager _recordings;
    private readonly ILogger<GrowingRecordings> _logger;

    public GrowingRecordings(IRecordingsManager recordings, ILogger<GrowingRecordings> logger)
    {
        _recordings = recordings;
        _logger = logger;
    }

    /// <summary>Whether Jellyfin is still recording into <paramref name="path"/>.</summary>
    public bool IsActive(string path) => _recordings.GetActiveRecordingInfo(path) is not null;

    /// <summary>The list of <paramref name="path"/> (opened on first use), its use noted; null when the file can't be opened.</summary>
    public GrowingIndex? Get(string path)
    {
        try
        {
            var idx = _lists.GetOrAdd(path, p => new GrowingIndex(p));
            idx.LastUsed = DateTime.UtcNow;
            return idx;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            _logger.LogWarning("[Tentacle] Recording in progress {Path}: can't be read ({Error})", path, ex.Message);
            return null;
        }
    }

    /// <summary>
    /// Reads what was added to <paramref name="idx"/>'s file: at most <paramref name="budget"/> bytes,
    /// a <see cref="Step"/> at a time, so a player's request never waits behind a long first read.
    /// </summary>
    public static void Catch(GrowingIndex idx, long budget)
    {
        for (long done = 0; done < budget;)
        {
            var before = idx.Indexed;
            idx.Pump(Math.Min(Step, budget - done));
            var read = idx.Indexed - before;
            if (read <= 0)
            {
                return;
            }

            done += read;
        }
    }

    /// <inheritdoc />
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        while (!stoppingToken.IsCancellationRequested)
        {
            try
            {
                Follow(stoppingToken);
                Close();
            }
            catch (Exception ex)
            {
                _logger.LogWarning(ex, "[Tentacle] Following the recordings in progress failed");
            }

            try
            {
                await Task.Delay(Every, stoppingToken).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                return;
            }
        }
    }

    /// <inheritdoc />
    public override void Dispose()
    {
        foreach (var idx in _lists.Values)
        {
            idx.Dispose();
        }

        _lists.Clear();
        base.Dispose();
    }

    private void Follow(CancellationToken stop)
    {
        var since = DateTime.UtcNow - Fresh;
        var options = new EnumerationOptions { RecurseSubdirectories = true, IgnoreInaccessible = true };
        foreach (var folder in _recordings.GetRecordingFolders().SelectMany(f => f.Locations ?? Array.Empty<string>()))
        {
            if (string.IsNullOrEmpty(folder) || !Directory.Exists(folder))
            {
                continue;
            }

            foreach (var file in new DirectoryInfo(folder).EnumerateFiles("*.ts", options))
            {
                if (stop.IsCancellationRequested)
                {
                    return;
                }

                if (file.LastWriteTimeUtc < since || !IsActive(file.FullName))
                {
                    continue;
                }

                var idx = _lists.GetOrAdd(file.FullName, p => new GrowingIndex(p));
                while (!stop.IsCancellationRequested)
                {
                    var before = idx.Indexed;
                    idx.Pump(Step);
                    if (idx.Indexed == before)
                    {
                        break;
                    }
                }
            }
        }
    }

    private void Close()
    {
        var old = DateTime.UtcNow - Idle;
        foreach (var (path, idx) in _lists)
        {
            if (idx.LastUsed < old && !IsActive(path) && _lists.TryRemove(path, out var gone))
            {
                gone.Dispose();
            }
        }
    }
}
