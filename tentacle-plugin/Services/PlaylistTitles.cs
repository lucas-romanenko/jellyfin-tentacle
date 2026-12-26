using System.Collections.Concurrent;
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Controller.Dto;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Playlists;
using Microsoft.Extensions.Hosting;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// The titles a playlist shows on Home: its films, and one show for all of that show's
/// episodes, in the order of the first entry the person may see.
/// A TV playlist holds every episode (17,782 for 300 shows on a live install), and reading an
/// entry means loading the episode, its season, its show and their folders to check access.
/// Jellyfin keeps only some hundred titles in memory (CacheSize, 100 per processor), so nearly
/// every entry came from the database: 5.7 s for that one row, 21 s for a whole home page.
/// Once one visible episode has put its show in the list the others add nothing, so they are
/// not read. For that the show of each episode is remembered here (read from the database a
/// thousand at a time), until Jellyfin says the episode changed or went.
/// </summary>
public sealed class PlaylistTitles : IHostedService
{
    // About 80 bytes each. Past this many it starts over.
    private const int MaxRemembered = 250_000;

    private const int LearnAtOnce = 1000;

    // Episode -> its show; anything else -> itself.
    private static readonly ConcurrentDictionary<Guid, Guid> _showOf = new();

    private readonly ILibraryManager _libraryManager;

    public PlaylistTitles(ILibraryManager libraryManager)
    {
        _libraryManager = libraryManager;
    }

    /// <summary>The playlist's titles this person may see (library access, parental rating and tags).</summary>
    public static List<BaseItem> Read(ILibraryManager libraryManager, Playlist playlist, User user)
    {
        if (_showOf.Count > MaxRemembered)
        {
            _showOf.Clear();
        }

        var entries = playlist.LinkedChildren;

        Learn(libraryManager, entries);

        // Every film and one episode per show. The show's other episodes wait. What isn't known
        // (Jellyfin hasn't looked the entry up yet, an episode without a show) is read as well.
        var first = new List<LinkedChild>();
        var firstOf = new Dictionary<Guid, Guid>();
        var waiting = new List<(Guid Show, LinkedChild Entry)>();
        foreach (var entry in entries)
        {
            if (entry.ItemId is { } id && _showOf.TryGetValue(id, out var show) && !firstOf.TryAdd(show, id))
            {
                waiting.Add((show, entry));
            }
            else
            {
                first.Add(entry);
            }
        }

        var visible = VisibleEntries(first, user);

        // The first episode of a show may be hidden from this person (its own rating or tag)
        // while a later one isn't: those shows are read whole, as Jellyfin would.
        var seen = visible.Select(i => i.Id).ToHashSet();
        var again = waiting.Where(w => !seen.Contains(firstOf[w.Show])).Select(w => w.Entry).ToList();
        if (again.Count > 0)
        {
            visible.AddRange(VisibleEntries(again, user));
            var place = new Dictionary<Guid, int>(entries.Length);
            for (var i = 0; i < entries.Length; i++)
            {
                if (entries[i].ItemId is { } id)
                {
                    place.TryAdd(id, i);
                }
            }

            visible = visible.OrderBy(i => place.GetValueOrDefault(i.Id, int.MaxValue)).ToList();
        }

        var titles = new List<BaseItem>();
        var taken = new HashSet<Guid>();
        foreach (var item in visible)
        {
            var title = item is Episode episode ? episode.Series : item;
            if (title is null)
            {
                continue;
            }

            if (taken.Add(title.Id))
            {
                titles.Add(title);
            }
        }

        return titles;
    }

    private static void Learn(ILibraryManager libraryManager, LinkedChild[] entries)
    {
        var unknown = entries
            .Select(e => e.ItemId ?? Guid.Empty)
            .Where(id => id != Guid.Empty && !_showOf.ContainsKey(id))
            .Distinct();
        foreach (var ids in unknown.Chunk(LearnAtOnce))
        {
            var query = new InternalItemsQuery
            {
                ItemIds = ids,
                DtoOptions = new DtoOptions(false) { EnableImages = false, EnableUserData = false },
            };
            foreach (var item in libraryManager.GetItemList(query))
            {
                if (item is not Episode episode)
                {
                    _showOf[item.Id] = item.Id;
                }
                else if (episode.SeriesId != Guid.Empty)
                {
                    _showOf[item.Id] = episode.SeriesId;
                }
            }
        }
    }

    /// <summary>
    /// The entries this person may see, in order: the same filter as Jellyfin's
    /// <c>/Items?ParentId={playlist}</c>. <c>GetLinkedChildren(user)</c> keeps only items from
    /// libraries the person has access to; <c>IsVisible</c> adds parental rating and tags.
    /// <c>IsVisible</c> alone does not check library access, so a shared or public playlist, or
    /// a list holding titles from a library the person can't open, showed those titles in the
    /// row. The playlist made here is only a holder for the entries: it is never saved.
    /// </summary>
    private static List<BaseItem> VisibleEntries(List<LinkedChild> entries, User user)
        => new Playlist { LinkedChildren = entries.ToArray() }.GetLinkedChildren(user).Where(i => i.IsVisible(user)).ToList();

    public Task StartAsync(CancellationToken cancellationToken)
    {
        _libraryManager.ItemUpdated += Forget;
        _libraryManager.ItemRemoved += Forget;
        return Task.CompletedTask;
    }

    public Task StopAsync(CancellationToken cancellationToken)
    {
        _libraryManager.ItemUpdated -= Forget;
        _libraryManager.ItemRemoved -= Forget;
        return Task.CompletedTask;
    }

    private static void Forget(object? sender, ItemChangeEventArgs e) => _showOf.TryRemove(e.Item.Id, out _);
}
