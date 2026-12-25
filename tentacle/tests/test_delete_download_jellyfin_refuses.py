"""Delete download when Jellyfin refuses to delete the item (#910).

Jellyfin's DELETE /Items/{id} deletes the files too. With its media folders
mounted read-only it answers 500 ("Access to the path is denied"), although
Radarr/Sonarr had removed the files already, and the title stayed in Jellyfin,
on Home and in playlists, until the next library scan.

Run from tentacle/:  tests/hermetic.py discover -s tests -p "test_delete_download_jellyfin_refuses.py"
"""
import unittest
from unittest import mock

import test_delete_download_item_binding as base

PATH = "/media/movies/Mine (1999)/Mine (1999).mkv"


class _Jellyfin(base._FakeJellyfin):
    allows, told = False, []
    item = dict(base.ITEMS[base.MINE], Path=PATH)

    def get_item_by_id(self, item_id):
        return dict(self.item) if item_id == base.MINE else super().get_item_by_id(item_id)

    def search_by_tmdb_id(self, tmdb_id, media_type="Movie", with_path=False, **kw):
        item = dict(self.item)
        if not with_path:
            item.pop("Path", None)
        return item

    def delete_item(self, item_id):
        super().delete_item(item_id)
        return self.allows

    def notify_media_updated(self, paths, update_type="Created"):
        _Jellyfin.told.append((list(paths), update_type))
        return True


class JellyfinRefuses(base.DeleteDownloadBindsTheItem):
    # The parent's tests are its own; only its set-up is wanted here
    test_another_items_id_is_not_deleted = None
    test_the_right_item_is_still_deleted = None
    test_a_wrong_id_falls_back_to_the_real_item = None

    def setUp(self):
        super().setUp()
        _Jellyfin.allows, _Jellyfin.told = False, []
        self.radarr = mock.Mock()
        self.radarr.delete_movie.return_value = True
        for p in (mock.patch("services.jellyfin.JellyfinService", _Jellyfin),
                  mock.patch("services.radarr.RadarrService", lambda *a, **k: self.radarr)):
            p.start()
            self.addCleanup(p.stop)

    def delete(self, with_radarr=True, item_id=base.MINE):
        from models.database import DeletionLog, set_setting
        if with_radarr:
            set_setting(self.db, "radarr_url", "http://radarr:7878")
            set_setting(self.db, "radarr_api_key", "k")
            self.db.commit()
        extra = f"&jellyfin_item_id={item_id}" if item_id else ""
        r = self.client.delete(f"/api/library/delete-download/603?media_type=movie{extra}", cookies=self.cookie)
        log = self.db.query(DeletionLog).order_by(DeletionLog.id.desc()).first()
        return r, log.detail if log else ""

    def test_jellyfin_is_told_the_files_are_gone(self):
        r, detail = self.delete()
        self.assertEqual(200, r.status_code, r.text)
        self.assertEqual([([PATH], "Deleted")], _Jellyfin.told)
        self.assertFalse(r.json()["jellyfin_deleted"])
        self.assertIn("refused", detail)

    def test_also_when_the_client_sent_no_id(self):
        self.delete(item_id=None)
        self.assertEqual([([PATH], "Deleted")], _Jellyfin.told)

    def test_a_delete_jellyfin_accepts_is_as_before(self):
        _Jellyfin.allows = True
        r, detail = self.delete()
        self.assertTrue(r.json()["jellyfin_deleted"])
        self.assertEqual([], _Jellyfin.told)
        self.assertIn("Jellyfin delete: yes", detail)

    def test_nothing_is_said_when_no_files_were_removed(self):
        self.delete(with_radarr=False)
        self.assertEqual([], _Jellyfin.told)

    def test_radarr_refusing_stops_before_jellyfin(self):
        self.radarr.delete_movie.return_value = False
        r, _ = self.delete()
        self.assertEqual(502, r.status_code)
        self.assertEqual([], _Jellyfin.deleted)
        self.assertEqual([], _Jellyfin.told)


if __name__ == "__main__":
    unittest.main()
