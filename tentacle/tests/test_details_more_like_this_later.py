"""The details page doesn't wait for More Like This.

Run from the tentacle/ directory:  python -m unittest discover -s tests

The page was drawn when every request had answered, and More Like This is the
slow one: 3.6 s in the middle on a large library (209 openings), and all that
time the page said "Loading...". It is drawn without the row now, and the row
joins it. Runs the real script under node.
"""
import unittest

from inject_js import HAVE_NODE, INJECT, node
from test_details_newest_title_wins import SETUP, TAIL

STEPS = r"""
// A page that knows its sections: what is drawn, and what is added afterwards.
var _added = [], _clicks = {}, _asked = [], _similar = {};
function row(html) {
  return { querySelectorAll: function (s) {
    if (s !== '.moonfin-similar-card') return [];
    return (html.match(/data-item-id="[^"]*" data-type="[^"]*"/g) || []).map(function (a) {
      var v = a.match(/"([^"]*)"/g).map(function (x) { return x.slice(1, -1); });
      return { getAttribute: function (n) { return n === 'data-item-id' ? v[0] : v[1]; },
               addEventListener: function (e, f) { _clicks[v[0]] = f; } }; }); } };
}
var _sections = { insertAdjacentHTML: function (where, html) { _added.push([where, html]); },
  querySelector: function (s) { return s === '.moonfin-more-like-this' && _added.length ? row(_added[_added.length - 1][1]) : null; } };
_panel.querySelector = function (s) { return s === '.moonfin-sections' ? _sections : null; };
Details.renderDetails = function (item, similar, cast, seasons, episodes, features) {
  _added = []; _drawn.push([item.Id, similar.length, (features || []).length]); if (similar.length) _added.push(['drawn', this.similarSection(similar)]); };
Details.renderSeasonDetails = function (item) { _drawn.push([item.Id, 'season']); };
Details.fetchSimilar = function (api, id) { _asked.push(id); return new Promise(function (ok, no) { _similar[id] = { ok: ok, no: no }; }); };
function similar(id) { _similar[id].ok([{ Id: 's1', Type: 'Movie', Name: 'A & <b>' }, { Id: 's2', Type: 'Series', Name: 'Two' }]); return settle(); }
"""


def run(steps):
    return node(SETUP + (INJECT / "tentacle-details.js").read_text(encoding="utf-8") + TAIL + STEPS
                + "(async function () {\n" + steps + "\nprocess.stdout.write(JSON.stringify({ drawn: _drawn, added: _added,"
                  " asked: _asked, clicks: Object.keys(_clicks), current: Details.currentItem && Details.currentItem.Id }));"
                  "\nprocess.exit(0);\n})();")


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class MoreLikeThisLater(unittest.TestCase):
    def test_the_page_is_there_before_more_like_this(self):
        s = run("open_('a'); await answers('a');")
        self.assertEqual([["a", 0, 0]], s["drawn"], "the page still says Loading while More Like This is worked out")

    def test_the_row_joins_the_page_and_its_cards_open(self):
        s = run("open_('a'); await answers('a'); await similar('a'); _clicks.s2(); ")
        self.assertEqual([["a", 0, 0]], s["drawn"], "the page was drawn again: focus and scrolling are lost")
        (where, html), = s["added"]
        self.assertEqual("beforeend", where)
        self.assertIn("More Like This", html)
        self.assertIn("A &amp; &lt;b&gt;", html)
        self.assertEqual(["s1", "s2"], s["clicks"])

    def test_a_quick_answer_is_drawn_with_the_page(self):
        s = run("open_('a'); _answer.a.ok({ Id: 'a', Type: 'Movie', Name: 'a' }); await Promise.resolve(); await Promise.resolve();"
                " await similar('a');")
        self.assertEqual(1, len(s["added"]))

    def test_a_page_drawn_again_for_its_features_keeps_the_row(self):
        s = run("var ok; Details.fetchSpecialFeatures = function () { return new Promise(function (r) { ok = r; }); };"
                " open_('a'); await answers('a'); await similar('a'); ok([{ Id: 'f' }]); await settle();")
        self.assertEqual([["a", 0, 0], ["a", 2, 1]], s["drawn"])
        self.assertEqual(1, len(s["added"]))

    def test_an_older_titles_row_is_not_added_to_the_open_one(self):
        s = run("open_('a'); await answers('a'); open_('b'); await answers('b'); await similar('a');")
        self.assertEqual(([], "b"), (s["added"], s["current"]))

    def test_nothing_alike_or_no_answer_leaves_the_page(self):
        s = run("open_('a'); await answers('a'); _similar.a.no(new Error('500')); await settle();"
                " open_('b'); await answers('b'); _similar.b.ok([]); await settle();")
        self.assertEqual(([["a", 0, 0], ["b", 0, 0]], []), (s["drawn"], s["added"]))

    def test_a_season_does_not_ask(self):
        s = run("Details.showDetails('s', 'Season'); await answers('s', 'Season');")
        self.assertEqual(([["s", "season"]], []), (s["drawn"], s["asked"]))


if __name__ == "__main__":
    unittest.main()
