"""A playlist whose right content is nothing is emptied; one Jellyfin didn't answer for is not.

query_items() returns [] for "nothing matches" and for a request that got no
answer. The refresh skipped both, on every run, so the last title of a list
("Downloaded Movies" after the last download was deleted) stayed for good.

Run from tentacle/:  python -m unittest discover -s tests -p 'test_playlist_becomes_empty.py'
"""
import random
import unittest
from pathlib import Path
from unittest import mock

import requests

import services.smartlists as sl
from services.jellyfin import JellyfinService

TIMEOUT = None       # what _get returns for a timeout or a reset connection


class Jellyfin(JellyfinService):
    """The real client over a small fake library. `answers`: what the next
    /Items requests do, True = answer, False = no answer, an exception = raise."""

    def __init__(self, library, playlist, answers=()):
        self.user_id = None
        self.library, self.playlist, self.answers = library, list(playlist), list(answers)
        self.asked = []

    def _get(self, path, params=None):
        if path != "/Items":
            raise AssertionError(path)
        self.asked.append(dict(params))
        answer = self.answers.pop(0) if self.answers else True
        if isinstance(answer, Exception):
            raise answer
        if not answer:
            return TIMEOUT
        kinds, tags = params["IncludeItemTypes"].split(","), set(filter(None, params.get("Tags", "").split("|")))
        genres = set(filter(None, params.get("Genres", "").split("|")))
        hits = [i for i in self.library if i["Type"] in kinds and (not tags or tags & set(i.get("Tags", [])))
                and (not genres or genres & set(i.get("Genres", [])))]
        start = params.get("StartIndex", 0)
        return {"Items": hits[start:start + params["Limit"]], "TotalRecordCount": len(hits)}

    def item_exists(self, item_id):
        return True

    def get_playlist_items(self, playlist_id, limit=50000):
        return list(self.playlist)

    def add_to_playlist(self, playlist_id, ids):
        self.playlist += [{"Id": i, "PlaylistItemId": f"e-{i}"} for i in ids]
        return True

    def remove_from_playlist(self, playlist_id, entry_ids):
        self.playlist = [e for e in self.playlist if e["PlaylistItemId"] not in entry_ids]
        return True


def film(n, *tags, **more):
    return {"Id": f"m{n}", "Type": "Movie", "Tags": list(tags), "ProviderIds": {"Tmdb": str(n)}, **more}


def entry(i, **more):
    return {"Id": i, "PlaylistItemId": f"e-{i}", **more}


TAGGED = {"Name": "Downloaded Movies", "JellyfinPlaylistId": "pl", "MediaTypes": ["Movie"],
          "ExpressionSets": [{"Expressions": [{"MemberName": "Tags", "Operator": "Contains", "TargetValue": "Mine"}]}]}


class BecomesEmpty(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch.object(sl.logger, "disabled", True)
        quiet.start()
        self.addCleanup(quiet.stop)

    def refresh(self, jf, config=TAGGED):
        stats = {"updated": 0, "processed": 0, "changed": 0, "errors": 0, "created": 0, "item_counts": {}}
        sl._process_single_playlist(jf, Path("/nonexistent"), dict(config), "u1", stats)
        return [e["Id"] for e in jf.playlist], stats

    def test_the_last_title_leaves_when_nothing_matches(self):
        jf = Jellyfin([film(1), film(2)], [entry("m1")])
        left, stats = self.refresh(jf)
        self.assertEqual([], left)
        self.assertEqual((1, 0), (stats["changed"], stats["item_counts"]["Downloaded Movies"]))
        self.assertTrue(all(q.get("UserId") == "u1" for q in jf.asked), "asked as the playlist's owner")

    def test_a_list_of_shows_too(self):
        jf = Jellyfin([{"Id": "s1", "Type": "Series"}], [entry("e1", Type="Episode", SeriesId="s1"),
                                                         entry("e2", Type="Episode", SeriesId="s1")])
        self.assertEqual([], self.refresh(jf, {**TAGGED, "MediaTypes": ["Series"]})[0])

    def test_a_rule_whose_genres_leave_nothing(self):
        """Jellyfin found titles with one of the two genres; no title has both."""
        config = {**TAGGED, "ExpressionSets": [{"Expressions": [
            {"MemberName": "Genres", "Operator": "Contains", "TargetValue": g} for g in ("Drama", "War")]}]}
        jf = Jellyfin([film(1, Genres=["Drama"]), film(2, Genres=["War"])], [entry("m1")])
        self.assertEqual([], self.refresh(jf, config)[0])

    def test_kept_when_jellyfin_does_not_answer(self):
        for answers in ([False], [False, False], [True, False], [True, True, False],
                        [True, requests.HTTPError("503")]):
            with self.subTest(answers=answers):
                jf = Jellyfin([film(1), film(2)], [entry("m1")], answers)
                if answers == [False]:
                    jf.library.append(film(3, "Mine"))      # the query failed; the second look finds a title
                self.assertEqual(["m1"], self.refresh(jf)[0])

    def test_kept_when_jellyfin_lists_no_films_at_all(self):
        """A library that is being rebuilt answers, with nothing in it."""
        self.assertEqual(["m1"], self.refresh(Jellyfin([], [entry("m1")]))[0])

    def test_a_list_that_has_titles_asks_nothing_more(self):
        jf = Jellyfin([film(1, "Mine"), film(2)], [entry("m1")])
        self.assertEqual(["m1"], self.refresh(jf)[0])
        self.assertEqual(1, len(jf.asked))

    def test_an_empty_list_asks_nothing_more(self):
        jf = Jellyfin([film(1)], [])
        self.assertEqual([], self.refresh(jf)[0])
        self.assertEqual(1, len(jf.asked))

    def test_random_failures(self):
        """Whatever fails: a list is emptied only when nothing matches, and once
        Jellyfin answers it holds exactly what matches."""
        for seed in range(1000):
            rnd = random.Random(seed)
            library = [film(n, *(["Mine"] if rnd.random() < .15 else [])) for n in range(rnd.randint(0, 6))]
            wanted = {i["Id"] for i in library if i["Tags"]}
            jf = Jellyfin(library, [entry(f"m{n}") for n in range(rnd.randint(1, 4))],
                          [rnd.random() < .5 for _ in range(rnd.randint(0, 6))])
            for _ in range(4):
                if not self.refresh(jf)[0]:
                    self.assertFalse(wanted, f"seed {seed}: emptied, but {wanted} match")
            jf.answers = []
            left = set(self.refresh(jf)[0])
            if library:
                self.assertEqual(wanted, left, f"seed {seed}")


if __name__ == "__main__":
    unittest.main()
