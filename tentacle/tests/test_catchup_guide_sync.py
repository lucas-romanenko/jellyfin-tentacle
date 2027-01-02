"""A provider whose channels have catch-up (#867) and whose guide covers about a
day: the aired programmes kept for replays are the bulk of what is stored, and
the guide sync must not take the next, healthy guide for a partial one.

Run from the tentacle/ directory:  python -m unittest tests.test_catchup_guide_sync
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from tmp_dirs import temp_dir

CHANNELS = 60


class GuideSync(unittest.TestCase):
    def setUp(self):
        import models.database as mdb
        from models.database import LiveChannel, Provider
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        engine = create_engine(f"sqlite:///{temp_dir()}/t.db")
        mdb.Base.metadata.create_all(engine)
        self.S = sessionmaker(bind=engine)
        db = self.S()
        db.add(Provider(id=1, name="P", provider_type="xtream", server_url="http://p.example",
                        username="u", password="p"))
        for n in range(CHANNELS):
            db.add(LiveChannel(provider_id=1, name=f"C{n}", stream_id=str(n), stream_url="x", enabled=True,
                               epg_channel_id=f"c{n}.tv", catchup_days=self.archive(n)))
        db.commit()
        db.close()

    def archive(self, n):
        return 7

    def feed(self, hours, channels=CHANNELS):
        """A guide of hourly programmes, from the one on now."""
        now = datetime.utcnow().replace(minute=0, second=0, microsecond=0)
        return [{"channel_id": f"c{n}.tv", "title": f"P{h}", "start": now + timedelta(hours=h),
                 "stop": now + timedelta(hours=h + 1)} for n in range(channels) for h in range(hours)]

    def sync(self, programmes):
        from models.database import LiveChannel, Provider
        from routers import livetv as LT
        db = self.S()
        data = LT._epg_provider_data(db.get(Provider, 1), db.query(LiveChannel).all())
        db.close()
        with mock.patch.object(LT, "SessionLocal", self.S), \
                mock.patch("services.xmltv.stream_parse_xmltv", lambda **k: programmes):
            return LT._sync_epg_once(data, attempts=1)

    def a_day_passes(self):
        from models.database import EPGProgram
        db = self.S()
        for p in db.query(EPGProgram):
            p.start -= timedelta(days=1)
            p.stop -= timedelta(days=1)
        db.commit()
        db.close()

    def upcoming(self):
        from models.database import EPGProgram
        db = self.S()
        try:
            return db.query(EPGProgram).filter(EPGProgram.stop > datetime.utcnow()).count()
        finally:
            db.close()

    def nights(self, count, hours):
        """Nights (1 = first) on which a full, healthy guide was refused."""
        refused = []
        for night in range(1, count + 1):
            if not self.sync(self.feed(hours)):
                refused.append(night)
            self.a_day_passes()
        return refused

    def test_a_one_day_guide_is_taken_every_night(self):
        self.assertEqual(self.nights(20, 25), [])

    def test_what_aired_is_kept_and_the_new_guide_is_there(self):
        self.nights(12, 25)
        self.assertTrue(self.sync(self.feed(25)))
        self.assertEqual(self.upcoming(), CHANNELS * 25)

    def test_a_partial_guide_is_still_refused(self):
        self.nights(12, 48)
        before = self.upcoming()
        self.assertFalse(self.sync(self.feed(1, channels=20)))
        self.assertEqual(self.upcoming(), before)


class WithoutCatchUp(GuideSync):
    """The same nights with no archive anywhere: as before."""

    def archive(self, n):
        return None


if __name__ == "__main__":
    unittest.main()
