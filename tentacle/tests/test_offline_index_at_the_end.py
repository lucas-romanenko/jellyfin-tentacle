"""Save offline: an MP4 whose index is at the end, on an account with one connection.

Run from the tentacle/ directory:  python -m unittest discover -s tests

ffmpeg starts such a film at byte 0, jumps to the index at the end and back,
and opens each new range before it closes the one it leaves. The range it was
leaving held the account's only download connection, so the jump was refused
(503), ffmpeg said "moov atom not found", and the film could never be saved.

- A jump gets the connection of the range it leaves: closed first, never two.
- The range left behind carries on if somebody still reads it.
- Another client, or a read from the start, waits its turn as before; an
  account with a connection to spare gives the jump one of its own.
"""
import asyncio
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException

from test_offline_downloads import _DownloadBase, _download_request, _Held
from test_vod_proxy import _Client, _file


class AnIndexAtTheEnd(_DownloadBase):
    def jump(self, range_header="bytes=6-", client="10.0.0.9", answers=None, then=None):
        """A download from byte 0 is being sent; its client asks for `range_header`.
        Returns (what the jump got, the first range's bytes, facts seen on the way)."""
        held = _Held([b"AAAA"])
        first = httpx.Response(200, headers={"content-length": "8", "content-type": "video/mp4"},
                               stream=held, request=httpx.Request("GET", self.upstream))
        script = {self.upstream: [first] + (answers or [_file(206, [b"ZZ"], start=6, total=8)])}
        seen = {}
        test = self

        class Provider(_Client):
            async def send(self, request, stream=False):
                if request.headers.get("range") == range_header:
                    seen["first closed before"] = held.closed.is_set()
                    seen["leases"] = len(test.livetv._stream_slots.leases)
                return await super().send(request, stream)

        async def ask(rng, who):
            return await self.vod.vod_stream("movie", self.token_file, _download_request(rng, who), self.db)

        async def go():
            with mock.patch("httpx.AsyncClient", lambda **kw: Provider(script, self.log, **kw)), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)):
                old = (await ask(None, "10.0.0.9")).body_iterator
                sent = await old.__anext__()
                rest = asyncio.ensure_future(old.__anext__())
                await asyncio.sleep(0)
                try:
                    resp = await ask(range_header, client)
                    got = (resp.status_code, b"".join([c async for c in resp.body_iterator]))
                except HTTPException as e:
                    got = (e.status_code, None)
                seen["first closed"] = held.closed.is_set()
                if then == "read on":
                    sent += await asyncio.wait_for(rest, 5)
                rest.cancel()
                await asyncio.gather(rest, return_exceptions=True)
                await old.aclose()
                await asyncio.sleep(0)
            return got, sent
        got, sent = asyncio.run(go())
        self.assertEqual({}, self.livetv._stream_slots.leases, "a connection is still counted")
        self.assertEqual([], self.vod._downloads)
        return got, sent, seen

    def test_the_jump_gets_the_connection_of_the_range_it_leaves(self):
        got, _, seen = self.jump()
        self.assertEqual((206, b"ZZ"), got)
        self.assertTrue(seen["first closed before"], "two provider connections at once")
        self.assertEqual(1, seen["leases"])

    def test_the_range_left_behind_carries_on_when_somebody_still_reads_it(self):
        got, sent, _ = self.jump(then="read on", answers=[_file(206, [b"ZZ"], start=6, total=8),
                                                          _file(206, [b"BBBB"], start=4, total=8)])
        self.assertEqual((206, b"ZZ"), got)
        self.assertEqual(b"AAAABBBB", sent)

    def test_a_jump_the_provider_refuses_gives_the_connection_back(self):
        got, sent, _ = self.jump(then="read on", answers=[httpx.Response(404, request=httpx.Request("GET", self.upstream)),
                                                          _file(206, [b"BBBB"], start=4, total=8)])
        self.assertEqual(404, got[0])
        self.assertEqual(b"AAAABBBB", sent)

    def test_another_client_waits_its_turn(self):
        got, _, seen = self.jump(client="10.0.0.7")
        self.assertEqual((503, None), got)
        self.assertFalse(seen["first closed"])

    def test_a_read_from_the_start_waits_its_turn(self):
        got, _, seen = self.jump(range_header="bytes=0-")
        self.assertEqual((503, None), got)
        self.assertFalse(seen["first closed"])

    def test_with_a_connection_to_spare_both_are_open(self):
        from models.database import set_setting
        set_setting(self.db, "livetv_max_concurrent_streams", "3")
        self.provider.max_connections = 2
        self.db.commit()
        got, _, seen = self.jump()
        self.assertEqual((206, b"ZZ"), got)
        self.assertEqual((False, 2), (seen["first closed before"], seen["leases"]))


if __name__ == "__main__":
    unittest.main()
