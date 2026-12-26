"""A film whose connection dropped is resumed with a new request. What the
provider answers to that one for a few seconds is not always a refusal the
relay knew: Cloudflare's 520, a 404 or an HTML page while the panel restarts,
or its "unavailable" clip. Each used to end the film at once.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException

from test_livetv_raw_reconnect import _dropped
from test_vod_proxy import PANEL, _Base, _file, _plain

CLIP = f"{PANEL}/hls/black.mp4"


def _start():
    """The first half of an 8-byte film, then the connection drops."""
    return _file(200, [b"AAAA"], then=_dropped(), total=8)


def _rest():
    return _file(206, [b"BBBB"], start=4, total=8)


def _to_clip():
    return httpx.Response(302, headers={"location": "/hls/black.mp4"}, request=httpx.Request("GET", PANEL))


def _page():
    return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>back soon</html>",
                          request=httpx.Request("GET", PANEL))


def _no_such_range(size):
    return httpx.Response(416, headers={"content-range": f"bytes */{size}"}, request=httpx.Request("GET", PANEL))


class AnOddAnswerMidFilm(_Base):
    def _whole_after(self, *odd):
        with mock.patch("routers.vod._note_dead") as dead:
            _, _, body = self._play({self.upstream: [_start(), *odd, _rest()]})
        self.assertEqual(b"AAAABBBB", body)
        dead.assert_not_called()

    def test_a_520_is_waited_out_as_on_a_channel(self):
        self._whole_after(_plain(520), _plain(524))

    def test_a_407_right_after_a_fresh_token_is_waited_out_as_on_a_channel(self):
        self._whole_after(_plain(407))

    def test_a_404_for_a_moment_is_waited_out(self):
        self._whole_after(_plain(404), _plain(403))

    def test_a_page_for_a_moment_is_waited_out_and_the_film_not_marked_dead(self):
        self._whole_after(_page())

    def test_the_unavailable_clip_is_waited_out(self):
        self._whole_after(_to_clip(), _to_clip())
        self.assertNotIn(CLIP, [url for _, url, _ in self.log], "the clip is never fetched")

    def test_a_range_past_the_end_of_a_shorter_file_is_waited_out(self):
        self._whole_after(_no_such_range(2))

    def test_past_the_real_end_of_the_film_is_the_end_at_once(self):
        """The provider declared the film longer than it is."""
        _, _, body = self._play({self.upstream: [_start(), _no_such_range(4)]})
        self.assertEqual(b"AAAA", body)
        self.assertEqual(2, len(self.log))

    def test_a_film_that_stays_gone_still_ends(self):
        with mock.patch.object(self.livetv, "_OPEN_RETRY_BUDGET", 3.0):
            _, _, body = self._play({self.upstream: [_start(), _plain(404)]})
        self.assertEqual(b"AAAA", body)
        self.assertLessEqual(len(self.log), 4)


class AnOddAnswerAtTheStart(_Base):
    def test_a_520_is_waited_out(self):
        _, _, body = self._play({self.upstream: [_plain(520), _file(206, [b"AAAA"], start=0)]}, range_header="bytes=0-")
        self.assertEqual(b"AAAA", body)

    def test_the_unavailable_clip_is_not_played_as_the_film(self):
        _, _, body = self._play({self.upstream: [_to_clip(), _file(200, [b"AAAA"])], CLIP: [_file(200, [b"clip"])]})
        self.assertEqual(b"AAAA", body)

    def test_a_404_or_a_page_is_final_as_before(self):
        for answer in (_plain(404), _page()):
            with self.subTest(answer.status_code), self.assertRaises(HTTPException) as cm, \
                    mock.patch("routers.vod._note_dead"):
                self.log.clear()
                self._play({self.upstream: [answer]})
            self.assertEqual(404, cm.exception.status_code)
            self.assertEqual(1, len(self.log))


if __name__ == "__main__":
    unittest.main()
