"""A paused download says "Paused", not "Queued 0%" (issue #1237).

When the download client is paused (a schedule in SABnzbd, or someone pressed
Pause and forgot), Radarr's queue reports status="paused" with
trackedDownloadState="downloading" and no message. classify_queue_item()
folded that into "queued" with no reason, so every screen showed "Queued 0%"
for hours and the downloads looked stuck.

Paused is now its own status with a short reason. It stays out of stall
tracking (never "stuck", never auto-fixed or blocklisted), and an import
decision still wins over it. Every screen that names "queued" also names
"paused", or a paused item would fall through to "Downloading 0%".

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import re
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import services.download_health as dh

ROOT = Path(__file__).resolve().parents[2]


def _item(sizeleft=100, status="paused", **extra):
    item = {"id": 1, "downloadId": "x", "size": 100, "sizeleft": sizeleft, "status": status,
            "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok"}
    item.update(extra)
    return item


class PausedClassified(unittest.TestCase):
    def test_paused_at_zero_is_paused_with_a_reason(self):
        cls = dh.classify_queue_item(_item(), {})
        self.assertEqual(cls["status"], "paused")
        self.assertTrue(cls["reason"])

    def test_paused_part_way_is_paused(self):
        cls = dh.classify_queue_item(_item(sizeleft=60), {})
        self.assertEqual(cls["status"], "paused")
        self.assertTrue(cls["reason"])

    def test_queued_still_queued(self):
        self.assertEqual(dh.classify_queue_item(_item(status="queued"), {})["status"], "queued")

    def test_old_stall_entry_never_makes_paused_stuck(self):
        since = (datetime.utcnow() - timedelta(days=2)).isoformat()
        cls = dh.classify_queue_item(_item(), {"x": {"sizeleft": 100, "since": since}})
        self.assertEqual(cls["status"], "paused")
        self.assertEqual(cls["stalled_minutes"], 0.0)

    def test_import_blocked_wins_over_paused(self):
        cls = dh.classify_queue_item(_item(sizeleft=0, trackedDownloadState="importBlocked"), {})
        self.assertEqual(cls["status"], "import_blocked")

    def test_arr_message_is_kept_as_the_reason(self):
        item = _item(statusMessages=[{"messages": ["Paused by schedule"]}])
        self.assertEqual(dh.classify_queue_item(item, {})["reason"], "Paused by schedule")


class PausedOnEveryScreen(unittest.TestCase):
    SCREENS = [
        ROOT / "tentacle" / "static" / "js" / "pages.js",
        ROOT / "tentacle-plugin" / "Inject" / "tentacle-discover.js",
        ROOT / "tentacle-plugin" / "Inject" / "tentacle-search.js",
    ]

    def test_every_queued_label_has_a_paused_one(self):
        for path in self.SCREENS:
            src = path.read_text(encoding="utf-8")
            queued = len(re.findall(r"status === 'queued'", src))
            paused = len(re.findall(r"status === 'paused'", src))
            self.assertGreater(queued, 0, path.name)
            self.assertEqual(paused, queued, f"{path.name}: a 'queued' label without a 'paused' one")

    def test_health_table_and_sort_know_paused(self):
        src = (ROOT / "tentacle" / "static" / "js" / "pages.js").read_text(encoding="utf-8")
        self.assertTrue(re.search(r"paused:\s*\{ label: 'Paused'", src), "health table has no Paused badge")
        from routers.activity import _DOWNLOAD_STATUS_ORDER as order
        self.assertIn("paused", order)
        self.assertGreater(order["paused"], order["queued"])
        self.assertLess(order["paused"], order["warning"])


if __name__ == "__main__":
    unittest.main()
