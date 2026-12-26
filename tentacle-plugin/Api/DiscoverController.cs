using System.Net.Http;
using System.Reflection;
using System.Text.Json;
using Jellyfin.Plugin.Tentacle.Configuration;
using MediaBrowser.Controller.Net;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Api;

/// <summary>
/// API controller that proxies discover/trending data from Tentacle
/// and serves the discover tab JS/CSS.
/// </summary>
[ApiController]
[Route("[controller]")]
public class TentacleDiscoverController : ControllerBase
{
    private readonly ILogger<TentacleDiscoverController> _logger;
    private readonly IAuthorizationContext _authContext;
    private static readonly HttpClient HttpClient = new() { Timeout = TimeSpan.FromSeconds(15) };

    /// <summary>
    /// Client for add-to-*arr calls, which legitimately take minutes.
    /// </summary>
    /// <remarks>
    /// Radarr/Sonarr do a synchronous metadata refresh, artwork download and disk scan before
    /// answering an add — 127 s has been measured on a busy instance. Tentacle waits up to 90 s
    /// and then verifies, but the shared 15 s client gave up long before that, so the add was
    /// reported to Jellyfin users as a timeout even when it went on to succeed.
    /// </remarks>
    private static readonly HttpClient AddClient = new() { Timeout = TimeSpan.FromMinutes(4) };

    // In-memory cache for discover data (30 min), keyed by type + the resolved caller
    private static readonly System.Collections.Concurrent.ConcurrentDictionary<string, (string Data, DateTime Expiry)> _itemsCache = new();
    private static string? _cachedConfig;
    private static DateTime _configCacheExpiry = DateTime.MinValue;
    private static readonly object _configLock = new();


    public TentacleDiscoverController(ILogger<TentacleDiscoverController> logger, IAuthorizationContext authContext)
    {
        _logger = logger;
        _authContext = authContext;
    }

    /// <summary>
    /// Clears the discover config and items caches.
    /// Called from TentacleController.Refresh().
    /// </summary>
    public static void ClearCache()
    {
        lock (_configLock)
        {
            _cachedConfig = null;
            _configCacheExpiry = DateTime.MinValue;
        }
        _itemsCache.Clear();
    }

    private string GetTentacleUrl()
    {
        var config = Plugin.Instance?.Configuration;
        return config?.TentacleUrl?.TrimEnd('/') ?? "";
    }

    /// <summary>
    /// Extracts the caller's Jellyfin access token from the (Jellyfin-authenticated)
    /// inbound request so it can be forwarded to the Tentacle backend as api_key.
    /// The backend validates this token against Jellyfin before trusting the userId
    /// claim, which prevents impersonation by anyone hitting the backend directly.
    /// </summary>
    private string GetApiKey()
    {
        var req = HttpContext.Request;
        var token = req.Query["api_key"].FirstOrDefault();
        if (string.IsNullOrEmpty(token))
            token = req.Query["ApiKey"].FirstOrDefault();   // the query form Jellyfin 12 takes (#1013)
        if (string.IsNullOrEmpty(token))
            token = req.Headers["X-Emby-Token"].FirstOrDefault();
        if (string.IsNullOrEmpty(token))
            token = req.Headers["X-MediaBrowser-Token"].FirstOrDefault();
        if (string.IsNullOrEmpty(token))
        {
            var auth = req.Headers["Authorization"].FirstOrDefault()
                       ?? req.Headers["X-Emby-Authorization"].FirstOrDefault();
            if (!string.IsNullOrEmpty(auth))
            {
                var m = System.Text.RegularExpressions.Regex.Match(auth, "Token=\"?([^\",]+)\"?");
                if (m.Success) token = m.Groups[1].Value;
            }
        }
        return token ?? "";
    }

    /// <summary>
    /// Appends the forwarded userId AND the caller's Jellyfin token (api_key) to a
    /// backend URL so the backend can authenticate the request as that user.
    /// </summary>
    private string AppendUserId(string url)
    {
        var parts = new List<string>();
        var userId = HttpContext.Request.Query["userId"].FirstOrDefault();
        if (!string.IsNullOrEmpty(userId)) parts.Add($"userId={Uri.EscapeDataString(userId)}");
        var apiKey = GetApiKey();
        if (!string.IsNullOrEmpty(apiKey)) parts.Add($"api_key={Uri.EscapeDataString(apiKey)}");
        if (parts.Count == 0) return url;
        var qs = string.Join("&", parts);
        return url.Contains('?') ? $"{url}&{qs}" : $"{url}?{qs}";
    }

    /// <summary>
    /// An empty list that says WHY it is empty (#120). The proxies used to turn a
    /// timeout, a 401 or a missing Tentacle URL into a plain empty result, so a
    /// client showed "no results" or a blank page for what was really "server
    /// busy" or "not set up". Still HTTP 200 with the usual empty list — older
    /// clients see exactly what they saw before — plus "error" (a stable code)
    /// and "message" (something a person can read).
    /// </summary>
    private ActionResult Unavailable(string listKey, Exception? ex)
    {
        var (reason, message) = DescribeFailure(ex);
        return Ok(new Dictionary<string, object>
        {
            [listKey] = Array.Empty<object>(),
            ["error"] = reason,
            ["message"] = message,
        });
    }

    private ActionResult ActivityUnavailable(Exception? ex)
    {
        var (reason, message) = DescribeFailure(ex);
        return Ok(new Dictionary<string, object>
        {
            ["downloads"] = Array.Empty<object>(),
            ["searching"] = Array.Empty<object>(),
            ["unreleased"] = Array.Empty<object>(),
            ["recently_downloaded"] = Array.Empty<object>(),
            ["error"] = reason,
            ["message"] = message,
        });
    }

    internal static (string Reason, string Message) DescribeFailure(Exception? ex) => ex switch
    {
        null => ("not_configured",
            "Tentacle isn't set up yet: the Jellyfin plugin has no Tentacle URL."),
        TaskCanceledException or TimeoutException => ("timeout",
            "Tentacle is busy and didn't answer in time. Try again in a moment."),
        HttpRequestException { StatusCode: System.Net.HttpStatusCode.Unauthorized or System.Net.HttpStatusCode.Forbidden } => ("unauthorized",
            "Tentacle didn't accept this account. Open the Tentacle dashboard once to finish setup."),
        HttpRequestException { StatusCode: not null } h => ("server_error",
            $"Tentacle answered with an error (HTTP {(int)h.StatusCode!.Value})."),
        _ => ("unreachable",
            "Can't reach Tentacle. Check that it is running and that the plugin's Tentacle URL is right."),
    };

