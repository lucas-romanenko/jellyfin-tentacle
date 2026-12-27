using System.Collections.Concurrent;
using System.Net.Http;
using Jellyfin.Data.Enums;
using MediaBrowser.Model.Dto;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Skip intro on the first episode someone watches of a show.
///
/// Why: Tentacle found a season's intros only after a play, and an episode
/// has no intro until another episode (its partner) is read too, so the
/// first episode anybody watched of a show never offered Skip intro.
///
/// How: every client opens a show's, season's or episode's page with
/// Jellyfin's item request (<c>/Items/{id}</c>, <c>/Users/{user}/Items/{id}</c>:
/// Jellyfin Web, the phone apps built on it, the TV app). After Jellyfin
/// answered one for a Series, Season or Episode, Tentacle is told
/// (<c>/api/segments/opened</c>, the person's token): it reads ahead the
/// episode they'd play next, below every play. Once per person and title
/// in <see cref="Every"/>, in the background; the page never waits for it.
/// </summary>
public sealed class SegmentReadAheadFilter : IAsyncActionFilter
{
    private static readonly HashSet<(string Controller, string Action)> ItemActions = new()
    {
        ("UserLibrary", "GetItem"),
        ("UserLibrary", "GetItemLegacy"),
    };

    private static readonly TimeSpan Every = TimeSpan.FromMinutes(30);
    private static readonly ConcurrentDictionary<string, DateTime> Told = new();
    private static readonly HttpClient Client = new() { Timeout = TimeSpan.FromSeconds(10) };

    private readonly ILogger<SegmentReadAheadFilter> _logger;

    public SegmentReadAheadFilter(ILogger<SegmentReadAheadFilter> logger)
    {
        _logger = logger;
    }

    /// <summary>Whether an item of this kind has episodes to read ahead.</summary>
    public static bool Opens(BaseItemKind? kind)
        => kind is BaseItemKind.Series or BaseItemKind.Season or BaseItemKind.Episode;

    /// <summary>The home hero's trailer lookup (Fields=RemoteTrailers on every slide) is nobody opening a page.</summary>
    public static bool IsTrailerPeek(string fields)
        => string.Equals(fields?.Trim(), "RemoteTrailers", StringComparison.OrdinalIgnoreCase);

    /// <summary>True when this person and item weren't told within <see cref="Every"/> (and marks them told).</summary>
    public static bool Due(string userId, Guid itemId, DateTime now)
    {
        var key = $"{userId}:{itemId:N}";
        if (Told.TryGetValue(key, out var at) && now - at < Every)
        {
            return false;
        }

        if (Told.Count > 2000)
        {
            Told.Clear();
        }

        Told[key] = now;
        return true;
    }

    /// <summary>Not told after all (Tentacle didn't take it): the next open tells it again.</summary>
    public static void Forget(string userId, Guid itemId) => Told.TryRemove($"{userId}:{itemId:N}", out _);

    /// <inheritdoc />
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var executed = await next().ConfigureAwait(false);
        try
        {
            if (context.ActionDescriptor is not ControllerActionDescriptor action
                || !ItemActions.Contains((action.ControllerName, action.ActionName))
                || executed.Result is not ObjectResult { Value: BaseItemDto dto }
                || !Opens(dto.Type)
                || IsTrailerPeek(context.HttpContext.Request.Query["Fields"].ToString()))
            {
                return;
            }

            var baseUrl = Plugin.Instance?.Configuration?.TentacleUrl?.TrimEnd('/');
            var token = PluginKeysClient.ExtractToken(context.HttpContext.Request);
            var userId = context.HttpContext.User.FindFirst("Jellyfin-UserId")?.Value ?? string.Empty;
            // A server API key (Tentacle's own tagging, other tools) is nobody opening a page.
            var apiKey = string.Equals(context.HttpContext.User.FindFirst("Jellyfin-IsApiKey")?.Value, "true", StringComparison.OrdinalIgnoreCase);
            if (apiKey || string.IsNullOrEmpty(baseUrl) || string.IsNullOrEmpty(token) || string.IsNullOrEmpty(userId)
                || !Due(userId, dto.Id, DateTime.UtcNow))
            {
                return;
            }

            var itemId = dto.Id;
            var url = $"{baseUrl}/api/segments/opened/{itemId:N}?api_key={Uri.EscapeDataString(token)}";
            _ = Task.Run(async () =>
            {
                try
                {
                    using var resp = await Client.PostAsync(url, null).ConfigureAwait(false);
                    if ((int)resp.StatusCode >= 500)
                    {
                        // Tentacle couldn't queue it now: the next open tells it again.
                        // A 4xx (not accepted) stays told for the 30 min.
                        Forget(userId, itemId);
                    }
                }
                catch (Exception ex)
                {
                    Forget(userId, itemId);
                    // Not told (Tentacle restarting): the play still has it read.
                    _logger.LogDebug("[Tentacle] Tentacle not told about an opened page: {Error}", ex.Message);
                }
            });
        }
        catch (Exception ex)
        {
            // Never fail a page over this.
            _logger.LogDebug(ex, "[Tentacle] Read-ahead for Skip intro not asked");
        }
    }
}
