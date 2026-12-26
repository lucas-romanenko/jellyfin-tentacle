"""My Home Screen → Spotlight: a control never sends what the page didn't load.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Every spotlight control sends all of them (POST hero-sort). When the saved home
could not be read they still showed the page's defaults and still worked: one
tick set the order, the number of titles and the other ticks back to default.
When only the list of playlists failed, the spotlight read "-- disabled --"
while it was on. "My home" and "Default for everyone" pressed one after the
other could end with the slower answer on screen under the other button, and a
refused change stayed on screen. Skipped when node is not installed.
"""
import json
import unittest

from dashboard_js import DOM_STUB, HAVE_NODE, functions, node

SRC = functions("pages.js", ["escapeAttr", "loadHomeScreen", "updateHeroPick", "updateHeroSort", "homeUrl"])
try:
    SRC += "\n" + functions("pages.js", ["heroControls"])
except AssertionError:      # main before the fix: the tests below fail on what it does
    pass

HERO = {"enabled": True, "playlist_id": "yt", "display_name": "Our <channel>", "sort_by": "name",
        "sort_order": "Ascending", "require_logo": False, "require_trailer": True, "trailer_audio": True, "item_count": 25}
HOME = {"exists": True, "config": {"hero": HERO, "rows": [
    {"type": "playlist", "playlist_id": "p1", "display_name": "Films", "order": 1}]}}
LISTS = {"playlists": [{"playlist_id": "p1", "name": "Films"}, {"playlist_id": "yt", "name": "Our <channel>"}]}

SETUP = r"""
let homeRows = [], homeScope = 'mine', homeFollowsDefault = false, homeIncludeNextUp = true, homeShown = null, homeLoadSeq = 0;
const shown = [], posts = [], waiting = [];
function renderHomeScopeNote() {} function renderToolbarButtons() {} function loadNotificationState() {}
function renderHomeRows() { shown.push(homeRows.map(r => r.display_name)); }
function _loadFailed(t) { return t; } function pushHomeConfig() {}
const FAIL = new Set();
api = async (path, opt) => {
  if (opt) { posts.push([path, opt.body]); if (FAIL.has('post')) throw new Error('refused'); return { success: true }; }
  const key = path.includes('home-config') ? 'home' : 'lists';
  if (FAIL.has(key)) throw new Error('502');
  if (path.includes('scope=default') && waiting.slow) await new Promise(r => waiting.push(r));
  const d = JSON.parse(JSON.stringify(key === 'home' ? HOME : LISTS));
  if (key === 'home' && path.includes('scope=default')) { d.config.rows[0].display_name = 'Default films'; d.config.hero.item_count = 5; }
  return d;
};
const hero = id => document.getElementById('home-hero-' + id);
const IDS = ['select', 'sort', 'item-count', 'require-logo', 'require-trailer', 'trailer-audio'];
const look = () => ({ count: hero('item-count').value, sort: hero('sort').value, off: IDS.filter(i => hero(i).disabled).length,
  options: (written['home-hero-select'] || []).slice(-1)[0], posts: posts.length });
"""


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class SpotlightNeverSendsWhatItDidNotLoad(unittest.TestCase):
    def run_js(self, steps):
        return node(DOM_STUB.replace("async function api(", "let api; async function _api(") + SRC +
                    f"\nconst HOME = {json.dumps(HOME)}, LISTS = {json.dumps(LISTS)};\n" + SETUP +
                    "(async () => { " + steps + " })().then(r => process.stdout.write(JSON.stringify(r)),"
                    " e => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });")

    def test_the_saved_home_could_not_be_read_so_nothing_can_be_changed(self):
        r = self.run_js("FAIL.add('home'); await loadHomeScreen(); const a = look(); FAIL.clear();"
                        " await loadHomeScreen(); return [a, look()];")
        self.assertEqual(6, r[0]["off"], "a control still works: it would send the page's defaults")
        self.assertEqual(0, r[1]["off"], "after Try again everything works")
        self.assertEqual(["25", "name_asc"], [r[1]["count"], r[1]["sort"]])

    def test_the_playlists_could_not_be_read_so_the_saved_pick_is_named(self):
        r = self.run_js("FAIL.add('lists'); await loadHomeScreen(); return look();")
        self.assertIn('<option value="yt" selected>Our &lt;channel&gt;</option>', r["options"])
        self.assertEqual(0, r["off"])

    def test_playlists_that_were_read_are_shown_as_before(self):
        r = self.run_js("await loadHomeScreen(); return look();")
        self.assertEqual(1, r["options"].count(" selected"))
        self.assertEqual(3, r["options"].count("<option"))

    def test_the_slower_answer_for_the_other_home_is_dropped(self):
        r = self.run_js("await loadHomeScreen(); waiting.slow = true; homeScope = 'default'; const late = loadHomeScreen();"
                        " const during = look().off; homeScope = 'mine'; await loadHomeScreen(); waiting.slow = false;"
                        " waiting.forEach(f => f()); await late; return [during, look(), shown];")
        self.assertEqual(6, r[0], "until the other home is there, its controls show the first one")
        self.assertEqual("25", r[1]["count"])
        self.assertEqual(["Films"], r[2][-1], "the default home's rows are shown under My home")

    def test_a_refused_change_goes_back_to_what_is_saved(self):
        for change, call in (("item-count", "updateHeroSort"), ("select", "updateHeroPick")):
            with self.subTest(call):
                r = self.run_js(f"await loadHomeScreen(); const n = (written['home-hero-select'] || []).length;"
                                f" hero('sort').value = 'random_desc'; hero('{change}').value = '5'; FAIL.add('post');"
                                f" await {call}(); await new Promise(r => setImmediate(r)); await new Promise(r => setImmediate(r));"
                                f" return [look(), (written['home-hero-select'] || []).length > n];")
                self.assertEqual(["25", "name_asc"], [r[0]["count"], r[0]["sort"]])
                self.assertTrue(r[1], "the pick is not drawn again")


if __name__ == "__main__":
    unittest.main()
