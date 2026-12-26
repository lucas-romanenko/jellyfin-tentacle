using System.Globalization;
using System.Reflection;
using System.Text.RegularExpressions;
using HarmonyLib;
using Jellyfin.Data.Enums;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Model.Entities;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// A provider film or episode (.strm) shows its length before its first play (#1031).
///
/// Why: Tentacle writes the TMDB length into each film's .nfo
/// (<c>&lt;runtime&gt;</c>), and Jellyfin's TMDB episode provider has the
/// episode's. Jellyfin 10.11 reads both, then drops them: when metadata is
/// merged (MetadataService.MergeBaseItemData) a length is kept only for items
/// that are neither audio nor video, because a video's length is meant to come
/// from ffprobe. A .strm is probed only on its first play, so until then its
/// detail page shows no length (on a live install 3,827 of 3,842 provider
/// films, Dec 2026). Probing every .strm to get it would be one provider
/// connection per title.
///
/// How: a Harmony postfix on the film and episode metadata services'
/// MergeData keeps the incoming length for a .strm video that has none. That
/// runs for every merge of a refresh: the .nfo into Jellyfin's working copy
/// (which has the .strm path but not IsShortcut), TMDB into it, and the working
/// copy into the item. A length the item already has (the probe's, measured)
/// is never replaced, and a locked runtime stays as the user set it. A length
/// kept this way does follow the title: "Fix it" gives the item another film's
/// .nfo, and the old film's length would stay until the first play. Films
/// already in the library are filled once after Jellyfin starts from their own
/// .nfo (a local file read, no TMDB or provider request); episodes have no .nfo
/// and fill at their next metadata refresh. If a later Jellyfin renames the
/// method, nothing is patched and a warning is logged: lengths then appear
/// after the first play, as before.
/// </summary>
public sealed class ShortcutRuntimePatch : IHostedService
{
    private static readonly Harmony HarmonyInstance = new("jellyfin.plugin.tentacle.shortcut.runtime");

