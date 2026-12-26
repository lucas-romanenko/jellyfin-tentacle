"""#958: Upcoming is capped at the first 20 by date, but a title someone asked
for in Tentacle is never cut by that cap: an admin who just requested an
announced film (or sees a family member's request) finds it in Activity.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from datetime import timedelta
from unittest import mock

import models.database as mdb
from tests import test_activity_searching as base

LATER = [base._movie(8000 + k, f"Upcoming {k:02d}", digital=base._iso(base.NOW + timedelta(days=1 + k)))
         for k in range(30)]


class TestUpcomingRequestsKept(base._Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(base, "RADARR_MOVIES", base.RADARR_MOVIES + LATER)
        p.start(); self.addCleanup(p.stop)

    def _ask(self, user, tmdb):
        self.db.add(mdb.DownloadRequest(tmdb_id=tmdb, media_type="movie", user_id=user.id))
        self.db.commit()

    def titles(self, out):
        return [x["title"] for x in out["unreleased"]]

    def test_the_admins_own_request_past_the_20th_is_listed(self):
        self._ask(self.admin, 8029)
        out = self.activity()
        self.assertIn("Upcoming 29", self.titles(out))
        self.assertEqual(21, len(out["unreleased"]), "the first 20 by date, plus the request")
        self.assertEqual("Upcoming 29", self.titles(out)[-1], "still in date order")

    def test_someone_elses_request_past_the_20th_is_listed_for_the_admin(self):
        self._ask(self.kid, 8028)
        out = self.activity()
        card = next(x for x in out["unreleased"] if x["title"] == "Upcoming 28")
        self.assertEqual("Kid", card.get("for"))

    def test_without_requests_the_cap_still_holds(self):
        self.assertEqual(20, len(self.activity()["unreleased"]))

    def test_an_admin_who_hides_others_still_finds_their_own_request(self):
        self.admin.show_others_downloads = False
        self.db.commit()
        self._ask(self.admin, 8029)
        self._ask(self.kid, 8028)
        titles = self.titles(self.activity())
        self.assertIn("Upcoming 29", titles)
        self.assertNotIn("Upcoming 28", titles)

    def test_a_member_sees_every_title_they_asked_for(self):
        for k in range(25):
            self._ask(self.kid, 8000 + k)
        self.assertEqual(25, len(self.activity(user=self.kid)["unreleased"]))


if __name__ == "__main__":
    unittest.main()
