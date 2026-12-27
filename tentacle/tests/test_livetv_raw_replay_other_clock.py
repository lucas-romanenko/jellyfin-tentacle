"""A re-dial the panel sends to another edge group replays the same frames on
that group's clock (#949).

Run from the tentacle/ directory:  python -m unittest discover -s tests

On a "newest connection wins" line every cut is re-dialled, and the panel's
302 picks an edge server; the edge groups are separate muxers of the same
encode. A replay from another group carries the very frames already sent, but
its PTS/DTS and PCR sit a constant offset away (10.091 s on a live install)
and its continuity counters are its own, so no packet is byte-identical and
#368's join never proves: the whole replay (~20 s) went out again with a
timestamp step, ~300 times in a 2 h 45 min recording. It is joined on its
frames now: frames that went out whole are dropped, the rest continues on the
clock already sent. Every test also checks that nothing new is lost.
"""
import random
import unittest
from collections import Counter

from test_livetv_raw_replay_repeat import scripted, connection
from test_livetv_raw_reconnect import _play

VIDEO, AUDIO = 0x100, 0x101
WRAP = 1 << 33
FRAME = 3003            # 29.97 fps in 90 kHz
OTHER = 908190          # 10.091 s: the offset seen between two edge groups


def _ts(prefix: int, v: int) -> bytes:
    return bytes([(prefix << 4) | ((v >> 29) & 0x0E) | 1, (v >> 22) & 0xFF, ((v >> 14) & 0xFE) | 1,
                  (v >> 7) & 0xFF, ((v << 1) & 0xFE) | 1])


def _pcr(v: int) -> bytes:
    return bytes([v >> 25, (v >> 17) & 0xFF, (v >> 9) & 0xFF, (v >> 1) & 0xFF, ((v & 1) << 7) | 0x7E, 0])


def _cc(n: int, pid: int) -> int:
    """How many packets of `pid` come before packet n (see `mux`)."""
    u, k = divmod(n, 4)
    return 3 * u + {0: 0, 1: 1, 2: 2, 3: 2}[k] if pid == VIDEO else u + (1 if k == 3 else 0)


def mux(clock: int = 0, cc: int = 0):
    """Packet n of a channel muxed by one edge group: unit u = packets 4u..4u+3,
    video frame u (start with PCR, middle, middle) and audio frame u (one packet).
    The ES bytes are the same for every group; the clock and the counters are not."""
    def make(n: int) -> bytes:
        u, k = divmod(n, 4)
        if k == 2:
            pid = AUDIO
        else:
            pid = VIDEO
        c = (_cc(n, pid) + cc) & 0x0F
        es = bytes([0xEE if pid == VIDEO else 0xAA, k]) + u.to_bytes(4, "big")
        if k == 0:
            dts = (u * FRAME + clock) % WRAP
            head = bytes([0x47, 0x40 | (VIDEO >> 8), VIDEO & 0xFF, 0x30 | c, 7, 0x10]) + _pcr(dts)[:6]
            pes = b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + _ts(3, (dts + FRAME) % WRAP) + _ts(1, dts)
        elif k == 2:
            head = bytes([0x47, 0x40 | (AUDIO >> 8), AUDIO & 0xFF, 0x10 | c])
            pes = b"\x00\x00\x01\xc0\x00\x00\x80\x80\x05" + _ts(2, (u * FRAME + 1500 + clock) % WRAP)
        else:
            head, pes = bytes([0x47, VIDEO >> 8, VIDEO & 0xFF, 0x10 | c]), b""
        body = head + pes + es
        return body + bytes((u * 7 + k + j) & 0xFF for j in range(188 - len(body)))
    return make


def read(body: bytes):
    """Per packet: (pid, unit, part, counter, decode time or None, PCR or None)."""
    out = []
    for i in range(0, len(body) - 187, 188):
        p = body[i:i + 188]
        pid = (p[1] & 0x1F) << 8 | p[2]
        j = 4 + (1 + p[4] if p[3] & 0x20 else 0)
        pcr = None
        if p[3] & 0x20 and p[5] & 0x10:
            pcr = p[6] << 25 | p[7] << 17 | p[8] << 9 | p[9] << 1 | p[10] >> 7
        t = None
        if p[1] & 0x40:
            at = j + 14 if p[j + 7] & 0x40 else j + 9
            t = ((p[at] >> 1) & 7) << 30 | p[at + 1] << 22 | (p[at + 2] >> 1) << 15 | p[at + 3] << 7 | p[at + 4] >> 1
            j += 9 + p[j + 8]
        out.append((pid, int.from_bytes(p[j + 2:j + 6], "big"), p[j + 1], p[3] & 0x0F, t, pcr))
    return out


