"""Jellyfin web's Schedule when its lists can't be read (tentacle-recordings.js).

Run from the tentacle/ directory:  python -m unittest discover -s tests

The page reads Tentacle's list and Jellyfin's own timers, and reads them again
every 30 seconds. With neither (Jellyfin restarting, a phone that wakes before
its Wi-Fi is back) it used to say "Nothing set to record.", over a schedule
full of recordings. Runs the real load() under node with a stub page.
"""
import json
import unittest

from inject_js import HAVE_NODE, INJECT, node

SRC = (INJECT / "tentacle-recordings.js").read_text(encoding="utf-8")


def _function(name):
    start = SRC.index("  function " + name + "(")
    return SRC[start:SRC.index("\n  }\n", start) + 4]


HARNESS = r"""
var ANSWERS = %s, body = { innerHTML: '', scrollTop: 0, querySelector: function () { return null; } };
function focusIn() { return null; }
var R = { seq: 0, tab: 4, active: true, items: {}, container: { querySelector: function () { return body; } } };
function api() { return { getCurrentUserId: function () { return 'u1'; } }; }
function apiGet(path) {
  var a = ANSWERS[path.split('/').pop()];
  return a ? Promise.resolve(a) : Promise.reject({ status: 503 });
}
function esc(t) { return String(t); }
function byDay(items) { return items.map(function (i) { return i.title; }).join(','); }
%s
load();
setTimeout(function () { console.log(JSON.stringify(body.innerHTML)); }, 20);
"""

TIMER = {"Name": "Evening News", "ChannelName": "One", "Status": "New",
         "StartDate": "2026-10-14T22:00:00Z", "EndDate": "2026-10-14T22:30:00Z"}


def schedule(**answers):
    return node(HARNESS % (json.dumps(answers), _function("load") + _function("allRecordings") + _function("renderSchedule")))


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class ScheduleUnread(unittest.TestCase):
    def test_neither_list_read_is_not_an_empty_schedule(self):
        html = schedule()
        self.assertNotIn("Nothing set to record", html)
        self.assertIn("couldn’t be read", html)

    def test_jellyfins_timers_still_show_without_tentacle(self):
        html = schedule(Timers={"Items": [TIMER]})
        self.assertIn("Evening News", html)
        self.assertNotIn("couldn’t be read", html)

    def test_tentacles_list_still_shows_without_jellyfins_timers(self):
        html = schedule(upcoming={"rules": [{"title": "Hockey", "state": "booked", "start": TIMER["StartDate"]}], "jellyfin": []})
        self.assertIn("Hockey", html)
        self.assertNotIn("couldn’t be read", html)

    def test_an_empty_schedule_still_says_so(self):
        self.assertIn("Nothing set to record.", schedule(Timers={"Items": []}))
        self.assertIn("Nothing set to record.", schedule(upcoming={"rules": [], "jellyfin": []}))


if __name__ == "__main__":
    unittest.main()
