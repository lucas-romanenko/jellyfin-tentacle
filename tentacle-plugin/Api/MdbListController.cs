using System.Net;
using System.Text.Json;
using System.Text.Json.Serialization;
using Jellyfin.Plugin.Tentacle.Services;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Api;

/// <summary>
/// Proxies MDBList rating lookups. Fetches API key from Tentacle backend.
/// </summary>
[ApiController]
[Route("Tentacle/MdbList")]
public class TentacleMdbListController : ControllerBase
{
    private readonly IHttpClientFactory _httpClientFactory;
    private readonly ILogger<TentacleMdbListController> _logger;

    private static readonly TimeSpan CacheDuration = TimeSpan.FromDays(7);
    private static readonly TimeSpan SettingsCacheDuration = TimeSpan.FromMinutes(10);

    // _cachedApiKey is volatile so the unlocked fast-path read in GetMdbListApiKey
    // sees the latest write; a stale _apiKeyCacheExpiry read is benign (the locked
    // double-check below corrects it).
    private static volatile string? _cachedApiKey;
    private static DateTime _apiKeyCacheExpiry = DateTime.MinValue;
    private static readonly SemaphoreSlim _apiKeyLock = new(1, 1);

    // After a failed read, don't ask the backend again for a moment: a home page asks
    // for one rating per card, and each would wait out the 10 s timeout in turn
    // behind _apiKeyLock (the same rule as TentacleConfigController).
    private static readonly TimeSpan RetryAfterFailure = TimeSpan.FromSeconds(15);
    private static DateTime _retryAfter = DateTime.MinValue;

    // MDBList said the key's daily requests are used up: every further request is
    // refused too, so none is sent for a while.
    private static readonly TimeSpan RetryAfterLimit = TimeSpan.FromMinutes(10);
    private static DateTime _limitedUntil = DateTime.MinValue;

    public TentacleMdbListController(
        IHttpClientFactory httpClientFactory,
        ILogger<TentacleMdbListController> logger)
    {
        _httpClientFactory = httpClientFactory;
        _logger = logger;
    }

    public static void ClearSettingsCache()
    {
        // Not the key itself: it is what is used while the backend can't be read.
        _apiKeyCacheExpiry = DateTime.MinValue;
        _retryAfter = DateTime.MinValue;
    }

    /// <summary>
    /// Get ratings for a movie or show by TMDB ID.
    /// </summary>
    [HttpGet("Ratings")]
    [Authorize]
    public async Task<ActionResult> GetRatings(
        [FromQuery] string type,
        [FromQuery] string tmdbId)
    {
        if (string.IsNullOrWhiteSpace(type) || string.IsNullOrWhiteSpace(tmdbId))
        {
            return BadRequest(new { error = "type and tmdbId are required" });
        }

        type = type.Trim().ToLowerInvariant();
        if (type != "movie" && type != "show")
        {
            return BadRequest(new { error = "type must be 'movie' or 'show'" });
        }

        // A TMDB id is a number (at most 10 digits); each new id costs one call
        // on the MDBList key and a 7-day cache entry.
        if (tmdbId.Trim().Length is 0 or > 10 || !tmdbId.Trim().All(char.IsAsciiDigit))
        {
            return BadRequest(new { error = "tmdbId must be a number" });
        }

        var cacheKey = $"{type}:{tmdbId.Trim()}";
        if (MdbListCacheService.TryGet(cacheKey, CacheDuration, out var cached))
        {
            return Content(cached!, "application/json");
        }

        var apiKey = await GetMdbListApiKey();
        if (string.IsNullOrEmpty(apiKey))
        {
            return Ok(new { success = false, error = "No MDBList API key configured", ratings = Array.Empty<object>() });
        }

        if (DateTime.UtcNow < _limitedUntil)
        {
            return Ok(new { success = false, error = "MDBList rate limit reached", ratings = Array.Empty<object>() });
        }

        try
        {
            var client = _httpClientFactory.CreateClient();
            client.Timeout = TimeSpan.FromSeconds(15);
            client.DefaultRequestHeaders.UserAgent.ParseAdd("Tentacle/1.0");

            var url = $"https://api.mdblist.com/tmdb/{Uri.EscapeDataString(type)}/{Uri.EscapeDataString(tmdbId.Trim())}?apikey={Uri.EscapeDataString(apiKey)}";
            using var response = await client.GetAsync(url);

            if ((int)response.StatusCode == 429)
            {
                _limitedUntil = DateTime.UtcNow.Add(RetryAfterLimit);
                return Ok(new { success = false, error = "MDBList rate limit reached", ratings = Array.Empty<object>() });
            }

            if (!response.IsSuccessStatusCode)
            {
                return Ok(new { success = false, error = $"MDBList returned {(int)response.StatusCode}", ratings = Array.Empty<object>() });
            }

            var json = await response.Content.ReadAsStringAsync();

            // Parse with JsonDocument to handle non-standard types (e.g. url: false)
            var ratings = new List<MdbListRating>();
            using (var doc = JsonDocument.Parse(json))
            {
                if (doc.RootElement.TryGetProperty("ratings", out var ratingsArray) &&
                    ratingsArray.ValueKind == JsonValueKind.Array)
                {
                    foreach (var r in ratingsArray.EnumerateArray())
                    {
                        ratings.Add(new MdbListRating
                        {
                            Source = r.TryGetProperty("source", out var s) && s.ValueKind == JsonValueKind.String ? s.GetString() : null,
                            Value = r.TryGetProperty("value", out var v) && v.ValueKind == JsonValueKind.Number ? v.GetDouble() : null,
                            Score = r.TryGetProperty("score", out var sc) && sc.ValueKind == JsonValueKind.Number ? sc.GetDouble() : null,
                            Votes = r.TryGetProperty("votes", out var vo) && vo.ValueKind == JsonValueKind.Number ? vo.GetInt32() : null,
                            Url = r.TryGetProperty("url", out var u) && u.ValueKind == JsonValueKind.String ? u.GetString() : null,
                        });
                    }
                }
            }

            var result = new { success = true, ratings };
            var resultJson = JsonSerializer.Serialize(result, JsonOpts);

            MdbListCacheService.Set(cacheKey, resultJson);
            return Content(resultJson, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle MdbList] Failed for {Type}:{TmdbId}: {Error}", type, tmdbId, ex.Message);
            return Ok(new { success = false, error = "MDBList ratings are not available right now.", ratings = Array.Empty<object>() });
        }
    }

