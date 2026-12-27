"""A playlist rebuilt in a new order keeps none of its old entries at the top.

Jellyfin refreshes a playlist after every removal: it reads playlist.xml and
puts what it finds there in front of the entries the playlist has by then. On
a list that takes several removals a refresh that began before the last ones
brought those entries back, and the re-add skipped them as already there:
"Downloaded TV" began with 330 old episodes, the newest download after them.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_playlist_clear_stays_clear.py"
"""
import unittest
from unittest import mock

import services.smartlists as sl
from services.jellyfin import REMOVE_CHUNK_SIZE


class Jellyfin:
    """A playlist with Jellyfin's late merge. `back`: for each request after the
    clear, how many of the entries removed last are back in front by then."""

    def __init__(self, entries, back=(), unread=()):
        self.playlist, self.back, self.unread = list(entries), list(back), set(unread)
        self.first, self.looks = list(entries), 0

    def remove_from_playlist(self, playlist_id, entry_ids):
        gone = set(entry_ids)
        self.playlist = [e for e in self.playlist if e["PlaylistItemId"] not in gone]
        return True

    def get_playlist_items(self, playlist_id, limit=50000):
        self.looks += 1
        if self.looks in self.unread:
            return None
        self.late_refresh()
        return list(self.playlist)

    def late_refresh(self):
        n = self.back.pop(0) if self.back else 0
        back = self.first[-n:] if n else []
        self.playlist = back + [e for e in self.playlist if e not in back]

    def add_to_playlist(self, playlist_id, ids):
        self.late_refresh()
        have = {e["Id"] for e in self.playlist}
        for i in ids:       # a show becomes its episodes; what is there keeps its place
            new = [episode(i, n) for n in range(100)] if i.startswith("show") else [{"Id": i, "PlaylistItemId": i, "Type": "Movie"}]
            self.playlist += [e for e in new if e["Id"] not in have]
        return True


def episode(show, n):
    return {"Id": f"{show}-{n}", "PlaylistItemId": f"{show}-{n}", "Type": "Episode", "SeriesId": show}


def shows(entries):
    out = []
    for e in entries:
        if not out or out[-1] != e["SeriesId"]:
            out.append(e["SeriesId"])
    return out


class TheClear(unittest.TestCase):
    def setUp(self):
        self.slept = []
        p = mock.patch.object(sl.time, "sleep", self.slept.append)
        p.start()
        self.addCleanup(p.stop)

    def rebuild(self, back=(), unread=(), names=("show1", "show2", "show3", "show4")):
        old = [episode(s, n) for s in names for n in range(100)]
        self.jf = Jellyfin(old, back, unread)
        self.stats = {"updated": 0, "processed": 0, "item_counts": {}}
        sl._update_episode_playlist(self.jf, "pl", "Downloaded TV", list(reversed(names)), old, self.stats)
        return shows(self.jf.playlist)

    NEW = ["show4", "show3", "show2", "show1"]

    def test_the_last_entries_come_back_once(self):
        self.assertEqual(self.NEW, self.rebuild(back=[150]))
        self.assertEqual(400, len(self.jf.playlist))
        self.assertNotIn("errors", self.stats)

    def test_they_come_back_after_a_look_that_found_it_empty(self):
        self.assertEqual(self.NEW, self.rebuild(back=[0, 40, 0, 10]))

    def test_a_look_without_an_answer_is_not_an_empty_list(self):
        self.assertEqual(self.NEW, self.rebuild(back=[0, 150], unread=[1]))

    def test_nothing_comes_back(self):
        self.assertEqual(self.NEW, self.rebuild())
        self.assertEqual((2, 2 * sl.CLEAR_WAIT_SECONDS), (self.jf.looks, sum(self.slept)))

    def test_a_list_that_never_stays_empty_is_filled_again_and_counted(self):
        self.rebuild(back=[5] * 1000)
        self.assertEqual(400, len(self.jf.playlist))
        self.assertEqual((sl.CLEAR_MAX_LOOKS, 1), (self.jf.looks, self.stats["errors"]))

    def test_no_wait_for_a_list_that_goes_in_one_removal(self):
        self.assertLessEqual(100, REMOVE_CHUNK_SIZE)
        old = [{"Id": f"m{n}", "PlaylistItemId": f"m{n}", "Type": "Movie"} for n in range(100)]
        jf = Jellyfin(old)
        self.assertTrue(sl._clear_playlist(jf, "pl", "Films", [e["Id"] for e in old]))
        self.assertEqual((0, []), (jf.looks, self.slept))


if __name__ == "__main__":
    unittest.main()
