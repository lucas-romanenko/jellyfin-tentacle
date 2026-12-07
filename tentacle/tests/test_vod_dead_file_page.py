"""A provider file that is listed but gone answers 200 with an empty HTML
page, not video. The relay must say so, not pass the page on as the film.

Measured on a live install (Dec 2026): three episodes of a show, listed by
the provider's series info with container "mkv", 1080p and a bitrate,
answered `Range: bytes=0-` with `200`, `Content-Type: text/html`, no body.
Tentacle handed that on as a 200; Jellyfin's ffmpeg failed with "EBML header
parsing failed" / "Invalid data found when processing input" and the TV app
retried 42 times in two minutes before giving up. The same episodes of the
show's other provider copy played.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import asyncio
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException

from test_vod_proxy import PANEL, _Base, _Body, _Client, _file, _request


def _dead_page(status=200, url=PANEL, body=b""):
    """What the provider sends for a listed file it no longer has."""
    headers = {"content-type": "text/html; charset=UTF-8", "accept-ranges": "bytes"}
    return httpx.Response(status, headers=headers, stream=_Body([body] if body else [], None),
                          request=httpx.Request("GET", url))


class DeadFilePage(_Base):
    def _answer(self, script, range_header="bytes=0-"):
        try:
            status, headers, body = self._play(script, range_header=range_header)
        except HTTPException as e:
            return e.status_code, {}, b""
        return status, headers, body

    def test_an_empty_html_page_is_not_passed_on_as_the_file(self):
        script = {self.upstream: [_dead_page(), _dead_page(), _dead_page()]}
        status, headers, body = self._answer(script)
        self.assertFalse(200 <= status < 300 and "text/html" in headers.get("content-type", ""),
                         f"the player was told {status} {headers.get('content-type')} with {len(body)} bytes: "
                         f"it can only fail on it ('Invalid data found when processing input')")

    def test_an_html_page_with_a_body_is_not_passed_on_either(self):
        script = {self.upstream: [_dead_page(body=b"<html>File not found</html>")] * 3}
        status, headers, _ = self._answer(script)
        self.assertFalse(200 <= status < 300 and "text/html" in headers.get("content-type", ""), status)

    def test_a_real_file_still_plays(self):
        script = {self.upstream: [_file(206, [b"\x1aE\xdf\xa3data"], start=0)]}
        status, _, body = self._answer(script)
        self.assertEqual((206, b"\x1aE\xdf\xa3data"), (status, body))

    def test_the_log_names_the_title_and_why(self):
        script = {self.upstream: [_dead_page()] * 3}
        with self.assertLogs("routers.vod", "WARNING") as logs:
            status, _, _ = self._answer(script)
        self.assertEqual(404, status)
        self.assertTrue(any("provider has no file for vod:movie:" in line and "text/html" in line
                            for line in logs.output), logs.output)

    def test_it_is_not_waited_out_like_a_busy_provider(self):
        script = {self.upstream: [_dead_page()] * 3}
        self._answer(script)
        self.assertEqual(1, len(self.log), self.log)

    def test_a_real_file_sent_as_html_still_plays(self):
        big = 5 << 20
        resp = _file(206, [b"\x1aE\xdf\xa3data"], start=0, total=big, ct="text/html")
        status, _, _ = self._answer({self.upstream: [resp]}, range_header="bytes=0-7")
        self.assertEqual(206, status)

    def test_a_200_with_no_body_is_not_the_file_either(self):
        empty = httpx.Response(200, headers={"content-type": "video/x-matroska", "content-length": "0"},
                               stream=_Body([], None), request=httpx.Request("GET", PANEL))
        status, _, _ = self._answer({self.upstream: [empty] * 3})
        self.assertEqual(404, status)

    def test_a_stale_redirect_target_that_answers_a_page_asks_the_panel_again(self):
        target = "http://cdn.example/file.mkv"
        self.vod._remember_target(self.upstream, target)
        script = {target: [_dead_page(url=target)],
                  self.upstream: [_file(206, [b"\x1aE\xdf\xa3data"], start=0)]}
        status, _, body = self._answer(script)
        self.assertEqual((206, b"\x1aE\xdf\xa3data"), (status, body))
        self.assertEqual([target, self.upstream], [u for _, u, _ in self.log])

    def test_a_head_probe_is_told_404(self):
        async def go():
            with mock.patch("httpx.AsyncClient", lambda **kw: _Client({self.upstream: [_dead_page()]}, self.log)), \
                    mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)):
                return await self.vod.vod_head("movie", self.token_file, _request(method="HEAD"), self.db)
        self.assertEqual(404, asyncio.run(go()).status_code)


if __name__ == "__main__":
    unittest.main()
