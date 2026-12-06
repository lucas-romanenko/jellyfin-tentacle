"""Subtitles only touch their own files (#997, #1000): the guards no test
held yet (found by mutation testing: each test fails when its guard is
taken out).

Run from the tentacle/ directory:  python -m unittest tests.test_subtitles_own_files_guards

- A removed provider series takes the subtitles Tentacle wrote for its
  episodes; an episode with a download beside it keeps them.
- Removing one title never takes another title's subtitles in the same folder.
- "Get another": a file that lands at the name while the subtitle is fetched
  is kept, and never recorded as Tentacle's.
- A row of another title (one that left) doesn't make a file Tentacle's.
- On a filesystem without hard links, a file that is there is still kept.
- A subtitle that appeared during the read is not recorded as Tentacle's.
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


def _row(db, path, item_id):
    from models.database import SubtitleFile
    db.add(SubtitleFile(path=str(path), jellyfin_item_id=item_id, language="eng", source="embedded"))
    db.commit()


class ARemovedSeries(unittest.TestCase):
    def _show(self, download):
        root = Path(temp_dir(self))
        season = root / "Show (2020)" / "Season 01"
        season.mkdir(parents=True)
        strm = season / "Show (2020) S01E01.strm"
        strm.write_text("http://tentacle/api/vod/series/x.mkv")
        if download:
            (season / "Show (2020) S01E01.mkv").write_bytes(b"\0")
        srt = season / "Show (2020) S01E01.en.srt"
        srt.write_bytes(SRT)
        db = _db(self)
        _row(db, srt, "a" * 32)
        return root / "Show (2020)", srt, db

    def test_takes_the_subtitles_tentacle_wrote_for_its_episodes(self):
        from services import media_files
        show, srt, db = self._show(download=False)
        with mock.patch("models.database.SessionLocal", return_value=db):
            media_files.delete_series_files(str(show))
        self.assertFalse(srt.exists())
        self.assertFalse(show.exists(), "Tentacle's own .srt keeps the removed show's folders for ever")

    def test_an_episode_with_a_download_keeps_them(self):
        from services import media_files
        show, srt, db = self._show(download=True)
        with mock.patch("models.database.SessionLocal", return_value=db):
            media_files.delete_series_files(str(show))
        self.assertEqual(SRT, srt.read_bytes(), "the subtitles beside a download may be the download's")


class AnotherTitleInTheSameFolder(unittest.TestCase):
    def test_keeps_its_subtitles(self):
        from services import media_files
        folder = Path(temp_dir(self)) / "Films"
        folder.mkdir()
        gone = folder / "Gone (2019).strm"
        gone.write_text("http://tentacle/api/vod/movie/x.mkv")
        other = folder / "Gone (2019) Director's Cut.strm"
        other.write_text("http://tentacle/api/vod/movie/y.mkv")
        theirs = folder / "Gone (2019) Director's Cut.en.srt"
        theirs.write_bytes(SRT)
        db = _db(self)
        _row(db, theirs, "b" * 32)
        with mock.patch("models.database.SessionLocal", return_value=db):
            media_files.delete_movie_files(str(gone))
        self.assertTrue(theirs.exists(), "removing one title took another title's subtitles in the same folder")


class GetAnotherWhileAFileLands(unittest.TestCase):
    def test_a_file_that_lands_during_the_fetch_is_kept_and_not_recorded(self):
        from services import subtitle_fetch as F
        from services import subtitles as S
        from models.database import SubtitleFile
        db = _db(self)
        os.environ["DATA_DIR"] = temp_dir(self)
        self.addCleanup(os.environ.pop, "DATA_DIR", None)
        root = Path(temp_dir(self))
        film = root / "Film.mkv"
        film.write_bytes(b"\0")
        bazarr = root / "Film.en.srt"
        real = S.own_path

        def own_path(db_, dest, item_id):
            got = real(db_, dest, item_id)
            bazarr.write_bytes(BAZARR)       # Bazarr, while Tentacle lines its download up
            return got
        site = [{"Id": "1", "Format": "srt", "ProviderName": "Open Subtitles", "DownloadCount": 9}]
        with mock.patch.object(F, "_search", return_value=site), mock.patch.object(F, "_download", return_value=SRT), \
                mock.patch.object(S, "own_path", own_path), mock.patch("services.sync.chown_path"):
            _run(F.fetch(db, {"Id": "c" * 32, "Name": "Film"}, film, "eng", another=True))
        self.assertEqual(BAZARR, bazarr.read_bytes())
        self.assertEqual([], [r.path for r in db.query(SubtitleFile).filter(SubtitleFile.path == str(bazarr))],
                         "Bazarr's file recorded as Tentacle's: it would be replaced, and removed with the title")


class AnotherTitlesRow(unittest.TestCase):
    def test_does_not_make_the_file_tentacles(self):
        from services import subtitles as S
        db = _db(self)
        path = Path(temp_dir(self)) / "Film.en.srt"
        _row(db, path, "d" * 32)             # a title that left; a new one now has this name
        self.assertFalse(S.ours(db, path, "e" * 32))
        self.assertTrue(S.ours(db, path, "d" * 32))


class NoHardLinks(unittest.TestCase):
    def test_a_file_that_is_there_is_kept(self):
        from services import subtitles as S
        d = Path(temp_dir(self))
        src, dest = d / "new.srt", d / "Film.en.srt"
        src.write_bytes(SRT)
        dest.write_bytes(BAZARR)
        with mock.patch("services.sync.chown_path"), mock.patch("os.link", side_effect=PermissionError(1, "no links")):
            self.assertFalse(S.place_own(src, dest, mine=False))
        self.assertEqual(BAZARR, dest.read_bytes())


class ASubtitleThatAppearsDuringTheRead(unittest.TestCase):
    def test_is_not_recorded_as_tentacles(self):
        from services import subtitles as S
        from models.database import SubtitleFile
        db = _db(self)
        os.environ["DATA_DIR"] = temp_dir(self)
        self.addCleanup(os.environ.pop, "DATA_DIR", None)
        film = Path(temp_dir(self)) / "Film (2020).mkv"
        film.write_bytes(b"\0" * 64)
        bazarr = film.with_name("Film (2020).en.srt")
        item = {"Id": "f" * 32, "Type": "Movie", "Name": "Film", "Path": str(film), "MediaSources": [{"Path": str(film)}]}
        streams = [{"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]

        async def extract(source, background, picks, work, speech_out, item_id=""):
            bazarr.write_bytes(BAZARR)
            (work / "2.srt").write_bytes(SRT)
            return {2: work / "2.srt"}

        async def probe(source, background):
            return streams, {"duration": "60", "size": "64"}
        job = S.SubtitleJob(jellyfin_item_id="f" * 32, priority=S.ADDED, state="running")
        db.add(job)
        db.commit()
        with mock.patch.object(S, "jellyfin_items", return_value=[item]), mock.patch.object(S, "probe", probe), \
                mock.patch.object(S, "extract", extract), mock.patch.object(S, "tell_jellyfin"), \
                mock.patch("services.sync.chown_path"):
            _run(S._do(db, job))
        self.assertEqual(BAZARR, bazarr.read_bytes())
        self.assertEqual(0, db.query(SubtitleFile).filter(SubtitleFile.path == str(bazarr)).count(),
                         "Bazarr's file was recorded as Tentacle's")


if __name__ == "__main__":
    unittest.main()
