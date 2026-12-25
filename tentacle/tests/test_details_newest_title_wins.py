"""The details page shows the title opened last, not the one that answered last.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Inject/tentacle-details.js drew whatever answered: open a title, then another
before the first had loaded (a slow server), and when the first answered last
it was drawn over the second, and Play played it. A title closed while it
loaded could still change the address of the page underneath. Runs the real
script under node.
"""
import json
import unittest

from inject_js import ESC_DOM, HAVE_NODE, INJECT, node

SETUP = ESC_DOM + r"""
var _panel = { innerHTML: '', scrollTop: 0, querySelector: function () { return null; } };
var _container = { parentElement: {}, classList: { add: function () {}, remove: function () {} },
  querySelector: function (s) { return s === '.moonfin-details-panel' ? _panel : null; } };
document.documentElement = { classList: { add: function () {}, remove: function () {}, contains: function () { return false; } } };
document.querySelector = function () { return null; };
document.addEventListener = function () {};
var location = { hash: '#/home', pathname: '/web/', search: '', replace: function () {} };
var history = { state: null, pushState: function () {}, replaceState: function () {}, back: function () {} };
var _answer = {};
var window = { location: location, history: history, addEventListener: function () {}, removeEventListener: function () {},
  ApiClient: { serverAddress: function () { return 'http://jf'; }, accessToken: function () { return 't'; },
    getCurrentUserId: function () { return 'u'; }, serverId: function () { return 's'; },
    getItem: function (u, id) { return new Promise(function (ok, no) { _answer[id] = { ok: ok, no: no }; }); } } };
var ApiClient = window.ApiClient; var navigator = { userAgent: 'x' };
var localStorage = { getItem: function () { return null; }, setItem: function () {} };
var sessionStorage = localStorage;
var MutationObserver = function () { this.observe = function () {}; this.disconnect = function () {}; };
function settle() { return new Promise(function (r) { setTimeout(r, 20); }); }
"""

TAIL = r"""
var _drawn = [];
Details.container = _container;
Details.renderDetails = function (item) { _drawn.push(item.Id); _panel.innerHTML = item.Id; };
Details.renderPersonDetails = Details.renderSeasonDetails = Details.renderDetails;
['fetchSimilar', 'fetchSeasons', 'fetchEpisodes', 'fetchPersonItems', 'fetchSpecialFeatures'].forEach(function (n) {
  Details[n] = function () { return Promise.resolve([]); }; });
Details.fetchCollectionItems = function () { return Promise.resolve({ title: '', items: [] }); };
function open_(id) { Details.showDetails(id, 'Movie'); }
function answers(id, type) { _answer[id].ok({ Id: id, Type: type || 'Movie', Name: id }); return settle(); }
"""


def run(steps):
    script = (SETUP + (INJECT / "tentacle-details.js").read_text(encoding="utf-8") + TAIL
              + "(async function () {\n" + steps + "\nprocess.stdout.write(JSON.stringify({ drawn: _drawn, panel: _panel.innerHTML,"
                " current: Details.currentItem && Details.currentItem.Id, hash: location.hash }));\nprocess.exit(0);\n})();")
    return node(script)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class NewestTitleWins(unittest.TestCase):
    def test_answers_in_order(self):
        s = run("open_('a'); await answers('a'); open_('b'); await answers('b');")
        self.assertEqual((s["drawn"], s["current"]), (["a", "b"], "b"))

    def test_the_first_title_answering_last_is_not_drawn_over_the_second(self):
        s = run("open_('a'); open_('b'); await answers('b'); await answers('a');")
        self.assertEqual((s["panel"], s["current"]), ("b", "b"), "the title clicked first replaced the one on screen")

    def test_the_first_title_failing_late_does_not_replace_the_second(self):
        s = run("open_('a'); open_('b'); await answers('b'); _answer.a.no(new Error('timeout')); await settle();")
        self.assertEqual(s["panel"], "b")

    def test_a_closed_title_does_not_change_the_page_underneath(self):
        s = run("open_('c'); Details.hide(true); await answers('c', 'TvChannel');")
        self.assertEqual(s["hash"], "#/home", "a title closed while loading navigated away")

    def test_a_title_that_fails_still_says_so(self):
        s = run("open_('a'); _answer.a.no(new Error('404')); await settle();")
        self.assertIn("Failed to load details", s["panel"])


if __name__ == "__main__":
    unittest.main()
