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


class ListedButNotRead(unittest.TestCase):
    """A scan lists a new title at once and reads it, its TMDB id first of all,
    when its turn comes: minutes later on a large library."""

    BARE = dict(SHOW, Name="My Show (2026)", ProviderIds={})

    def wait(self, *items, title="My Show", **wanted):
        jf, self.read = Jellyfin(list(items)), []

        def refresh(item_id):
            self.read.append(item_id)
            jf.items = [dict(i, Name=title, ProviderIds={"Tmdb": "42"}) if i["Id"] == item_id else i for i in jf.items]
            return True
        jf.refresh_item_metadata = refresh
        wanted = wanted or {"prefer_name": "My Show (2026)"}
        with mock.patch.object(J.time, "sleep", lambda s: None):
            return [(J.wait_for_title(jf, 15, 42, "Movie" if "file_name" in wanted else "Series",
                                      title=title, **wanted) or {}).get("Id") for _ in range(2)]

    def test_jellyfin_is_asked_to_read_it_and_the_next_look_finds_it(self):
        self.assertEqual(["s1", "s1"], self.wait(VOD, self.BARE))
        self.assertEqual(["s1"], self.read)

    def test_a_stream_in_a_folder_of_the_same_name_does_not_hide_it(self):
        stream = dict(SHOW, Id="s2", Path="/media/vod/My Show (2026)", ProviderIds={"Tmdb": "43"})
        self.assertEqual(["s1", "s1"], self.wait(stream, self.BARE))
        self.assertEqual(["s1"], self.read)

    def test_a_film_by_its_file(self):
        bare = dict(FILM, ProviderIds={})
        other = dict(bare, Id="m2", Path="/media/movies/My Film/old.mkv")
        self.assertEqual(["m1", "m1"], self.wait(other, bare, title="My Film", file_name="new.mkv"))
        self.assertEqual(["m1"], self.read)

    def test_it_goes_by_the_folders_name_until_it_is_read(self):
        bare = dict(SHOW, Name="My Show - The Series", Path="/media/tv/My Show - The Series (2026)", ProviderIds={})
        self.assertEqual(["s1", "s1"], self.wait(bare, title="My Show: The Series",
                                                 prefer_name="My Show - The Series (2026)"))
        self.assertEqual(["s1"], self.read)

    def test_nothing_else_is_read(self):
        """Not there; the stream's folder beside it; there with an id already."""
        for items in ([], [dict(VOD, ProviderIds={})], [dict(SHOW, ProviderIds={"Tmdb": "43"})]):
            self.assertEqual([None, None], self.wait(*items))
            self.assertEqual([], self.read)

    def test_asked_when_it_is_listed_not_when_the_wait_ends(self):
        """Listed 12 s into a wait of 60 s: read at once, found 3 s later."""
        jf, slept, read = Jellyfin([]), [], []

        def sleep(s):
            slept.append(s)
            if sum(slept) == 12:
                jf.items = [self.BARE]

        def refresh(item_id):
            read.append(sum(slept))
            jf.items = [SHOW]
            return True
        jf.refresh_item_metadata = refresh
        with mock.patch.object(J.time, "sleep", sleep):
            found = J.wait_for_title(jf, 60, 42, "Series", title="My Show", prefer_name="My Show (2026)")
        self.assertEqual("s1", (found or {}).get("Id"))
        self.assertEqual([12], read)
        self.assertEqual(15, sum(slept))

    def test_asked_once_per_wait(self):
        jf, read = Jellyfin([self.BARE]), []
        jf.refresh_item_metadata = lambda item_id: read.append(item_id) or True
        with mock.patch.object(J.time, "sleep", lambda s: None):
            self.assertIsNone(J.wait_for_title(jf, 60, 42, "Series", title="My Show", prefer_name="My Show (2026)"))
        self.assertEqual(["s1"], read)

    def test_no_answer_does_not_end_the_wait(self):
        jf = Jellyfin([])
        jf.read_new_item = mock.Mock(side_effect=J.requests.HTTPError("401"))
        with mock.patch.object(J.time, "sleep", lambda s: None):
            self.assertIsNone(J.wait_for_title(jf, 15, 42, "Series", title="My Show", prefer_name="x"))
        jf.read_new_item.assert_called_once()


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
