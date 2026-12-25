"""The Live TV catalog's look through the guide (services/livetv_catalog.py
guide_facts): counted by SQLite, one row for each kind of programme on a
channel, not by reading every programme into Python. With a million
programmes the whole web app stood still for seconds each ten minutes.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import random
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from tmp_dirs import temp_dir


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir()}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _by_hand(rows, now):
    """What the facts are, a programme at a time."""
    from services.epg_categories import infer_category
    from services.livetv_catalog import _types_from_category
    guide, seen, totals = set(), defaultdict(Counter), Counter()
    for cid, title, category, start, stop in rows:
        if stop < now - timedelta(hours=24):
            continue
        if stop >= now and start <= now + timedelta(hours=24):
            guide.add(cid)
        totals[cid] += 1
        for t in _types_from_category(category, title, infer_category):
            seen[cid][t] += 1
    types = {c: {t for t, n in k.items() if n >= max(2, 0.3 * totals[c])} for c, k in seen.items()}
    return guide, {c: t for c, t in types.items() if t}


class GuideFacts(unittest.TestCase):

    def setUp(self):
        from services import livetv_catalog
        self.catalog = livetv_catalog
        livetv_catalog._invalidate()
        self.addCleanup(livetv_catalog._invalidate)
        self.db = _db()
        self.addCleanup(self.db.close)

    def _fill(self, n):
        from models.database import EPGProgram
        r, now = random.Random(5), datetime.utcnow()
        rows = []
        for i in range(n):
            start = now + timedelta(minutes=r.randrange(-3000, 3000), seconds=i)     # no two at once
            rows.append((f"ch{r.randrange(40)}", r.choice(["NHL Hockey", "CTV News", "Cartoon hour", "Untitled", "Film: Up"]),
                         r.choice([None, "", "Sports", "sports event", "News", "Movie / Drama", "Children", "Other"]),
                         start, start + timedelta(minutes=30)))
        self.db.add_all([EPGProgram(channel_id=c, title=t, category=k, start=a, stop=b) for c, t, k, a, b in rows])
        self.db.commit()
        return rows, now

    def test_the_same_facts_as_a_programme_at_a_time(self):
        rows, now = self._fill(3000)
        guide, types = _by_hand(rows, now)
        facts = self.catalog.guide_facts(self.db)
        self.assertTrue(guide and types)
        self.assertEqual(guide, facts["with_guide"])
        self.assertEqual(types, facts["types"])

    def test_programmes_are_not_read_one_by_one(self):
        from unittest import mock
        self._fill(3000)
        with mock.patch.object(self.catalog, "_types_from_category", wraps=self.catalog._types_from_category) as look:
            self.catalog.guide_facts(self.db)
        self.assertLess(look.call_count, 40 * 8 * 5 + 1)      # channels x categories x titles, however long the guide

    def test_people_at_once_count_it_once(self):
        import threading
        import time
        from unittest import mock
        counted = []

        def count(db):
            counted.append(1)
            time.sleep(.1)
            return {"with_guide": {"ch1"}, "types": {}}
        with mock.patch.object(self.catalog, "_count_guide", side_effect=count):
            people = [threading.Thread(target=self.catalog.guide_facts, args=(None,)) for _ in range(6)]
            [t.start() for t in people]
            [t.join(5) for t in people]
        self.assertEqual(1, len(counted))

    def test_no_guide(self):
        self.assertEqual({"with_guide": set(), "types": {}}, self.catalog.guide_facts(self.db))


if __name__ == "__main__":
    unittest.main()
