"""Skip ad break (#875): the detector over made-up series, the queue, the
read through ffmpeg, the rows the plugin gets, and the tidying.

Everything here is invented: no broadcast, no real fingerprint."""
import io
import json
import os
import random
import shutil
import subprocess
import unittest
from array import array
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tmp_dirs import temp_dir
from services import ad_breaks as A
from services import ad_detect as D


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _id(n: int) -> str:
    return f"{n:032x}"


def _logo(duration: int, off: list) -> list:
    """Logo scores a second: 0.8 where the logo shows, 0.02 in the `off` spans."""
    return [0.02 if any(a <= t < b for a, b in off) else 0.8 for t in range(duration)]


def _black(t: float) -> tuple:
    return (t - 0.25, t + 0.25)


def _at(t: float) -> int:
    return int(t / D.POINT_S)


class Rules(unittest.TestCase):
    def test_first_and_last_minute_and_length(self):
        self.assertEqual(D.rules([(10, 100, "repeat")], 3600), [(60, 100, "repeat")])
        self.assertEqual(D.rules([(3500, 3590, "repeat")], 3600), [(3500, 3540, "repeat")])
        self.assertEqual(D.rules([(100, 115, "repeat")], 3600), [])          # under 20 s
        self.assertEqual(D.rules([(100, 700, "repeat")], 3600), [])          # over 8 min
        self.assertEqual(D.rules([(100, 580, "repeat")], 3600), [(100, 580, "repeat")])


class Detect(unittest.TestCase):
    def test_repeat_grows_to_the_black_frames_and_ends_a_second_early(self):
        logo = _logo(3600, [(1000, 1150)])
        runs = [(1030, 1120, "other", 2500)]
        got = D.detect(3600, [_black(1000), _black(1150)], [], logo, runs, "me")
        self.assertEqual(got, [(1000.0, 1149.0, "repeat")])

    def test_a_shows_opening_at_the_same_place_elsewhere_is_no_ad(self):
        logo = _logo(3600, [(1000, 1150)])
        runs = [(1030, 1120, "other", 1050)]
        self.assertEqual(D.detect(3600, [_black(1000), _black(1150)], [], logo, runs, "me"), [])

    def test_a_kept_ad_has_no_place_and_counts(self):
        logo = _logo(3600, [(1000, 1150)])
        runs = [(1030, 1120, "kept ads", None)]
        self.assertEqual(len(D.detect(3600, [_black(1000), _black(1150)], [], logo, runs, "me")), 1)

    def test_black_and_silence_chain_while_the_logo_is_off(self):
        cuts = [2000, 2030, 2060, 2090, 2120]
        blacks = [_black(t) for t in cuts]
        quiet = [(t - 0.3, t + 0.3) for t in cuts]
        got = D.detect(3600, blacks, quiet, _logo(3600, [(1995, 2125)]), [], "me")
        self.assertEqual(got, [(2000.0, 2119.0, "black_silence")])
        # the same cuts with the logo on: a scene in the game, no break
        self.assertEqual(D.detect(3600, blacks, quiet, _logo(3600, []), [], "me"), [])

    def test_silences_from_loudness(self):
        rms = [-20.0] * 10 + [-70.0] * 3 + [-20.0] * 10 + [-70.0] * 1 + [-20.0]
        self.assertEqual([(round(a, 1), round(b, 1)) for a, b in D.silences(rms)], [(1.0, 1.3)])


class Matching(unittest.TestCase):
    def setUp(self):
        self.rnd = random.Random(875)

    def _points(self, n):
        return array("I", (self.rnd.getrandbits(32) for _ in range(n)))

    def test_a_stretch_airing_elsewhere_is_found_where_it_is(self):
        a, b = self._points(30000), self._points(30000)
        b[20000:20500] = a[10000:10500]
        m = D.Matcher("me", a)
        found = m.add("other", b)
        self.assertEqual(len(found), 1)
        s, e, partner, ps = found[0][:4]
        self.assertAlmostEqual(s, 10000 * D.POINT_S, delta=1)
        self.assertAlmostEqual(e, 10500 * D.POINT_S, delta=2)
        self.assertAlmostEqual(ps, 20000 * D.POINT_S, delta=1)
        self.assertEqual(m.runs[-1][2], "other")

    def test_a_repeat_within_the_recording(self):
        a = self._points(30000)
        a[5000:5500] = a[1000:1500]
        m = D.Matcher("me", a)
        self.assertTrue(any(abs(s - 1000 * D.POINT_S) < 2 or abs(s - 5000 * D.POINT_S) < 2 for s, *_ in m.runs))

    def test_a_point_common_in_one_source_says_nothing(self):
        a, b = self._points(5000), self._points(5000)
        for i in range(0, 5000, 50):
            a[i] = b[i] = 7                      # silence: the same point everywhere
        self.assertEqual(D.Matcher("me", a).add("other", b), [])


