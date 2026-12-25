"""Tentacle's own read of a title someone is watching shares their playback
(#1063).

A converted (transcoded) streamed film on an account that carries one
stream: Jellyfin asks for the subtitle as a separate file, the plugin asks
Tentacle (`/api/subtitles/{id}/embedded?wait=1200`), and Tentacle's read of
the film (services/subtitles.py, a "background" pull) waited for the
account to be free (#996's unattended cap) -- that is, until the person
had stopped watching. The subtitle they picked arrived after the film.

Now a background read of a title that is playing joins that playback, like
Jellyfin's own extraction did in v1.43.0: one provider connection, the
player first, the read only while the player is not reading. When the
playback ends, the read carries on from its byte on a background slot of
its own.

Run from the tentacle/ directory:  python -m unittest tests.test_subtitle_read_shares_playback
"""
import asyncio
from unittest import mock

from starlette.requests import Request

from test_vod_viewers import _PacedRangeFake, _ViewersBase


def _request(range_header=None, client="10.0.0.9", background=False):
    headers = [(b"host", b"tentacle")]
    if range_header:
        headers.append((b"range", range_header.encode()))
    if background:
        headers.append((b"x-tentacle-background", b"subtitles"))

    async def receive():
        await asyncio.sleep(3600)       # a client that stays connected
    return Request({"type": "http", "method": "GET", "headers": headers, "path": "/", "query_string": b"",
                    "scheme": "http", "server": ("tentacle", 8888), "client": (client, 1)}, receive)


class TheSubtitleReadSharesThePlayback(_ViewersBase):
    DATA = bytes(range(256)) * 16      # 4 KB
    # A browser playing the film itself: Jellyfin lists the address its requests come from.
    PLAYER, SESSION = "10.0.0.9", "10.0.0.9"

    def setUp(self):
        super().setUp()
        self.vod._downloads.clear()
        self.addCleanup(self.vod._downloads.clear)
        for p in (mock.patch.object(self.vod, "DOWNLOAD_RETRY_SECONDS", 0.05),
                  mock.patch.object(self.livetv, "_SLOT_WAIT_SECONDS", 0.05)):
            p.start()
            self.addCleanup(p.stop)

    def _run(self, scenario):
        fake = _PacedRangeFake(self.DATA, self.log)
        self.fake = fake

        async def go():
            with mock.patch("httpx.AsyncClient", fake), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)), \
                    mock.patch.object(self.vod, "QUANTUM_SECONDS", 0.02), \
                    mock.patch.object(self.vod, "PREEMPT_GRACE_SECONDS", 0.02):
                return await asyncio.wait_for(scenario(), 20)
        return asyncio.run(go())

    async def _open(self, client, range_header="bytes=0-", background=False):
        return await self.vod.vod_stream("movie", self.token_file,
                                         _request(range_header, client=client, background=background), self.db)

    async def _read(self, resp):
        return b"".join([c async for c in resp.body_iterator])

    async def _start_watching(self):
        """Someone watching, Jellyfin listing it; returns the player's body iterator and first chunk."""
        self.watching = {self.title: [self.SESSION]}
        player = await self._open(self.PLAYER, "bytes=0-4094")
        it = player.body_iterator.__aiter__()
        first = await it.__anext__()
        self.assertTrue(await self._until(lambda: self.vod._viewers["titles"] is not None))
        return it, first

    def test_the_read_gets_bytes_while_the_person_watches(self):
        async def scenario():
            it, got = await self._start_watching()
            read = await asyncio.wait_for(self._open("127.0.0.1", background=True), 2)
            body = read.body_iterator.__aiter__()
            # The player's buffer is full: it reads nothing for a moment.
            first = await asyncio.wait_for(body.__anext__(), 2)
            still_watching = bool(self.vod._playbacks)

            async def drain():
                return b"".join([c async for c in body])
            rest = asyncio.ensure_future(drain())
            async for c in it:
                got += c
                await asyncio.sleep(0.002)
            return got, first, still_watching, await rest
        try:
            got, first, still_watching, rest = self._run(scenario)
        except asyncio.TimeoutError:
            self.fail("the subtitle read got nothing while the film was being watched")
        self.assertTrue(still_watching)
        self.assertEqual(self.DATA[:4095], got, "the player lost or skipped bytes")
        self.assertEqual(self.DATA, first + rest, "the subtitle read got the whole film")
        self.assertEqual(1, self.fake.most_open, "never a second provider connection")

    def test_the_player_is_never_parked_for_the_read(self):
        async def scenario():
            it, got = await self._start_watching()
            read = await asyncio.wait_for(self._open("127.0.0.1", background=True), 2)
            rd = asyncio.ensure_future(self._read(read))
            longest, last = 0.0, asyncio.get_running_loop().time()
            async for c in it:                          # a player that keeps reading
                now = asyncio.get_running_loop().time()
                longest, last = max(longest, now - last), now
                got += c
                await asyncio.sleep(0.002)
            return got, longest, await rd
        got, longest, read = self._run(scenario)
        self.assertEqual(self.DATA[:4095], got)
        self.assertLess(longest, 0.5, "the player waited for the subtitle read")
        self.assertEqual(self.DATA, read)
        self.assertEqual(1, self.fake.most_open)

    def test_when_the_person_stops_the_read_carries_on_alone(self):
        async def scenario():
            it, _ = await self._start_watching()
            read = await asyncio.wait_for(self._open("127.0.0.1", background=True), 2)
            body = read.body_iterator.__aiter__()
            first = await asyncio.wait_for(body.__anext__(), 2)
            self.watching = {}                          # the person stopped
            await it.aclose()
            rest = b"".join([c async for c in body])
            return first + rest
        self.assertEqual(self.DATA, self._run(scenario), "the read lost or repeated bytes across the stop")
        self.assertEqual(1, self.fake.most_open)
        self.assertEqual(0, self.livetv._stream_slots.active, "nothing held afterwards")


class WhenJellyfinConvertsTheFilm(TheSubtitleReadSharesThePlayback):
    """The issue's case: a converted film. Jellyfin's ffmpeg reads it (from
    Jellyfin's address), the TV reads nothing itself."""
    PLAYER, SESSION = "172.19.0.1", "192.0.2.99"


if __name__ == "__main__":
    import unittest
    unittest.main()
