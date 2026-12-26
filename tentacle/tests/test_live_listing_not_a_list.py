"""One odd answer among a provider's channel lists fails that group, not the
whole Live TV channel sync.

Run from the tentacle/ directory:  python -m unittest discover -s tests

A panel answered one of 38 group requests of a nightly channel sync with an
object instead of a list. `all_streams.extend()` took its keys, and the sync
ended with "'str' object has no attribute 'get'": no channel of the other 37
groups was saved, so event channels kept the names of the day before.
"""
import logging
import types
import unittest
from unittest import mock

import routers.livetv as livetv
import services.discovery as discovery
import services.provider_new as provider_new
import services.xtream_client as xc
from models.database import LiveChannel, LiveChannelGroup
from services.exceptions import ProviderDataError
from test_nightly_live_channels import STREAMS, _Base

ACCOUNT = {"user_info": {"auth": 1, "status": "Active"}, "server_info": {"url": "panel.example"}}
REFUSED = {"user_info": {"auth": 0}}


class _Session:
    """The panel behind the real client: an answer per category id."""
    answers = {}

    def __init__(self):
        self.headers = {}

    def get(self, url, timeout=None):
        category = url.rsplit("category_id=", 1)[1] if "category_id=" in url else None
        if "get_live_categories" in url:
            body = self.answers.get("categories", [])
        elif "get_live_streams" in url:
            body = self.answers.get(category, [])
        else:
            body = ACCOUNT
        return types.SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: body, text="")

    def close(self):
        pass


class _Panel(_Base):
    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(xc, "XtreamClient", REAL), mock.patch.object(xc.requests, "Session", _Session),
                  mock.patch.object(xc, "XTREAM_MIN_REQUEST_GAP", 0), mock.patch.object(discovery, "CHANNEL_GAP_SECONDS", 0)):
            p.start()
            self.addCleanup(p.stop)
        _Session.answers = {k: [dict(s) for s in v] for k, v in STREAMS.items()}
        self.db.query(LiveChannelGroup).filter_by(name="NEWS").update({"enabled": True})
        self.db.commit()

    def sync(self):
        return discovery.refresh_live_channels(self.db)

    def names_followed(self):
        return self.channel("501").name.startswith("ESPN+ 07: Leafs at Bruins")


REAL = xc.XtreamClient


class OneOddAnswer(_Panel):
    def test_control_every_group_a_list(self):
        self.sync()
        self.assertTrue(self.names_followed())
        self.assertEqual("NEWS ONE", self.channel("601").name)

    def test_the_account_details_for_one_group_leave_the_others_read(self):
        _Session.answers["20"] = ACCOUNT
        self.sync()
        self.assertTrue(self.names_followed())

    def test_a_group_read_that_way_marks_no_channel_as_gone(self):
        del _Session.answers["10"][1]           # 502 isn't listed, but the read isn't complete
        _Session.answers["20"] = ACCOUNT
        self.sync()
        self.assertTrue(self.names_followed())
        self.assertIsNone(self.channel("502").provider_missing_since)

    def test_a_channel_without_a_number_is_skipped_alone(self):
        for bad in (None, "", "abc", "12.5"):
            _Session.answers["20"] = [{"stream_id": bad, "name": "ODD", "category_id": "20"}, "text",
                                      {"stream_id": 601, "name": "NEWS ONE", "category_id": "20"}]
            with self.subTest(bad=bad):
                self.sync()
                self.assertTrue(self.names_followed())
                self.assertEqual("NEWS ONE", self.channel("601").name)
                self.assertEqual(0, self.db.query(LiveChannel).filter_by(name="ODD").count())

    def test_nothing_is_an_empty_group(self):
        for empty in ([], {}):
            _Session.answers["20"] = empty
            with self.subTest(empty=empty):
                self.sync()
                self.assertTrue(self.names_followed())

    def test_null_is_a_failed_read_not_an_empty_group(self):
        _Session.answers["10"] = None
        self.sync()
        self.assertEqual("NEWS ONE", self.channel("601").name)
        self.assertIsNone(self.channel("501").provider_missing_since)
        self.assertIsNone(self.channel("502").provider_missing_since)

    def test_every_group_that_way_is_a_failed_sync_that_says_why(self):
        _Session.answers["10"] = _Session.answers["20"] = REFUSED
        with self.assertRaises(ProviderDataError) as e:
            livetv._sync_channels_from_xtream(
                {"id": self.pid, "name": "Bears", "server_url": "http://192.0.2.10", "username": "u",
                 "password": "p", "user_agent": "x"}, self.db)
        self.assertIn("refused the login", str(e.exception))
        self.assertIsNotNone(self.channel("501"))


class OtherReaders(_Panel):
    def test_the_new_groups_reader_goes_on_with_the_next_group(self):
        _Session.answers["10"] = ACCOUNT
        groups = self.db.query(LiveChannelGroup).order_by(LiveChannelGroup.category_id).all()
        read = provider_new.read_channels(self.db, groups, force=True)
        self.assertEqual(1, read)
        self.assertEqual("NEWS ONE", self.channel("601").name)

    def test_the_group_sync_says_what_came_instead(self):
        _Session.answers["categories"] = ACCOUNT
        with self.assertRaises(ProviderDataError):
            livetv._sync_groups_from_xtream(
                {"id": self.pid, "name": "Bears", "server_url": "http://192.0.2.10", "username": "u",
                 "password": "p", "user_agent": "x"}, self.db)
        self.assertEqual(2, self.db.query(LiveChannelGroup).count())


del _Base   # its own tests belong to test_nightly_live_channels

if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
