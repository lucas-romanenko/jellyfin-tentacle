using System.Collections.Concurrent;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// In-memory cache for MDBList ratings data.
/// Keyed by "{mediaType}:{id}" (e.g. "movie:tt1234567" or "show:tt1234567").
/// </summary>
public static class MdbListCacheService
{
    private const int MaxEntries = 10000;

    private static readonly ConcurrentDictionary<string, CacheEntry> _cache = new();

    /// <summary>
    /// Try to get a cached value. Returns true if found and not expired.
    /// </summary>
    public static bool TryGet(string key, TimeSpan maxAge, out string? data)
    {
        if (_cache.TryGetValue(key, out var entry) && DateTime.UtcNow - entry.CachedAt < maxAge)
        {
            data = entry.Data;
            return true;
        }

        data = null;
        return false;
    }

    /// <summary>
    /// Store a value in the cache.
    /// </summary>
    public static void Set(string key, string data)
    {
        // Nothing else empties it: past the limit, the older half goes.
        if (_cache.Count >= MaxEntries)
        {
            foreach (var old in _cache.OrderBy(e => e.Value.CachedAt).Take(MaxEntries / 2).ToList())
            {
                _cache.TryRemove(old.Key, out _);
            }
        }

        _cache[key] = new CacheEntry(data, DateTime.UtcNow);
    }

    private record CacheEntry(string Data, DateTime CachedAt);
}
