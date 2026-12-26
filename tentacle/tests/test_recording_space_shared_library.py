"""Jellyfin can record films or shows straight into someone's own library
(its Movie / Series recording path = the library's folder). The films there
aren't recordings: the space limit must never count or delete them."""
import unittest

from services import recording_space as RS
from test_recording_space import LIB, NOW, Base, _id  # noqa: F401  (NOW: _db's clock)
from test_recording_space import ROOT

MOVIES = "/media/movies"


class SharedLibrary(Base):
    made = [ROOT]
    films_type = "movies"

    def setUp(self):
        super().setUp()
        plain = self.jf.get

        def get(path, **p):
            if path == "/System/Configuration/livetv":
                return {"RecordingPath": "", "MovieRecordingPath": MOVIES, "MediaLocationsCreated": self.made}
            if path == "/Library/VirtualFolders":
                return [{"Name": "Recordings", "ItemId": LIB, "Locations": [ROOT], "LibraryOptions": {}},
                        {"Name": "Movies", "ItemId": _id(999), "Locations": [MOVIES + "/"], "LibraryOptions": {},
                         "CollectionType": self.films_type}]
            return plain(path, **p)
        self.jf.get = get
        self.film = self.jf.add(1, "Old Film", self.days_ago(400), gb=20, path=f"{MOVIES}/Old Film (1979)/Old Film.mkv")
        self.stream = self.jf.add(2, "Stream", self.days_ago(300), gb=1, path=f"{MOVIES}/Stream (1980)/Stream.strm")
        self.recorded = self.jf.add(3, "Recorded Film", self.days_ago(5), gb=8, path=f"{MOVIES}/Recorded Film (1990)/Recorded Film (1990).ts")
        self.game = self.jf.add(4, "Game", self.days_ago(2), gb=8)

    def test_the_librarys_own_films_are_never_deleted_or_counted(self):
        self.limit(gb=10)
        out = self.run_pass()
        self.assertNotIn(self.film, self.jf.deleted)
        self.assertNotIn(self.stream, self.jf.deleted)
        self.assertEqual([self.recorded], self.jf.deleted)
        self.assertEqual(1, out["recordings"])

    def test_nor_by_age(self):
        self.limit(days=3)
        self.run_pass()
        self.assertEqual([self.recorded], self.jf.deleted)


class JellyfinsOwnFolder(SharedLibrary):
    """The control: a library Jellyfin made for recorded films. Everything in
    it is a recording, also one a post-processor turned into .mkv."""
    made = [ROOT, MOVIES]

    def test_the_librarys_own_films_are_never_deleted_or_counted(self):
        self.limit(gb=10)
        self.run_pass()
        self.assertEqual([self.film, self.stream, self.recorded], self.jf.deleted)

    def test_nor_by_age(self):
        self.limit(days=3)
        self.run_pass()
        self.assertEqual([self.film, self.stream, self.recorded], self.jf.deleted)


if __name__ == "__main__":
    unittest.main()
