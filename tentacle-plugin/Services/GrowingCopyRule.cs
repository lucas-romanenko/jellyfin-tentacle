namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// When Jellyfin Web may get the byte-range list of a recording in progress instead of
/// Jellyfin's own remux (#929): only when Jellyfin's answer would have played the file's
/// streams as they are. The list is the file itself, so anything Jellyfin was going to
/// change (a bitrate limit, another audio track than the first, a subtitle burned in, a
/// picture the browser can't decode) keeps Jellyfin's way. No Jellyfin types: the tests
/// compile this file on its own.
/// </summary>
public static class GrowingCopyRule
{
    // Jellyfin's reasons that only say it can't hand the file over directly (an infinite .ts),
    // not that it will change a stream (TranscodeReason, 10.11)
    private static readonly HashSet<string> Harmless = new(StringComparer.OrdinalIgnoreCase)
    {
        "ContainerNotSupported", "DirectPlayError", "UnknownVideoStreamInfo", "UnknownAudioStreamInfo",
    };

    /// <summary>
    /// Whether the list may stand in for Jellyfin's <paramref name="transcodingUrl"/>:
    /// no reason in it but the harmless ones, no burned-in subtitle, the first audio track
    /// (<paramref name="firstAudioIndex"/>, when known), and the file's rate
    /// (<paramref name="fileBitrate"/>, bit/s, 0 = unknown) under the player's
    /// <paramref name="maxBitrate"/> (0 = none).
    /// </summary>
    public static bool MayUseList(string transcodingUrl, int? firstAudioIndex, long fileBitrate, long maxBitrate)
    {
        var q = Query(transcodingUrl);
        if (q.TryGetValue("SubtitleMethod", out var sub) && sub.Equals("Encode", StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        if (q.TryGetValue("TranscodeReasons", out var reasons)
            && reasons.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).Any(r => !Harmless.Contains(r)))
        {
            return false;
        }

        if (firstAudioIndex.HasValue && q.TryGetValue("AudioStreamIndex", out var audio)
            && int.TryParse(audio, out var asked) && asked != firstAudioIndex.Value)
        {
            return false;
        }

        return maxBitrate <= 0 || fileBitrate <= 0 || fileBitrate <= maxBitrate;
    }

    private static Dictionary<string, string> Query(string url)
    {
        var d = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        var at = url.IndexOf('?', StringComparison.Ordinal);
        if (at < 0)
        {
            return d;
        }

        foreach (var pair in url[(at + 1)..].Split('&', StringSplitOptions.RemoveEmptyEntries))
        {
            var eq = pair.IndexOf('=', StringComparison.Ordinal);
            var k = Uri.UnescapeDataString(eq < 0 ? pair : pair[..eq]);
            var v = eq < 0 ? string.Empty : Uri.UnescapeDataString(pair[(eq + 1)..].Replace('+', ' '));
            d[k] = v;
        }

        return d;
    }
}