class ProgrammeTwice(unittest.TestCase):
    """The programme itself in two recordings isn't an ad: the end of one recording is
    the start of the next (padding), or the same episode or game is recorded again."""

    setUp, _points = Matching.setUp, Matching._points

    def _breaks(self, me, other, off=()):
        m = D.Matcher("me", me)
        m.add("other", other)
        seconds = int(len(me) * D.POINT_S)
        blacks = [_black(t) for a, b in off for t in (a, b)]
        return [(s, e) for s, e, _ in D.detect(seconds, blacks, [], _logo(seconds, list(off)), m.runs, "me")]

    def _same(self, got, want):
        self.assertEqual(len(got), len(want), got)
        for g, w in zip(got, want):
            self.assertAlmostEqual(g[0], w[0], delta=2)
            self.assertAlmostEqual(g[1], w[1], delta=2)

    def test_the_end_of_one_recording_is_the_start_of_the_next(self):
        for shared in (100, 300, 420):
            first, second = self._points(_at(1920)), self._points(_at(1920))
            second[:_at(shared)] = first[-_at(shared):]
            self.assertEqual(self._breaks(first, second), [], shared)
            self.assertEqual(self._breaks(second, first), [], shared)

    def test_an_ad_beside_the_shared_part_is_still_found(self):
        first, second = self._points(_at(1920)), self._points(_at(1920))
        second[:_at(300)] = first[-_at(300):]
        second[_at(900):_at(960)] = first[_at(700):_at(760)]
        self._same(self._breaks(first, second), [(700, 759)])
        self._same(self._breaks(second, first), [(900, 959)])

    def test_an_episode_shown_again_with_other_ads(self):
        # three parts of 6 min; the second showing starts 2 min later and its breaks are longer
        parts = [self._points(_at(360)) for _ in range(3)]
        ad = self._points(_at(60))

        def showing(lead, ads):
            out = self._points(_at(lead))
            for i, part in enumerate(parts):
                out.extend(part)
                out.extend(self._points(_at(ads)))
                if i == 1:
                    out.extend(ad)
                    out.extend(self._points(_at(ads)))
            out.extend(self._points(_at(300)))
            return out
        one, two = showing(300, 120), showing(420, 200)
        # only the ad both showings carry: 300 + 360 + 120 + 360 + 120 = 1260 in the first
        self._same(self._breaks(one, two), [(1260, 1319)])

    def test_a_show_that_repeats_all_day_in_one_recording(self):
        show = self._points(_at(1800))
        rec = array("I", show + show + show[:_at(400)])
        self.assertEqual(self._breaks(rec, self._points(_at(600))), [])

    def test_two_minutes_of_ads_in_the_same_order_still_count(self):
        a, b = self._points(_at(3600)), self._points(_at(3600))
        b[_at(2500):_at(2620)] = a[_at(1000):_at(1120)]
        self._same(self._breaks(a, b, off=[(1000, 1120)]), [(1000, 1119)])


class Logo(unittest.TestCase):
    def test_a_still_corner_is_the_logo(self):
        from PIL import Image, ImageDraw
        rnd = random.Random(1)
        maps = []
        for i in range(40):
            im = Image.new("L", (D.W, D.H), 0)
            d = ImageDraw.Draw(im)
            for _ in range(20):                  # a moving picture
                x, y = rnd.randrange(D.W - 40), rnd.randrange(D.H - 40)
                d.rectangle((x, y, x + rnd.randrange(5, 40), y + rnd.randrange(5, 40)), fill=rnd.randrange(256))
            d.rectangle((280, 10, 310, 30), outline=255, width=2)   # the station logo
            maps.append(D.edges(im.tobytes()))
        mask = D.logo_mask(maps)
        self.assertGreater(D.logo_score(maps[0], mask), 0.8)
        blank = D.edges(bytes(D.W * D.H))
        self.assertLess(D.logo_score(blank, mask), 0.1)
        self.assertEqual(D.unpack(D.pack(blank)), blank)


