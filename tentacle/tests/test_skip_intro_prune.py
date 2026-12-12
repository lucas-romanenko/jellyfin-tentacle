"""Skip intro / Skip credits: what's kept for a title Jellyfin no longer knows goes (#1016).

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_skip_intro_prune.py

media_segments rows, segment_jobs rows and the fingerprint files in
/data/cache/fingerprints stayed for ever for items whose Jellyfin id changed
(a merged season folder, a parked stream, a title added again) or that were
deleted.

- A job for a title Jellyfin doesn't know any more removes its rows and files.
- The weekly sweep removes rows and files of every item Jellyfin doesn't know,
  and keeps the ones it does.
- Jellyfin not answering, or not set up, deletes nothing.
"""
import asyncio
import os
import unittest
from unittest import mock

from tmp_dirs import temp_dir

GONE, KEPT = "a" * 32, "b" * 32


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir()}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


class _Env(unittest.TestCase):
    def setUp(self):
        self.data = temp_dir()
        for p in (mock.patch.dict(os.environ, {"DATA_DIR": self.data}),):
            p.start()
            self.addCleanup(p.stop)
        self.Session = _db()
        import services.segments as S
        self.S = S
        q = mock.patch.object(S, "SessionLocal", self.Session)
        q.start()
        self.addCleanup(q.stop)
        from models.database import MediaSegment, SegmentJob, set_setting
        db = self.Session()
        set_setting(db, "jellyfin_url", "http://jf")
        set_setting(db, "jellyfin_api_key", "k")
        for iid in (GONE, KEPT):
            db.add(SegmentJob(jellyfin_item_id=iid, state="done", season_id="s"))
            db.add(MediaSegment(jellyfin_item_id=iid, kind="intro", start_ms=0, end_ms=30000, source="audio"))
            for end in ("head", "tail"):
                for n in (0, 1):
                    S._save_points(S._track_file(iid, end, n), b"\0\0\0\0")
        db.commit()
        db.close()
        self.ids = {GONE, KEPT}

    def known(self, db, ids):
        return [{"Id": i} for i in ids if i in self.ids]

    def kept(self):
        from models.database import MediaSegment, SegmentJob
        db = self.Session()
        try:
            rows = {r.jellyfin_item_id for r in db.query(SegmentJob).all()} | \
                   {r.jellyfin_item_id for r in db.query(MediaSegment).all()}
        finally:
            db.close()
        files = {p.name.split(".")[0] for p in self.S._dir().iterdir()}
        return rows, files


class AJobForAGoneTitle(_Env):
    def test_removes_its_rows_and_fingerprints(self):
        S = self.S
        import services.subtitles as sub
        from models.database import SegmentJob
        self.ids = {KEPT}
        db = self.Session()
        job = db.query(SegmentJob).filter(SegmentJob.jellyfin_item_id == GONE).one()
        job.state = "queued"
        db.commit()
        job_id = job.id
        db.close()
        with mock.patch.object(sub, "jellyfin_items", self.known):
            asyncio.run(S.run_job(job_id))
        self.assertEqual(({KEPT}, {KEPT}), self.kept(), "a title Jellyfin dropped kept its rows or files")


class TheSweep(_Env):
    def test_removes_what_jellyfin_doesnt_know_and_keeps_the_rest(self):
        self.ids = {KEPT}
        db = self.Session()
        try:
            with mock.patch.object(self.S, "_known_ids", lambda db, ids: {i for i in ids if i in self.ids}):
                self.assertEqual(1, self.S.prune(db))
        finally:
            db.close()
        self.assertEqual(({KEPT}, {KEPT}), self.kept())

    def test_jellyfin_down_deletes_nothing(self):
        def down(db, ids):
            raise ConnectionError("Jellyfin is down")
        db = self.Session()
        try:
            with mock.patch.object(self.S, "_known_ids", down):
                self.assertEqual(0, self.S.prune(db))
        finally:
            db.close()
        self.assertEqual(({GONE, KEPT}, {GONE, KEPT}), self.kept())

    def test_jellyfin_not_set_up_deletes_nothing(self):
        from models.database import set_setting
        db = self.Session()
        try:
            set_setting(db, "jellyfin_api_key", "")
            db.commit()
            self.assertEqual(0, self.S.prune(db))
        finally:
            db.close()
        self.assertEqual(({GONE, KEPT}, {GONE, KEPT}), self.kept())

    def test_a_jellyfin_that_knows_none_of_many_deletes_nothing(self):
        """Pointed at another (or an empty) Jellyfin: every id unknown is no reason to wipe it all."""
        S = self.S
        from models.database import SegmentJob
        db = self.Session()
        try:
            for i in range(S.PRUNE_ALL_GUARD):
                db.add(SegmentJob(jellyfin_item_id=f"{i:032x}", state="done"))
            db.commit()
            with mock.patch.object(S, "_known_ids", lambda db, ids: set()):
                self.assertEqual(0, S.prune(db))
            self.assertGreater(db.query(SegmentJob).count(), S.PRUNE_ALL_GUARD)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
