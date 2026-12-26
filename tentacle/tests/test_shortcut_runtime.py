"""A provider film or episode (.strm) shows its length before its first play (#1031).

Tentacle writes the TMDB length into each film's .nfo (`<runtime>`), and
Jellyfin's TMDB episode provider has the episode's. Jellyfin 10.11 reads both
but drops them in MetadataService.MergeBaseItemData, which keeps a length
from metadata only for items that are neither audio nor video: a video's
length comes only from ffprobe, and a .strm is probed only on its first play.
On a live install 3,827 of 3,842 provider films and 3,963 of 3,972 provider
episodes had no length (Dec 2026).

The plugin's `ShortcutRuntimePatch` puts a Harmony postfix on the film and
episode metadata services' MergeData that keeps the incoming length for a
.strm video that has none (a locked runtime stays as it is; a later probe
still replaces it), and fills films already in the library from their .nfo
once after Jellyfin starts. There is no C# test host in this repo, so this
reads the source the way test_vod_probe_once.py does.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import re
import unittest
from pathlib import Path

PATCH = Path("../tentacle-plugin/Services/ShortcutRuntimePatch.cs")
REGISTRATOR = Path("../tentacle-plugin/PluginServiceRegistrator.cs")


def method(src: str, signature: str) -> str:
    start = src.index(signature)
    rest = src[start:]
    end = re.search(r"\n    (?:private|public|protected|internal|/// )", rest[1:])
    return rest[: end.start() + 1] if end else rest


class TestShortcutRuntimePatch(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PATCH.exists(), "no patch: a .strm's .nfo/TMDB length is dropped until its first play")
        self.src = PATCH.read_text(encoding="utf-8")

    def test_it_is_registered_and_patches_the_film_and_episode_merges(self):
        self.assertIn("AddSingleton<IHostedService, ShortcutRuntimePatch>()", REGISTRATOR.read_text(encoding="utf-8"))
        self.assertIn('"MediaBrowser.Providers.Movies.MovieMetadataService"', self.src)
        self.assertIn('"MediaBrowser.Providers.TV.EpisodeMetadataService"', self.src)
        self.assertIn('"MergeData"', self.src)
        self.assertIn("postfix:", self.src)
        self.assertIn("UnpatchAll(HarmonyInstance.Id)", self.src, "an in-process restart must not patch twice")

    def test_only_a_strm_video_without_a_length_takes_the_incoming_one(self):
        keep = method(self.src, "public static long? RuntimeToKeep(")
        self.assertIn("Video", keep)
        self.assertIn("IsShortcutPath(", keep, "Jellyfin's working copy has the .strm path but not IsShortcut")
        self.assertIn("RunTimeTicks.HasValue", keep, "a length already there (the probe's) is never replaced")
        self.assertIn("MetadataField.Runtime", keep, "a locked runtime stays as the user set it")
        shortcut = method(self.src, "public static bool IsShortcutPath(")
        self.assertIn('".strm"', shortcut)
        self.assertIn("OrdinalIgnoreCase", shortcut)

    def test_an_unmeasured_length_follows_the_film_a_measured_one_stays(self):
        """"Fix it" keeps the item and gives it another film's .nfo: the old film's length stayed until a play."""
        keep = re.sub(r"\s+", " ", method(self.src, "public static long? RuntimeToKeep("))
        self.assertIn("video.RunTimeTicks.HasValue && !(intoItem && !IsMeasured(video))", keep)
        measured = method(self.src, "private static bool IsMeasured(")
        for part in ("video.Width > 0", "MediaStreamType.Audio", "MediaStreamType.Video"):
            self.assertIn(part, measured, "a file with sound only is measured too")
        for name in ("MovieMerged", "EpisodeMerged"):
            self.assertIn("lockedFields, mergeMetadataSettings)", method(self.src, f"private static void {name}("),
                          "only the merge into the item itself: between providers the first length wins")
        self.assertIn('names[4] == "mergeMetadataSettings"', method(self.src, "private static void PatchMerge("))

    def test_the_postfixes_fill_only_through_runtime_to_keep(self):
        for name in ("MovieMerged", "EpisodeMerged"):
            post = method(self.src, f"private static void {name}(")
            self.assertIn("MetadataResult<", post)
            self.assertIn("lockedFields", post)
            self.assertIn("Fill(", post)
        fill = method(self.src, "private static void Fill(")
        self.assertIn("RuntimeToKeep(", fill)
        self.assertEqual(1, self.src.count("target.RunTimeTicks = "), "only Fill sets a merged item's length")

    def test_films_already_in_the_library_are_filled_from_their_nfo_without_a_request(self):
        parse = method(self.src, "public static long? NfoRuntimeTicks(")
        self.assertIn("RuntimeElement.Match(nfo)", parse)
        self.assertIn("<runtime>", self.src)
        self.assertIn("TimeSpan.FromMinutes", parse, "Jellyfin reads <runtime> as minutes")
        backfill = method(self.src, "private async Task BackfillAsync(")
        self.assertIn("BaseItemKind.Movie", backfill)
        self.assertIn("RuntimeToKeep(", backfill)
        self.assertIn('".nfo"', self.src)
        self.assertIn("SaveLengthAsync(", backfill)
        self.assertEqual(1, self.src.count("UpdateToRepositoryAsync("))
        self.assertIn("UpdateToRepositoryAsync(ItemUpdateType.None", self.src,
                      "from ImageUpdate up Jellyfin hashes every image of every film again, from MetadataDownload "
                      "up its Nfo saver writes a movie.nfo beside them")
        for net in ("HttpClient", "IProviderManager", "RefreshMetadata", "QueueRefresh"):
            self.assertNotIn(net, self.src, "local .nfo reads only: no TMDB or provider requests")

    def test_one_refused_save_does_not_end_the_pass(self):
        """"database is locked" during a guide refresh left 11,941 of 20,818 films without a length."""
        self.assertIn("private async Task SaveLengthAsync(", self.src, "one refused save ends the whole pass")
        save = method(self.src, "private async Task SaveLengthAsync(")
        self.assertIn("catch (Exception ex) when (ex is not OperationCanceledException)", save,
                      "a stopping Jellyfin still ends the pass at once")
        self.assertIn("Task.Delay(SaveRetryDelay, cancellationToken)", save, "waits before it tries again")
        self.assertIn("attempt >= SaveAttempts", save, "a database that stays closed ends the pass")
        refused = save[save.index("catch (Exception ex)"):]
        self.assertIn("film.RunTimeTicks = null;", refused[:refused.index("Task.Delay")],
                      "not saved: the film in memory must not look filled")
        self.assertIn("if (film.RunTimeTicks.HasValue)", refused, "a length probed meanwhile is never replaced")

    def test_the_nfo_length_is_read_like_jellyfins_parser(self):
        parse = method(self.src, "public static long? NfoRuntimeTicks(")
        self.assertIn("Split(' ')", parse, "\"98 min\" reads as 98, as BaseNfoParser does")
        self.assertIn("> 0", parse, "a zero or missing length is not a length")


if __name__ == "__main__":
    unittest.main()
