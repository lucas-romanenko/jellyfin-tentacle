using System.Collections.Concurrent;
using System.Net.Http;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Each person sees only the subtitles in their own languages.
///
/// Why: a provider episode carries up to 48 text tracks; Jellyfin listed
/// them all ("Ca", "Eu", "Gl" …), and picking one made Jellyfin read the
/// whole episode for all 48 while the person waited.
///
/// How: an MVC filter on PlaybackInfo (what every player's menu is built
/// from) and on the item's page (/Items/{id}: the details page's picker).
/// After Jellyfin answered, a source's subtitle streams are cut to the
/// person's languages (Tentacle's <c>/api/watch/prefs</c>, <see cref="WatchPrefs"/>):
/// per language, kind (plain, SDH, forced) one entry, the file Tentacle wrote
/// beside the title (external) before the same track inside the file, whose
/// reading Jellyfin would start again. Names are plain ("English",
/// "English SDH"). The default track Jellyfin picked by the person's
/// language and mode is kept, or moved to the entry that stands for it.
/// A streamed title (Tentacle VOD) with no subtitle in their languages lists
/// none; a file on disk keeps the tracks it has (#1017), and while nobody
/// chose languages (only the built-in English) a file on disk with a short
/// list (a few languages) is left as it is too. Nothing changes when
/// Tentacle can't say what the person reads.
///
/// A play (PlaybackInfo) also tells Tentacle the person started the title
/// (<c>/api/subtitles/playing</c>): it gets that title's subtitles ready
/// and its season's next episodes', in the background.
/// </summary>
public sealed class SubtitleMenuFilter : IAsyncActionFilter
{
    private static readonly HashSet<(string Controller, string Action)> PlaybackActions = new()
    {
        ("MediaInfo", "GetPostedPlaybackInfo"),
        ("MediaInfo", "GetPlaybackInfo"),
    };

    private static readonly HashSet<(string Controller, string Action)> ItemActions = new()
    {
        ("UserLibrary", "GetItem"),
        ("UserLibrary", "GetItemLegacy"),
    };

    // Tentacle is told once per person and title in this long (PlaybackInfo
    // comes again at every seek, audio or subtitle change).
    private static readonly TimeSpan PlayingEvery = TimeSpan.FromMinutes(30);
    private static readonly ConcurrentDictionary<string, DateTime> ToldPlaying = new();
    private static readonly HttpClient Client = new() { Timeout = TimeSpan.FromSeconds(10) };

    private readonly ILogger<SubtitleMenuFilter> _logger;

    public SubtitleMenuFilter(ILogger<SubtitleMenuFilter> logger)
    {
        _logger = logger;
    }

    /// <inheritdoc />
    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var executed = await next().ConfigureAwait(false);
        if (context.ActionDescriptor is not ControllerActionDescriptor action)
        {
            return;
        }

        var key = (action.ControllerName, action.ActionName);
        var playback = PlaybackActions.Contains(key);
        if (!playback && !ItemActions.Contains(key))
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
            if (sources is null || sources.Count == 0)
            {
                return;
            }

            if (playback && context.ActionArguments.TryGetValue("itemId", out var played) && played is Guid playedId)
            {
                foreach (var source in sources)
                {
                    ServeFilesBeside(source, playedId, PluginKeysClient.ExtractToken(context.HttpContext.Request));
                }
            }

            Guid.TryParse(context.HttpContext.User.FindFirst("Jellyfin-UserId")?.Value, out var userId);
            // Before the menu, and for everyone: it is also what has the
            // season's intros and credits found (Skip intro), so it can't
            // depend on whether anybody chose subtitle languages.
            if (playback && context.ActionArguments.TryGetValue("itemId", out var raw) && raw is Guid itemId)
            {
                TellPlaying(userId, itemId, context.HttpContext.Request);
            }

            // The caller's own choices (Tentacle answers for the token's person).
            var prefs = await WatchPrefs.ForAsync(userId, context.HttpContext.Request).ConfigureAwait(false);
            if (prefs is null || prefs.Languages.Count == 0)
            {
                return;
            }

