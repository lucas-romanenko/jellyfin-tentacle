"""Skip intro / Skip credits (#984-#986): short episodes whose sound is the
same from start to end.

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_skip_intro_short_episodes.py

read_ends fingerprints at least HEAD_MIN_S (90 s) of the opening, so on an
episode under ~2 min the "opening" is nearly the whole episode. When the
season's episodes sound alike from start to end (a silent or placeholder
sound track, one music bed under every short), work_out_season takes the
whole shared stretch as the intro: 0 to ~81 s of an 85 s episode, ending
after the credits it found begin. "Skip intro" then skips the episode.

- An intro ends before the episode's credits begin.
- An intro is not most of the episode.
- An intro an earlier version saved that way is taken back.
"""
import os
import random
import struct
import unittest
from unittest import mock

from tmp_dirs import temp_dir


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir()}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


class ShortEpisodesThatSoundAlike(unittest.TestCase):
    DURATION = 85

    def setUp(self):
        self.data = temp_dir()
        p = mock.patch.dict(os.environ, {"DATA_DIR": self.data})
        p.start()
        self.addCleanup(p.stop)
        self.Session = _db()
        import services.segments as S
        self.S = S
        q = mock.patch.object(S, "SessionLocal", self.Session)
        q.start()
        self.addCleanup(q.stop)

    def _season(self, n=3):
        """n read episodes of DURATION s whose sound is the same throughout."""
        S = self.S
        from services import segment_detect as D
        rng = random.Random(7)
        whole = [rng.getrandbits(32) for _ in range(int(self.DURATION / D.POINT_S))]
        head_s = max(S.HEAD_MIN_S, min(S.HEAD_MAX_S, self.DURATION * S.HEAD_FRACTION))
        tail_start = int(self.DURATION - min(S.TAIL_MAX_S, self.DURATION * S.TAIL_FRACTION))
        head = whole[:int(min(head_s, self.DURATION) / D.POINT_S)]
        tail = whole[int(tail_start / D.POINT_S):]
        pack = lambda pts: struct.pack(f"<{len(pts)}I", *pts)
        db = self.Session()
        ids = []
        for i in range(n):
            item = f"{i + 1:x}" * 32
            job = S.queue(db, item, 0, "s" * 32, f"Short S01E0{i + 1}")
            job.state, job.duration_s, job.tail_start_s = "done", self.DURATION, tail_start
            db.commit()
            S._save_points(S._dir() / f"{item}.head", pack(head))
            S._save_points(S._dir() / f"{item}.tail", pack(tail))
            ids.append(item)
        return db, ids

    def _segments(self, db, item):
        from models.database import MediaSegment
        return {r.kind: (r.start_ms / 1000, r.end_ms / 1000)
                for r in db.query(MediaSegment).filter(MediaSegment.jellyfin_item_id == item)}

    def test_an_intro_ends_before_the_credits_begin(self):
        db, ids = self._season()
        self.S.work_out_season(db, "s" * 32)
        for item in ids:
            got = self._segments(db, item)
            if "intro" in got and "credits" in got:
                self.assertLessEqual(got["intro"][1], got["credits"][0],
                                     f"intro {got['intro']} runs into the credits {got['credits']}")
        db.close()

    def test_an_intro_is_not_most_of_the_episode(self):
        db, ids = self._season()
        self.S.work_out_season(db, "s" * 32)
        for item in ids:
            intro = self._segments(db, item).get("intro")
            if intro:
                self.assertLessEqual(intro[1] - intro[0], self.DURATION / 2,
                                     f"an intro of {intro[1] - intro[0]:.0f} s in a {self.DURATION} s episode: "
                                     f"Skip intro skips the episode")
        db.close()

    def test_an_intro_saved_before_is_taken_back(self):
        """Installs that ran main before #1014 already have the 0-81 s intro: it goes, and Jellyfin is told."""
        db, ids = self._season()
        for item in ids:
            self.S._save(db, item, "intro", (0.0, 81.5), "audio")
        changed = self.S.work_out_season(db, "s" * 32)
        for item in ids:
            self.assertNotIn("intro", self._segments(db, item))
            self.assertIn(item, changed)
        db.close()

    def test_the_files_own_chapter_intro_stays(self):
        """Chapter marks are the file's own: the check is for intros found by sound only."""
        db, ids = self._season()
        self.S._save(db, ids[0], "intro", (0.0, 60.0), "chapters")
        self.S.work_out_season(db, "s" * 32)
        self.assertEqual(self._segments(db, ids[0]).get("intro"), (0.0, 60.0))
        db.close()


if __name__ == "__main__":
    unittest.main()
