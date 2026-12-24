"""The guards of #1008 and #1012 that no test held (found by mutation
testing on main d4fdea2: each test here fails when its guard is taken out,
and passes as the code is).

Run from the tentacle/ directory:
    python -m unittest discover -s tests -p test_dead_file_and_subtitle_guards.py

- The relay (#1012): an XHTML page and a 206 page are not the film either; a
  real file labelled text/html is judged by the whole size its Content-Range
  gives, not by the size of the range asked for.
- Subtitles (#1004/#1008): "someone started this title" puts nothing first in
  line for a title Jellyfin doesn't show them; when Jellyfin can't be asked,
  a subtitle route refuses (503) instead of answering; a language already set
  in Jellyfin under another code for the same language ("en" = "eng") is not
  written again.
"""
import asyncio
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException

from test_vod_proxy import PANEL, _Base, _Body, _file
from test_subtitles_household import _R, _db, _user


class TheRelayJudgesThePage(_Base):
    def _answer(self, script, range_header="bytes=0-"):
        try:
            return self._play(script, range_header=range_header)[0]
        except HTTPException as e:
            return e.status_code

    def test_an_xhtml_page_is_not_the_film(self):
        page = httpx.Response(200, headers={"content-type": "application/xhtml+xml"}, stream=_Body([], None),
                              request=httpx.Request("GET", PANEL))
        self.assertEqual(404, self._answer({self.upstream: [page] * 3}))

    def test_a_206_page_is_not_the_film(self):
        body = b"<html>gone</html>"
        page = httpx.Response(206, headers={"content-type": "text/html", "content-length": str(len(body)),
                                            "content-range": f"bytes 0-{len(body) - 1}/{len(body)}"},
                              stream=_Body([body], None), request=httpx.Request("GET", PANEL))
        self.assertEqual(404, self._answer({self.upstream: [page] * 3}))

    def test_a_range_of_a_big_file_labelled_html_still_plays(self):
        # 64 KiB asked of a 5 MiB file: Content-Length is the range, Content-Range has the size.
        piece = b"\x1aE\xdf\xa3" + b"\0" * (65536 - 4)
        resp = _file(206, [piece], start=0, total=5 << 20, last=65535, ct="text/html")
        self.assertEqual(206, self._answer({self.upstream: [resp]}, range_header="bytes=0-65535"))


class SubtitleRoutesAskJellyfin(unittest.TestCase):
    def setUp(self):
        from routers import subtitles as R
        from services import subtitles as S
        self.R, self.S = R, S
        self.addCleanup(S._seen.clear)
        S._seen.clear()
        self.db = _db(self)
        self.kid = _user(self.db, "Kid", kids=1)
        self.item = "f" * 32

    def test_starting_a_title_they_cannot_see_puts_nothing_first_in_line(self):
        on_play = mock.Mock(return_value=3)
        with mock.patch("requests.get", lambda url, **k: _R({"Items": []})), \
                mock.patch.object(self.S, "on_play", on_play):
            try:
                asyncio.run(self.R.playing(self.item, self.db, self.kid))
            except HTTPException:
                pass
        self.assertFalse(on_play.called, "a title the kid can't see was put first in the subtitle line")

    def test_when_jellyfin_cannot_be_asked_the_route_refuses(self):
        def down(url, **k):
            raise ConnectionError("jellyfin down")
        with mock.patch("requests.get", down):
            with self.assertRaises(HTTPException) as e:
                asyncio.run(self.R.status(self.item, self.db, self.kid))
        self.assertEqual(503, e.exception.status_code)


class TheSameLanguageUnderAnotherCode(unittest.TestCase):
    def test_en_in_jellyfin_is_their_eng_and_is_left_alone(self):
        from services import watch_prefs as W
        db = _db(self)
        me = _user(db, "Dad", subtitle_languages="eng", subtitle_mode="always")
        posted = []
        with mock.patch("requests.get", lambda url, **k: _R({"Configuration": {
                    "SubtitleLanguagePreference": "en", "SubtitleMode": "Always"}})), \
                mock.patch("requests.post", lambda url, json=None, **k: posted.append(json) or _R({})):
            self.assertTrue(W.sync_to_jellyfin(db, me))
        self.assertEqual([], posted, "Jellyfin's 'en' was rewritten to 'eng': the same language, a needless write")


if __name__ == "__main__":
    unittest.main()
