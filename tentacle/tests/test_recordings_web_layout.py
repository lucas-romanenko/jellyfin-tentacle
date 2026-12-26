"""Jellyfin Web's Recordings page has the TV app's layout (#1149).

Rob, 26 Dec: "Recordings" was a different page on each client. The TV app
(#203) has Recorded | Scheduled and rows Recording now, Recently recorded,
Shows (one card per show), Movies, Sports, Other; the web had one flat list
under "Recordings" / "Schedule", and its cards didn't say what was watched.

The rows come from groupRecordings, run here under node over the cases in
fixtures/recordings_layout_cases.json, the same list the TV app's
RecordingsLayout.kt answers, so the two can't drift apart.

Run from the tentacle/ directory:  python -m unittest tests.test_recordings_web_layout
"""
import json
import unittest
from pathlib import Path

from inject_js import ESC_DOM, HAVE_NODE, INJECT, Page, node

SRC = (INJECT / "tentacle-recordings.js").read_text(encoding="utf-8")
CASES = json.loads((Path(__file__).parent / "fixtures" / "recordings_layout_cases.json").read_text(encoding="utf-8"))

# The fixture's items as Jellyfin's LiveTv/Recordings gives them.
TO_JELLYFIN = r"""
function pad(n) { return (n < 10 ? '0' : '') + n; }
function local(s) { var m = /(\d+)-(\d+)-(\d+)T(\d+):(\d+):(\d+)/.exec(s); return new Date(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]); }
function toJellyfin(x, n) {
  var aired = x.aired ? local(x.aired) : null;
  var path = x.path || (aired ? '/config/data/livetv/recordings/' + x.name + '/' + x.name + ' ' + aired.getFullYear() + '_' +
    pad(aired.getMonth() + 1) + '_' + pad(aired.getDate()) + '_' + pad(aired.getHours()) + '_' + pad(aired.getMinutes()) + '_00.ts' : null);
  var created = aired ? new Date(aired.getTime() - 300000) : x.created ? local(x.created) : null;
  var minutes = x.hasOwnProperty('minutes') ? x.minutes : 120;
  var i = { Id: x.id || ('i' + n), Name: x.name, Type: x.type || 'Movie', Path: path, Genres: x.genres || [],
    DateCreated: created ? created.toISOString() : undefined,
    UserData: { Played: !!x.played, PlaybackPositionTicks: x.position || 0 } };
  if (minutes !== null) i.RunTimeTicks = minutes * 600000000;
  if (x.seriesName) i.SeriesName = x.seriesName;
  if (x.isSports) i.IsSports = true;
  if (x.isMovie) i.IsMovie = true;
  if (x.isSeries) i.IsSeries = true;
  if (x.inProgress) i.Status = 'InProgress';
  return i;
}
"""


def _function(name):
    start = SRC.index("  function " + name + "(")
    return SRC[start:SRC.index("\n  }\n", start) + 4]