    private async Task<string?> GetMdbListApiKey()
    {
        if (_cachedApiKey != null && DateTime.UtcNow < _apiKeyCacheExpiry)
            return _cachedApiKey;

        await _apiKeyLock.WaitAsync();
        try
        {
            if (_cachedApiKey != null && DateTime.UtcNow < _apiKeyCacheExpiry)
                return _cachedApiKey;

            var tentacleUrl = Plugin.Instance?.Configuration?.TentacleUrl?.TrimEnd('/');
            if (string.IsNullOrEmpty(tentacleUrl)) return null;

            if (DateTime.UtcNow < _retryAfter) return _cachedApiKey;

            var client = _httpClientFactory.CreateClient();
            client.Timeout = TimeSpan.FromSeconds(10);
            var response = await PluginKeysClient.GetSecuredStringAsync(client, $"{tentacleUrl}/api/settings/plugin-keys", HttpContext.Request);
            using var doc = JsonDocument.Parse(response);

            if (doc.RootElement.TryGetProperty("mdblist_api_key", out var el))
            {
                var key = el.GetString();
                if (!string.IsNullOrEmpty(key))
                {
                    if (key != _cachedApiKey) _limitedUntil = DateTime.MinValue;
                    _cachedApiKey = key;
                    _apiKeyCacheExpiry = DateTime.UtcNow.Add(SettingsCacheDuration);
                    return key;
                }
            }

            // Tentacle answered that there is none (it was removed).
            _cachedApiKey = null;
            return null;
        }
        catch (HttpRequestException ex) when (ex.StatusCode is HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)
        {
            // This caller's token was refused: nothing about the key, so nobody else waits for it.
            _logger.LogWarning("[Tentacle MdbList] Tentacle refused the caller's token: {Status}", (int)ex.StatusCode!);
            return null;
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle MdbList] Failed to get API key: {Error}", ex.Message);
            _retryAfter = DateTime.UtcNow.Add(RetryAfterFailure);
            return _cachedApiKey;
        }
        finally
        {
            _apiKeyLock.Release();
        }
    }

    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        PropertyNameCaseInsensitive = true,
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        NumberHandling = JsonNumberHandling.AllowReadingFromString,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };
}

public class MdbListRating
{
    [JsonPropertyName("source")]
    public string? Source { get; set; }

    [JsonPropertyName("value")]
    public double? Value { get; set; }

    [JsonPropertyName("score")]
    public double? Score { get; set; }

    [JsonPropertyName("votes")]
    public int? Votes { get; set; }

    [JsonPropertyName("url")]
    public string? Url { get; set; }
}

internal class MdbListApiResponse
{
    [JsonPropertyName("ratings")]
    public List<MdbListRating>? Ratings { get; set; }
}
