"""After a download, a webhook asks Jellyfin for that title, not for the whole library.

It listed every show or film to find one. On a library of 21,000 films and
5,600 shows that took seconds, and more than the 15 s it waits while Jellyfin
scans; "no answer" read as "not in Jellyfin yet" and cost another 15 s, also
for a show that had been there for months. New titles were looked for only at
the end of waits of 15, 30, 45 and 60 s.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import unittest
from unittest import mock

from services import jellyfin as J

SHOW = {"Id": "s1", "Name": "My Show", "ProviderIds": {"Tmdb": "42"}, "Path": "/media/tv/My Show (2026)", "Tags": []}
VOD = dict(SHOW, Id="s2", Path="/media/vod/My Show")
FILM = {"Id": "m1", "Name": "My Film", "ProviderIds": {"Tmdb": "7"}, "Path": "/media/movies/My Film/new.mkv"}


class Jellyfin(J.JellyfinService):
    """Answers /Items like Jellyfin 10.11 does; `asked` says how it was asked."""

    def __init__(self, items, episodes=1, listing=None):
        super().__init__("http://jf", "k", "u")
        self.items, self.episodes, self.listing, self.asked = items, episodes, listing, []

    def _get(self, path, params=None):
        if params.get("ParentId"):
            return {"Items": [{"Id": "e"}] * min(1, self.episodes)}
        if "SearchTerm" in params:
            self.asked.append("title")
            return {"Items": [i for i in self.items if params["SearchTerm"].lower() in i["Name"].lower()]}
        self.asked.append("listing")
        items = self.items if self.listing is None else self.listing
        return {"Items": items, "TotalRecordCount": len(items)} if items is not False else None


class ByTitle(unittest.TestCase):
    def find(self, jf, **kw):
        return (jf.search_by_tmdb_id(42, "Series", title="My Show", year="2026",
                                     prefer_name="My Show (2026)", **kw) or {}).get("Id")

    def test_a_known_show_is_found_without_the_listing_even_when_that_gets_no_answer(self):
        jf = Jellyfin([VOD, SHOW], listing=False)
        self.assertEqual("s1", self.find(jf))
        self.assertEqual(["title"], jf.asked)

    def test_a_show_under_another_title_there_is_found_by_the_listing_as_before(self):
        jf = Jellyfin([dict(SHOW, Name="Min serie")])
        self.assertEqual("s1", self.find(jf))
        self.assertEqual(["title", "listing"], jf.asked)

    def test_a_new_show_counts_once_it_has_an_episode(self):
        self.assertIsNone(self.find(Jellyfin([SHOW], episodes=0), quick=True))
        self.assertEqual("s1", self.find(Jellyfin([SHOW]), quick=True))

    def test_only_the_downloads_own_folder_or_file(self):
        self.assertIsNone(self.find(Jellyfin([VOD]), quick=True))
        film = lambda name: Jellyfin([FILM]).search_by_tmdb_id(7, "Movie", title="My Film", file_name=name, quick=True)
        self.assertEqual("m1", film("new.mkv")["Id"])
        self.assertIsNone(film("old.mkv"))      # an upgrade: the replaced file's item

    def test_another_title_with_the_same_words_is_not_it(self):
        self.assertIsNone(self.find(Jellyfin([dict(SHOW, ProviderIds={"Tmdb": "43"})]), quick=True))

    def test_without_a_file_or_folder_name_nothing_changes(self):
        jf = Jellyfin([SHOW])
        self.assertEqual("s1", jf.search_by_tmdb_id(42, "Series", title="My Show")["Id"])
        self.assertEqual(["listing"], jf.asked)

    def test_the_wait_ends_when_jellyfin_has_it(self):
        jf, slept = Jellyfin([]), []

        def sleep(s):
            slept.append(s)
            if len(slept) == 4:
                jf.items = [SHOW]
        with mock.patch.object(J.time, "sleep", sleep):
            found = J.wait_for_title(jf, 30, 42, "Series", title="My Show", prefer_name="My Show (2026)")
            self.assertEqual("s1", found["Id"])
            self.assertEqual(4 * J.TITLE_POLL_SECONDS, sum(slept))
            self.assertIsNone(J.wait_for_title(Jellyfin([]), 30, 42, "Series", title="My Show", prefer_name="x"))
        self.assertEqual(4 * J.TITLE_POLL_SECONDS + 30, sum(slept))
        self.assertNotIn("listing", jf.asked)


class StillLooking(unittest.TestCase):
    """services.late_imports looks on while Jellyfin scans: the hour in which the listing gets no answer."""

    def look(self, jf):
        from services import late_imports as L
        row = mock.Mock(tmdb_id=42, title="My Show", sonarr_path="/data/tv/My Show (2026)", tags=["t"],
                        source="sonarr", jellyfin_item_id=None)
        db = mock.Mock()
        db.query.return_value.filter.return_value.first.return_value = row
        jf.set_item_owned_tags = lambda *a, **k: "written"
        jf.get_item_by_id = lambda i: {"Id": i}
        with mock.patch("services.smartlists.add_item_to_matching_playlists", lambda *a, **k: {"added_to": 1}), \
                mock.patch("services.tagger.tentacle_owned_tags", lambda db: set()):
            return L._finish(db, jf, lambda: jf._fetch_all_items("Series"), "series", 42), row.jellyfin_item_id

    def test_found_while_the_listing_gets_no_answer(self):
        jf = Jellyfin([VOD, SHOW], listing=False)
        self.assertEqual((True, "s1"), self.look(jf))
        self.assertEqual(["title"], jf.asked)

    def test_not_there_yet(self):
        jf = Jellyfin([], listing=False)
        self.assertEqual((False, None), self.look(jf))

    def test_under_another_title_there_by_the_listing(self):
        self.assertEqual((True, "s1"), self.look(Jellyfin([dict(SHOW, Name="Min serie")])))


if __name__ == "__main__":
    unittest.main()
