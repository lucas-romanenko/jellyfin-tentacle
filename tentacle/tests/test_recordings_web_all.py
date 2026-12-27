"""Jellyfin Web's Recordings page lists every recording.

It asked Jellyfin for 300 and stopped there. With more, the oldest ones were on
no row and nothing said so; the TV app reads them all.

Runs the real functions under node (skipped without node).

Run from the tentacle/ directory:  python tests/hermetic.py test_recordings_web_all
"""
import unittest

from inject_js import HAVE_NODE, INJECT, node

SRC = (INJECT / "tentacle-recordings.js").read_text(encoding="utf-8")


def _function(name):
    start = SRC.index("  function " + name + "(")
    return SRC[start:SRC.index("\n  }\n", start) + 4]


PAGE = r"""
var PAGE = 300, body = { innerHTML: '', scrollTop: 0, querySelector: function () { return null; } };
var R = { active: true, tab: 3, seq: 0, items: {}, container: { querySelector: function () { return body; } } };
function api() { return { getCurrentUserId: function () { return 'u'; } }; }
function focusIn() { return null; }
function renderRecordings(r) { return 'rows ' + r.Items.length; }
var lib = [], asked = [], hook = function () {}, cap = 1e9, noTotal = false;
for (var n = 0; n < %d; n++) lib.push({ Id: 'r' + n });
function apiGet(path, q) {
  if (path !== 'LiveTv/Recordings') throw new Error(path);
  asked.push([q.StartIndex || 0, q.Limit]);
  if (asked.length > 50) { console.log('"asks for ever"'); process.exit(0); }
  hook(asked.length);
  if (lib === null) return Promise.reject(new Error('503'));
  var from = q.StartIndex || 0, out = { Items: lib.slice(from, from + Math.min(q.Limit, cap)), TotalRecordCount: lib.length };
  if (noTotal) delete out.TotalRecordCount;
  return Promise.resolve(out);
}
"""


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class EveryRecording(unittest.TestCase):
    def read(self, count, script=""):
        return node(PAGE % count + _function("load") + (_function("allRecordings") if "function allRecordings(" in SRC else "") +
                    script + "\nload(); setTimeout(function () { console.log(JSON.stringify("
                    "[body.innerHTML, Object.keys(R.items).length, asked])); process.exit(0); }, 50);")

    def test_the_oldest_ones_are_there_too(self):
        html, known, asked = self.read(730)
        self.assertEqual("rows 730", html)
        self.assertEqual(730, known)                              # a click on any card finds its recording
        self.assertEqual([[0, 300], [300, 300], [600, 300]], asked)

    def test_up_to_300_is_still_one_request(self):
        for n in (0, 81, 300):
            html, _, asked = self.read(n)
            self.assertEqual((f"rows {n}", [[0, 300]]), (html, asked))

    def test_one_that_begins_between_two_pages_shifts_the_rest_and_none_is_doubled(self):
        html, known, _ = self.read(400, "hook = function (n) { if (n === 2) lib.unshift({ Id: 'new' }); };")
        self.assertEqual(("rows 400", 400), (html, known))        # the new one comes with the next read

    def test_a_server_that_sends_fewer_than_asked(self):
        html, _, asked = self.read(250, "cap = 100;")
        self.assertEqual("rows 250", html)
        self.assertEqual([0, 100, 200], [a[0] for a in asked])

    def test_no_total_and_a_server_that_ignores_the_start_both_end(self):
        self.assertEqual("rows 600", self.read(600, "noTotal = true;")[0])
        html, _, asked = self.read(700, "var one = lib.slice(0, 300); hook = function () {}; apiGet = function (p, q) {"
                                        " asked.push([q.StartIndex, q.Limit]); return Promise.resolve({ Items: one, TotalRecordCount: 700 }); };")
        self.assertEqual(("rows 300", 2), (html, len(asked)))

    def test_a_later_page_that_fails_leaves_the_newest_on_the_page(self):
        self.assertEqual("rows 300", self.read(400, "hook = function (n) { if (n === 2) lib = null; };")[0])
        self.assertIn("couldn\u2019t be read", self.read(400, "lib = null;")[0])


if __name__ == "__main__":
    unittest.main()