            foreach (var source in sources)
            {
                Filter(source, prefs.Languages, prefs.Chosen);
            }
        }
        catch (Exception ex)
        {
            // Never fail a play over this: Jellyfin's answer goes out as it was.
            _logger.LogWarning(ex, "[Tentacle] Could not cut the subtitle list to the person's languages");
        }
    }

    /// <summary>
    /// For a title that plays from an address (a .strm), Jellyfin gives a subtitle file beside it, in a
    /// format the player reads as it is, by its path on the server ("/media/.../Film.en.srt"). The TV app
    /// asked the server for that path and got 404: every subtitle Tentacle made ready was listed, and none
    /// showed. It gets Jellyfin's own address for the file instead, as for a title on disk.
    /// </summary>
    public static void ServeFilesBeside(MediaSourceInfo source, Guid itemId, string token)
    {
        foreach (var s in source.MediaStreams ?? Array.Empty<MediaStream>())
        {
            if (s.Type != MediaStreamType.Subtitle || !s.IsExternal || s.IsExternalUrl != true
                || string.IsNullOrEmpty(s.DeliveryUrl) || s.DeliveryUrl.Contains("://", StringComparison.Ordinal))
            {
                continue;
            }

            var format = string.Equals(s.Codec, "subrip", StringComparison.OrdinalIgnoreCase) ? "srt" : s.Codec?.ToLowerInvariant();
            if (string.IsNullOrEmpty(format))
            {
                continue;
            }

            s.DeliveryUrl = $"/Videos/{itemId}/{source.Id}/Subtitles/{s.Index}/0/Stream.{format}"
                + (string.IsNullOrEmpty(token) ? string.Empty : "?ApiKey=" + Uri.EscapeDataString(token));
            s.IsExternalUrl = false;
        }
    }

    private void TellPlaying(Guid userId, Guid itemId, Microsoft.AspNetCore.Http.HttpRequest request)
    {
        var key = $"{userId:N}:{itemId:N}";
        var now = DateTime.UtcNow;
        if (ToldPlaying.TryGetValue(key, out var at) && now - at < PlayingEvery)
        {
            return;
        }

        ToldPlaying[key] = now;
        if (ToldPlaying.Count > 2000)
        {
            ToldPlaying.Clear();
        }

        var baseUrl = Plugin.Instance?.Configuration?.TentacleUrl?.TrimEnd('/');
        var token = PluginKeysClient.ExtractToken(request);
        if (string.IsNullOrEmpty(baseUrl) || string.IsNullOrEmpty(token))
        {
            return;
        }

        var url = $"{baseUrl}/api/subtitles/playing/{itemId:N}?api_key={Uri.EscapeDataString(token)}";
        _ = Task.Run(async () =>
        {
            try
            {
                using var resp = await Client.PostAsync(url, null).ConfigureAwait(false);
                if ((int)resp.StatusCode >= 500)
                {
                    ToldPlaying.TryRemove(key, out _);
                }
            }
            catch (Exception ex)
            {
                // Not told (Tentacle restarting): the title's next PlaybackInfo tries again.
                ToldPlaying.TryRemove(key, out _);
                _logger.LogDebug("[Tentacle] Tentacle not told about a play: {Error}", ex.Message);
            }
        });
    }

    // How many subtitle languages a file on disk may have and still be left
    // uncut while nobody chose (#1017).
    public const int ShortList = 4;

    /// <summary>
    /// Cut one source's subtitle streams to <paramref name="languages"/>
    /// (see the class); <paramref name="chosen"/> false while they are only the
    /// built-in English. Returns how many were removed.
    /// </summary>
    public static int Filter(MediaSourceInfo source, IReadOnlyList<string> languages, bool chosen = true)
    {
        var streams = source.MediaStreams;
        if (streams is null)
        {
            return 0;
        }

        var wanted = languages.Select(Languages.Normalize).Where(l => l.Length > 0).ToList();
        var subs = streams.Where(s => s.Type == MediaStreamType.Subtitle).ToList();
        if (subs.Count == 0 || wanted.Count == 0)
        {
            return 0;
        }

        var vod = VodNoVideoCopyFilter.IsTentacleVodUrl(source.Path);
        // Nobody chose (the built-in English): a file on disk with a few
        // languages ("English · Lithuanian") keeps them (#1017); the cut is
        // for long lists (a download with 40 languages) and streamed titles.
        if (!chosen && !vod && subs.Select(s => KeyOf(s).Item1).Distinct().Count() <= ShortList)
        {
            return 0;
        }

        var keep = new List<MediaStream>();
        var seen = new HashSet<(string, bool, bool)>();
        // Files beside the title first: Tentacle wrote them (or Bazarr, or a
        // person); the same track inside the file would be read again.
        foreach (var s in subs.Where(s => s.IsExternal).Concat(subs.Where(s => !s.IsExternal)))
        {
            var key = KeyOf(s);
            if (!wanted.Contains(key.Item1) || !seen.Add(key))
            {
                continue;
            }

            keep.Add(s);
        }

        // None of their languages. A streamed title (Tentacle VOD): no
        // subtitles at all, also while nobody chose (a deliberate change
        // from #1017 for streams): tracks in other languages or untagged
        // are never read by Tentacle (subtitles.choose), so picking one sat
        // on "fetching" while Jellyfin read the whole provider stream; the
        // web player says "No English subtitles for this title" instead.
        // A file on disk or a channel:
        // the tracks it has, as Jellyfin listed them, rather than an empty
        // menu (#1017: a film with only Lithuanian or untagged subtitles).
        if (keep.Count == 0 && !vod)
        {
            return 0;
        }

        // A streamed title with none of theirs still keeps files beside it
        // (Bazarr's or a person's, in another language): they play without
        // reading the stream. Only the tracks inside the stream go.
        if (keep.Count == 0)
        {
            foreach (var s in subs.Where(s => s.IsExternal))
            {
                keep.Add(s);
            }
        }

        var removed = subs.Where(s => !keep.Contains(s)).ToList();
        foreach (var s in keep)
        {
            var (lang, hi, forced) = KeyOf(s);
            if (lang.Length == 0)
            {
                continue;
            }

            s.Title = Languages.Name(lang) + (hi ? " SDH" : string.Empty) + (forced ? " (forced)" : string.Empty);
            // Jellyfin's display name adds each word the title doesn't already
            // contain: these are words it contains, so only the title shows
            // (and the format, which Jellyfin always adds).
            s.LocalizedExternal = s.Title;
            s.LocalizedDefault = s.Title;
            s.LocalizedHearingImpaired = "SDH";
            s.LocalizedForced = "forced";
        }

        if (removed.Count == 0)
        {
            return 0;
        }

        var defaultIndex = source.DefaultSubtitleStreamIndex;
        var gone = removed.FirstOrDefault(s => s.Index == defaultIndex);
        if (gone is not null)
        {
            var standIn = keep.FirstOrDefault(s => KeyOf(s) == KeyOf(gone))
                          ?? keep.FirstOrDefault(s => KeyOf(s).Item1 == KeyOf(gone).Item1);
            source.DefaultSubtitleStreamIndex = standIn?.Index ?? -1;
        }

        // Their languages in their order; plain, then SDH, then forced.
        int Rank(MediaStream m)
        {
            var (l, h, f) = KeyOf(m);
            var at = wanted.IndexOf(l);
            return ((at < 0 ? wanted.Count : at) * 4) + (f ? 2 : h ? 1 : 0);
        }

        source.MediaStreams = streams.Where(s => s.Type != MediaStreamType.Subtitle)
            .Concat(keep.OrderBy(Rank).ThenBy(m => m.Index)).ToList();
        return removed.Count;
    }

    private static (string, bool, bool) KeyOf(MediaStream s)
    {
        var title = s.Title ?? string.Empty;
        var hi = s.IsHearingImpaired
                 || title.Contains("SDH", StringComparison.OrdinalIgnoreCase)
                 || title.Contains("Hearing", StringComparison.OrdinalIgnoreCase);
        var forced = s.IsForced || title.Contains("forced", StringComparison.OrdinalIgnoreCase);
        return (Languages.Normalize(s.Language), hi, forced);
    }
}

