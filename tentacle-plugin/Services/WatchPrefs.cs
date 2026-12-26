using System.Collections.Concurrent;
using System.Net.Http;
using System.Text.Json;
using Microsoft.AspNetCore.Http;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Each person's subtitle and skip choices, as Tentacle keeps them
/// (<c>GET /api/watch/prefs</c>, asked with the person's own token). Kept
/// <see cref="KeepFor"/>; forgotten at once when Tentacle says they changed
/// (<c>/Tentacle/Notify</c> topic "watch").
/// </summary>
public static class WatchPrefs
{
    /// <summary>How long one person's answer is kept.</summary>
    public static readonly TimeSpan KeepFor = TimeSpan.FromMinutes(10);

    /// <summary>
    /// After Tentacle didn't answer, it isn't asked again for this long: every
    /// details page and every play waits for this answer, so a hung Tentacle
    /// added the whole timeout to each of them.
    /// </summary>
    private static readonly TimeSpan RetryAfterFailure = TimeSpan.FromSeconds(15);

    private static readonly ConcurrentDictionary<Guid, (Prefs Value, DateTime Until)> Cache = new();
    private static long _retryAfterTicks;
    private static readonly HttpClient Client = new() { Timeout = TimeSpan.FromSeconds(4) };

    /// <summary>One person's choices.</summary>
    /// <param name="Languages">ISO 639-2/B codes the subtitle menu is cut to, first = their main language (their own, the household's, else English); empty only from an older Tentacle (the menu is left as it is).</param>
    /// <param name="SubtitleMode">off | always | foreign.</param>
    /// <param name="SkipIntro">button | auto | off.</param>
    /// <param name="SkipCredits">button | auto | off.</param>
    /// <param name="Chosen">Languages the person or the household chose; false while they are only the built-in English (a short list on a file on disk is then left as it is).</param>
    public sealed record Prefs(IReadOnlyList<string> Languages, string SubtitleMode, string SkipIntro, string SkipCredits, bool Chosen = true)
    {
        /// <summary>Gets the name of the film version in their language ("French", #957); empty for the household's own.</summary>
        public string AudioVersion { get; init; } = string.Empty;
    }

    /// <summary>Forget these people's answers (they changed something).</summary>
    public static void Forget(IEnumerable<Guid> userIds)
    {
        foreach (var id in userIds)
        {
            Cache.TryRemove(id, out _);
        }
    }

    /// <summary>For the tests: a person's answer as if Tentacle had given it.</summary>
    public static void Remember(Guid userId, Prefs prefs) => Cache[userId] = (prefs, DateTime.UtcNow + KeepFor);

    /// <summary>
    /// The person's choices; while Tentacle doesn't answer, what it last said;
    /// null when it never said (not set up, not answering): then nothing is
    /// changed for them.
    /// </summary>
    public static async Task<Prefs?> ForAsync(Guid userId, HttpRequest request)
    {
        if (userId == Guid.Empty)
        {
            return null;
        }

        if (Cache.TryGetValue(userId, out var hit) && DateTime.UtcNow < hit.Until)
        {
            return hit.Value;
        }

        var baseUrl = Plugin.Instance?.Configuration?.TentacleUrl?.TrimEnd('/');
        if (string.IsNullOrEmpty(baseUrl))
        {
            return null;
        }

        if (DateTime.UtcNow.Ticks < Interlocked.Read(ref _retryAfterTicks))
        {
            return hit.Value;
        }

        try
        {
            var body = await PluginKeysClient.GetSecuredStringAsync(Client, $"{baseUrl}/api/watch/prefs", request).ConfigureAwait(false);
            var prefs = Parse(body);
            if (prefs is not null)
            {
                Cache[userId] = (prefs, DateTime.UtcNow + KeepFor);
            }

            return prefs;
        }
        catch (HttpRequestException ex) when (ex.StatusCode is not null && (int)ex.StatusCode < 500)
        {
            // It answered, and refused THIS caller's token: says nothing about the others.
            return null;
        }
        catch (Exception)
        {
            Interlocked.Exchange(ref _retryAfterTicks, (DateTime.UtcNow + RetryAfterFailure).Ticks);
            return hit.Value;
        }
    }

    /// <summary>Tentacle's answer as <see cref="Prefs"/>; null when it isn't one.</summary>
    public static Prefs? Parse(string json)
    {
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        if (!root.TryGetProperty("subtitle_languages", out var langs) || langs.ValueKind != JsonValueKind.Array)
        {
            return null;
        }

        // What the menu is cut to. This server says whether the languages
        // were chosen (menu_chosen) and cuts to subtitle_languages either way;
        // an older server sends no menu_chosen and menu_languages ([] while
        // nobody chose = the menu left as Jellyfin lists it), or neither.
        var hasChosen = root.TryGetProperty("menu_chosen", out var chosen);
        if (!hasChosen && root.TryGetProperty("menu_languages", out var menu) && menu.ValueKind == JsonValueKind.Array)
        {
            langs = menu;
        }

        string Text(string name, string fallback)
            => root.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? fallback : fallback;

        return new Prefs(
            langs.EnumerateArray().Where(e => e.ValueKind == JsonValueKind.String).Select(e => e.GetString()!).ToList(),
            Text("subtitle_mode", "off"),
            Text("skip_intro", "button"),
            Text("skip_credits", "button"),
            !hasChosen || chosen.ValueKind != JsonValueKind.False)
        {
            AudioVersion = Text("audio_version", string.Empty),
        };
    }
}
