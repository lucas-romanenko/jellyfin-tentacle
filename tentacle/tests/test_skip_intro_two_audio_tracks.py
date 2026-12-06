"""Skip intro (#984-#986): a season whose episodes carry two audio tracks
without language tags, in different orders.

Run from the tentacle/ directory:  python -m unittest tests.test_skip_intro_two_audio_tracks

segments.audio_track picks the track to fingerprint by the household's
languages, else the default track, else the first. With no language tags
("und", common on mixed releases) the default/first track decides, and
when a season mixes releases (some episodes original audio first, others the
dub first) half the episodes are fingerprinted on the dub. A dub whose
theme is its own (or replaced each week) shares nothing with the original
track, so those episodes get no Skip intro: measured 3 of 6 on main 6e2c8e5
(the same season with language tags: 6 of 6).

- Every episode gets its intro whatever order its untagged tracks are in.
"""
import asyncio
import os
import shutil
import subprocess
import unittest
from unittest import mock

from tmp_dirs import temp_dir

LENGTH = 240          # read_ends reads the first 90 s


def _noise(seed, d):
    return f"anoisesrc=d={d}:c=pink:seed={seed}:r=44100,aformat=channel_layouts=stereo"


def _episode(path: str, k: int) -> None:
    """Original track: the theme (the same sound every week) at 20-60 s.
    Dub: other sound all through. Odd episodes have the dub first and default."""
    original = [_noise(k * 100 + 1, 20), _noise(999, 40), _noise(k * 100 + 2, LENGTH - 60)]
    dub = [_noise(k * 100 + 51, 20), _noise(k * 100 + 53, 40), _noise(k * 100 + 52, LENGTH - 60)]
    tracks = [dub, original] if k % 2 else [original, dub]
    fc, maps = [], ["-map", "[v]"]
    for t, parts in enumerate(tracks):
        fc += [f"{p}[t{t}p{i}]" for i, p in enumerate(parts)]
        fc.append("".join(f"[t{t}p{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[a{t}]")
        maps += ["-map", f"[a{t}]"]
    fc.append(f"color=c=0x404040:s=160x90:r=2:d={LENGTH}[v]")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-filter_complex", ";".join(fc), *maps,
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-c:a", "libopus", "-b:a", "48k",
                    "-metadata:s:a:0", "language=und", "-metadata:s:a:1", "language=und",
                    "-disposition:a:0", "default", "-disposition:a:1", "0", path], check=True)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class TwoUntaggedAudioTracks(unittest.TestCase):
    def test_every_episode_gets_its_intro_whatever_order_its_tracks_are_in(self):
        from pathlib import Path
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        import models.database as mdb
        import services.subtitles as sub
        from services import watch_prefs
        d = temp_dir(self)
        with mock.patch.dict(os.environ, {"DATA_DIR": d}):
            from services import segments as S
            Session = sessionmaker(bind=create_engine(f"sqlite:///{d}/t.db", connect_args={"check_same_thread": False}))
            mdb.Base.metadata.create_all(Session().get_bind())
            files = {}
            db = Session()
            for k in range(1, 5):
                iid = f"{k:032x}"
                files[iid] = f"{d}/ep{k}.mkv"
                _episode(files[iid], k)
                S.queue(db, iid, S.SEASON, "5" * 32, f"Show S01E0{k}")
            jobs = [j.id for j in db.query(mdb.SegmentJob).order_by(mdb.SegmentJob.id)]
            db.close()
            with mock.patch.object(S, "SessionLocal", Session), \
                    mock.patch.object(sub, "jellyfin_items", lambda db, ids: [{"Id": ids[0], "Path": files[ids[0]],
                                                                          "MediaSources": [{"Path": files[ids[0]]}]}]), \
                    mock.patch.object(sub, "local_path", lambda p, roots=None: Path(p)), \
                    mock.patch.object(watch_prefs, "household_languages", lambda db: ["eng"]):
                for job in jobs:
                    asyncio.run(S.run_job(job))
            db = Session()
            got = {int(r.jellyfin_item_id, 16): (r.start_ms / 1000, r.end_ms / 1000)
                   for r in db.query(mdb.MediaSegment).filter(mdb.MediaSegment.kind == "intro")}
            db.close()
        for k in range(1, 5):
            self.assertIn(k, got, f"episode {k} ({'dub' if k % 2 else 'original'} track first) got no Skip intro")
            s, e = got[k]
            self.assertTrue(abs(s - 20) <= 2.5 and abs(e - 60) <= 2.5, f"episode {k}: intro {s:.1f}-{e:.1f} s, its theme is 20-60 s")


if __name__ == "__main__":
    unittest.main()
