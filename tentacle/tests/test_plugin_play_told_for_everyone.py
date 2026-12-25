"""Tentacle is told about every play, whether or not anyone chose subtitle languages.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Source-level: the repository has no C# test project.

The plugin's POST /api/subtitles/playing is the only thing that has a season's
intros and credits found (services/segments.on_play) and its next episodes'
subtitles got ready. SubtitleMenuFilter sent it after "nobody chose languages:
leave the menu", so since the menu follows `menu_languages` (#1017), empty on
every install where nobody chose, no play was told and Skip intro never came.
Also: a Tentacle that doesn't answer costs one 4 s wait, not one per details
page and play.
"""
import re
import unittest
from pathlib import Path

SERVICES = Path(__file__).resolve().parents[2] / "tentacle-plugin" / "Services"


def _code(name: str) -> str:
    return re.sub(r"//[^\n]*", "", (SERVICES / name).read_text(encoding="utf-8"))


class EveryPlayIsTold(unittest.TestCase):
    def setUp(self):
        src = _code("SubtitleMenuFilter.cs")
        self.act = src[src.index("public async Task OnActionExecutionAsync("):src.index("private void TellPlaying(")]
        self.tell = src[src.index("private void TellPlaying("):src.index("public static int Filter(")]

    def test_told_before_the_languages_are_looked_at(self):
        self.assertLess(self.act.index("TellPlaying("), self.act.index("WatchPrefs.ForAsync("),
                        "a person who never chose languages is never told about: no Skip intro")
        self.assertLess(self.act.index("TellPlaying("), self.act.index("Languages.Count == 0"))

    def test_only_a_play_tells(self):
        self.assertRegex(self.act, r"if \(playback &&[^{]*\)\s*\{\s*TellPlaying\(")

    def test_a_play_that_did_not_reach_tentacle_is_told_again(self):
        failed = self.tell[self.tell.index("catch (Exception ex)"):]
        self.assertIn("ToldPlaying.TryRemove(key", failed)


class OneWaitWhileTentacleIsAway(unittest.TestCase):
    def test_not_asked_again_at_once(self):
        src = _code("WatchPrefs.cs")
        ask = src[src.index("public static async Task<Prefs?> ForAsync("):src.index("public static Prefs? Parse(")]
        self.assertLess(ask.index("_retryAfterTicks"), ask.index("GetSecuredStringAsync("))
        self.assertIn("RetryAfterFailure", ask[ask.index("catch (Exception)"):])


if __name__ == "__main__":
    unittest.main()
