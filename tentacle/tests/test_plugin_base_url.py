"""The plugin's files load when Jellyfin has a Base URL (Networking, e.g. /jellyfin).

Jellyfin serves its page at <base url>/web/, and answers an address without the
base with a redirect to that page: a tag written as /Tentacle/... got the HTML
page instead of the script, and nothing of the plugin appeared.
"""
import re
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "tentacle-plugin"


class PluginBaseUrl(unittest.TestCase):
    def test_injected_tags_are_relative_to_the_page(self):
        src = (PLUGIN / "Patching" / "IndexHtmlPatch.cs").read_text()
        tags = re.findall(r'\$"<(?:link|script)[^;]*?(?:href|src)=\\"([^?]+)\?v=', src)
        self.assertGreater(len(tags), 20)
        self.assertEqual([t for t in tags if not t.startswith("../Tentacle/")], [])

    def test_tags_of_an_older_version_are_still_removed(self):
        src = (PLUGIN / "Patching" / "IndexHtmlPatch.cs").read_text()
        body = src.split("InjectedTag = new(")[1].split("RegularExpressions.RegexOptions")[0]
        pattern = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', body)).replace('\\"', '"').replace("\\\\", "\\")
        for base in ("/Tentacle/", "../Tentacle/"):
            for tag in (f'<link rel="stylesheet" href="{base}home.css?v=1" />',
                        f'<script src="{base}home.js?v=1" defer></script>'):
                self.assertRegex(tag, pattern)

    def test_no_script_or_style_asks_the_server_root(self):
        bad = []
        for f in sorted((PLUGIN / "Inject").glob("tentacle-*.*s")):
            for n, line in enumerate(f.read_text().splitlines(), 1):
                if re.search(r"""(?:src|href)=\\?["']/Tentacle|url\(["']?/Tentacle""", line):
                    bad.append(f"{f.name}:{n}")
        self.assertEqual(bad, [])

    def test_rewritten_image_addresses_keep_the_base(self):
        src = (PLUGIN / "Api" / "DiscoverController.cs").read_text()
        self.assertNotIn('{Request.Host}"', src)
        self.assertIn('{Request.Host}{Request.PathBase}"', src)
