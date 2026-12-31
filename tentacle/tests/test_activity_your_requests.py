"""Activity carries the viewer's own requests (the apps' "Your requests").

Run from the tentacle/ directory:  python -m unittest discover -s tests

Tentacle web lists a person's waiting and declined requests on Discover →
Activity from /api/requests/mine; the plugin doesn't pass that call on, so the
apps (phone, TV) get the same rows inside /api/activity as "requests", with
"request_approver" for "Waiting for <name>".
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import models.database as mdb
import routers.activity as activity
from test_activity_robustness import _Db


class YourRequests(_Db):
    def setUp(self):
        super().setUp()
        self.owner = mdb.TentacleUser(jellyfin_user_id="a" * 32, display_name="Owner", is_admin=True)
        self.kid = mdb.TentacleUser(jellyfin_user_id="b" * 32, display_name="Kid", is_admin=False)
        self.other = mdb.TentacleUser(jellyfin_user_id="c" * 32, display_name="Other", is_admin=False)
        self.db.add_all([self.owner, self.kid, self.other])
        self.db.commit()
        mdb.set_setting(self.db, "jellyfin_user_id", "a" * 32)
        now = datetime.utcnow()

        def req(user, title, status, *, days_ago=0, note=None):
            self.db.add(mdb.MediaRequest(
                user_id=user.id, kind="movie", tmdb_id=100 + len(title), title=title, year="2020",
                poster_path="/p.jpg", status=status, note=note,
                decided_by=None if status == "pending" else "Owner",
                created_at=now - timedelta(days=days_ago + 1),
                decided_at=None if status == "pending" else now - timedelta(days=days_ago)))

        req(self.kid, "Waiting One", "pending")
        req(self.kid, "Said No", "declined", days_ago=2, note="Too scary")
        req(self.kid, "Old No", "declined", days_ago=40)
        req(self.kid, "Got It", "approved", days_ago=1)
        req(self.kid, "Broke", "failed", days_ago=1, note="Radarr down")
        req(self.other, "Someone Else", "pending")
        self.db.commit()
        from services import arr_insight
        patches = [
            mock.patch.object(activity, "_build_downloads", lambda db: []),
            mock.patch.object(activity, "_watch_arr_searches", lambda db: None),
            mock.patch.object(activity, "_get_wanted", lambda db: {"unreleased": [], "searching": []}),
            mock.patch.object(activity, "_get_recently_downloaded", lambda db: []),
            mock.patch.object(arr_insight, "coming_up", lambda db: []),
            mock.patch.object(activity, "_enrich_posters", lambda db, items: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _as(self, user):
        return activity.get_activity(request=None, db=self.db, user=user)

    def test_waiting_and_lately_declined_only(self):
        out = self._as(self.kid)
        self.assertEqual([("Waiting One", "pending"), ("Said No", "declined")],
                         [(r["title"], r["status"]) for r in out["requests"]])
        declined = out["requests"][1]
        self.assertEqual(("Owner", "Too scary", "2020", "/p.jpg"),
                         (declined["decided_by"], declined["note"], declined["year"], declined["poster_path"]))
        self.assertEqual("Owner", out["request_approver"])

    def test_never_someone_elses(self):
        self.assertEqual(["Someone Else"], [r["title"] for r in self._as(self.other)["requests"]])
        owner = self._as(self.owner)       # an admin sees only their own here too
        self.assertEqual([], owner["requests"])
        self.assertEqual("", owner["request_approver"])

    def test_other_keys_unchanged(self):
        out = self._as(self.kid)
        for key in ("downloads", "searching", "unreleased", "recently_downloaded", "problems",
                    "coming_up", "for_names"):
            self.assertIn(key, out)

    def test_no_user_no_requests(self):
        self.assertEqual([], self._as(None)["requests"])


if __name__ == "__main__":
    unittest.main()
