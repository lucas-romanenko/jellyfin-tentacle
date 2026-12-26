"""Jellyfin web (re)loaded straight on Live TV, Discover or Activity.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Jellyfin fires its page events before window.ApiClient exists. The pages used
to mark themselves open, fail on the missing ApiClient and never try again:
Discover and Activity stayed on "Loading..." and Live TV stayed empty.

Runs the real scripts under node with a stub document and a clock the test
moves itself.
"""
import json
import unittest

from inject_js import ESC_DOM, HAVE_NODE, INJECT, node

HARNESS = ESC_DOM + r"""
var clock = 0, timers = [], nextId = 1, asked = [], errors = [], handlers = {};
function setTimeout(fn, ms) { timers.push({ id: nextId, at: clock + (ms || 0), fn: fn }); return nextId++; }
function clearTimeout(id) { timers = timers.filter(function (t) { return t.id !== id; }); }
function setInterval() { return nextId++; }
function clearInterval() {}
function guard(fn) { try { fn(); } catch (e) { errors.push(String(e.message)); } }
function runTo(ms) {
  for (var n = 0; n < 1000; n++) {
    var due = timers.filter(function (t) { return t.at <= ms; }).sort(function (a, b) { return a.at - b.at; })[0];
    if (!due) break;
    clock = due.at; clearTimeout(due.id); guard(due.fn);
  }
  clock = ms;
}
function on(type, fn) { (handlers[type] = handlers[type] || []).push(fn); }
function fire(type) { (handlers[type] || []).forEach(function (fn) { guard(function () { fn({ type: type }); }); }); }
document.addEventListener = on;
document.getElementById = function (id) {
  return document.body.children.filter(function (c) { return c.id === id; })[0] || null;
};
function ask(u) { asked.push(String((u && u.url) || u).split('?')[0]); return new Promise(function () {}); }
var client = {
  getCurrentUserId: function () { return 'u1'; }, serverId: function () { return 's1'; },
  serverAddress: function () { return ''; }, accessToken: function () { return 't'; },
  getUrl: function (p) { return p; }, getJSON: ask, ajax: ask, fetch: ask,
  getItems: function () { return ask('Items'); }, getCurrentUser: function () { return ask('User'); },
};
var window = { addEventListener: on, removeEventListener: function () {}, dispatchEvent: function () {}, innerWidth: 1440,
  matchMedia: function () { return { matches: false, addEventListener: function () {} }; }, location: { hash: %(hash)s } };
var location = window.location;
var localStorage = { getItem: function () { return null; }, setItem: function () {} };
function CustomEvent() {}
function MutationObserver() { this.observe = this.disconnect = function () {}; }
%(js)s
fire('viewshow'); fire('pageshow');
runTo(1500);
var early = asked.length;
%(between)s
window.ApiClient = client;
runTo(4000);
process.stdout.write(JSON.stringify({ early: early, asked: asked, errors: errors }), function () { process.exit(0); });
"""


def load(script, address, between=""):
    js = (INJECT / script).read_text(encoding="utf-8")
    return node(HARNESS % {"hash": json.dumps(address), "js": js, "between": between})


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class OpenedBeforeJellyfinIsConnected(unittest.TestCase):
    def test_discover_loads_once_jellyfin_is_connected(self):
        out = load("tentacle-discover.js", "#/home.html?tentacle=discover")
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["asked"].count("TentacleDiscover/Items"), 1)

    def test_activity_loads_once_jellyfin_is_connected(self):
        out = load("tentacle-discover.js", "#/home.html?tentacle=activity")
        self.assertEqual(out["errors"], [])
        self.assertIn("TentacleDiscover/Activity", out["asked"])

    def test_the_guide_loads_once_jellyfin_is_connected(self):
        out = load("tentacle-livetv.js", "#/livetv")
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["early"], 0)
        self.assertIn("LiveTv/Channels", out["asked"])

    def test_the_guide_stays_closed_when_the_person_went_elsewhere_meanwhile(self):
        out = load("tentacle-livetv.js", "#/livetv", "location.hash = '#/home'; fire('hashchange');")
        self.assertEqual(out["errors"], [])
        self.assertNotIn("LiveTv/Channels", out["asked"])


if __name__ == "__main__":
    unittest.main()