def split_mux(parts: int, clock: int = 0, cc: int = 0):
    """Video only, one frame = a start packet and 368 ES bytes after it; group
    `parts=3` carries them in 2 packets, `parts=4` in 3 (100 + 84 bytes in the
    last two, stuffed): the same ES cut into packets differently."""
    def es(u):
        return bytes((u * 13 + j) & 0xFF for j in range(165 + 368))
    def frames(u):
        e, c0 = es(u), (u * parts + cc)
        dts = (u * FRAME + clock) % WRAP
        start = (bytes([0x47, 0x40 | (VIDEO >> 8), VIDEO & 0xFF, 0x10 | (c0 & 0x0F)])
                 + b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + _ts(3, (dts + FRAME) % WRAP) + _ts(1, dts) + e[:165])
        rest, chunks = e[165:], ([184, 184] if parts == 3 else [184, 100, 84])
        out, at = [start], 0
        for k, n in enumerate(chunks, 1):
            c = (c0 + k) & 0x0F
            if n == 184:
                out.append(bytes([0x47, VIDEO >> 8, VIDEO & 0xFF, 0x10 | c]) + rest[at:at + n])
            else:
                af = 184 - n - 1
                out.append(bytes([0x47, VIDEO >> 8, VIDEO & 0xFF, 0x30 | c, af, 0]) + b"\xff" * (af - 1) + rest[at:at + n])
            at += n
        return out
    return lambda n: frames(n // parts)[n % parts], es


def es_by_frame(body: bytes) -> dict:
    """Each video frame's ES bytes as they came out, by its first ES byte ((13u) mod 256: one per frame)."""
    got, cur = {}, None
    for i in range(0, len(body) - 187, 188):
        p = body[i:i + 188]
        j = 4 + (1 + p[4] if p[3] & 0x20 else 0)
        if p[1] & 0x40:
            j += 9 + p[j + 8]
            cur = bytearray()
            got.setdefault(p[j], []).append(cur)
        if cur is not None:
            cur += p[j:]
    return got


class OtherClock(unittest.IsolatedAsyncioTestCase):
    async def _body(self, conns):
        body, *_ = await _play(scripted(conns))
        self.assertEqual(0, len(body) % 188, "only whole packets go out")
        return body

    def assertOnOneClock(self, got, msg=""):
        """Each PID's decode times only go forward and its counters run on."""
        for pid in (VIDEO, AUDIO):
            mine = [g for g in got if g[0] == pid]
            times = [g[4] for g in mine if g[4] is not None]
            # (a torn frame sent again whole repeats its own time once)
            self.assertTrue(all((b - a) % WRAP < WRAP // 2 for a, b in zip(times, times[1:])),
                            f"{msg}: pid {pid:#x} time went back")
            ccs = [g[3] for g in mine]
            self.assertTrue(all(b == (a + 1) & 0x0F for a, b in zip(ccs, ccs[1:])),
                            f"{msg}: pid {pid:#x} counters jump")
        pcrs = [g[5] for g in got if g[5] is not None]
        self.assertTrue(all((b - a) % WRAP < WRAP // 2 for a, b in zip(pcrs, pcrs[1:])), f"{msg}: PCR went back")

    async def test_a_replay_from_another_edge_group_goes_out_once_on_the_clock_sent(self):
        """0-399 sent by group A; the re-dial lands on group B (10.091 s away,
        other counters) and replays from 300. Nothing of 300-399 again."""
        body = await self._body([connection(0, 400, make=mux()),
                                 connection(300, 800, then_drop=False, make=mux(OTHER, cc=5))])
        self.assertEqual(b"".join(mux()(n) for n in range(800)), body)

    async def test_all_a_join_on_frames_drops_is_counted_as_skipped(self):
        """The session report's "MB sent again by the provider skipped": a
        join on frames drops most of the replay after the join, as it comes.
        Every byte that came and did not go out is counted."""
        import routers.livetv as livetv
        conns = [connection(0, 400, make=mux()), connection(300, 800, then_drop=False, make=mux(OTHER, cc=5))]
        body = await self._body(conns)
        self.assertEqual(800 * 188, len(body))
        last = livetv._recent_streams[-1]
        self.assertEqual(1, last["replays_joined"])
        self.assertEqual((400 + 500 - 800) * 188, last["replay_bytes_skipped"])

    async def test_the_offset_either_way_and_across_the_33_bit_wrap(self):
        for clock in (-OTHER, WRAP - 200 * FRAME, 95467 * 90000):
            body = await self._body([connection(0, 400, make=mux(WRAP - 100 * FRAME)),
                                     connection(320, 800, then_drop=False, make=mux(clock, cc=9))])
            self.assertEqual(b"".join(mux(WRAP - 100 * FRAME)(n) for n in range(800)), body, clock)

    async def test_a_frame_torn_by_the_drop_is_sent_again_whole_and_nothing_else(self):
        """The cut came after video frame 99's first packet: its copy goes out
        again whole (one frame repeated, never one lost)."""
        got = read(await self._body([connection(0, 397, make=mux()),
                                     connection(300, 800, then_drop=False, make=mux(OTHER, cc=5))]))
        video = [(u, k) for pid, u, k, *_ in got if pid == VIDEO]
        self.assertEqual(Counter({(99, 0): 2}), Counter(v for v in video if video.count(v) > 1))
        self.assertEqual({(u, k) for u in range(200) for k in (0, 1, 3)}, set(video), "content was lost")

    async def test_a_gap_on_another_clock_is_sent_as_it_came(self):
        """No frame of the new connection went out before: nothing to prove,
        nothing dropped (its clock step stays, as before)."""
        body = await self._body([connection(0, 400, make=mux()),
                                 connection(480, 800, then_drop=False, make=mux(OTHER, cc=5))])
        self.assertEqual(b"".join(mux()(n) for n in range(400)) + b"".join(mux(OTHER, 5)(n) for n in range(480, 800)),
                         body)

    async def test_a_replay_that_reaches_back_over_a_gap_on_another_clock_loses_nothing(self):
        """0-199 sent, a gap, 260-399 sent; the next connection (other group)
        replays from 160. 200-259 never went out: they go out now."""
        got = read(await self._body([connection(0, 200, make=mux()), connection(260, 400, make=mux()),
                                     connection(160, 800, then_drop=False, make=mux(OTHER, cc=3))]))
        units = Counter((pid, u, k) for pid, u, k, *_ in got)
        self.assertEqual({(pid, u, k) for n in range(800) for u, k in [divmod(n, 4)]
                          for pid in [AUDIO if k == 2 else VIDEO]}, set(units), "content was lost")
        self.assertEqual([], [x for x, c in units.items() if c > 1 and x[1] not in (49, 99)], "repeated")

    async def test_frames_that_match_at_two_offsets_are_not_joined(self):
        """Frames sent before, but stamped at two different offsets (a stretch
        looped with new times): no one clock is proven, so it goes out as it came."""
        a, b, again = mux(), mux(OTHER, cc=5), mux(OTHER + 100 * FRAME, cc=5)
        looped = [b(n) for n in range(300, 312)] + [again(n) for n in range(200, 240)] + [b(n) for n in range(400, 600)]
        body = await self._body([connection(0, 400, make=a),
                                 connection(0, len(looped), then_drop=False, make=looped.__getitem__)])
        self.assertEqual(b"".join(a(n) for n in range(400)) + b"".join(looped), body)

    async def test_a_torn_frame_cut_into_other_packets_loses_none_of_its_bytes(self):
        """Group A carries a frame's ES in 4 packets, group B in 3. The cut came
        after 3 of frame 40's 4 packets in A; B's copy has 3 packets too, but
        84 of its bytes never went out: it goes out again whole."""
        a, es = split_mux(4)
        b, _ = split_mux(3, OTHER, cc=7)
        body = await self._body([connection(0, 40 * 4 + 3, make=a),
                                 connection(30 * 3, 80 * 3, then_drop=False, make=b)])
        frames = es_by_frame(body)
        for u in range(80):
            self.assertIn(es(u), [bytes(x) for x in frames.get((u * 13) & 0xFF, [])], f"frame {u} incomplete")

    async def test_new_frames_after_the_clock_steps_back_are_not_taken_for_sent_ones(self):
        """Joined on frames 80-99, then the connection's clock steps back 100
        frames (a restream restart): its new frames 1000-1029 land on the times
        of frames sent whole. They differ, so they go out."""
        a, b = mux(), mux(OTHER, cc=5)
        restart = mux(OTHER - 980 * FRAME, cc=5)
        stream = [b(n) for n in range(320, 480)] + [restart(n) for n in range(4000, 4120)]
        got = read(await self._body([connection(0, 400, make=a),
                                     connection(0, len(stream), then_drop=False, make=stream.__getitem__)]))
        units = {u for pid, u, *_ in got if pid == VIDEO}
        self.assertLessEqual(set(range(1000, 1030)), units, "never-sent frames were dropped")

    async def test_a_frame_start_whose_timestamps_run_past_the_packet_does_not_break_the_stream(self):
        """A PES header pushed to the packet's end by a long adaptation field:
        the stream goes on (the packet goes out as it came)."""
        odd = (bytes([0x47, 0x41, 0x00, 0x30, 170, 0]) + b"\xff" * 169
               + b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + b"\x21\x00\x01\x00")
        self.assertEqual(188, len(odd))
        stream = [mux()(n) for n in range(200)] + [odd] + [mux()(n) for n in range(200, 400)]
        body = await self._body([connection(0, 300, make=stream.__getitem__),
                                 connection(250, len(stream), then_drop=False, make=stream.__getitem__)])
        self.assertEqual(b"".join(stream), body)

    def test_a_frame_that_never_ends_is_not_kept_in_memory(self):
        """One clear frame start, then a scrambled feed: what is kept of the
        open frame stays the same size."""
        import routers.livetv as livetv
        sp = livetv._ReplaySplicer(1, {"replays_joined": 0, "replay_bytes_skipped": 0})
        sp.sent(mux()(0))
        scrambled = bytes([0x47, VIDEO >> 8, VIDEO & 0xFF, 0xD0]) + b"\x5a" * 184
        for _ in range(50):
            sp.sent(scrambled * 1000)
        self.assertEqual(2, len(sp._es[VIDEO]))
        self.assertGreater(sp._es[VIDEO][1], 184 * 50000)     # counted, not kept

    async def test_random_cuts_and_edge_groups_lose_nothing_and_replays_repeat_at_most_torn_frames(self):
        rng = random.Random(949)
        groups = [(0, 0), (OTHER, 5), (-OTHER, 11), (WRAP - 3 * OTHER, 2)]
        for seed in range(400):
            conns, pos, sent, home, pure, redials = [], 0, set(), rng.choice(groups), True, 0
            for k in range(rng.randint(1, 6)):
                group = rng.choice(groups) if k else home
                if k:
                    redials += 1
                    kind = rng.choice(["replay", "replay", "replay", "gap", "seamless"])
                    start = (max(0, pos - rng.randint(60, 400)) if kind == "replay"
                             else pos + rng.randint(1, 80) if kind == "gap" else pos)
                    # a replay of fewer frames than the proof needs goes out as it came
                    pure = pure and kind == "replay" and pos - start >= 40
                else:
                    start = 0
                end = max(start + 4, pos + rng.randint(1, 600))
                conns.append(connection(start, end, make=mux(*group), piece=rng.randint(1, 4000)))
                sent |= set(range(start, end))
                pos = max(pos, end)
            conns[-1] = connection(start, end, then_drop=False, make=mux(*group), piece=700)
            got = read(await self._body(conns))
            units = Counter((pid, u, k) for pid, u, k, *_ in got)
            want = {(AUDIO if k == 2 else VIDEO, u, k) for n in sent for u, k in [divmod(n, 4)]}
            self.assertEqual(want, set(units), f"seed {seed}: content lost or invented")
            if pure:
                repeated = sum(c - 1 for c in units.values())
                # At most, per re-dial: a torn video frame (3 packets) and audio
                # frame (1) sent again whole, and the tail of a frame whose start
                # isn't in the connection (2: it may never have gone out, #520).
                self.assertLessEqual(repeated, 6 * redials, f"seed {seed}: {repeated} packets repeated")
                self.assertOnOneClock(got, f"seed {seed}")


PIECE = 120              # ES bytes of one sound frame ("AAC frame") below
PER_PES = 8


def _piece(u: int) -> bytes:
    """Sound frame u: like an AAC frame, no two alike."""
    return b"\xff\xf1" + u.to_bytes(4, "big") + random.Random(u).randbytes(PIECE - 6)


def repacked(begin: int, end: int, clock: int = 0, cc: int = 0, shift: int = 0, per_pes: int = PER_PES):
    """Units begin..end-1 of a channel as one edge group muxes them: a video
    frame (one packet) and a sound frame each. The sound goes out `per_pes`
    frames to a PES packet, begun at the units that are `shift` mod `per_pes`:
    groups pack the same sound at other places."""
    out, v, a = [], cc, cc
    pend = []
    def flush():
        nonlocal a
        if not pend:
            return
        es = b"".join(_piece(u) for u in pend)
        es = b"\x00\x00\x01\xc0\x00\x00\x80\x80\x05" + _ts(2, (pend[0] * FRAME + 1500 + clock) % WRAP) + es
        first = True
        while es:
            part, es = es[:184], es[184:]
            head = bytes([0x47, (0x40 if first else 0) | AUDIO >> 8, AUDIO & 0xFF])
            if len(part) == 184:
                out.append(head + bytes([0x10 | (a & 0x0F)]) + part)
            else:
                af = 183 - len(part)
                out.append(head + bytes([0x30 | (a & 0x0F), af]) + (b"\x00" + b"\xff" * (af - 1) if af else b"") + part)
            a, first = a + 1, False
        pend.clear()
    for u in range(begin, end):
        dts = (u * FRAME + clock) % WRAP
        head = bytes([0x47, 0x40 | (VIDEO >> 8), VIDEO & 0xFF, 0x10 | (v & 0x0F)])
        pes = b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + _ts(3, (dts + FRAME) % WRAP) + _ts(1, dts)
        body = head + pes + b"VIDEO" + u.to_bytes(4, "big")
        out.append(body + bytes((u * 7 + j) & 0xFF for j in range(188 - len(body))))
        v += 1
        if u % per_pes == shift:
            flush()
        if pend or u % per_pes == shift:
            pend.append(u)
    flush()
    return out


def sound_of(body: bytes) -> list:
    """The sound frames that came out, whole ones, in order; and the times of its PES."""
    es, times = bytearray(), []
    for i in range(0, len(body) - 187, 188):
        p = body[i:i + 188]
        if ((p[1] & 0x1F) << 8 | p[2]) != AUDIO:
            continue
        j = 4 + (1 + p[4] if p[3] & 0x20 else 0)
        if p[1] & 0x40:
            times.append(((p[j + 9] >> 1) & 7) << 30 | p[j + 10] << 22 | (p[j + 11] >> 1) << 15 | p[j + 12] << 7 | p[j + 13] >> 1)
            j += 9 + p[j + 8]
        es += p[j:]
    got, i = [], 0
    while (i := es.find(b"\xff\xf1", i)) >= 0:
        u = int.from_bytes(es[i + 2:i + 6], "big")
        if u < 100000 and bytes(es[i:i + PIECE]) == _piece(u):
            got.append(u)
            i += PIECE
        else:
            i += 1
    return got, times


class SoundPackedOtherwise(unittest.IsolatedAsyncioTestCase):
    """Another edge group sends the same sound cut into PES packets elsewhere
    (8 AAC frames each on a live install, begun 2 frames apart): no PES of
    its replay equals one sent, and up to 20 s of sound went out again at
    each join while the picture went on."""

    async def _sound(self, *conns):
        play = [connection(0, len(c), then_drop=k < len(conns) - 1, make=c.__getitem__) for k, c in enumerate(conns)]
        body, *_ = await _play(scripted(play))
        self.assertEqual(0, len(body) % 188)
        return sound_of(body)

    def assertOnce(self, got, times, first, last, joins=1):
        """All of it, in order; at most the PES at each join twice (it holds new sound too)."""
        self.assertLessEqual(set(range(first, last)), set(got), "sound was lost")
        again = len(got) - len(set(got))
        self.assertLessEqual(again, PER_PES * joins, "sound went out again")
        back = [(a - b) / 90000 for a, b in zip(times, times[1:]) if (b - a) % WRAP > WRAP // 2]
        self.assertTrue(all(x < PER_PES * FRAME / 90000 for x in back), f"its time went back by {back} s")

    async def test_the_replays_sound_goes_out_once(self):
        for clock in (0, OTHER, -OTHER):
            for shift in range(PER_PES):
                with self.subTest(clock=clock, shift=shift):
                    got, times = await self._sound(repacked(0, 400), repacked(200, 800, clock, 5, shift))
                    self.assertOnce(got, times, 0, 790)

    async def test_a_longer_packet_begun_at_the_same_place_loses_nothing(self):
        """4 frames to a PES before, 12 after (and 3 and 9): at the join the long one
        begins where a short one sent began, and holds sound that never went out."""
        for before, after in ((4, 12), (3, 9), (12, 4), (8, 9)):
            for end in range(400, 412):
                with self.subTest(before=before, after=after, end=end):
                    got, _ = await self._sound(repacked(0, end, per_pes=before), repacked(204, 700, OTHER, 5, per_pes=after))
                    self.assertLessEqual(set(range(0, 684)), set(got), "sound was lost")
                    self.assertLessEqual(len(got) - len(set(got)), max(before, after))

    async def test_a_cut_during_the_replay_then_another(self):
        got, times = await self._sound(repacked(0, 400), repacked(200, 330, OTHER, 5, 2), repacked(230, 800, 0, 9, 5))
        self.assertOnce(got, times, 0, 790, joins=2)

    async def test_sound_that_never_went_out_goes_out_now(self):
        """0-199 sent, a gap, 260-399 sent; the replay reaches back to 160."""
        got, _ = await self._sound(repacked(0, 200), repacked(260, 400), repacked(160, 800, OTHER, 3, 2))
        self.assertLessEqual(set(range(0, 790)), set(got), "sound was lost")

    async def test_the_same_sound_again_later_goes_out(self):
        """A jingle: the bytes of units 300-340 again, at later times."""
        after = repacked(200, 800, OTHER, 5, 2)
        jingle = repacked(300, 340, OTHER + 500 * FRAME, 7, 2)
        got, _ = await self._sound(repacked(0, 400), after + jingle)
        self.assertGreaterEqual(sum(1 for u in got if 304 <= u < 336), 2 * 32 - PER_PES, "new sound was dropped")

    def test_a_sound_packet_let_go_before_its_end_goes_out_whole(self):
        """Held while it is judged, its track goes quiet: what is held goes
        out then, and the rest after it, never a rest without its beginning."""
        import routers.livetv as livetv
        s = livetv._ReplaySplicer(1, {"replays_joined": 0, "replay_bytes_skipped": 0})
        s.sent(b"".join(repacked(0, 400)))
        replay, new = repacked(200, 400, OTHER, 5, 2), repacked(400, 400 + livetv._SPLICE_PROOF_PACKETS + 50, OTHER, 0)
        starts = [i for i, p in enumerate(replay) if (p[1] & 0x1F) << 8 | p[2] == AUDIO and p[1] & 0x40]
        at = starts[-3] + 1                       # after the first packet of a PES sent before
        rest = [p for p in replay[at:starts[-2]] if (p[1] & 0x1F) << 8 | p[2] == AUDIO]
        quiet = [p for p in new if (p[1] & 0x1F) << 8 | p[2] == VIDEO]
        s.begin(0.0, 1.0)
        out = s.feed(b"".join(replay[:at] + quiet + rest), 0.1)
        got, times = sound_of(out)
        self.assertEqual(1, len(times))
        self.assertEqual(PER_PES, len(got), "a torn sound packet went out")

    async def test_random_cuts_lose_nothing_and_repeat_little(self):
        for seed in range(25):
            rnd = random.Random(seed)
            conns, live = [repacked(0, 300)], 300
            for _ in range(rnd.randint(1, 5)):
                back, on = rnd.randint(40, 200), rnd.randint(20, 150)
                conns.append(repacked(live - back, live + on, rnd.choice((0, OTHER, -OTHER)), rnd.randint(0, 15),
                                      rnd.randint(0, PER_PES - 1)))
                live += on
            got, times = await self._sound(*conns)
            with self.subTest(seed=seed):
                self.assertOnce(got, times, 0, live - PER_PES, joins=len(conns) - 1)


class LoopAfterJoin(unittest.TestCase):
    """After a join on frames, dropping ends where the replay ends: at the last
    frame sent before the break, or when the connection's clock steps back (a
    looping slate). Frames the provider sends again after that go out."""

    def _splicer(self, upto: int):
        import routers.livetv as livetv
        sp = livetv._ReplaySplicer(1, {"replays_joined": 0, "replay_bytes_skipped": 0})
        sp.sent(b"".join(mux()(n) for n in range(4 * upto)))
        sp.begin(0.0, 0.0)
        return sp

    @staticmethod
    def _units(body: bytes) -> Counter:
        return Counter((u, k) for _, u, k, *_ in read(body))

    def test_a_loop_after_the_replay_reached_the_break_goes_out(self):
        sp = self._splicer(3000)
        b = mux(OTHER, 5)
        out = sp.feed(b"".join(b(n) for n in range(4 * 2700, 4 * 3300)), 0.1)
        self.assertIsNotNone(sp._map, "joined on frames")
        self.assertEqual({(u, k) for u in range(3000, 3300) for k in range(4)}, set(self._units(out)))
        loop = b"".join(b(n) for n in range(4 * 3300))
        again = b"".join(sp.feed(loop, 1.0 + i) for i in range(3))
        self.assertEqual(3 * len(loop), len(again), "every looped byte goes out")
        self.assertEqual({(u, k): 3 for u in range(3300) for k in range(4)}, dict(self._units(again)))

    def test_a_loop_before_the_replay_reached_the_break_goes_out(self):
        sp = self._splicer(3000)
        b = mux(OTHER, 5)
        out = sp.feed(b"".join(b(n) for n in range(4 * 2700, 4 * 2900)), 0.1)
        self.assertIsNotNone(sp._map, "joined on frames")
        self.assertEqual(b"", out, "the replay itself is dropped")
        loop = b"".join(b(n) for n in range(4 * 2900))
        again = sp.feed(loop, 1.0) + sp.feed(loop, 2.0)
        self.assertEqual(2 * len(loop), len(again), "the restarted clock ends the dropping")

    def test_the_replay_itself_is_still_dropped(self):
        sp = self._splicer(3000)
        b = mux(OTHER, 5)
        out = sp.feed(b"".join(b(n) for n in range(4 * 2700, 4 * 3000)), 0.1)
        out += sp.feed(b"".join(b(n) for n in range(4 * 3000, 4 * 3100)), 0.2)
        self.assertEqual({(u, k) for u in range(3000, 3100) for k in range(4)}, set(self._units(out)))
        self.assertEqual(1, max(self._units(out).values()), "nothing repeated")

    def test_a_frame_sent_again_at_the_same_time_ends_the_dropping(self):
        """A one-frame loop: the very frame just seen comes again with the
        same decode time. It goes out (a repeat), it is not a lost frame."""
        sp = self._splicer(3000)
        b = mux(OTHER, 5)
        self.assertEqual(b"", sp.feed(b"".join(b(n) for n in range(4 * 2700, 4 * 2900)), 0.1))
        again = sp.feed(b"".join(b(n) for n in range(4 * 2899, 4 * 2901)), 1.0)
        self.assertEqual({(u, k) for u in (2899, 2900) for k in range(4)}, set(self._units(again)))

    def test_random_joins_then_loops_lose_nothing_of_the_loop(self):
        rng = random.Random(1029)
        groups = [(OTHER, 5), (-OTHER, 11), (WRAP - 3 * OTHER, 2), (0, 7)]
        for seed in range(500):
            upto = rng.randint(200, 1200)
            sp = self._splicer(upto)
            b = mux(*rng.choice(groups))
            start = upto - rng.randint(45, 180)
            reach = rng.randint(start + 45, upto + 150)
            sp.feed(b"".join(b(n) for n in range(4 * start, 4 * reach)), 0.1)
            if sp._map is None:
                continue                # not joined on frames: nothing is dropped anyway
            lo = rng.randint(0, start)
            hi = rng.randint(lo + 1, reach)
            loop = b"".join(b(n) for n in range(4 * lo, 4 * hi))
            pieces, at = [], 0
            while at < len(loop):
                k = rng.randint(1, 9000)
                pieces.append(sp.feed(loop[at:at + k], 1.0))
                at += k
            got = self._units(b"".join(pieces))
            want = {(u, k) for u in range(lo, hi) for k in range(4)}
            # A frame still held at the end of what was fed is not out yet.
            self.assertLessEqual(len(want - set(got)), 4, f"seed {seed}: looped frames dropped")


if __name__ == "__main__":
    unittest.main()
