"""A stream's web address is never the kept download (#1241).

For a .strm item Jellyfin gives the address inside the file as its
MediaSource path. It ends in .mkv, not .strm, so Keep Downloaded ("Get a
better copy") took it for a download sharing the stream's folder when
Jellyfin hadn't labelled the real download yet, and saved everyone's resume
point for an item with that "path". No item ever has it: the resume point was
lost. It must be an orphan instead (the "isn't in Jellyfin yet" refusal,
nothing deleted, better_copy tries again later). In a real merged folder the
file beside the stream is the kept copy, whichever source Jellyfin lists
first. Entries already saved with an address are matched to Radarr's file by
name, so those resume points come back.

Run from tentacle/:  python -m unittest tests.test_duplicate_stream_url_kept_path
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

from models.database import Duplicate, Movie
from services import duplicates
from tests.test_duplicate_keep_download_radarr_file import DUP, RIGHT_ITEM, VOD, VOD_ITEM, _jf, _record
from tests.test_duplicate_keeps_user_data import FakeJellyfin, _Base

URL = "http://tentacle:8888/api/vod/movie/1.123.abcdef.mkv"


class StreamUrl(unittest.TestCase):
    def test_download_not_labelled_yet_is_an_orphan(self):
        got = duplicates._copy_pairs(_jf([VOD_ITEM], {VOD: [URL]}), DUP, _record(), "download")
        self.assertEqual(got, ([], [VOD], []))

    def test_real_merged_folder_still_works(self):
        beside = "/media/vod-movies/The Film (1994)/The Film (1994) - WEBDL-2160p.mkv"
        got = duplicates._copy_pairs(_jf([VOD_ITEM], {VOD: [URL, beside]}), DUP, _record(beside), "download")
        self.assertEqual(got, ([], [], [(VOD, VOD_ITEM["Path"], beside)]))

    def test_download_in_jellyfin_is_paired(self):
        got = duplicates._copy_pairs(_jf([VOD_ITEM, RIGHT_ITEM], {VOD: [URL]}), DUP, _record(), "download")
        self.assertEqual(got, ([(VOD, ["right1"])], [], []))


class SavedWithAnAddress(_Base):
    """An entry saved before the fix, its kept_path the stream's address."""
    KEPT = "/media/movies/The Film (1994)/The Film (1994) - WEBDL-2160p.mkv"

    def setUp(self):
        super().setUp()
        mock.patch.object(duplicates, "start_pending_user_data_worker").start()
        self.db.add(Movie(tmdb_id=11, title="The Film", year="1994", source="radarr",
                          radarr_path="/data/media/movies/The Film (1994)/The Film (1994) - WEBDL-2160p.mkv"))
        self.dup = Duplicate(tmdb_id=11, media_type="movie", resolution="keep_radarr", pending_user_data=[{
            "removed_path": "/media/vod-movies/The Film (1994)/The Film (1994).strm", "kept_path": URL,
            "users": {"A": {"PlaybackPositionTicks": 7_547_930_000}}, "playlists": [],
            "saved_at": datetime.now(timezone.utc).isoformat()}])
        self.db.add(self.dup)
        self.db.commit()

    def test_resume_point_goes_to_radarrs_file(self):
        FakeJellyfin.items = [
            {"Id": "stray", "Type": "Movie", "Path": "/media/movies/Film.2016.avi", "ProviderIds": {"Tmdb": "11"}},
            {"Id": "dl", "Type": "Movie", "Path": self.KEPT, "ProviderIds": {"Tmdb": "11"}},
        ]
        self.assertEqual(0, duplicates.apply_pending_user_data(self.db))
        self.assertEqual({"PlaybackPositionTicks": 7_547_930_000}, FakeJellyfin.data[("A", "dl")])
        self.assertNotIn(("A", "stray"), FakeJellyfin.data)
        self.db.refresh(self.dup)
        self.assertIsNone(self.dup.pending_user_data)

    def test_still_waits_while_radarrs_file_isnt_in_jellyfin(self):
        FakeJellyfin.items = [
            {"Id": "stray", "Type": "Movie", "Path": "/media/movies/Film.2016.avi", "ProviderIds": {"Tmdb": "11"}}]
        self.assertEqual(1, duplicates.apply_pending_user_data(self.db))
        self.assertEqual([], FakeJellyfin.posts)


if __name__ == "__main__":
    unittest.main()
