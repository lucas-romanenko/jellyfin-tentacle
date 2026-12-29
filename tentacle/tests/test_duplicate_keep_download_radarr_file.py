"""Keep Downloaded carries watched state only onto the file Radarr has (#1239).

"Get a better copy" / Keep Downloaded took every downloaded Jellyfin item with
the film's TMDB id as the kept copy and wrote the removed stream's resume
point onto each. A stray loose file Jellyfin had matched to the same TMDB id
(Lion.2016.avi labelled The Lion King) got it too: Continue Watching showed
the film twice, and Resume on one opened the other film.

Now, when more than one downloaded item has the id, only the one whose file
name is Radarr's (record.radarr_path) is kept. If none of them is Radarr's
file, Radarr's copy isn't in Jellyfin yet: the same as no kept item at all
(the "scan the library" refusal, or a copy sharing the stream's folder).

Run from tentacle/:  python -m unittest tests.test_duplicate_keep_download_radarr_file
"""
import unittest
from types import SimpleNamespace as NS

from services import duplicates

VOD, RIGHT, WRONG = "vod1", "right1", "wrong1"
VOD_ITEM = {"Id": VOD, "Path": "/media/vod-movies/The Film (1994)/The Film (1994).strm"}
RIGHT_ITEM = {"Id": RIGHT, "Path": "/media/movies/The Film (1994)/The Film (1994) - WEBDL-2160p.mkv"}
WRONG_ITEM = {"Id": WRONG, "Path": "/media/movies/Film.2016.DVDScr.avi"}
RADARR = "/data/media/movies/The Film (1994)/The Film (1994) - WEBDL-2160p.mkv"


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def _jf(items, sources=None):
    """A Jellyfin answering the TMDB listing and the MediaSources lookup."""
    def get(url, params=None, **kw):
        if params and "Ids" in params:
            ids = params["Ids"].split(",")
            return _Resp({"Items": [{"Id": i, "MediaSources": [{"Path": p} for p in (sources or {}).get(i, [])]}
                                    for i in ids]})
        rows = [dict(i, ProviderIds={"Tmdb": "11"}) for i in items]
        return _Resp({"Items": rows, "TotalRecordCount": len(rows)})
    return NS(url="http://jf", session=NS(get=get))


def _record(radarr_path=RADARR):
    return NS(strm_path="/media/vod/movies/The Film (1994)/The Film (1994).strm", radarr_path=radarr_path)


DUP = NS(media_type="movie", tmdb_id=11, sources=[])


class OnlyRadarrsFile(unittest.TestCase):
    def test_the_kept_copy_is_the_file_radarr_has(self):
        pairs, orphans, merged = duplicates._copy_pairs(
            _jf([VOD_ITEM, RIGHT_ITEM, WRONG_ITEM]), DUP, _record(), "download")
        self.assertEqual(pairs, [(VOD, [RIGHT])])
        self.assertEqual((orphans, merged), ([], []))

    def test_file_name_match_ignores_case_and_mount(self):
        rec = _record("D:\\Movies\\The Film (1994)\\the film (1994) - webdl-2160p.MKV")
        pairs, _, _ = duplicates._copy_pairs(_jf([VOD_ITEM, WRONG_ITEM, RIGHT_ITEM]), DUP, rec, "download")
        self.assertEqual(pairs, [(VOD, [RIGHT])])

    def test_radarrs_file_not_in_jellyfin_yet_is_an_orphan_not_the_stray(self):
        other = {"Id": "wrong2", "Path": "/media/movies/Old/The Film.mkv"}
        pairs, orphans, merged = duplicates._copy_pairs(
            _jf([VOD_ITEM, WRONG_ITEM, other]), DUP, _record(), "download")
        self.assertEqual((pairs, orphans, merged), ([], [VOD], []))

    def test_radarrs_file_beside_the_stream_is_merged_not_the_stray(self):
        # Radarr's copy shares the stream's folder: one Jellyfin item, both
        # versions (#333). A loose stray file elsewhere is not the kept copy.
        beside = "/media/vod-movies/The Film (1994)/The Film (1994) - WEBDL-2160p.mkv"
        other = {"Id": "wrong2", "Path": "/media/movies/Old/The Film.mkv"}
        jf = _jf([VOD_ITEM, WRONG_ITEM, other], {VOD: [VOD_ITEM["Path"], beside]})
        pairs, orphans, merged = duplicates._copy_pairs(jf, DUP, _record(beside), "download")
        self.assertEqual((pairs, orphans), ([], []))
        self.assertEqual(merged, [(VOD, VOD_ITEM["Path"], beside)])


class Unchanged(unittest.TestCase):
    def test_one_downloaded_file_is_kept_whatever_its_name(self):
        pairs, _, _ = duplicates._copy_pairs(_jf([VOD_ITEM, WRONG_ITEM]), DUP, _record(), "download")
        self.assertEqual(pairs, [(VOD, [WRONG])])

    def test_no_radarr_path_keeps_every_download_as_before(self):
        pairs, _, _ = duplicates._copy_pairs(
            _jf([VOD_ITEM, RIGHT_ITEM, WRONG_ITEM]), DUP, _record(None), "download")
        self.assertEqual(pairs, [(VOD, [RIGHT, WRONG])])

    def test_keep_vod_still_carries_from_every_download(self):
        pairs, _, _ = duplicates._copy_pairs(_jf([VOD_ITEM, RIGHT_ITEM, WRONG_ITEM]), DUP, _record(), "vod")
        self.assertEqual(pairs, [(RIGHT, [VOD]), (WRONG, [VOD])])


if __name__ == "__main__":
    unittest.main()