class Queue(unittest.TestCase):
    def setUp(self):
        from models.database import RecordingCheck
        self.db = _db()
        for n, state in [(1, "ok"), (2, "retimed"), (3, "not_fixed"), (4, "no_window")]:
            self.db.add(RecordingCheck(item_id=_id(n), state=state))
        self.db.commit()

    def _item(self, n, day):
        return {"Id": _id(n), "Name": f"Game {n}", "DateCreated": f"2026-12-{day:02d}T20:00:00.0000000Z"}

    def test_only_checked_recordings_newest_first(self):
        from models.database import AdBreakJob
        items = [self._item(1, 1), self._item(2, 3), self._item(3, 4), self._item(4, 2), self._item(5, 5)]
        self.assertEqual(A.queue_new(self.db, items), 3)       # 3: not fixed, 5: not checked yet
        self.assertEqual(A.queue_new(self.db, items), 0)       # once
        self.assertEqual(A.next_job(self.db).jellyfin_item_id, _id(2))
        job = A.next_job(self.db)
        job.state = "done"
        self.db.commit()
        self.assertEqual(A.next_job(self.db).jellyfin_item_id, _id(4))
        self.assertEqual({j.jellyfin_item_id for j in self.db.query(AdBreakJob)}, {_id(1), _id(2), _id(4)})

    def test_a_read_on_another_clock_is_read_again_once(self):
        def rec(n, seconds):
            return {"Id": _id(n), "RunTimeTicks": int(seconds * 1e7)}
        recs = [rec(1, 13881), rec(2, 7954), rec(3, 13881)]
        with mock.patch.dict(os.environ, {"DATA_DIR": temp_dir(self)}):
            for n, took in ((1, 18584), (2, 7960), (3, 18584)):
                self.db.add(A.AdBreakJob(jellyfin_item_id=_id(n), state="done", duration_s=took, attempts=1))
                A.save_features(_id(n), took, [], [], [], b"")
            self.db.commit()
            for n in (1, 2):                                          # kept by a version that didn't note its clock
                f = A._dir() / f"{_id(n)}.json"
                kept = json.loads(f.read_text())
                kept.pop("clock")
                f.write_text(json.dumps(kept))
            self.assertEqual(A.requeue_off_clock(self.db, recs), 1)
            states = {j.jellyfin_item_id: j.state for j in self.db.query(A.AdBreakJob)}
            self.assertEqual(states, {_id(1): "queued", _id(2): "done", _id(3): "done"})

    def test_a_failed_read_waits_a_day(self):
        A.queue_new(self.db, [self._item(1, 1)])
        job = A.next_job(self.db)
        job.state, job.attempts, job.finished_at = "failed", 1, datetime.utcnow()
        self.db.commit()
        self.assertIsNone(A.next_job(self.db))
        job.finished_at = datetime.utcnow() - timedelta(days=2)
        self.db.commit()
        self.assertEqual(A.next_job(self.db).id, job.id)
        job.attempts = A.MAX_ATTEMPTS
        self.db.commit()
        self.assertIsNone(A.next_job(self.db))


