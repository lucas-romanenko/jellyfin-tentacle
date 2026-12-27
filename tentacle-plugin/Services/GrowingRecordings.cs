using System.Collections.Concurrent;
using MediaBrowser.Controller.LiveTv;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// The byte-range lists of recordings in progress (#929, see <see cref="GrowingIndex"/>).
/// Every few seconds it follows each recording Jellyfin is writing (a .ts in its recording
/// folders, written in the last minutes, that <see cref="IRecordingsManager.GetActiveRecordingInfo"/>
/// knows; the folders are listed for new ones every 30 s), reading what was added since (still in the page cache), so a player's list is
/// ready at once, also for Watch live on a long game. A list nobody asked for in
/// <see cref="Idle"/> whose recording ended is closed, and never opened again: the file at that
/// path may by then be the after-recording check's retimed copy, whose bytes are elsewhere.
/// </summary>
public sealed class GrowingRecordings : BackgroundService
{
    /// <summary>How long a finished recording's list stays open after its last use.</summary>
    public static readonly TimeSpan Idle = TimeSpan.FromMinutes(60);

    private const long Step = 64L << 20;          // read at most this much under the lock at a time

    private static readonly TimeSpan Every = TimeSpan.FromSeconds(4);
    private static readonly TimeSpan Look = TimeSpan.FromSeconds(30);     // how often the folders are listed for new ones
    private static readonly TimeSpan Fresh = TimeSpan.FromMinutes(3);

    private readonly ConcurrentDictionary<string, GrowingIndex> _lists = new(StringComparer.Ordinal);
    private readonly IRecordingsManager _recordings;
    private readonly ILogger<GrowingRecordings> _logger;
    private DateTime _looked = DateTime.MinValue;

    public GrowingRecordings(IRecordingsManager recordings, ILogger<GrowingRecordings> logger)
    {
        _recordings = recordings;
        _logger = logger;
    }

    /// <summary>Whether Jellyfin is still recording into <paramref name="path"/>.</summary>
    public bool IsActive(string path) => _recordings.GetActiveRecordingInfo(path) is not null;

    /// <summary>
    /// The list of <paramref name="path"/>, its use noted; a new one only while Jellyfin records it
    /// (<paramref name="active"/>). Null when there is none or the file can't be opened.
    /// </summary>
    public GrowingIndex? Get(string path, bool active)
    {
        var key = Key(path);
        if (!_lists.TryGetValue(key, out var idx))
        {
            if (!active)
            {
                return null;
            }

            idx = Open(key);
            if (idx is null)
            {
                return null;
            }
        }

        idx.LastUsed = DateTime.UtcNow;
        return idx;
    }

    /// <summary>Whether everything written to <paramref name="idx"/>'s file has been read (less a partial packet).</summary>
    public static bool AllRead(GrowingIndex idx) => idx.Indexed >= idx.Length - (3 * 188);

    /// <summary>
    /// Whether a recording that ended has really stopped growing: Jellyfin forgets it as soon as it is
    /// cancelled, a moment before its last writes, so the list ends only after 5 s without one.
    /// </summary>
    public static bool Settled(string path)
        => DateTime.UtcNow - File.GetLastWriteTimeUtc(path) > TimeSpan.FromSeconds(5);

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
        await Task.Yield(); // off Jellyfin's start-up path
        while (!stoppingToken.IsCancellationRequested)
        {
            try
            {
                Follow(stoppingToken);
            }
            catch (Exception ex)
            {
                _logger.LogWarning(ex, "[Tentacle] Following the recordings in progress failed");
            }

            try
            {
                Close();
            }
            catch (Exception ex)
            {
                _logger.LogWarning(ex, "[Tentacle] Closing finished recordings' lists failed");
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

    private static string Key(string path) => System.IO.Path.GetFullPath(path);

    // One list per file, even when a request and the follower ask at once.
    private GrowingIndex? Open(string key)
    {
        lock (_lists)
        {
            if (_lists.TryGetValue(key, out var idx))
            {
                return idx;
            }

            try
            {
                idx = new GrowingIndex(key);
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
            {
                _logger.LogWarning("[Tentacle] Recording in progress {Path}: can't be read ({Error})", key, ex.Message);
                return null;
            }

            _lists[key] = idx;
            return idx;
        }
    }

    private void Follow(CancellationToken stop)
    {
        // new recordings: the folders are listed every Look (the ones already followed every tick)
        if (DateTime.UtcNow - _looked >= Look)
        {
            _looked = DateTime.UtcNow;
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
                    var path = Key(file.FullName);
                    if (file.LastWriteTimeUtc >= since && !_lists.ContainsKey(path) && IsActive(file.FullName))
                    {
                        Open(path);
                    }
                }
            }
        }

        // every list still being written, or not read to its end yet (it ended while the plugin caught up)
        foreach (var (path, idx) in _lists)
        {
            while (!stop.IsCancellationRequested)
            {
                var before = idx.Indexed;
                try
                {
                    idx.Pump(Step);
                }
                catch (Exception ex) when (ex is ObjectDisposedException or IOException)
                {
                    _logger.LogDebug("[Tentacle] Recording in progress {Path}: {Error}", path, ex.Message);
                    break;
                }

                if (idx.Indexed == before)
                {
                    break;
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
