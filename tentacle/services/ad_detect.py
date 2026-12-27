"""Where the ad breaks are in a Live TV recording, from its own sound and pictures (#875).

No other program: ffmpeg (already in the image) gives four series for the
whole recording (services/ad_breaks.py reads them), and this module only
works on those numbers:
- **black frames** (blackdetect on a 320x180 grey picture),
- **loudness** every 0.1 s (silence: under SILENCE_DB for at least 0.2 s),
- **the station logo**: pixels that are an edge in most of the recording's
  pictures are its logo (score bug, channel bug); each second's picture
  scores how many of them are edges, and "logo off" is a score far under
  its usual level,
- **an audio fingerprint** (chromaprint: one 32-bit point every ~0.124 s).

How the breaks are found (the research's "5. Combined", measured on three
hand-marked hockey recordings: 52 of 58 breaks, 10 s of game play skipped):
- **Repetition is the core**: an ad airs again, in this recording or in
  another one, so stretches of sound that occur elsewhere too (6 s or more)
  are ads. Not the same place in two recordings, though: that is a show's
  opening, not an ad. Nor the programme itself, aired or recorded twice
  (_programme_twice). Pieces kept from deleted recordings count as well.
- Each repeated core (15 s or more of repeats within 45 s gaps) grows to
  the black frames around it while the logo stays off.
- Plus chains of black frames with silence, spaced like ads (at most
  MAX_GAP_S apart, at least 3, spanning 25 s), whose gaps are mostly
  logo-free.
- Then each break ends 1 s early (a skip never eats the first second of
  play), nothing in the first and last minute, and only breaks of 20 s to
  8 min are kept.
"""
import zlib
from array import array
from collections import defaultdict
from typing import Iterable, Optional

# chromaprint (ffmpeg's muxer, its default algorithm): a point every 4096/3 samples at 11025 Hz
POINT_S = 4096 / 3 / 11025
RMS_STEP_S = 0.1
SILENCE_DB = -55.0
SILENCE_MIN_S = 0.2
NEAR_S = 0.6                 # black and silence this close are one boundary
MAX_GAP_S = 125              # two boundaries of one break are at most this far apart
MIN_BOUNDARIES, MIN_CHAIN_S = 3, 25
GAP_LOGO_OFF = 0.6           # a gap in a black+silence chain: logo off this much of it
REACH_S = 65                 # a repeated core grows to black frames this far out…
GROW_LOGO_OFF = 0.8          # …while the logo is off this much of the way
CORE_MIN_S = 15              # repeats within a core add up to at least this
CORE_GAP_S = 45
REPEAT_MIN_S = 6             # a repeat lasts at least this
SAME_PLACE_S = 90            # a repeat at the same place in another recording: a show's opening
LONG_S = 150                 # one repeat longer than this is the programme again, not ads
LONG_GAP_S = 10              # …also with gaps this short in it
SHARED = 0.8                 # a repeat filling this much of what two recordings share: one airing in both
MIN_SEP_S = 90               # within one recording, a repeat further away than this
MAX_PER_SOURCE = 8           # a point found more often in one source is too common (silence, a hum)
MAX_BITS_PER_8 = 8 * 11      # a run carries on while 8 points differ in no more than this many bits
END_EARLY_S = 1.0
EDGE_PAD_S = 60
MIN_BREAK_S, MAX_BREAK_S = 20, 480

# Logo
W, H = 320, 180
EDGE = 48                    # FIND_EDGES value counted as an edge
LOGO_SAMPLES = 250
LOGO_SHARE = 0.45            # a pixel that is an edge in this share of the samples is the logo
LOGO_BORDER = 3


def merge(spans: Iterable, gap: float = 0.0) -> list:
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def silences(rms: list, step: float = RMS_STEP_S) -> list:
    """Silent stretches from the loudness series (dBFS every `step` s)."""
    out, start = [], None
    for i, v in enumerate(list(rms) + [0.0]):
        t = i * step
        if v < SILENCE_DB:
            if start is None:
                start = t
        else:
            if start is not None and t - start >= SILENCE_MIN_S:
                out.append((start, t))
            start = None
    return out


def boundaries(blacks: list, quiet: list) -> list:
    """Black frames with silence at the same moment: where one ad meets the next."""
    pts = sorted((s + e) / 2 for s, e in blacks if any(a - NEAR_S <= e and b + NEAR_S >= s for a, b in quiet))
    out = []
    for p in pts:
        if not out or p - out[-1] >= 3:
            out.append(p)
    return out