class WorkOut(unittest.TestCase):
    """Kept series → rows; a recording that goes leaves its ads behind."""

    def setUp(self):
        self.data = temp_dir(self)
        env = mock.patch.dict(os.environ, {"DATA_DIR": self.data})
        env.start()
        self.addCleanup(env.stop)
        self.db = _db()
        self.rnd = random.Random(42)

    def _fp(self, seconds):
        return array("I", (self.rnd.getrandbits(32) for _ in range(_at(seconds))))

    def _keep(self, n, fp, day, off=()):
        from models.database import AdBreakJob
        blacks = [_black(t) for a, b in off for t in (a, b)]
        A.save_features(_id(n), 3600, blacks, [], _logo(3600, list(off)), fp.tobytes())
        self.db.add(AdBreakJob(jellyfin_item_id=_id(n), name=f"Game {n}", state="done",
                               recorded_at=datetime(2026, 12, day)))
        self.db.commit()

    def test_an_ad_airing_in_two_recordings(self):
        me, other = self._fp(3600), self._fp(3600)
        other[_at(2500):_at(2590)] = me[_at(1030):_at(1120)]
        self._keep(1, me, 2, off=[(1000, 1150)])
        self._keep(2, other, 1)
        self.assertTrue(A.work_out(self.db, _id(1)))
        self.assertFalse(A.work_out(self.db, _id(1)))          # same again: nothing changed
        rows = A.for_item(self.db, _id(1))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "Commercial")
        self.assertEqual(rows[0]["source"], "repeat")
        self.assertAlmostEqual(rows[0]["start_ms"], 1_000_000, delta=500)
        self.assertAlmostEqual(rows[0]["end_ms"], 1_149_000, delta=500)
        # the plugin's route gives it with the intros and credits (dashes or not)
        from routers.subtitles import segments_for
        dashed = "-".join([_id(1)[:8], _id(1)[8:12], _id(1)[12:16], _id(1)[16:20], _id(1)[20:]])
        self.assertEqual(segments_for(dashed, db=self.db)["segments"], rows)

        # Recording 1 is deleted: its ad is kept, and found in a later recording
        # even after the one it aired in first is gone too.
        self.assertEqual(A.forget(self.db, [_id(1), _id(2)]), 2)
        self.assertEqual(A.for_item(self.db, _id(1)), [])
        self.assertFalse((Path(self.data) / "cache/ad_breaks" / f"{_id(1)}.json").exists())
        self.assertTrue((Path(self.data) / "cache/ad_breaks/ads" / f"{_id(1)}.fp").exists())
        later = self._fp(3600)
        later[_at(1830):_at(1920)] = me[_at(1030):_at(1120)]
        self._keep(3, later, 3, off=[(1800, 1950)])
        self.assertTrue(A.work_out(self.db, _id(3)))
        self.assertEqual([(r["start_ms"] // 1000, r["source"]) for r in A.for_item(self.db, _id(3))],
                         [(1800, "repeat")])

    def test_kept_ads_are_capped(self):
        from models.database import AdBreak
        with mock.patch.object(A, "MAX_PIECES", 2):
            for n in range(1, 5):
                fp = self._fp(3600)
                self._keep(n, fp, n, off=[(1000, 1150)])
                self.db.add(AdBreak(jellyfin_item_id=_id(n), start_ms=1_000_000, end_ms=1_100_000, how="repeat"))
                self.db.commit()
                A.forget(self.db, [_id(n)])
                os.utime(Path(self.data) / "cache/ad_breaks/ads" / f"{_id(n)}.fp", (n * 1000, n * 1000))
        self.assertEqual(len(list((Path(self.data) / "cache/ad_breaks/ads").glob("*.fp"))), 2)

    def test_prune_forgets_what_jellyfin_no_longer_has(self):
        self._keep(1, self._fp(600), 1)
        self._keep(2, self._fp(600), 2)
        with mock.patch("services.subtitles._jellyfin", return_value=("http://jf", "key")), \
                mock.patch("services.segments._known_ids", return_value={_id(1)}):
            self.assertEqual(A.prune(self.db), 1)
        self.assertIsNotNone(A.load_features(_id(1)))
        self.assertIsNone(A.load_features(_id(2)))
        with mock.patch("services.subtitles._jellyfin", return_value=("http://jf", "key")), \
                mock.patch("services.segments._known_ids", side_effect=OSError("down")):
            self.assertEqual(A.prune(self.db), 0)


class _Response:
    def __init__(self, data, offset):
        self.body, self.status_code, self.closed = io.BytesIO(data[offset:]), 206, False

    def iter_content(self, n):
        while True:
            block = self.body.read(n)
            if not block:
                return
            yield block

    def close(self):
        self.closed = True


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class Scan(unittest.TestCase):
    """One ffmpeg pass over a made-up clip, fed in pieces, pausing once."""

    def test_reads_blacks_silence_logo_and_fingerprint_and_carries_on_after_a_pause(self):
        data_dir = temp_dir(self)
        clip = Path(temp_dir(self)) / "clip.ts"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=320x180:rate=25:d=12,drawbox=enable='between(t,5,7)':color=black:t=fill",
                        "-f", "lavfi", "-i", "sine=f=440:d=12,volume=enable='between(t,5,7)':volume=0",
                        "-c:v", "mpeg2video", "-c:a", "mp2", "-shortest", str(clip)], check=True)
        data = clip.read_bytes()
        opened, answers = [], iter([True, True, False])

        def open_at(offset):
            opened.append(offset)
            return _Response(data, offset)

        with mock.patch.dict(os.environ, {"DATA_DIR": data_dir}), mock.patch.object(A, "BUSY_LOOK_S", 0), \
                mock.patch.object(A, "QUIET_WAIT_S", 0.01), mock.patch.object(A, "CHUNK", 64 * 1024):
            got = A.scan(open_at, 12, lambda: next(answers, False))
            self.assertEqual(list((Path(data_dir) / "cache/ad_breaks/tmp").iterdir()), [])   # nothing left
        self.assertEqual(got["pauses"], 1)
        self.assertEqual(opened[0], 0)
        self.assertGreater(opened[1], 0)                              # carried on, not from the start
        self.assertEqual(got["read_bytes"], len(data))
        self.assertAlmostEqual(got["duration"], 12, delta=0.5)
        self.assertTrue(any(4.5 < s < 5.5 and 6.5 < e < 7.5 for s, e in got["blacks"]), got["blacks"])
        self.assertTrue(any(4.5 < s < 5.5 and 6.5 < e < 7.5 for s, e in got["quiet"]), got["quiet"])
        self.assertIn(len(got["logo"]), (12, 13))
        self.assertGreater(len(got["fp_raw"]), 0)

    def _clip(self, *times):
        """90 s, black and silent at 60-64, cut in quarters sent in the given order."""
        clip = Path(temp_dir(self)) / "clip.ts"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=320x180:rate=25:d=90,drawbox=enable='between(t,60,64)':color=black:t=fill",
                        "-f", "lavfi", "-i", "sine=f=440:d=90,volume=enable='between(t,60,64)':volume=0",
                        "-c:v", "mpeg2video", "-g", "12", "-c:a", "mp2", "-shortest", str(clip)], check=True)
        data = clip.read_bytes()
        q = len(data) // 188 // 4 * 188
        return b"".join(data[q * i:q * (i + 1) if i < 3 else len(data)] for i in times)

    def _scan(self, data, duration=90, **kw):
        with mock.patch.dict(os.environ, {"DATA_DIR": temp_dir(self)}):
            return A.scan(lambda off: _Response(data, off), duration, lambda: False, **kw)

    def test_a_stretch_sent_twice_moves_no_break(self):
        # The provider sends a stretch again and the file's clock steps back:
        # players show the file's clock, so the break is still at 60 s.
        got = self._scan(self._clip(0, 1, 1, 2, 3))
        self.assertAlmostEqual(got["duration"], 90, delta=1)
        self.assertTrue(any(59 < s < 61 and 63 < e < 65 for s, e in got["blacks"]), got["blacks"])
        self.assertTrue(any(59 < s < 61 and 63 < e < 65 for s, e in got["quiet"]), got["quiet"])
        self.assertAlmostEqual(len(got["logo"]), 90, delta=2)

    def test_a_clock_that_leaps_ahead_is_read_evened_out(self):
        data = self._clip(0, 1, 2, 3)
        with mock.patch.object(A, "JUMP_SLACK_S", 10):
            with self.assertRaises(A.ClockJumps):
                self._scan(data, duration=20)
            got = self._scan(data, duration=20, file_clock=False)
        self.assertAlmostEqual(got["duration"], 90, delta=1)
        self.assertEqual(got["clock"], "even")

    def test_the_key_never_on_a_command_line(self):
        cmd = " ".join(A.ffmpeg_cmd("/tmp/x", True))
        self.assertIn("pipe:0", cmd)
        self.assertNotIn("api_key", cmd)
        self.assertNotIn("http", cmd)
        self.assertEqual(A.ffmpeg_cmd("/tmp/x", True)[:3], ["nice", "-n", "19"])
