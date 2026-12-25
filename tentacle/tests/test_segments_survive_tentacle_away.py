"""Skip intro / Skip credits stay when Jellyfin's scan runs while Tentacle is away.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Source-level: the repository has no C# test project.

Jellyfin's "Media Segment Scan" (every 12 h) asks the plugin for each episode's
times and compares them with the ones it has: fewer or none means the old ones
are deleted. The provider answered "none" when Tentacle couldn't be reached, so
one scan during a Tentacle restart or update took the buttons from every
episode it asked for, until a later scan.
"""
import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "tentacle-plugin" / "Services" / "SegmentProvider.cs"


class SegmentsSurvive(unittest.TestCase):
    def setUp(self):
        src = re.sub(r"//[^\n]*", "", SRC.read_text(encoding="utf-8"))
        body = src[src.index("> GetMediaSegments("):src.index("> Parse(")]
        self.caught = body[body.index("catch (Exception ex)"):]

    def test_a_failed_read_leaves_what_jellyfin_has(self):
        self.assertIn("return request.ExistingSegments;", self.caught)
        self.assertNotIn("Array.Empty", self.caught)

    def test_a_timeout_is_a_failed_read_not_jellyfin_stopping(self):
        self.assertRegex(self.caught, r"when \(!cancellationToken\.IsCancellationRequested\)")


if __name__ == "__main__":
    unittest.main()
