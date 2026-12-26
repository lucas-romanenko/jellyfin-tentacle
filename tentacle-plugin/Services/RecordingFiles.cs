using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.LiveTv;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>Which items are Jellyfin's own Live TV recordings: a .ts file in
/// one of its recording folders. The after-recording check (#869) only
/// touches these, and only these have ad breaks (#875).</summary>
public static class RecordingFiles
{
    public static bool IsRecording(BaseItem? item, IRecordingsManager recordings)
    {
        if (item is not Video || string.IsNullOrEmpty(item.Path)
            || !item.Path.EndsWith(".ts", StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        var path = Path.GetFullPath(item.Path);
        return recordings.GetRecordingFolders()
            .SelectMany(f => f.Locations ?? Array.Empty<string>())
            .Where(l => !string.IsNullOrEmpty(l))
            .Select(l => Path.TrimEndingDirectorySeparator(Path.GetFullPath(l)) + Path.DirectorySeparatorChar)
            .Any(r => path.StartsWith(r, StringComparison.Ordinal));
    }
}
