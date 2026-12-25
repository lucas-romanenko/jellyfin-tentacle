"""A title that is a stream and a real file goes into a playlist as the file.

Both Jellyfin items carry the row's tags, and one of them was kept: whichever
Jellyfin listed first. Live, 4 of the 33 films in both forms had the provider's
stream in "Downloaded Movies", so playing a downloaded film used the provider.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_playlist_prefers_the_file.py"
"""
import unittest
from pathlib import Path

from tmp_dirs import temp_dir


class FakeJF:
    def __init__(self, items):
        self.items, self.created_with = items, None

    def query_items(self, **kw):
        return list(self.items)

    def item_exists(self, pid):
        return False

    def create_playlist(self, name, item_ids=None, user_id=None, is_public=False):
        self.created_with = list(item_ids or [])
        return "PL1"


def item(id_, path=None, tmdb="7", kind="Movie"):
    out = {"Id": id_, "Type": kind, "Name": id_, "ProviderIds": {"Tmdb": tmdb} if tmdb else {}}
    return dict(out, Path=path) if path else out


STREAM = item("stream", "/media/vod/Film (2000)/Film (2000).STRM")
FILE = item("file", "/media/movies/Film (2000)/Film.mkv")
OTHER = item("other", "/media/vod/Other (2001)/Other (2001).strm", tmdb="8")


class PlaylistPrefersTheFile(unittest.TestCase):
    def playlist(self, *items):
        from services.smartlists import _build_config, _process_single_playlist_locked
        config = _build_config("Picks", "Picks", ["Movie", "Series"], "f1", True, "u1")
        jf = FakeJF(items)
        stats = {"processed": 0, "created": 0, "updated": 0, "changed": 0, "errors": 0, "item_counts": {}}
        _process_single_playlist_locked(jf, Path(temp_dir(self)), config, "u1", stats, db=None)
        return jf.created_with

    def test_the_file_whichever_comes_first(self):
        self.assertEqual(["other", "file"], self.playlist(STREAM, OTHER, FILE))
        self.assertEqual(["file", "other"], self.playlist(FILE, OTHER, STREAM))

    def test_only_streams_keep_the_first(self):
        self.assertEqual(["stream", "other"], self.playlist(STREAM, OTHER, dict(STREAM, Id="again")))

    def test_two_files_keep_the_first(self):
        self.assertEqual(["file"], self.playlist(FILE, dict(FILE, Id="uhd")))

    def test_a_show_with_the_films_number_does_not_push_the_stream_out(self):
        show = item("show", "/media/tv/Show", kind="Series")
        self.assertEqual(["stream", "show"], self.playlist(STREAM, show))

    def test_no_path_or_no_tmdb_id_changes_nothing(self):
        self.assertEqual(["stream"], self.playlist(STREAM, item("nopath")))
        self.assertEqual(["a", "b"], self.playlist(item("a", "/x/a.strm", tmdb=None), item("b", "/x/b.mkv", tmdb=None)))

    def test_the_query_asks_for_the_path(self):
        from unittest import mock
        from services.jellyfin import JellyfinService
        with mock.patch.object(JellyfinService, "_get", return_value={"Items": []}) as get:
            JellyfinService("http://jf", "k", "u").query_items(["Movie"], tags=["x"])
        self.assertIn("Path", get.call_args.kwargs["params"]["Fields"].split(","))


if __name__ == "__main__":
    unittest.main()
