"""Catch-up in Jellyfin Web's Live TV (#867, tentacle-plugin/Inject/tentacle-livetv.js):
which programmes offer a replay, the replay list by day, where a read
starts, the channel mark, and the replay player's shape.

Run from the tentacle/ directory:  python -m unittest tests.test_catchup_web
"""
import json
import unittest

from inject_js import HAVE_NODE, INJECT, Page
from test_livetv_web_parity import CSS, JS, run

DAY = 86400000


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class Choices(unittest.TestCase):
    now = 10 * DAY

    def choices(self, s, e, days, info=None, manage=False):
        return run("return T.programmeChoices({ s: %d, e: %d }, %s, %s, %d, %d);"
                   % (s, e, json.dumps(info or {}), "true" if manage else "false", self.now, days))

    def test_on_now_offers_start_from_beginning(self):
        self.assertEqual(["watch", "restart", "details"], self.choices(self.now - 600000, self.now + 600000, 3))

    def test_only_on_channels_with_catchup_and_a_minute_in(self):
        self.assertEqual(["watch", "details"], self.choices(self.now - 600000, self.now + 600000, 0))
        self.assertEqual(["watch", "details"], self.choices(self.now - 30000, self.now + 600000, 3))

    def test_an_aired_programme_plays_from_the_start(self):
        self.assertEqual(["replay", "tune", "details"], self.choices(self.now - 7200000, self.now - 3600000, 1))
        # older than the archive: as before
        self.assertEqual(["tune", "details"], self.choices(self.now - 3 * DAY, self.now - 3 * DAY + 3600000, 1))

    def test_record_choices_unchanged(self):
        self.assertEqual(["watch", "restart", "record", "recordSeries", "details"],
                         self.choices(self.now - 600000, self.now + 600000, 3, manage=True))

    def test_without_days_the_old_signature_still_works(self):
        out = run("return T.programmeChoices({ s: 900000, e: 1100000 }, {}, false, 1000000);")
        self.assertEqual(["watch", "details"], out)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class ListAndPositions(unittest.TestCase):
    def test_programmes_grouped_by_day_newest_first(self):
        out = run("""
          var now = new Date(2026, 11, 26, 20, 0).getTime();
          var t = function (d, h) { return new Date(2026, 11, d, h, 0).getTime() / 1000; };
          var progs = [{ start: t(26, 19), title: 'A' }, { start: t(26, 9), title: 'B' },
                       { start: t(25, 22), title: 'C' }, { start: t(23, 8), title: 'D' }];
          return T.replayDays(progs, now).map(function (d) { return [d.label, d.items.map(function (p) { return p.title; })]; });
        """)
        self.assertEqual(out[0], ["Today", ["A", "B"]])
        self.assertEqual(out[1], ["Yesterday", ["C"]])
        self.assertEqual(out[2][1], ["D"])
        self.assertNotIn(out[2][0], ("Today", "Yesterday"))

    def test_a_read_starts_on_a_minute_inside_programme_archive_and_live_edge(self):
        out = run("""
          var r = { start: 6000, end: 9600, oldest: 1000 };
          var now = 9000 * 1000;
          return [T.clampAt(r, 7265, now), T.clampAt(r, 100, now), T.clampAt(r, 99999, now),
                  T.clampAt({ start: 500, end: 3000, oldest: 1000 }, 0, now)];
        """)
        self.assertEqual(out, [7260, 6000, 8940, 1020])

    def test_channel_mark(self):
        html = run("""
          T.CU.days = { abc: 3 };
          return [T.chanCell({ id: 'a-b-c', name: 'Sports', number: '12' }),
                  T.chanCell({ id: 'zzz', name: 'News', number: '13' })];
        """)
        marked = Page(html[0])
        self.assertIn("↺", marked.text)
        self.assertIn("Can replay up to 3 days (open the channel’s menu)", marked.attrs("title"))
        self.assertNotIn("↺", Page(html[1]).text)


class Shape(unittest.TestCase):
    """What the player is made of (checked in a browser by the job's checks)."""

    def test_replay_plays_from_the_plugin_and_reopens_to_seek(self):
        self.assertIn("'TentacleDiscover/CatchUp/' + r.id + '/Web', { at: at }", JS)
        self.assertIn("api().getUrl('TentacleDiscover/CatchUp')", JS)
        self.assertIn("replay: true", JS)

    def test_words(self):
        for words in ("Start from beginning", "Play from the start", "Replay earlier programmes",
                      "Watch live", "Nothing to replay yet"):
            self.assertIn(words, JS)
        for hidden in ("catch-up", "Catch-up", "archive", "timeshift"):
            ui = [line for line in JS.splitlines() if hidden in line and "'" in line and "//" not in line]
            self.assertEqual(ui, [], hidden)

    def test_css_for_the_player(self):
        for sel in ("#tentacleReplay", ".rp-bar", ".tg-cu", ".tmenu-group", "body.tentacle-replay-active .skinHeader"):
            self.assertIn(sel, CSS)

    def test_a_replay_never_jumps_to_a_live_edge(self):
        body = JS[JS.index("LivePicture.prototype.keepLive"):JS.index("LivePicture.prototype.ahead")]
        self.assertLess(body.index("if (this.opts.replay)"), body.index("end - v.currentTime > 4"))


if __name__ == "__main__":
    unittest.main()