/// <summary>Language codes as files, Jellyfin and Tentacle write them, folded to ISO 639-2/B.</summary>
public static class Languages
{
    private static readonly Dictionary<string, string> TToB = new(StringComparer.Ordinal)
    {
        ["fra"] = "fre", ["deu"] = "ger", ["nld"] = "dut", ["ces"] = "cze", ["slk"] = "slo", ["ron"] = "rum",
        ["ell"] = "gre", ["fas"] = "per", ["zho"] = "chi", ["msa"] = "may", ["isl"] = "ice", ["eus"] = "baq",
        ["cym"] = "wel", ["sqi"] = "alb", ["hye"] = "arm", ["kat"] = "geo", ["mkd"] = "mac", ["mri"] = "mao",
        ["mya"] = "bur", ["bod"] = "tib",
    };

    private static readonly Dictionary<string, string> TwoLetter = new(StringComparer.Ordinal)
    {
        ["en"] = "eng", ["fr"] = "fre", ["es"] = "spa", ["de"] = "ger", ["it"] = "ita", ["pt"] = "por", ["nl"] = "dut",
        ["ru"] = "rus", ["uk"] = "ukr", ["pl"] = "pol", ["cs"] = "cze", ["sk"] = "slo", ["hu"] = "hun", ["ro"] = "rum",
        ["bg"] = "bul", ["el"] = "gre", ["tr"] = "tur", ["ar"] = "ara", ["he"] = "heb", ["fa"] = "per", ["hi"] = "hin",
        ["ur"] = "urd", ["bn"] = "ben", ["ta"] = "tam", ["te"] = "tel", ["zh"] = "chi", ["ja"] = "jpn", ["ko"] = "kor",
        ["vi"] = "vie", ["th"] = "tha", ["id"] = "ind", ["ms"] = "may", ["sv"] = "swe", ["no"] = "nor", ["nb"] = "nor",
        ["nn"] = "nor", ["da"] = "dan", ["fi"] = "fin", ["is"] = "ice", ["hr"] = "hrv", ["sr"] = "srp", ["sl"] = "slv",
        ["et"] = "est", ["lv"] = "lav", ["lt"] = "lit", ["ca"] = "cat", ["eu"] = "baq", ["gl"] = "glg", ["cy"] = "wel",
        ["ga"] = "gle", ["af"] = "afr", ["sw"] = "swa", ["tl"] = "fil",
    };

