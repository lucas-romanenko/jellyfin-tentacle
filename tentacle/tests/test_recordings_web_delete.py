"""Jellyfin Web's Tentacle Recordings page offers Delete recording….

Jellyfin (10.11) leaves CanDelete out of LiveTv/Recordings even when Fields
asks for it, so the menu never had Delete, for anyone. The page asks Jellyfin
for the one recording when its menu opens.

Runs the real functions under node with stubs (skipped without node).

Run from the tentacle/ directory:  python tests/hermetic.py test_recordings_web_delete
"""
import unittest

from inject_js import ESC_DOM, HAVE_NODE, INJECT, node

SRC = (INJECT / "tentacle-recordings.js").read_text(encoding="utf-8")


def _function(name):
    start = SRC.index("  function " + name + "(")
    return SRC[start:SRC.index("\n  }\n", start) + 4]


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class TheMenuOffersDelete(unittest.TestCase):
    def menu(self, item, answer):
        start = SRC.index("window.TentacleMenu.onGesture(")
        gesture = SRC[start:SRC.index("\n      });\n", start) + 10]
        names = [n for n in ("api", "apiGet", "recording", "position", "canDelete", "recordingMenu") if f"  function {n}(" in SRC]
        return node(ESC_DOM + """
          var asked = [], R = { items: { a: %s } }, el = {}, location = { hash: '' }, seen = null;
          function recordingChoices() { return []; }
          function done() { console.log(JSON.stringify({ menu: seen, asked: asked })); }
          var window = { ApiClient: { getCurrentUserId: function () { return 'u1'; }, getUrl: function (p) { return p; },
              getJSON: function (p) { asked.push(p); return %s; } },
            TentacleMenu: { onGesture: function (e, s, f) { this.fire = f; }, open: function (m) {
              seen = m.items.filter(Boolean).map(function (i) { return i.label; }); } } };
        """ % (item, answer) + "".join(_function(n) for n in names) + gesture + """
          window.TentacleMenu.fire({ getAttribute: function () { return 'a'; } }, 1, 2);
          setTimeout(done, 1700);
        """)

    ITEM = "{ Id: 'a', Name: 'Alpha', Status: 'Completed', UserData: {} }"

    def test_delete_is_there_when_jellyfin_allows_it(self):
        r = self.menu(self.ITEM, "Promise.resolve({ Id: 'a', CanDelete: true })")
        self.assertIn("Delete recording…", r["menu"])
        self.assertEqual(["Items/a"], r["asked"])

    def test_not_there_when_jellyfin_doesnt_allow_it_or_doesnt_answer(self):
        for answer in ("Promise.resolve({ Id: 'a', CanDelete: false })", "Promise.reject(new Error('500'))",
                       "new Promise(function () {})"):
            r = self.menu(self.ITEM, answer)
            self.assertEqual(["Play", "Mark watched", "Details"], r["menu"], answer)

    def test_a_recording_in_progress_is_never_asked_about(self):
        r = self.menu("{ Id: 'a', Name: 'Alpha', Status: 'InProgress', UserData: {} }", "Promise.resolve({ CanDelete: true })")
        self.assertEqual([], r["asked"])
        self.assertNotIn("Delete recording…", r["menu"])


if __name__ == "__main__":
    unittest.main()
