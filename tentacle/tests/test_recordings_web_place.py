"""Jellyfin Web's Recordings page keeps its place.

Opening a show swapped the page's rows for that show's recordings without a
step in the browser's history: Back (a phone's own Back too) left the page for
the guide. A recording played from the page, then Back, started the page over:
the show closed, the list at its top.

The show is in the address now (…?tab=3&show=Evening%20Show), and each view's
scroll place is kept while people go to a show, the player or a details page.

Runs the real functions under node with a stub page (skipped without node).

Run from the tentacle/ directory:  python tests/hermetic.py test_recordings_web_place
"""
import json
import unittest

from inject_js import ESC_DOM, HAVE_NODE, INJECT, node

SRC = (INJECT / "tentacle-recordings.js").read_text(encoding="utf-8")


def _function(name):
    start = SRC.index("  function " + name + "(")
    return SRC[start:SRC.index("\n  }\n", start) + 4]


FUNCTIONS = ("routeTab", "routeShow", "onRoute", "keepScroll", "activate", "deactivate", "load", "allRecordings",
             "focusIn", "sameCards", "refocus")
# Everything the click on a card does, up to the item itself.
CLICK = SRC[SRC.index("    el.addEventListener('click', function (e) {"):SRC.index("      var a = e.target.closest('[data-item]');")]

PAGE = ESC_DOM + r"""
var location = { hash: '#/livetv' }, window = { ApiClient: { getCurrentUserId: function () { return 'u'; } } };
var body = { innerHTML: '', scrollTop: 0, contains: function () { return false; },
  querySelector: function (s) { return /open/.test(s) && !this.fold ? null : { set open(v) { body.reopened = v; } }; },
  querySelectorAll: function () { return []; } };
document.activeElement = null;
document.body = { classList: { add: function () {}, remove: function () {} } };
var R = { active: false, tab: 0, container: { style: {}, firstChild: null, querySelector: function () { return body; } },
  poll: 1, seq: 0, items: {}, show: null, last: null, key: '', y: {}, fromRows: false };
var LOADING = 'Loading';
var POLL_MS = 30000, PAGE = 300;
function setInterval() { return 1; }
function api() { return window.ApiClient; }
function ensureContainer() {}
function readLibraries() {}      // which library opens this page: test_recordings_library_opens_page
function markTab() {}
function watchSocket() {}
function renderShell() { R.container.firstChild = body; body.innerHTML = LOADING; body.scrollTop = 0; }
function renderRecordings() { return R.show ? 'show ' + R.show : 'rows'; }
function renderSchedule() { return 'schedule'; }
function clearInterval() { }
function apiGet(path) { return Promise.resolve({ Items: [] }); }
var steps = ['#/livetv'], history = { back: function () { steps.pop(); location.hash = steps[steps.length - 1]; } };
var el = { addEventListener: function (n, f) { this.click = f; } };
function wait() { return new Promise(function (r) { setTimeout(r, 0); }); }
// a link or a script sets the address; Back is the browser's
async function go(hash) { steps.push(hash); location.hash = hash; onRoute(); await wait(); }
async function back() { history.back(); onRoute(); await wait(); }
async function press(attr, value) {
  var had = location.hash, n = steps.length;
  el.click({ preventDefault: function () {}, target: { closest: function (s) {
    return s.indexOf(attr) < 0 ? null : { hasAttribute: function (a) { return a === attr; }, getAttribute: function (a) { return a === attr ? value : null; } }; } } });
  if (location.hash !== had && steps.length === n) steps.push(location.hash);
  onRoute(); await wait();
}
var said = [];
function say() { said.push([location.hash, R.active ? body.innerHTML : null, body.scrollTop]); }
"""


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class KeepsItsPlace(unittest.TestCase):
    def run_page(self, script):
        return node(PAGE + "".join(_function(f) for f in FUNCTIONS) + CLICK + "});\n(async function () {\n" + script +
                    "\nconsole.log(JSON.stringify(said)); process.exit(0); })();")

    def test_back_closes_a_show_and_returns_to_where_the_rows_were(self):
        rows, show, again, guide = self.run_page("""
          await go('#/livetv?tab=3'); body.scrollTop = 700; say();
          await press('data-show', 'Tom & Jerry 100%'); say();
          await back(); say();
          await back(); say();
        """)
        self.assertEqual("rows", rows[1])
        self.assertEqual(["#/livetv?tab=3&show=Tom%20%26%20Jerry%20100%25", "show Tom & Jerry 100%", 0], show)
        self.assertEqual(["#/livetv?tab=3", "rows", 700], again)
        self.assertEqual(["#/livetv", None], guide[:2])

    def test_the_shows_button_goes_back_too_and_adds_no_step(self):
        rows, guide = self.run_page("""
          await go('#/livetv?tab=3'); body.scrollTop = 700;
          await press('data-show', 'News'); await press('data-shows-back', ''); say();
          await back(); say();
        """)
        self.assertEqual(["#/livetv?tab=3", "rows", 700], rows)
        self.assertEqual("#/livetv", guide[0])

    def test_a_show_opened_from_its_address_closes_to_the_rows(self):
        show, rows = self.run_page("""
          await go('#/livetv?tab=3&show=News'); say();
          await press('data-shows-back', ''); say();
        """)
        self.assertEqual("show News", show[1])
        self.assertEqual(["#/livetv?tab=3", "rows", 0], rows)

    def test_back_from_the_player_or_details_is_where_it_was(self):
        for away in ("#/video", "#/details?id=1"):
            show, rows = self.run_page("""
              await go('#/livetv?tab=3'); body.scrollTop = 700;
              await press('data-show', 'News'); body.scrollTop = 90;
              await go('%s'); body.scrollTop = 0; await back(); say();
              await back(); say();
            """ % away)
            self.assertEqual(["#/livetv?tab=3&show=News", "show News", 90], show, away)
            self.assertEqual(["#/livetv?tab=3", "rows", 700], rows, away)

    def test_a_new_visit_starts_at_the_top(self):
        (rows,) = self.run_page("""
          await go('#/livetv?tab=3'); body.scrollTop = 700; await go('#/home'); await go('#/livetv?tab=3'); say();
        """)
        self.assertEqual(["#/livetv?tab=3", "rows", 0], rows)

    def test_home_from_the_player_is_a_new_visit_too(self):
        (rows,) = self.run_page("""
          await go('#/livetv?tab=3'); body.scrollTop = 700; await go('#/video'); body.scrollTop = 0;
          await go('#/home'); await go('#/livetv?tab=3'); say();
        """)
        self.assertEqual(["#/livetv?tab=3", "rows", 0], rows)

    def test_the_other_tab_never_stands_under_the_new_heading(self):
        (wait,) = self.run_page("""
          await go('#/livetv?tab=3');
          apiGet = function () { return new Promise(function () {}); };
          await go('#/livetv?tab=4'); say();
        """)
        self.assertEqual("Loading", wait[1])

    def test_the_refresh_leaves_the_folded_list_open(self):
        out = self.run_page("""
          await go('#/livetv?tab=4'); body.fold = true; load(); await wait(); await wait();
          said.push(body.reopened === true);
        """)
        self.assertEqual([True], out)


if __name__ == "__main__":
    unittest.main()
