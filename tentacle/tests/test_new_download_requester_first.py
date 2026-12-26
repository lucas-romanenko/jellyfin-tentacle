"""A new download reaches Home one person at a time: whoever asked for it
first, and each person's clients are told when their own playlists are done.
Everyone used to be told once, after the last person's playlist: on a live
install 44 s after the requester's own row was right.

Run from the tentacle/ directory:  python -m unittest tests.test_new_download_requester_first
"""
import json
import logging
import unittest
from pathlib import Path
from unittest import mock

import models.database as mdb
from services import smartlists as sl
from tests.test_family import Case

SHOW, EP = "5" * 32, "e" * 32


class Playlists:
    """Jellyfin's playlists; every write and every message in one log."""
    log, broken, sees_none, no_episodes = [], (), (), False

    def __init__(self, url, key, user_id=""):
        self.user_id = user_id
        self.items = {}

    def get_playlist_items(self, pid, limit=50000):
        return None if self.user_id in Playlists.broken else list(self.items.get(pid, []))

    def add_to_playlist(self, pid, ids):
        self.items.setdefault(pid, []).append({"Id": EP, "SeriesId": ids[0], "PlaylistItemId": "p1"})
        Playlists.log.append(("added", self.user_id))
        return True

    def move_playlist_item(self, pid, item, index):
        return True

    def series_episode_ids(self, series_id):
        return [] if self.user_id in Playlists.sees_none or Playlists.no_episodes else [EP]


class RequesterFirst(Case):
    def setUp(self):
        super().setUp()
        mdb.set_setting(self.db, "smartlists_path", str(self.tmp))
        self.db.add(mdb.Series(tmdb_id=77, title="Show", source="sonarr", jellyfin_item_id=SHOW))
        self.db.add(mdb.DownloadRequest(user_id=self.ben.id, tmdb_id=77, media_type="series"))
        self.db.commit()
        for u in (self.admin, self.ann, self.ben):
            for name in ("Downloaded TV", "Recently Added TV"):
                d = Path(self.tmp) / u.jellyfin_user_id / name
                d.mkdir(parents=True)
                (d / "config.json").write_text(json.dumps({
                    "Name": name, "Type": "Playlist", "Enabled": True, "MediaTypes": ["Series"],
                    "ExpressionSets": [{"Expressions": [
                        {"MemberName": "Tags", "Operator": "Contains", "TargetValue": name}]}],
                    "Order": {"SortOptions": [{"SortBy": "DateCreated"}]},
                    "UserPlaylists": [{"UserId": u.jellyfin_user_id, "JellyfinPlaylistId": name + u.jellyfin_user_id}],
                }))
        Playlists.log, Playlists.broken, Playlists.sees_none, Playlists.no_episodes = [], (), (), False
        self.answers = True

        def told(db, user=None):
            Playlists.log.append(("told", user.jellyfin_user_id if user else "everyone"))
            return {"notified": self.answers}
        for p in (mock.patch("services.jellyfin.JellyfinService", Playlists),
                  mock.patch.object(sl, "_notify_jellyfin_plugin", told)):
            p.start()
            self.addCleanup(p.stop)

    def add(self, item=SHOW):
        return sl.add_item_to_matching_playlists(self.db, item, ["Downloaded TV", "Recently Added TV"],
                                                 "series", jf_item={"Id": item})

    def people(self):
        return [who for what, who in Playlists.log if what == "told"]

    def test_the_requester_is_done_and_told_before_the_next_person_is_begun(self):
        self.assertEqual({"added_to": 6}, self.add())
        ben, admin, ann = (u.jellyfin_user_id for u in (self.ben, self.admin, self.ann))
        self.assertEqual([("added", ben), ("added", ben), ("told", ben),
                          ("added", admin), ("added", admin), ("told", admin),
                          ("added", ann), ("added", ann), ("told", ann)], Playlists.log)

    def test_nobody_asked_keeps_the_order(self):
        self.db.query(mdb.DownloadRequest).delete()
        self.db.commit()
        self.add()
        self.assertEqual([u.jellyfin_user_id for u in (self.admin, self.ann, self.ben)], self.people())

    def test_a_person_whose_playlists_did_not_change_is_not_told(self):
        Playlists.broken = (self.ann.jellyfin_user_id,)
        self.assertEqual({"added_to": 4, "again": True}, self.add(), "the unread ones are still to do")
        self.assertNotIn(self.ann.jellyfin_user_id, self.people())

    # A show Jellyfin has just read can be without episodes for a moment: it adds
    # none, answers "fine", and the log said "added to 3 playlists" for a show in
    # none of them.
    def test_a_show_without_episodes_yet_is_not_called_added(self):
        Playlists.no_episodes = True
        self.assertEqual({"added_to": 0, "no_episodes": True, "again": True}, self.add())
        self.assertEqual([], Playlists.log)

    def test_a_person_who_may_not_see_the_show_is_not_counted(self):
        Playlists.sees_none = (self.ann.jellyfin_user_id,)
        self.assertEqual({"added_to": 4}, self.add(), "and it isn't tried again for them")

    def test_all_who_list_it_may_not_see_it(self):
        Playlists.sees_none = tuple(u.jellyfin_user_id for u in (self.admin, self.ann, self.ben))
        self.assertEqual({"added_to": 0}, self.add())

    def test_a_plugin_that_does_not_answer_is_asked_once(self):
        self.answers = False
        self.assertEqual({"added_to": 6}, self.add())
        self.assertEqual(1, len(self.people()))

    def test_the_playlist_version_moves_before_each_message(self):
        seen = []
        with mock.patch.object(sl, "_notify_jellyfin_plugin",
                               lambda db, user=None: seen.append(sl.get_playlist_version()) or {"notified": True}):
            before = sl.get_playlist_version()
            self.add()
        self.assertEqual([before + 1, before + 2, before + 3], seen)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
