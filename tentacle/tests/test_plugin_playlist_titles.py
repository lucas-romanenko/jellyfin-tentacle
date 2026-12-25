"""A TV row on Home must not read every episode of its playlist.

A TV playlist holds every episode; the row shows one card per show. The plugin
read each entry with its season, show and folders to check access: 17,782
entries took 5.7 s for one row on a live install's library, and a whole home
page 21 s whenever its rows were not in the 5-minute cache. PlaylistTitles
reads one episode per show, and a show's other episodes only when the person
may not see that one. The show of an episode is remembered until Jellyfin says
the episode changed or went.

There is no C# test host here, so this reads the source for the rules that
keep the answer the same as reading every entry.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import re
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "tentacle-plugin"


class PlaylistTitles(unittest.TestCase):
    def setUp(self):
        path = PLUGIN / "Services" / "PlaylistTitles.cs"
        self.assertTrue(path.is_file(), "every episode of a TV playlist is read for its row")
        self.src = path.read_text(encoding="utf-8")
        self.read = self.src[self.src.index("List<BaseItem> Read("):self.src.index("void Learn(")]

    def test_a_shows_other_episodes_wait(self):
        self.assertIn("_showOf.TryGetValue(id, out var show) && !firstOf.TryAdd(show, id)", self.read)
        self.assertRegex(self.read, r"waiting\.Add\(\(show, entry\)\)")
        self.assertIn("VisibleEntries(first, user)", self.read)

    def test_they_are_read_when_the_first_one_is_hidden_from_this_person(self):
        self.assertIn("!seen.Contains(firstOf[w.Show])", self.read)
        self.assertIn("VisibleEntries(again, user)", self.read)
        # ... and the row keeps the playlist's order then.
        again = self.read[self.read.index("VisibleEntries(again, user)"):]
        self.assertRegex(again, r"OrderBy\(i => place\.")

    def test_nothing_about_a_person_is_remembered(self):
        # One map for everybody: only which show an episode belongs to.
        fields = re.findall(r"static readonly [^;]*?(_\w+) = new\(\);", self.src)
        self.assertEqual(fields, ["_showOf"])
        learn = self.src[self.src.index("void Learn("):]
        learn = learn[:learn.index("/// <summary>")]
        self.assertNotIn("user", learn.lower().replace("enableuserdata", ""))

    def test_a_changed_or_removed_episode_is_forgotten(self):
        for event in ("ItemUpdated", "ItemRemoved"):
            self.assertIn(f"_libraryManager.{event} += Forget;", self.src)
            self.assertIn(f"_libraryManager.{event} -= Forget;", self.src)
        self.assertRegex(self.src, r"void Forget\([^)]*\) => _showOf\.TryRemove\(e\.Item\.Id, out _\);")
        reg = (PLUGIN / "PluginServiceRegistrator.cs").read_text(encoding="utf-8")
        self.assertIn("AddSingleton<IHostedService, PlaylistTitles>()", reg)

    def test_shows_are_learned_many_at_a_time(self):
        self.assertIn(".Chunk(LearnAtOnce)", self.src)
        self.assertIn("ItemIds = ids", self.src)


if __name__ == "__main__":
    unittest.main()
