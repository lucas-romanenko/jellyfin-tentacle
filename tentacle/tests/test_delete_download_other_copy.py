"""Deleting a download never deletes another copy of the title in Jellyfin.

Without a usable Jellyfin id from the client (none sent, or one an upgrade has
replaced since) the item was looked up by TMDB id, and the first one listed was
deleted. That can be a second copy, a 4K one in its own library or a stream:
Radarr removed its own file, and Jellyfin's delete took the other copy's files.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_delete_download_other_copy.py"
"""
import unittest
from unittest import mock

import test_delete_download_item_binding as base
from services.jellyfin import JellyfinService

OWN, UHD = "a" * 32, "d" * 32


def listed(id_, path, kind="Movie"):
    return {"Id": id_, "Type": kind, "Name": "Mine", "ProviderIds": {"Tmdb": "603"}, "Path": path}


class _Jellyfin(base._FakeJellyfin):
    listing = []

    def get_item_by_id(self, item_id):
        return next((i for i in self.listing if i["Id"] == item_id), None)

    def _fetch_all_items(self, media_type="Movie", with_path=False):
        return [i for i in self.listing if i["Type"] == media_type]

    search_by_tmdb_id = JellyfinService.search_by_tmdb_id
    _title_variants = JellyfinService._title_variants


class OtherCopy(base.DeleteDownloadBindsTheItem):
    test_another_items_id_is_not_deleted = None
    test_the_right_item_is_still_deleted = None
    test_a_wrong_id_falls_back_to_the_real_item = None

    def setUp(self):
        super().setUp()
        p = mock.patch("services.jellyfin.JellyfinService", _Jellyfin)
        p.start()
        self.addCleanup(p.stop)

    def delete(self, listing, path, kind="movie", item_id=None):
        from models.database import DownloadRequest, Movie, Series
        if kind == "movie":
            self.db.query(Movie).one().radarr_path = path
        else:
            self.db.add(Series(tmdb_id=603, title="Mine", source="sonarr", sonarr_path=path))
            self.db.add(DownloadRequest(tmdb_id=603, media_type="series", user_id=1))
        self.db.commit()
        _Jellyfin.listing = listing
        extra = f"&jellyfin_item_id={item_id}" if item_id else ""
        r = self.client.delete(f"/api/library/delete-download/603?media_type={kind}{extra}", cookies=self.cookie)
        self.assertEqual(200, r.status_code, r.text)
        return _Jellyfin.deleted

    FILM = "/data/movies/Mine (1999)/Mine 1080p.mkv"

    def test_the_4k_copy_stays(self):
        self.assertEqual([OWN], self.delete([
            listed(UHD, "/media/uhd/Mine (1999)/Mine 2160p.mkv"),
            listed(OWN, "/media/movies/Mine (1999)/Mine 1080p.mkv")], self.FILM))

    def test_the_4k_copy_stays_when_the_own_file_is_not_listed(self):
        self.assertEqual([], self.delete([listed(UHD, "/media/uhd/Mine (1999)/Mine 2160p.mkv")], self.FILM))

    def test_an_id_from_before_an_upgrade(self):
        self.assertEqual([OWN], self.delete([
            listed(UHD, "/media/vod/Mine (1999)/Mine (1999).strm"),
            listed(OWN, "/media/movies/Mine (1999)/Mine 1080p.mkv")], self.FILM, item_id=base.GONE))

    def test_a_show_by_its_folder(self):
        self.assertEqual([OWN], self.delete([
            listed(UHD, "/media/uhd-tv/Mine 4K", "Series"),
            listed(OWN, "/media/tv/Mine", "Series")], "D:\\TV\\Mine", kind="series"))

    def test_control_no_known_path_is_as_before(self):
        self.assertEqual([OWN], self.delete([listed(OWN, "/media/movies/x.mkv")], None))

    def test_control_the_id_the_client_sent(self):
        self.assertEqual([UHD], self.delete([listed(UHD, "/media/uhd/Mine 2160p.mkv")], self.FILM, item_id=UHD))


if __name__ == "__main__":
    unittest.main()
