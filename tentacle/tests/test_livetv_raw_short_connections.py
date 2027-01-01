"""A viewer's raw MPEG-TS stream is not ended while its re-dials go on with the programme.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Two raw channels on an account that closes the older connection cut each other
every 15 s or so. Each re-dial was joined where the stream had stopped (#368)
and brought everything that had been missed, but its data came for a little
under 10 s, so it did not count as a recovery (#335): the waits added up over
seven re-dials and the viewer's stream was ended as "could not be
re-established after 117s" with nothing missing from it.

A re-dial that is not proven to go on with the programme, or hardly brings
any, is still a failure: a viewer's budget has to run out on those.
"""
import asyncio
import unittest
from unittest.mock import patch

import httpx

from test_livetv_open_single_fetch import PANEL, TOKENIZED, _redirect, _resp
from test_livetv_raw_reconnect import _Body
from test_livetv_raw_replay_repeat import _pts
from test_livetv_reconnect_budget import _play

FRAME = 36000           # 0.4 s of programme a packet
REPLAY = 50             # every connection starts with 20 s already sent


def pkt(n, clock=0):
    head = bytes([0x47, 0x41, 0x00, 0x10 | (n & 0x0F)])
    body = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + _pts((n * FRAME + clock) % (1 << 33)) + n.to_bytes(8, "big") * 3
    return head + body + b"\xff" * (188 - len(head) - len(body))


def packets(data):
    return [int.from_bytes(data[i + 18:i + 26], "big") for i in range(0, len(data) - 187, 188)]


class ShortConnections(unittest.IsolatedAsyncioTestCase):
    async def _watch(self, conns, recording=False):
        """Play connections given as (first packet, end, seconds its data takes,
        seconds of silence before the close); returns the packets that went out
        and how many connections were used."""
        clock = {"t": 0.0}
        used = []

        class _Conn(_Body):
            def __init__(self, k, spec):
                self.k, self.spec = k, spec

            async def __aiter__(self):
                used.append(self.k)
                first, end, takes, silent, *make = self.spec
                data = b"".join((make[0] if make else pkt)(n) for n in range(first, end))
                size = 188 * 10
                steps = max(1, (len(data) + size - 1) // size)
                for i in range(0, len(data), size):
                    yield data[i:i + size]
                    clock["t"] += takes / steps
                clock["t"] += silent

        bodies = [httpx.Response(200, headers={"content-type": "video/mp2t"}, stream=_Conn(k, c),
                                 request=httpx.Request("GET", TOKENIZED)) for k, c in enumerate(conns)]
        script = {PANEL: [_redirect()] * len(conns) + [_resp(404, PANEL)], TOKENIZED: bodies}
        loop = asyncio.get_running_loop()
        real = loop.time
        loop.slow_callback_duration = 3600      # the clock jumps on purpose
        with patch.object(loop, "time", lambda: real() + clock["t"]):
            body, *_ = await _play(script, failure_budget=120, is_recording=lambda: recording)
        return packets(body), len(used)

    async def test_joined_redials_that_bring_what_was_missed_keep_a_viewers_stream(self):
        """Seen live: 9 s of data, 5 s of silence, the close; 16 s of new programme each time."""
        conns, pos = [(0, 60, 9.0, 5.0)], 60
        for _ in range(59):
            conns.append((pos - REPLAY, pos + 40, 9.0, 5.0))
            pos += 40
        got, used = await self._watch(conns)
        self.assertEqual(60, used, "the viewer's stream was ended although nothing was missing from it")
        self.assertEqual(list(range(pos)), got)

    async def test_joined_on_another_clock_counts_too(self):
        """#949: the same frames, timestamped from another start on every connection."""
        conns, pos = [(0, 60, 9.0, 5.0)], 60
        for k in range(1, 40):
            conns.append((pos - REPLAY, pos + 40, 9.0, 5.0, lambda n, c=k * 900000: pkt(n, c)))
            pos += 40
        got, used = await self._watch(conns)
        self.assertEqual(40, used)
        self.assertEqual(set(range(pos)), set(got))

    async def _gives_up(self, conns):
        got, used = await self._watch(conns)
        self.assertLess(used, len(conns), "the budget never ran out")
        return got

    async def test_a_replay_with_nothing_new_still_runs_the_budget_out(self):
        await self._gives_up([(0, 60, 9.0, 5.0)] + [(10, 60, 9.0, 5.0)] * 80)

    async def test_a_packet_or_two_of_new_programme_still_runs_the_budget_out(self):
        conns, pos = [(0, 60, 9.0, 5.0)], 60
        for _ in range(80):
            conns.append((pos - REPLAY, pos + 2, 1.0, 8.0))
            pos += 2
        await self._gives_up(conns)

    async def test_a_few_frames_and_an_immediate_close_still_runs_the_budget_out(self):
        """No silence at all in between: what was brought has to be worth a second by itself."""
        conns, pos = [(0, 60, 0.0, 0.0)], 60
        for _ in range(80):
            conns.append((pos - REPLAY, pos + 2, 0.0, 0.0))
            pos += 2
        await self._gives_up(conns)

    async def test_far_less_than_was_missed_still_runs_the_budget_out(self):
        """2 s of programme for every 14 s: a slide show, not a channel."""
        conns, pos = [(0, 60, 9.0, 5.0)], 60
        for _ in range(80):
            conns.append((pos - REPLAY, pos + 5, 2.0, 12.0))
            pos += 5
        await self._gives_up(conns)

    async def test_a_redial_that_is_not_joined_still_has_to_last(self):
        """Every connection starts past a gap: nothing shows it is the same programme."""
        conns, pos = [(0, 60, 9.0, 5.0)], 60
        for _ in range(80):
            conns.append((pos + 500, pos + 540, 9.0, 5.0))
            pos += 540
        await self._gives_up(conns)

    async def test_a_leap_of_the_clock_is_not_programme(self):
        """Joined, then two frames an hour apart: almost nothing was brought."""
        conns, pos = [(0, 60, 9.0, 5.0)], 60
        for _ in range(80):
            conns.append((pos - REPLAY, pos + 2, 1.0, 8.0,
                          lambda n, p=pos: pkt(n, 3600 * 90000 if n > p else 0)))
            pos += 2
        await self._gives_up(conns)

    async def test_a_recording_is_kept_as_before(self):
        conns = [(0, 60, 9.0, 5.0)] + [(10, 60, 9.0, 5.0)] * 40
        _, used = await self._watch(conns, recording=True)
        self.assertEqual(41, used)
