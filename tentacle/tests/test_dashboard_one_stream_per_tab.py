"""A dashboard tab holds one connection to Tentacle open, not two.

Run from the tentacle/ directory:  python -m unittest discover -s tests

A browser allows six connections to one address over http, for all its tabs
together, and an event stream keeps its connection for as long as it is open.
Every admin tab also opened the server log's stream, on every page, for a log
panel the dashboard no longer has: with three admin tabs open, the next page of
Tentacle never loaded. The live updates (live.js) are the one stream a tab has;
they close when the tab has been in the background for a minute.
"""
import re
import unittest
from pathlib import Path

JS = Path(__file__).resolve().parents[1] / "static" / "js"


class OneStreamPerTab(unittest.TestCase):
    def test_only_the_live_updates_open_a_stream(self):
        streams = {f.name: re.findall(r"new EventSource\(\s*['\"`]([^'\"`]+)", f.read_text(encoding="utf-8"))
                   for f in sorted(JS.glob("*.js"))}
        self.assertEqual({"live.js": ["/api/updates"]}, {n: urls for n, urls in streams.items() if urls})

    def test_the_live_updates_close_in_the_background(self):
        src = (JS / "live.js").read_text(encoding="utf-8")
        self.assertRegex(src, r"if \(document\.hidden\) \{[^}]*setTimeout\(liveStop, LIVE_HIDDEN_CLOSE_MS\)")


if __name__ == "__main__":
    unittest.main()
