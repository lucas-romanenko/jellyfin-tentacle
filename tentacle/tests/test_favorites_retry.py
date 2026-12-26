"""Favorites: a read Jellyfin didn't answer is asked again.

One failed answer while Favorites opened left the films, shows and recordings
out of the page, with only Live TV shown, until the person left it. The same
under "Not watched yet": a spinner that never ended.

Runs the real script under node (harness from test_favorites_rows).

Run from the tentacle/ directory:  python tests/hermetic.py test_favorites_retry
"""
import unittest

from inject_js import HAVE_NODE
from test_favorites_rows import movie, run

# Only the timers are looked at: nothing waits five seconds here.
BODY = r"""
var fail = '%s', later = [], realGet = ApiClient.getJSON, realTimer = setTimeout;
ApiClient.getJSON = function (url) { return url.indexOf(fail) >= 0 && fail ? Promise.reject(new Error('500')) : realGet.call(ApiClient, url); };
setTimeout = function (f, ms) { if (ms >= 1000) { later.push(ms); return 7; } return realTimer(f, ms); };
I.FAV.active = true;
%s
load().catch(function () {}).then(function () {
  realTimer(function () { console.log(JSON.stringify(later.filter(function (ms) { return ms === 5000; }).length)); process.exit(0); }, 200);
});
"""


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class AskedAgain(unittest.TestCase):
    def retries(self, fail, before=""):
        return run({"items": [movie(1, "Zodiac")], "channels": []}, BODY % (fail, before))

    def test_the_favourites_themselves(self):
        self.assertEqual(1, self.retries("SortBy=SortName"))

    def test_not_watched_yet(self):
        self.assertEqual(1, self.retries("IsUnplayed", "I.FAV.view = { row: 'movies', q: '', sort: 'az', unwatched: true };"))

    def test_nothing_extra_when_all_is_well(self):
        self.assertEqual(0, self.retries(""))


if __name__ == "__main__":
    unittest.main()
