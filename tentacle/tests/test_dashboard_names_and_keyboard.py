"""Dashboard: settings fields have a name, and a title opens with the keyboard.

- Settings, Notifications, Sources: the text above a field was a plain <div>,
  so a screen reader said "edit text" for each of them.
- Library, Discover and Music cards opened on a click only: Tab skipped them.
- Home rows could only be moved by dragging.

Run from the tentacle/ directory:  python -m unittest tests.test_dashboard_names_and_keyboard
"""
import re
import unittest
from pathlib import Path

from dashboard_js import DOM_STUB, HAVE_NODE, functions, node

STATIC = Path(__file__).resolve().parents[1] / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")


class Names(unittest.TestCase):
    def test_settings_fields_have_a_label(self):
        ids = ["jellyfin_url", "jellyfin_api_key", "radarr_url", "radarr_api_key", "sonarr_url", "sonarr_api_key",
               "recently_added_days", "tmdb_match_threshold", "pushover_app_token", "pushover_user_key", "yt-url"]
        self.assertEqual([i for i in ids if f'<label class="form-label" for="{i}"' not in HTML], [])

    def test_every_label_points_at_a_field(self):
        for i in re.findall(r'<label class="form-label" for="([\w-]+)"', HTML):
            self.assertEqual(HTML.count(f'id="{i}"'), 1, i)

    def test_cards_open_with_the_keyboard(self):
        for f in ("pages.js", "music.js"):
            src = (STATIC / "js" / f).read_text(encoding="utf-8")
            for tag in re.findall(r'<div class="lib-card-title"[^`]*?title=', src):
                self.assertIn('tabindex="0"', tag)
                self.assertIn("onkeydown", tag)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class MoveRows(unittest.TestCase):
    def test_arrow_down_on_the_grip_moves_the_row(self):
        out = node(DOM_STUB + functions("pages.js", ["makeSortable"]) + """
          const moved = [], on = {};
          const grips = [0, 1].map(i => ({ closest: s => s === '.row-grip' ? grips[i] : rows[i], focus() { moved.push('focus' + i); } }));
          const rows = grips.map(g => ({ querySelector: () => g }));
          const list = { addEventListener: (n, f) => { on[n] = f; }, querySelectorAll: () => rows };
          makeSortable(list, '.home-row-item', (a, b) => moved.push([a, b]));
          const press = (key, i) => on.keydown && on.keydown({ key, target: grips[i], preventDefault() {} });
          press('ArrowDown', 0); press('ArrowUp', 0); press('ArrowDown', 1); press('a', 0);
          process.stdout.write(JSON.stringify(moved));""")
        self.assertEqual(out, [[0, 1], "focus1"])


if __name__ == "__main__":
    unittest.main()
