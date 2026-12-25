"""A download added to a "Recently added" list: the list is read once, not twice.

Jellyfin takes 2 s to list a playlist of 5,000 episodes. The add read it before
and after, the second time only for the entry id of what it had just added.
That id is the item's own.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import random
import shutil
import unittest

import tests.test_new_download_requester_first as base
from services import smartlists as sl

SHOW = base.SHOW


def entry(i, show=None, list_id=None):
    return {"Id": i, "SeriesId": show, "PlaylistItemId": list_id or i}


class Jellyfin:
    """One playlist, with Jellyfin's own add (a show = its episodes not there yet) and move."""
    items, episodes, reads, own_ids = [], {}, 0, False

    def __init__(self, url="", key="", user_id=""):
        self.user_id = user_id

    def get_playlist_items(self, pid, limit=50000):
        Jellyfin.reads += 1
        return [dict(i) for i in Jellyfin.items]

    def series_episode_ids(self, sid):
        eps = Jellyfin.episodes.get(sid)
        return None if eps is None else list(eps)

    def add_to_playlist(self, pid, ids):
        there = {i["Id"] for i in Jellyfin.items}
        for sid in ids:
            for e in Jellyfin.episodes.get(sid) or [sid]:
                if e not in there:
                    Jellyfin.items.append(entry(e, sid if e != sid else None, "x" + e if Jellyfin.own_ids else None))
        return True

    def move_playlist_item(self, pid, item, index):
        at = next((n for n, i in enumerate(Jellyfin.items) if i["PlaylistItemId"] == item), None)
        if at is None:
            return False
        Jellyfin.items.insert(index, Jellyfin.items.pop(at))
        return True


class ReadsOnce(base.RequesterFirst):
    def setUp(self):
        super().setUp()
        p = base.mock.patch("services.jellyfin.JellyfinService", Jellyfin)
        p.start()
        self.addCleanup(p.stop)
        for u in (self.admin, self.ann):
            self.db.delete(u)
        self.db.commit()
        # one person, one list
        shutil.rmtree(base.Path(self.tmp) / self.ben.jellyfin_user_id / "Recently Added TV")

    def land(self, items, episodes, own_ids=False):
        Jellyfin.items, Jellyfin.episodes, Jellyfin.reads, Jellyfin.own_ids = list(items), episodes, 0, own_ids
        self.assertEqual({"added_to": 1}, self.add())
        return [i["Id"] for i in Jellyfin.items]

    OTHER = [entry("a1", "a"), entry("a2", "a")]
    HERE = [entry("s1", SHOW), entry("s2", SHOW)]

    def test_the_new_episode_is_in_front_after_one_read(self):
        self.assertEqual(["s3", "a1", "a2", "s1", "s2"],
                         self.land(self.OTHER + self.HERE, {SHOW: ["s1", "s2", "s3"]}))
        self.assertEqual(1, Jellyfin.reads)

    def test_a_new_show_too(self):
        self.assertEqual(["s2", "a1", "a2", "s1"], self.land(self.OTHER, {SHOW: ["s1", "s2"]}))
        self.assertEqual(1, Jellyfin.reads)

    def test_nothing_new_moves_the_last_episode_that_was_there(self):
        self.assertEqual(["s2", "a1", "a2", "s1"], self.land(self.OTHER + self.HERE, {SHOW: ["s1", "s2"]}))
        self.assertEqual(1, Jellyfin.reads)

    def test_other_entry_ids_are_read_from_the_list_as_before(self):
        self.assertEqual(["s1", "xa"], self.land([entry("xa", "a", "list-1")], {SHOW: ["s1"]}, own_ids=True))
        self.assertEqual(2, Jellyfin.reads)

    def test_an_id_the_list_does_not_know_is_read_from_it_as_before(self):
        # the ids matched so far, the new one doesn't: the move says no
        self.assertEqual(["s1", "a1", "a2"], self.land(self.OTHER, {SHOW: ["s1"]}, own_ids=True))
        self.assertEqual(2, Jellyfin.reads)

    def test_the_same_list_as_with_two_reads(self):
        for seed in range(300):
            r = random.Random(seed)
            shows = {s: [f"{s}{n}" for n in range(r.randint(1, 6))] for s in ("a", "b", SHOW)}
            items = [entry(e, s) for s, eps in shows.items() for e in eps if r.random() < .6]
            r.shuffle(items)
            with self.subTest(seed=seed):
                one = self.land(items, shows)
                with base.mock.patch.object(sl, "_new_entry", lambda *a: None):
                    self.assertEqual(self.land(items, shows), one)


for name in [n for n in dir(base.RequesterFirst) if n.startswith("test_")]:
    setattr(ReadsOnce, name, None)
if __name__ == "__main__":
    unittest.main()
