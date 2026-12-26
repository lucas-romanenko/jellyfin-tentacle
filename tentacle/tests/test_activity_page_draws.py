"""The dashboard's Activity tab draws every kind of card.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Since #1099 the Recently Downloaded cards read a variable that only exists in
the Searching cards, so one title downloaded in the last 24 hours made
renderActivity() throw and the whole tab stayed on "Loading…". The other tests
run single helpers; this one runs renderActivity() itself, section by section.
"""
import json
import unittest

from dashboard_js import HAVE_NODE, functions, missing_text, render

HELPERS = ["escapeAttr", "escapeJS", "renderActivity", "_actTitle", "_actOpenAttrs", "_actFor", "_actKey",
           "_actSearchingLine", "_activityWaited", "_watchOk", "watchButtons", "_airDay"]
STUBS = """
const _actArmed = {}, _actBusy = {}; let _activityData = null;
function _activityPoster() { return ''; }
function _activityCardOpen() {}
function _morphInto(el, html) { el.innerHTML = html; }
"""
SHOW = {"media_type": "series", "title": "Lost", "tmdb_id": 4607, "tvdb_id": 73739, "year": "2004"}
FILM = {"media_type": "movie", "title": "Heat", "tmdb_id": 949, "year": "1995"}
SECTIONS = {
    "downloads": ([{**SHOW, "episode": "S01E02", "progress": 40, "status": "downloading", "queue_id": 1},
                   {**FILM, "progress": 10, "status": "queued", "queue_id": 2}],
                  ["Lost · S01E02", "Heat", "Downloading"]),
    "searching": ([{**SHOW, "episode": "S01E01", "episodes_on_disk": 1}, FILM],
                  ["Lost · Missing S01E01 · 1 downloaded", "Heat", "Searching"]),
    "recently_downloaded": ([{**SHOW, "episode": "S01E02", "hours_remaining": 23},
                             {**FILM, "hours_remaining": 5}, {**SHOW, "title": "Bones", "episode": ""}],
                            ["Lost · S01E02", "Heat", "Bones", "Ready to watch", "23h left", "Recently Downloaded"]),
    "coming_up": ([{**SHOW, "episode": "S01E03", "episode_title": "Tabula Rasa",
                    "air_date_utc": "2026-12-27T01:00:00Z"}], ["Lost · S01E03", "Tabula Rasa"]),
    "unreleased": ([{**FILM, "release_date": "2099-01-01"}], ["Heat", "Upcoming Releases"]),
}


@unittest.skipUnless(HAVE_NODE, "node not installed")
class ActivityPageDraws(unittest.TestCase):
    def draw(self, data):
        written = render(STUBS + functions("pages.js", HELPERS), "",
                         f"renderActivity({json.dumps(data)})")
        return written["activity-content"]

    def test_each_section_by_itself(self):
        for name, (items, expected) in SECTIONS.items():
            with self.subTest(name):
                self.assertEqual([], missing_text(expected, self.draw({name: items})))

    def test_all_of_them_together(self):
        html = self.draw({name: items for name, (items, _) in SECTIONS.items()})
        self.assertEqual([], missing_text([t for _, ts in SECTIONS.values() for t in ts], html))

    def test_a_finished_episode_is_not_called_missing(self):
        [html] = self.draw({"recently_downloaded": SECTIONS["recently_downloaded"][0]})
        self.assertNotIn("Missing", html)

    def test_not_found_yet_has_its_own_section(self):
        # #907: flagged inside "searching", drawn apart, with a plain choice.
        nf = {"line": "Searched 4 times over 5 days. Nobody has uploaded it yet.", "checks": 4, "days": 5}
        [html] = self.draw({"searching": [FILM, {**FILM, "title": "Rare", "tmdb_id": 5, "not_found": nf}]})
        self.assertEqual([], missing_text(["Searching", "Not found yet", "Nobody has uploaded it yet",
                                           "Cancel request", "keeps looking"], [html]))
        self.assertLess(html.index("Heat"), html.index("Not found yet"))
        self.assertLess(html.index("Not found yet"), html.index("Rare"))

    def test_only_not_found_titles_draw_no_empty_searching(self):
        nf = {"line": "Searched twice over 3 days. Nobody has uploaded it yet.", "checks": 2, "days": 3}
        [html] = self.draw({"searching": [{**FILM, "not_found": nf}]})
        self.assertNotIn(">Searching<", html)
        self.assertIn("Not found yet", html)

    def test_nothing_at_all(self):
        self.assertEqual([], missing_text(["No active downloads"], self.draw({})))


if __name__ == "__main__":
    unittest.main()
