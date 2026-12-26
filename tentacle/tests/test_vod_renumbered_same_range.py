"""A provider renumbers its films within the same range (#1069).

The provider rebuilds its panel and hands its films new stream ids taken from
the ids it already used: film A's .strm plays 102, and 102 is now film B.
#263 only repoints a .strm whose stream is no longer listed at all, so here
every film kept playing another film, night after night, and the sync said
"completed".

Now a film's .strm is repointed when, two complete syncs in a row, the stream
it plays is listed as another of our films and the film itself was listed
under another stream. One night alone never moves a file: one bad answer
from a provider must not move thousands. Films may trade ids in one night.
"""
import unittest
from datetime import timedelta

import services.sync as sync
from models.database import Movie
from test_vod_namesakes import TMDB, stream
from test_vod_relisted_streams import Relisted, FILLER

FILMS = {194: ("Amelie", "2001"), 603: ("The Matrix", "1999"), 680: ("Pulp Fiction", "1994"),
         949: ("Heat", "1995"), 278: ("The Shawshank Redemption", "1994")}


class RenumberedSameRange(Relisted):
    def setUp(self):
        super().setUp()
        for tid, (title, year) in FILMS.items():
            TMDB.films[tid] = (title, year)
            TMDB.search[title] = tid

    def night(self):
        """A day later: the renumber marks age a day too."""
        for r in self.db.query(Movie).filter(Movie.renumbered_since.isnot(None)):
            r.renumbered_since -= timedelta(days=1)
        self.db.commit()
        return super().night()

    def list_films(self, ids, hints=True):
        """ids: tmdb_id -> stream id"""
        self.catalogue(*[stream(f"{FILMS[t][0]} ({FILMS[t][1]})", sid, t if hints else None)
                         for t, sid in ids.items()])

    def plays(self, tid):
        return self.strm(tid).read_text().rsplit("/", 1)[1]

    def test_shuffled_ids_follow_their_films(self):
        before = {194: 101, 603: 102, 680: 103, 949: 104, 278: 105}
        after = {194: 103, 603: 101, 680: 105, 949: 102, 278: 104}
        self.list_films(before)
        self.night()
        paths = {t: self.strm(t) for t in FILMS}
        self.list_films(after)
        self.night()
        self.night()
        for t, sid in after.items():
            self.assertEqual(paths[t], self.strm(t), "the film moved: its Jellyfin item would be lost")
            self.assertEqual(f"{sid}.mp4", self.plays(t), f"{FILMS[t][0]} still plays another film")

    def test_a_whole_panel_shuffled(self):
        # As in the report: 60 films, their ids shuffled among themselves.
        import random
        films = {7000 + i: (f"Panel Film {i}", "2015") for i in range(60)}
        for tid, (title, year) in films.items():
            TMDB.films[tid] = (title, year)
            TMDB.search[title] = tid
        FILMS.update(films)
        self.addCleanup(lambda: [FILMS.pop(t) for t in films])
        ids = list(range(201, 261))
        self.list_films(dict(zip(films, ids)))
        self.night()
        shuffled = ids[:]
        random.Random(1069).shuffle(shuffled)
        after = dict(zip(films, shuffled))
        self.list_films(after)
        self.night()
        self.night()
        wrong = [t for t, sid in after.items() if self.plays(t) != f"{sid}.mp4"]
        self.assertEqual([], wrong, f"{len(wrong)} films still play another film")

    def test_two_films_trade_ids(self):
        self.list_films({194: 101, 603: 102})
        self.night()
        self.list_films({194: 102, 603: 101})
        self.night()
        self.night()
        self.assertEqual("102.mp4", self.plays(194))
        self.assertEqual("101.mp4", self.plays(603))

    def test_without_the_providers_tmdb_ids(self):
        self.list_films({194: 101, 603: 102, 680: 103}, hints=False)
        self.night()
        self.list_films({194: 103, 603: 101, 680: 102}, hints=False)
        self.night()
        self.night()
        self.assertEqual(["103.mp4", "101.mp4", "102.mp4"], [self.plays(t) for t in (194, 603, 680)])

    def test_one_night_moves_nothing(self):
        self.list_films({194: 101, 603: 102})
        self.night()
        self.list_films({194: 102, 603: 101})
        self.night()
        self.assertEqual("101.mp4", self.plays(194))
        self.assertEqual("102.mp4", self.plays(603))

    def test_a_one_night_glitch_moves_nothing(self):
        self.list_films({194: 101, 603: 102})
        self.night()
        self.list_films({194: 102, 603: 101})
        self.night()
        self.list_films({194: 101, 603: 102})
        self.night()
        self.list_films({194: 102, 603: 101})
        self.night()
        self.assertEqual("101.mp4", self.plays(194), "two nights that weren't in a row moved a file")
        self.list_films({194: 101, 603: 102})
        self.night()
        self.night()
        self.assertEqual("101.mp4", self.plays(194))
        self.assertEqual("102.mp4", self.plays(603))

    def test_an_incomplete_fetch_moves_nothing(self):
        self.list_films({194: 101, 603: 102})
        self.client.movies["b"] = [stream("Heat (1995)", 900, 949)]
        self.night()
        self.list_films({194: 102, 603: 101})
        self.client.movies["b"] = [stream("Heat (1995)", 900, 949)]
        self.client.raise_for = {"b"}
        for _ in range(3):
            self.night()
        self.assertEqual("101.mp4", self.plays(194))
        self.client.raise_for = set()
        self.night()
        self.night()
        self.assertEqual("102.mp4", self.plays(194), "complete nights after it should move it")

    def test_a_failed_write_in_a_trade_moves_neither(self):
        self.list_films({194: 101, 603: 102})
        self.night()
        self.list_films({194: 102, 603: 101})
        self.night()
        real = sync._write_strm
        matrix = str(self.strm(603))

        def write(path, url):
            if str(path) == matrix:
                raise OSError("disk full")
            return real(path, url)
        sync._write_strm = write
        self.addCleanup(setattr, sync, "_write_strm", real)
        self.night()
        self.assertEqual("101.mp4", self.plays(194), "two films now play one stream")
        self.assertEqual("102.mp4", self.plays(603))
        sync._write_strm = real
        self.night()
        self.assertEqual("102.mp4", self.plays(194))
        self.assertEqual("101.mp4", self.plays(603))

    def test_a_namesake_listing_does_not_move_it(self):
        # Amelie is listed on 101 and on 102, and Matrix still on 102: Matrix
        # was not listed under another id, and 102 is listed as Matrix too.
        self.list_films({194: 101, 603: 102})
        self.night()
        self.catalogue(stream("Amelie (2001)", 101, 194), stream("Amelie (2001)", 102, 194),
                       stream("The Matrix (1999)", 102, 603))
        self.night()
        self.night()
        self.assertEqual("101.mp4", self.plays(194))
        self.assertEqual("102.mp4", self.plays(603))

    def test_a_sync_now_right_after_moves_nothing(self):
        # Two syncs within hours are one provider answer, not two nights.
        self.list_films({194: 101, 603: 102})
        self.night()
        self.list_films({194: 102, 603: 101})
        for _ in range(3):
            self.sync_now()
        self.assertEqual("101.mp4", self.plays(194))

    def sync_now(self):
        run = sync.sync_provider(self.p, "full", self.db)
        self.assertEqual("completed", run.status)
        self.db.expire_all()

    def test_an_opted_out_film_is_left_alone(self):
        self.list_films({194: 101, 603: 102})
        self.night()
        row = self.row(194)
        row.strm_disabled = True
        self.db.commit()
        self.list_films({194: 102, 603: 101})
        self.night()
        self.night()
        self.assertEqual("101.mp4", self.plays(194))

    def test_a_film_listed_twice_follows_too(self):
        # Amelie has two streams of its own (HD and 4K); Matrix needs the one it leaves.
        def both(*ids):
            self.catalogue(*[stream(f"{FILMS[t][0]} ({FILMS[t][1]})", sid, t) for t, sid in zip((194, 194, 603), ids)])
        both(101, 102, 103)
        self.night()
        both(103, 102, 101) if self.plays(194) == "102.mp4" else both(102, 103, 101)
        for _ in range(3):
            self.night()
        self.assertIn(self.plays(194), ("102.mp4", "103.mp4"))
        self.assertEqual("101.mp4", self.plays(603))


if __name__ == "__main__":
    unittest.main()