LAYOUT = ("fileStart", "whenOf", "tooShort", "isSports", "isEpisode", "isMovie", "showTitle", "groupRecordings")
RENDER = ("esc", "api", "fmtTime", "dayOf", "watchedMark", "imageOf", "card", "showCard", "renderRecordings")


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class SameRowsAsTheTv(unittest.TestCase):
    def test_every_shared_case(self):
        for case in CASES["cases"]:
            with self.subTest(case["name"]):
                out = node(TO_JELLYFIN + "var RECENT_DAYS = 7, MINUTE_TICKS = 600000000;\n" +
                           "".join(_function(f) for f in LAYOUT) + r"""
                  var c = %s;
                  var g = groupRecordings(c.items.map(toJellyfin), local(c.now).getTime());
                  var names = function (l) { return l.map(function (i) { return i.Name; }); };
                  console.log(JSON.stringify({ recordingNow: names(g.recordingNow), recentlyRecorded: names(g.recentlyRecorded),
                    shows: g.shows.map(function (s) { return [s.title, names(s.items)]; }), movies: names(g.movies),
                    sports: names(g.sports), other: names(g.other), needsAttention: names(g.needsAttention) }));
                """ % json.dumps(case))
                self.assertEqual(case["expect"], out)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class ThePage(unittest.TestCase):
    def render(self, items, show=None):
        html = node(ESC_DOM + TO_JELLYFIN + r"""
          var window = { ApiClient: { getUrl: function (p) { return '/' + p; } } };
          var R = { show: %s };
          var ICON_BACK = '<svg></svg>', ICON_TICK = '<svg></svg>';
          var RECENT_DAYS = 7, MINUTE_TICKS = 600000000;
          Date.now = function () { return local('2026-10-24T09:00:00').getTime(); };
        """ % json.dumps(show) + "".join(_function(f) for f in LAYOUT + RENDER) + r"""
          console.log(JSON.stringify(renderRecordings({ Items: %s.map(toJellyfin) })));
        """ % json.dumps(items))
        return Page(html), html

    ITEMS = CASES["cases"][0]["items"]

    def test_the_rows_in_the_tvs_order(self):
        page, _ = self.render(self.ITEMS)
        heads = [t for t in page.texts if t in ("Recording now", "Recently recorded", "Shows", "Movies", "Sports", "Other",
                                                  "Needs attention", "Recorded")]
        self.assertEqual(["Recently recorded", "Shows", "Movies", "Sports", "Other", "Needs attention"], heads)

    def test_one_card_per_show_opens_its_recordings(self):
        page, html = self.render(self.ITEMS)
        self.assertEqual(1, html.count('data-show="Evening Show"'))
        self.assertIn("3 recordings", " ".join(page.texts))
        page, html = self.render(self.ITEMS, show="Evening Show")
        self.assertIn("Evening Show · 3 recordings", page.texts)
        self.assertEqual(3, html.count("data-item="))
        self.assertIn("data-shows-back", html)

    def test_a_show_that_is_gone_falls_back_to_the_rows(self):
        page, _ = self.render(self.ITEMS, show="Not There")
        self.assertIn("Shows", page.texts)

    def test_cards_say_watched_or_half_watched(self):
        _, html = self.render([
            {"name": "Seen", "aired": "2026-10-23T20:00:00", "genres": ["Sports"], "played": True},
            {"name": "Half", "aired": "2026-10-22T20:00:00", "genres": ["Sports"], "position": 600000000 * 30},
            {"name": "New", "aired": "2026-10-21T20:00:00", "genres": ["Sports"]}])
        self.assertEqual(1, html.count('class="tr-watched"'))          # Sports only (watched: not "recent")
        self.assertEqual(2, html.count('class="tr-progress"'))         # Recently recorded and Sports
        self.assertIn("width:25%", html)

    def test_nothing_recorded(self):
        page, _ = self.render([])
        self.assertTrue(any(t.startswith("No recordings yet") for t in page.texts))


class Names(unittest.TestCase):
    def test_recorded_and_scheduled_in_the_tvs_order(self):
        shell = _function("renderShell")
        self.assertLess(shell.index(">Recorded<"), shell.index(">Scheduled<"))
        self.assertNotIn(">Schedule<", shell)
        self.assertNotIn(">Recordings<", shell)

    def test_genres_are_asked_for(self):
        self.assertRegex(SRC, r"apiGet\('LiveTv/Recordings', \{[^}]*Fields: '[^']*Genres")


class OnAPhone(unittest.TestCase):
    """Two cards a row. A plain 1fr is never narrower than its content, and a card's title doesn't
    wrap: one long title made its column hundreds of pixels wide, off the screen."""

    def test_a_long_title_never_widens_its_column(self):
        css = (INJECT / "tentacle-recordings.css").read_text(encoding="utf-8")
        phone = css[css.index("@media (max-width: 700px)"):]
        self.assertRegex(phone, r"\.tr-grid \{ grid-template-columns: repeat\(2, minmax\(0, 1fr\)\);")


if __name__ == "__main__":
    unittest.main()
