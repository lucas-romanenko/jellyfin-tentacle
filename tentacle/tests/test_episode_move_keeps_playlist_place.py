"""An episode whose file moves keeps its place in people's own playlists (#1016).

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_episode_move_keeps_playlist_place.py

One folder per season (#995) and parking a stream beside its download (#889)
move an episode's file, so Jellyfin makes a new item for it. Users' played
state, resume point and favourite were carried to the new item; its place in
a person's playlist wasn't, so the episode dropped out of the playlist.

- The new item goes into the person's playlist where the old one was.
- An episode nobody has watched but that sits in a playlist is carried too.
- Tentacle's own playlists are left alone (its refresh rebuilds them).
- Done twice, the playlist still holds the episode once.
"""
import unittest
from unittest import mock

import test_one_series as one
from test_one_series import TMDB, VOD_NAME, _Resp


class EpisodeMoveKeepsPlaylistPlace(one.WatchedStateFollows):
    def setUp(self):
        super().setUp()
        base = self.JF
        lists = {}          # playlist id -> {"owner", "entries": [item ids], "tentacle"}
        moves = []

        class JF(base):
            def get(self, url, params=None, timeout=None):
                path = url.split("http://jf", 1)[1]
                params = params or {}
                if path == "/Items" and params.get("IncludeItemTypes") == "Playlist":
                    rows = [{"Id": pid, "Type": "Playlist", "ChildCount": len(p["entries"]),
                             "ProviderIds": {"Tentacle": "managed"} if p["tentacle"] else {}}
                            for pid, p in lists.items() if p["owner"] == params.get("UserId")]
                    return _Resp(200, {"Items": rows, "TotalRecordCount": len(rows)})
                if path.startswith("/Playlists/") and path.endswith("/Items"):
                    p = lists[path.split("/")[2]]
                    if p["owner"] != params.get("UserId"):
                        return _Resp(404)
                    known = {i["Id"] for i in self.items}
                    rows = [{"Id": i, "PlaylistItemId": f"pi-{i}"} for i in p["entries"] if i in known]
                    return _Resp(200, {"Items": rows, "TotalRecordCount": len(rows)})
                return super().get(url, params, timeout)

            def post(self, url, params=None, json=None, timeout=None):
                path = url.split("http://jf", 1)[1]
                params = params or {}
                if path.startswith("/Playlists/") and path.endswith("/Items"):
                    p = lists[path.split("/")[2]]
                    if p["owner"] != params.get("UserId"):
                        return _Resp(403)
                    p["entries"].extend(params["Ids"].split(","))
                    return _Resp(204)
                if path.startswith("/Tentacle/Playlists/") and "/Move/" in path:
                    parts = path.split("/")
                    pid, entry, index = parts[3], parts[5], int(parts[7])
                    p = lists[pid]
                    known = {i["Id"] for i in self.items}
                    live = [i for i in p["entries"] if i in known]
                    item = entry[len("pi-"):]
                    live.remove(item)
                    live.insert(index, item)
                    p["entries"] = live
                    moves.append((pid, item, index))
                    return _Resp(204)
                return super().post(url, params, json, timeout)

        mock.patch("services.jellyfin.JellyfinService", JF).start()
        self.lists, self.moves = lists, moves

    def test_a_moved_episode_keeps_its_place_in_a_persons_playlist(self):
        from services import duplicates as dup_service
        self.vod_copy()
        self.download(folder=self.vod, eps=(1,))
        self.sonarr_show(f"/data/vod/Series/{VOD_NAME}", files=1)
        jv = f"/data/media/vod/Series/{VOD_NAME}"
        mkv = f"{jv}/Season 5/Special.Forces.Worlds.Toughest.Test.S05E01.1080p.WEB.h264-EDITH.mkv"
        others = [{"Id": "x", "Type": "Movie", "Path": "/m/x.mkv"}, {"Id": "y", "Type": "Movie", "Path": "/m/y.mkv"}]
        self.jf.items = [
            {"Id": "vod", "Type": "Series", "Path": jv, "ProviderIds": {"Tmdb": str(TMDB)}},
            {"Id": "e1", "Type": "Episode", "ParentId": "vod", "Path": f"{jv}/Season 05/{VOD_NAME} S05E01.strm"},
            {"Id": "e2", "Type": "Episode", "ParentId": "vod", "Path": f"{jv}/Season 05/{VOD_NAME} S05E02.strm"},
            {"Id": "m1", "Type": "Episode", "ParentId": "vod", "Path": mkv},
        ] + others
        self.jf.data = {}     # nobody has watched it: only the playlist holds it
        self.lists["mine"] = {"owner": "B", "entries": ["x", "e2", "y"], "tentacle": False}
        self.lists["auto"] = {"owner": "B", "entries": ["e2"], "tentacle": True}

        out = self.unify()
        self.assertEqual(1, out["seasons_merged"], out)

        # Jellyfin's scan: the moved stream gets a new item in "Season 5"; the old one is gone.
        self.jf.items = self.jf.items[:1] + [
            {"Id": "n2", "Type": "Episode", "ParentId": "vod", "Path": f"{jv}/Season 5/{VOD_NAME} S05E02.strm"},
            {"Id": "m1", "Type": "Episode", "ParentId": "vod", "Path": mkv},
        ] + others
        self.assertEqual(0, dup_service.apply_pending_user_data(self.db))
        self.assertEqual(["x", "n2", "y"], self.lists["mine"]["entries"],
                         "the moved episode dropped out of B's playlist, or lost its place")
        self.assertEqual(["e2"], self.lists["auto"]["entries"], "Tentacle's own playlist is its refresh's job")

        # Asked again (a retry): still once.
        self.assertEqual(0, dup_service.apply_pending_user_data(self.db))
        self.assertEqual(["x", "n2", "y"], self.lists["mine"]["entries"])


# test_one_series runs its own tests: only this module's here.
for _name in dir(one.WatchedStateFollows):
    if _name.startswith("test_"):
        setattr(EpisodeMoveKeepsPlaylistPlace, _name, None)

if __name__ == "__main__":
    unittest.main()
