using System.Net.Http;
using System.Reflection;
using Jellyfin.Plugin.Tentacle.HomeScreen;
using Jellyfin.Plugin.Tentacle.Services;
using MediaBrowser.Controller.Dto;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.TV;
using Jellyfin.Data.Enums;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.LiveTv;
using MediaBrowser.Controller.TV;
using MediaBrowser.Model.LiveTv;
using MediaBrowser.Controller.Net;
using MediaBrowser.Controller.Playlists;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.Querying;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Api;

/// <summary>
/// API controller that serves homepage section data, JS, and CSS.
/// Replaces HSS + Collection Sections + Media Bar functionality.
/// </summary>
[ApiController]
[Route("[controller]")]
public class TentacleHomeController : ControllerBase
{
    private readonly HomeScreenManager _homeScreenManager;
    private readonly ILibraryManager _libraryManager;
    private readonly IUserManager _userManager;
    private readonly IDtoService _dtoService;
    private readonly IAuthorizationContext _authContext;
    private readonly IUserDataManager _userDataManager;
    private readonly ITVSeriesManager _tvSeriesManager;
    private readonly ILiveTvManager _liveTvManager;
    private readonly ILogger<TentacleHomeController> _logger;

    // Which titles a home row shows, per (playlist + its last save, user, limit, sort).
    // Jellyfin walks every entry of a playlist whenever it is read — a 56k-entry playlist
    // took 13 s per row request and 26 s just to fetch the playlist's own details (test
    // stack), and on a live server Disney+ TV (16.7k entries) took 5.6 s alone and 20-26 s
    // when the Android app loads all rows at once, next to its 30 s timeout. The ids are
    // cached, not the DTOs, so played/progress state is still read fresh per request, and the
    // key carries the playlist's DateLastSaved so any change to the playlist misses the cache.
    private static readonly System.Collections.Concurrent.ConcurrentDictionary<string, (DateTime Expiry, List<Guid> Ids)> _sectionCache = new();
    private static readonly TimeSpan SectionCacheDuration = TimeSpan.FromMinutes(5);

    // How many next episodes to read before ordering them (Continue Watching, Next Up)
    private const int NextUpFetchLimit = 200;

    // How many finished episodes to read for "when was this show last watched"
    private const int LastWatchedFetchLimit = 300;

    /// <summary>Drops cached home-row contents (called by POST /Tentacle/Refresh).</summary>
    public static void ClearSectionCache() => _sectionCache.Clear();

    /// <summary>Drops one user's cached home-row contents (a save of that user's home).</summary>
    public static void ClearSectionCache(Guid userId)
    {
        var marker = $":{userId:N}:";
        foreach (var key in _sectionCache.Keys)
        {
            if (key.Contains(marker, StringComparison.Ordinal))
            {
                _sectionCache.TryRemove(key, out _);
            }
        }
    }

    // Every save of a playlist makes a new key, and /Tentacle/Refresh is the only
    // other thing that clears the cache, so drop expired entries as new ones come in.
    private static void DropExpiredSections()
    {
        if (_sectionCache.Count <= 256)
        {
            return;
        }

        var now = DateTime.UtcNow;
        foreach (var entry in _sectionCache)
        {
            if (entry.Value.Expiry <= now)
            {
                _sectionCache.TryRemove(entry.Key, out _);
            }
        }
    }

    private static readonly HttpClient ProxyClient = new() { Timeout = TimeSpan.FromSeconds(15) };

    // The home JS polls Version every 5 s without waiting for the previous answer.
    // Under ProxyClient's 15 s timeout a hung backend held three polls in flight per
    // open tab; the poll gets its own deadline, shorter than the interval, so at
    // most one is ever outstanding. Must stay below the JS poll interval.
    private static readonly TimeSpan VersionPollTimeout = TimeSpan.FromSeconds(4);

    // Last version the backend actually answered with. A backend outage must not be
    // reported to clients as "the version changed to 0" — the home JS treats any
    // change as a signal to rebuild every row, so an unreachable/flapping backend
    // turned into a full re-fetch storm every poll.
    private static string? _lastKnownVersionJson;

    // Guards the UserSettings.json read-modify-write so concurrent saves don't clobber
    // each other or read a half-written file.
    private static readonly object UserSettingsLock = new();

    public TentacleHomeController(
        HomeScreenManager homeScreenManager,
        ILibraryManager libraryManager,
        IUserManager userManager,
        IDtoService dtoService,
        IAuthorizationContext authContext,
        IUserDataManager userDataManager,
        ITVSeriesManager tvSeriesManager,
        ILiveTvManager liveTvManager,
        ILogger<TentacleHomeController> logger)
    {
        _userDataManager = userDataManager;
        _tvSeriesManager = tvSeriesManager;
        _liveTvManager = liveTvManager;
        _homeScreenManager = homeScreenManager;
        _libraryManager = libraryManager;
        _userManager = userManager;
        _dtoService = dtoService;
        _authContext = authContext;
        _logger = logger;
    }

