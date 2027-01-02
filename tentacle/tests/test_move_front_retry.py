"""A new download's move to the front of "Downloaded Movies" that fails when
Jellyfin is slow for a moment is tried again a few times (#1274). It used to be
logged and left: the film stayed at the end of its row until the nightly
rebuild (7 of 51 moves in 12 days on a live install).

Run from the tentacle/ directory:  python -m unittest tests.test_move_front_retry
"""
import json
import logging
import unittest
from pathlib import Path
from unittest import mock

import models.database as mdb
from services import smartlists as sl
from tests.test_family import Case

FILM, OLD1, OLD2, NEWER = "f" * 32, "1" * 32, "2" * 32, "9" * 32
PL = "pl-downloaded-movies"


def entry(item_id):
    # An entry id unlike its item id, as Jellyfin 10.9 gives: every move reads the list first.
    return {"Id": item_id, "PlaylistItemId": "e-" + item_id}


class Jellyfin:
    """One playlist. fail: how many moves run out of time; late: such a move
    is still carried out by Jellyfin afterwards."""
    items, fail, late, moves = [], 0, False, []

    def __init__(self, url, key, user_id=""):
        self.user_id = user_id

    def get_playlist_items(self, pid, limit=50000):
        return [dict(e) for e in Jellyfin.items]

    def add_to_playlist(self, pid, ids):
        Jellyfin.items.extend(entry(i) for i in ids)
        return True

    def move_playlist_item(self, pid, entry_id, index):
        Jellyfin.moves.append(entry_id)
        e = next(e for e in Jellyfin.items if e["PlaylistItemId"] == entry_id)
        if Jellyfin.fail:
            Jellyfin.fail -= 1
            if not Jellyfin.late:
                return False
        Jellyfin.items.remove(e)
        Jellyfin.items.insert(index, e)
        return not Jellyfin.late or Jellyfin.fail < 0

    def series_episode_ids(self, series_id):
        return []


class MoveToFrontRetry(Case):
    def setUp(self):
        super().setUp()
        mdb.set_setting(self.db, "smartlists_path", str(self.tmp))
        d = Path(self.tmp) / self.admin.jellyfin_user_id / "Downloaded Movies"
        d.mkdir(parents=True)
        (d / "config.json").write_text(json.dumps({
            "Name": "Downloaded Movies", "Type": "Playlist", "Enabled": True, "MediaTypes": ["Movie"],
            "ExpressionSets": [{"Expressions": [
                {"MemberName": "Tags", "Operator": "Contains", "TargetValue": "Downloaded Movies"}]}],
            "Order": {"SortOptions": [{"SortBy": "DateCreated"}]},
            "UserPlaylists": [{"UserId": self.admin.jellyfin_user_id, "JellyfinPlaylistId": PL}],
        }))
        Jellyfin.items, Jellyfin.fail, Jellyfin.late, Jellyfin.moves = [entry(OLD1), entry(OLD2)], 0, False, []
        self.timers, self.told = [], []
        for p in (mock.patch("services.jellyfin.JellyfinService", Jellyfin),
                  mock.patch("models.database.SessionLocal", self.Session),
                  mock.patch.object(sl, "_start_timer", lambda delay, fn, *a: self.timers.append((delay, fn, a)),
                                    create=True),
                  mock.patch.object(sl, "_notify_jellyfin_plugin",
                                    lambda db, user=None: self.told.append(user and user.id) or {"notified": True})):
            p.start()
            self.addCleanup(p.stop)

    def add(self):
        return sl.add_item_to_matching_playlists(self.db, FILM, ["Downloaded Movies"], "movie",
                                                 jf_item={"Id": FILM})

    def wait(self):
        """Every later try, in turn; their delays."""
        delays = []
        while self.timers:
            delay, fn, args = self.timers.pop(0)
            delays.append(delay)
            fn(*args)
        return delays

    def ids(self):
        return [e["Id"] for e in Jellyfin.items]

    def test_a_move_that_times_out_once_is_tried_again_and_the_film_goes_in_front(self):
        Jellyfin.fail = 1
        self.assertEqual({"added_to": 1}, self.add())
        self.assertEqual(FILM, self.ids()[-1], "still last after the failed move")
        delays = self.wait()
        self.assertEqual(FILM, self.ids()[0], "in front after a later try")
        self.assertEqual([sl.MOVE_RETRY_DELAYS[0]], delays)
        self.assertEqual(["e-" + FILM] * 2, Jellyfin.moves, "only the move is asked again")
        self.assertEqual([self.admin.id], self.told[-1:], "its person's clients hear of it")

    def test_a_move_that_works_is_asked_for_once(self):
        self.add()
        self.assertEqual(FILM, self.ids()[0])
        self.assertEqual(["e-" + FILM], Jellyfin.moves)
        self.assertEqual([], self.timers)

    def test_a_move_jellyfin_carried_out_after_the_timeout_is_not_asked_again(self):
        Jellyfin.fail, Jellyfin.late = 1, True
        self.add()
        self.wait()
        self.assertEqual(FILM, self.ids()[0])
        self.assertEqual(1, len(Jellyfin.moves))

    def test_nothing_is_moved_once_something_newer_went_in_front(self):
        Jellyfin.fail = 1
        self.add()
        Jellyfin.items.insert(0, entry(NEWER))
        self.wait()
        self.assertEqual([NEWER, OLD1, OLD2, FILM], self.ids())
        self.assertEqual(1, len(Jellyfin.moves))

    def test_a_film_gone_from_the_list_is_left(self):
        Jellyfin.fail = 1
        self.add()
        Jellyfin.items = [entry(OLD1), entry(OLD2)]
        self.wait()
        self.assertEqual(1, len(Jellyfin.moves))

    def test_it_stops_after_a_few_tries(self):
        Jellyfin.fail = 99
        self.add()
        delays = self.wait()
        self.assertEqual(4, len(Jellyfin.moves), "the first move and three later tries")
        self.assertEqual(list(sl.MOVE_RETRY_DELAYS), delays)
        self.assertEqual(FILM, self.ids()[-1])
        self.assertEqual([], self.told[1:], "nobody told of a change that didn't happen")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
