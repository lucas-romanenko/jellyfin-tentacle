"""The plugin's segment provider asks Tentacle about episodes only (#1016).

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_segment_provider_episodes_only.py

Tentacle finds intros and credits in episodes only (services/segments.on_play),
but the provider took films too: Jellyfin's "Extract media segments" task
(every 12 h) then called /api/segments for every film, and with Tentacle down
the provider logged one line per item.

There is no C# test host in the repo; this reads the plugin source.

- Supports() and the republisher take episodes, not films.
- The provider also takes Live TV recordings and reads their ad breaks
  as Commercial segments (#875).
- A failed read is logged once per outage, not once per item.
- The constructor takes nothing Jellyfin builds its segment providers for:
  IRecordingsManager there was a circular dependency, and Jellyfin 10.11 with
  plugin 2.302.0 didn't start.
"""
import re
import unittest
from pathlib import Path

from services import segments

PLUGIN = Path("../tentacle-plugin/Services")


class SegmentProviderTakesEpisodesOnly(unittest.TestCase):
    def test_tentacle_makes_segments_for_episodes_only(self):
        self.assertEqual(0, segments.on_play(None, {"Type": "Movie", "Id": "m"}, []),
                         "Tentacle now reads films: the provider must take them again")

    def test_the_provider_and_republisher_take_episodes_not_films(self):
        for name in ("SegmentProvider.cs", "SegmentRepublisher.cs"):
            src = (PLUGIN / name).read_text(encoding="utf-8")
            self.assertRegex(src, r"item is Episode\b", name)
            self.assertNotRegex(src, r"\bMovie\b", f"{name} still takes films")

    def test_the_provider_takes_recordings_and_reads_commercial(self):
        src = (PLUGIN / "SegmentProvider.cs").read_text(encoding="utf-8")
        self.assertIn("RecordingFiles.IsRecording(item", src,
                      "recordings' ad breaks never reach Jellyfin")
        self.assertRegex(src, r'"Commercial"\s*=>\s*MediaSegmentType\.Commercial',
                         "the provider drops Tentacle's Commercial rows")

    def test_the_constructor_leaves_jellyfin_able_to_start(self):
        src = (PLUGIN / "SegmentProvider.cs").read_text(encoding="utf-8")
        ctor = re.search(r"public SegmentProvider\(([^)]*)\)", src)
        self.assertTrue(ctor, "no constructor found")
        taken = {arg.split()[0] for arg in ctor.group(1).split(",")}
        self.assertEqual({"ILogger<SegmentProvider>", "IServiceProvider"}, taken,
                         "a Jellyfin manager here can close a circle: IProviderManager -> "
                         "IMediaSegmentManager -> this provider -> ... -> IProviderManager. "
                         "Ask IServiceProvider for it on first use")

    def test_a_failed_read_is_logged_once_per_outage(self):
        src = (PLUGIN / "SegmentProvider.cs").read_text(encoding="utf-8")
        catch = re.search(r"catch \(Exception ex\)[^{]*\{(.*?)\n        \}", src, re.S)
        self.assertTrue(catch, "no catch around the read")
        self.assertIn("Interlocked.Increment(ref _misses) == 1", catch.group(1),
                      "every failed read logs a line: thousands per run while Tentacle is down")


if __name__ == "__main__":
    unittest.main()