    /// <summary>
    /// Proxies trending items from Tentacle /api/discover.
    /// Cached for 30 minutes.
    /// </summary>
    [HttpGet("Items")]
    [Authorize]
    public async Task<ActionResult> GetDiscoverItems([FromQuery] string type = "all")
    {
        // Sanitize type param
        if (type != "all" && type != "movies" && type != "series")
            type = "all";

        // The response is per user ("From Your Lists"), so the cache must be keyed on
        // who the caller really is. Keyed on the ?userId= they sent, any signed-in
        // user could read another user's cached page by passing that user's id,
        // and every client that sent none shared one entry.
        Guid.TryParse(HttpContext.Request.Query["userId"].FirstOrDefault(), out var claimedUserId);
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, claimedUserId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var cacheKey = $"{type}_{caller.UserId:N}";
        if (_itemsCache.TryGetValue(cacheKey, out var cached) && DateTime.UtcNow < cached.Expiry)
        {
            return Content(cached.Data, "application/json");
        }

        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Unavailable("sections", null);
        }

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover?type={type}"));
            _itemsCache[cacheKey] = (response, DateTime.UtcNow.AddMinutes(30));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch discover: {Error}", ex.Message);
            return Unavailable("sections", ex);
        }
    }

    /// <summary>
    /// Proxies discover config (enabled/disabled) from Tentacle.
    /// Cached for 5 minutes.
    /// </summary>
    [HttpGet("Config")]
    [Authorize]
    public async Task<ActionResult> GetDiscoverConfig()
    {
        lock (_configLock)
        {
            if (_cachedConfig != null && DateTime.UtcNow < _configCacheExpiry)
            {
                return Content(_cachedConfig, "application/json");
            }
        }

        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Ok(new { discover_in_jellyfin = false });
        }

        try
        {
            var response = await HttpClient.GetStringAsync($"{baseUrl}/api/discover/config");
            lock (_configLock)
            {
                _cachedConfig = response;
                _configCacheExpiry = DateTime.UtcNow.AddMinutes(5);
            }
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch config: {Error}", ex.Message);
            return Ok(new { discover_in_jellyfin = false });
        }
    }

    /// <summary>
    /// Proxies activity data (downloads + unreleased) from Tentacle.
    /// No cache — always fetches fresh data for real-time progress.
    /// </summary>
    [HttpGet("Activity")]
    [Authorize]
    public async Task<ActionResult> GetActivity()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return ActivityUnavailable(null);
        }

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/activity"));
            // Rewrite relative proxy paths to absolute plugin endpoint URLs
            var jellyfinBase = $"{Request.Scheme}://{Request.Host}{Request.PathBase}";
            response = response.Replace("/api/discover/image-proxy/", $"{jellyfinBase}/TentacleDiscover/ImageProxy/");
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch activity: {Error}", ex.Message);
            return ActivityUnavailable(ex);
        }
    }

    /// <summary>
    /// Proxies item detail request to Tentacle (for modal metadata).
    /// For series, enriches with following/sonarr state from library endpoint.
    /// </summary>
    [HttpGet("Detail/{mediaType}/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> GetDetail(string mediaType, int tmdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return NotFound();
        }

        try
        {
            var detailTask = HttpClient.GetAsync(
                    AppendUserId($"{baseUrl}/api/discover/detail/{mediaType}/{tmdbId}"));

            // For series, also fetch library data to get following/sonarr state
            Task<string>? libraryTask = null;
            if (mediaType == "series")
            {
                libraryTask = HttpClient.GetStringAsync(
                    AppendUserId($"{baseUrl}/api/library/item/series/{tmdbId}")).ContinueWith(t =>
                    t.IsCompletedSuccessfully ? t.Result : "");
            }

            var detailResponse = await detailTask;
            var detailJson = await detailResponse.Content.ReadAsStringAsync();

            // Surface the backend's status code (e.g. 404 for unknown items) instead of
            // masking everything as NotFound.
            if (!detailResponse.IsSuccessStatusCode)
            {
                return new ContentResult { Content = detailJson, ContentType = "application/json", StatusCode = (int)detailResponse.StatusCode };
            }

            if (libraryTask != null)
            {
                var libraryJson = await libraryTask;
                if (!string.IsNullOrEmpty(libraryJson))
                {
                    try
                    {
                        using var detailDoc = JsonDocument.Parse(detailJson);
                        using var libDoc = JsonDocument.Parse(libraryJson);
                        var merged = new Dictionary<string, JsonElement>();

                        foreach (var prop in detailDoc.RootElement.EnumerateObject())
                            merged[prop.Name] = prop.Value.Clone();

                        // Add following and status from library data
                        if (libDoc.RootElement.TryGetProperty("following", out var following))
                            merged["following"] = following.Clone();
                        if (libDoc.RootElement.TryGetProperty("status", out var status))
                            merged["series_status"] = status.Clone();

                        var result = JsonSerializer.Serialize(merged);
                        return Content(result, "application/json");
                    }
                    catch
                    {
                        // If merge fails, return detail as-is
                    }
                }
            }

            return Content(detailJson, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch detail: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies TheTVDB detail requests to Tentacle (for items not on TMDB).
    /// </summary>
    [HttpGet("DetailTvdb/{tvdbId}")]
    [Authorize]
    public async Task<ActionResult> GetDetailTvdb(int tvdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return NotFound();
        }

        try
        {
            var detailJson = await HttpClient.GetStringAsync(
                AppendUserId($"{baseUrl}/api/discover/detail-tvdb/{tvdbId}"));
            // Rewrite relative proxy paths to absolute plugin endpoint URLs
            var jellyfinBase = $"{Request.Scheme}://{Request.Host}{Request.PathBase}";
            detailJson = detailJson.Replace("/api/discover/image-proxy/", $"{jellyfinBase}/TentacleDiscover/ImageProxy/");
            return Content(detailJson, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch TVDB detail: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies follow/unfollow toggle for a series to Tentacle.
    /// </summary>
    [HttpPost("Follow/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> ToggleFollow(int tmdbId, [FromBody] JsonElement body)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await HttpClient.PostAsync(
                AppendUserId($"{baseUrl}/api/library/follow/{tmdbId}"), content);
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to toggle follow: {Error}", ex.Message);
            return StatusCode(500, new { detail = DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// Asks Radarr/Sonarr to search again for a requested title (body: media_type,
    /// tmdb_id, tvdb_id). Permission (admin or requester) is checked by Tentacle.
    /// </summary>
    [HttpPost("ArrSearch")]
    [Authorize]
    public Task<ActionResult> ArrSearch([FromBody] JsonElement body) =>
        // AddClient: Tentacle reads the whole Sonarr series list and the show's
        // episodes first; on a big library that outlasts HttpClient's 15 s and the
        // user was told it failed when Sonarr had done it.
        ForwardArrAction("search", body, AddClient);

    /// <summary>
    /// Why hasn't this downloaded? Tentacle runs Radarr/Sonarr's interactive search
    /// (every indexer — can take a minute) and sums up the releases (body: media_type,
    /// tmdb_id, tvdb_id, fresh).
    /// </summary>
    [HttpPost("ArrCheck")]
    [Authorize]
    public Task<ActionResult> ArrCheck([FromBody] JsonElement body) =>
        ForwardArrAction("check", body, AddClient);

    /// <summary>Downloads one release from a check (body: ... guid, indexer_id).</summary>
    [HttpPost("ArrGrab")]
    [Authorize]
    public Task<ActionResult> ArrGrab([FromBody] JsonElement body) =>
        ForwardArrAction("grab", body, AddClient);

    /// <summary>
    /// Stops Sonarr looking for a show's missing episodes (body: media_type, tmdb_id,
    /// tvdb_id, optional episodes). Downloaded episodes are untouched.
    /// </summary>
    [HttpPost("ArrStopMissing")]
    [Authorize]
    public Task<ActionResult> ArrStopMissing([FromBody] JsonElement body) =>
        ForwardArrAction("stop-missing", body, AddClient);

    /// <summary>
    /// Removes a requested title from Radarr/Sonarr, folder included (VOD folders
    /// are kept). Long timeout: a partly downloaded series goes through the full
    /// delete, which also cleans Jellyfin and playlists. Tentacle refuses that
    /// (409) unless the body carries delete_downloaded: true.
    /// </summary>
    [HttpPost("ArrRemove")]
    [Authorize]
    public Task<ActionResult> ArrRemove([FromBody] JsonElement body) =>
        ForwardArrAction("remove", body, AddClient);

    /// <summary>
    /// "Wrong movie": this VOD movie plays a different film than its label. Tentacle
    /// blocks the provider stream and removes the copy. Admin only (checked by Tentacle).
    /// </summary>
    [HttpPost("WrongMatch/movie/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> ReportWrongMatch(int tmdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest(new { detail = "Tentacle URL not configured" });
        }

        try
        {
            var response = await AddClient.PostAsync(
                AppendUserId($"{baseUrl}/api/library/wrong-match/movie/{tmdbId}"),
                new StringContent("{}", System.Text.Encoding.UTF8, "application/json"));
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Wrong-match report failed: {Error}", ex.Message);
            var (reason, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message, error = reason });
        }
    }

    /// <summary>Films a mislabelled VOD movie might really be (admin; checked by Tentacle).</summary>
    [HttpGet("FixMatch/movie/{tmdbId}/Suggestions")]
    [Authorize]
    public async Task<ActionResult> FixMatchSuggestions(int tmdbId, [FromQuery] string? q = null)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest(new { detail = "Tentacle URL not configured" });
        }

        try
        {
            var url = $"{baseUrl}/api/library/fix-match/movie/{tmdbId}/suggestions";
            if (!string.IsNullOrWhiteSpace(q))
            {
                url += "?q=" + Uri.EscapeDataString(q);
            }

            var response = await AddClient.GetAsync(AppendUserId(url));
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Fix-match suggestions failed: {Error}", ex.Message);
            var (reason, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message, error = reason });
        }
    }

    /// <summary>A few stills from a VOD movie's stream, to tell which film it is (admin).</summary>
    [HttpGet("FixMatch/movie/{tmdbId}/Frames")]
    [Authorize]
    public async Task<ActionResult> FixMatchFrames(int tmdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest(new { detail = "Tentacle URL not configured" });
        }

        try
        {
            var response = await AddClient.GetAsync(AppendUserId($"{baseUrl}/api/library/fix-match/movie/{tmdbId}/frames"));
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Fix-match frames failed: {Error}", ex.Message);
            var (reason, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message, error = reason });
        }
    }

    /// <summary>Re-match a mislabelled VOD movie to the film it really is (body: tmdb_id).</summary>
    [HttpPost("FixMatch/movie/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> FixMatch(int tmdbId, [FromBody] JsonElement body)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest(new { detail = "Tentacle URL not configured" });
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await AddClient.PostAsync(AppendUserId($"{baseUrl}/api/library/fix-match/movie/{tmdbId}"), content);
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Fix-match failed: {Error}", ex.Message);
            var (reason, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message, error = reason });
        }
    }

    private async Task<ActionResult> ForwardArrAction(string action, JsonElement body, HttpClient client)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest(new { detail = "Tentacle URL not configured" });
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await client.PostAsync(AppendUserId($"{baseUrl}/api/activity/arr/{action}"), content);
            var result = await response.Content.ReadAsStringAsync();
            // Forward the real status: a 403/404/502 from Tentacle must reach the client.
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Arr {Action} failed: {Error}", action, ex.Message);
            var (reason, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message, error = reason });
        }
    }

    /// <summary>
    /// Proxies downloaded content deletion to Tentacle.
    /// Full cleanup: Radarr/Sonarr (disk), Jellyfin, Tentacle DB, playlists.
    /// Permission check: admin or download requester.
    /// </summary>
    [HttpDelete("LibraryItem/{mediaType}/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> DeleteLibraryItem(string mediaType, int tmdbId, [FromQuery] string? jellyfinItemId = null)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var url = $"{baseUrl}/api/library/delete-download/{tmdbId}?media_type={mediaType}";
            if (!string.IsNullOrEmpty(jellyfinItemId))
                url += $"&jellyfin_item_id={jellyfinItemId}";
            var response = await HttpClient.DeleteAsync(AppendUserId(url));
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to delete library item: {Error}", ex.Message);
            return StatusCode(500, new { detail = DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// "Bad copy? Get another one": blocklists the release a downloaded file came from,
    /// deletes the file and searches again. A movie, or one episode (body:
    /// season_number, episode_number). Admin or download requester (checked by Tentacle).
    /// </summary>
    [HttpPost("ReplaceCopy/{mediaType}/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> ReplaceCopy(string mediaType, int tmdbId, [FromBody] JsonElement body)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest(new { detail = "Tentacle URL not configured" });
        }

        if (mediaType != "movie" && mediaType != "series")
        {
            return BadRequest(new { detail = "mediaType must be movie or series" });
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await AddClient.PostAsync(AppendUserId($"{baseUrl}/api/library/replace/{mediaType}/{tmdbId}"), content);
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Replace copy failed: {Error}", ex.Message);
            var (reason, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message, error = reason });
        }
    }

    /// <summary>
    /// Proxies TMDB search requests to Tentacle.
    /// </summary>
    /// <summary>
    /// Proxies the From My Lists subscription list.
    /// </summary>
    [HttpGet("Lists")]
    [Authorize]
    public async Task<ActionResult> GetLists([FromQuery] string type = "movies")
    {
        if (type != "movies" && type != "series") type = "movies";
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Unavailable("lists", null);
        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/lists?type={type}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch lists: {Error}", ex.Message);
            return Unavailable("lists", ex);
        }
    }

    /// <summary>
    /// Proxies missing titles from one list (or all).
    /// </summary>
    [HttpGet("ListMissing")]
    [Authorize]
    public async Task<ActionResult> GetListMissing([FromQuery(Name = "list_id")] string listId = "all", [FromQuery] string type = "movies")
    {
        if (type != "movies" && type != "series") type = "movies";
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Unavailable("items", null);
        try
        {
            var encoded = System.Net.WebUtility.UrlEncode(listId ?? "all");
            var response = await HttpClient.GetStringAsync(
                AppendUserId($"{baseUrl}/api/discover/list-missing?list_id={encoded}&type={type}"));
            var jellyfinBase = $"{Request.Scheme}://{Request.Host}{Request.PathBase}";
            response = response.Replace("/api/discover/image-proxy/", $"{jellyfinBase}/TentacleDiscover/ImageProxy/");
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch list-missing: {Error}", ex.Message);
            return Unavailable("items", ex);
        }
    }

    /// <summary>
    /// Proxies the Discover genre list.
    /// </summary>
    [HttpGet("Genres")]
    [Authorize]
    public async Task<ActionResult> GetGenres([FromQuery] string type = "movies")
    {
        if (type != "movies" && type != "series") type = "movies";
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Unavailable("genres", null);
        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/genres?type={type}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch genres: {Error}", ex.Message);
            return Unavailable("genres", ex);
        }
    }

    /// <summary>
    /// Proxies popular titles in a genre.
    /// </summary>
    [HttpGet("Genre")]
    [Authorize]
    public async Task<ActionResult> GetByGenre([FromQuery(Name = "genre_id")] int genreId, [FromQuery] string type = "movies", [FromQuery] string mode = "top_rated")
    {
        if (type != "movies" && type != "series") type = "movies";
        if (mode != "top_rated" && mode != "new") mode = "top_rated";
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Unavailable("items", null);
        try
        {
            var response = await HttpClient.GetStringAsync(
                AppendUserId($"{baseUrl}/api/discover/genre?genre_id={genreId}&type={type}&mode={mode}"));
            var jellyfinBase = $"{Request.Scheme}://{Request.Host}{Request.PathBase}";
            response = response.Replace("/api/discover/image-proxy/", $"{jellyfinBase}/TentacleDiscover/ImageProxy/");
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch genre: {Error}", ex.Message);
            return Unavailable("items", ex);
        }
    }

    /// <summary>
    /// Proxies the "New on Streaming" provider list.
    /// </summary>
    [HttpGet("Providers")]
    [Authorize]
    public async Task<ActionResult> GetStreamingProviders()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Unavailable("providers", null);
        }

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/providers"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch providers: {Error}", ex.Message);
            return Unavailable("providers", ex);
        }
    }

    /// <summary>
    /// Proxies recently-added titles for one streaming provider.
    /// </summary>
    [HttpGet("Streaming")]
    [Authorize]
    public async Task<ActionResult> GetNewOnStreaming([FromQuery] string provider, [FromQuery] string type = "movies")
    {
        if (type != "movies" && type != "series") type = "movies";
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Unavailable("items", null);
        }

        try
        {
            var encoded = System.Net.WebUtility.UrlEncode(provider ?? "");
            var response = await HttpClient.GetStringAsync(
                AppendUserId($"{baseUrl}/api/discover/streaming?provider={encoded}&type={type}"));
            var jellyfinBase = $"{Request.Scheme}://{Request.Host}{Request.PathBase}";
            response = response.Replace("/api/discover/image-proxy/", $"{jellyfinBase}/TentacleDiscover/ImageProxy/");
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch streaming: {Error}", ex.Message);
            return Unavailable("items", ex);
        }
    }

    [HttpGet("Search")]
    [Authorize]
    public async Task<ActionResult> SearchDiscover([FromQuery] string q = "", [FromQuery] string type = "all")
    {
        if (string.IsNullOrWhiteSpace(q))
        {
            return Ok(new { items = Array.Empty<object>() });
        }

        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Unavailable("items", null);
        }

        try
        {
            var encodedQ = System.Net.WebUtility.UrlEncode(q);
            using var upstream = await HttpClient.GetAsync(AppendUserId($"{baseUrl}/api/discover/search?q={encodedQ}&type={type}"));
            if (upstream.StatusCode == System.Net.HttpStatusCode.Forbidden
                && (await upstream.Content.ReadAsStringAsync()).Contains("kids profile", StringComparison.Ordinal))
            {
                // A Tentacle older than #773 refuses a kids profile's search with 403
                // "Discover isn't available on a kids profile.": answer as a newer one
                // does, so the client shows Jellyfin's own search, not "finish setup".
                return Ok(new { items = Array.Empty<object>(), kids = true });
            }

            upstream.EnsureSuccessStatusCode();
            var response = await upstream.Content.ReadAsStringAsync();
            // Rewrite relative proxy paths to absolute plugin endpoint URLs so Android TV can reach them
            var jellyfinBase = $"{Request.Scheme}://{Request.Host}{Request.PathBase}";
            response = response.Replace("/api/discover/image-proxy/", $"{jellyfinBase}/TentacleDiscover/ImageProxy/");
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to search: {Error}", ex.Message);
            return Unavailable("items", ex);
        }
    }

    /// <summary>
    /// Proxies add-to-Radarr requests to Tentacle.
    /// </summary>
    [HttpPost("AddToRadarr")]
    [Authorize]
    public async Task<ActionResult> AddToRadarr([FromBody] JsonElement body)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await AddClient.PostAsync(AppendUserId($"{baseUrl}/api/lists/add-to-radarr"), content);
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to add to Radarr: {Error}", ex.Message);
            return StatusCode(500, new { detail = DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// Proxies add-to-Sonarr requests to Tentacle.
    /// </summary>
    [HttpPost("AddToSonarr")]
    [Authorize]
    public async Task<ActionResult> AddToSonarr([FromBody] JsonElement body)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await AddClient.PostAsync(AppendUserId($"{baseUrl}/api/lists/add-to-sonarr"), content);
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to add to Sonarr: {Error}", ex.Message);
            return StatusCode(500, new { detail = DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// Proxies Radarr quality profiles request to Tentacle.
    /// </summary>
    [HttpGet("RadarrProfiles")]
    [Authorize]
    public async Task<ActionResult> GetRadarrProfiles()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Ok(Array.Empty<object>());

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/lists/radarr-profiles"));
            return Content(response, "application/json");
        }
        catch
        {
            return Ok(Array.Empty<object>());
        }
    }

    /// <summary>
    /// Proxies Radarr root folders request to Tentacle.
    /// </summary>
    [HttpGet("RadarrFolders")]
    [Authorize]
    public async Task<ActionResult> GetRadarrFolders()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Ok(Array.Empty<object>());

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/lists/radarr-folders"));
            return Content(response, "application/json");
        }
        catch
        {
            return Ok(Array.Empty<object>());
        }
    }

    /// <summary>
    /// Proxies Sonarr quality profiles request to Tentacle.
    /// </summary>
    [HttpGet("SonarrProfiles")]
    [Authorize]
    public async Task<ActionResult> GetSonarrProfiles()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Ok(Array.Empty<object>());

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/lists/sonarr-profiles"));
            return Content(response, "application/json");
        }
        catch
        {
            return Ok(Array.Empty<object>());
        }
    }

    /// <summary>
    /// Proxies Sonarr root folders request to Tentacle.
    /// </summary>
    [HttpGet("SonarrFolders")]
    [Authorize]
    public async Task<ActionResult> GetSonarrFolders()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return Ok(Array.Empty<object>());

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/lists/sonarr-folders"));
            return Content(response, "application/json");
        }
        catch
        {
            return Ok(Array.Empty<object>());
        }
    }

    /// <summary>
    /// Proxies season list for a TV series from Tentacle.
    /// </summary>
    [HttpGet("Seasons/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> GetSeasons(int tmdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/seasons/{tmdbId}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch seasons: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies episode list for a specific season from Tentacle.
    /// </summary>
    [HttpGet("Season/{tmdbId}/{seasonNumber}")]
    [Authorize]
    public async Task<ActionResult> GetSeasonEpisodes(int tmdbId, int seasonNumber)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/season/{tmdbId}/{seasonNumber}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch episodes: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies season list for a TheTVDB-only series via Sonarr.
    /// </summary>
    [HttpGet("SeasonsTvdb/{tvdbId}")]
    [Authorize]
    public async Task<ActionResult> GetSeasonsTvdb(int tvdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/seasons-tvdb/{tvdbId}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch TVDB seasons: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies episode list for a TheTVDB-only series season via Sonarr.
    /// </summary>
    [HttpGet("SeasonTvdb/{tvdbId}/{seasonNumber}")]
    [Authorize]
    public async Task<ActionResult> GetSeasonEpisodesTvdb(int tvdbId, int seasonNumber)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/season-tvdb/{tvdbId}/{seasonNumber}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch TVDB episodes: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies Sonarr episode monitoring state for an existing series.
    /// </summary>
    [HttpGet("SonarrEpisodes/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> GetSonarrEpisodes(int tmdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.GetStringAsync(
                AppendUserId($"{baseUrl}/api/discover/sonarr-episodes/{tmdbId}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch Sonarr episodes: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies VOD episode scan for a series (what's already on disk as .strm).
    /// </summary>
    [HttpGet("VodEpisodes/{tmdbId}")]
    [Authorize]
    public async Task<ActionResult> GetVodEpisodes(int tmdbId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/discover/vod-episodes/{tmdbId}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch VOD episodes: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies episode monitoring changes to Tentacle.
    /// </summary>
    [HttpPost("ManageEpisodes")]
    [Authorize]
    public async Task<ActionResult> ManageEpisodes([FromBody] JsonElement body)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await HttpClient.PostAsync(
                AppendUserId($"{baseUrl}/api/discover/manage-episodes"), content);
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to manage episodes: {Error}", ex.Message);
            return StatusCode(500, new { detail = DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// Serves an embedded asset. index.html injects every one of these with
    /// ?v=&lt;boot stamp&gt;, so a request carrying the current stamp is safe to cache
    /// for good; anything else (no stamp, stale stamp) stays uncacheable. Same rule as
    /// the home-screen controller's assets (#56) -- these eight were left on no-store.
    /// </summary>
    private ActionResult ServeAsset(string resourceSuffix, string contentType)
    {
        var content = LoadEmbeddedResource(resourceSuffix);
        if (content == null) return NotFound();
        Response.Headers["Cache-Control"] = AssetCaching.CacheControlFor(Request);
        return Content(content, contentType);
    }

    /// <summary>
    /// Serves the Tentacle discover JavaScript.
    /// </summary>
    [HttpGet("/Tentacle/discover.js")]
    public ActionResult GetDiscoverJs() => ServeAsset("tentacle-discover.js", "application/javascript");

    /// <summary>
    /// Serves the Tentacle discover CSS.
    /// </summary>
    [HttpGet("/Tentacle/discover.css")]
    public ActionResult GetDiscoverCss() => ServeAsset("tentacle-discover.css", "text/css");

    /// <summary>
    /// Serves the Tentacle search JavaScript.
    /// </summary>
    [HttpGet("/Tentacle/search.js")]
    public ActionResult GetSearchJs() => ServeAsset("tentacle-search.js", "application/javascript");

    /// <summary>
    /// Serves the Tentacle search CSS.
    /// </summary>
    [HttpGet("/Tentacle/search.css")]
    public ActionResult GetSearchCss() => ServeAsset("tentacle-search.css", "text/css");

    /// <summary>
    /// Serves the Tentacle Live TV JavaScript.
    /// </summary>
    [HttpGet("/Tentacle/livetv.js")]
    public ActionResult GetLiveTvJs() => ServeAsset("tentacle-livetv.js", "application/javascript");

    /// <summary>
    /// Serves the Tentacle Live TV CSS.
    /// </summary>
    [HttpGet("/Tentacle/livetv.css")]
    public ActionResult GetLiveTvCss() => ServeAsset("tentacle-livetv.css", "text/css");

    /// <summary>
    /// Serves the Tentacle Recordings and Schedule pages (Live TV) JavaScript.
    /// </summary>
    [HttpGet("/Tentacle/recordings.js")]
    public ActionResult GetRecordingsJs() => ServeAsset("tentacle-recordings.js", "application/javascript");

    /// <summary>
    /// Serves the Tentacle Recordings and Schedule pages CSS.
    /// </summary>
    [HttpGet("/Tentacle/recordings.css")]
    public ActionResult GetRecordingsCss() => ServeAsset("tentacle-recordings.css", "text/css");

    /// <summary>
    /// Serves the Tentacle Favorites JavaScript.
    /// </summary>
    [HttpGet("/Tentacle/favorites.js")]
    public ActionResult GetFavoritesJs() => ServeAsset("tentacle-favorites.js", "application/javascript");

    /// <summary>
    /// Serves the Tentacle Favorites CSS.
    /// </summary>
    [HttpGet("/Tentacle/favorites.css")]
    public ActionResult GetFavoritesCss() => ServeAsset("tentacle-favorites.css", "text/css");

    /// <summary>
    /// Proxies TVDB image requests through Jellyfin to Tentacle backend.
    /// TVDB CDN blocks non-browser HTTP clients, so Tentacle fetches server-side.
    /// </summary>
    [HttpGet("ImageProxy/{cacheKey}")]
    public async Task<ActionResult> ImageProxy(string cacheKey, [FromQuery] string url = "")
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl) || string.IsNullOrEmpty(url))
        {
            return NotFound();
        }

        // The backend mints these URLs percent-encoded. Most clients hand them
        // back encoded exactly once and ASP.NET decodes them for us, but some
        // re-encode first, so `url` arrives as "https%3A%2F%2Fartworks.thetvdb.com%2F…".
        // That parses as neither an absolute URI nor a TVDB host, and every
        // TVDB artwork request was rejected as a disallowed host. Decode
        // defensively before validating.
        url = NormalizeProxyUrl(url);

        // This endpoint is anonymous (Android TV/web image tags can't send auth headers),
        // so validate the forwarded url and require the cacheKey to be the MD5 of the url.
        // This prevents using the plugin as an open proxy to arbitrary hosts.
        if (!IsAllowedImageHost(url))
        {
            LogRejectedHostOnce(url);
            return NotFound();
        }

        if (!string.Equals(cacheKey, Md5Hex(url), StringComparison.OrdinalIgnoreCase))
        {
            return BadRequest();
        }

        try
        {
            var encodedUrl = System.Net.WebUtility.UrlEncode(url);
            var response = await HttpClient.GetAsync($"{baseUrl}/api/discover/image-proxy/{cacheKey}?url={encodedUrl}");
            if (!response.IsSuccessStatusCode)
            {
                return StatusCode((int)response.StatusCode);
            }

            var content = await response.Content.ReadAsByteArrayAsync();
            var contentType = response.Content.Headers.ContentType?.ToString() ?? "image/jpeg";
            return File(content, contentType);
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Image proxy failed: {Error}", ex.Message);
            return NotFound();
        }
    }

    /// <summary>
    /// Proxies notifications for the current user from Tentacle.
    /// No cache — polled periodically by JS/Android clients.
    /// </summary>
    /// <summary>
    /// How this person's requests work: "ask" (an admin approves first, the
    /// buttons say "Request") or "direct". Older Tentacle servers, or no answer:
    /// "direct", so the buttons stay as they were.
    /// </summary>
    [HttpGet("RequestMode")]
    [Authorize]
    public async Task<ActionResult> GetRequestMode()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Ok(new { mode = "direct", approver = "" });
        }

        try
        {
            var response = await HttpClient.GetAsync(AppendUserId($"{baseUrl}/api/requests/mode"));
            var body = await response.Content.ReadAsStringAsync();
            if (!response.IsSuccessStatusCode)
            {
                return Ok(new { mode = "direct", approver = "" });
            }

            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = 200 };
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Request mode not read: {Error}", ex.Message);
            return Ok(new { mode = "direct", approver = "" });
        }
    }

    /// <summary>
    /// Plain-words problems for everyone ("Live TV is unavailable right now.
    /// Lucas knows."): {"messages": [{"area", "text"}]}. Empty when Tentacle
    /// can't say: a client then shows its own error as before.
    /// </summary>
    [HttpGet("FamilyStatus")]
    [Authorize]
    public async Task<ActionResult> GetFamilyStatus()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Ok(new { messages = Array.Empty<object>() });
        }

        try
        {
            var response = await HttpClient.GetAsync(AppendUserId($"{baseUrl}/api/family/status"));
            var body = await response.Content.ReadAsStringAsync();
            if (!response.IsSuccessStatusCode)
            {
                return Ok(new { messages = Array.Empty<object>() });
            }

            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = 200 };
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Family status not read: {Error}", ex.Message);
            return Ok(new { messages = Array.Empty<object>() });
        }
    }

    /// <summary>
    /// May a guide play a muted live preview of the focused channel now (the household
    /// has spare provider connections)? {"previews", "limit", "active", "free",
    /// "recordings_soon", "known"}; polled while a guide is open. <c>previewing=true</c>:
    /// the caller's own preview already runs. No Tentacle, an older one, or no answer:
    /// previews false, so a client simply shows no preview.
    /// </summary>
    /// <param name="previewing">The caller's own preview is running (it is counted).</param>
    [HttpGet("LivePreview")]
    [Authorize]
    public async Task<ActionResult> GetLivePreview([FromQuery] bool previewing = false)
    {
        var none = new { previews = false, limit = 0, active = 0, free = 0, recordings_soon = 0, known = false };
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Ok(none);
        }

        try
        {
            var url = $"{baseUrl}/api/live/preview" + (previewing ? "?previewing=true" : string.Empty);
            var response = await HttpClient.GetAsync(AppendUserId(url));
            var body = await response.Content.ReadAsStringAsync();
            if (!response.IsSuccessStatusCode)
            {
                return Ok(none);
            }

            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = 200 };
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Live preview answer not read: {Error}", ex.Message);
            return Ok(none);
        }
    }

    /// <summary>
    /// Recordings, read-only, for Jellyfin Web's Recordings and Schedule pages and the TV
    /// app: "upcoming", "history", "marks" (what the guides mark) or "rules". The caller's
    /// own token goes along; Tentacle checks it. Changing teams and rules is in Tentacle.
    /// </summary>
    /// <param name="what">upcoming | history | marks | rules.</param>
    [HttpGet("Recordings/{what}")]
    [Authorize]
    public async Task<ActionResult> GetRecordings([FromRoute] string what)
    {
        var path = what switch
        {
            "upcoming" => "/api/live/recordings/upcoming",
            "history" => "/api/live/recordings/history",
            "marks" => "/api/live/recordings/marks",
            "rules" => "/api/live/recording-rules",
            _ => null,
        };
        var baseUrl = GetTentacleUrl();
        if (path is null)
        {
            return NotFound();
        }

        if (string.IsNullOrEmpty(baseUrl))
        {
            return StatusCode(503, new { error = "Tentacle is not set up" });
        }

        try
        {
            var response = await HttpClient.GetAsync(AppendUserId($"{baseUrl}{path}"));
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Recordings not read: {Error}", ex.Message);
            return StatusCode(502, new { error = "Tentacle didn't answer" });
        }
    }

    /// <summary>
    /// Client for the multi-view picture: a live stream, read for as long as it plays.
    /// </summary>
    private static readonly HttpClient StreamClient = new() { Timeout = System.Threading.Timeout.InfiniteTimeSpan };

    private static readonly System.Text.RegularExpressions.Regex MultiViewId = new("^[A-Za-z0-9_-]{16,64}$");

    /// <summary>
    /// Multi-view (Tentacle /api/live/multiview): whether the caller can start one
    /// now (free connections), start it on 2-4 channels, change it, keep it alive
    /// while a channel plays full screen, close it. Tentacle checks the caller's
    /// token and answers for that person only.
    /// </summary>
    [HttpGet("MultiView")]
    [Authorize]
    public Task<ActionResult> GetMultiView() => ForwardMultiView(HttpMethod.Get, "/api/live/multiview");

    [HttpPost("MultiView")]
    [Authorize]
    public Task<ActionResult> StartMultiView() => ForwardMultiView(HttpMethod.Post, "/api/live/multiview");

    [HttpPut("MultiView/{sessionId}")]
    [Authorize]
    public Task<ActionResult> ChangeMultiView([FromRoute] string sessionId) =>
        MultiViewId.IsMatch(sessionId)
            ? ForwardMultiView(HttpMethod.Put, $"/api/live/multiview/{sessionId}")
            : Task.FromResult<ActionResult>(NotFound());

    [HttpPost("MultiView/{sessionId}/Keepalive")]
    [Authorize]
    public Task<ActionResult> KeepMultiView([FromRoute] string sessionId) =>
        MultiViewId.IsMatch(sessionId)
            ? ForwardMultiView(HttpMethod.Post, $"/api/live/multiview/{sessionId}/keepalive")
            : Task.FromResult<ActionResult>(NotFound());

    [HttpDelete("MultiView/{sessionId}")]
    [Authorize]
    public Task<ActionResult> CloseMultiView([FromRoute] string sessionId) =>
        MultiViewId.IsMatch(sessionId)
            ? ForwardMultiView(HttpMethod.Delete, $"/api/live/multiview/{sessionId}")
            : Task.FromResult<ActionResult>(NotFound());

    private async Task<ActionResult> ForwardMultiView(HttpMethod method, string path)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return StatusCode(503, new { detail = "Tentacle is not set up" });
        }

        try
        {
            // One multi-view per device (the TV and a browser of the same person each
            // keep theirs): Tentacle is told the device of the caller's token.
            var url = AppendUserId($"{baseUrl}{path}");
            var deviceId = User.FindFirst("Jellyfin-DeviceId")?.Value;
            if (!string.IsNullOrEmpty(deviceId))
            {
                url += (url.Contains('?') ? "&" : "?") + "deviceId=" + Uri.EscapeDataString(deviceId);
            }

            using var request = new HttpRequestMessage(method, url);
            if (method == HttpMethod.Post || method == HttpMethod.Put)
            {
                using var reader = new StreamReader(Request.Body);
                var json = await reader.ReadToEndAsync();
                request.Content = new StringContent(string.IsNullOrWhiteSpace(json) ? "{}" : json,
                    System.Text.Encoding.UTF8, "application/json");
            }

            // Starting opens up to four channels and waits for their first seconds.
            using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(60));
            using var response = await AddClient.SendAsync(request, cts.Token);
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Multi-view: {Error}", ex.Message);
            return StatusCode(502, new { detail = "Tentacle didn't answer" });
        }
    }

    /// <summary>
    /// The multi-view picture, passed through as it comes. Anonymous like Tentacle's
    /// own address for it (a player can't always send credentials): the session id
    /// is the secret, and only Tentacle's multi-view path can be reached.
    /// </summary>
    [HttpGet("MultiView/{sessionId}/Stream")]
    public async Task MultiViewStream([FromRoute] string sessionId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl) || !MultiViewId.IsMatch(sessionId))
        {
            Response.StatusCode = 404;
            return;
        }

        var aborted = HttpContext.RequestAborted;
        try
        {
            using var response = await StreamClient.GetAsync(
                $"{baseUrl}/api/live/multiview/{sessionId}/stream.ts", HttpCompletionOption.ResponseHeadersRead, aborted);
            Response.StatusCode = (int)response.StatusCode;
            if (!response.IsSuccessStatusCode)
            {
                return;
            }

            Response.ContentType = "video/mp2t";
            Response.Headers["Cache-Control"] = "no-cache, no-store";
            await using var upstream = await response.Content.ReadAsStreamAsync(aborted);
            await upstream.CopyToAsync(Response.Body, 188 * 512, aborted);
        }
        catch (OperationCanceledException)
        {
            // The player went away.
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Multi-view picture ended: {Error}", ex.Message);
            if (!Response.HasStarted)
            {
                Response.StatusCode = 502;
            }
        }
    }

    /// <summary>
    /// The multi-view picture for a web browser (fragmented MP4 with the sound of tile
    /// <paramref name="audio"/> only), passed through as it comes. Anonymous like
    /// <see cref="MultiViewStream"/>: the session id is the secret.
    /// </summary>
    /// <param name="sessionId">The multi-view session.</param>
    /// <param name="audio">Which tile is heard (0-3).</param>
    [HttpGet("MultiView/{sessionId}/Web")]
    public Task MultiViewWeb([FromRoute] string sessionId, [FromQuery] int audio = 0) =>
        MultiViewId.IsMatch(sessionId)
            ? PassWebStream($"/api/live/multiview/{sessionId}/web.mp4?audio={Math.Clamp(audio, 0, 3)}", false)
            : NotFoundStream();

    /// <summary>
    /// The guide's muted live preview of one channel for a web browser (small silent
    /// fragmented MP4), for the signed-in caller (Tentacle checks their token and that
    /// the channel is in their lineup, and refuses when no connection is spare).
    /// </summary>
    /// <param name="itemId">The Jellyfin channel item id.</param>
    [HttpGet("LivePreview/{itemId}/Stream")]
    [Authorize]
    public Task LivePreviewStream([FromRoute] string itemId) =>
        Guid.TryParse(itemId, out var id)
            ? PassWebStream($"/api/live/preview/{id:N}/stream.mp4", true)
            : NotFoundStream();

    /// <summary>
    /// Catch-up (Tentacle /api/live/catchup, #867): which of the caller's channels can
    /// replay what they aired, what such a channel aired, and a replay of one programme
    /// (or the one on now from its beginning). Tentacle checks the caller's token and
    /// answers for their own lineup only.
    /// </summary>
    [HttpGet("CatchUp/Channels")]
    [Authorize]
    public Task<ActionResult> GetCatchUpChannels() => ForwardCatchUp(HttpMethod.Get, "/api/live/catchup/channels");

    /// <param name="itemId">The Jellyfin channel item id.</param>
    [HttpGet("CatchUp/Programmes")]
    [Authorize]
    public Task<ActionResult> GetCatchUpProgrammes([FromQuery] string itemId) =>
        Guid.TryParse(itemId, out var id)
            ? ForwardCatchUp(HttpMethod.Get, $"/api/live/catchup/programmes?item_id={id:N}")
            : Task.FromResult<ActionResult>(NotFound());

    [HttpPost("CatchUp")]
    [Authorize]
    public Task<ActionResult> OpenCatchUp() => ForwardCatchUp(HttpMethod.Post, "/api/live/catchup");

    private async Task<ActionResult> ForwardCatchUp(HttpMethod method, string path)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return StatusCode(503, new { detail = "Tentacle is not set up" });
        }

        try
        {
            using var request = new HttpRequestMessage(method, AppendUserId($"{baseUrl}{path}"));
            if (method == HttpMethod.Post)
            {
                using var reader = new StreamReader(Request.Body);
                var json = await reader.ReadToEndAsync();
                request.Content = new StringContent(string.IsNullOrWhiteSpace(json) ? "{}" : json,
                    System.Text.Encoding.UTF8, "application/json");
            }

            using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(30));
            using var response = await AddClient.SendAsync(request, cts.Token);
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Catch-up: {Error}", ex.Message);
            return StatusCode(502, new { detail = "Tentacle didn't answer" });
        }
    }

    /// <summary>
    /// A catch-up replay as MPEG-TS for a player (the TV app), read from
    /// <paramref name="at"/> (UTC epoch seconds, floored to the minute; 0 = the
    /// programme's start). Anonymous like the multi-view picture: the replay id is the
    /// secret, and only Tentacle's replay path can be reached.
    /// </summary>
    [HttpGet("CatchUp/{replayId}/Stream")]
    public async Task CatchUpStream([FromRoute] string replayId, [FromQuery] long at = 0)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl) || !MultiViewId.IsMatch(replayId))
        {
            Response.StatusCode = 404;
            return;
        }

        var aborted = HttpContext.RequestAborted;
        try
        {
            using var response = await StreamClient.GetAsync(
                $"{baseUrl}/api/live/catchup/{replayId}/stream.ts?at={Math.Max(0, at)}",
                HttpCompletionOption.ResponseHeadersRead, aborted);
            Response.StatusCode = (int)response.StatusCode;
            Response.Headers["Cache-Control"] = "no-cache, no-store";
            if (!response.IsSuccessStatusCode)
            {
                Response.ContentType = "application/json";
                await Response.WriteAsync(await response.Content.ReadAsStringAsync(aborted), aborted);
                return;
            }

            Response.ContentType = "video/mp2t";
            await using var upstream = await response.Content.ReadAsStreamAsync(aborted);
            await upstream.CopyToAsync(Response.Body, 188 * 512, aborted);
        }
        catch (OperationCanceledException)
        {
            // The player went away.
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Replay ended: {Error}", ex.Message);
            if (!Response.HasStarted)
            {
                Response.StatusCode = 502;
            }
        }
    }

    /// <summary>
    /// The same replay for a web browser (fragmented MP4). Anonymous: the replay id is
    /// the secret.
    /// </summary>
    [HttpGet("CatchUp/{replayId}/Web")]
    public Task CatchUpWeb([FromRoute] string replayId, [FromQuery] long at = 0) =>
        MultiViewId.IsMatch(replayId)
            ? PassWebStream($"/api/live/catchup/{replayId}/web.mp4?at={Math.Max(0, at)}", false)
            : NotFoundStream();

    private Task NotFoundStream()
    {
        Response.StatusCode = 404;
        return Task.CompletedTask;
    }

    private async Task PassWebStream(string path, bool asCaller)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            Response.StatusCode = 503;
            return;
        }

        var aborted = HttpContext.RequestAborted;
        try
        {
            var url = baseUrl + path;
            using var response = await StreamClient.GetAsync(
                asCaller ? AppendUserId(url) : url, HttpCompletionOption.ResponseHeadersRead, aborted);
            Response.StatusCode = (int)response.StatusCode;
            Response.Headers["Cache-Control"] = "no-cache, no-store";
            if (!response.IsSuccessStatusCode)
            {
                Response.ContentType = "application/json";
                await Response.WriteAsync(await response.Content.ReadAsStringAsync(aborted), aborted);
                return;
            }

            Response.ContentType = "video/mp4";
            await using var upstream = await response.Content.ReadAsStreamAsync(aborted);
            var buffer = new byte[64 * 1024];
            int read;
            while ((read = await upstream.ReadAsync(buffer, aborted)) > 0)
            {
                // Each fragment reaches the browser as soon as it is made.
                await Response.Body.WriteAsync(buffer.AsMemory(0, read), aborted);
                await Response.Body.FlushAsync(aborted);
            }
        }
        catch (OperationCanceledException)
        {
            // The browser went away.
        }
        catch (Exception ex)
        {
            _logger.LogDebug("[Tentacle Discover] Web live picture ended: {Error}", ex.Message);
            if (!Response.HasStarted)
            {
                Response.StatusCode = 502;
            }
        }
    }

    [HttpGet("Notifications")]
    [Authorize]
    public async Task<ActionResult> GetNotifications()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            return Ok(new { notifications = Array.Empty<object>(), notifications_enabled = true });
        }

        try
        {
            // offline=1: Save offline's "ready to save" too (Jellyfin in a
            // browser asks; the TV app, which can't save offline, doesn't)
            var offline = HttpContext.Request.Query["offline"].FirstOrDefault() == "1" ? "?offline=1" : string.Empty;
            var response = await HttpClient.GetStringAsync(AppendUserId($"{baseUrl}/api/notifications{offline}"));
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to fetch notifications: {Error}", ex.Message);
            return Ok(new { notifications = Array.Empty<object>(), notifications_enabled = true });
        }
    }

    /// <summary>
    /// Dismiss a single notification.
    /// </summary>
    [HttpPost("Notifications/{notificationId}/Dismiss")]
    [Authorize]
    public async Task<ActionResult> DismissNotification(int notificationId)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.PostAsync(
                AppendUserId($"{baseUrl}/api/notifications/{notificationId}/dismiss"),
                new StringContent(""));
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to dismiss notification: {Error}", ex.Message);
            return StatusCode(500);
        }
    }

    /// <summary>
    /// Dismiss all notifications for the current user.
    /// </summary>
    [HttpPost("Notifications/DismissAll")]
    [Authorize]
    public async Task<ActionResult> DismissAllNotifications()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.PostAsync(
                AppendUserId($"{baseUrl}/api/notifications/dismiss-all"),
                new StringContent(""));
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to dismiss all notifications: {Error}", ex.Message);
            return StatusCode(500);
        }
    }

    /// <summary>
    /// Toggle notifications on/off for the current user.
    /// </summary>
    [HttpPost("Notifications/Toggle")]
    [Authorize]
    public async Task<ActionResult> ToggleNotifications()
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl)) return NotFound();

        try
        {
            var response = await HttpClient.PostAsync(
                AppendUserId($"{baseUrl}/api/notifications/toggle"),
                new StringContent(""));
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Failed to toggle notifications: {Error}", ex.Message);
            return StatusCode(500);
        }
    }

    /// <summary>
    /// An admin approves a waiting request from its toast (Tentacle's own
    /// approve, the same as Tentacle → Requests). Jellyfin admins only here,
    /// and Tentacle checks again that the caller is one of its admins.
    /// Approving can wait on Radarr/Sonarr, hence the long client.
    /// </summary>
    [HttpPost("Requests/{requestId}/Approve")]
    [Authorize(Policy = "RequiresElevation")]
    public Task<ActionResult> ApproveRequest(int requestId) =>
        AnswerRequest(requestId, "approve");

    /// <summary>
    /// An admin declines a waiting request from its toast (no reason given).
    /// </summary>
    [HttpPost("Requests/{requestId}/Decline")]
    [Authorize(Policy = "RequiresElevation")]
    public Task<ActionResult> DeclineRequest(int requestId) =>
        AnswerRequest(requestId, "decline");

    private async Task<ActionResult> AnswerRequest(int requestId, string answer)
    {
        var baseUrl = GetTentacleUrl();
        if (string.IsNullOrEmpty(baseUrl))
        {
            var (_, message) = DescribeFailure(null);
            return StatusCode(503, new { detail = message });
        }

        try
        {
            var response = await AddClient.PostAsync(
                AppendUserId($"{baseUrl}/api/requests/{requestId}/{answer}"),
                new StringContent("{}", System.Text.Encoding.UTF8, "application/json"));
            var body = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = body, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Discover] Request {Answer} failed: {Error}", answer, ex.Message);
            var (_, message) = DescribeFailure(ex);
            return StatusCode(502, new { detail = message });
        }
    }

    /// <summary>
    /// Undo any extra layer(s) of percent-encoding on a forwarded image URL.
    /// Clients differ in how many times they encode the query value, so decode
    /// until the string stops changing (bounded) or parses as an absolute URI.
    /// </summary>
    private static string NormalizeProxyUrl(string url)
    {
        if (string.IsNullOrEmpty(url))
        {
            return url;
        }

        for (var i = 0; i < 3; i++)
        {
            if (Uri.TryCreate(url, UriKind.Absolute, out _))
            {
                return url;
            }

            var decoded = Uri.UnescapeDataString(url);
            if (string.Equals(decoded, url, StringComparison.Ordinal))
            {
                return url;
            }

            url = decoded;
        }

        return url;
    }

    // Rejected hosts are logged once each. A broken host produced a warning per
    // image, which flooded the Jellyfin server log for as long as the page was open.
    private static readonly System.Collections.Concurrent.ConcurrentDictionary<string, byte> _loggedRejectedHosts = new();

    // ImageProxy is anonymous, so a caller can invent hosts indefinitely. Past this many distinct
    // hosts we stop recording new ones rather than growing the set without limit.
    private const int MaxLoggedRejectedHosts = 64;

    private void LogRejectedHostOnce(string url)
    {
        var host = Uri.TryCreate(url, UriKind.Absolute, out var uri) ? uri.Host : "(unparseable)";
        if (_loggedRejectedHosts.Count >= MaxLoggedRejectedHosts)
        {
            return;
        }

        if (_loggedRejectedHosts.TryAdd(host, 0))
        {
            _logger.LogWarning(
                "[Tentacle Discover] Image proxy rejected disallowed host {Host} (further rejections for this host are not logged)",
                host);
        }
    }

    /// <summary>
    /// Allowlist check for the ImageProxy forward target. Only TheTVDB hosts are
    /// permitted (exact "thetvdb.com" or any "*.thetvdb.com" subdomain).
    /// </summary>
    private static bool IsAllowedImageHost(string url)
    {
        if (!Uri.TryCreate(url, UriKind.Absolute, out var uri))
        {
            return false;
        }

        if (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps)
        {
            return false;
        }

        var host = uri.Host;
        return string.Equals(host, "thetvdb.com", StringComparison.OrdinalIgnoreCase)
               || host.EndsWith(".thetvdb.com", StringComparison.OrdinalIgnoreCase);
    }

    /// <summary>
    /// Lower-case hex MD5 of the raw string, matching the backend's cacheKey scheme.
    /// </summary>
    private static string Md5Hex(string value)
    {
        using var md5 = System.Security.Cryptography.MD5.Create();
        var bytes = md5.ComputeHash(System.Text.Encoding.UTF8.GetBytes(value));
        return Convert.ToHexString(bytes).ToLowerInvariant();
    }

    private static string? LoadEmbeddedResource(string resourceSuffix)
    {
        var assembly = typeof(TentacleDiscoverController).Assembly;
        var name = assembly.GetManifestResourceNames()
            .FirstOrDefault(n => n.EndsWith(resourceSuffix));

        if (name == null) return null;

        using var stream = assembly.GetManifestResourceStream(name);
        if (stream == null) return null;

        using var reader = new StreamReader(stream);
        return reader.ReadToEnd();
    }
}
