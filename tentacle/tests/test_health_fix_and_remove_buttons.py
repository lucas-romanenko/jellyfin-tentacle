"""Health: Fix and Remove say what happened, not a script error.

Run from the tentacle/ directory:  python -m unittest discover -s tests

After a Fix or Remove that had worked, the three buttons called
loadHealthDeletions(), a function the dashboard redesign (#704) took out. The
green "Removed: ..." was followed by a red "loadHealthDeletions is not
defined", as if the removal had failed. Runs the real functions under node.
"""
import json
import unittest

from dashboard_js import HAVE_NODE, functions, node

BUTTONS = {
    "healthRemoveDownload('radarr', 7, true, btn)": "/api/health/downloads/remove",
    "healthFixDownload('sonarr', 7, btn)": "/api/health/downloads/fix",
    "healthRemoveStream(7, btn)": "/api/health/streams/remove",
}
SCRIPT = """
const out = [], btn = { disabled: false };
const confirm = () => true, toast = (m, kind) => out.push([kind || 'success', m]);
const loadHealthDownloads = () => {}, loadHealthStreams = () => {};
const loadHealthLog = () => out.push(['log']);
const api = async path => { out.push(['api', path]); if (FAIL) throw new Error('Radarr said no'); return { title: 'Heat', searching: true }; };
%s
(async () => { await %s; console.log(JSON.stringify({ out, disabled: btn.disabled })); })();
"""


@unittest.skipUnless(HAVE_NODE, "node not installed")
class HealthButtons(unittest.TestCase):
    def press(self, call, fail=False):
        src = functions("pages.js", ["healthRemoveDownload", "healthFixDownload", "healthRemoveStream"])
        return node(f"const FAIL = {json.dumps(fail)};" + SCRIPT % (src, call))

    def test_a_press_that_worked_shows_no_error_and_reloads_the_log(self):
        for call, path in BUTTONS.items():
            with self.subTest(call):
                got = self.press(call)
                self.assertEqual(["api", path], got["out"][0])
                self.assertEqual([], [m for m in got["out"] if m[0] == "error"])
                self.assertIn(["log"], got["out"])

    def test_a_press_that_failed_says_so_and_can_be_tried_again(self):
        for call in BUTTONS:
            with self.subTest(call):
                got = self.press(call, fail=True)
                self.assertIn(["error", "Radarr said no"], got["out"])
                self.assertFalse(got["disabled"])


if __name__ == "__main__":
    unittest.main()
