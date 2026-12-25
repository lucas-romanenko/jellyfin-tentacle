"""The plugin loads and runs on Jellyfin 12 as well as 10.11 (#1013).

On Jellyfin 12.4 (.NET 10) the plugin built against Jellyfin 10.11 was
disabled at start: IMediaSegmentProvider gained CleanupExtractedData (a type
without it fails to load), Harmony 2.4.0 refused the new runtime
(PlatformNotSupportedException thrown out of RegisterServices disables the whole
plugin), and two Jellyfin methods the plugin calls changed signature
(MissingMethodException when that code runs). The end-to-end check against real
Jellyfin builds is scripts/jellyfin-compat (needs the network, not in make check);
these keep the source from sliding back.
"""
import re
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "tentacle-plugin"


def sources():
    for f in sorted(PLUGIN.rglob("*.cs")):
        if "/obj/" in str(f) or "/bin/" in str(f):
            continue
        yield f, f.read_text()


class PluginOnJellyfin12(unittest.TestCase):
    def test_segment_provider_has_jellyfin_12s_cleanup(self):
        src = (PLUGIN / "Services" / "SegmentProvider.cs").read_text()
        # public virtual: the runtime maps it onto the interface member 10.11 doesn't have
        self.assertRegex(src, r"public virtual Task CleanupExtractedData\(Guid \w+, CancellationToken \w+\)")
        self.assertNotRegex(src, r"sealed class SegmentProvider")

    def test_harmony_knows_net10(self):
        csproj = (PLUGIN / "Jellyfin.Plugin.Tentacle.csproj").read_text()
        v = re.search(r'Include="Lib.Harmony" Version="(\d+)\.(\d+)\.(\d+)"', csproj)
        self.assertIsNotNone(v)
        self.assertGreaterEqual(tuple(map(int, v.groups())), (2, 4, 3))

    def test_a_failed_index_patch_does_not_disable_the_plugin(self):
        src = (PLUGIN / "Patching" / "HarmonyInit.cs").read_text()
        call = src.index("IndexHtmlPatch.SetupPatches(logger);")
        self.assertIn("try", src[max(0, call - 200):call])
        self.assertIn("catch (Exception", src[call:call + 300])

    def test_changed_jellyfin_methods_only_through_the_compat_layer(self):
        bad = []
        for f, src in sources():
            if f.name == "JellyfinCompat.cs":
                continue
            for n, line in enumerate(src.splitlines(), 1):
                if re.search(r"(?<!JellyfinCompat)\.GetBaseItemDtos\(|(?<!JellyfinCompat)\.AddItemToPlaylistAsync\(|[Uu]ser(?:s|Manager)\.Users\b", line):
                    bad.append(f"{f.relative_to(PLUGIN)}:{n}: {line.strip()}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
