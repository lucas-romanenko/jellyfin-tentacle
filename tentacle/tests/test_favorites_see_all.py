"""Favorites: a long row also opens as a page (#1123).

Run from the tentacle/ directory:  python -m unittest discover -s tests

A row with more than 20 titles gets "See all N" beside its name; it opens
#/home?tab=1&fav=<row> (Back works), a grid of that row with its count, a
search over these favourites only, sorts, and "Not watched yet". Rows of 20 or
fewer look exactly as before. Runs the real script under node (harness from
test_favorites_rows).
"""
import unittest

from inject_js import HAVE_NODE, NAMES, Page
from test_favorites_rows import SCRIPT, channel, movie, run


def films(n, **kw):
    return [movie(i, f"Film {i:03d}", **kw) for i in range(n)]


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class SeeAllLink(unittest.TestCase):
    def header(self, n):
        body = r"""
        load().then(function () {
          var p = I.planRows(I.FAV.data, NOW)[0];
          console.log(JSON.stringify(I.headerHtml(p.def, p.entries.length)));
        });"""
        return run({"items": films(n), "channels": []}, body)

    def test_twenty_or_fewer_header_is_exactly_as_before(self):
        self.assertEqual('<h2 class="mh-row-title">Movies</h2>', self.header(20))

    def test_more_than_twenty_gets_see_all_with_the_count_and_its_own_address(self):
        page = Page(self.header(112))
        links = [a for t, a in page.elements if t == "a"]
        self.assertEqual(1, len(links))
        self.assertEqual("#/home?tab=1&fav=movies", links[0]["href"])
        self.assertIn("See all 112", page.text)

    def test_route_names_the_row(self):
        body = r"""
        console.log(JSON.stringify([
          I.favRoute('#/home?tab=1&fav=movies'), I.favRoute('#/home.html?tab=1&fav=shows'),
          I.favRoute('#/home?tab=1'), I.favRoute('#/home?tab=0&fav=movies'), I.favRoute('#/home?tab=1&fav=nope'),
        ]));"""
        self.assertEqual(["movies", "shows", "", "", ""], run({}, body))


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class SeeAllPage(unittest.TestCase):
    ITEMS = [
        movie(1, "Zodiac", ProductionYear=2007, PremiereDate="2007-03-02T00:00:00Z", CommunityRating=7.7, RunTimeTicks=94 * 10 ** 9 * 6),
        movie(2, "Amélie", ProductionYear=2001, PremiereDate="2001-04-25T00:00:00Z", CommunityRating=8.3, RunTimeTicks=73 * 10 ** 9 * 6),
        movie(3, "Barbie", ProductionYear=2023, PremiereDate="2023-07-21T00:00:00Z", CommunityRating=6.9, RunTimeTicks=69 * 10 ** 9 * 6),
        movie(4, "No date"),
    ]

    def page(self, opts, items=None, extra=""):
        body = r"""
        load().then(function () {
          var p = I.planRows(I.FAV.data, NOW)[0];
          %s
          console.log(JSON.stringify(I.pageEntries(p.entries, p.def, %s).map(function (e) { return e.item.Id; })));
        });""" % (extra, opts)
        return run({"items": items or self.ITEMS, "channels": []}, body)

    def test_a_to_z_by_default(self):
        self.assertEqual(["m2", "m3", "m4", "m1"], self.page("{}"))

    def test_a_to_z_follows_jellyfins_sort_name_like_the_row(self):
        items = [movie(1, "A Sprinkle of Deceit", SortName="sprinkle of deceit"), movie(2, "Ace Ventura", SortName="ace ventura")]
        self.assertEqual(["m2", "m1"], self.page("{}", items=items))

    def test_the_sort_name_is_asked_for(self):
        self.assertIn("SortName", SCRIPT.split("var FIELDS = ")[1].split(";")[0])

    def test_newest_first_then_undated_last(self):
        self.assertEqual(["m3", "m1", "m2", "m4"], self.page("{ sort: 'newest' }"))

    def test_best_rated(self):
        self.assertEqual(["m2", "m1", "m3", "m4"], self.page("{ sort: 'rating' }"))

    def test_shortest_first(self):
        self.assertEqual(["m3", "m2", "m1", "m4"], self.page("{ sort: 'shortest' }"))

    def test_surprise_me_keeps_every_title_once(self):
        ids = self.page("{ sort: 'random', seed: 7 }")
        self.assertEqual(sorted(["m1", "m2", "m3", "m4"]), sorted(ids))

    def test_search_ignores_case_and_accents(self):
        self.assertEqual(["m2"], self.page("{ q: 'AMELIE' }"))
        self.assertEqual(["m3"], self.page("{ q: 'barb' }"))
        self.assertEqual([], self.page("{ q: 'nothing like it' }"))

    def test_not_watched_yet_keeps_only_unplayed(self):
        self.assertEqual(["m2", "m1"], self.page("{ unwatched: true, unplayedIds: { m1: true, m2: true } }"))

    def test_sorts_offered_fit_the_row(self):
        body = r"""
        var by = {}; I.ROWS.forEach(function (r) { by[r.key] = I.sortsFor(r).map(function (s) { return s[0]; }); });
        console.log(JSON.stringify(by));"""
        by = run({}, body)
        self.assertEqual(["az", "newest", "rating", "shortest", "random"], by["movies"])
        self.assertNotIn("shortest", by["shows"])
        self.assertEqual(["lineup", "az"], by["livetv"])

    def test_grid_names_exactly(self):
        body = r"""
        load().then(function () {
          var p = I.planRows(I.FAV.data, NOW)[0];
          console.log(JSON.stringify(I.gridHtml(p.entries, p.def, NOW)));
        });"""
        html = run({"items": [movie(i, n) for i, n in enumerate(NAMES)], "channels": []}, body)
        page = Page(html)
        titles = [a["title"] for t, a in page.elements if "tfav-card-name" in a.get("class", "")]
        self.assertEqual(sorted(NAMES), sorted(titles))

    def test_toolbar_shows_count_search_sort_and_unwatched(self):
        body = r"""
        load().then(function () {
          var p = I.planRows(I.FAV.data, NOW)[0];
          console.log(JSON.stringify(I.toolbarHtml(p.def, 112)));
        });"""
        page = Page(run({"items": films(30), "channels": []}, body))
        self.assertIn("Movies", page.text)
        self.assertIn("112", page.text)
        self.assertIn("Not watched yet", page.text)
        self.assertTrue([a for t, a in page.elements if t == "input" and a.get("type") == "search"])
        self.assertTrue([a for t, a in page.elements if t == "select"])

    def test_channels_have_no_unwatched_box(self):
        body = r"""
        console.log(JSON.stringify(I.toolbarHtml(I.ROWS.filter(function (r) { return r.key === 'livetv'; })[0], 30)));"""
        self.assertNotIn("Not watched yet", Page(run({}, body)).text)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class NotWatchedYetRequests(unittest.TestCase):
    def test_one_small_request_only_when_ticked_and_again_when_something_is_watched(self):
        body = r"""
        load().then(function () {
          var before = requests.length;
          I.FAV.view = { row: 'movies', q: '', sort: 'az', unwatched: false };
          I.onMessage({ MessageType: 'UserDataChanged', Data: { UserId: 'u1', UserDataList: [{ ItemId: 'm1', Played: true }] } });
          setTimeout(function () {
            var unticked = requests.length - before;
            I.FAV.view.unwatched = true;
            I.loadUnplayed().then(function () {
              var first = requests.filter(function (u) { return u.indexOf('IsUnplayed') >= 0; });
              I.onMessage({ MessageType: 'UserDataChanged', Data: { UserId: 'u1', UserDataList: [{ ItemId: 'm1', Played: true }] } });
              setTimeout(function () {
                console.log(JSON.stringify({ unticked: unticked, first: first,
                  again: requests.filter(function (u) { return u.indexOf('IsUnplayed') >= 0; }).length,
                  ids: Object.keys(I.FAV.data.unplayedIds || {}) }));
              }, 500);
            });
          }, 400);
        });"""
        out = run({"items": films(3), "channels": []}, body)
        self.assertEqual(0, out["unticked"], "not ticked: watching something asks nothing")
        self.assertEqual(1, len(out["first"]))
        self.assertIn("Users/u1/Items?Filters=IsFavorite,IsUnplayed", out["first"][0])
        self.assertIn("EnableImages=false", out["first"][0])
        self.assertEqual(2, out["again"], "ticked: a title watched elsewhere updates the page")


class SeeAllSource(unittest.TestCase):
    def test_no_new_settings_or_server_calls(self):
        """Nothing to set anywhere: the page is drawn from the list the rows
        already hold; only Jellyfin is asked, with the person's own token."""
        self.assertNotIn("TentacleDiscover", SCRIPT)
        self.assertNotIn("localStorage", SCRIPT)


if __name__ == "__main__":
    unittest.main()
