"""A show's Searching card on the dashboard says which episode is missing and how many arrived (#260).

Run from the tentacle/ directory:  python -m unittest discover -s tests

Two episodes asked for, one arrived: the card read "Lost · S01E01" before and after, so
somebody waiting concluded nothing had come. Runs the real _actSearchingLine() under node.
"""
import unittest

from dashboard_js import HAVE_NODE, functions, node


@unittest.skipUnless(HAVE_NODE, "node not installed")
class SearchingLineTests(unittest.TestCase):
    def run_line(self, item):
        return node(functions("pages.js", ["_actSearchingLine"])
                    + f"\nconsole.log(JSON.stringify(_actSearchingLine({item})));")

    def test_show_with_an_episode_on_disk_says_both(self):
        self.assertEqual(self.run_line("{media_type:'series', episode:'S01E01', episodes_on_disk:1}"),
                         "Missing S01E01 · 1 downloaded")

    def test_show_with_nothing_on_disk_says_only_what_is_missing(self):
        self.assertEqual(self.run_line("{media_type:'series', episode:'S01E03 +2', episodes_on_disk:0}"),
                         "Missing S01E03 +2")
        self.assertEqual(self.run_line("{media_type:'series', episode:'S01E03'}"), "Missing S01E03")

    def test_movies_stay_as_they_are(self):
        self.assertEqual(self.run_line("{media_type:'movie', year:'1995'}"), "")


if __name__ == "__main__":
    unittest.main()