    /// <summary>
    /// Extracts the caller's Jellyfin access token from the (authenticated) request so
    /// it can be forwarded to the backend as api_key for per-user validation.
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
    /// Appends the forwarded userId (if present in the query) and the caller's token as
    /// api_key so backend smartlist proxies authenticate as the calling user.
    /// </summary>
    private string AppendAuth(string url)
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
    /// Returns the list of homepage sections (rows) for the current user.
    /// </summary>
    [HttpGet("Sections")]
    [Authorize]
    public async Task<ActionResult> GetSections([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        userId = caller.UserId;
        var home = await _homeScreenManager.GetHomeConfigResultAsync(userId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        if (home.Failed)
        {
            // Could not read the config (backend restarting, slow, 5xx): not "home
            // disabled". An error lets clients keep the rows they show; the web home
            // used to empty them on a live refresh, until the next version change (#257).
            // A refusal (401/403 for this caller's token) keeps the 503 too: only the words differ (#951).
            return StatusCode(503, new { enabled = false, error = home.Refused ? "Tentacle refused this sign-in" : "Tentacle did not answer", sections = Array.Empty<object>() });
        }

        var config = home.Config;
        if (config == null)
        {
            // Home off (a 200, unlike the 503 above): a client switches to its own rows.
            return Ok(new { enabled = false, sections = Array.Empty<object>(), homeVersion = home.Version });
        }

        var sections = new List<object>();

        // Hero section
        if (config.Hero is { Enabled: true } hero && !string.IsNullOrEmpty(hero.PlaylistId))
        {
            sections.Add(new
            {
                id = "tentacle_hero",
                type = "hero",
                displayText = hero.DisplayName,
                playlistId = hero.PlaylistId,
            });
        }

        // Row sections (both Tentacle playlists and built-in Jellyfin sections)
        if (config.Rows != null)
        {
            foreach (var row in config.Rows.OrderBy(r => r.Order))
            {
                if (row.IsBuiltin)
                {
                    // Only Tentacle's own rows: Continue Watching, Next Up, On Now, Recordings.
                    // Jellyfin's other home sections are drawn by no client any more
                    // (Lucas, 2026-10-26); a layout the server hasn't cleaned up yet
                    // simply doesn't show them.
                    var tentacleRow = TentacleRows.Find(row.SectionId);
                    if (tentacleRow is null)
                    {
                        continue;
                    }

                    // Next Up while Continue Watching already shows the next episodes: the
                    // same cards twice (the server takes the row out; until then, skip it)
                    if (tentacleRow.SectionId == TentacleRows.NextUp && config.MergeContinueWatching
                        && config.Rows.Any(r => r.IsBuiltin && TentacleRows.Find(r.SectionId)?.SectionId == TentacleRows.ContinueWatching))
                    {
                        continue;
                    }

                    sections.Add(new
                    {
                        id = $"tentacle_builtin_{tentacleRow.SectionId}",
                        type = "builtin",
                        sectionId = tentacleRow.SectionId,
                        displayText = tentacleRow.DisplayName,
                        playlistId = (string?)null,
                        // The row's cards, the same on the web and the TV app: "poster",
                        // "wide", or "onnow" (On Now's own squarer card, no choice).
                        shape = TentacleRows.ShapeOf(row),
                        maxItems = TentacleRows.Limit(row),
                        // Continue Watching: the next episodes of shows being watched join it
                        includeNextUp = tentacleRow.SectionId == TentacleRows.ContinueWatching && config.MergeContinueWatching,
                    });
                }
                else
                {
                    if (string.IsNullOrEmpty(row.PlaylistId))
                    {
                        continue;
                    }

                    sections.Add(new
                    {
                        id = $"tentacle_row_{row.PlaylistId}",
                        type = "row",
                        sectionId = (string?)null,
                        displayText = row.DisplayName,
                        playlistId = row.PlaylistId,
                        shape = string.IsNullOrEmpty(row.Shape) ? "poster" : row.Shape,
                        // The row's item limit, as GetSectionItems applies it. A client
                        // refreshing a row in place can tell a complete answer (this many
                        // items) from a playlist caught mid-rebuild, and so apply a row
                        // the dashboard shortened (androidtv #54).
                        maxItems = Math.Min(row.MaxItems is > 0 ? row.MaxItems.Value : 20, 30),
                    });
                }
            }
        }

        return Ok(new
        {
            enabled = true,
            sections,
            mergeContinueWatching = config.MergeContinueWatching,
            cardPreviews = string.IsNullOrEmpty(config.CardPreviews) ? "local_only" : config.CardPreviews,
            // The user's home version (0 from an older server): a client that remembers
            // it can tell, after a missed push, that its home is old (see POST /Tentacle/Refresh).
            homeVersion = home.Version,
        });
    }

    /// <summary>
    /// Continue Watching, Tentacle's own row: what the person stopped part-way and, when the
    /// row's "Include next episodes" is on, the next episode of each show they're watching, in
    /// one order (most recently watched first, Jellyfin's watch progress; a new season counts
    /// from when it arrived). The web home and the TV app both draw exactly this list, so the
    /// two can't drift apart again.
    /// </summary>
    [HttpGet("ContinueWatching")]
    [Authorize]
    public async Task<ActionResult> GetContinueWatching([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var user = _userManager.GetUserById(caller.UserId);
        if (user == null)
        {
            return NotFound("User not found");
        }

        var config = await _homeScreenManager.GetHomeConfigAsync(caller.UserId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        var row = config?.Rows?.FirstOrDefault(r => r.IsBuiltin && TentacleRows.Find(r.SectionId)?.SectionId == TentacleRows.ContinueWatching);
        var limit = row is null ? TentacleRows.DefaultLimit : TentacleRows.Limit(row);
        var includeNextUp = config?.MergeContinueWatching ?? true;
        var dtoOptions = RowDtoOptions();

        var resume = _libraryManager.GetItemList(new InternalItemsQuery(user)
        {
            OrderBy = new[] { (ItemSortBy.DatePlayed, SortOrder.Descending) },
            IsResumable = true,
            MediaTypes = new[] { MediaType.Video },
            Recursive = true,
            IsVirtualItem = false,
            Limit = limit,
            DtoOptions = dtoOptions,
        });

        var resumed = resume
            .Select(i => (Item: i, Played: _userDataManager.GetUserData(user, i)?.LastPlayedDate))
            .ToList();
        var entries = resumed
            .Where(e => e.Played is not null)
            .Select(e => (e.Item, Played: e.Played!.Value))
            .ToList();

        if (includeNextUp)
        {
            // An episode left part-way long ago (or opened by accident) isn't where the person is
            // in the show once they finished one after it: the next episode is.
            var next = NextEpisodes(user, dtoOptions);
            var byShow = next.GroupBy(n => ((Episode)n.Item).SeriesId).ToDictionary(g => g.Key, g => g.First());
            entries.RemoveAll(e => e.Item is Episode ep
                && ep.SeriesId != Guid.Empty
                && byShow.TryGetValue(ep.SeriesId, out var n)
                && TentacleRows.LeftBehind(e.Played, EpisodeNumber(ep), n.LastFinished, EpisodeNumber((Episode)n.Item)));
            entries.AddRange(next.Select(n => (n.Item, n.Played)));
        }

        // In progress but never played (a position saved without a playback): after Next Up,
        // which places a show's next episode by when the show was last watched.
        entries.AddRange(resumed.Where(e => e.Played is null).Select(e => (e.Item, DateTime.MinValue)));

        return RowOf(user, entries, limit, dtoOptions);
    }

    /// <summary>
    /// Next Up, Tentacle's own row: the next episode of each show the person is watching, most
    /// recently watched first, a new season counting from when it arrived. Offered only while
    /// Continue Watching's "Next episodes" is off (then these are in that row instead); drawn
    /// the same on the web and the TV app.
    /// </summary>
    [HttpGet("NextUp")]
    [Authorize]
    public async Task<ActionResult> GetNextUpRow([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var user = _userManager.GetUserById(caller.UserId);
        if (user == null)
        {
            return NotFound("User not found");
        }

        var config = await _homeScreenManager.GetHomeConfigAsync(caller.UserId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        var row = config?.Rows?.FirstOrDefault(r => r.IsBuiltin && TentacleRows.Find(r.SectionId)?.SectionId == TentacleRows.NextUp);
        var limit = row is null ? TentacleRows.DefaultLimit : TentacleRows.Limit(row);
        var dtoOptions = RowDtoOptions();
        return RowOf(user, NextEpisodes(user, dtoOptions).Select(n => (n.Item, n.Played)).ToList(), limit, dtoOptions);
    }

    /// <summary>
    /// The next episode of every show the person is watching (Jellyfin's Next Up), each with
    /// when its show counts as last watched (TentacleRows.NextUpDate) and when an episode of
    /// it was last finished. All of them, not
    /// Jellyfin's first few: Jellyfin lists them by last watched, so a new season of a show
    /// finished months ago would be cut before it could be put in front.
    /// </summary>
    private List<(BaseItem Item, DateTime Played, DateTime LastFinished)> NextEpisodes(Jellyfin.Database.Implementations.Entities.User user, DtoOptions dtoOptions)
    {
        var nextUp = _tvSeriesManager.GetNextUp(
            new NextUpQuery { User = user, Limit = NextUpFetchLimit, EnableResumable = true, EnableTotalRecordCount = false },
            dtoOptions).Items;
        if (nextUp.Count == 0)
        {
            return new List<(BaseItem, DateTime, DateTime)>();
        }

        // Each show's most recently played episode: when, and when it was added
        var lastWatched = new Dictionary<Guid, (DateTime Played, DateTime Added)>();
        var watched = LastWatchedEpisodes(user, null, LastWatchedFetchLimit);
        AddLastWatched(lastWatched, watched, user);

        var offered = new List<Episode>();
        foreach (var next in nextUp.OfType<Episode>())
        {
            // In progress: Continue Watching's resume list has it, by when it was played. Not one
            // without a last-played date: that list puts it last, past the row's limit, and
            // Jellyfin's EnableResumable = false would drop the show from Next Up too.
            if (_userDataManager.GetUserData(user, next) is { PlaybackPositionTicks: > 0, LastPlayedDate: not null })
            {
                continue;
            }

            offered.Add(next);
        }

        // Shows watched before those episodes: one question for all of them. None when the list
        // was everything the person ever finished: a show missing from it (its first episode
        // started, never finished) has no watched episode to find.
        if (watched.Count >= LastWatchedFetchLimit)
        {
            var older = offered.Select(next => next.SeriesId)
                .Where(id => id != Guid.Empty && !lastWatched.ContainsKey(id))
                .Distinct()
                .ToArray();
            if (older.Length > 0)
            {
                AddLastWatched(lastWatched, LastWatchedEpisodes(user, older, null), user);
            }
        }

        var entries = new List<(BaseItem Item, DateTime Played, DateTime LastFinished)>();
        foreach (var next in offered)
        {
            var last = lastWatched.GetValueOrDefault(next.SeriesId);
            entries.Add((next, TentacleRows.NextUpDate(
                last.Played,
                last.Added == DateTime.MinValue ? null : last.Added,
                next.DateCreated == DateTime.MinValue ? null : next.DateCreated), last.Played));
        }

        return entries;
    }

    private static (int? Season, int? Episode) EpisodeNumber(Episode ep) => (ep.ParentIndexNumber, ep.IndexNumber);

    /// <summary>Episodes the person finished, most recently played first; of these shows only when given.</summary>
    private IReadOnlyList<BaseItem> LastWatchedEpisodes(Jellyfin.Database.Implementations.Entities.User user, Guid[]? shows, int? limit)
        => _libraryManager.GetItemList(new InternalItemsQuery(user)
        {
            AncestorIds = shows ?? Array.Empty<Guid>(),
            IncludeItemTypes = new[] { BaseItemKind.Episode },
            IsPlayed = true,
            OrderBy = new[] { (ItemSortBy.DatePlayed, SortOrder.Descending) },
            Recursive = true,
            Limit = limit,
            DtoOptions = new DtoOptions(false),
        });

    /// <summary>Keeps the first (latest) episode of each show that has none yet.</summary>
    private void AddLastWatched(Dictionary<Guid, (DateTime Played, DateTime Added)> lastWatched, IReadOnlyList<BaseItem> episodes, Jellyfin.Database.Implementations.Entities.User user)
    {
        foreach (var ep in episodes.OfType<Episode>())
        {
            if (ep.SeriesId != Guid.Empty && !lastWatched.ContainsKey(ep.SeriesId))
            {
                lastWatched[ep.SeriesId] = (_userDataManager.GetUserData(user, ep)?.LastPlayedDate ?? DateTime.MinValue, ep.DateCreated);
            }
        }
    }

    /// <summary>A Continue Watching or Next Up row: one card per show, in order, at most <paramref name="limit"/>.</summary>
    private ActionResult RowOf(Jellyfin.Database.Implementations.Entities.User user, List<(BaseItem Item, DateTime Played)> entries, int limit, DtoOptions dtoOptions)
    {
        var items = TentacleRows.ContinueWatchingOrder(
            entries.Select(e => (e.Item.Id, e.Item is Episode ep ? ep.SeriesId : Guid.Empty, e.Played)).ToList(),
            limit);
        var byId = entries.GroupBy(e => e.Item.Id).ToDictionary(g => g.Key, g => g.First().Item);
        var dtos = Services.JellyfinCompat.GetBaseItemDtos(_dtoService, items.Select(id => byId[id]).ToList(), dtoOptions, user);
        return Ok(new QueryResult<BaseItemDto>(dtos));
    }

    /// <summary>
    /// Recordings, Tentacle's own row: the household's latest finished Live TV recordings,
    /// newest first, as the person may see them. Drawn with the recording cards ("Recording ·
    /// Fri 23 Oct") on the web and the TV app.
    /// </summary>
    [HttpGet("Recordings")]
    [Authorize]
    public async Task<ActionResult> GetRecordingsRow([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var user = _userManager.GetUserById(caller.UserId);
        if (user == null)
        {
            return NotFound("User not found");
        }

        var config = await _homeScreenManager.GetHomeConfigAsync(caller.UserId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        var row = config?.Rows?.FirstOrDefault(r => r.IsBuiltin && TentacleRows.Find(r.SectionId)?.SectionId == TentacleRows.Recordings);
        var limit = row is null ? TentacleRows.DefaultLimit : TentacleRows.Limit(row);
        try
        {
            var result = await _liveTvManager.GetRecordingsAsync(
                new RecordingQuery { UserId = user.Id, IsInProgress = false, Limit = 100, EnableTotalRecordCount = false },
                RowDtoOptions()).ConfigureAwait(false);
            var newest = result.Items
                .OrderByDescending(d => d.DateCreated ?? DateTime.MinValue)
                .Take(limit)
                .ToList();
            return Ok(new QueryResult<BaseItemDto>(newest));
        }
        catch (Exception ex)
        {
            // No Live TV set up, or no access: no row
            _logger.LogDebug("[Tentacle Home] Recordings row not read: {Error}", ex.Message);
            return Ok(new QueryResult<BaseItemDto>(Array.Empty<BaseItemDto>()));
        }
    }

    /// <summary>The fields and pictures a home row's cards need (as for playlist rows).</summary>
    private static DtoOptions RowDtoOptions() => new()
    {
        Fields = new[]
        {
            ItemFields.PrimaryImageAspectRatio,
            ItemFields.MediaSourceCount,
            ItemFields.Overview,
            ItemFields.Genres,
            ItemFields.Path,
            ItemFields.DateCreated,
        },
        ImageTypes = new[]
        {
            ImageType.Primary,
            ImageType.Backdrop,
            ImageType.Thumb,
        },
        ImageTypeLimit = 1,
        EnableUserData = true,
    };

    /// <summary>
    /// Returns items for a specific section/playlist.
    /// </summary>
    [HttpGet("Section/{playlistId}")]
    [Authorize]
    public async Task<ActionResult> GetSectionItems(string playlistId, [FromQuery] Guid userId)
    {
        if (!Guid.TryParse(playlistId, out var playlistGuid))
        {
            return BadRequest("Invalid playlist ID");
        }

        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        userId = caller.UserId;

        var user = _userManager.GetUserById(userId);
        if (user == null)
        {
            return NotFound("User not found");
        }

        var item = _libraryManager.GetItemById(playlistGuid);
        if (item is not Playlist playlist)
        {
            return NotFound("Playlist not found");
        }

        // Tentacle playlists are per-user and private (IsPublic=false). Without this
        // check any signed-in user could read any other user's playlist by GUID.
        if (!CallerIdentity.CanReadPlaylist(playlist, user))
        {
            return Forbid();
        }

        // Read row config (max_items, sort) from home config
        var limit = 20;
        RowConfig? row = null;
        var config = await _homeScreenManager.GetHomeConfigAsync(userId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        if (config?.Rows != null)
        {
            row = config.Rows.FirstOrDefault(r => r.PlaylistId == playlistId);
            if (row?.MaxItems is > 0)
            {
                limit = row.MaxItems.Value;
            }
        }

        // Hard ceiling: 30 items per home row. Keeps payloads small and TV row
        // rendering snappy; also clamps legacy configs saved before the cap.
        limit = Math.Min(limit, 30);

        var dtoOptions = new DtoOptions
        {
            // Path lets a client tell a local file from a provider .strm (the
            // card-previews "local_only" policy); without it every row card
            // counted as not local. It is the item's own file path, which any
            // user can already read from /Items?Fields=Path; MediaSources is
            // deliberately left out (for a .strm it carries the provider URL).
            Fields = new[]
            {
                ItemFields.PrimaryImageAspectRatio,
                ItemFields.MediaSourceCount,
                ItemFields.Overview,
                ItemFields.Genres,
                ItemFields.Path,
            },
            ImageTypes = new[]
            {
                ImageType.Primary,
                ImageType.Backdrop,
                ImageType.Thumb,
            },
            ImageTypeLimit = 1,
        };

        var sectionCacheKey = $"{playlist.Id:N}:{playlist.DateLastSaved.Ticks}:{userId:N}:{limit}:{row?.SortBy}:{row?.SortOrder}";
        List<BaseItem> finalItems;
        if (_sectionCache.TryGetValue(sectionCacheKey, out var cachedSection) && DateTime.UtcNow < cachedSection.Expiry)
        {
            // Re-checked per request against the user's current access (library and
            // parental), so a library taken away while the row is cached is hidden at once.
            finalItems = cachedSection.Ids
                .Select(id => _libraryManager.GetItemById(id))
                .OfType<BaseItem>()
                .Where(i => i.IsVisibleStandalone(user))
                .ToList();
        }
        else
        {
            // One show for all of its episodes
            var grouped = PlaylistTitles.Read(_libraryManager, playlist, user);

            // Apply sort from home config (same pattern as hero sort)
            // For "datecreated", trust the playlist order set by the Python backend
            // (which uses Tentacle's date_added — more reliable than Jellyfin's DateCreated
            // which can shift after metadata refreshes or library rescans).
            // No sort_by configured means "leave it as the backend populated it", the same
            // as an explicit "random". Defaulting to releasedate here silently re-sorted
            // every row that the dashboard had not given an explicit sort.
            var sortBy = row?.SortBy?.ToLowerInvariant() ?? "none";
            var descending = !string.Equals(row?.SortOrder, "Ascending", StringComparison.OrdinalIgnoreCase);
            IEnumerable<BaseItem> sorted = sortBy switch
            {
                "communityrating" => descending
                    ? grouped.OrderByDescending(i => i.CommunityRating ?? 0)
                    : grouped.OrderBy(i => i.CommunityRating ?? 0),
                "releasedate" => descending
                    ? grouped.OrderByDescending(i => i.PremiereDate ?? DateTime.MinValue)
                    : grouped.OrderBy(i => i.PremiereDate ?? DateTime.MinValue),
                "name" => descending
                    ? grouped.OrderByDescending(i => i.SortName)
                    : grouped.OrderBy(i => i.SortName),
                "datecreated" => grouped,
                // "random" and any unspecified/unknown sort: trust the playlist order the
                // Python backend already populated. It stores a STABLE order (including a
                // fixed random shuffle applied once at populate time). Re-shuffling here on
                // every request made rows swap items and re-order on each home refresh
                // ("order changed while it was open" / "doesn't match Tentacle"), and the
                // per-request .Take(limit) over a fresh shuffle also dropped items.
                _ => grouped,
            };

            finalItems = sorted.Take(limit).ToList();
            DropExpiredSections();
            _sectionCache[sectionCacheKey] = (DateTime.UtcNow.Add(SectionCacheDuration), finalItems.Select(i => i.Id).ToList());
        }

        var dtos = Services.JellyfinCompat.GetBaseItemDtos(_dtoService, finalItems, dtoOptions, user);

        return Ok(new QueryResult<BaseItemDto>(dtos));
    }

    /// <summary>
    /// Returns a version counter that increments whenever playlists are modified.
    /// Polled by the home page JS to detect changes and live-update rows.
    /// </summary>
    [HttpGet("Version")]
    [Authorize]
    public async Task<ActionResult> GetPlaylistVersion()
    {
        var plugin = Plugin.Instance;
        if (plugin == null || string.IsNullOrEmpty(plugin.Configuration.TentacleUrl))
        {
            return Ok(new { version = 0 });
        }

        try
        {
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(HttpContext.RequestAborted);
            deadline.CancelAfter(VersionPollTimeout);
            var response = await ProxyClient.GetStringAsync(
                $"{plugin.Configuration.TentacleUrl.TrimEnd('/')}/api/smartlists/version",
                deadline.Token);
            _lastKnownVersionJson = response;
            return Content(response, "application/json");
        }
        catch (Exception ex)
        {
            // Replay the last version the backend gave us instead of inventing 0:
            // a transient failure must not look like "everything changed".
            _logger.LogDebug(ex, "[Tentacle Home] Version poll failed; replaying last known version");
            if (_lastKnownVersionJson != null)
            {
                return Content(_lastKnownVersionJson, "application/json");
            }

            return Ok(new { version = 0 });
        }
    }

    /// <summary>
    /// Returns hero/spotlight items with full image data.
    /// </summary>
    [HttpGet("Hero")]
    [Authorize]
    public async Task<ActionResult> GetHeroItems([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        userId = caller.UserId;
        var config = await _homeScreenManager.GetHomeConfigAsync(userId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        if (config?.Hero is not { Enabled: true } hero || string.IsNullOrEmpty(hero.PlaylistId))
        {
            return Ok(new QueryResult<BaseItemDto>());
        }

        if (!Guid.TryParse(hero.PlaylistId, out var playlistGuid))
        {
            return Ok(new QueryResult<BaseItemDto>());
        }

        var user = _userManager.GetUserById(userId);
        if (user == null)
        {
            return Ok(new QueryResult<BaseItemDto>());
        }

        var item = _libraryManager.GetItemById(playlistGuid);
        if (item is not Playlist playlist)
        {
            return Ok(new QueryResult<BaseItemDto>());
        }

        // The hero's playlist id comes from the caller's own home config, which
        // they can set to any GUID (POST /TentacleHome/Hero stores it as given).
        // Same rule as a row: only a playlist this user may read. Empty rather
        // than 403, like every other reason there is no hero to show.
        if (!CallerIdentity.CanReadPlaylist(playlist, user))
        {
            return Ok(new QueryResult<BaseItemDto>());
        }

        var dtoOptions = new DtoOptions
        {
            Fields = new[]
            {
                ItemFields.PrimaryImageAspectRatio,
                ItemFields.Overview,
                ItemFields.Genres,
                ItemFields.MediaSourceCount,
                ItemFields.Path, // see GetSectionItems
            },
            ImageTypes = new[]
            {
                ImageType.Primary,
                ImageType.Backdrop,
                ImageType.Logo,
                ImageType.Banner,
                ImageType.Thumb,
            },
            ImageTypeLimit = 3,
        };

        // Apply hero-specific sort from config
        // For "datecreated", trust the playlist order from the Python backend
        // (uses Tentacle's date_added, more reliable than Jellyfin's DateCreated).
        var heroSort = hero.SortBy?.ToLowerInvariant() ?? "random";
        var descending = !string.Equals(hero.SortOrder, "Ascending", StringComparison.OrdinalIgnoreCase);

        // The titles that may be shown, in order: read from the playlist once, like a row
        // (see _sectionCache). Reading a 5,000-title playlist took 4-5 s at every home page.
        var heroCacheKey = $"hero:{playlist.Id:N}:{playlist.DateLastSaved.Ticks}:{userId:N}:{hero.RequireLogo}:{hero.RequireTrailer}:{heroSort}:{descending}";
        if (!_sectionCache.TryGetValue(heroCacheKey, out var cachedHero) || DateTime.UtcNow >= cachedHero.Expiry)
        {
            // One show for all of its episodes, then optionally filter for polished hero look
            var grouped = PlaylistTitles.Read(_libraryManager, playlist, user);

            // When require_logo is true, only show items with both backdrop AND logo (title image)
            // When false, only require a backdrop image
            var filtered = hero.RequireLogo
                ? grouped.Where(i => i.GetImages(ImageType.Backdrop).Any() && i.GetImages(ImageType.Logo).Any())
                : grouped.Where(i => i.GetImages(ImageType.Backdrop).Any());

            // When require_trailer is true, only show items that have at least one trailer URL
            if (hero.RequireTrailer)
            {
                filtered = filtered.Where(i => i.RemoteTrailers != null && i.RemoteTrailers.Count > 0);
            }

            IEnumerable<BaseItem> sorted = heroSort switch
            {
                "communityrating" => descending
                    ? filtered.OrderByDescending(i => i.CommunityRating ?? 0)
                    : filtered.OrderBy(i => i.CommunityRating ?? 0),
                "releasedate" => descending
                    ? filtered.OrderByDescending(i => i.PremiereDate ?? DateTime.MinValue)
                    : filtered.OrderBy(i => i.PremiereDate ?? DateTime.MinValue),
                "name" => descending
                    ? filtered.OrderByDescending(i => i.SortName)
                    : filtered.OrderBy(i => i.SortName),
                "datecreated" => filtered,
                _ => filtered, // random: drawn anew per request below
            };

            DropExpiredSections();
            cachedHero = (DateTime.UtcNow.Add(SectionCacheDuration), sorted.Select(i => i.Id).ToList());
            _sectionCache[heroCacheKey] = cachedHero;
        }

        IEnumerable<Guid> heroIds = heroSort is "communityrating" or "releasedate" or "name" or "datecreated"
            ? cachedHero.Ids
            : cachedHero.Ids.OrderBy(_ => Random.Shared.Next());

        // Access is checked again per request, as for a cached row.
        var count = hero.ItemCount > 0 ? hero.ItemCount : 10;
        var heroItems = heroIds
            .Select(id => _libraryManager.GetItemById(id))
            .OfType<BaseItem>()
            .Where(i => i.IsVisibleStandalone(user))
            .Take(count)
            .ToList();

        var dtos = Services.JellyfinCompat.GetBaseItemDtos(_dtoService, heroItems, dtoOptions, user);

        return Ok(new QueryResult<BaseItemDto>(dtos));
    }

    /// <summary>
    /// Serves the Tentacle homepage JavaScript (injected into index.html).
    /// </summary>
    [HttpGet("/Tentacle/home.js")]
    public ActionResult GetHomeJs() => ServeAsset("tentacle-home.js", "application/javascript");

    /// <summary>
    /// Serves the Tentacle logo image (embedded resource).
    /// </summary>
    [HttpGet("/Tentacle/logo.png")]
    public ActionResult GetLogo()
    {
        var assembly = typeof(TentacleHomeController).Assembly;
        var name = assembly.GetManifestResourceNames()
            .FirstOrDefault(n => n.EndsWith("tentacle-logo.png"));

        if (name == null)
        {
            return NotFound();
        }

        var stream = assembly.GetManifestResourceStream(name);
        if (stream == null)
        {
            return NotFound();
        }

        return File(stream, "image/png");
    }

    /// <summary>
    /// Serves the Tentacle homepage CSS (injected into index.html).
    /// </summary>
    [HttpGet("/Tentacle/home.css")]
    public ActionResult GetHomeCss() => ServeAsset("tentacle-home.css", "text/css");

    /// <summary>
    /// Returns user-specific section visibility settings.
    /// </summary>
    [HttpGet("UserSettings")]
    [Authorize]
    public async Task<ActionResult> GetUserSettings([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var settings = LoadUserSettings(caller.UserId);
        return Ok(settings);
    }

    /// <summary>
    /// Saves user-specific section visibility settings.
    /// </summary>
    [HttpPost("UserSettings")]
    [Authorize]
    public async Task<ActionResult> SaveUserSettings([FromBody] UserSectionSettings settings)
    {
        // The UserId in the body is a claim, not an identity. Taking it at face value
        // let any signed-in user overwrite another user's saved home layout.
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, settings.UserId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        settings.UserId = caller.UserId;
        SaveUserSettingsToDisk(settings);
        return Ok(new { status = "ok" });
    }

    /// <summary>
    /// Returns all available playlists from Tentacle (for hero picker, etc.).
    /// </summary>
    [HttpGet("Playlists")]
    [Authorize]
    public async Task<ActionResult> GetPlaylists()
    {
        var config = Plugin.Instance?.Configuration;
        var baseUrl = config?.TentacleUrl?.TrimEnd('/') ?? "";
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var httpClient = ProxyClient;
            var response = await httpClient.GetAsync(AppendAuth($"{baseUrl}/api/smartlists/all-playlists"));
            var result = await response.Content.ReadAsStringAsync();
            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Home] Failed to fetch playlists: {Error}", ex.Message);
            return StatusCode(500, new { success = false, message = TentacleDiscoverController.DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// Returns the current hero playlist ID and display name.
    /// </summary>
    [HttpGet("HeroConfig")]
    [Authorize]
    public async Task<ActionResult> GetHeroConfig([FromQuery] Guid userId)
    {
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var home = await _homeScreenManager.GetHomeConfigResultAsync(caller.UserId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        if (home.Failed)
        {
            // Not "hero off": the media bar keeps what it shows on an error (#257).
            return StatusCode(503, new { enabled = false, error = home.Refused ? "Tentacle refused this sign-in" : "Tentacle did not answer" });
        }

        var homeConfig = home.Config;
        if (homeConfig?.Hero is { Enabled: true } hero && !string.IsNullOrEmpty(hero.PlaylistId))
        {
            // The sort and filters are here too so a client can tell that the
            // hero's content changed, not only its playlist (a sort change used
            // to reach the web home only after a full page reload).
            return Ok(new
            {
                enabled = true,
                playlistId = hero.PlaylistId,
                displayName = hero.DisplayName,
                trailerAudio = hero.TrailerAudio,
                itemCount = hero.ItemCount,
                sortBy = hero.SortBy,
                sortOrder = hero.SortOrder,
                requireLogo = hero.RequireLogo,
                requireTrailer = hero.RequireTrailer,
                homeVersion = home.Version,
            });
        }

        // Return whatever the backend has — defaults are set by the Tentacle dashboard, not the plugin
        var fallbackHero = homeConfig?.Hero;
        return Ok(new { enabled = false, playlistId = "", displayName = "", trailerAudio = fallbackHero?.TrailerAudio ?? false, itemCount = fallbackHero?.ItemCount ?? 10, homeVersion = home.Version });
    }

    private static readonly object[] DefaultToolbar =
    {
        new { id = "search", enabled = true },
        new { id = "discover", enabled = true },
        new { id = "activity", enabled = true },
        new { id = "favorites", enabled = true },
        new { id = "libraries", enabled = true },
        new { id = "shuffle", enabled = false },
        new { id = "genres", enabled = false },
    };

    /// <summary>
    /// Returns toolbar button configuration (visibility and order).
    /// </summary>
    [HttpGet("Toolbar")]
    [Authorize]
    public async Task<ActionResult> GetToolbar([FromQuery] Guid userId)
    {
        // The toolbar lives in the per-user home config, so the userId has to be the
        // caller's own, exactly as for Sections / Hero / HeroConfig / UserSettings.
        var caller = await CallerIdentity.ResolveAsync(_authContext, HttpContext, userId).ConfigureAwait(false);
        if (!caller.Allowed)
        {
            return Forbid();
        }

        var home = await _homeScreenManager.GetHomeConfigResultAsync(caller.UserId, GetApiKey(), HttpContext.RequestAborted).ConfigureAwait(false);
        var homeConfig = home.Config;
        // Every client fetches this at start-up, so it also carries the server's
        // answer on focus previews (all / local_only / off). Absent = local_only: a
        // preview of a provider (.strm) title opens a provider connection per card
        // scrolled over, which can cut a running recording (androidtv#47), so nobody
        // gets that without choosing it.
        var cardPreviews = string.IsNullOrEmpty(homeConfig?.CardPreviews) ? "local_only" : homeConfig!.CardPreviews;
        var toolbar = homeConfig?.Toolbar;
        if (toolbar != null && toolbar.Count > 0)
        {
            return Ok(new { buttons = toolbar, cardPreviews, homeVersion = home.Version });
        }

        // No toolbar in the user's home config yet. The backend's write_home_config() skips a
        // user who has no smart playlists, so a new household member (or anyone Tentacle has
        // not built playlists for) never gets one. The web navbar falls back to its own defaults
        // on an empty list, but the Android TV app hid every button, Search and Libraries
        // included. Answer with the same defaults write_home_config() uses (services/smartlists.py).
        // When the config could not be read at all, the defaults are only a stand-in:
        // `fallback` tells a client that already shows the user's own toolbar to keep it (#257).
        return Ok(new { buttons = DefaultToolbar, cardPreviews, fallback = home.Failed, homeVersion = home.Version });
    }

    /// <summary>
    /// Proxies a hero set request to the Tentacle backend.
    /// Accepts {"playlist_id": "some-guid"}
    /// </summary>
    [HttpPost("Hero")]
    [Authorize]
    public async Task<ActionResult> SetHero([FromBody] System.Text.Json.JsonElement body)
    {
        var config = Plugin.Instance?.Configuration;
        var baseUrl = config?.TentacleUrl?.TrimEnd('/') ?? "";
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var httpClient = ProxyClient;
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await httpClient.PostAsync(AppendAuth($"{baseUrl}/api/smartlists/hero"), content);
            var result = await response.Content.ReadAsStringAsync();

            // Clear the home screen cache so the new hero takes effect (only when it actually changed)
            if (response.IsSuccessStatusCode)
                _homeScreenManager.ClearCache();

            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Home] Failed to set hero: {Error}", ex.Message);
            return StatusCode(500, new { success = false, message = TentacleDiscoverController.DescribeFailure(ex).Message });
        }
    }

    /// <summary>
    /// Proxies a reorder request to the Tentacle backend.
    /// Accepts {"order": ["playlist-id-1", "playlist-id-2", ...]}
    /// </summary>
    [HttpPost("Reorder")]
    [Authorize]
    public async Task<ActionResult> ReorderSections([FromBody] System.Text.Json.JsonElement body)
    {
        var config = Plugin.Instance?.Configuration;
        var baseUrl = config?.TentacleUrl?.TrimEnd('/') ?? "";
        if (string.IsNullOrEmpty(baseUrl))
        {
            return BadRequest("Tentacle URL not configured");
        }

        try
        {
            var httpClient = ProxyClient;
            var content = new StringContent(body.GetRawText(), System.Text.Encoding.UTF8, "application/json");
            var response = await httpClient.PostAsync(AppendAuth($"{baseUrl}/api/smartlists/reorder"), content);
            var result = await response.Content.ReadAsStringAsync();

            // Clear the home screen cache so the new order takes effect (only when it actually changed)
            if (response.IsSuccessStatusCode)
                _homeScreenManager.ClearCache();

            return new ContentResult { Content = result, ContentType = "application/json", StatusCode = (int)response.StatusCode };
        }
        catch (Exception ex)
        {
            _logger.LogWarning("[Tentacle Home] Failed to reorder: {Error}", ex.Message);
            return StatusCode(500, new { success = false, message = TentacleDiscoverController.DescribeFailure(ex).Message });
        }
    }

    [HttpGet("/Tentacle/details.js")]
    public ActionResult GetDetailsJs() => ServeAsset("tentacle-details.js", "application/javascript");

    [HttpGet("/Tentacle/details.css")]
    public ActionResult GetDetailsCss() => ServeAsset("tentacle-details.css", "text/css");

    [HttpGet("/Tentacle/navbar.js")]
    public ActionResult GetNavbarJs() => ServeAsset("tentacle-navbar.js", "application/javascript");

    [HttpGet("/Tentacle/navbar.css")]
    public ActionResult GetNavbarCss() => ServeAsset("tentacle-navbar.css", "text/css");

    [HttpGet("/Tentacle/mediabar.js")]
    public ActionResult GetMediaBarJs() => ServeAsset("tentacle-mediabar.js", "application/javascript");

    [HttpGet("/Tentacle/mediabar.css")]
    public ActionResult GetMediaBarCss() => ServeAsset("tentacle-mediabar.css", "text/css");

    [HttpGet("/Tentacle/mdblist.js")]
    public ActionResult GetMdbListJs() => ServeAsset("tentacle-mdblist.js", "application/javascript");

    [HttpGet("/Tentacle/tmdb.js")]
    public ActionResult GetTmdbJs() => ServeAsset("tentacle-tmdb.js", "application/javascript");

    [HttpGet("/Tentacle/mdblist.css")]
    public ActionResult GetMdbListCss() => ServeAsset("tentacle-mdblist.css", "text/css");

    [HttpGet("/Tentacle/notifications.js")]
    public ActionResult GetNotificationsJs() => ServeAsset("tentacle-notifications.js", "application/javascript");

    [HttpGet("/Tentacle/notifications.css")]
    public ActionResult GetNotificationsCss() => ServeAsset("tentacle-notifications.css", "text/css");

    [HttpGet("/Tentacle/login.js")]
    public ActionResult GetLoginJs() => ServeAsset("tentacle-login.js", "application/javascript");

    [HttpGet("/Tentacle/login.css")]
    public ActionResult GetLoginCss() => ServeAsset("tentacle-login.css", "text/css");

    [HttpGet("/Tentacle/play.js")]
    public ActionResult GetPlayJs() => ServeAsset("tentacle-play.js", "application/javascript");

    [HttpGet("/Tentacle/why.js")]
    public ActionResult GetWhyJs() => ServeAsset("tentacle-why.js", "application/javascript");

    [HttpGet("/Tentacle/subs.js")]
    public ActionResult GetSubsJs() => ServeAsset("tentacle-subs.js", "application/javascript");

    /// <summary>
    /// Returns an embedded CSS/JS resource. A request carrying the current boot
    /// stamp (?v=) is cacheable for a long time — the stamp changes on every plugin
    /// update / restart; anything else is served uncacheable.
    /// </summary>
    private ActionResult ServeAsset(string resourceSuffix, string contentType)
    {
        var content = LoadEmbeddedResource(resourceSuffix);
        if (content == null)
        {
            return NotFound();
        }

        // index.html injects these with ?v=<boot stamp>, which already invalidates them
        // on every plugin update / restart. Sending no-store on top of that made every
        // page load re-download the whole injected bundle; honour the stamp instead.
        var stamp = Request.Query["v"].FirstOrDefault();
        Response.Headers["Cache-Control"] =
            string.Equals(stamp, Patching.IndexHtmlPatch.CacheBust, StringComparison.Ordinal)
                ? "public, max-age=31536000, immutable"
                : "no-cache, no-store, must-revalidate";
        return Content(content, contentType);
    }

    private static string? LoadEmbeddedResource(string resourceSuffix)
    {
        var assembly = typeof(TentacleHomeController).Assembly;
        var name = assembly.GetManifestResourceNames()
            .FirstOrDefault(n => n.EndsWith(resourceSuffix));

        if (name == null)
        {
            return null;
        }

        using var stream = assembly.GetManifestResourceStream(name);
        if (stream == null)
        {
            return null;
        }

        using var reader = new StreamReader(stream);
        return reader.ReadToEnd();
    }

    private UserSectionSettings LoadUserSettings(Guid userId)
    {
        var settingsPath = GetUserSettingsPath();
        lock (UserSettingsLock)
        {
            if (!System.IO.File.Exists(settingsPath))
            {
                return new UserSectionSettings { UserId = userId };
            }

            try
            {
                var json = System.IO.File.ReadAllText(settingsPath);
                var allSettings = System.Text.Json.JsonSerializer.Deserialize<List<UserSectionSettings>>(json)
                                  ?? new List<UserSectionSettings>();

                return allSettings.FirstOrDefault(s => s.UserId == userId)
                       ?? new UserSectionSettings { UserId = userId };
            }
            catch
            {
                return new UserSectionSettings { UserId = userId };
            }
        }
    }

    private void SaveUserSettingsToDisk(UserSectionSettings settings)
    {
        var settingsPath = GetUserSettingsPath();
        lock (UserSettingsLock)
        {
            var allSettings = new List<UserSectionSettings>();

            if (System.IO.File.Exists(settingsPath))
            {
                try
                {
                    var json = System.IO.File.ReadAllText(settingsPath);
                    allSettings = System.Text.Json.JsonSerializer.Deserialize<List<UserSectionSettings>>(json)
                                  ?? new List<UserSectionSettings>();
                }
                catch
                {
                    allSettings = new List<UserSectionSettings>();
                }
            }

            allSettings.RemoveAll(s => s.UserId == settings.UserId);
            allSettings.Add(settings);

            var dir = Path.GetDirectoryName(settingsPath);
            if (!string.IsNullOrEmpty(dir))
            {
                Directory.CreateDirectory(dir);
            }

            var output = System.Text.Json.JsonSerializer.Serialize(allSettings, new System.Text.Json.JsonSerializerOptions { WriteIndented = true });
            System.IO.File.WriteAllText(settingsPath, output);
        }
    }

    private static string GetUserSettingsPath()
    {
        var plugin = Plugin.Instance;
        if (plugin == null)
        {
            return "/config/plugins/configurations/Jellyfin.Plugin.Tentacle/UserSettings.json";
        }

        var configDir = Path.GetDirectoryName(plugin.ConfigurationFilePath) ?? "/config";
        return Path.Combine(configDir, "UserSettings.json");
    }
}

/// <summary>
/// Per-user section visibility settings.
/// </summary>
public class UserSectionSettings
{
    public Guid UserId { get; set; }

    public List<string> EnabledSections { get; set; } = new();

    public List<string> DisabledSections { get; set; } = new();
}