def logo_off(scores: list) -> list:
    """Per second: True where the logo is gone (median of 5 s under 45% of its usual level)."""
    n = len(scores)
    sm = []
    for i in range(n):
        w = sorted(scores[max(0, i - 2): i + 3])
        sm.append(w[len(w) // 2])
    if not n:
        return []
    thr = sorted(sm)[int(n * 0.75)] * 0.45
    return [v < thr for v in sm]


def _off_share(off: list, a: float, b: float) -> float:
    a, b = int(max(0, a)), int(min(len(off), b))
    return sum(off[a:b]) / max(1, b - a)


def black_silence_chains(points: list, off: list) -> list:
    out, cur = [], []

    def close():
        if len(cur) >= MIN_BOUNDARIES and cur[-1] - cur[0] >= MIN_CHAIN_S:
            out.append((cur[0], cur[-1]))

    for p in points:
        if cur and (p - cur[-1] > MAX_GAP_S or _off_share(off, cur[-1], p) < GAP_LOGO_OFF):
            close()
            cur = []
        cur.append(p)
    close()
    return out


def not_openings(runs: list, me) -> list:
    """Repeats, less the ones at the same place in another recording (a show's opening).
    A run: (start s, end s, partner, partner's start s or None for a kept ad piece)."""
    return merge([(s, e) for s, e, partner, ps in runs
                  if e - s >= REPEAT_MIN_S and not (partner != me and ps is not None and abs(ps - s) < SAME_PLACE_S)],
                 gap=1.0)


def grown_cores(rep: list, blacks: list, off: list) -> list:
    """Repeated cores, grown to the black frames around them while the logo stays off."""
    blk = sorted((s + e) / 2 for s, e in blacks)
    out = []
    for s, e in merge(rep, gap=CORE_GAP_S):
        if sum(min(e, y) - max(s, x) for x, y in rep if y > s and x < e) < CORE_MIN_S:
            continue
        while True:
            c = [b for b in blk if s - REACH_S <= b <= s + 3 and _off_share(off, b, s) >= GROW_LOGO_OFF]
            if not c or min(c) >= s - 1:
                if c:
                    s = min(c)
                break
            s = min(c)
        while True:
            c = [b for b in blk if e - 3 <= b <= e + REACH_S and _off_share(off, e, b) >= GROW_LOGO_OFF]
            if not c or max(c) <= e + 1:
                if c:
                    e = max(c)
                break
            e = max(c)
        out.append((s, e))
    return merge(out, gap=5)


def rules(breaks: list, duration: float) -> list:
    """Nothing in the first and last minute; 20 s to 8 min."""
    out = []
    for s, e, *how in breaks:
        s, e = max(s, EDGE_PAD_S), min(e, duration - EDGE_PAD_S)
        if MIN_BREAK_S <= e - s <= MAX_BREAK_S:
            out.append((round(s, 1), round(e, 1), *how))
    return out


def detect(duration: float, blacks: list, quiet: list, logo: list, runs: list, me) -> list:
    """The breaks: [(start s, end s, "repeat" | "black_silence")], sorted.
    quiet: silences(rms) (kept per recording instead of the loudness series)."""
    off = logo_off(logo)
    cores = grown_cores(not_openings(runs, me), blacks, off)
    chains = black_silence_chains(boundaries(blacks, quiet), off)
    out = []
    for s, e in merge(cores + chains, gap=5):
        how = "repeat" if any(cs < e and ce > s for cs, ce in cores) else "black_silence"
        out.append((s, e - END_EARLY_S, how))
    return rules(out, duration)


# ── Repetition ──────────────────────────────────────────────────────────────

def _counts(points) -> dict:
    c = defaultdict(int)
    for v in points:
        c[v] += 1
    return c


def _programme_twice(found: list, na: int, nb: int) -> set:
    """Which of `found` (Matcher.add's repeats in one other recording) are the
    programme itself and not ads, by their index:
    - a repeat of over LONG_S in one piece: an episode or a game shown again.
      Ads come back one or a few at a time, in another order;
    - one that fills the whole time the two recordings share: the end of one is
      the start of the next (padding on both sides of a change of programme).
    na, nb: how many points the two recordings have."""
    lines, out = [], set()
    for i in sorted(range(len(found)), key=lambda i: (found[i][6], found[i][4])):
        off = found[i][6]
        if lines and off - lines[-1][1] <= int(1 / POINT_S):        # the same line, a point or two aside
            lines[-1][0].append(i)
            lines[-1][1] = off
        else:
            lines.append([[i], off])
    for ids, off in lines:
        stretches = merge([(found[i][4], found[i][5]) for i in ids], gap=LONG_GAP_S / POINT_S)
        shared = min(na, nb - off) - max(0, -off)
        if sum(b - a for a, b in merge([(found[i][4], found[i][5]) for i in ids])) >= SHARED * shared:
            out.update(ids)
            continue
        for a, b in stretches:
            if (b - a) * POINT_S > LONG_S:
                out.update(i for i in ids if a <= found[i][4] and found[i][5] <= b)
    return out


class Matcher:
    """This recording's fingerprint, matched against itself and other sources
    one at a time (another recording, or the kept ad pieces), so memory holds
    one partner at a time. Points that occur more than MAX_PER_SOURCE times in
    one source say nothing (silence, a hum): that source's occurrences of them
    are left out, so a common ad still counts when there are many recordings."""

    def __init__(self, me, points):
        self.me = me
        self.a = array("I", points)
        self.pos = defaultdict(list)
        for i, v in enumerate(self.a):
            self.pos[v].append(i)
        self.mine = {v: p for v, p in self.pos.items() if len(p) <= MAX_PER_SOURCE}
        self.runs = []
        self.add(me, self.a, placed=True)

    def add(self, partner, points, placed: bool = True, cap: int = MAX_PER_SOURCE) -> list:
        """Repeats of this recording in `points`: [(start s, end s, partner, partner start s or None)].
        `placed`: the points are a recording's (a position means something); kept pieces aren't.
        `cap`: how often a point may occur in `points` (kept pieces hold the same ad many times)."""
        a, b = self.a, points
        same = partner == self.me
        min_sep = int(MIN_SEP_S / POINT_S)
        min_len = int(REPEAT_MIN_S / POINT_S)
        mine = self.mine
        theirs = defaultdict(list)
        for j, v in enumerate(b):
            if v in mine:
                theirs[v].append(j)
        votes = defaultdict(list)
        for v, js in theirs.items():
            if len(js) > cap:
                continue
            for i in mine[v]:
                for j in js:
                    if same and abs(j - i) < min_sep:
                        continue
                    votes[j - i].append(i)
        found = []
        pc = int.bit_count
        na, nb = len(a), len(b)

        def good(i, off):
            j = i + off
            if i < 0 or j < 0 or i >= na or j >= nb:
                return False
            return sum(pc(a[i + t] ^ b[j + t]) for t in range(8) if i + t < na and j + t < nb) <= MAX_BITS_PER_8

        for off, seeds in votes.items():
            if len(seeds) < 3:
                continue
            seeds.sort()
            groups, cur = [], [seeds[0]]
            for s in seeds[1:]:
                if s - cur[-1] > min_len:
                    groups.append(cur)
                    cur = [s]
                else:
                    cur.append(s)
            groups.append(cur)
            for g in groups:
                if len(g) < 3:
                    continue
                lo, hi = g[0], g[-1]
                while good(lo - 1, off):
                    lo -= 1
                while good(hi + 1, off):
                    hi += 1
                hi += 7
                if hi - lo >= min_len:
                    found.append((lo * POINT_S, hi * POINT_S, partner, (lo + off) * POINT_S if placed else None,
                                  lo, hi, off))
        found.sort()
        if placed:
            twice = _programme_twice(found, na, nb)
            found = [f for i, f in enumerate(found) if i not in twice]
        self.runs += [f[:4] for f in found]
        return found


def piece(points, lo: int, hi: int) -> bytes:
    """A stretch of a fingerprint, kept as bytes (an ad piece)."""
    return array("I", points[max(0, lo):hi]).tobytes()


def points_of(raw: bytes) -> array:
    a = array("I")
    a.frombytes(raw[: len(raw) // 4 * 4])
    return a


# ── Logo ────────────────────────────────────────────────────────────────────

def edges(gray: bytes) -> bytes:
    """A 320x180 grey picture's edge map, 1 bit a pixel (7200 bytes)."""
    from PIL import Image, ImageFilter
    im = Image.frombytes("L", (W, H), gray).filter(ImageFilter.FIND_EDGES)
    return im.point(lambda v: 255 if v > EDGE else 0).convert("1").tobytes()


def logo_mask(samples: list) -> Optional[bytes]:
    """The logo: pixels that are an edge in LOGO_SHARE of the sampled edge maps
    (the outer LOGO_BORDER pixels left out). None without samples."""
    if not samples:
        return None
    from PIL import Image, ImageChops
    samples = samples[:LOGO_SAMPLES]               # counts stay below 256: an "L" picture holds them
    acc = Image.new("L", (W, H), 0)
    for raw in samples:
        acc = ImageChops.add(acc, Image.frombytes("1", (W, H), raw).convert("L").point(lambda v: 1 if v else 0))
    need = LOGO_SHARE * len(samples)
    mask = acc.point(lambda v: 255 if v >= need else 0).convert("L")
    border = Image.new("L", (W, H), 0)
    border.paste(255, (LOGO_BORDER, LOGO_BORDER, W - LOGO_BORDER, H - LOGO_BORDER))
    return ImageChops.multiply(mask, border).convert("1").tobytes()


def logo_score(edge_map: bytes, mask: Optional[bytes]) -> float:
    """Share of the logo's pixels that are edges in this picture."""
    if not mask:
        return 0.0
    n = int.from_bytes(mask, "big").bit_count()
    if not n:
        return 0.0
    both = int.from_bytes(edge_map, "big") & int.from_bytes(mask, "big")
    return round(both.bit_count() / n, 3)


def pack(edge_map: bytes) -> bytes:
    return zlib.compress(edge_map, 1)


def unpack(raw: bytes) -> bytes:
    return zlib.decompress(raw)
