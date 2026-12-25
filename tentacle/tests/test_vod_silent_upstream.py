"""A provider that accepts a film's request and then sends nothing: given up
after the usual attempts, not asked for ever with its connection slot held."""
import asyncio
import unittest
from unittest import mock

import httpx

from test_livetv_raw_reconnect import _dropped
from test_vod_proxy import _Base, _Client, _file, _request


class _Silent(httpx.AsyncByteStream):
    """Headers, then nothing until the 30 s read timeout."""

    async def __aiter__(self):
        loop = asyncio.get_running_loop()
        real = type(loop).time
        loop.skipped = getattr(loop, "skipped", 0.0) + 30.5
        loop.time = lambda: real(loop) + loop.skipped
        raise httpx.ReadTimeout("read timed out")
        yield b""


def _silent(start=0, total=1000):
    r = _file(206, [], start=start, total=total)
    return httpx.Response(206, headers=r.headers, stream=_Silent(), request=r.request)


class _Endless(_Client):
    """The last answer is made anew for each request; stops a run that never ends."""

    async def send(self, request, stream=False):
        self._log.append((request.method, str(request.url), request.headers.get("range")))
        if len(self._log) > 60:
            raise AssertionError("asked the provider more than 60 times")
        queue = self._script[str(request.url)]
        made = queue[0] if len(queue) == 1 else queue.pop(0)
        return made() if callable(made) else made


class SilentUpstream(_Base):
    def _play(self, *a, **k):
        with mock.patch("test_vod_proxy._Client", _Endless):
            return super()._play(*a, **k)

    def _read_in_background(self, script):
        vod, real_sleep = self.vod, asyncio.sleep

        async def fast_sleep(d):
            await real_sleep(0)

        async def go():
            request = _request("bytes=0-")
            request.scope["headers"].append((vod.BACKGROUND_HEADER.lower().encode(), b"subtitles"))
            with mock.patch("httpx.AsyncClient", lambda **kw: _Endless(script, self.log, **kw)), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)), \
                    mock.patch("asyncio.sleep", fast_sleep):
                resp = await vod.vod_stream("movie", self.token_file, request, self.db)
                return b"".join([p async for p in resp.body_iterator])
        return asyncio.run(go())

    def test_a_film_is_given_up_after_its_attempts(self):
        _, _, body = self._play({self.upstream: [_silent]}, "bytes=0-")
        self.assertEqual(body, b"")
        self.assertEqual(len(self.log), 1 + self.vod.RECONNECT_ATTEMPTS)

    def test_a_background_read_too(self):
        self.assertEqual(self._read_in_background({self.upstream: [_silent]}), b"")
        self.assertEqual(len(self.log), 1 + self.vod.RECONNECT_ATTEMPTS)

    def test_one_silent_answer_among_good_ones_is_survived(self):
        _, _, body = self._play({self.upstream: [_silent, lambda: _file(206, [b"x" * 1000])]}, "bytes=0-")
        self.assertEqual(body, b"x" * 1000)

    def test_a_connection_that_drops_after_some_film_still_renews_the_budget(self):
        step = 1000 // 20
        script = [(lambda i=i: _file(206, [b"y" * step], then=_dropped(), start=i * step, total=1000))
                  for i in range(19)] + [lambda: _file(206, [b"y" * step], start=950, total=1000)]
        with mock.patch.object(self.vod, "PROGRESS_RESET_BYTES", step):
            _, _, body = self._play({self.upstream: script}, "bytes=0-")
        self.assertEqual(body, b"y" * 1000)


if __name__ == "__main__":
    unittest.main()
