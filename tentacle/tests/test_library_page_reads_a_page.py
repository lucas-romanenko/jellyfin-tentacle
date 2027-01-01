"""The Library page (GET /api/library/items) reads the titles it shows, not
the whole library: with 25,000 films every page, search and filter took about
a second of the server's one Python at a time, and five for six people.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import random
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from tmp_dirs import temp_dir


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(f"sqlite:///{temp_dir()}/t.db", connect_args={"check_same_thread": False})
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


FIELDS = ("tmdb_id", "title", "year", "poster_path", "genres", "source", "source_tag", "tags", "date_added")
KEYS = {"title_asc": (lambda i: (i["title"] or "").lower(), False),
        "title_desc": (lambda i: (i["title"] or "").lower(), True),
        "rating": (lambda i: i.get("imdb_rating") or 0, True),
        "year_desc": (lambda i: i["year"] or "", True),
        "year_asc": (lambda i: i["year"] or "", False),
        None: (lambda i: i["date_added"], True)}


class LibraryPage(unittest.TestCase):

    def setUp(self):
        from models.database import ImdbRating, Movie, Series
        self.db = _db()
        self.addCleanup(self.db.close)
        r, day = random.Random(3), datetime(2026, 1, 1)
        for model, kind in ((Movie, "movie"), (Series, "series")):
            for n in range(120):
                self.db.add(model(
                    tmdb_id=1000 + n, title=r.choice(["the ", "The ", "A "]) + str(r.randrange(40)),
                    year=r.choice(["1999", "2020", None]), rating=r.choice([None, 5.5, 7.0]), genres=["Drama"],
                    source=r.choice(["provider_1", "radarr", "sonarr"]), source_tag=r.choice(["Netflix", "HBO", None]),
                    tags=["x"], date_added=day + timedelta(days=r.randrange(30))))
                # The page sorts and shows by IMDb's score (services/ratings.py)
                imdb, rt = r.choice([None, 6.1, 8.2]), r.choice([None, 94])
                if imdb or rt:
                    self.db.add(ImdbRating(imdb_id=f"tt{kind[0]}{n}", media_type=kind, tmdb_id=1000 + n,
                                           rating=imdb, rt_score=rt))
        self.db.commit()
        self.movie, self.series = Movie, Series

    def get(self, allowed=None, **k):
        from routers import library
        with mock.patch.object(library, "_sees_only_some", return_value=allowed is not None), \
                mock.patch("services.family.visible_titles", return_value=allowed), \
                mock.patch("services.watch_links.linker", return_value=SimpleNamespace(attach=lambda items: items)):
            return library.get_library_items(db=self.db, user=SimpleNamespace(id=1, is_admin=True), request=None, **k)

    def expected(self, sort, media_type=None, search=None):
        from models.database import ImdbRating
        items = []
        for model, kind in ((self.movie, "movie"), (self.series, "series")):
            if media_type in (None, kind):
                for m in self.db.query(model).order_by(model.date_added.desc()).all():
                    if search is None or search.lower() in m.title.lower():
                        i = {f: getattr(m, f) for f in FIELDS} | {"media_type": kind}
                        i.update({"rating": m.rating} if kind == "movie" else {"following": m.sonarr_monitored or False})
                        row = self.db.query(ImdbRating).filter_by(media_type=kind, tmdb_id=m.tmdb_id).first()
                        i["imdb_rating"] = row.rating if row else None
                        i["rt_score"] = (row.rt_score if row and kind == "movie" else None)
                        if not (i["imdb_rating"] or i["rt_score"]):
                            i["imdb_rating"] = i["rt_score"] = None
                        items.append(i)
        key, back = KEYS[sort]
        return sorted(items, key=key, reverse=back)

    def test_the_same_pages_as_the_whole_library_sorted(self):
        for sort in KEYS:
            for more in ({}, {"media_type": "movie"}, {"media_type": "series"}, {"search": "the 1"}):
                want = self.expected(sort, **more)
                for offset in (0, 48, 230, 1000):
                    with self.subTest(sort=sort, offset=offset, **more):
                        got = self.get(sort=sort, offset=offset, limit=48, **more)
                        self.assertEqual(want[offset:offset + 48], got["items"])
                        self.assertEqual(len(want), got["total"])

    def test_the_counts_by_source(self):
        got = self.get(source="vod", search="nothing has this name")
        want = {}
        for model in (self.movie, self.series):
            for m in self.db.query(model).order_by(model.id):
                if m.source_tag and m.source.startswith("provider_"):
                    want[m.source_tag] = want.get(m.source_tag, 0) + 1
        self.assertEqual(list(want.items()), list(got["source_breakdown"].items()))
        self.assertEqual([], got["items"])

    def test_only_what_this_person_may_open(self):
        allowed = {("movie", 1003), ("series", 1003), ("movie", 1050)}
        got = self.get(allowed=allowed)
        self.assertEqual(allowed, {(i["media_type"], i["tmdb_id"]) for i in got["items"]})
        self.assertEqual((3, {}), (got["total"], got["source_breakdown"]))

    def test_only_the_page_is_read(self):
        from sqlalchemy import event
        read = []
        for model in (self.movie, self.series):
            def loaded(target, context):
                read.append(target)
            event.listen(model, "load", loaded)
            self.addCleanup(event.remove, model, "load", loaded)
        self.db.expunge_all()
        self.assertEqual(48, len(self.get(limit=48)["items"]))
        self.assertLessEqual(len(read), 48)


if __name__ == "__main__":
    unittest.main()