    private static readonly Regex RuntimeElement = new(@"<runtime>\s*([^<]*?)\s*</runtime>", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

    // Long enough for the library to settle after a start; the pass is local reads only.
    private static readonly TimeSpan BackfillDelay = TimeSpan.FromMinutes(2);

    // A save Jellyfin refuses ("database is locked" while its guide or library refresh writes) is waited out and tried
    // again: on a library of 21,000 films one refused save ended the pass with 12,000 films left.
    private static readonly TimeSpan SaveRetryDelay = TimeSpan.FromSeconds(30);
    private const int SaveAttempts = 10;

    private readonly ILibraryManager _libraryManager;
    private readonly ILogger<ShortcutRuntimePatch> _logger;
    private readonly CancellationTokenSource _stop = new();
    private Task? _backfill;

    public ShortcutRuntimePatch(ILibraryManager libraryManager, ILogger<ShortcutRuntimePatch> logger)
    {
        _libraryManager = libraryManager;
        _logger = logger;
    }

    /// <inheritdoc />
    public Task StartAsync(CancellationToken cancellationToken)
    {
        Apply(_logger);
        _backfill = Task.Run(() => BackfillAsync(_stop.Token), CancellationToken.None);
        return Task.CompletedTask;
    }

    /// <inheritdoc />
    public async Task StopAsync(CancellationToken cancellationToken)
    {
        _stop.Cancel();
        if (_backfill is not null)
        {
            try
            {
                await _backfill.WaitAsync(cancellationToken).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
            }
        }
    }

    public static void Apply(ILogger logger)
    {
        try
        {
            // An earlier copy of this plugin in the same process (Jellyfin restarts in-process) patched it too.
            HarmonyInstance.UnpatchAll(HarmonyInstance.Id);
            PatchMerge(logger, "MediaBrowser.Providers.Movies.MovieMetadataService", nameof(MovieMerged));
            PatchMerge(logger, "MediaBrowser.Providers.TV.EpisodeMetadataService", nameof(EpisodeMerged));
        }
        catch (Exception ex)
        {
            logger.LogWarning(ex, "[Tentacle] Could not patch Jellyfin's metadata merge: provider titles show their length after the first play, as before");
        }
    }

    private static void PatchMerge(ILogger logger, string typeName, string postfixName)
    {
        var type = AppDomain.CurrentDomain.GetAssemblies()
            .Select(a => a.GetType(typeName, false))
            .FirstOrDefault(t => t != null);
        var method = type?.GetMethod("MergeData", BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.DeclaredOnly);
        var names = method?.GetParameters().Select(p => p.Name).ToArray();
        if (method != null && names!.Length >= 5 && names[0] == "source" && names[1] == "target" && names[2] == "lockedFields"
            && names[4] == "mergeMetadataSettings")
        {
            HarmonyInstance.Patch(method, postfix: new HarmonyMethod(typeof(ShortcutRuntimePatch).GetMethod(postfixName, BindingFlags.NonPublic | BindingFlags.Static)));
            logger.LogInformation("[Tentacle] Harmony patch applied to {Type}.MergeData (a .strm keeps its .nfo/TMDB length until it is probed)", type!.Name);
        }
        else
        {
            logger.LogWarning("[Tentacle] Jellyfin's {Type}.MergeData not found: provider titles show their length after the first play, as before", typeName);
        }
    }

    /// <summary>Whether the path is a shortcut (.strm), as Jellyfin's video resolver decides it.</summary>
    public static bool IsShortcutPath(string? path)
        => !string.IsNullOrEmpty(path) && path.EndsWith(".strm", StringComparison.OrdinalIgnoreCase);

    /// <summary>The length to give <paramref name="target"/>: the incoming <paramref name="sourceTicks"/> for a .strm video
    /// that has none and whose runtime isn't locked; else null (leave it as Jellyfin merged it). With
    /// <paramref name="intoItem"/> (the refresh's result going into the item itself, not one provider's answer into the
    /// working copy) it also takes the place of a length that no probe measured.</summary>
    public static long? RuntimeToKeep(BaseItem? target, long? sourceTicks, IReadOnlyCollection<MetadataField>? lockedFields, bool intoItem = false)
    {
        if (target is not Video video || !(video.IsShortcut || IsShortcutPath(video.Path)))
        {
            return null;
        }

        if (sourceTicks is not > 0 || video.RunTimeTicks == sourceTicks)
        {
            return null;
        }

        if (video.RunTimeTicks.HasValue && !(intoItem && !IsMeasured(video)))
        {
            return null;
        }

        return lockedFields?.Contains(MetadataField.Runtime) == true ? null : sourceTicks;
    }

    // Only a probe sets the picture's size and lists the file's audio and video. The list is a database read: asked only
    // for a film without a picture size whose length is about to change.
    private static bool IsMeasured(Video video)
        => video.Width > 0 || video.Height > 0
            || video.GetMediaStreams().Any(s => s.Type is MediaStreamType.Audio or MediaStreamType.Video);

    /// <summary>The length in a film .nfo's <c>&lt;runtime&gt;</c> (minutes, read as Jellyfin's BaseNfoParser reads it), or null.</summary>
    public static long? NfoRuntimeTicks(string? nfo)
    {
        if (string.IsNullOrEmpty(nfo))
        {
            return null;
        }

        var match = RuntimeElement.Match(nfo);
        if (!match.Success)
        {
            return null;
        }

        var first = match.Groups[1].Value.Split(' ')[0];
        return int.TryParse(first, NumberStyles.Integer, CultureInfo.InvariantCulture, out var minutes) && minutes > 0
            ? TimeSpan.FromMinutes(minutes).Ticks
            : null;
    }

    private static void MovieMerged(MetadataResult<Movie> source, MetadataResult<Movie> target, MetadataField[] lockedFields, bool mergeMetadataSettings)
        => Fill(source?.Item, target?.Item, lockedFields, mergeMetadataSettings);

    private static void EpisodeMerged(MetadataResult<Episode> source, MetadataResult<Episode> target, MetadataField[] lockedFields, bool mergeMetadataSettings)
        => Fill(source?.Item, target?.Item, lockedFields, mergeMetadataSettings);

    private static void Fill(BaseItem? source, BaseItem? target, MetadataField[] lockedFields, bool intoItem)
    {
        try
        {
            if (source is null || target is null)
            {
                return;
            }

            var keep = RuntimeToKeep(target, source.RunTimeTicks, lockedFields, intoItem);
            if (keep.HasValue)
            {
                target.RunTimeTicks = keep;
            }
        }
        catch
        {
            // Jellyfin's merge as it was.
        }
    }

    private async Task BackfillAsync(CancellationToken cancellationToken)
    {
        try
        {
            await Task.Delay(BackfillDelay, cancellationToken).ConfigureAwait(false);
            var films = _libraryManager.GetItemList(new InternalItemsQuery
            {
                IncludeItemTypes = new[] { BaseItemKind.Movie },
                IsVirtualItem = false,
                Recursive = true,
            });

            var filled = 0;
            foreach (var film in films)
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (film.IsLocked || film.RunTimeTicks.HasValue || !IsShortcutPath(film.Path))
                {
                    continue;
                }

                var ticks = RuntimeToKeep(film, NfoRuntimeTicks(ReadNfo(film.Path)), film.LockedFields);
                if (!ticks.HasValue)
                {
                    continue;
                }

                await SaveLengthAsync(film, ticks.Value, cancellationToken).ConfigureAwait(false);
                filled++;
            }

            if (filled > 0)
            {
                _logger.LogInformation("[Tentacle] {Count} provider films got their length from their .nfo (#1031)", filled);
            }
        }
        catch (OperationCanceledException)
        {
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "[Tentacle] Could not fill provider films' lengths from their .nfo");
        }
    }

    private async Task SaveLengthAsync(BaseItem film, long ticks, CancellationToken cancellationToken)
    {
        for (var attempt = 1; ; attempt++)
        {
            film.RunTimeTicks = ticks;
            try
            {
                // None: only the length is saved. From ImageUpdate up, LibraryManager.RunMetadataSavers opens and
                // hashes every image of the film again (30 ms a film), and a library with the Nfo saver on gets a
                // movie.nfo beside each film.
                await film.UpdateToRepositoryAsync(ItemUpdateType.None, cancellationToken).ConfigureAwait(false);
                return;
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                film.RunTimeTicks = null;   // not saved: the next pass must still find it without a length
                if (attempt >= SaveAttempts)
                {
                    throw;
                }

                _logger.LogDebug(ex, "[Tentacle] The length of {Film} was not saved, tried again", film.Name);
            }

            await Task.Delay(SaveRetryDelay, cancellationToken).ConfigureAwait(false);
            if (film.RunTimeTicks.HasValue)
            {
                return;   // probed by a first play meanwhile: measured, not replaced
            }
        }
    }

    // The film's own .nfo next to its .strm (Tentacle writes <name>.nfo), else movie.nfo in its folder.
    private static string? ReadNfo(string strmPath)
    {
        foreach (var candidate in new[] { Path.ChangeExtension(strmPath, ".nfo"), Path.Combine(Path.GetDirectoryName(strmPath) ?? string.Empty, "movie.nfo") })
        {
            try
            {
                if (File.Exists(candidate))
                {
                    return File.ReadAllText(candidate);
                }
            }
            catch (IOException)
            {
            }
            catch (UnauthorizedAccessException)
            {
            }
        }

        return null;
    }
}
