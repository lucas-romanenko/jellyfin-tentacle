"""Subtitles got ready ahead of time (#983): what they must never do.

Run from the tentacle/ directory:  python -m unittest tests.test_subtitles_only_its_own_files

- A subtitle file beside a title that Tentacle didn't write (Bazarr's, a
  person's) is never replaced: not by "Subtitles wrong? Get another", not by
  one that appeared while a title was being read.
- Subtitle files Tentacle writes into a library folder are handed to the
  library's owner like its .strm and .nfo files (#239), so Bazarr, Sonarr
  and Radarr (not root) can still replace and rename them.
- A provider film Tentacle removes takes the subtitles Tentacle wrote with it.
"""
import asyncio
import os
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n\n2\n00:00:03,000 --> 00:00:04,000\nAgain\n"
BAZARR = b"1\n00:00:01,500 --> 00:00:02,500\nBazarr's synced line\n"


def _db(test):
    import models.database as mdb
    engine = create_engine(f"sqlite:///{temp_dir(test)}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class OnlyItsOwnFiles(unittest.TestCase):
    def setUp(self):
        self.db = _db(self)
        self.root = Path(temp_dir(self))
        self.data = temp_dir(self)
        os.environ["DATA_DIR"] = self.data
        self.addCleanup(os.environ.pop, "DATA_DIR", None)
        self.film = self.root / "Film (2020)" / "Film (2020).mkv"
        self.film.parent.mkdir()
        self.film.write_bytes(b"\0" * 64)
        self.bazarr = self.film.with_name("Film (2020).en.srt")

    def test_get_another_never_replaces_a_subtitle_tentacle_did_not_write(self):
        from services import subtitle_fetch as F
        self.bazarr.write_bytes(BAZARR)          # Bazarr's, no SubtitleFile row
        item = {"Id": "a" * 32, "Name": "Film"}
        site = [{"Id": "111", "Format": "srt", "ProviderName": "Open Subtitles", "DownloadCount": 5}]
        with mock.patch.object(F, "_search", return_value=site), \
                mock.patch.object(F, "_download", return_value=SRT):
            got = _run(F.fetch(self.db, item, self.film, "eng", another=True))
        self.assertTrue(got)                     # it did fetch one ...
        self.assertEqual(self.bazarr.read_bytes(), BAZARR)   # ... but not over Bazarr's

    def test_a_subtitle_that_appears_during_the_read_is_kept(self):
        """Bazarr searches on import; Tentacle reads a new download minutes later
        (subtitles_added every 30 min): what was beside the title was looked at
        BEFORE the whole-file read."""
        from services import subtitles as S
        item = {"Id": "b" * 32, "Type": "Movie", "Name": "Film", "Path": str(self.film),
                "MediaSources": [{"Path": str(self.film)}]}
        streams = [{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]

        async def extract(source, background, picks, work, speech_out, item_id=""):
            self.bazarr.write_bytes(BAZARR)      # Bazarr, while ffmpeg reads the film
            out = {}
            for index, _ in picks:
                (work / f"{index}.srt").write_bytes(SRT)
                out[index] = work / f"{index}.srt"
            return out

        async def probe(source, background):
            return streams, {"duration": "60", "size": "64"}

        job = S.SubtitleJob(jellyfin_item_id="b" * 32, priority=S.ADDED, state="running")
        self.db.add(job)
        self.db.commit()
        with mock.patch.object(S, "jellyfin_items", return_value=[item]), \
                mock.patch.object(S, "probe", probe), mock.patch.object(S, "extract", extract), \
                mock.patch.object(S, "tell_jellyfin"):
            _run(S._do(self.db, job))
        self.assertEqual(self.bazarr.read_bytes(), BAZARR)

    def test_files_it_writes_go_to_the_library_owner(self):
        """Tentacle runs as root (PUID set, #239): its .strm/.nfo are chowned
        (services.sync.chown_path); a root-owned 0644 .srt in a Sonarr/Radarr
        folder can't be replaced by Bazarr (uid 1000)."""
        from services import subtitles as S
        item = {"Id": "c" * 32, "Type": "Movie", "Name": "Film", "Path": str(self.film),
                "MediaSources": [{"Path": str(self.film)}]}
        streams = [{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]

        async def extract(source, background, picks, work, speech_out, item_id=""):
            (work / "2.srt").write_bytes(SRT)
            return {2: work / "2.srt"}

        async def probe(source, background):
            return streams, {}

        job = S.SubtitleJob(jellyfin_item_id="c" * 32, priority=S.ADDED, state="running")
        self.db.add(job)
        self.db.commit()
        with mock.patch.object(S, "jellyfin_items", return_value=[item]), \
                mock.patch.object(S, "probe", probe), mock.patch.object(S, "extract", extract), \
                mock.patch.object(S, "tell_jellyfin"), \
                mock.patch("services.sync.chown_path") as chown:
            _run(S._do(self.db, job))
        self.assertTrue(self.bazarr.exists())
        self.assertIn(str(self.bazarr), [str(c.args[0]) for c in chown.call_args_list])


class NeverOverAnotherToolsFile(unittest.TestCase):
    """The name is checked again right before writing, and a file that
    lands in between is never replaced (os.link, not os.replace)."""
    def test_place_without_replace_keeps_what_is_there(self):
        from services import subtitles as S
        d = Path(temp_dir(self))
        src, dest = d / "new.srt", d / "Film.en.srt"
        src.write_bytes(SRT)
        dest.write_bytes(BAZARR)
        with mock.patch("services.sync.chown_path"):
            self.assertFalse(S.place_own(src, dest, mine=False))
            self.assertEqual(dest.read_bytes(), BAZARR)
            self.assertTrue(S.place_own(src, dest, mine=True))
            self.assertEqual(dest.read_bytes(), SRT)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["Film.en.srt", "new.srt"])   # no temp file left

    def test_get_another_again_replaces_its_own_file_beside_bazarrs(self):
        from services import subtitle_fetch as F
        db = _db(self)
        root = Path(temp_dir(self))
        film = root / "Film.mkv"
        film.write_bytes(b"\0")
        bazarr = root / "Film.en.srt"
        bazarr.write_bytes(BAZARR)
        item = {"Id": "d" * 32, "Name": "Film"}
        site = [{"Id": "1", "Format": "srt", "ProviderName": "Open Subtitles", "DownloadCount": 9},
                {"Id": "2", "Format": "srt", "ProviderName": "Open Subtitles", "DownloadCount": 5}]
        os.environ["DATA_DIR"] = temp_dir(self)
        self.addCleanup(os.environ.pop, "DATA_DIR", None)
        with mock.patch.object(F, "_search", return_value=site), mock.patch.object(F, "_download", return_value=SRT):
            self.assertTrue(_run(F.fetch(db, item, film, "eng", another=True)))
            self.assertTrue(_run(F.fetch(db, item, film, "eng", another=True)))
        self.assertEqual(bazarr.read_bytes(), BAZARR)
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["Film.en.srt", "Film.en.tentacle.srt", "Film.mkv"])

    def test_a_plain_fetch_spends_nothing_when_bazarrs_file_is_there(self):
        from services import subtitle_fetch as F
        db = _db(self)
        root = Path(temp_dir(self))
        film = root / "Film.mkv"
        film.write_bytes(b"\0")
        (root / "Film.en.srt").write_bytes(BAZARR)
        with mock.patch.object(F, "_search") as search, mock.patch.object(F, "_download") as download:
            self.assertIsNone(_run(F.fetch(db, {"Id": "e" * 32, "Name": "Film"}, film, "eng")))
        search.assert_not_called()
        download.assert_not_called()


class LeavesNothingBehind(unittest.TestCase):
    def test_a_removed_provider_film_takes_its_tentacle_subtitles_with_it(self):
        """A provider film Tentacle removes (left the provider, dead stream):
        .strm and .nfo go, and the folder when that leaves it empty. The .srt
        Tentacle wrote beside it now keeps the folder (and a stale subtitle for
        whatever lands there next) for ever."""
        from services import media_files
        root = Path(temp_dir(self))
        folder = root / "Gone Film (2019)"
        folder.mkdir()
        strm = folder / "Gone Film (2019).strm"
        strm.write_text("http://tentacle/api/vod/movie/x.mkv")
        strm.with_suffix(".nfo").write_text("<movie/>")
        ours = folder / "Gone Film (2019).en.srt"
        ours.write_bytes(SRT)     # Tentacle's (services.subtitles): it has a row
        db = _db(self)
        from models.database import SubtitleFile
        db.add(SubtitleFile(path=str(ours), jellyfin_item_id="f" * 32, language="eng", source="embedded"))
        db.commit()
        with mock.patch("models.database.SessionLocal", return_value=db):
            media_files.delete_movie_files(str(strm))
        self.assertEqual(0, db.query(SubtitleFile).count())
        left = sorted(p.name for p in folder.iterdir()) if folder.exists() else []
        self.assertFalse(folder.exists(), f"left behind: {left}")


    def test_a_download_beside_it_keeps_the_subtitles(self):
        """A merged folder: a download shares the .strm's name, so the
        subtitles may be the download's (Bazarr's): they stay."""
        from services import media_files
        root = Path(temp_dir(self))
        folder = root / "Heat (1995)"
        folder.mkdir()
        strm = folder / "Heat (1995).strm"
        strm.write_text("http://tentacle/api/vod/movie/y.mkv")
        (folder / "Heat (1995).mkv").write_bytes(b"\0")
        srt = folder / "Heat (1995).en.srt"
        srt.write_bytes(SRT)
        db = _db(self)
        from models.database import SubtitleFile
        db.add(SubtitleFile(path=str(srt), jellyfin_item_id="g" * 32, language="eng", source="embedded"))   # Tentacle's, for the download
        db.commit()
        with mock.patch("models.database.SessionLocal", return_value=db):
            media_files.delete_movie_files(str(strm))
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Heat (1995).en.srt", "Heat (1995).mkv"])

    def test_a_subtitle_tentacle_did_not_write_stays(self):
        from services import media_files
        root = Path(temp_dir(self))
        folder = root / "Gone Film (2019)"
        folder.mkdir()
        strm = folder / "Gone Film (2019).strm"
        strm.write_text("http://tentacle/api/vod/movie/x.mkv")
        (folder / "Gone Film (2019).en.srt").write_bytes(BAZARR)    # a person's, no row
        db = _db(self)
        with mock.patch("models.database.SessionLocal", return_value=db):
            media_files.delete_movie_files(str(strm))
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Gone Film (2019).en.srt"])


if __name__ == "__main__":
    unittest.main()
