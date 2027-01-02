"""Live TV catch-up (#867): which channels have an archive, the panel's
clock, replay addresses, what may be replayed, the replay routes and their
provider connection.

Run from the tentacle/ directory:  python -m unittest tests.test_catchup
"""
import asyncio
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from fastapi import HTTPException
from tmp_dirs import temp_dir

from services import catchup as C


def _epoch(y, mo, d, h=0, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


class Fields(unittest.TestCase):
    def test_xtream_archive_days(self):
        self.assertEqual(C.xtream_days({"tv_archive": 1, "tv_archive_duration": "7"}), 7)
        self.assertEqual(C.xtream_days({"tv_archive": "1", "tv_archive_duration": 3}), 3)
        self.assertEqual(C.xtream_days({"tv_archive": 1, "tv_archive_duration": 0}), 1)
        self.assertIsNone(C.xtream_days({"tv_archive": 0, "tv_archive_duration": 7}))
        self.assertIsNone(C.xtream_days({}))
        self.assertEqual(C.xtream_days({"tv_archive": 1, "tv_archive_duration": 999}), C.MAX_DAYS)

    def test_m3u_attributes(self):
        self.assertEqual(C.source_for_m3u({"catchup": "xc", "catchup-days": "5"}), (5, "xc"))
        self.assertEqual(C.source_for_m3u({"catchup": "default", "catchup-days": "2",
                                           "catchup-source": "http://h/{utc}/{duration}.ts"}),
                         (2, "default|http://h/{utc}/{duration}.ts"))
        self.assertEqual(C.source_for_m3u({"catchup": "append", "catchup-days": "1"}),
                         (1, "append|?utc={utc}&lutc={lutc}"))
        self.assertEqual(C.source_for_m3u({"catchup": "shift", "catchup-days": "3"}), (3, "shift"))
        self.assertEqual(C.source_for_m3u({"catchup": "fs"}), (1, "flussonic"))
        self.assertEqual(C.source_for_m3u({"tvg-rec": "3"}), (3, "xc"))
        self.assertEqual(C.source_for_m3u({"timeshift": "2"}), (2, "xc"))
        self.assertEqual(C.source_for_m3u({"catchup": "default"}), (None, None))   # no template
        self.assertEqual(C.source_for_m3u({"catchup": "vod"}), (None, None))
        self.assertEqual(C.source_for_m3u({}), (None, None))

    def test_parse_m3u_keeps_catchup_entries(self):
        from services.m3u_parser import parse_m3u
        text = ('#EXTM3U\n'
                '#EXTINF:-1 tvg-id="a" catchup="xc" catchup-days="7" group-title="S",Sports 1\n'
                'http://p.example/live/u/p/11.ts\n'
                '#EXTINF:-1 tvg-id="b" group-title="S",News\n'
                'http://p.example/live/u/p/12.ts\n')
        a, b = parse_m3u(text)
        self.assertEqual((a["catchup_days"], a["catchup_source"]), (7, "xc"))
        self.assertNotIn("catchup_days", b)


class Clock(unittest.TestCase):
    def info(self, zone, local, stamp):
        return {"server_info": {"timezone": zone, "time_now": local, "timestamp_now": stamp}}

    def test_zone_that_agrees_with_the_panel_clock_is_kept(self):
        stamp = _epoch(2026, 12, 26, 20, 0)
        c = C.panel_clock(self.info("Europe/Amsterdam", "2026-12-26 21:00:03", stamp), now=stamp)
        self.assertEqual(c, {"zone": "Europe/Amsterdam", "offset": 3600})

    def test_wrong_zone_falls_back_to_the_measured_offset(self):
        stamp = _epoch(2026, 12, 26, 20, 0)
        c = C.panel_clock(self.info("UTC", "2026-12-26 22:00:00", stamp), now=stamp)
        self.assertEqual(c, {"zone": None, "offset": 7200})

    def test_missing_zone_and_unknown_zone(self):
        stamp = _epoch(2026, 12, 26, 20, 0)
        self.assertEqual(C.panel_clock(self.info("", "2026-12-26 15:00:00", stamp)), {"zone": None, "offset": -18000})
        self.assertEqual(C.panel_clock(self.info("Mars/Base", "2026-12-26 20:00:00", stamp)), {"zone": None, "offset": 0})
        self.assertIsNone(C.panel_clock({}))
        self.assertEqual(C.panel_clock({"server_info": {"timezone": "America/Toronto"}}, now=stamp),
                         {"zone": "America/Toronto", "offset": -18000})

    def test_zone_follows_daylight_saving_for_older_programmes(self):
        clock = {"zone": "Europe/London", "offset": 0}
        # 1 July is summer time in London: 12:00 UTC is 13:00 there
        self.assertEqual(C.panel_local(_epoch(2026, 7, 1, 12), clock), datetime(2026, 7, 1, 13, 0))
        self.assertEqual(C.panel_local(_epoch(2026, 12, 1, 12), {"zone": None, "offset": 3600}),
                         datetime(2026, 12, 1, 13, 0))


class Addresses(unittest.TestCase):
    def test_xtream_timeshift_in_the_panels_time(self):
        url = C.replay_url("http://panel.example:8080/live/joe/s3cret/1234.ts", "xc",
                           _epoch(2026, 12, 26, 18, 30) + 42, 3 * 3600 + 1, {"zone": None, "offset": 3600}, 0)
        self.assertEqual(url, "http://panel.example:8080/timeshift/joe/s3cret/181/2026-12-26:19-30/1234.ts")

    def test_short_panel_links_and_m3u8_links(self):
        self.assertEqual(C.replay_url("https://p.example/joe/pw/77", "xc", _epoch(2026, 1, 2, 3, 4), 600, None, 0),
                         "https://p.example/timeshift/joe/pw/10/2026-01-02:03-04/77.ts")
        self.assertEqual(C.replay_url("http://p.example/live/joe/pw/77.m3u8", None, _epoch(2026, 1, 2, 3, 4), 60, None, 0),
                         "http://p.example/timeshift/joe/pw/1/2026-01-02:03-04/77.ts")
        self.assertIsNone(C.replay_url("http://p.example/channel.ts", "xc", 0, 60, None, 0))

    def test_templates(self):
        s = _epoch(2026, 12, 26, 18, 0)
        now = s + 7200
        self.assertEqual(C.replay_url("http://x/live", "default|http://h/{utc}-{duration}-{lutc}.ts", s, 3600, None, now),
                         f"http://h/{s}-3600-{now}.ts")
        self.assertEqual(C.replay_url("http://x/live", "default|http://h/${start}/{offset}", s, 60, None, now),
                         f"http://h/{s}/7200")
        self.assertEqual(C.replay_url("http://x/live", "default|http://h/{Y}{m}{d}-{H}{M}.ts", s, 60, None, now),
                         "http://h/20261226-1800.ts")
        self.assertEqual(C.replay_url("http://x/live", "default|http://h/{start:Y-m-d H:M:S}/{end:YmdHMS}", s, 3600, None, now),
                         "http://h/2026-12-26 18:00:00/20261226190000")
        self.assertEqual(C.replay_url("http://x/live", "default|http://h/?d={duration:60}", s, 3600, None, now),
                         "http://h/?d=60")
        self.assertEqual(C.replay_url("http://x/live.ts", "append|?utc={utc}&lutc={lutc}", s, 60, None, now),
                         f"http://x/live.ts?utc={s}&lutc={now}")
        self.assertEqual(C.replay_url("http://x/live.ts?a=1", "shift", s, 60, None, now),
                         f"http://x/live.ts?a=1&utc={s}&lutc={now}")
        self.assertEqual(C.replay_url("http://f/CNN/index.m3u8", "flussonic", s, 3600, None, now),
                         f"http://f/CNN/archive-{s}-3600.ts")
        self.assertEqual(C.replay_url("http://f/CNN/mpegts", "flussonic", s, 60, None, now),
                         f"http://f/CNN/archive-{s}-60.ts")
        self.assertEqual(C.replay_url("http://f/CNN", "flussonic", s, 60, None, now),
                         f"http://f/CNN/archive-{s}-60.ts")

    def test_the_login_never_appears_in_logs(self):
        from services.log_redaction import redact
        line = redact("GET http://p.example/timeshift/joe/s3cret/60/2026-12-26:19-30/1234.ts")
        self.assertNotIn("s3cret", line)
        self.assertNotIn("joe", line)


class Plan(unittest.TestCase):
    now = _epoch(2026, 12, 26, 20, 0) + 17

    def test_a_finished_programme_from_its_start_with_padding(self):
        s, e = _epoch(2026, 12, 26, 18), _epoch(2026, 12, 26, 19)
        self.assertEqual(C.plan(3, s, e, None, self.now), {"at": s, "seconds": 3600 + C.END_PAD_SECONDS})

    def test_a_seek_floors_to_the_minute(self):
        s, e = _epoch(2026, 12, 26, 18), _epoch(2026, 12, 26, 19)
        p = C.plan(3, s, e, s + 61 * 10 + 5, self.now)
        self.assertEqual(p["at"], s + 600)
        # never before the programme, and never shorter than MIN_SECONDS
        self.assertEqual(C.plan(3, s, e, s - 999, self.now)["at"], s)
        self.assertEqual(C.plan(3, s, e, e + 3600, self.now)["seconds"], C.MIN_SECONDS)

    def test_the_programme_on_now_from_its_beginning(self):
        s, e = _epoch(2026, 12, 26, 19, 30), _epoch(2026, 12, 26, 21)
        self.assertEqual(C.plan(1, s, e, None, self.now)["at"], s)
        # a seek past the live edge stops a minute behind it
        self.assertEqual(C.plan(1, s, e, self.now + 600, self.now)["at"], C.floor_minute(self.now - 60))

    def test_not_started_or_older_than_the_archive(self):
        self.assertIsNone(C.plan(3, self.now + 60, self.now + 3600, None, self.now))
        old = self.now - 4 * 86400
        self.assertIsNone(C.plan(3, old, old + 3600, None, self.now))
        self.assertIsNone(C.plan(None, self.now - 3600, self.now - 60, None, self.now))

    def test_a_programme_cut_by_the_archive_edge_starts_inside_it(self):
        oldest = self.now - 3 * 86400
        p = C.plan(3, oldest - 1800, oldest + 1800, None, self.now)
        self.assertGreaterEqual(p["at"], oldest)
        self.assertEqual(p["at"] % 60, 0)


def _fresh_db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir()}/t.db")
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class Sync(unittest.TestCase):
    def test_xtream_sync_stores_and_clears_archive_days(self):
        from models.database import LiveChannel, Provider
        from routers.livetv import _upsert_channels
        db = _fresh_db()
        db.add(Provider(id=1, name="P", provider_type="xtream", server_url="http://p.example",
                        username="u", password="p"))
        db.commit()
        client = types.SimpleNamespace(live_stream_url=lambda sid, extension="ts": f"http://p.example/live/u/p/{sid}.ts")
        streams = [{"stream_id": 1, "name": "A", "category_id": "9", "tv_archive": 1, "tv_archive_duration": 7},
                   {"stream_id": 2, "name": "B", "category_id": "9"}]
        _upsert_channels(1, streams, {"9": "G"}, client, db, extension="ts")
        db.commit()
        got = {c.stream_id: (c.catchup_days, c.catchup_source) for c in db.query(LiveChannel)}
        self.assertEqual(got, {"1": (7, "xc"), "2": (None, None)})
        streams[0]["tv_archive"] = 0
        _upsert_channels(1, streams, {"9": "G"}, client, db, extension="ts")
        db.commit()
        self.assertIsNone(db.query(LiveChannel).filter_by(stream_id="1").one().catchup_days)

    def test_panel_clock_is_kept_from_the_login_answer(self):
        from routers import livetv as LT
        db = _fresh_db()
        stamp = int(datetime.now(timezone.utc).timestamp())
        local = (datetime.utcfromtimestamp(stamp) + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        LT._remember_output_formats(db, 5, {"server_info": {"time_now": local, "timestamp_now": stamp}})
        db.commit()
        self.assertEqual(LT.panel_clock_of(db, 5), {"zone": None, "offset": 7200})
        self.assertIsNone(LT.panel_clock_of(db, 6))

    def test_guide_sync_keeps_what_catchup_channels_aired(self):
        from models.database import LiveChannel, Provider
        from routers.livetv import _keep_aired
        db = _fresh_db()
        db.add(Provider(id=1, name="P", provider_type="xtream", server_url="http://p.example", username="u", password="p"))
        db.add(LiveChannel(provider_id=1, name="A", stream_id="1", stream_url="x", epg_channel_id="a.tv", catchup_days=3))
        db.add(LiveChannel(provider_id=1, name="B", stream_id="2", stream_url="x", epg_channel_id="b.tv"))
        db.commit()
        now = datetime.utcnow()
        progs = [{"channel_id": "a.tv", "start": now - timedelta(hours=2)},
                 {"channel_id": "a.tv", "start": now + timedelta(hours=1)},
                 {"channel_id": "b.tv", "start": now - timedelta(hours=5)}]
        kept = _keep_aired(db, 1, {"a.tv", "b.tv"}, progs)
        self.assertEqual(set(kept), {"a.tv"})
        self.assertAlmostEqual((kept["a.tv"] - (now - timedelta(hours=2))).total_seconds(), 0, delta=1)
        # no new listings for the id: everything that ended by now stays
        kept = _keep_aired(db, 1, {"a.tv"}, [])
        self.assertLessEqual(abs((kept["a.tv"] - datetime.utcnow()).total_seconds()), 2)


# ── The routes ────────────────────────────────────────────────────────────

class _Upstream(BaseHTTPRequestHandler):
    seen = []
    status = 200
    body = b"\x47" + b"\x00" * 187

    def do_GET(self):
        _Upstream.seen.append(self.path)
        self.send_response(_Upstream.status)
        self.send_header("Content-Type", "video/mp2t")
        self.end_headers()
        if _Upstream.status != 200:
            return
        try:
            for _ in range(50):
                self.wfile.write(_Upstream.body * 64)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):
        pass


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        from models.database import LiveChannel, Provider
        from routers import catchup as R
        from routers import livetv as LT
        _Upstream.seen, _Upstream.status = [], 200
        self.db = _fresh_db()
        self.addCleanup(self.db.close)
        self.db.add(Provider(id=1, name="P", provider_type="xtream", server_url=f"http://127.0.0.1:{self.port}",
                             username="u", password="p"))
        self.ch = LiveChannel(id=7, provider_id=1, name="Sports", stream_id="1234",
                              stream_url=f"http://127.0.0.1:{self.port}/live/u/p/1234.ts",
                              epg_channel_id="s.tv", catchup_days=3, catchup_source="xc", enabled=True)
        self.db.add(self.ch)
        self.db.commit()
        LT.set_setting(self.db, LT.PANEL_CLOCK_KEY.format(1), '{"zone": null, "offset": 0}')
        self.db.commit()
        self.user = types.SimpleNamespace(jellyfin_user_id="aa-bb", display_name="Kid")
        R._replays.clear()
        LT._stream_slots.leases.clear()
        patches = [
            mock.patch.object(R, "_my_channels", lambda db, user: [("item1", "c7", db.get(LiveChannel, 7))]),
            mock.patch("services.m3u_source.guard_origin", lambda p: "x"),
            mock.patch("services.ssrf.lan_origin_guard", lambda origin: (lambda url: True)),
            mock.patch("services.ssrf.check_url", self._allow),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    async def _allow(guard, url, waits=None):
        return True, ""

    def test_channels_lists_only_those_with_an_archive(self):
        from models.database import LiveChannel
        from routers import catchup as R
        other = LiveChannel(id=8, provider_id=1, name="News", stream_id="9", stream_url="x")
        self.db.add(other)
        self.db.commit()
        with mock.patch.object(R, "_my_channels", lambda db, user: [("item1", "c7", db.get(LiveChannel, 7)),
                                                                     ("item2", "c8", db.get(LiveChannel, 8))]):
            got = R.catchup_channels(user=self.user, db=self.db)
        self.assertEqual(got, {"channels": [{"item_id": "item1", "key": "c7", "days": 3}]})

    def test_programmes_lists_what_aired_inside_the_archive(self):
        from models.database import EPGProgram
        from routers import catchup as R
        now = datetime.utcnow().replace(second=0, microsecond=0)
        for h, title in ((-100, "Too old"), (-5, "Earlier"), (-1, "On now"), (2, "Later")):
            self.db.add(EPGProgram(channel_id="s.tv", title=title, start=now + timedelta(hours=h),
                                   stop=now + timedelta(hours=h + (4 if h == -5 else 2))))
        self.db.commit()
        got = R.catchup_programmes(item_id="item1", user=self.user, db=self.db)
        self.assertEqual([p["title"] for p in got["programmes"]], ["On now", "Earlier"])
        self.assertTrue(got["programmes"][0]["now"])
        self.assertEqual(got["days"], 3)

    def test_open_refuses_what_is_not_in_the_archive_or_not_mine(self):
        from routers import catchup as R
        now = int(datetime.now(timezone.utc).timestamp())
        with self.assertRaises(HTTPException) as e:
            R.open_replay(R.OpenBody(item_id="nope", start=now - 3600, end=now), user=self.user, db=self.db)
        self.assertEqual(e.exception.status_code, 404)
        with self.assertRaises(HTTPException) as e:
            R.open_replay(R.OpenBody(item_id="item1", start=now + 600, end=now + 3600), user=self.user, db=self.db)
        self.assertEqual(e.exception.status_code, 409)
        with self.assertRaises(HTTPException) as e:
            R.open_replay(R.OpenBody(item_id="item1", start=now - 5 * 86400, end=now - 5 * 86400 + 3600),
                          user=self.user, db=self.db)
        self.assertEqual(e.exception.status_code, 409)

    def _read_all(self, resp, limit=None):
        async def go():
            n = 0
            async for piece in resp.body_iterator:
                n += len(piece)
                if limit and n >= limit:
                    break
            await resp.body_iterator.aclose()
            return n
        return go()

    def test_a_replay_plays_through_one_film_connection_and_gives_it_back(self):
        from routers import catchup as R
        from routers import livetv as LT
        now = int(datetime.now(timezone.utc).timestamp())
        start = C.floor_minute(now - 7200)
        opened = R.open_replay(R.OpenBody(item_id="item1", start=start * 1000, end=(start + 3600) * 1000,
                                          title="The game"), user=self.user, db=self.db)
        self.assertEqual(opened["at"], start)

        async def go():
            resp = await R.replay_ts(opened["id"], at=start + 1805, db=self.db)
            leases = list(LT._stream_slots.leases.values())
            self.assertEqual([l.kind for l in leases], ["vod"])
            self.assertTrue(leases[0].owner.startswith("catchup:7:"))
            self.assertNotIn(opened["id"], leases[0].owner)
            n = await self._read_all(resp, limit=188 * 64 * 3)
            self.assertGreater(n, 0)
            await resp._read.close()
            return n
        asyncio.run(go())
        self.assertEqual(LT._stream_slots.leases, {})
        when = datetime.utcfromtimestamp(start + 1800).strftime("%Y-%m-%d:%H-%M")
        self.assertEqual(_Upstream.seen, [f"/timeshift/u/p/{(3600 + C.END_PAD_SECONDS - 1800) // 60}/{when}/1234.ts"])

    def test_a_recording_taking_the_connection_ends_the_replay(self):
        from routers import catchup as R
        from routers import livetv as LT
        now = int(datetime.now(timezone.utc).timestamp())
        opened = R.open_replay(R.OpenBody(item_id="item1", start=now - 7200, end=now - 3600),
                               user=self.user, db=self.db)

        async def go():
            resp = await R.replay_ts(opened["id"], db=self.db)
            lease = next(iter(LT._stream_slots.leases.values()))
            lease.on_preempt()          # what the broker calls when a recording takes it
            n = await self._read_all(resp)
            return n
        n = asyncio.run(go())
        self.assertLess(n, 188 * 64 * 50)
        self.assertEqual(LT._stream_slots.leases, {})

    def test_a_seek_replaces_the_read_before_it(self):
        from routers import catchup as R
        from routers import livetv as LT
        now = int(datetime.now(timezone.utc).timestamp())
        start = C.floor_minute(now - 7200)
        opened = R.open_replay(R.OpenBody(item_id="item1", start=start, end=start + 3600), user=self.user, db=self.db)

        async def go():
            first = await R.replay_ts(opened["id"], db=self.db)
            second = await R.replay_ts(opened["id"], at=start + 600, db=self.db)
            self.assertTrue(first._read.done.is_set())
            self.assertEqual(len(LT._stream_slots.leases), 1)
            await self._read_all(second, limit=188)
            await second._read.close()
        asyncio.run(go())
        self.assertEqual(len(_Upstream.seen), 2)

    def test_provider_refusal_gives_the_connection_back(self):
        from routers import catchup as R
        from routers import livetv as LT
        _Upstream.status = 404
        now = int(datetime.now(timezone.utc).timestamp())
        opened = R.open_replay(R.OpenBody(item_id="item1", start=now - 7200, end=now - 3600), user=self.user, db=self.db)
        with self.assertRaises(HTTPException) as e:
            asyncio.run(R.replay_ts(opened["id"], db=self.db))
        self.assertEqual(e.exception.status_code, 502)
        self.assertEqual(LT._stream_slots.leases, {})

    def test_an_unknown_replay_is_gone(self):
        from routers import catchup as R
        with self.assertRaises(HTTPException) as e:
            asyncio.run(R.replay_ts("x" * 32, db=self.db))
        self.assertEqual(e.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
