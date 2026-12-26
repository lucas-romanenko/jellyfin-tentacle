using MediaBrowser.Model.Dto;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// A film's version in the person's own language comes first for them (#957).
///
/// Why: Tentacle writes a provider film's other-language copies beside its
/// .strm as Jellyfin versions ("Heat (1995) - French.strm"). Jellyfin lists
/// the bare name first, so everyone plays the household's version unless
/// they pick another; someone who chose "Films in: French" in Tentacle
/// should not have to pick it every time.
///
/// How: an MVC filter on the item's page (/Items/{id}: the details page's
/// version picker) and on PlaybackInfo (what a player plays when it asks
/// without a version): after Jellyfin answered, the source whose file is
/// "&lt;title&gt; - &lt;their version&gt;.strm" moves to the front. A request for one
/// version (MediaSourceId) gets that one only, as before. Nothing changes
/// when Tentacle can't say, when they kept the usual version, or when the
/// film has no version in their language.
/// </summary>
public sealed class VersionOrderFilter : IAsyncActionFilter
{
    private static readonly HashSet<(string Controller, string Action)> Actions = new()
    {
        ("MediaInfo", "GetPostedPlaybackInfo"),
        ("MediaInfo", "GetPlaybackInfo"),
        ("UserLibrary", "GetItem"),
        ("UserLibrary", "GetItemLegacy"),
    };

    private readonly ILogger<VersionOrderFilter> _logger;

    /// <summary>
    /// Initializes a new instance of the <see cref="VersionOrderFilter"/> class.
    /// </summary>
    /// <param name="logger">The logger.</param>
    public VersionOrderFilter(ILogger<VersionOrderFilter> logger)
    {
        _logger = logger;
    }

    /// <inheritdoc />
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var executed = await next().ConfigureAwait(false);
        if (context.ActionDescriptor is not ControllerActionDescriptor action
            || !Actions.Contains((action.ControllerName, action.ActionName)))
        {
            return;
        }

        try
        {
            var sources = executed.Result switch
            {
                ObjectResult { Value: PlaybackInfoResponse info } => info.MediaSources,
                ObjectResult { Value: BaseItemDto dto } => dto.MediaSources,
                _ => null,
            };
            if (sources is null || sources.Count < 2)
            {
                return;
            }

            Guid.TryParse(context.HttpContext.User.FindFirst("Jellyfin-UserId")?.Value, out var userId);
            var prefs = await WatchPrefs.ForAsync(userId, context.HttpContext.Request).ConfigureAwait(false);
            if (prefs is null || string.IsNullOrEmpty(prefs.AudioVersion))
            {
                return;
            }

            var reordered = TheirsFirst(sources, prefs.AudioVersion);
            if (reordered is null)
            {
                return;
            }

            switch (executed.Result)
            {
                case ObjectResult { Value: PlaybackInfoResponse info }:
                    info.MediaSources = reordered;
                    break;
                case ObjectResult { Value: BaseItemDto dto }:
                    dto.MediaSources = reordered;
                    break;
            }
        }
        catch (Exception ex)
        {
            // Never fail a play over this: Jellyfin's answer goes out as it was.
            _logger.LogWarning(ex, "[Tentacle] Could not put the person's language version first");
        }
    }

    /// <summary>
    /// The sources with the one in <paramref name="version"/> first; null when there is none or it is
    /// already first.
    /// </summary>
    /// <param name="sources">Jellyfin's sources of one title.</param>
    /// <param name="version">The version's name ("French").</param>
    /// <returns>The new order, or null.</returns>
    public static MediaSourceInfo[]? TheirsFirst(IReadOnlyList<MediaSourceInfo> sources, string version)
    {
        var ending = $" - {version}.strm";
        var index = -1;
        for (var i = 0; i < sources.Count; i++)
        {
            // A .strm's source carries the link it holds as its Path; its Name is what
            // follows "<title> - " in the file name (Jellyfin's version picker).
            if (string.Equals((sources[i].Name ?? string.Empty).Trim(), version, StringComparison.OrdinalIgnoreCase)
                || (sources[i].Path ?? string.Empty).EndsWith(ending, StringComparison.OrdinalIgnoreCase))
            {
                index = i;
                break;
            }
        }

        if (index <= 0)
        {
            return null;
        }

        var list = sources.ToList();
        var theirs = list[index];
        list.RemoveAt(index);
        list.Insert(0, theirs);
        return list.ToArray();
    }
}
