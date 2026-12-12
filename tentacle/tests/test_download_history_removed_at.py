"""Download history: "removed on" (services/download_history._removed_at).

Run from the tentacle/ directory:  python -m unittest discover -s tests -p test_download_history_removed_at.py

The date a removed download went is read from the deletion log by title
only, so a series and a film of one name ("Fargo") give each other their
removal date.

- A removed film's date comes from a film's deletion, not a series' of the
  same name.
"""
import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tmp_dirs import temp_dir


class RemovedAtIsTheTitlesOwn(unittest.TestCase):
    def setUp(self):
        import models.database as mdb
        engine = create_engine(f"sqlite:///{temp_dir(self)}/t.db", connect_args={"check_same_thread": False})
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)

    def test_a_films_removal_date_is_not_a_series_of_the_same_name(self):
        from models.database import DeletionLog, DownloadHistory
        from services.download_history import _removed_at
        sent = datetime.utcnow() - timedelta(days=30)
        film = DownloadHistory(user_id=1, tmdb_id=275, media_type="movie", title="Fargo", created_at=sent, asked_at=sent)
        self.db.add(film)
        self.db.add(DeletionLog(kind="download-delete", name="Fargo", media_type="series", reason="manual",
                                created_at=sent + timedelta(days=2)))
        self.db.commit()
        self.assertIsNone(_removed_at(self.db, film),
                          "the film was given the date the series of the same name was removed")


if __name__ == "__main__":
    unittest.main()
