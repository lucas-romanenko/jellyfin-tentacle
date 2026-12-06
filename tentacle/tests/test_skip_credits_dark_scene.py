"""Skip credits (#984-#986): credits on black, and a dark final scene.

Run from the tentacle/ directory:  python -m unittest tests.test_skip_credits_dark_scene

When the sound gives nothing (the first episode read, a show whose end
music changes every week), the credits are where the end turns black
(segment_detect.credits_from_black: 85 % of a keyframe's pixels at or under
blackframe's threshold). read_ends asked for threshold=32, and black in a
video is luma 16, so a night scene at luma ~24 (a dark room, a lamp) counts
as black too: the scene is published as end credits, Up Next comes over it,
and "Skip credits" set to automatic skips it.

- A dark (not black) final scene isn't the end credits.
- The last minutes of a dark scene followed by credits on black: the credits
  start where the black does, not where the dark scene does.
- Credits on black are still found (unchanged).
"""
import asyncio
import os
import shutil
import subprocess
import unittest
from unittest import mock

from tmp_dirs import temp_dir

LENGTH = 120          # read_ends reads the last quarter: 90-120 s


def _video(path: str, parts: list) -> None:
    """parts [(kind, seconds)]: normal (luma ~110), dark (luma ~24 with a
    bright lamp in a corner), credits (black with white lines)."""
    def pic(kind, d):
        base = f"color=c=gray:s=320x180:r=10:d={d},format=yuv420p"
        if kind == "normal":
            return base + ",geq=lum='110+40*sin(X/20+T)':cb=128:cr=128"
        if kind == "dark":
            return base + (",geq=lum='24+8*sin(X*1.7+Y*2.3+T*5)':cb=128:cr=128,"
                           "drawbox=x=30:y=30:w=40:h=29:color=white:t=fill")
        return base + (",geq=lum=16:cb=128:cr=128,drawbox=x=100:y='mod(t*20\\,180)':w=120:h=8:color=white:t=fill,"
                       "drawbox=x=110:y='mod(t*20+40\\,180)':w=100:h=8:color=white:t=fill")
    fc = [f"{pic(k, d)}[v{i}]" for i, (k, d) in enumerate(parts)]
    fc.append("".join(f"[v{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=1:a=0[v]")
    fc.append(f"anoisesrc=d={LENGTH}:c=pink:seed=7:r=44100[a]")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-c:a", "libopus", "-b:a", "48k", path],
                   check=True)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class CreditsOnBlackNotADarkScene(unittest.TestCase):
    def setUp(self):
        self.d = temp_dir(self)
        p = mock.patch.dict(os.environ, {"DATA_DIR": self.d})
        p.start()
        self.addCleanup(p.stop)

    def _credits(self, parts):
        from services import segment_detect as D
        from services import segments as S
        path = f"{self.d}/ep.mkv"
        _video(path, parts)
        _, _, _, frames = asyncio.run(S.read_ends(path, False, LENGTH, "e" * 32))
        return D.credits_from_black(frames, LENGTH)

    def test_a_dark_final_scene_is_not_the_end_credits(self):
        got = self._credits([("normal", 80), ("dark", 40)])
        self.assertIsNone(got, f"a dark scene ({got[0]:.0f}-{got[1]:.0f} s) became the end credits: Up Next over it"
                          if got else "")

    def test_credits_after_a_dark_scene_start_where_the_black_does(self):
        got = self._credits([("normal", 75), ("dark", 25), ("credits", 20)])
        self.assertIsNotNone(got)
        self.assertGreaterEqual(got[0], 98, f"credits from {got[0]:.0f} s: the dark scene at 75-100 s was counted in")

    def test_credits_on_black_are_still_found(self):
        got = self._credits([("normal", 100), ("credits", 20)])
        self.assertIsNotNone(got)
        self.assertAlmostEqual(100, got[0], delta=2.5)


if __name__ == "__main__":
    unittest.main()
