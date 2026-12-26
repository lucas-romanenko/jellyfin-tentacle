"""Extra TV guides (#960): a second XMLTV for channels the provider's guide
doesn't cover, so the served guide and recording rules see them.

Run from the tentacle/ directory:  python -m unittest discover -s tests

On one install the provider's guide had no listings for any of 24 national
channels, and most of the household's recordings came from one of them; a
local scraper published an XMLTV for those channels, but only Jellyfin could
read it, so Tentacle's recording rules never saw the games.
"""
import logging
import os
import shutil
import unittest
from datetime import datetime, timedelta
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
import routers.livetv as livetv_router
import services.extra_guides as X
import services.xmltv as xmltv
from services.recording_rules import match as M
from tmp_dirs import temp_dir


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


def _stamp(dt):
    return dt.strftime("%Y%m%d%H%M%S +0000")


PROVIDER_URL = "http://192.0.2.10/xmltv.php"
EXTRA_URL = "http://192.0.2.20/guide.xml"


def _programme(cid, start, title, extra=""):
    return (f'<programme start="{_stamp(start)}" stop="{_stamp(start + timedelta(hours=1))}" channel="{cid}">'
            f'{title}{extra}</programme>')


class ExtraGuides(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        engine = create_engine(f"sqlite:///{self.tmp}/t.db")
        mdb.Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        self.db = self.Session()
        self.addCleanup(self.db.close)
        p = mdb.Provider(name="P", server_url="http://192.0.2.10", username="u", password="p",
                         live_tv_enabled=True)
        self.db.add(p)
        self.db.commit()
        self.pid = p.id
        self.ch = {}
        # AMC: in the provider's guide (and in the extra one by name: the provider wins).
        # BTV: not in the provider's guide; the extra guide has it by name.
        # 3 SPORT: not in either by name ("Go3 Sport 1"): the admin picks it.
        for sid, name, tvg in (("1", "CA: AMC HD", "AMC.ca"), ("2", "LT: BTV HD", None),
                               ("3", "LT: 3 SPORT HD", None)):
            c = mdb.LiveChannel(provider_id=p.id, name=name, stream_id=sid, epg_channel_id=tvg,
                                stream_url=f"http://192.0.2.10/live/{sid}.ts", enabled=True)
            self.db.add(c)
            self.ch[sid] = c
        self.db.commit()
        for patcher in (mock.patch.object(xmltv, "XMLTV_CACHE_DIR", os.path.join(self.tmp, "cache")),
                        mock.patch.object(X, "SessionLocal", self.Session),
                        mock.patch.object(livetv_router, "SessionLocal", self.Session),
                        mock.patch("services.artwork_language.content_language", return_value="en")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.start = datetime.utcnow().replace(microsecond=0) + timedelta(hours=1)
        self._write(PROVIDER_URL,
                    '<tv><channel id="AMC.ca"><display-name>AMC</display-name></channel>'
                    + _programme("AMC.ca", self.start, "<title>Provider film</title>") + "</tv>")
        self._write_extra()

    def _write(self, url, feed):
        with open(xmltv._get_cache_path(url), "w", encoding="utf-8") as f:
            f.write(feed)

    def _write_feed(self, feed):
        """The extra guide's download: in its own cache once it is added."""
        self.extra_feed = feed
        if getattr(self, "sid", None):
            path = X.cache_path(self.sid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".new", "w", encoding="utf-8") as f:
                f.write(feed)
            os.replace(path + ".new", path)    # as a download lands: a new file, never in place

    def _write_extra(self, more=""):
        s = self.start
        self._write_feed(
                    '<tv><channel id="AMC.lt"><display-name>AMC</display-name></channel>'
                    '<channel id="btv.lt"><display-name>BTV</display-name></channel>'
                    '<channel id="Go3.Sport1.lt"><display-name>Go3 Sport 1</display-name></channel>'
                    + _programme("AMC.lt", s, "<title>Extra film</title>")
                    + _programme("btv.lt", s, "<title>Žinios</title>")
                    + _programme("Go3.Sport1.lt", s,
                                 '<title lang="lt">Krepšinis: Žalgiris – Rytas</title>'
                                 '<title lang="en">Basketball: Zalgiris vs Rytas</title>')
                    + more + "</tv>")

    def _provider_sync(self):
        data = {"id": self.pid, "channels": [], "enabled_count": 3, "epg_url": PROVIDER_URL,
                "provider_type": "xtream", "user_agent": "t"}
        return livetv_router._run_epg_sync_background(data)

    def _add_source(self):
        src = X.add(self.db, EXTRA_URL)
        self.sid = src.id
        self._write_feed(self.extra_feed)
        return src.id

    def _client(self):
        app = FastAPI()
        app.include_router(livetv_router.router)
        app.dependency_overrides[mdb.get_db] = lambda: self.db
        app.dependency_overrides[livetv_router.require_admin] = lambda: None
        return TestClient(app)

    def _get(self, sid):
        self.db.expire_all()
        return self.db.query(mdb.LiveChannel).filter(mdb.LiveChannel.stream_id == sid).one()

    # ── automatic: only where the provider has nothing ─────────────────────

    def test_a_channel_the_provider_lacks_takes_the_extra_guide_by_name(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        btv = self._get("2")
        self.assertEqual(f"guide{sid}:btv.lt", btv.guide_epg_id)
        xml = self._client().get("/hdhr/xmltv.xml").text
        self.assertIn("<title>Žinios</title>", xml)
        self.assertIn("<title>Provider film</title>", xml)

    def test_the_providers_guide_wins_where_it_has_programmes(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        self.assertEqual("AMC.ca", self._get("1").guide_epg_id)
        self.assertNotIn("<title>Extra film</title>", self._client().get("/hdhr/xmltv.xml").text)
        self.assertEqual(0, self.db.query(mdb.EPGProgram).filter_by(channel_id=f"guide{sid}:AMC.lt").count(),
                         "no channel uses it: not stored")

    def test_the_provider_sync_keeps_the_extra_match_and_its_programmes(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        self.assertTrue(self._provider_sync())
        self.assertEqual(f"guide{sid}:btv.lt", self._get("2").guide_epg_id)
        self.assertEqual(1, self.db.query(mdb.EPGProgram).filter_by(channel_id=f"guide{sid}:btv.lt").count())

    def test_once_the_provider_has_the_channel_its_guide_takes_over(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        self._write(PROVIDER_URL,
                    '<tv><channel id="AMC.ca"><display-name>AMC</display-name></channel>'
                    '<channel id="BTV.lt"><display-name>BTV</display-name></channel>'
                    + _programme("AMC.ca", self.start, "<title>Provider film</title>")
                    + _programme("BTV.lt", self.start, "<title>Provider news</title>") + "</tv>")
        self.assertTrue(self._provider_sync())
        self.assertEqual("BTV.lt", self._get("2").guide_epg_id)

    # ── picked by the admin ─────────────────────────────────────────────────

    def test_a_picked_channel_shows_the_listing_in_the_households_language(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))   # the picker reads the copy the first read left
        hits = self._client().get("/api/live/guide-sources/channels", params={"q": "go3 sport"}).json()["channels"]
        self.assertEqual([f"guide{sid}:Go3.Sport1.lt"], [h["guide_id"] for h in hits])
        with mock.patch.object(X, "sync_in_background") as bg:
            r = self._client().put(f"/api/live/channels/{self.ch['3'].id}",
                                   json={"epg_id_override": hits[0]["guide_id"]})
        self.assertEqual(200, r.status_code, r.text)
        bg.assert_called_once_with(sid, fresh=False)
        self.assertTrue(X.sync(sid, fresh=False))
        self.assertEqual(f"guide{sid}:Go3.Sport1.lt", self._get("3").guide_epg_id)
        p = self.db.query(mdb.EPGProgram).filter_by(channel_id=f"guide{sid}:Go3.Sport1.lt").one()
        self.assertEqual("Basketball: Zalgiris vs Rytas", p.title)
        self.assertEqual("Krepšinis: Žalgiris – Rytas", p.other_titles)
        self.assertIn("<title>Basketball: Zalgiris vs Rytas</title>", self._client().get("/hdhr/xmltv.xml").text)
        status = self._client().get(f"/api/live/guide-sources/channel/{self.ch['3'].id}").json()
        self.assertEqual(("extra", True, True, "Go3 Sport 1"),
                         (status["from"], status["picked"], status["has_listings"], status["listing"]))

    def test_the_provider_sync_never_deletes_a_picked_extra_listing(self):
        sid = self._add_source()
        self.ch["3"].epg_id_override = f"guide{sid}:Go3.Sport1.lt"
        self.db.commit()
        self.assertTrue(X.sync(sid, fresh=False))
        self.assertTrue(self._provider_sync())
        self.assertEqual(f"guide{sid}:Go3.Sport1.lt", self._get("3").epg_id_override)
        self.assertEqual(1, self.db.query(mdb.EPGProgram)
                         .filter_by(channel_id=f"guide{sid}:Go3.Sport1.lt").count())

    def test_coverage_counts_only_the_providers_own_channels(self):
        sid = self._add_source()
        self.ch["3"].epg_id_override = f"guide{sid}:Go3.Sport1.lt"
        self.db.commit()
        self.assertTrue(self._provider_sync())
        import json
        report = json.loads(mdb.get_setting(self.db, livetv_router._EPG_COVERAGE_KEY.format(self.pid)))
        self.assertEqual(2, report["enabled"]["channels"])

    def test_a_rule_with_english_names_finds_a_local_language_title(self):
        listing = M.Listing(title="Krepšinis: Žalgiris – Rytas",
                            other_titles="Basketball: Zalgiris vs Rytas")
        self.assertIn("zalgiris vs rytas", listing.text(description=False))
        self.assertNotIn("zalgiris vs rytas", M.Listing(title="Krepšinis").text())

    # ── failures and removal ────────────────────────────────────────────────

    def test_a_failed_read_keeps_the_last_listings(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        import requests
        with mock.patch.object(xmltv.requests, "get", side_effect=requests.exceptions.ConnectionError("x")):
            self.assertFalse(X.sync(sid, fresh=True))
        self.db.expire_all()
        src = self.db.get(mdb.GuideSource, sid)
        self.assertEqual((1, "the address couldn't be reached"), (src.failures, src.last_error))
        self.assertEqual(f"guide{sid}:btv.lt", self._get("2").guide_epg_id)
        self.assertEqual(1, self.db.query(mdb.EPGProgram).filter_by(channel_id=f"guide{sid}:btv.lt").count())
        self.assertFalse(X.due(src, datetime.utcnow()))
        self.assertTrue(X.due(src, datetime.utcnow() + timedelta(minutes=6)))

    def test_a_feed_without_the_channels_programmes_keeps_the_last_listings(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        self._write_feed('<tv><channel id="btv.lt"><display-name>BTV</display-name></channel></tv>')
        self.assertFalse(X.sync(sid, fresh=False))
        self.assertEqual(1, self.db.query(mdb.EPGProgram).filter_by(channel_id=f"guide{sid}:btv.lt").count())
        # the bad file doesn't stay: the picker still lists the guide's channels
        self.assertIn("Go3 Sport 1", [c["names"][0] for c in X.feed_channels(self.db.get(mdb.GuideSource, sid))])
        self.assertIn("Go3.Sport1.lt", open(X.cache_path(sid), encoding="utf-8").read())

    def test_a_pick_with_nothing_on_yet_isnt_a_broken_guide(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self._write_extra('<channel id="empty.lt"><display-name>Empty</display-name></channel>')
        self.ch["3"].epg_id_override = f"guide{sid}:empty.lt"
        self.db.commit()
        self.assertTrue(X.sync(sid, fresh=False))
        self.db.expire_all()
        self.assertEqual(0, self.db.get(mdb.GuideSource, sid).failures)

    def test_a_save_that_fails_is_a_failure_with_its_back_off(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        with mock.patch.object(X, "_store", side_effect=RuntimeError("database is locked")):
            self.assertFalse(X.sync(sid, fresh=False))
        self.db.expire_all()
        src = self.db.get(mdb.GuideSource, sid)
        self.assertEqual(1, src.failures)
        self.assertFalse(X.due(src, datetime.utcnow()))

    def test_a_removed_guides_read_writes_nothing_and_ids_are_not_reused(self):
        sid = self._add_source()
        X.remove(self.db, sid)
        self.assertFalse(os.path.exists(X.cache_path(sid)))
        self.assertGreater(X.add(self.db, "http://192.0.2.30/other.xml").id, sid)

    def test_the_extra_title_in_the_households_language_must_have_text(self):
        import xml.etree.ElementTree as ET
        el = ET.fromstring('<programme start="20260101000000 +0000" stop="20260101010000 +0000" channel="a">'
                           '<title lang="lt"></title><title lang="en">Evening News</title></programme>')
        self.assertEqual("Evening News", xmltv._programme_dict(el, "a", "lt")["title"])

    def test_removing_it_takes_its_listings_and_picks_away(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.ch["3"].epg_id_override = f"guide{sid}:Go3.Sport1.lt"
        self.db.commit()
        self.assertTrue(X.sync(sid, fresh=False))
        with mock.patch.object(livetv_router, "_refresh_guide_quietly"):
            self.assertEqual(200, self._client().delete(f"/api/live/guide-sources/{sid}").status_code)
        self.assertEqual(0, self.db.query(mdb.EPGProgram).filter(
            mdb.EPGProgram.channel_id.like("guide%")).count())
        self.assertIsNone(self._get("3").epg_id_override)
        self.assertIsNone(self._get("2").epg_name_match)

    def test_adding_checks_the_address_and_never_shows_it_back(self):
        c = self._client()
        self.assertEqual(400, c.post("/api/live/guide-sources", json={"url": "file:///etc/passwd"}).status_code)
        with mock.patch.object(X, "sync_in_background") as bg:
            r = c.post("/api/live/guide-sources", json={"url": "https://epg.example/lt.xml?token=secret"})
        self.assertEqual(200, r.status_code, r.text)
        bg.assert_called_once()
        self.assertEqual(400, c.post("/api/live/guide-sources",
                                     json={"url": "https://epg.example/lt.xml?token=secret"}).status_code)
        listed = c.get("/api/live/guide-sources").text
        self.assertNotIn("secret", listed)
        self.assertIn('"name":"epg.example"', listed.replace(" ", ""))
        self.assertNotIn("lt.xml", listed)

    def test_a_match_the_provider_takes_over_is_cleared_not_left_dangling(self):
        """Review: a channel skipped because its provider guide now has
        programmes must not keep pointing at listings no longer stored."""
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        btv = self._get("2")
        btv.epg_channel_id = "BTV.other"
        self.db.add(mdb.EPGProgram(channel_id="BTV.other", title="Another provider's", start=self.start,
                                   stop=self.start + timedelta(hours=1)))
        self.db.commit()
        self.assertTrue(X.sync(sid, fresh=False))
        self.assertEqual("BTV.other", self._get("2").guide_epg_id)

    def test_a_pick_of_another_kind_clears_an_old_match(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self.assertTrue(X.sync(sid, fresh=False))
        btv = self._get("2")
        btv.epg_id_override = "AMC.ca"
        self.db.commit()
        self.assertTrue(X.sync(sid, fresh=False))
        self.assertIsNone(self._get("2").epg_name_match)

    def test_the_providers_guide_end_ignores_extra_listings(self):
        self.assertTrue(self._provider_sync())
        sid = self._add_source()
        self._write_extra(_programme("btv.lt", self.start + timedelta(days=9), "<title>Far</title>"))
        self.assertTrue(X.sync(sid, fresh=False))
        self.ch["3"].epg_id_override = f"guide{sid}:btv.lt"
        self.db.commit()
        ends = livetv_router._guide_ends_at(self.db, self.pid)
        self.assertLess(ends, self.start + timedelta(days=1))

    def test_a_backup_leaves_extra_picks_out_and_a_restore_keeps_this_installs(self):
        from services import backup
        sid = self._add_source()
        self.ch["3"].epg_id_override = f"guide{sid}:Go3.Sport1.lt"
        self.db.commit()
        data = backup.export(self.db)
        rows = [c for p in data["providers"] for c in p.get("live_channels", [])]
        self.assertIn("LT: 3 SPORT HD", [c["name"] for c in rows])
        self.assertFalse(any("guide" in (c.get("epg_id_override") or "") for c in rows), rows)

    def test_installs_without_extra_guides_are_unchanged(self):
        self.assertTrue(self._provider_sync())
        self.assertFalse(X.sync_due(self.db))
        self.assertIsNone(self._get("2").guide_epg_id)
        self.assertEqual("AMC.ca", self._get("1").guide_epg_id)


class TitleLanguage(unittest.TestCase):
    def test_the_provider_feed_keeps_its_first_title(self):
        import xml.etree.ElementTree as ET
        el = ET.fromstring('<programme start="20260101000000 +0000" stop="20260101010000 +0000" channel="a">'
                           '<title lang="lt">Vietinis</title><title lang="en">English</title></programme>')
        self.assertEqual("Vietinis", xmltv._programme_dict(el, "a")["title"])
        self.assertNotIn("other_titles", xmltv._programme_dict(el, "a"))
        p = xmltv._programme_dict(el, "a", "en")
        self.assertEqual(("English", "Vietinis"), (p["title"], p["other_titles"]))
        p = xmltv._programme_dict(el, "a", "fr")
        self.assertEqual(("Vietinis", "English"), (p["title"], p["other_titles"]))


if __name__ == "__main__":
    unittest.main()