    private static readonly Dictionary<string, string> Names = new(StringComparer.Ordinal)
    {
        ["eng"] = "English", ["fre"] = "French", ["spa"] = "Spanish", ["ger"] = "German", ["ita"] = "Italian",
        ["por"] = "Portuguese", ["dut"] = "Dutch", ["rus"] = "Russian", ["ukr"] = "Ukrainian", ["pol"] = "Polish",
        ["cze"] = "Czech", ["slo"] = "Slovak", ["hun"] = "Hungarian", ["rum"] = "Romanian", ["bul"] = "Bulgarian",
        ["gre"] = "Greek", ["tur"] = "Turkish", ["ara"] = "Arabic", ["heb"] = "Hebrew", ["per"] = "Persian",
        ["hin"] = "Hindi", ["urd"] = "Urdu", ["ben"] = "Bengali", ["tam"] = "Tamil", ["tel"] = "Telugu",
        ["chi"] = "Chinese", ["jpn"] = "Japanese", ["kor"] = "Korean", ["vie"] = "Vietnamese", ["tha"] = "Thai",
        ["ind"] = "Indonesian", ["may"] = "Malay", ["fil"] = "Filipino", ["swe"] = "Swedish", ["nor"] = "Norwegian",
        ["dan"] = "Danish", ["fin"] = "Finnish", ["ice"] = "Icelandic", ["hrv"] = "Croatian", ["srp"] = "Serbian",
        ["slv"] = "Slovenian", ["est"] = "Estonian", ["lav"] = "Latvian", ["lit"] = "Lithuanian", ["cat"] = "Catalan",
        ["baq"] = "Basque", ["glg"] = "Galician", ["wel"] = "Welsh", ["gle"] = "Irish", ["afr"] = "Afrikaans",
        ["swa"] = "Swahili",
    };

    /// <summary>"en", "eng", "fra", "pt-BR" → one ISO 639-2/B code; "" when unknown.</summary>
    public static string Normalize(string? code)
    {
        var c = (code ?? string.Empty).Trim().ToLowerInvariant().Replace('_', '-').Split('-')[0];
        if (c.Length == 2)
        {
            return TwoLetter.TryGetValue(c, out var three) ? three : string.Empty;
        }

        if (c.Length == 3 && c is not ("und" or "mis" or "mul" or "zxx"))
        {
            return TToB.TryGetValue(c, out var b) ? b : c;
        }

        return string.Empty;
    }

    /// <summary>The language's English name ("English", "French").</summary>
    public static string Name(string code)
        => Names.TryGetValue(code, out var n) ? n : code;
}
