"""A film the relay found dead (#1011/#1012: listed, but the provider answers
an empty HTML page) must become a known-bad stream, or "stream first" deletes
the download that is the only copy that plays.

Why nothing else finds it: the stream health sweep asks the catalog first for
films (services/stream_health.check_stream) and a listed film counts as alive
without a probe -- exactly the #1011 shape. The relay is the only place that
sees the dead page, and today it only logs it.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import os
import unittest

from fastapi import HTTPException

from test_vod_dead_file_page import _dead_page
from tmp_dirs import temp_dir
from test_vod_proxy import _Base


class DeadFileBecomesKnownBad(_Base):
    def _answer(self, script, range_header="bytes=0-"):
        try:
            return self._play(script, range_header=range_header)
        except HTTPException as e:
            return e.status_code, {}, b""

    def setUp(self):
        super().setUp()
        from models.database import Movie
        d = temp_dir(self)
        self.strm = os.path.join(d, "Film (2020).strm")
        with open(self.strm, "w") as f:
            f.write(self.url)
        self.db.add(Movie(tmdb_id=603, title="Film", year="2020", source=f"provider_{self.provider.id}",
                          provider_id=self.provider.id, strm_path=self.strm))
        self.db.commit()

    def _play(self, *a, **kw):
        # Whatever the relay records goes to this test's database, and is in
        # it when the call returns (asyncio.run waits for its worker threads).
        from unittest import mock
        from sqlalchemy.orm import sessionmaker
        import services.stream_health as sh
        if hasattr(sh, "_noted_dead"):
            sh._noted_dead.clear()
        with mock.patch("services.stream_health.SessionLocal", sessionmaker(bind=self.db.get_bind())):
            return super()._play(*a, **kw)

    def _bad(self):
        from services.duplicates_auto import _Facts
        self.db.expire_all()
        return _Facts(self.db).bad

    def test_a_film_found_dead_at_play_is_known_bad_for_the_duplicates_rule(self):
        status, _, _ = self._answer({self.upstream: [_dead_page()] * 3})
        self.assertEqual(404, status)
        self.assertIn(("movie", 603), self._bad(),
                      "found dead at play but not known bad: in stream-first mode the duplicates rule "
                      "keeps this .strm and deletes the download, the only copy that plays")

    def test_a_film_found_dead_by_a_head_probe_is_known_bad(self):
        import asyncio
        from unittest import mock
        from sqlalchemy.orm import sessionmaker
        from test_vod_proxy import _Client, _request
        import services.stream_health as sh
        sh._noted_dead.clear()

        async def go():
            return await self.vod.vod_head("movie", self.token_file, _request(method="HEAD"), self.db)
        # asyncio.run waits for the worker thread that records it: the
        # patches stay on until then.
        with mock.patch("httpx.AsyncClient", lambda **kw: _Client({self.upstream: [_dead_page()]}, self.log)), \
                mock.patch("routers.vod.lan_origin_guard", lambda *a, **k: (lambda u: True)), \
                mock.patch("services.stream_health.SessionLocal", sessionmaker(bind=self.db.get_bind())):
            self.assertEqual(404, asyncio.run(go()).status_code)
        self.assertIn(("movie", 603), self._bad())

    def test_a_film_that_plays_is_not_marked(self):
        from test_vod_proxy import _file
        status, _, _ = self._answer({self.upstream: [_file(206, [b"\x1aE\xdf\xa3data"], start=0)]})
        self.assertEqual(206, status)
        self.assertNotIn(("movie", 603), self._bad())

    def test_a_busy_provider_is_not_taken_for_a_dead_file(self):
        import httpx
        from test_vod_proxy import PANEL, _Body
        busy = [httpx.Response(509, stream=_Body([], None), request=httpx.Request("GET", PANEL))] * 8
        self._answer({self.upstream: busy})
        self.assertNotIn(("movie", 603), self._bad())


class _Page:
    """What requests.get hands back: a status, headers and a body."""
    def __init__(self, status, headers, body=b""):
        self.status_code, self.headers, self._body = status, headers, body

    def iter_content(self, n):
        if self._body:
            yield self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class RecheckKeepsAFilmFoundDead(unittest.TestCase):
    """The weekly recheck of known-bad streams asks the catalog first, and a
    film the catalog still lists counts as recovered without opening its
    file: the entry is deleted, and stream first may then delete the
    download. A listed film whose file answers the #1011 page is still dead."""

    def setUp(self):
        from test_vod_proxy import _fresh_db, PANEL
        from models.database import Movie, Provider, StreamHealth
        self.db = _fresh_db()
        p = Provider(name="P", server_url=PANEL, username="u", password="p", provider_type="xtream", user_agent="UA/1")
        self.db.add(p)
        self.db.commit()
        d = temp_dir(self)
        self.strm = os.path.join(d, "Film (2020).strm")
        with open(self.strm, "w") as f:
            f.write(f"{PANEL}/movie/u/p/2141622.mkv")
        self.db.add(Movie(tmdb_id=603, title="Film", year="2020", source=f"provider_{p.id}",
                          provider_id=p.id, strm_path=self.strm))
        self.db.add(StreamHealth(media_type="movie", tmdb_id=603, title="Film", strm_path=self.strm,
                                 stream_url=f"{PANEL}/movie/u/p/2141622.mkv"))
        self.db.commit()

    def _recheck(self, page):
        from unittest import mock
        from services import stream_health
        from models.database import StreamHealth
        listed = mock.MagicMock()
        listed.get_vod_info.return_value = {"info": {"name": "Film"}, "movie_data": {"stream_id": 2141622}}
        with mock.patch("services.xtream_client.XtreamClient", return_value=listed), \
                mock.patch("services.stream_health.requests.get", return_value=page), \
                mock.patch("services.stream_health._live_streams_active", return_value=False), \
                mock.patch("services.stream_health.time.sleep"):
            stream_health.recheck_known_bad(self.db)
        return self.db.query(StreamHealth).filter(StreamHealth.tmdb_id == 603).count()

    def test_a_listed_film_whose_file_is_an_empty_page_stays_known_bad(self):
        page = _Page(200, {"content-type": "text/html; charset=UTF-8"})
        self.assertEqual(1, self._recheck(page),
                         "cleared as recovered because the catalog lists it, though its file is an empty page")

    def test_a_listed_film_whose_file_is_a_small_html_page_stays_known_bad(self):
        page = _Page(200, {"content-type": "text/html"}, b"<html>File not found</html>")
        self.assertEqual(1, self._recheck(page))

    def test_a_listed_film_whose_file_plays_again_is_cleared(self):
        page = _Page(206, {"content-type": "video/x-matroska", "content-range": "bytes 0-65535/900000000"},
                     b"\x1aE\xdf\xa3" + b"0" * 100)
        self.assertEqual(0, self._recheck(page))


if __name__ == "__main__":
    unittest.main()
