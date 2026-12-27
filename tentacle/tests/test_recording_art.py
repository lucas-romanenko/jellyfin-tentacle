"""Pictures for Live TV recordings (#815): what a recording is, the
pictures in order (each source failing in turn), and that Tentacle only
ever adds, replaces or removes a picture it set itself.

The fake Jellyfin does what 10.11 does with pictures: an upload gives the
item a new image tag; a delete takes it away; /Items lists the recordings
library with ImageTags.

Run from the tentacle/ directory:  python tests/hermetic.py test_recording_art
"""
import io
import random
import shutil
import subprocess
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

from tmp_dirs import temp_dir
from services.exceptions import TMDBConnectionError
from services.recording_art import cards as C
from services.recording_art import frames as F
from services.recording_art import job as J
from services.recording_art import what as W

NOW = datetime(2026, 10, 24, 12, 0)
LIB = "lib1"


def _db():
    import models.database as mdb
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    mdb.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _jpeg(color=(30, 120, 200), size=(1280, 720), noise=True) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", size, color)
    if noise:
        d = ImageDraw.Draw(img)
        rnd = random.Random(1)
        for _ in range(300):
            x, y = rnd.randrange(size[0]), rnd.randrange(size[1])
            d.rectangle([x, y, x + 20, y + 20], fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    out = io.BytesIO()
    img.save(out, "JPEG")
    return out.getvalue()


# ── What a recording is ─────────────────────────────────────────────────────

class Titles(unittest.TestCase):
    def test_live_and_new_prefixes(self):
        self.assertEqual(("NHL Hockey", None), W.clean_title("Live: NHL Hockey"))
        self.assertEqual(("The Rookie", None), W.clean_title("New: The Rookie"))

    def test_jellyfins_file_name(self):
        # without an .nfo Jellyfin names the item after the file: ":" was written as two spaces
        self.assertEqual(("NHL Hockey", None), W.clean_title("Live  NHL Hockey 2026_10_23_20_00_00"))

    def test_split_recordings(self):
        self.assertEqual("Jeopardy!", W.clean_title("Jeopardy! 2026_10_23_19_30_00_1")[0])
        self.assertEqual("The Late Show", W.clean_title("The Late Show - Part 2")[0])
        self.assertEqual("The Late Show", W.clean_title("The Late Show (2)")[0])
        self.assertEqual("CBC News", W.clean_title("CBC News - 1")[0])

    def test_date_suffixes(self):
        self.assertEqual("Hockey Night in Canada", W.clean_title("Hockey Night in Canada - Sat, Oct 24")[0])
        self.assertEqual("Le Téléjournal", W.clean_title("Le Téléjournal 2026-10-23")[0])
        self.assertEqual("Match of the Day", W.clean_title("Match of the Day 24.10.2026")[0])
        self.assertEqual("La soirée du hockey", W.clean_title("La soirée du hockey - sam. 24 oct.")[0])

    def test_year_is_kept_apart(self):
        self.assertEqual(("Heat", 1995), W.clean_title("Heat (1995)"))
        # a number that's part of the title stays
        self.assertEqual(("Ocean's 11", None), W.clean_title("Ocean's 11"))
        self.assertEqual(("Apollo 13", None), W.clean_title("New: Apollo 13"))


class Games(unittest.TestCase):
    def game(self, title, desc="", sub="", channel="", category="", booking=None):
        s = W.identify(title, sub, desc, channel, category, booking=booking)
        self.assertEqual("game", s.kind, f"{title!r}: {s.kind} ({s.why})")
        return s

    def names(self, s):
        return [t["name"] for t in s.teams]

    def test_league_colon_home_dash_away(self):
        s = self.game("NHL: Toronto Maple Leafs - Montreal Canadiens")
        self.assertEqual("nhl", s.league["id"])
        self.assertEqual(["Toronto Maple Leafs", "Montreal Canadiens"], self.names(s))
        self.assertFalse(s.at)

    def test_league_dot_home_dash_away(self):
        s = self.game("Premier League. Arsenal - Chelsea")
        self.assertEqual("epl", s.league["id"])
        self.assertEqual(["Arsenal", "Chelsea"], self.names(s))

    def test_accents_and_french_names(self):
        s = self.game("Ligue 1. Paris Saint-Germain - Olympique de Marseille")
        self.assertEqual("ligue1", s.league["id"])
        s = self.game("Live: Fútbol: Atlético de Madrid vs. Sevilla")
        self.assertEqual("laliga", s.league["id"])
        self.assertEqual("Atlético de Madrid", s.teams[0]["name"])
        s = self.game("Hockey LNH : Canadiens de Montréal c. Maple Leafs de Toronto")
        self.assertEqual(["Montreal Canadiens", "Toronto Maple Leafs"], self.names(s))

    def test_at_puts_the_second_at_home(self):
        s = self.game("Canadiens at Blackhawks")
        self.assertEqual(["Montreal Canadiens", "Chicago Blackhawks"], self.names(s))
        self.assertTrue(s.at)
        # an event channel's slot, with its start time after the game
        s = self.game("Penguins@Maple Leafs @7")
        self.assertEqual(["Pittsburgh Penguins", "Toronto Maple Leafs"], self.names(s))
        self.assertTrue(s.at)

    def test_codes_in_the_description(self):
        s = self.game("Live: NHL Hockey", "TOR @ MTL. The Leafs visit the Habs.")
        self.assertEqual(["Toronto Maple Leafs", "Montreal Canadiens"], self.names(s))
        self.assertTrue(s.at)

    def test_arena_says_who_is_at_home(self):
        s = self.game("Molson Habs Hockey: Canadiens vs. Blackhawks", "From the United Center in Chicago.")
        self.assertEqual(["Montreal Canadiens", "Chicago Blackhawks"], self.names(s))
        self.assertTrue(s.at)

    def test_one_team_from_the_arena(self):
        s = self.game("Live: NHL Hockey", "From the United Center in Chicago.")
        self.assertEqual(["Chicago Blackhawks"], self.names(s))

    def test_matchup_in_the_description(self):
        s = self.game("Live: MLB Baseball", "Blue Jays at Yankees.")
        self.assertEqual(["Toronto Blue Jays", "New York Yankees"], self.names(s))

    def test_from_the_booking(self):
        # Lucas's real recording: the rule knew the Habs, the listing the arena
        s = self.game("Live: NHL Hockey", "From the United Center in Chicago.",
                      booking={"kind": "team", "league": "nhl", "team": "mtl",
                               "why": "same time as “Molson Habs Hockey: Canadiens vs. Blackhawks”, "
                                      "from the Blackhawks' arena"})
        self.assertEqual(["Montreal Canadiens", "Chicago Blackhawks"], self.names(s))
        self.assertTrue(s.at)
        self.assertIn("booked", s.why)

    def test_booking_without_an_opponent(self):
        s = self.game("Live: NHL Hockey", "", booking={"kind": "team", "league": "nhl", "team": "tor", "why": ""})
        self.assertEqual(["Toronto Maple Leafs"], self.names(s))

    # ── the other team from the one team's schedule ─────────────────────────
    def sched(self, team, *games, league="nhl"):
        """schedule_of for one team's games: (start, opponent, home)."""
        from services.recording_rules import schedule as S
        s = S.Schedule(league, team, [S.Game(st, o, o or "?", h) for st, o, h in games], True)
        return lambda lg, t: s if (lg, t) == (league, team) else None

    def test_the_rules_team_and_its_schedule(self):
        start = datetime(2026, 12, 16, 0, 0)
        booking = {"kind": "team", "league": "nhl", "team": "tor", "why": ""}
        # the Leafs at home to the Wild that night
        s = W.identify("Live: NHL Hockey", "", "", booking=booking, start=start,
                       schedule_of=self.sched("tor", (start + timedelta(minutes=10), "min", True)))
        self.assertEqual(["Minnesota Wild", "Toronto Maple Leafs"], self.names(s))
        self.assertTrue(s.at)
        self.assertIn("schedule", s.why)
        # away at the Wild
        s = W.identify("Live: NHL Hockey", "", "", booking=booking, start=start,
                       schedule_of=self.sched("tor", (start, "min", False)))
        self.assertEqual(["Toronto Maple Leafs", "Minnesota Wild"], self.names(s))
        self.assertTrue(s.at)
        # home or away not known: "vs"
        s = W.identify("Live: NHL Hockey", "", "", booking=booking, start=start,
                       schedule_of=self.sched("tor", (start, "min", None)))
        self.assertEqual(["Toronto Maple Leafs", "Minnesota Wild"], self.names(s))
        self.assertFalse(s.at)

    def test_the_arena_team_and_its_schedule(self):
        start = datetime(2026, 12, 11, 0, 30)
        s = W.identify("Live: NHL Hockey", "", "From the Wells Fargo Center in Philadelphia.", start=start,
                       schedule_of=self.sched("phi", (start, "njd", True)))
        self.assertEqual(["New Jersey Devils", "Philadelphia Flyers"], self.names(s))
        self.assertTrue(s.at)
        # the schedule says the Flyers are away that night: neither is sure, one team
        s = W.identify("Live: NHL Hockey", "", "From the Wells Fargo Center in Philadelphia.", start=start,
                       schedule_of=self.sched("phi", (start, "njd", False)))
        self.assertEqual(["Philadelphia Flyers"], self.names(s))

    def test_no_game_near_keeps_one_team(self):
        start = datetime(2026, 12, 16, 0, 0)
        booking = {"kind": "team", "league": "nhl", "team": "tor", "why": ""}
        for games in ([(start + timedelta(hours=5), "min", True)],                  # not that night
                      [(start, "min", True), (start + timedelta(hours=3), "chi", True)],   # two near
                      [(start, None, True)],                                         # an opponent not in the list
                      []):
            s = W.identify("Live: NHL Hockey", "", "", booking=booking, start=start,
                           schedule_of=self.sched("tor", *games))
            self.assertEqual(["Toronto Maple Leafs"], self.names(s), games)
        # no schedule, no start, a lookup that fails
        self.assertEqual(1, len(W.identify("Live: NHL Hockey", booking=booking, start=start,
                                           schedule_of=lambda lg, t: None).teams))
        self.assertEqual(1, len(W.identify("Live: NHL Hockey", booking=booking,
                                           schedule_of=self.sched("tor", (start, "min", True))).teams))

        def broken(lg, t):
            raise OSError("down")
        self.assertEqual(1, len(W.identify("Live: NHL Hockey", booking=booking, start=start,
                                           schedule_of=broken).teams))

    def test_the_listings_opponent_wins_over_the_schedule(self):
        start = datetime(2026, 12, 16, 0, 0)
        booking = {"kind": "team", "league": "nhl", "team": "tor", "why": ""}
        s = W.identify("Live: NHL Hockey: Maple Leafs vs. Canadiens", "", "", booking=booking, start=start,
                       schedule_of=self.sched("tor", (start, "min", True)))
        self.assertEqual(["Toronto Maple Leafs", "Montreal Canadiens"], self.names(s))
        s = W.identify("Canadiens at Blackhawks", start=start,
                       schedule_of=self.sched("mtl", (start, "tor", True)))
        self.assertEqual(["Montreal Canadiens", "Chicago Blackhawks"], self.names(s))

    def test_not_games(self):
        for title, desc in [("AHL Hockey: Toronto Marlies at Belleville Senators", ""),
                            ("Kings of Leon Live", ""), ("Canada vs. Sweden", "Rugby sevens."),
                            ("The Price Is Right", ""), ("Maple Leaf Pro Wrestling", "")]:
            s = W.identify(title, "", desc)
            self.assertNotEqual("game", s.kind, f"{title}: {s.describe()}")

    def test_league_events(self):
        s = W.identify("Formula 1: Mexico City Grand Prix")
        self.assertEqual(("event", "f1", "Mexico City Grand Prix"), (s.kind, s.league["id"], s.title))
        s = W.identify("Live: NHL Hockey")
        self.assertEqual(("event", "nhl"), (s.kind, s.league["id"]))
        s = W.identify("Live: F1 Grand Prix", booking={"kind": "series", "league": "f1"})
        self.assertEqual("event", s.kind)

    def test_shows_and_films(self):
        s = W.identify("New: Heat (1995)", category="Movie")
        self.assertEqual(("show", "Heat", 1995, True), (s.kind, s.title, s.year, s.film))
        s = W.identify("Jeopardy!")
        self.assertEqual(("show", "Jeopardy!", False), (s.kind, s.title, s.film))


# ── The pictures ────────────────────────────────────────────────────────────

def _size(data):
    from PIL import Image
    return Image.open(io.BytesIO(data)).size


class Cards(unittest.TestCase):
    def size(self, data):
        from PIL import Image
        return Image.open(io.BytesIO(data)).size

    def test_every_card_is_1280x720(self):
        s = W.identify("Canadiens at Blackhawks")
        self.assertEqual((1280, 720), self.size(C.matchup_card(s.league, s.teams, s.at, NOW, "TSN 2")))
        self.assertEqual((1280, 720), self.size(C.matchup_card(s.league, s.teams[:1], False, NOW, None)))
        self.assertEqual((1280, 720), self.size(C.league_card(s.league, "NHL Hockey", None, None)))
        self.assertEqual((1280, 720), self.size(C.title_card("A very long title " * 12, NOW, "CBS " * 30)))
        self.assertEqual((1280, 720), self.size(C.title_card("Ω Ζ Αθήνα – Ελλάδα", None, "ERT")))

    def test_every_poster_is_800x1200(self):
        s = W.identify("Canadiens at Blackhawks")
        self.assertEqual((800, 1200), self.size(C.matchup_poster(s.league, s.teams, s.at, NOW, "TSN 2")))
        self.assertEqual((800, 1200), self.size(C.matchup_poster(s.league, s.teams[:1], False, NOW, None)))
        self.assertEqual((800, 1200), self.size(C.league_poster(s.league, "NHL Hockey", None, None)))
        self.assertEqual((800, 1200), self.size(C.title_poster("A very long title " * 12, NOW, "CBS " * 30)))
        self.assertEqual((800, 1200), self.size(C.poster_from_wide(_jpeg(), "Jeopardy! " * 20, NOW, "CBS")))
        self.assertIsNone(C.poster_from_wide(b"not a picture", "Jeopardy!", NOW, None))

    def test_the_footer_stays_out_of_the_progress_bar(self):
        # TV clients draw a progress bar along the bottom of a card: no text there
        self.assertLessEqual(C.SAFE_Y, 0.88 * C.PH)
        self.assertLessEqual(C.WIDE_SAFE_Y, 0.92 * C.H)
        box = C.poster_footer_box()
        self.assertLess(box["rule"], box["when"][0])
        self.assertLessEqual(box["when"][1], box["channel"][0])
        self.assertLessEqual(box["channel"][1], C.SAFE_Y)
        rule, top, bottom = C.footer_box()
        self.assertLess(rule, top)
        self.assertLessEqual(bottom, C.WIDE_SAFE_Y)

    def test_the_matchup_fits_above_the_footer(self):
        foot = C.poster_footer_box()["rule"]
        one = C.matchup_poster_layout(182, foot, [59, 59], 45)
        self.assertEqual(200, one["badge"])          # one-line names: the badges keep their size
        two = C.matchup_poster_layout(182, foot, [126, 126], 45)
        self.assertLess(two["badge"], 200)            # two-line names: smaller badges, still in
        for lay, names in ((one, 59), (two, 126)):
            self.assertLessEqual(lay["bottom"], foot)
            self.assertGreaterEqual(lay["badges"][0] - lay["badge"] // 2, 182)
            self.assertLess(lay["names"][0] + names, lay["mid"])
            self.assertLess(lay["mid"], lay["badges"][1] - lay["badge"] // 2)

    def test_nothing_is_drawn_in_the_safe_area(self):
        # the cards' backgrounds are vertical gradients: a row with nothing on it is one colour
        from PIL import Image
        s = W.identify("Columbus Blue Jackets at Vegas Golden Knights")
        long = "Sportsnet One HD East " * 3
        posters = [C.matchup_poster(s.league, s.teams, s.at, NOW, long),
                   C.matchup_poster(s.league, s.teams[:1], False, NOW, long),
                   C.league_poster(s.league, "NHL Hockey " * 6, NOW, long),
                   C.title_poster("A very long title " * 12, NOW, long)]
        cards = [C.matchup_card(s.league, s.teams, s.at, NOW, long),
                 C.league_card(s.league, "NHL Hockey " * 6, NOW, long),
                 C.title_card("A very long title " * 12, NOW, long)]
        for data, safe in [(p, C.SAFE_Y) for p in posters] + [(c, C.WIDE_SAFE_Y) for c in cards]:
            img = Image.open(io.BytesIO(data)).convert("L")
            w, h = img.size
            px = img.load()
            for y in range(safe, h):
                row = [px[x, y] for x in range(0, w, 4)]
                self.assertLess(max(row) - min(row), 24, f"something drawn at y={y} of {w}x{h}")
            # and the footer itself is drawn just above it
            row = [px[x, y] for y in range(safe - 120, safe) for x in range(0, w, 4)]
            self.assertGreater(max(row) - min(row), 100)

    def test_to_2x3(self):
        self.assertEqual((800, 1200), self.size(C.to_2x3(_jpeg(size=(780, 1170)))))
        self.assertEqual((800, 1200), self.size(C.to_2x3(_jpeg(size=(600, 1000)))))
        self.assertIsNone(C.to_2x3(_jpeg(size=(1280, 720))))      # a wide picture isn't a poster
        self.assertIsNone(C.to_2x3(b"not a picture"))

    def test_to_16x9(self):
        self.assertEqual((1280, 720), self.size(C.to_16x9(_jpeg(size=(1920, 800)))))
        self.assertEqual((1280, 720), self.size(C.to_16x9(_jpeg(size=(1000, 1000)))))
        self.assertIsNone(C.to_16x9(_jpeg(size=(600, 900)), only_if_wide=True))   # a poster
        self.assertIsNotNone(C.to_16x9(_jpeg(size=(1280, 720)), only_if_wide=True))
        self.assertIsNone(C.to_16x9(b"not a picture"))


class FakeJellyfin:
    """Jellyfin's pictures: tags change with every upload."""

    def __init__(self, save_locally=False):
        self.items = {}
        self.images = {}          # (id, kind) -> (tag, bytes, owner)
        self.n = 0
        self.writes = []
        self.timers = []
        self.save_locally = save_locally
        self.reads = []
        self.data = {}
        self.recording = set()    # ids still recording (LiveTv/Recordings?IsInProgress=true)
        self.file_reads = []      # (id, start, length) through /Items/{id}/File
        self.sizes = {}
        self.gets = []
        self.listing_tags = {}    # id -> tags only the library listing shows (Jellyfin's stale cache after a replace)
        self.extra_writes = []    # Backdrop and Logo uploads/removes (#905)
        self.types = {}           # (id, kind) -> Content-Type of the upload
        self.backdrops = {}       # id -> [(tag, bytes, owner)]: an item may have several

    def add(self, iid, name, created, minutes=60, parent=LIB, folder=False, overview="", container="ts",
            size=10_000_000):
        self.items[iid] = {"Id": iid, "Name": name, "ParentId": parent, "IsFolder": folder,
                           "DateCreated": created.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"),
                           "RunTimeTicks": None if folder else minutes * 60 * 10_000_000,
                           "Overview": overview, "Container": container,
                           "MediaSources": [] if folder else [{"Size": size, "Container": container}]}
        if not folder:
            self.items[iid]["Path"] = f"/config/data/livetv/recordings/{name}/{name}.ts"

    def start(self, iid, name, started, until, overview=""):
        """A recording Jellyfin is making now, as 10.11 has it: an item of
        Type Recording (by id and in LiveTv/Recordings?IsInProgress for a
        user, not in the library's listing, no length yet), its timer runs."""
        self.add(iid, name, started, minutes=0, overview=overview, size=188 * 1000)
        self.items[iid].update(RunTimeTicks=None, Type="Recording")
        self.recording.add(iid)
        self.timers.append({"Name": name, "Status": "InProgress", "StartDate": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "EndDate": until.strftime("%Y-%m-%dT%H:%M:%SZ"), "PrePaddingSeconds": 0,
                            "PostPaddingSeconds": 0, "_id": iid})

    def finish(self, iid, minutes, at, new_id=None):
        """It finished at `at`: Jellyfin makes the file a Movie item of
        another id (`new_id`; None: the same item), created then, with its
        length; the in-progress item and its pictures go."""
        self.recording.discard(iid)
        self.timers = [t for t in self.timers if t.get("_id") != iid]
        item = dict(self.items[iid], Type="Movie", RunTimeTicks=minutes * 60 * 10_000_000,
                    MediaSources=[{"Size": 10_000_000, "Container": "ts"}],
                    DateCreated=at.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"))
        if new_id:
            del self.items[iid]
            for k in [k for k in self.images if k[0] == iid]:
                del self.images[k]
            item["Id"] = new_id
        self.items[item["Id"]] = item

    def tags(self, iid):
        """Primary and Thumb (what the pass's pictures are), as before #905."""
        return {k: v[0] for (i, k), v in self.images.items() if i == iid and k not in ("Backdrop", "Logo")}

    def _view(self, iid):
        # Jellyfin lists backdrops apart, in BackdropImageTags (#905); the Logo in ImageTags
        extra = {"Logo": self.images[(iid, "Logo")][0]} if (iid, "Logo") in self.images else {}
        backdrop = [b[0] for b in self.backdrops.get(iid, [])]
        return dict(self.items[iid], ImageTags=dict(self.tags(iid), **extra), BackdropImageTags=backdrop)

    def put(self, iid, kind, owner, data=b"x"):
        self.n += 1
        if kind == "Backdrop":    # Jellyfin appends a backdrop sent without an index (ImageSaver)
            self.backdrops.setdefault(iid, []).append((f"tag{self.n}", data, owner))
            return
        self.images[(iid, kind)] = (f"tag{self.n}", data, owner)

    def get(self, path, **p):
        self.gets.append(path)
        if path == "/Users":
            return [{"Id": "u-2", "Name": "kid", "Policy": {"IsAdministrator": False}},
                    {"Id": "u-1", "Name": "admin", "Policy": {"IsAdministrator": True, "BlockedTags": []}}]
        if path == "/LiveTv/Recordings":
            assert p.get("IsInProgress") == "true"
            if p.get("UserId") != "u1":
                return {"Items": []}    # no user: nothing (10.11)
            return {"Items": [self._view(i) for i in sorted(self.recording) if i in self.items]}
        if path == "/System/Configuration/livetv":
            return {"RecordingPath": "", "MediaLocationsCreated": ["/config/data/livetv/recordings"]}
        if path == "/Library/VirtualFolders":
            return [{"Name": "Recordings", "ItemId": LIB, "Locations": ["/config/data/livetv/recordings"],
                     "LibraryOptions": {"SaveLocalMetadata": self.save_locally}}]
        if path == "/LiveTv/Timers":
            return {"Items": self.timers}
        if path.startswith("/Items/") and path.endswith("/Images"):    # each file's Size, as stored
            iid = path.split("/")[2]
            out = [{"ImageType": k, "ImageIndex": 0, "ImageTag": v[0], "Size": len(v[1])}
                   for (i, k), v in self.images.items() if i == iid]
            out += [{"ImageType": "Backdrop", "ImageIndex": n, "ImageTag": b[0], "Size": len(b[1])}
                    for n, b in enumerate(self.backdrops.get(iid, []))]
            return out
        if path == "/Items":
            if p.get("Ids"):
                return {"Items": [self._view(i) for i in p["Ids"].split(",") if i in self.items]}
            folders = p.get("IsFolder") == "true"
            return {"Items": [dict(self._view(i), **({"ImageTags": self.listing_tags[i]} if i in self.listing_tags else {}))
                              for i, it in self.items.items() if it["IsFolder"] == folders
                              and it.get("Type") != "Recording"]}
        raise AssertionError(path)

    def _log(self, kind):
        # Backdrop and Logo (#905) have their own list: `writes` stays the two pictures' story
        return self.extra_writes if kind in ("Backdrop", "Logo") else self.writes

    def upload(self, iid, kind, data, content_type="image/jpeg"):
        self._log(kind).append(("upload", iid, kind))
        self.put(iid, kind, "tentacle", data)
        self.types[(iid, kind)] = content_type

    def remove(self, iid, kind, index=None):
        self._log(kind).append(("remove", iid, kind))
        if kind == "Backdrop":
            kept = self.backdrops.get(iid, [])
            if (index or 0) < len(kept):
                kept.pop(index or 0)
            return
        self.images.pop((iid, kind), None)

    def image(self, iid, kind="Primary"):
        if kind == "Backdrop":
            return self.backdrops[iid][0][1]
        return self.images[(iid, kind)][1]

    def read(self, iid, start, length):
        self.reads.append((iid, start, length))
        return b"\x47" * 188

    def file_size(self, iid):
        return self.sizes.get(iid, 50_000_000)

    def read_file(self, iid, start, length):
        assert iid in self.recording, "the growing file is read only while it records"
        self.file_reads.append((iid, start, length))
        return b"\x47" * 188


class Base(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {"DATA_DIR": temp_dir(self)})   # an empty team logos' cache
        env.start()
        self.addCleanup(env.stop)
        self.db = _db()
        self.addCleanup(self.db.close)
        self.jf = FakeJellyfin()
        J._last.update(blocked=None, note=None)
        J._viewer.update(id=None, at=None)
        J._teams_checked.clear()
        J._logo_misses.clear()
        J._refusals.clear()
        J._stale.clear()
        J._failing.clear()
        lookup = mock.patch.object(J, "schedule_of", None)     # no schedules unless a test gives some
        lookup.start()
        self.addCleanup(lookup.stop)

    def run_pass(self, now=NOW, **kw):
        kw.setdefault("grabber", lambda chunk: None)   # no ffmpeg unless a test says so
        return J.run_pass(self.db, self.jf, now=now, **kw)

    def row(self, iid):
        from models.database import RecordingArtwork
        return self.db.query(RecordingArtwork).filter_by(item_id=iid).first()


class Sources(Base):
    """a. matchup / b. TMDB / c. the guide / d. a frame / e. a title card."""

    def show(self, name="Jeopardy!", overview=""):
        self.jf.add("r1", name, NOW - timedelta(hours=3), minutes=60, overview=overview)

    def test_a_game_gets_the_matchup_card(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4), minutes=180)
        self.run_pass()
        row = self.row("r1")
        self.assertEqual(("set", "matchup"), (row.state, row.source))
        self.assertEqual("NHL: Montreal Canadiens @ Chicago Blackhawks", row.detail)
        self.assertEqual({("upload", "r1", "Primary"), ("upload", "r1", "Thumb")}, set(self.jf.writes))
        tags = self.jf.tags("r1")
        self.assertEqual((tags["Primary"], tags["Thumb"]), (row.primary_tag, row.thumb_tag))
        # Primary is the 2:3 poster, Thumb the 16:9 picture
        self.assertEqual((800, 1200), _size(self.jf.image("r1", "Primary")))
        self.assertEqual((1280, 720), _size(self.jf.image("r1", "Thumb")))
        self.assertEqual(J.POSTER, row.primary_shape)

    def test_a_booked_game_names_both_teams(self):
        from models.database import RecordingBooking, RecordingRule
        rule = RecordingRule(name="Montreal Canadiens", kind="team", league="nhl", team="mtl", mode="record")
        self.db.add(rule)
        self.db.commit()
        start = NOW - timedelta(hours=4)
        self.db.add(RecordingBooking(rule_id=rule.id, pool_key="n13", channel_name="TSN 2", start=start,
                                     stop=start + timedelta(hours=2, minutes=30), title="Live: NHL Hockey",
                                     description="From the United Center in Chicago.", state="ended",
                                     pre_padding_seconds=300, post_padding_seconds=3600,
                                     why="same time as “Molson Habs Hockey: Canadiens vs. Blackhawks”"))
        self.db.commit()
        self.jf.add("r1", "Live: NHL Hockey", start - timedelta(minutes=5), minutes=215,
                    overview="From the United Center in Chicago.")
        self.run_pass()
        self.assertEqual(("matchup", "NHL: Montreal Canadiens @ Chicago Blackhawks"),
                         (self.row("r1").source, self.row("r1").detail))

    def tmdb(self, found=None, error=None):
        t = mock.Mock()

        def search(title, year=None, strict=False):
            if error:
                raise error
            return found
        t.search_series.side_effect = search
        t.search_movie.side_effect = search
        return t

    def tmdb_get(self):
        def get(url, timeout=None):
            r = mock.Mock(content=_jpeg(size=(780, 1170) if "/w780/" in url else (1280, 720)), status_code=200)
            r.raise_for_status = lambda: None
            return r
        return get

    def test_b_tmdb_backdrop_on_a_match(self):
        self.show()
        with mock.patch.object(J.requests, "get", side_effect=self.tmdb_get()) as get:
            self.run_pass(tmdb=self.tmdb({"title": "Jeopardy!", "backdrop_path": "/b.jpg", "poster_path": "/p.jpg"}))
        self.assertEqual("tmdb", self.row("r1").source)
        self.assertEqual(["https://image.tmdb.org/t/p/w1280/b.jpg", "https://image.tmdb.org/t/p/w780/p.jpg"],
                         [c.args[0] for c in get.call_args_list])
        self.assertEqual((800, 1200), _size(self.jf.image("r1", "Primary")))
        self.assertEqual((1280, 720), _size(self.jf.image("r1", "Thumb")))

    def test_b_tmdb_without_a_poster_puts_the_backdrop_on_one(self):
        self.show()
        with mock.patch.object(J.requests, "get", side_effect=self.tmdb_get()) as get:
            self.run_pass(tmdb=self.tmdb({"title": "Jeopardy!", "backdrop_path": "/b.jpg"}))
        self.assertEqual(1, get.call_count)
        self.assertEqual(("tmdb", J.POSTER), (self.row("r1").source, self.row("r1").primary_shape))
        self.assertEqual((800, 1200), _size(self.jf.image("r1", "Primary")))

    def test_b_tmdb_down_falls_through(self):
        self.show()
        self.run_pass(tmdb=self.tmdb(error=TMDBConnectionError("Cannot reach TMDB API")))
        self.assertEqual("title", self.row("r1").source)

    def test_b_tmdb_no_match_falls_through(self):
        self.show()
        self.run_pass(tmdb=self.tmdb(None))
        self.assertEqual("title", self.row("r1").source)

    def test_b_tmdb_uses_the_vod_threshold_strictly(self):
        """A weak match is no match: TMDBService's own scorer at the VOD threshold."""
        from services.tmdb import TMDBService
        svc = TMDBService("token", temp_dir(self), match_threshold=0.7)
        results = {"results": [{"id": 7, "name": "Jeopardy! The Greatest of All Time", "first_air_date": "2020-01-07",
                                "popularity": 10}]}
        with mock.patch.object(svc, "_request", return_value=results), \
                mock.patch.object(svc, "get_series_details", return_value={"backdrop_path": "/x.jpg"}):
            self.assertIsNone(J._tmdb_match(W.identify("Jeopardy!"), _Only(svc, "search_series")))

    def guide(self, icon, size=(1280, 720)):
        from models.database import EPGProgram
        self.show()
        self.db.add(EPGProgram(channel_id="cbs.us", title="Jeopardy!", start=NOW - timedelta(hours=3),
                               stop=NOW - timedelta(hours=2), icon_url=icon))
        self.db.commit()
        resp = mock.MagicMock(status_code=200)
        resp.__enter__.return_value = resp
        resp.iter_content.return_value = [_jpeg(size=size)]
        return resp

    def test_c_the_guides_wide_picture(self):
        resp = self.guide("https://img.example.com/j.jpg")
        with mock.patch.object(J.requests, "get", return_value=resp), \
                mock.patch("services.ssrf.is_safe_url", return_value=True):
            self.run_pass(tmdb=self.tmdb(None))
        self.assertEqual("guide", self.row("r1").source)

    def test_c_a_guide_poster_is_not_used(self):
        resp = self.guide("https://img.example.com/j.jpg", size=(600, 900))
        with mock.patch.object(J.requests, "get", return_value=resp), \
                mock.patch("services.ssrf.is_safe_url", return_value=True):
            self.run_pass(tmdb=self.tmdb(None))
        self.assertEqual("title", self.row("r1").source)

    def test_c_a_private_address_is_never_fetched(self):
        self.guide("http://192.168.1.1/j.jpg")
        with mock.patch.object(J.requests, "get") as get:
            self.run_pass(tmdb=self.tmdb(None))
        get.assert_not_called()
        self.assertEqual("title", self.row("r1").source)

    def test_d_the_most_detailed_frame(self):
        self.show()
        frames = iter([(_jpeg(noise=False), {"YAVG": 90, "YLOW": 80, "YHIGH": 95}),     # flat
                       (_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200}),
                       (_jpeg((0, 0, 0)), {"YAVG": 16, "YLOW": 16, "YHIGH": 17})])     # black
        self.run_pass(tmdb=self.tmdb(None), grabber=lambda chunk: next(frames))
        row = self.row("r1")
        self.assertEqual("frame", row.source)
        self.assertIn("flat", row.detail)
        self.assertIn("black", row.detail)
        self.assertEqual(3, len(self.jf.reads))
        self.assertTrue(all(n == F.READ_BYTES for _i, _s, n in self.jf.reads))

    def test_d_every_frame_black_gives_the_title_card(self):
        self.show()
        self.run_pass(tmdb=self.tmdb(None),
                      grabber=lambda chunk: (_jpeg((0, 0, 0), noise=False), {"YAVG": 16, "YLOW": 16, "YHIGH": 16}))
        row = self.row("r1")
        self.assertEqual("title", row.source)
        self.assertIn("black", row.detail)

    def test_d_ffmpeg_failing_or_too_slow(self):
        for exc in (FileNotFoundError(), subprocess.TimeoutExpired("ffmpeg", F.FFMPEG_TIMEOUT)):
            with self.subTest(exc=type(exc).__name__):
                self.setUp()
                self.show()
                with mock.patch.object(F.subprocess, "run", side_effect=exc) as run:
                    self.run_pass(tmdb=self.tmdb(None), grabber=F.grab)
                self.assertEqual("title", self.row("r1").source)
                self.assertEqual(F.FFMPEG_TIMEOUT, run.call_args.kwargs["timeout"])
                self.assertIs(F._lowest_priority, run.call_args.kwargs["preexec_fn"])

    def test_d_ffmpeg_finding_no_frame(self):
        self.show()
        with mock.patch.object(F.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=b"", stderr=b"")):
            self.run_pass(tmdb=self.tmdb(None), grabber=F.grab)
        self.assertEqual("title", self.row("r1").source)

    def test_d_never_while_jellyfin_records(self):
        self.show()
        self.jf.timers = [{"Name": "Live: NHL Hockey", "Status": "InProgress", "StartDate": "2026-10-24T11:00:00Z",
                           "EndDate": "2026-10-24T14:00:00Z", "PrePaddingSeconds": 0, "PostPaddingSeconds": 0}]
        grab = mock.Mock(return_value=None)
        out = self.run_pass(tmdb=self.tmdb(None), grabber=grab)
        grab.assert_not_called()
        self.assertEqual([], self.jf.reads)
        self.assertEqual(1, out["waiting"])
        self.assertIsNone(self.row("r1"))
        self.assertEqual([], self.jf.writes)
        # once it has finished, the frames are read
        self.jf.timers = []
        self.run_pass(tmdb=self.tmdb(None), grabber=grab)
        self.assertEqual(3, grab.call_count)
        self.assertEqual("title", self.row("r1").source)

    def test_d_only_mpeg_ts(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3), container="mkv")
        grab = mock.Mock()
        self.run_pass(tmdb=self.tmdb(None), grabber=grab)
        grab.assert_not_called()
        self.assertEqual("title", self.row("r1").source)


class _Only:
    """A TMDB client with one search: the other finds nothing."""

    def __init__(self, svc, name):
        self.svc, self.name = svc, name

    def __getattr__(self, attr):
        if attr == self.name:
            return getattr(self.svc, attr)
        return lambda *a, **k: None


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RealFrames(unittest.TestCase):
    """ffmpeg itself on a small MPEG-TS: a picture, then black."""

    def test_black_frames_are_left_out(self):
        d = temp_dir(self)
        path = f"{d}/r.ts"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                        "-f", "lavfi", "-i", "color=black:size=640x360:rate=25", "-filter_complex",
                        "[0:v]trim=0:4[a];[1:v]trim=0:4,setpts=PTS-STARTPTS[b];[a][b]concat=n=2:v=1[v]",
                        "-map", "[v]", "-c:v", "libx264", "-g", "25", "-b:v", "2M", "-f", "mpegts", path],
                       check=True, timeout=60)
        data = open(path, "rb").read()
        best, notes = F.best_frame(lambda s, n: data[s:s + 300_000], len(data), 8.0, [1.0, 2.0, 7.5])
        self.assertIsNotNone(best)
        self.assertLess(best.seconds, 4)
        self.assertTrue(any("black" in n for n in notes), notes)


    def test_how_long_a_growing_file_is(self):
        d = temp_dir(self)
        path = f"{d}/r.ts"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                        "-t", "20", "-c:v", "libx264", "-g", "25", "-f", "mpegts", path], check=True, timeout=60)
        data = open(path, "rb").read()
        part = data[:len(data) // 2 // 188 * 188]       # still being written: half of it
        span = F.written_seconds(lambda s, n: part[s:s + n], len(part))
        self.assertTrue(span and 7 < span < 13, span)


class Timestamps(unittest.TestCase):
    def test_a_wrap_and_nonsense(self):
        read = lambda s, n: b"x" * 188
        self.assertAlmostEqual(600.0, F.written_seconds(read, 10_000, lambda c, last: 10.0 if last else F.PTS_WRAP - 590))
        self.assertIsNone(F.written_seconds(read, 10_000, lambda c, last: 5.0 if last else 5.0))
        self.assertIsNone(F.written_seconds(read, 10_000, lambda c, last: None))
        self.assertIsNone(F.written_seconds(read, 100, lambda c, last: 1.0))


class When(Base):
    def test_waits_until_ten_minutes_after_the_end(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(minutes=65), minutes=60)
        self.run_pass()
        self.assertEqual([], self.jf.writes)
        self.run_pass(now=NOW + timedelta(minutes=6))
        self.assertEqual("set", self.row("r1").state)

    def test_skips_a_recording_in_progress(self):
        # Jellyfin has probed the growing file: its length looks over, but the timer still runs
        self.jf.add("r1", "Live: NHL Hockey", NOW - timedelta(hours=2), minutes=20)
        self.jf.timers = [{"Name": "Live: NHL Hockey", "Status": "InProgress", "StartDate": "2026-10-24T10:00:00Z",
                           "EndDate": "2026-10-24T13:00:00Z", "PrePaddingSeconds": 0, "PostPaddingSeconds": 0}]
        self.run_pass()
        self.assertEqual([], self.jf.writes)

    def test_a_few_per_pass_newest_first(self):
        for i in range(7):
            self.jf.add(f"r{i}", f"Show {i}", NOW - timedelta(hours=10 - i), minutes=30)
        self.run_pass()
        done = {w[1] for w in self.jf.writes}
        self.assertEqual({"r6", "r5", "r4", "r3"}, done)
        self.run_pass()
        self.assertEqual(7, len({w[1] for w in self.jf.writes}))


class Safety(Base):
    def test_never_replaces_a_picture_it_didnt_set(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.jf.put("r1", "Primary", "jellyfin")       # Jellyfin's own frame grab
        self.run_pass()
        self.assertEqual([], self.jf.writes)
        self.assertEqual("theirs", self.row("r1").state)
        # and not later either, even once that picture is gone
        self.jf.images.clear()
        self.run_pass()
        self.assertEqual([], self.jf.writes)

    def test_never_sets_again_what_a_person_removed(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.jf.writes.clear()
        self.jf.images.pop(("r1", "Primary"))
        self.run_pass()
        self.assertEqual("left", self.row("r1").state)
        self.run_pass()
        self.assertEqual([], self.jf.writes)

    def test_off_removes_only_its_own(self):
        from models.database import set_setting
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.jf.add("r2", "Penguins at Maple Leafs", NOW - timedelta(hours=5))
        self.jf.add("r3", "Jeopardy!", NOW - timedelta(hours=6))
        self.jf.put("r3", "Primary", "person")
        self.run_pass()
        self.jf.put("r2", "Primary", "person")          # someone chose another picture for r2
        self.jf.writes.clear()
        set_setting(self.db, J.SETTING, "false")
        out = self.run_pass()
        self.assertEqual({("remove", "r1", "Primary"), ("remove", "r1", "Thumb"), ("remove", "r2", "Thumb")},
                         set(self.jf.writes))
        self.assertEqual(5, out["removed"])     # and r1's and r2's backdrops (#905)
        self.assertEqual({"Primary"}, set(self.jf.tags("r2")))
        self.assertEqual({"Primary"}, set(self.jf.tags("r3")))
        # on again: r1 gets its picture back, r2 and r3 stay as people left them
        self.jf.writes.clear()
        set_setting(self.db, J.SETTING, "true")
        self.run_pass()
        self.assertEqual({"r1"}, {w[1] for w in self.jf.writes})

    def test_a_library_that_saves_pictures_next_to_the_media(self):
        self.jf.save_locally = True
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.assertEqual([], self.jf.writes)
        st = J.status(self.db)
        self.assertIn("next to the recordings", st["blocked"])
        self.assertIn("Save artwork into media folders", st["blocked"])

    def test_one_of_two_libraries_saving_next_to_the_media(self):
        get = self.jf.get

        def two(path, **p):
            if path == "/Library/VirtualFolders":
                local = dict(get(path)[0], Name="Recordings2", ItemId="lib2", LibraryOptions={"SaveLocalMetadata": True})
                return get(path) + [local]
            return get(path, **p)
        self.jf.get = two
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.assertEqual([], self.jf.writes)
        self.assertIn("“Recordings2”", J.status(self.db)["blocked"])

    def test_no_recordings_library(self):
        self.jf.get = lambda path, **p: [] if path == "/Library/VirtualFolders" else {}
        self.run_pass()
        self.assertIn("no library", J.status(self.db)["blocked"])

    def test_two_libraries_with_the_same_folder(self):
        get = self.jf.get

        def two(path, **p):
            if path == "/Library/VirtualFolders":
                return get(path) + [dict(get(path)[0], Name="Recordings2", ItemId="lib2")]
            return get(path, **p)
        self.jf.get = two
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.assertEqual([("upload", "r1", "Primary"), ("upload", "r1", "Thumb")], self.jf.writes)

    def test_a_deleted_recording_drops_its_row(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        del self.jf.items["r1"]
        self.run_pass()
        self.assertIsNone(self.row("r1"))

    def test_the_key_is_a_header_never_in_a_url(self):
        jf = J.Jellyfin("http://jf:8096", "SECRETKEY")
        resp = mock.MagicMock(status_code=206, content=b"{}")
        resp.__enter__.return_value = resp
        resp.iter_content.return_value = [b"x" * 10]
        with mock.patch.object(J.requests, "get", return_value=resp) as get, \
                mock.patch.object(J.requests, "post", return_value=resp) as post, \
                mock.patch.object(J.requests, "delete", return_value=resp) as delete:
            jf.get("/Items", Ids="a")
            jf.upload("a", "Primary", b"jpeg")
            jf.remove("a", "Thumb")
            jf.image("a")
            jf.read("a", 100, 10)
            resp.headers = {"Content-Range": "bytes 0-0/5000"}
            self.assertEqual(5000, jf.file_size("a"))
            jf.read_file("a", 200, 10)
        for call in get.call_args_list + post.call_args_list + delete.call_args_list:
            self.assertNotIn("SECRETKEY", repr(call.args) + repr(call.kwargs.get("params")))
            self.assertEqual('MediaBrowser Token="SECRETKEY"', call.kwargs["headers"]["Authorization"])
        self.assertEqual(["bytes=100-109", "bytes=0-0", "bytes=200-209"],
                         [c.kwargs["headers"]["Range"] for c in get.call_args_list[-3:]])
        self.assertEqual("http://jf:8096/Items/a/File", get.call_args_list[-1].args[0])


class BothTeams(Base):
    """A game the listing names one team of gets the other from that team's
    schedule; one-team cards drawn before are drawn again with both."""

    def schedule(self, team, start, opponent, home):
        from services.recording_rules import schedule as S
        s = S.Schedule("nhl", team, [S.Game(start, opponent, opponent, home)], True)
        calls = []

        def of(lg, t):
            calls.append((lg, t))
            return s if (lg, t) == ("nhl", team) else None
        J.schedule_of = of
        return calls

    def flyers(self, iid="r1", created=NOW - timedelta(hours=4)):
        self.jf.add(iid, "Live: NHL Hockey", created, minutes=180,
                    overview="From the Wells Fargo Center in Philadelphia.")

    def test_a_new_recording_gets_both_teams(self):
        self.flyers()
        self.schedule("phi", NOW - timedelta(hours=4), "njd", True)
        self.run_pass()
        self.assertEqual(("matchup", "NHL: New Jersey Devils @ Philadelphia Flyers"),
                         (self.row("r1").source, self.row("r1").detail))

    def test_a_one_team_card_is_drawn_again_with_both(self):
        self.flyers()
        self.run_pass()                                   # before: no schedule read, one team
        row = self.row("r1")
        self.assertEqual("NHL: Philadelphia Flyers", row.detail)
        before = self.jf.tags("r1")
        self.jf.writes.clear()
        self.schedule("phi", NOW - timedelta(hours=4), "njd", True)
        out = self.run_pass(now=NOW + timedelta(minutes=10))
        self.assertEqual(1, out["teams"])
        row = self.row("r1")
        self.assertEqual("NHL: New Jersey Devils @ Philadelphia Flyers", row.detail)
        self.assertEqual({("upload", "r1", "Primary"), ("upload", "r1", "Thumb")}, set(self.jf.writes))
        tags = self.jf.tags("r1")
        self.assertNotEqual(before, tags)
        self.assertEqual((tags["Primary"], tags["Thumb"]), (row.primary_tag, row.thumb_tag))
        self.assertEqual((800, 1200), _size(self.jf.image("r1", "Primary")))
        self.assertEqual((1280, 720), _size(self.jf.image("r1", "Thumb")))
        self.jf.writes.clear()
        self.assertEqual(0, self.run_pass(now=NOW + timedelta(hours=8))["teams"])    # once
        self.assertEqual([], self.jf.writes)

    def test_no_game_then_stays_and_is_asked_again_later(self):
        self.flyers()
        self.run_pass()
        self.jf.writes.clear()
        calls = self.schedule("phi", NOW + timedelta(days=2), "njd", True)
        # (the logos pass reads its subject too, from the schedule's copy in memory; count this pass's)
        logos = mock.patch.object(J, "upgrade_logos", return_value=0)
        logos.start()
        self.addCleanup(logos.stop)
        self.assertEqual(0, self.run_pass(now=NOW + timedelta(minutes=10))["teams"])
        self.assertEqual("NHL: Philadelphia Flyers", self.row("r1").detail)
        self.assertEqual([], self.jf.writes)
        n = len(calls)
        self.run_pass(now=NOW + timedelta(minutes=20))
        self.assertEqual(n, len(calls))                   # not every pass
        self.run_pass(now=NOW + J.TEAMS_RECHECK + timedelta(minutes=20))
        self.assertGreater(len(calls), n)

    def test_a_card_a_person_changed_is_left(self):
        self.flyers()
        self.run_pass()
        self.jf.put("r1", "Primary", "person")
        self.jf.writes.clear()
        self.schedule("phi", NOW - timedelta(hours=4), "njd", True)
        self.run_pass(now=NOW + timedelta(minutes=10))
        self.assertEqual([], self.jf.writes)
        self.assertEqual("left", self.row("r1").state)

    def test_a_redrawn_card_the_listing_still_shows_old_tags_for_stays_ours(self):
        # after a picture is replaced, Jellyfin's library listing can keep the old
        # tags for a while (every by-id read has the new ones): not a person's change
        self.flyers()
        self.run_pass()
        old = self.jf.tags("r1")
        self.schedule("phi", NOW - timedelta(hours=4), "njd", True)
        self.assertEqual(1, self.run_pass(now=NOW + timedelta(minutes=10))["teams"])
        self.jf.listing_tags["r1"] = old
        self.jf.writes.clear()
        self.run_pass(now=NOW + timedelta(minutes=20))
        self.assertEqual("set", self.row("r1").state)
        self.assertEqual("NHL: New Jersey Devils @ Philadelphia Flyers", self.row("r1").detail)
        self.assertEqual([], self.jf.writes)
        # a person's change is still seen (both reads agree)
        del self.jf.listing_tags["r1"]
        self.jf.put("r1", "Primary", "person")
        self.run_pass(now=NOW + timedelta(minutes=30))
        self.assertEqual("left", self.row("r1").state)

    def test_an_unknown_recording_time_never_takes_tonights_game(self):
        # no DateCreated: context() falls back to now, which must not pick the game on now
        self.schedule("phi", datetime.utcnow(), "njd", True)
        ctx = J.context(self.db, {"Name": "Live: NHL Hockey",
                                  "Overview": "From the Wells Fargo Center in Philadelphia."})
        self.assertEqual("NHL: Philadelphia Flyers", J.subject_of(ctx).describe())

    def test_a_league_without_schedules_is_not_asked_again(self):
        self.flyers()
        self.run_pass()
        calls = self.schedule("phi", NOW + timedelta(days=2), "njd", True)
        logos = mock.patch.object(J, "upgrade_logos", return_value=0)
        logos.start()
        self.addCleanup(logos.stop)
        sup = mock.patch.object(J.S, "supported", return_value=False)
        sup.start()
        self.addCleanup(sup.stop)
        self.run_pass(now=NOW + timedelta(minutes=10))
        n = len(calls)
        self.run_pass(now=NOW + J.TEAMS_RECHECK + timedelta(minutes=20))
        self.assertEqual(n, len(calls))

    def test_the_redraw_keeps_the_team_the_card_shows(self):
        # two same-named recordings at once share a booking lookup: read again, the
        # listing can name the other recording's team; the card's own team wins
        from services.recording_rules import schedule as S
        self.flyers()
        self.run_pass()
        row = self.row("r1")
        row.detail = "NHL: Montreal Canadiens"
        self.db.commit()
        at = NOW - timedelta(hours=4)
        games = {"phi": S.Schedule("nhl", "phi", [S.Game(at, "njd", "njd", True)], True),
                 "mtl": S.Schedule("nhl", "mtl", [S.Game(at, "bos", "bos", False)], True)}
        J.schedule_of = lambda lg, t: games.get(t) if lg == "nhl" else None
        self.assertEqual(1, self.run_pass(now=NOW + timedelta(minutes=10))["teams"])
        self.assertEqual("NHL: Montreal Canadiens @ Boston Bruins", self.row("r1").detail)

    def test_a_card_naming_no_known_team_is_not_asked_again(self):
        self.flyers()
        self.run_pass()
        row = self.row("r1")
        row.detail = "NHL: Springfield Isotopes"
        self.db.commit()
        calls = self.schedule("phi", NOW - timedelta(hours=4), "njd", True)
        logos = mock.patch.object(J, "upgrade_logos", return_value=0)
        logos.start()
        self.addCleanup(logos.stop)
        self.assertEqual(0, self.run_pass(now=NOW + timedelta(minutes=10))["teams"])
        self.assertEqual("NHL: Springfield Isotopes", self.row("r1").detail)
        self.run_pass(now=NOW + J.TEAMS_RECHECK + timedelta(minutes=20))
        self.assertEqual([], calls)

    def test_shown_team_reads_a_one_team_detail(self):
        s = J.W.shown_team("NHL: Montreal Canadiens")
        self.assertEqual(("nhl", "mtl"), (s.league["id"], s.teams[0]["id"]))
        for d in ("NHL: Montreal Canadiens @ Boston Bruins", "NHL: Montreal Canadiens vs Boston Bruins",
                  "NHL: Springfield Isotopes", "Nowhere League: Montreal Canadiens", "", None):
            self.assertIsNone(J.W.shown_team(d), d)

    def test_two_team_cards_are_not_looked_at(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4), minutes=180)
        self.run_pass()
        calls = self.schedule("mtl", NOW - timedelta(hours=4), "tor", True)
        self.run_pass(now=NOW + timedelta(minutes=10))
        self.assertEqual([], calls)


class FileNameStart(Base):
    """When a recording's programme started, for its card and its team's
    schedule: from the name Jellyfin gave the file (the server's local time).
    DateCreated is mostly when it was closed."""

    def zone(self, name):
        env = mock.patch.dict("os.environ", {"TZ": name})
        env.start()
        time.tzset()

        def back():
            env.stop()
            time.tzset()
        self.addCleanup(back)

    def item(self, name, stamp, created, folder="/recordings/Game"):
        return {"Id": "r1", "Name": name, "Path": f"{folder}/{name.replace(':', ' ')} {stamp}.ts",
                "DateCreated": created.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"), "RunTimeTicks": 3 * 3600 * 10_000_000}

    def book(self, start, channel, pad=5400):
        from models.database import RecordingBooking, RecordingRule
        rule = self.db.query(RecordingRule).first()
        if rule is None:
            rule = RecordingRule(name="Juniors", kind="keywords", mode="record")
            self.db.add(rule)
            self.db.commit()
        self.db.add(RecordingBooking(rule_id=rule.id, pool_key=channel, channel_name=channel, start=start,
                                     stop=start + timedelta(hours=2, minutes=30), title="World Junior Championship",
                                     state="ended", why="", pre_padding_seconds=900, post_padding_seconds=pad))
        self.db.commit()

    def test_a_recording_tentacle_did_not_book_says_when_it_started(self):
        self.zone("America/Toronto")
        # a 19:00 game (00:00 UTC), closed at 23:30
        for stamp in ("2026_11_14_19_00_00", "2026_11_14_19_00_00 - 1"):
            ctx = J.context(self.db, self.item("LKL: Rytas - Neptūnas", stamp, datetime(2026, 11, 15, 4, 30)))
            self.assertEqual(datetime(2026, 11, 15, 0, 0), ctx["start"])
        # in summer time as well
        ctx = J.context(self.db, self.item("LKL: Rytas - Neptūnas", "2026_10_24_12_00_00", datetime(2026, 10, 24, 18, 45)))
        self.assertEqual(datetime(2026, 10, 24, 16, 0), ctx["start"])

    def test_a_date_that_does_not_fit_the_name_wins(self):
        self.zone("America/Toronto")
        for created in (datetime(2026, 11, 13, 4, 0), datetime(2026, 11, 20, 4, 0)):
            ctx = J.context(self.db, self.item("LKL: Rytas - Neptūnas", "2026_11_14_19_00_00", created))
            self.assertEqual((None, created), (ctx["start"], ctx["created"]))
        for stamp in ("", "2026_13_45_19_00_00"):
            ctx = J.context(self.db, self.item("LKL: Rytas - Neptūnas", stamp, datetime(2026, 11, 15, 4, 30)))
            self.assertIsNone(ctx["start"])

    def test_games_back_to_back_the_booking_that_starts_when_the_name_says(self):
        self.zone("America/Toronto")
        starts = [datetime(2026, 12, 26, 20, 30), datetime(2026, 12, 26, 23, 0), datetime(2026, 12, 27, 1, 30),
                  datetime(2026, 12, 27, 5, 0)]
        for n, start in enumerate(starts):
            self.book(start, f"TSN {n}")
        for n, stamp in enumerate(("2026_12_26_15_30_00", "2026_12_26_18_00_00", "2026_12_26_20_30_00",
                                   "2026_12_27_00_00_00")):
            began = starts[n] - timedelta(minutes=15)
            for what, created in (("closed", starts[n] + timedelta(hours=4)), ("began", began),
                                  ("local time marked UTC", began - timedelta(hours=5))):
                with self.subTest(stamp=stamp, dated=what):
                    ctx = J.context(self.db, self.item("World Junior Championship", stamp, created))
                    self.assertEqual((starts[n], f"TSN {n}"), (ctx["start"], ctx["channel"]))

    def test_jellyfin_in_another_time_zone_never_gets_the_earlier_game(self):
        # Tentacle on UTC, Jellyfin in Toronto: the name reads 5 h early, just when another game began
        self.zone("UTC")
        self.book(datetime(2026, 12, 26, 18, 0), "TSN 5")
        self.book(datetime(2026, 12, 26, 23, 0), "TSN 4")
        ctx = J.context(self.db, self.item("World Junior Championship", "2026_12_26_18_00_00", datetime(2026, 12, 27, 3, 0)))
        self.assertEqual((datetime(2026, 12, 26, 23, 0), "TSN 4"), (ctx["start"], ctx["channel"]))

    def test_a_long_window_still_finds_the_other_team(self):
        # closed 4.5 h after the puck drops: further than a schedule's game may be off
        from services.recording_rules import schedule as S
        self.zone("America/Toronto")
        game = datetime(2026, 11, 15, 0, 0)
        s = S.Schedule("nhl", "tor", [S.Game(game, "van", "van", True)], True)
        J.schedule_of = lambda lg, t: s if (lg, t) == ("nhl", "tor") else None
        item = self.item("Live: NHL Hockey", "2026_11_14_19_00_00", game + timedelta(hours=4, minutes=30))
        item["Overview"] = "From Scotiabank Arena in Toronto."
        self.assertEqual("NHL: Vancouver Canucks @ Toronto Maple Leafs", J.subject_of(J.context(self.db, item)).describe())


class Posters(Base):
    """Pictures set before posters existed (#827: the 16:9 one as both
    Primary and Thumb) get their poster as Primary, only while both are
    still Tentacle's."""

    def old(self, iid, name, source):
        from models.database import RecordingArtwork
        wide = C.title_card(name, NOW, None)
        self.jf.put(iid, "Primary", "tentacle", wide)
        self.jf.put(iid, "Thumb", "tentacle", wide)
        tags = self.jf.tags(iid)
        self.db.add(RecordingArtwork(item_id=iid, kind="recording", name=name, state="set", source=source,
                                     primary_tag=tags["Primary"], thumb_tag=tags["Thumb"]))
        self.db.commit()
        return wide

    def test_an_old_picture_gets_its_poster(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(days=1))
        self.jf.add("r2", "Jeopardy!", NOW - timedelta(days=2))
        self.old("r1", "Canadiens at Blackhawks", "matchup")
        wide = self.old("r2", "Jeopardy!", "frame")
        out = self.run_pass()
        self.assertEqual(2, out["posters"])
        # the matchup card's 16:9 is drawn again too (its footer moved up), the frame's stays
        self.assertEqual({("upload", "r1", "Primary"), ("upload", "r1", "Thumb"), ("upload", "r2", "Primary")},
                         set(self.jf.writes))
        for iid in ("r1", "r2"):
            row = self.row(iid)
            self.assertEqual(("set", J.POSTER), (row.state, row.primary_shape))
            self.assertEqual((800, 1200), _size(self.jf.image(iid, "Primary")))
            self.assertEqual((self.jf.tags(iid)["Primary"], self.jf.tags(iid)["Thumb"]),
                             (row.primary_tag, row.thumb_tag))
        self.assertEqual(wide, self.jf.image("r2", "Thumb"))       # the 16:9 stays
        self.jf.writes.clear()
        self.assertEqual(0, self.run_pass()["posters"])            # once
        self.assertEqual([], self.jf.writes)

    def test_a_picture_a_person_changed_gets_no_poster(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(days=1))
        self.old("r1", "Jeopardy!", "frame")
        self.jf.put("r1", "Thumb", "person")
        self.run_pass()
        self.assertEqual([], self.jf.writes)
        self.assertEqual("left", self.row("r1").state)

    def test_an_older_layouts_pictures_are_drawn_again(self):
        # #839's posters (primary_shape "poster") put the channel under the TV's progress bar
        from models.database import RecordingArtwork
        for iid, name, source in (("r1", "Canadiens at Blackhawks", "matchup"), ("r2", "Jeopardy!", "frame")):
            self.jf.add(iid, name, NOW - timedelta(days=1))
            self.jf.put(iid, "Primary", "tentacle", _jpeg(size=(800, 1200)))
            self.jf.put(iid, "Thumb", "tentacle", _jpeg())
            tags = self.jf.tags(iid)
            self.db.add(RecordingArtwork(item_id=iid, kind="recording", name=name, state="set", source=source,
                                         primary_tag=tags["Primary"], thumb_tag=tags["Thumb"],
                                         primary_shape="poster"))
        self.db.commit()
        frame = self.jf.image("r2", "Thumb")
        self.assertEqual(2, self.run_pass()["posters"])
        # a card: both drawn again; a frame: only its poster (the frame has no text)
        self.assertEqual({("upload", "r1", "Primary"), ("upload", "r1", "Thumb"), ("upload", "r2", "Primary")},
                         set(self.jf.writes))
        self.assertEqual((1280, 720), _size(self.jf.image("r1", "Thumb")))
        self.assertEqual(frame, self.jf.image("r2", "Thumb"))
        for iid in ("r1", "r2"):
            row = self.row(iid)
            self.assertEqual(("set", J.POSTER), (row.state, row.primary_shape))
            self.assertEqual((800, 1200), _size(self.jf.image(iid, "Primary")))
            self.assertEqual((self.jf.tags(iid)["Primary"], self.jf.tags(iid)["Thumb"]),
                             (row.primary_tag, row.thumb_tag))
        self.jf.writes.clear()
        self.assertEqual(0, self.run_pass()["posters"])            # once
        self.assertEqual([], self.jf.writes)

    def test_a_few_per_pass(self):
        for i in range(J.POSTERS_PER_PASS + 3):
            self.jf.add(f"r{i}", "Jeopardy!", NOW - timedelta(days=1 + i))
            self.old(f"r{i}", "Jeopardy!", "title")
        self.assertEqual(J.POSTERS_PER_PASS, self.run_pass()["posters"])
        self.assertEqual(3, self.run_pass()["posters"])


class Folders(Base):
    def test_a_folder_of_games_gets_the_league_card(self):
        self.jf.add("f1", "Live  NHL Hockey", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(days=2), parent="f1")
        self.jf.add("r2", "Penguins at Maple Leafs", NOW - timedelta(days=1), parent="f1")
        self.run_pass()
        row = self.row("f1")
        self.assertEqual(("set", "league", "league:nhl"), (row.state, row.source, row.made_from))

    def test_a_folder_an_older_layout_drew_is_drawn_again(self):
        self.jf.add("f1", "Live  NHL Hockey", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(days=2), parent="f1")
        self.jf.add("r2", "Penguins at Maple Leafs", NOW - timedelta(days=1), parent="f1")
        self.run_pass()
        self.row("f1").primary_shape = "poster"
        self.db.commit()
        self.jf.writes.clear()
        self.run_pass()
        self.assertEqual({("upload", "f1", "Primary"), ("upload", "f1", "Thumb")}, set(self.jf.writes))
        self.assertEqual(J.POSTER, self.row("f1").primary_shape)
        self.jf.writes.clear()
        self.run_pass()
        self.assertEqual([], self.jf.writes)

    def test_the_recordings_folder_itself_gets_nothing(self):
        # Jellyfin lists the recordings folder as a Folder too; a title folder
        # with one recording is shown as that recording, whose parent it is
        self.jf.add("root", "recordings", NOW - timedelta(days=30), folder=True)
        self.jf.items["root"]["Path"] = "/config/data/livetv/recordings"
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(days=2), parent="root")
        self.jf.add("r2", "Canadiens at Blackhawks", NOW - timedelta(days=1), parent="root")
        self.run_pass()
        self.assertEqual({"r1", "r2"}, {w[1] for w in self.jf.writes})

    def test_a_folder_of_shows_follows_the_newest(self):
        self.jf.add("f1", "Jeopardy!", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(days=2), parent="f1")
        self.run_pass()
        self.assertEqual(C.to_16x9(self.jf.image("r1", "Thumb")), self.jf.image("f1", "Thumb"))
        self.assertEqual(C.to_2x3(self.jf.image("r1", "Primary")), self.jf.image("f1", "Primary"))
        self.jf.add("r2", "Jeopardy!", NOW - timedelta(hours=3), parent="f1")
        self.jf.put("r2", "Primary", "person", _jpeg((200, 30, 30)))   # its own picture: still the newest's
        self.run_pass()
        self.assertEqual(C.to_16x9(self.jf.image("r2")), self.jf.image("f1", "Thumb"))
        self.assertEqual((800, 1200), _size(self.jf.image("f1", "Primary")))   # the wide one on a poster

    def test_a_folder_picture_a_person_changed_stays(self):
        self.jf.add("f1", "Jeopardy!", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(days=2), parent="f1")
        self.run_pass()
        self.jf.put("f1", "Primary", "person")
        self.jf.add("r2", "Jeopardy!", NOW - timedelta(hours=3), parent="f1")
        self.jf.writes.clear()
        self.run_pass()
        self.assertEqual("left", self.row("f1").state)
        self.assertNotIn("f1", {w[1] for w in self.jf.writes})


class WhileRecording(Base):
    """A recording in progress gets its picture within a minute or two
    (the live pass), a frame from the part written so far once there is
    enough, and its picture moves to the finished item (another id) at
    once; a frame or a title card is made again from the finished file."""

    GOOD = (_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200})
    END = NOW + timedelta(minutes=30)

    def live(self, now=NOW, **kw):
        kw.setdefault("grabber", lambda chunk: None)
        kw.setdefault("probe", lambda chunk, last: None)     # no timestamps: the clock since DateCreated
        return J.live_pass(self.db, self.jf, now=now, **kw)

    def show(self, minutes=30):
        self.jf.start("r1", "Jeopardy!", NOW, NOW + timedelta(minutes=minutes))

    def finish(self, new_id="m1", minutes=30):
        self.jf.finish("r1", minutes, NOW + timedelta(minutes=minutes), new_id=new_id)

    def test_a_game_gets_its_matchup_card_at_once_and_never_a_frame(self):
        self.jf.start("r1", "Canadiens at Blackhawks", NOW - timedelta(minutes=1), NOW + timedelta(hours=3))
        grab = mock.Mock(return_value=self.GOOD)
        out = self.live(grabber=grab)
        row = self.row("r1")
        self.assertEqual(("set", "matchup", 1), (row.state, row.source, row.while_recording))
        self.assertEqual(1, out["set"])
        self.assertEqual({("upload", "r1", "Primary"), ("upload", "r1", "Thumb")}, set(self.jf.writes))
        self.assertEqual((800, 1200), _size(self.jf.image("r1", "Primary")))
        self.assertEqual((1280, 720), _size(self.jf.image("r1", "Thumb")))
        for minutes in (10, 30, 60):
            self.live(now=NOW + timedelta(minutes=minutes), grabber=grab)
        grab.assert_not_called()
        self.assertEqual(2, len(self.jf.writes))

    def test_a_show_without_art_gets_the_title_card_then_a_frame(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1), grabber=lambda chunk: self.GOOD)
        row = self.row("r1")
        self.assertEqual(("title", 1), (row.source, row.while_recording))
        self.assertEqual("/config/data/livetv/recordings/Jeopardy!/Jeopardy!.ts", row.path)
        title_tags = self.jf.tags("r1")
        self.jf.file_reads.clear()
        self.live(now=NOW + timedelta(minutes=5), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.file_reads)          # tried again FRAME_RETRY after the title card
        self.live(now=NOW + timedelta(minutes=6), grabber=lambda chunk: self.GOOD)
        row = self.row("r1")
        self.assertEqual(("set", "frame", 1), (row.state, row.source, row.while_recording))
        self.assertNotEqual(title_tags, self.jf.tags("r1"))
        self.assertEqual((row.primary_tag, row.thumb_tag), (self.jf.tags("r1")["Primary"], self.jf.tags("r1")["Thumb"]))
        # 8 from 30 s in to 20 s before what is written (6 min = 50 MB); the two timestamp reads first
        starts = [s for _i, s, n in self.jf.file_reads if n == F.READ_BYTES]
        self.assertEqual(8, len(starts))
        self.assertTrue(all(50_000_000 * 29 // 360 <= s <= 50_000_000 * 340 // 360 for s in starts), starts)
        self.assertEqual([], self.jf.reads)                 # never Jellyfin's stream of a growing file

    def test_how_much_is_written_comes_from_the_timestamps(self):
        """DateCreated of a recording in progress is the NFO's local time
        (4 h off in Toronto): the file's first and last timestamps say 6 min."""
        from models.database import RecordingBooking, RecordingRule
        rule = RecordingRule(name="Montreal Canadiens", kind="team", league="nhl", team="mtl", mode="record")
        self.db.add(rule)
        self.db.commit()
        self.db.add(RecordingBooking(rule_id=rule.id, pool_key="n13", channel_name="TSN 2", start=NOW,
                                     stop=NOW + timedelta(hours=3), title="Live: NHL Hockey", state="recording",
                                     why="same time as “Canadiens vs. Blackhawks”", pre_padding_seconds=0,
                                     post_padding_seconds=0))
        self.db.commit()
        self.jf.start("r1", "Live: NHL Hockey", NOW - timedelta(hours=4), NOW + timedelta(hours=3))
        self.live(now=NOW + timedelta(minutes=6), probe=lambda chunk, last: 7200.0 + (360 if last else 0))
        # the teams come from the booking, matched by when it began (the title has none)
        self.assertEqual(("matchup", "NHL: Montreal Canadiens vs Chicago Blackhawks"),
                         (self.row("r1").source, self.row("r1").detail))

    def book(self, start, opponent, state):
        from models.database import RecordingBooking, RecordingRule
        rule = self.db.query(RecordingRule).first()
        if rule is None:
            rule = RecordingRule(name="Montreal Canadiens", kind="team", league="nhl", team="mtl", mode="record")
            self.db.add(rule)
            self.db.commit()
        self.db.add(RecordingBooking(rule_id=rule.id, pool_key="n13", channel_name="TSN 2", start=start,
                                     stop=start + timedelta(hours=3), title="Live: NHL Hockey", state=state,
                                     why=f"same time as “Canadiens vs. {opponent}”", pre_padding_seconds=900,
                                     post_padding_seconds=5400))
        self.db.commit()

    def test_the_first_card_names_both_teams_while_its_booking_still_says_booked(self):
        # the bookings are checked every few minutes: the first picture comes before
        self.book(NOW + timedelta(minutes=14), "Blackhawks", "booked")
        self.jf.start("r1", "Live: NHL Hockey", NOW - timedelta(minutes=1), NOW + timedelta(hours=5))
        self.live()
        self.assertEqual("NHL: Montreal Canadiens vs Chicago Blackhawks", self.row("r1").detail)

    def test_the_next_game_of_the_same_title_is_not_a_finished_ones(self):
        self.book(NOW + timedelta(minutes=20), "Blackhawks", "booked")
        self.assertIsNone(J._booking_of(self.db, "Live: NHL Hockey", NOW))
        # two at once, the first in its padding: each its own
        self.book(NOW - timedelta(hours=3), "Bruins", "recording")
        for began, team in ((NOW - timedelta(hours=3, minutes=15), "Bruins"), (NOW + timedelta(minutes=5), "Blackhawks")):
            self.assertIn(team, J._booking_of(self.db, "Live: NHL Hockey", began, live=True).why)

    def test_a_finished_one_is_its_own_booking_not_the_next_of_the_same_title(self):
        # a tournament day: each game's padding runs into the next one. Jellyfin
        # dates a finished recording to when it was closed, seconds around the end
        games = [("Bruins", 0), ("Blackhawks", 150), ("Rangers", 300)]
        for team, at in games:
            self.book(NOW + timedelta(minutes=at), team, "ended")
        for team, at in games:
            closed = NOW + timedelta(minutes=at) + timedelta(hours=4, minutes=30)
            for late in (-3, 0, 2, 200):
                with self.subTest(team=team, late=late):
                    self.assertIn(team, J._booking_of(self.db, "Live: NHL Hockey", closed + timedelta(seconds=late)).why)
            with self.subTest(team=team, dated="its beginning"):
                self.assertIn(team, J._booking_of(self.db, "Live: NHL Hockey",
                                                  NOW + timedelta(minutes=at - 15, seconds=2)).why)

    def test_shows_back_to_back_without_padding_the_one_that_was_closed(self):
        from models.database import RecordingBooking, RecordingRule
        rule = RecordingRule(name="News", kind="keywords", mode="record")
        self.db.add(rule)
        self.db.commit()
        for hour in range(3):
            self.db.add(RecordingBooking(rule_id=rule.id, pool_key="n13", channel_name="CP24", title="News", state="ended", why=f"h{hour}",
                                         start=NOW + timedelta(hours=hour), stop=NOW + timedelta(hours=hour + 1)))
        self.db.commit()
        for hour in range(3):
            for late in (-2, 1):
                self.assertEqual(f"h{hour}", J._booking_of(self.db, "News", NOW + timedelta(hours=hour + 1, seconds=late)).why)

    def test_a_renamed_recording_keeps_its_booking_by_its_files_name(self):
        self.book(NOW, "Blackhawks", "ended")
        closed, name = NOW + timedelta(hours=4, minutes=30), "Hockey night (2026-12-26)"
        for path in ("/recordings/Live  NHL Hockey/Live  NHL Hockey 2026_12_26_19_00_00.ts",
                     "/recordings/Live  NHL Hockey/Live  NHL Hockey 2026_12_26_19_00_00 - 1.ts",
                     "D:\\rec\\Live_ NHL Hockey 2026_12_26_19_00_00.ts"):
            with self.subTest(path=path):
                ctx = J.context(self.db, {"Name": name, "Path": path, "DateCreated": closed.isoformat() + "Z"})
                self.assertEqual((NOW, "TSN 2"), (ctx["start"], ctx["channel"]))
        for path in (None, "/recordings/Other show 2026_12_26_19_00_00.ts", "/recordings/NHL Hockey.ts"):
            self.assertIsNone(J._booking_of(self.db, name, closed, path=path))

    def test_the_frame_is_taken_again_every_fifteen_minutes(self):
        self.jf.start("r1", "Jeopardy!", NOW, NOW + timedelta(hours=1))
        grab = mock.Mock(return_value=self.GOOD)
        self.live(now=NOW + timedelta(minutes=6), grabber=grab)
        self.assertEqual("frame", self.row("r1").source)
        n = grab.call_count
        self.live(now=NOW + timedelta(minutes=10), grabber=grab)
        self.live(now=NOW + timedelta(minutes=20), grabber=grab)
        self.assertEqual(n, grab.call_count)
        tags = self.jf.tags("r1")
        self.live(now=NOW + timedelta(minutes=21), grabber=grab)
        self.assertEqual(2 * n, grab.call_count)
        self.assertNotEqual(tags, self.jf.tags("r1"))

    def guide(self, start, stop):
        from models.database import EPGProgram
        self.db.add(EPGProgram(channel_id="m4.x", title="Jeopardy!", start=start, stop=stop))
        self.db.commit()

    def test_never_a_frame_of_what_comes_on_after_it(self):
        # 30 min and 90 of padding: from minute 30 on the file holds the next programme
        self.guide(NOW, NOW + timedelta(minutes=30))
        self.jf.start("r1", "Jeopardy!", NOW, NOW + timedelta(hours=2))
        for minutes in (6, 21, 36, 51, 100):
            self.jf.file_reads.clear()
            self.live(now=NOW + timedelta(minutes=minutes), grabber=lambda chunk: self.GOOD)
            starts = [s for _i, s, n in self.jf.file_reads if n == F.READ_BYTES]
            self.assertEqual(8, len(starts), minutes)
            end = 50_000_000 * min(minutes, 30) // minutes      # the fake's file is 50 MB
            self.assertTrue(all(s < end for s in starts), (minutes, end, starts))
            self.assertEqual("frame", self.row("r1").source)

    def test_a_part_that_began_after_the_programme_keeps_the_title_card(self):
        from models.database import RecordingBooking
        self.db.add(RecordingBooking(pool_key="n13", channel_name="CTV", title="Jeopardy!", state="recording",
                                     start=NOW - timedelta(minutes=30), stop=NOW + timedelta(minutes=1),
                                     pre_padding_seconds=0, post_padding_seconds=3600))
        self.db.commit()
        self.jf.start("r1", "Jeopardy!", NOW, NOW + timedelta(hours=1))
        grab = mock.Mock(return_value=self.GOOD)
        for minutes in (6, 21, 40):
            self.live(now=NOW + timedelta(minutes=minutes), grabber=grab)
        grab.assert_not_called()
        self.assertEqual("title", self.row("r1").source)

    def test_no_usable_frame_keeps_the_title_card(self):
        self.jf.start("r1", "Jeopardy!", NOW, NOW + timedelta(hours=1))
        black = (_jpeg((0, 0, 0), noise=False), {"YAVG": 16, "YLOW": 16, "YHIGH": 16})
        self.live(now=NOW + timedelta(minutes=6), grabber=lambda chunk: black)
        row = self.row("r1")
        self.assertEqual("title", row.source)
        self.assertIn("black", row.detail)
        self.assertEqual(2, len(self.jf.writes))

    def test_tmdb_comes_before_a_frame(self):
        self.show()
        t = mock.Mock()
        t.search_series.return_value = {"title": "Jeopardy!", "backdrop_path": "/b.jpg", "poster_path": "/p.jpg"}

        def get(url, timeout=None):
            r = mock.Mock(content=_jpeg(size=(780, 1170) if "/w780/" in url else (1280, 720)), status_code=200)
            r.raise_for_status = lambda: None
            return r
        with mock.patch.object(J.requests, "get", side_effect=get):
            self.live(now=NOW + timedelta(minutes=1), make_tmdb=lambda: t)
        self.assertEqual("tmdb", self.row("r1").source)
        grab = mock.Mock(return_value=self.GOOD)
        self.live(now=NOW + timedelta(minutes=20), grabber=grab)
        grab.assert_not_called()

    def test_tmdb_is_made_only_when_a_picture_is_needed(self):
        make = mock.Mock(return_value=None)
        self.live(make_tmdb=make)
        self.jf.start("r1", "Canadiens at Blackhawks", NOW, NOW + timedelta(hours=3))
        self.live(make_tmdb=make)
        self.live(now=NOW + timedelta(minutes=1), make_tmdb=make)
        self.assertEqual(1, make.call_count)

    def test_nothing_recording_is_one_call(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.live()
        self.jf.gets.clear()
        self.live(now=NOW + timedelta(minutes=1))
        self.assertEqual(["/LiveTv/Recordings"], self.jf.gets)     # the administrator's id is kept
        self.assertIsNone(self.row("r1"))

    def test_only_recordings_in_the_recordings_library(self):
        self.show()
        self.jf.items["r1"]["Path"] = "/media/elsewhere/Jeopardy!.ts"
        self.live(now=NOW + timedelta(minutes=1))
        self.assertEqual([], self.jf.writes)

    def test_a_library_that_saves_pictures_next_to_the_media(self):
        self.jf.save_locally = True
        self.jf.start("r1", "Canadiens at Blackhawks", NOW, NOW + timedelta(hours=3))
        self.live(now=NOW + timedelta(minutes=1))
        self.assertEqual([], self.jf.writes)

    def test_off(self):
        from models.database import set_setting
        set_setting(self.db, J.SETTING, "false")
        self.jf.start("r1", "Canadiens at Blackhawks", NOW, NOW + timedelta(hours=3))
        self.live(now=NOW + timedelta(minutes=1))
        self.assertEqual([], self.jf.writes)
        # and off removes the ones set while recording
        set_setting(self.db, J.SETTING, "true")
        self.live(now=NOW + timedelta(minutes=2))
        set_setting(self.db, J.SETTING, "false")
        self.run_pass(now=NOW + timedelta(minutes=3))
        self.assertEqual({}, self.jf.tags("r1"))
        self.assertIsNone(self.row("r1"))

    def test_a_picture_it_had_at_the_start_is_never_touched(self):
        self.show()
        self.jf.put("r1", "Primary", "jellyfin")
        self.live(now=NOW + timedelta(minutes=1))
        self.assertEqual("theirs", self.row("r1").state)
        self.live(now=NOW + timedelta(minutes=20), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.writes)

    def test_a_picture_a_person_set_while_recording_stays(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        self.jf.writes.clear()
        self.jf.put("r1", "Thumb", "person")
        self.live(now=NOW + timedelta(minutes=7), grabber=lambda chunk: self.GOOD)
        self.assertEqual(("left", None), (self.row("r1").state, self.row("r1").while_recording))
        self.live(now=NOW + timedelta(minutes=25), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.writes)
        self.assertEqual("person", self.jf.images[("r1", "Thumb")][2])

    def test_the_pass_for_finished_recordings_leaves_it_while_it_records(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        self.jf.writes.clear()
        out = self.run_pass(now=NOW + timedelta(minutes=20), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.writes)
        self.assertEqual(0, out["finished"])
        self.assertEqual(1, self.row("r1").while_recording)    # not dropped although not in the library listing

    def test_finished_its_picture_moves_to_the_new_item_at_once(self):
        self.jf.start("r1", "Canadiens at Blackhawks", NOW, NOW + timedelta(hours=3))
        self.live(now=NOW + timedelta(minutes=1))
        wide = self.jf.image("r1", "Thumb")
        self.jf.finish("r1", 180, NOW + timedelta(hours=3), new_id="m1")
        self.jf.writes.clear()
        out = self.live(now=NOW + timedelta(hours=3, minutes=1))
        self.assertEqual(1, out["moved"])
        self.assertEqual({("upload", "m1", "Primary"), ("upload", "m1", "Thumb")}, set(self.jf.writes))
        self.assertEqual(wide, self.jf.image("m1", "Thumb"))
        self.assertIsNone(self.row("r1"))
        row = self.row("m1")
        self.assertEqual(("set", "matchup", None), (row.state, row.source, row.while_recording))
        self.assertEqual((row.primary_tag, row.thumb_tag), (self.jf.tags("m1")["Primary"], self.jf.tags("m1")["Thumb"]))
        # final: no more pictures, and the copy kept on disk is gone
        self.jf.writes.clear()
        self.run_pass(now=NOW + timedelta(hours=8))
        self.live(now=NOW + timedelta(hours=8))
        self.assertEqual([], self.jf.writes)
        self.assertEqual((None, None), J._kept(row))

    def test_the_new_item_may_come_later(self):
        self.jf.start("r1", "Canadiens at Blackhawks", NOW, NOW + timedelta(hours=3))
        self.live(now=NOW + timedelta(minutes=1))
        item = self.jf.items.pop("r1")
        self.jf.recording.discard("r1")
        self.live(now=NOW + timedelta(hours=3, minutes=1))
        self.run_pass(now=NOW + timedelta(hours=3, minutes=2))     # not dropped as gone
        self.assertEqual(1, self.row("r1").while_recording)
        self.jf.items["r1"] = item
        self.jf.finish("r1", 180, NOW + timedelta(hours=3), new_id="m1")
        self.live(now=NOW + timedelta(hours=3, minutes=3))
        self.assertEqual("set", self.row("m1").state)

    def test_no_new_item_at_all(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        del self.jf.items["r1"]
        self.jf.recording.clear()
        for i in range(J.FOLLOW_CHECKS):
            self.live(now=NOW + timedelta(minutes=31 + i))
        self.assertIsNone(self.row("r1"))

    def test_finished_a_frame_is_made_again_from_the_whole_recording(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=6), grabber=lambda chunk: self.GOOD)
        self.assertEqual("frame", self.row("r1").source)
        self.finish()
        self.jf.writes.clear()
        self.live(now=self.END + timedelta(minutes=1))
        row = self.row("m1")
        self.assertEqual(("frame", 2), (row.source, row.while_recording))
        self.assertEqual({("upload", "m1", "Primary"), ("upload", "m1", "Thumb")}, set(self.jf.writes))
        self.jf.writes.clear()
        # the finished pass: when DateCreated (the end) + its length + SETTLE has passed
        self.run_pass(now=self.END + timedelta(minutes=35), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.writes)
        out = self.run_pass(now=self.END + timedelta(minutes=41), grabber=lambda chunk: self.GOOD)
        row = self.row("m1")
        self.assertEqual(1, out["finished"])
        self.assertEqual(("set", "frame", None), (row.state, row.source, row.while_recording))
        self.assertEqual(3, len(self.jf.reads))             # 30/50/70 % of the finished file
        self.assertEqual({("upload", "m1", "Primary"), ("upload", "m1", "Thumb")}, set(self.jf.writes))
        self.assertEqual((row.primary_tag, row.thumb_tag), (self.jf.tags("m1")["Primary"], self.jf.tags("m1")["Thumb"]))
        self.jf.writes.clear()
        self.run_pass(now=NOW + timedelta(hours=5), grabber=lambda chunk: self.GOOD)
        self.live(now=NOW + timedelta(hours=5))
        self.assertEqual([], self.jf.writes)

    def test_finished_in_place(self):
        """A Jellyfin that keeps the item: the same, without moving."""
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        self.finish(new_id=None)
        self.jf.writes.clear()
        self.live(now=self.END + timedelta(minutes=1))
        self.assertEqual([], self.jf.writes)
        self.assertEqual(("title", 2), (self.row("r1").source, self.row("r1").while_recording))
        self.run_pass(now=self.END + timedelta(minutes=41), grabber=lambda chunk: self.GOOD)
        self.assertEqual(("frame", None), (self.row("r1").source, self.row("r1").while_recording))

    def test_finished_while_another_records_the_frame_waits(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        self.finish()
        self.live(now=self.END + timedelta(minutes=1))
        self.jf.start("r2", "Wheel of Fortune", self.END, self.END + timedelta(hours=1))
        self.jf.writes.clear()
        grab = mock.Mock(return_value=self.GOOD)
        out = self.run_pass(now=self.END + timedelta(minutes=41), grabber=grab)
        self.assertEqual(1, out["waiting"])
        self.assertNotIn("m1", {w[1] for w in self.jf.writes})
        self.assertEqual(("title", 2), (self.row("m1").source, self.row("m1").while_recording))
        self.jf.finish("r2", 60, self.END + timedelta(hours=1), new_id="m2")
        self.run_pass(now=self.END + timedelta(hours=3), grabber=grab)
        self.assertEqual(("frame", None), (self.row("m1").source, self.row("m1").while_recording))

    def test_the_new_item_with_a_picture_of_its_own(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        self.finish()
        self.jf.put("m1", "Primary", "jellyfin")
        self.jf.writes.clear()
        self.live(now=self.END + timedelta(minutes=1))
        self.run_pass(now=self.END + timedelta(hours=2), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.writes)
        self.assertIsNone(self.row("r1"))
        self.assertEqual("theirs", self.row("m1").state)

    def test_a_person_changed_it_after_it_finished(self):
        self.show()
        self.live(now=NOW + timedelta(minutes=1))
        self.finish()
        self.live(now=self.END + timedelta(minutes=1))
        self.jf.put("m1", "Primary", "person")
        self.jf.writes.clear()
        self.run_pass(now=self.END + timedelta(hours=2), grabber=lambda chunk: self.GOOD)
        self.assertEqual([], self.jf.writes)
        self.assertEqual("left", self.row("m1").state)


def _noisy(seed, logo=True, size=(640, 360)) -> bytes:
    """A busy picture (different for every seed), with a station logo in the top-left corner."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", size, (60, 90, 60))
    d = ImageDraw.Draw(img)
    rnd = random.Random(seed)
    for _ in range(150):
        x, y = rnd.randrange(size[0]), rnd.randrange(size[1])
        d.rectangle([x, y, x + 12, y + 12], fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    if logo:
        d.rectangle([24, 14, 120, 54], fill=(250, 250, 250), outline=(0, 0, 0), width=4)
        d.rectangle([44, 24, 100, 44], fill=(10, 10, 160))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=92)
    return out.getvalue()


class AdLooking(unittest.TestCase):
    """The cheap signals of the ad-breaks research: silence and a missing
    station logo put a frame after any that has neither."""

    def test_live_offsets(self):
        at = F.live_offsets(600)
        self.assertEqual((8, 580.0, 30.0), (len(at), at[0], at[-1]))
        at = F.live_offsets(3 * 3600)                      # three hours in: the last 14 minutes
        self.assertEqual((3 * 3600 - 20, 3 * 3600 - 20 - 14 * 60), (at[0], at[-1]))
        self.assertTrue(all(x >= 150 for x in F.live_offsets(400, pre_padding=120)))   # inside the programme
        self.assertEqual([], F.live_offsets(40))

    def test_a_frame_without_the_logo_the_others_share(self):
        frames = [F.Frame(_noisy(i, logo=i != 2), 5.0, i) for i in range(4)]
        self.assertEqual([False, False, True, False], F.logo_missing(frames))

    def test_no_logo_anywhere_says_nothing(self):
        frames = [F.Frame(_noisy(i, logo=False), 5.0, i) for i in range(4)]
        self.assertEqual([False] * 4, F.logo_missing(frames))
        self.assertEqual([False, False], F.logo_missing(frames[:2]))   # too few to tell

    def test_an_ad_loses_to_a_less_detailed_frame(self):
        pics = iter([(_noisy(1, logo=False), {"YAVG": 100, "YLOW": 20, "YHIGH": 200}),
                     (_noisy(2), {"YAVG": 100, "YLOW": 20, "YHIGH": 200}),
                     (_noisy(3), {"YAVG": 100, "YLOW": 20, "YHIGH": 200})])
        details = {}
        real = F.detail_of
        with mock.patch.object(F, "detail_of", side_effect=lambda j: details.setdefault(j, real(j) + (50 if j == _noisy(1, logo=False) else 0))):
            best, notes = F.best_frame(lambda s, n: b"x", 1000, 100.0, [10, 50, 90], grabber=lambda c: next(pics))
        self.assertEqual(50, best.seconds)
        self.assertIn("no station logo", notes[0])

    def test_a_silent_frame_comes_after_one_with_sound(self):
        pics = iter([(_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200, "VOLUME": -91.0}),
                     (_noisy(2), {"YAVG": 100, "YLOW": 20, "YHIGH": 200, "VOLUME": -22.0})])
        best, notes = F.best_frame(lambda s, n: b"x", 1000, 100.0, [10, 50], grabber=lambda c: next(pics))
        self.assertEqual(50, best.seconds)
        self.assertIn("silent", notes[0])
        # all silent (a programme with no sound): still the most detailed
        pics = iter([(_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200, "VOLUME": -91.0})])
        best, _notes = F.best_frame(lambda s, n: b"x", 1000, 100.0, [10], grabber=lambda c: next(pics))
        self.assertIsNotNone(best)

    def test_the_volume_of_a_piece(self):
        for stderr, want in ((b"[Parsed_volumedetect_0] mean_volume: -63.2 dB\n", -63.2),
                             (b"mean_volume: -inf dB", -200.0), (b"", None)):
            with mock.patch.object(F.subprocess, "run", return_value=mock.Mock(returncode=0, stderr=stderr)) as run:
                self.assertEqual(want, F._volume(b"ts", 5))
            self.assertIs(F._lowest_priority, run.call_args.kwargs["preexec_fn"])


class NeverReplaces(unittest.TestCase):
    """Over random sequences of people, Jellyfin and Tentacle acting on the
    same recordings: Tentacle never writes over a picture it didn't set,
    never sets again a picture a person changed or removed, and off removes
    only its own."""

    def test_random_sequences(self):
        from models.database import set_setting
        env = mock.patch.dict("os.environ", {"DATA_DIR": temp_dir(self)})   # the pictures kept while recording
        env.start()
        self.addCleanup(env.stop)
        for seed in range(60):
            rnd = random.Random(seed)
            db = _db()
            jf = FakeJellyfin()
            touched = set()      # items whose picture a person or Jellyfin changed after Tentacle set it
            seen_ours = set()
            ids = []
            now = NOW
            good = (_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200})
            for step in range(40):
                op = rnd.choice(["add", "pass", "pass", "person_set", "person_remove", "grab", "off", "on",
                                 "record", "live", "live", "finish"])
                if op in ("add", "record") or not ids:
                    iid = f"r{len(ids)}"
                    name = rnd.choice(["Canadiens at Blackhawks", "Jeopardy!", "Live: NHL Hockey"])
                    if op == "record":
                        jf.start(iid, f"{name} {iid}", now - timedelta(minutes=rnd.randint(0, 30)),
                                 now + timedelta(hours=1))
                    else:
                        jf.add(iid, name, now - timedelta(hours=rnd.randint(2, 30)))
                    ids.append(iid)
                    continue
                if op == "finish":
                    if jf.recording:
                        old = rnd.choice(sorted(jf.recording))
                        new = f"m{old}" if rnd.random() < 0.8 else None
                        jf.finish(old, rnd.randint(20, 90), now, new_id=new)
                        if new:
                            ids.append(new)
                    continue
                iid = rnd.choice(ids)
                kind = rnd.choice(["Primary", "Thumb"])
                if op in ("person_set", "person_remove", "grab"):
                    had = {k: jf.images.get((iid, k)) for k in ("Primary", "Thumb")}
                    if op == "person_set":
                        jf.put(iid, kind, "person")
                    elif op == "person_remove":
                        jf.images.pop((iid, kind), None)
                    elif not jf.tags(iid):
                        jf.put(iid, "Primary", "jellyfin")
                    now_ = {k: jf.images.get((iid, k)) for k in ("Primary", "Thumb")}
                    if now_ != had and any(v and v[2] == "tentacle" for v in had.values()):
                        touched.add(iid)    # a picture Tentacle set was changed or removed
                    continue
                if op in ("off", "on"):
                    set_setting(db, J.SETTING, "false" if op == "off" else "true")
                before = {k: v for k, v in jf.images.items()}
                start = len(jf.writes)
                grabber = (lambda chunk: good) if rnd.random() < 0.5 else (lambda chunk: None)
                if op == "live":
                    J.live_pass(db, jf, now=now, grabber=grabber, probe=lambda chunk, last: None)
                else:
                    J.run_pass(db, jf, now=now, grabber=grabber)
                for action, wid, wkind in jf.writes[start:]:
                    prior = before.get((wid, wkind))
                    if action == "remove":
                        self.assertEqual("tentacle", prior and prior[2], f"seed {seed}: removed {wid} {wkind}")
                    else:
                        others = [v for (i, k), v in before.items() if i == wid and v[2] != "tentacle"]
                        self.assertEqual([], others, f"seed {seed}: wrote over {wid}'s picture")
                        self.assertNotIn(wid, touched, f"seed {seed}: set {wid} again after a person changed it")
                        seen_ours.add(wid)
                now += timedelta(minutes=10)
            db.close()
        self.assertTrue(seen_ours)


if __name__ == "__main__":
    unittest.main()


# ── A game's picture never gives away the score (#1148) ─────────────────────

class ScoreSafe(unittest.TestCase):
    """Games no card is drawn for: the guide says sport and the title names
    two sides or a competition."""

    def safe(self, title, category="Sports", genres=None, sub_title=""):
        s = W.identify(title, sub_title, "", "", category, genres)
        return W.could_show_score(s, title, sub_title, category, genres)

    def test_two_sides_or_a_competition_in_a_sport(self):
        for title in ("Ferencváros - Újpest", "Ferencvaros vs Ujpest", "Hapoel Holon at Bnei Herzliya",
                      "Partizan@Zvezda", "EuroCup Basketball", "Coupe de France: 8e de finale",
                      "Copa del Rey", "Live: Liga Portugal", "Australian Open: Men's Final",
                      "AHL Hockey", "Live  Hungarian Cup 2026_10_23_20_00_00", "Live: PGA Tour Golf",
                      "ATP Tennis: Brisbane", "UFC Fight Night"):
            with self.subTest(title=title):
                self.assertTrue(self.safe(title))

    def test_jellyfin_genres_say_sport_too(self):
        self.assertTrue(self.safe("Ferencváros - Újpest", category="", genres=["Sports"]))
        self.assertTrue(self.safe("Ferencváros - Újpest", category="Soccer"))

    def test_an_episode_is_no_game_because_its_show_is_written_in_capitals(self):
        for title in ("NCIS: Los Angeles - Pilot", "NCIS: Los Angeles - Hail Mary", "NOVA: Volcano - The Big One",
                      "CSI: Vegas - Pilot", "FBI: Most Wanted - Reveal", "WWII: Battle at Midway",
                      "PBS NewsHour: Night at the Museum", "SWAT: Us vs. Them", "AVP: Alien vs. Predator",
                      "A Perfect Match: Us vs. Them", "Beast Games: Home - Away",
                      "The Hunger Games: Mockingjay - Part 1", "UFC: The Story - Part 2"):
            with self.subTest(title=title):
                self.assertFalse(self.safe(title, category="", genres=[]))
        for title in ("BNXT League: Oostende - Leuven", "KHL: SKA - CSKA", "2026 LKL: Rytas - Lietkabelis",
                      "PWHL: Ottawa Charge at Montreal Victoire", "Hungarian Cup Final: Ferencváros v Újpest"):
            with self.subTest(title=title):
                self.assertTrue(self.safe(title, category="", genres=[]))

    def test_a_guide_without_categories(self):
        # Then the title has to say it: a competition or a sport, then two sides
        for title in ("LKL: Rytas Vilnius - Lietkabelis Panevėžys", "LKL čempionatas. Rytas – Lietkabelis",
                      "Live  LKL  Rytas - Lietkabelis 2026_12_26_16_30_00", "Hungarian Cup: Ferencváros vs Újpest",
                      "Basketball: Hapoel Holon - Bnei Herzliya", "BNXT League. Oostende - Leiden"):
            with self.subTest(title=title):
                self.assertTrue(self.safe(title, category=""))
                self.assertFalse(self.safe(title, category="Documentary"))
        for title in ("Mission: Impossible - Fallout", "Star Wars: Episode IV - A New Hope", "Ferencváros - Újpest",
                      "Law & Order", "LKL: Season Preview - Part One", "LKL Magazine: Rytas - Lietkabelis",
                      "Planet Earth: From Pole to Pole", "NCIS: Los Angeles", "Hungarian Cup"):
            with self.subTest(title=title):
                self.assertFalse(self.safe(title, category=""))

    def test_a_sub_title_naming_the_sides(self):
        self.assertTrue(self.safe("Live: Basketball", sub_title="Hapoel Holon vs Bnei Herzliya"))

    def test_talk_shows_news_and_other_programmes_keep_their_frames(self):
        for title, category in (("SportsCentre", "Sports"), ("Hockey Talk", "Sports"),
                                ("Ferencváros - Újpest", "Talk"), ("Ferencváros - Újpest", ""),
                                ("Jeopardy!", "Game show"), ("Fight Club", "Movie"),
                                ("Ferencváros - Újpest", "Sports talk"), ("Cup Final Preview", "Sports"),
                                ("Match of the Day", "Sports"), ("The Fan Show", "Sports")):
            with self.subTest(title=title, category=category):
                self.assertFalse(self.safe(title, category))

    def test_games_with_cards_are_not_its_business(self):
        s = W.identify("Canadiens at Blackhawks", category="Sports")
        self.assertEqual("game", s.kind)
        self.assertFalse(W.could_show_score(s, "Canadiens at Blackhawks", "", "Sports"))


class ScoreSafePictures(Base):
    GOOD = (_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200})

    def guide(self, title, start, category="Sports"):
        from models.database import EPGProgram
        self.db.add(EPGProgram(channel_id=f"m4.{title}", title=title, start=start, stop=start + timedelta(hours=2),
                               category=category))
        self.db.commit()

    def live(self, now, **kw):
        return J.live_pass(self.db, self.jf, now=now, probe=lambda chunk, last: None, **kw)

    def test_a_finished_game_gets_the_title_card_and_the_file_is_never_read(self):
        start = NOW - timedelta(hours=3)
        self.guide("Ferencváros - Újpest", start)
        self.jf.add("r1", "Ferencváros - Újpest", start, minutes=120)
        grab = mock.Mock(return_value=self.GOOD)
        self.run_pass(grabber=grab)
        row = self.row("r1")
        self.assertEqual(("set", "title", J.NO_FRAME), (row.state, row.source, row.detail))
        grab.assert_not_called()
        self.assertEqual([], self.jf.reads)
        self.assertEqual((800, 1200), _size(self.jf.image("r1", "Primary")))

    def test_a_finished_game_without_a_category_too(self):
        start = NOW - timedelta(hours=3)
        self.guide("LKL: Rytas - Lietkabelis", start, category=None)
        self.jf.add("r1", "LKL: Rytas - Lietkabelis", start, minutes=120)
        grab = mock.Mock(return_value=self.GOOD)
        self.run_pass(grabber=grab)
        row = self.row("r1")
        self.assertEqual(("set", "title", J.NO_FRAME), (row.state, row.source, row.detail))
        grab.assert_not_called()

    def test_a_talk_show_on_a_sports_channel_keeps_its_frame(self):
        start = NOW - timedelta(hours=3)
        self.guide("Hockey Talk", start)
        self.jf.add("r1", "Hockey Talk", start, minutes=60)
        self.run_pass(grabber=lambda chunk: self.GOOD)
        self.assertEqual("frame", self.row("r1").source)

    def test_while_it_records_never_a_frame(self):
        self.guide("Ferencváros - Újpest", NOW)
        self.jf.start("r1", "Ferencváros - Újpest", NOW, NOW + timedelta(hours=2))
        grab = mock.Mock(return_value=self.GOOD)
        for minutes in (1, 6, 12, 30, 60):
            self.live(NOW + timedelta(minutes=minutes), grabber=grab)
        row = self.row("r1")
        self.assertEqual(("set", "title", 1), (row.state, row.source, row.while_recording))
        grab.assert_not_called()
        # only the first picture's two timestamp reads, never a frame's
        self.assertEqual([F.PTS_BYTES] * 2, [n for _i, _s, n in self.jf.file_reads])
        self.assertEqual(2, len(self.jf.writes))
        # finished: the title card again, still no frame
        self.jf.finish("r1", 120, NOW + timedelta(hours=2), new_id="m1")
        self.live(NOW + timedelta(hours=2, minutes=1), grabber=grab)
        self.run_pass(now=NOW + timedelta(hours=3), grabber=grab)
        self.assertEqual("title", self.row("m1").source)
        grab.assert_not_called()

    def test_a_frame_taken_before_the_guide_said_game_is_replaced(self):
        self.jf.start("r1", "Ferencváros - Újpest", NOW, NOW + timedelta(hours=2))
        self.live(NOW + timedelta(minutes=6), grabber=lambda chunk: self.GOOD)
        self.assertEqual("frame", self.row("r1").source)
        self.guide("Ferencváros - Újpest", NOW)
        self.live(NOW + timedelta(minutes=21), grabber=lambda chunk: self.GOOD)
        row = self.row("r1")
        self.assertEqual(("title", J.NO_FRAME), (row.source, row.detail))
        self.assertEqual((row.primary_tag, row.thumb_tag), (self.jf.tags("r1")["Primary"], self.jf.tags("r1")["Thumb"]))

    def frame_before(self, iid="r1", title="Ferencváros - Újpest"):
        """A finished recording whose frame Tentacle set before #1148."""
        from models.database import RecordingArtwork
        start = NOW - timedelta(days=1)
        self.jf.add(iid, title, start, minutes=120)
        self.jf.upload(iid, "Primary", _jpeg())
        self.jf.upload(iid, "Thumb", _jpeg())
        tags = self.jf.tags(iid)
        self.db.add(RecordingArtwork(item_id=iid, kind="recording", name=title, state="set", source="frame",
                                     primary_tag=tags["Primary"], thumb_tag=tags["Thumb"], primary_shape=J.POSTER,
                                     attempts=0))
        self.db.commit()
        self.jf.writes.clear()
        return start

    def test_older_frames_of_games_become_title_cards(self):
        self.guide("Ferencváros - Újpest", self.frame_before())
        out = self.run_pass()
        self.assertEqual(1, out["games"])
        self.assertEqual(("set", "title"), (self.row("r1").state, self.row("r1").source))
        self.assertEqual({("upload", "r1", "Primary"), ("upload", "r1", "Thumb")}, set(self.jf.writes))
        self.jf.writes.clear()
        self.run_pass()
        self.assertEqual([], self.jf.writes)

    def test_older_frames_of_other_programmes_and_chosen_pictures_stay(self):
        self.guide("Hockey Talk", self.frame_before(title="Hockey Talk"))
        self.guide("Ferencváros - Újpest", self.frame_before(iid="r2"))
        self.jf.put("r2", "Primary", "person")       # a person chose its picture
        out = self.run_pass()
        self.assertEqual(0, out["games"])
        self.assertEqual("frame", self.row("r1").source)
        self.assertEqual("left", self.row("r2").state)
        self.assertNotIn(("upload", "r2", "Primary"), self.jf.writes)


def _png(size=(500, 200)) -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGBA", size, (255, 255, 255, 0)).save(out, "PNG")
    return out.getvalue()


class BackdropAndLogo(Base):
    """#905: a recording's details page gets a background (Backdrop) and,
    on a TMDB match, the title's logo, under the same rules as its two
    pictures: only where there's none, never over a person's, never again
    once a person changed or removed it, removed (only Tentacle's) when off."""

    GOOD = (_jpeg(), {"YAVG": 100, "YLOW": 20, "YHIGH": 200})

    def tmdb(self, found):
        """TMDB answering `found`, picked in the household's language of the
        moment (a test's _art_language) unless it says otherwise."""
        def search(title, year=None, strict=False):
            if found and "art_lang" not in found and isinstance(J._art_language, mock.Mock):
                return dict(found, art_lang=J._art_language(None))
            return found
        t = mock.Mock()
        t.search_series.side_effect = search
        t.search_movie.side_effect = search
        return t

    def tmdb_get(self, logo=None):
        def get(url, timeout=None):
            if "/w500/" in url:
                data = logo if logo is not None else _png()
            else:
                data = _jpeg(size=(780, 1170) if "/w780/" in url else (1280, 720))
            r = mock.Mock(content=data, status_code=200)
            r.raise_for_status = lambda: None
            return r
        return get

    FOUND = {"title": "Jeopardy!", "backdrop_path": "/b.jpg", "poster_path": "/p.jpg", "logo_path": "/l.png"}

    def tmdb_pass(self, found=None, logo=None):
        with mock.patch.object(J.requests, "get", side_effect=self.tmdb_get(logo)) as get:
            out = self.run_pass(tmdb=self.tmdb(found or self.FOUND))
        return out, [c.args[0] for c in get.call_args_list]

    def backdrop(self, iid):
        kept = self.jf.backdrops.get(iid) or []
        return kept[0] if kept else None

    def test_a_game_gets_its_card_as_the_background_in_the_same_pass(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4), minutes=180)
        self.run_pass()
        row = self.row("r1")
        self.assertEqual(("matchup", "set"), (row.source, row.backdrop_state))
        self.assertEqual(self.jf.image("r1", "Thumb"), self.jf.image("r1", "Backdrop"))
        self.assertEqual(self.backdrop("r1")[0], row.backdrop_tag)
        self.assertEqual([("upload", "r1", "Backdrop")], self.jf.extra_writes)   # no logo for a game
        self.jf.extra_writes.clear()
        self.run_pass()
        self.assertEqual([], self.jf.extra_writes)        # nothing again

    def test_a_tmdb_match_gets_the_backdrop_and_its_logo(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        _out, urls = self.tmdb_pass()
        row = self.row("r1")
        self.assertEqual(("tmdb", "set", "set"), (row.source, row.backdrop_state, row.logo_state))
        self.assertEqual({("upload", "r1", "Backdrop"), ("upload", "r1", "Logo")}, set(self.jf.extra_writes))
        self.assertEqual((1280, 720), _size(self.jf.image("r1", "Backdrop")))
        self.assertIn("https://image.tmdb.org/t/p/w500/l.png", urls)
        self.assertEqual("image/png", self.jf.types[("r1", "Logo")])
        self.assertTrue(self.jf.image("r1", "Logo").startswith(b"\x89PNG"))
        self.assertEqual(self.jf.images[("r1", "Logo")][0], row.logo_tag)

    def test_a_tmdb_match_without_a_logo_gets_the_backdrop_only_and_tmdb_is_not_asked_again(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.tmdb_pass(dict(self.FOUND, logo_path=None))
        self.assertEqual([("upload", "r1", "Backdrop")], self.jf.extra_writes)
        self.assertEqual("none", self.row("r1").logo_state)
        tmdb = self.tmdb(self.FOUND)
        self.run_pass(tmdb=tmdb)
        tmdb.search_series.assert_not_called()
        tmdb.search_movie.assert_not_called()

    def test_a_logo_that_isnt_a_picture_is_not_set(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.tmdb_pass(logo=b"<html>not a picture</html>")
        self.assertNotIn(("r1", "Logo"), self.jf.images)
        self.assertEqual("set", self.row("r1").backdrop_state)

    def test_the_guides_picture_and_a_frame_become_the_background(self):
        self.jf.add("r1", "Hockey Talk", NOW - timedelta(hours=3))
        self.run_pass(grabber=lambda chunk: self.GOOD)
        self.assertEqual("frame", self.row("r1").source)
        self.assertEqual(self.jf.image("r1", "Thumb"), self.jf.image("r1", "Backdrop"))
        self.assertNotIn(("r1", "Logo"), self.jf.images)

    def test_a_title_card_gets_no_background(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.run_pass()
        self.assertEqual("title", self.row("r1").source)
        self.assertEqual([], self.jf.extra_writes)
        self.assertIsNone(self.row("r1").backdrop_state)

    def test_a_background_someone_else_set_is_never_touched(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.jf.put("r1", "Backdrop", "person")
        self.run_pass()
        self.assertEqual("set", self.row("r1").state)          # its two pictures still come
        self.assertEqual("theirs", self.row("r1").backdrop_state)
        self.assertEqual("person", self.backdrop("r1")[2])
        self.assertEqual([], self.jf.extra_writes)

    def test_a_logo_someone_else_set_is_never_touched(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.jf.put("r1", "Logo", "person")
        self.tmdb_pass()
        self.assertEqual("theirs", self.row("r1").logo_state)
        self.assertEqual("person", self.jf.images[("r1", "Logo")][2])

    def test_a_background_a_person_removed_or_changed_is_left(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.jf.add("r2", "Penguins at Maple Leafs", NOW - timedelta(hours=5))
        self.run_pass()
        self.jf.remove("r1", "Backdrop")
        self.jf.remove("r2", "Backdrop")                  # a person chose another one
        self.jf.put("r2", "Backdrop", "person")
        self.jf.extra_writes.clear()
        self.run_pass()
        self.assertEqual(("left", "left"), (self.row("r1").backdrop_state, self.row("r2").backdrop_state))
        self.assertEqual([], self.jf.extra_writes)
        self.run_pass()
        self.assertEqual([], self.jf.extra_writes)

    def test_the_background_follows_a_new_picture_while_it_is_tentacles(self):
        # an older frame of a game becomes the title card (#1148): its copy as
        # the background could show the score too, so it goes
        from models.database import EPGProgram
        start = NOW - timedelta(hours=3)
        self.jf.add("r1", "Ferencváros - Újpest", start, minutes=120)
        self.run_pass(grabber=lambda chunk: self.GOOD)
        self.assertEqual(("frame", "set"), (self.row("r1").source, self.row("r1").backdrop_state))
        self.db.add(EPGProgram(channel_id="m4.x", title="Ferencváros - Újpest", start=start,
                               stop=start + timedelta(hours=2), category="Sports"))
        self.db.commit()
        self.jf.extra_writes.clear()
        self.run_pass()
        self.assertEqual("title", self.row("r1").source)
        self.assertEqual([("remove", "r1", "Backdrop")], self.jf.extra_writes)
        self.assertIsNone(self.backdrop("r1"))
        self.assertIsNone(self.row("r1").backdrop_state)

    def test_a_redrawn_card_is_the_new_background(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        row = self.row("r1")
        row.primary_shape = "poster"      # an older layout: drawn again
        self.db.commit()
        self.jf.extra_writes.clear()
        self.run_pass()
        self.assertEqual({("remove", "r1", "Backdrop"), ("upload", "r1", "Backdrop")}, set(self.jf.extra_writes))
        self.assertEqual(self.jf.image("r1", "Thumb"), self.jf.image("r1", "Backdrop"))
        self.assertEqual(self.row("r1").thumb_tag, self.row("r1").backdrop_from)

    def test_a_folder_gets_the_background_of_its_newest(self):
        self.jf.add("f1", "Live  NHL Hockey", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(days=2), parent="f1")
        self.jf.add("r2", "Penguins at Maple Leafs", NOW - timedelta(days=1), parent="f1")
        self.run_pass()
        self.assertEqual("set", self.row("f1").backdrop_state)
        self.assertEqual(self.jf.image("f1", "Thumb"), self.jf.image("f1", "Backdrop"))
        self.assertNotIn(("f1", "Logo"), self.jf.images)

    def test_a_folder_of_title_cards_gets_no_background(self):
        self.jf.add("f1", "Jeopardy!", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(days=2), parent="f1")
        self.run_pass()
        self.assertEqual("set", self.row("f1").state)
        self.assertIsNone(self.backdrop("f1"))

    def test_a_few_per_pass(self):
        for i in range(J.POSTERS_PER_PASS + 2):
            self.jf.add(f"r{i}", "Canadiens at Blackhawks", NOW - timedelta(hours=4 + i))
        for _ in range(3):
            self.run_pass(limit=100)
        self.jf.extra_writes.clear()
        from models.database import RecordingArtwork
        for row in self.db.query(RecordingArtwork).all():     # as before #905: no background yet
            self.jf.remove(row.item_id, "Backdrop")
            row.backdrop_tag = row.backdrop_state = row.backdrop_from = None
        self.db.commit()
        self.jf.extra_writes.clear()
        self.run_pass()
        self.assertEqual(J.POSTERS_PER_PASS, len(self.jf.extra_writes))
        self.run_pass()
        self.assertEqual(J.POSTERS_PER_PASS + 2, len(self.jf.extra_writes))

    def test_off_removes_only_tentacles_background_and_logo(self):
        from models.database import set_setting
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.jf.add("r2", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.tmdb_pass()
        self.jf.remove("r2", "Backdrop")
        self.jf.put("r2", "Backdrop", "person")          # someone chose r2's background
        self.jf.extra_writes.clear()
        set_setting(self.db, J.SETTING, "false")
        self.run_pass()
        self.assertEqual({("remove", "r1", "Backdrop"), ("remove", "r1", "Logo")}, set(self.jf.extra_writes))
        self.assertEqual("person", self.backdrop("r2")[2])

    def test_a_library_that_saves_pictures_next_to_the_media_gets_none(self):
        self.jf.save_locally = True
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.assertEqual([], self.jf.extra_writes)

    def test_a_second_background_someone_added_is_kept_and_ours_not_replaced(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.jf.put("r1", "Backdrop", "person")           # Jellyfin appends it: ours stays first
        self.row("r1").primary_shape = "poster"           # the card is drawn again
        self.db.commit()
        self.jf.extra_writes.clear()
        self.run_pass()
        self.assertEqual([], self.jf.extra_writes)
        self.assertEqual(["tentacle", "person"], [b[2] for b in self.jf.backdrops["r1"]])
        self.assertEqual(self.row("r1").thumb_tag, self.row("r1").backdrop_from)   # settled: not asked again
        from models.database import set_setting
        set_setting(self.db, J.SETTING, "false")
        self.run_pass()
        self.assertEqual(["person"], [b[2] for b in self.jf.backdrops["r1"]])     # only ours removed

    def test_a_failed_read_while_replacing_keeps_the_old_background(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.row("r1").primary_shape = "poster"
        self.db.commit()
        real = self.jf.image

        def image(iid, kind="Primary"):
            if kind == "Thumb" and self.jf.extra_writes == []:
                raise J.requests.Timeout("slow")
            return real(iid, kind)
        self.jf.extra_writes.clear()
        with mock.patch.object(self.jf, "image", side_effect=image):
            self.run_pass()
        self.assertEqual([], self.jf.extra_writes)        # nothing removed
        self.run_pass()
        self.assertEqual("set", self.row("r1").backdrop_state)
        self.assertEqual(self.jf.image("r1", "Thumb"), self.jf.image("r1", "Backdrop"))

    def test_a_failed_read_after_the_upload_is_still_ours(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        real = self.jf._view
        calls = {"n": 0}

        def view(iid):
            if self.jf.extra_writes and calls["n"] == 0:
                calls["n"] += 1
                raise J.requests.ConnectionError("dropped")
            return real(iid)
        with mock.patch.object(self.jf, "_view", side_effect=view):
            self.tmdb_pass()
        self.assertEqual("pending", self.row("r1").backdrop_state)
        self.tmdb_pass()
        self.tmdb_pass()
        row = self.row("r1")
        self.assertEqual(("set", "set"), (row.backdrop_state, row.logo_state))
        from models.database import set_setting
        set_setting(self.db, J.SETTING, "false")
        self.run_pass()
        self.assertIsNone(self.backdrop("r1"))
        self.assertNotIn(("r1", "Logo"), self.jf.images)

    def test_a_logo_not_downloaded_is_tried_again(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        get = self.tmdb_get()

        def flaky(url, timeout=None):
            if "/w500/" in url:
                raise J.requests.Timeout("TMDB busy")
            return get(url, timeout)
        with mock.patch.object(J.requests, "get", side_effect=flaky):
            self.run_pass(tmdb=self.tmdb(self.FOUND))
        self.assertIsNone(self.row("r1").logo_state)
        self.tmdb_pass()
        self.assertEqual("set", self.row("r1").logo_state)

    def test_the_logo_follows_the_artwork_language(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        with mock.patch.object(J, "_art_language", return_value="de"):
            self.tmdb_pass(dict(self.FOUND, logo_path=None))
            self.tmdb_pass()
            self.assertEqual("none", self.row("r1").logo_state)   # not asked again in German
        with mock.patch.object(J, "_art_language", return_value="en"):
            self.tmdb_pass()
            self.assertEqual(("set", "en"), (self.row("r1").logo_state, self.row("r1").logo_lang))
        with mock.patch.object(J, "_art_language", return_value="fr"):
            self.jf.extra_writes.clear()
            self.tmdb_pass()       # Tentacle's English logo goes ...
            self.tmdb_pass()       # ... and the French pick comes
        # the French one replaces it (one Logo per item), never removed before it is in hand
        self.assertEqual([("upload", "r1", "Logo")], self.jf.extra_writes)
        self.assertEqual("fr", self.row("r1").logo_lang)

    def test_a_card_that_cant_be_drawn_again_is_a_title_card_and_loses_its_background(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.row("r1").primary_shape = "poster"
        self.db.commit()
        with mock.patch.object(J, "_cards", return_value=None):
            self.run_pass()
        self.assertEqual("title", self.row("r1").source)
        self.assertIsNone(self.backdrop("r1"))

    def test_off_and_on_again_never_sets_a_background_a_person_removed(self):
        from models.database import set_setting
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.jf.remove("r1", "Backdrop")                  # a person removed only the background
        set_setting(self.db, J.SETTING, "false")
        self.run_pass()
        self.assertEqual({}, self.jf.tags("r1"))          # its two pictures went
        set_setting(self.db, J.SETTING, "true")
        self.jf.extra_writes.clear()
        self.run_pass()
        self.run_pass()
        self.assertEqual("set", self.row("r1").state)     # its two pictures came back
        self.assertEqual({"Primary", "Thumb"}, set(self.jf.tags("r1")))
        self.assertEqual("left", self.row("r1").backdrop_state)
        self.assertEqual([], self.jf.extra_writes)

    def test_a_language_that_isnt_known_yet_never_swaps_logos(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        with mock.patch.object(J, "_art_language", return_value="fr"):
            self.tmdb_pass()
        self.jf.extra_writes.clear()
        with mock.patch.object(J, "_art_language", return_value=None):   # Jellyfin not read yet
            self.tmdb_pass()
            self.tmdb_pass()
        self.assertEqual([], self.jf.extra_writes)
        self.assertEqual(("set", "fr"), (self.row("r1").logo_state, self.row("r1").logo_lang))

    def test_a_damaged_logo_is_tried_again_then_given_up(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        J._logo_misses.clear()
        self.tmdb_pass(logo=b"\x89PNG cut off")
        self.assertIsNone(self.row("r1").logo_state)
        self.tmdb_pass(logo=b"\x89PNG cut off")
        self.tmdb_pass(logo=b"\x89PNG cut off")
        self.assertEqual("none", self.row("r1").logo_state)

    def test_a_failed_upload_is_not_claimed(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        real = self.jf.upload

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Backdrop":
                e = J.requests.HTTPError("400")
                e.response = mock.Mock(status_code=400)    # refused: nothing saved
                raise e
            return real(iid, kind, data, content_type)
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.assertIsNone(self.row("r1").backdrop_state)
        self.jf.put("r1", "Backdrop", "person")           # meanwhile a person sets one
        self.run_pass()
        self.assertEqual("theirs", self.row("r1").backdrop_state)

    def test_a_folder_picture_set_while_off_is_never_overwritten(self):
        from models.database import set_setting
        self.jf.add("f1", "Live  NHL Hockey", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(days=2), parent="f1")
        self.jf.add("r2", "Penguins at Maple Leafs", NOW - timedelta(days=1), parent="f1")
        self.jf.put("f1", "Backdrop", "person")
        self.run_pass()
        self.assertEqual("theirs", self.row("f1").backdrop_state)
        set_setting(self.db, J.SETTING, "false")
        self.run_pass()
        self.assertEqual("off", self.row("f1").state)
        self.jf.put("f1", "Primary", "person")            # a person sets the folder's picture while off
        set_setting(self.db, J.SETTING, "true")
        self.jf.writes.clear()
        self.run_pass()
        self.assertEqual("theirs", self.row("f1").state)
        self.assertNotIn("f1", {w[1] for w in self.jf.writes})
        self.assertEqual("person", self.jf.images[("f1", "Primary")][2])

    def test_a_logo_picked_before_the_language_was_known_is_picked_again_once(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        with mock.patch.object(J, "_art_language", return_value=None):
            self.tmdb_pass()
        self.assertEqual(("set", None), (self.row("r1").logo_state, self.row("r1").logo_lang))
        with mock.patch.object(J, "_art_language", return_value="de"):
            self.tmdb_pass()
            self.tmdb_pass()
            self.jf.extra_writes.clear()
            self.tmdb_pass()
        self.assertEqual(("set", "de"), (self.row("r1").logo_state, self.row("r1").logo_lang))
        self.assertEqual([], self.jf.extra_writes)

    def test_tmdb_down_is_asked_once_a_pass(self):
        for i in range(5):
            self.jf.add(f"r{i}", "Jeopardy!", NOW - timedelta(hours=3 + i))
        for _ in range(3):
            self.tmdb_pass(dict(self.FOUND, logo_path=None))
        from models.database import RecordingArtwork
        for row in self.db.query(RecordingArtwork).all():
            row.logo_state = None
        self.db.commit()
        tmdb = mock.Mock()               # TMDB doesn't answer now
        tmdb.search_series.side_effect = TMDBConnectionError("down")
        tmdb.search_movie.side_effect = TMDBConnectionError("down")
        self.run_pass(tmdb=tmdb)
        self.assertEqual(1, tmdb.search_series.call_count)    # one recording asked, not five

    def test_an_upload_whose_answer_is_lost_is_still_ours(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        real = self.jf.upload

        def upload(iid, kind, data, content_type="image/jpeg"):
            real(iid, kind, data, content_type)
            if kind == "Backdrop":
                raise J.requests.Timeout("saved, but the answer never came")
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.assertEqual("pending", self.row("r1").backdrop_state)
        self.run_pass()
        self.assertEqual("set", self.row("r1").backdrop_state)
        self.assertEqual(self.backdrop("r1")[0], self.row("r1").backdrop_tag)

    def test_one_recording_tmdb_no_longer_matches_doesnt_stop_the_others(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.jf.add("r2", "Wheel", NOW - timedelta(hours=2))      # the newest
        for _ in range(2):
            self.tmdb_pass(dict(self.FOUND, logo_path=None))
        from models.database import RecordingArtwork
        for row in self.db.query(RecordingArtwork).all():
            row.logo_state = None
        self.db.commit()
        t = mock.Mock()
        t.search_series.side_effect = lambda title, year=None, strict=False: None if title == "Wheel" else self.FOUND
        t.search_movie.side_effect = t.search_series.side_effect
        with mock.patch.object(J.requests, "get", side_effect=self.tmdb_get()):
            self.run_pass(tmdb=t)
        self.assertEqual(("none", "set"), (self.row("r2").logo_state, self.row("r1").logo_state))

    def test_tmdbs_answer_in_the_old_language_is_not_set_as_the_new(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        with mock.patch.object(J, "_art_language", return_value="de"):
            self.tmdb_pass(dict(self.FOUND, art_lang="en"))
        self.assertNotIn(("r1", "Logo"), self.jf.images)
        with mock.patch.object(J, "_art_language", return_value="de"):
            self.tmdb_pass(dict(self.FOUND, art_lang="de"))
        self.assertEqual(("set", "de"), (self.row("r1").logo_state, self.row("r1").logo_lang))

    def test_off_failing_halfway_never_counts_its_own_removal_as_a_person(self):
        from models.database import set_setting
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.tmdb_pass()
        set_setting(self.db, J.SETTING, "false")
        real = self.jf.remove

        def remove(iid, kind, index=None):
            if kind == "Logo":
                raise J.requests.HTTPError("500")
            return real(iid, kind, index)
        with mock.patch.object(self.jf, "remove", side_effect=remove):
            self.run_pass()                 # the logo's delete fails: the rest waits for the next pass
        self.run_pass()
        self.assertIsNone(self.row("r1"))      # all of Tentacle's gone, nothing kept as a person's
        self.assertNotIn(("r1", "Logo"), self.jf.images)

    def test_a_lost_upload_that_never_landed_is_sent_again(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Backdrop":
                raise J.requests.Timeout("nothing saved, no answer")
            self.jf.put(iid, kind, "tentacle", data)
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.assertEqual("pending", self.row("r1").backdrop_state)
        self.run_pass()      # none there: it didn't land
        self.run_pass()      # sent again
        self.assertEqual("set", self.row("r1").backdrop_state)
        self.assertEqual("tentacle", self.backdrop("r1")[2])

    def test_a_server_error_after_saving_is_still_ours(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        real = self.jf.upload

        def upload(iid, kind, data, content_type="image/jpeg"):
            real(iid, kind, data, content_type)
            if kind == "Backdrop":
                e = J.requests.HTTPError("500")
                e.response = mock.Mock(status_code=500)
                raise e
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.run_pass()
        self.assertEqual("set", self.row("r1").backdrop_state)
        self.assertEqual(self.backdrop("r1")[0], self.row("r1").backdrop_tag)

    def test_jellyfin_refusing_every_upload_stops_after_two_errors(self):
        for i in range(6):
            self.jf.add(f"r{i}", "Canadiens at Blackhawks", NOW - timedelta(hours=4 + i))
        tried = []

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Backdrop":
                tried.append(iid)
                raise J.requests.HTTPError("500: disk full")
            self.jf.put(iid, kind, "tentacle", data)
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass(limit=100)
        self.assertEqual(2, len(tried))

    def test_a_removed_logo_still_listed_is_not_taken_for_a_persons(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.tmdb_pass()
        stale = dict(self.jf.tags("r1"), Logo=self.jf.images[("r1", "Logo")][0])
        self.jf.remove("r1", "Logo")                        # gone (Off, then On)
        row = self.row("r1")
        row.logo_tag = row.logo_state = row.logo_lang = None
        self.db.commit()
        self.jf.listing_tags["r1"] = stale                  # the listing still has it a while
        self.tmdb_pass()
        self.assertEqual("set", self.row("r1").logo_state)
        self.assertEqual("tentacle", self.jf.images[("r1", "Logo")][2])

    def test_an_older_frame_of_a_game_never_becomes_the_background(self):
        from models.database import EPGProgram
        start = NOW - timedelta(hours=3)
        self.jf.add("r1", "Ferencváros - Újpest", start, minutes=120)
        self.run_pass(grabber=lambda chunk: self.GOOD)       # a frame, before the guide said game
        self.jf.remove("r1", "Backdrop")
        row = self.row("r1")
        row.backdrop_tag = row.backdrop_state = row.backdrop_from = None     # as before #905
        self.db.add(EPGProgram(channel_id="m4.x", title="Ferencváros - Újpest", start=start,
                               stop=start + timedelta(hours=2), category="Sports"))
        self.db.commit()
        self.jf.extra_writes.clear()
        with mock.patch.object(J, "upgrade_games", return_value=0):     # not reached this pass
            self.run_pass()
        self.assertEqual("frame", self.row("r1").source)
        self.assertEqual([], self.jf.extra_writes)

    def test_tmdb_without_a_key_marks_nothing(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.tmdb_pass(dict(self.FOUND, logo_path=None))
        self.row("r1").logo_state = None
        self.db.commit()
        off = self.tmdb(None)
        off.enabled = False
        self.run_pass(tmdb=off)
        self.assertIsNone(self.row("r1").logo_state)

    def test_a_deleted_background_whose_answer_was_lost_is_not_taken_for_a_person(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        self.run_pass()
        self.row("r1").primary_shape = "poster"     # redrawn: the background is replaced
        self.db.commit()
        real = self.jf.remove

        def remove(iid, kind, index=None):
            real(iid, kind, index)
            if kind == "Backdrop":
                raise J.requests.Timeout("deleted, no answer")
        with mock.patch.object(self.jf, "remove", side_effect=remove):
            self.run_pass()
        self.assertEqual("removing", self.row("r1").backdrop_state)
        self.run_pass()
        self.run_pass()
        self.assertEqual("set", self.row("r1").backdrop_state)
        self.assertEqual(self.jf.image("r1", "Thumb"), self.jf.image("r1", "Backdrop"))

    def test_an_upload_jellyfin_keeps_refusing_is_given_up(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        tried = []

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Backdrop":
                tried.append(iid)
                e = J.requests.HTTPError("400")
                e.response = mock.Mock(status_code=400)
                raise e
            self.jf.put(iid, kind, "tentacle", data)
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            for _ in range(5):
                self.run_pass()
        self.assertEqual(J.REFUSALS, len(tried))
        self.assertEqual("refused", self.row("r1").backdrop_state)

    def test_the_pending_state_is_on_record_before_the_upload(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        seen = []

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Backdrop":
                self.db.expire_all()     # what the database has (anything not committed is lost here)
                seen.append(self.row("r1").backdrop_state)
            self.jf.put(iid, kind, "tentacle", data)
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.assertEqual(["pending"], seen)

    def test_a_lost_answer_is_settled_by_the_files_size(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Backdrop":
                raise J.requests.ConnectionError("never sent")
            self.jf.put(iid, kind, "tentacle", data)
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.assertEqual("pending", self.row("r1").backdrop_state)
        self.jf.put("r1", "Backdrop", "person", _jpeg((10, 200, 10)))    # a person's, meanwhile
        self.run_pass()
        self.assertEqual("theirs", self.row("r1").backdrop_state)
        from models.database import set_setting
        set_setting(self.db, J.SETTING, "false")
        self.run_pass()
        self.assertEqual("person", self.backdrop("r1")[2])

    def test_a_proxys_408_is_settled_not_taken_for_a_refusal(self):
        self.jf.add("r1", "Canadiens at Blackhawks", NOW - timedelta(hours=4))
        real = self.jf.upload

        def upload(iid, kind, data, content_type="image/jpeg"):
            real(iid, kind, data, content_type)
            if kind == "Backdrop":
                e = J.requests.HTTPError("408")
                e.response = mock.Mock(status_code=408)
                raise e
        with mock.patch.object(self.jf, "upload", side_effect=upload):
            self.run_pass()
        self.run_pass()
        self.assertEqual("set", self.row("r1").backdrop_state)

    def test_a_language_change_with_tmdb_down_keeps_the_logo(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        with mock.patch.object(J, "_art_language", return_value="en"):
            self.tmdb_pass()
        down = mock.Mock()
        down.search_series.side_effect = TMDBConnectionError("down")
        down.search_movie.side_effect = TMDBConnectionError("down")
        self.jf.extra_writes.clear()
        with mock.patch.object(J, "_art_language", return_value="fr"):
            for _ in range(4):
                self.run_pass(tmdb=down)
        self.assertEqual([], self.jf.extra_writes)
        self.assertEqual(("set", "en"), (self.row("r1").logo_state, self.row("r1").logo_lang))

    def test_a_replace_that_didnt_land_keeps_the_old_logo_as_tentacles(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        with mock.patch.object(J, "_art_language", return_value="en"):
            self.tmdb_pass()
        old = self.row("r1").logo_tag

        def upload(iid, kind, data, content_type="image/jpeg"):
            if kind == "Logo":
                raise J.requests.ConnectionError("never sent")
            self.jf.put(iid, kind, "tentacle", data)
        with mock.patch.object(J, "_art_language", return_value="de"):
            with mock.patch.object(self.jf, "upload", side_effect=upload):
                self.tmdb_pass()
            self.assertEqual("pending", self.row("r1").logo_state)
            self.tmdb_pass()          # settled (the old one is still Tentacle's) and picked again
        self.assertEqual(("set", "de"), (self.row("r1").logo_state, self.row("r1").logo_lang))
        self.assertNotEqual(old, self.row("r1").logo_tag)
        self.assertEqual("tentacle", self.jf.images[("r1", "Logo")][2])

    def test_one_title_in_the_old_language_doesnt_stop_the_others(self):
        self.jf.add("r1", "Jeopardy!", NOW - timedelta(hours=3))
        self.jf.add("r2", "Wheel", NOW - timedelta(hours=2))      # the newest
        t = mock.Mock()
        t.search_series.side_effect = lambda title, year=None, strict=False: \
            dict(self.FOUND, art_lang="en" if title == "Wheel" else "de")
        t.search_movie.side_effect = t.search_series.side_effect
        with mock.patch.object(J, "_art_language", return_value="de"), \
                mock.patch.object(J.requests, "get", side_effect=self.tmdb_get()):
            self.run_pass(tmdb=t)
            self.run_pass(tmdb=t)
        self.assertEqual("set", self.row("r1").logo_state)
        self.assertNotEqual("set", self.row("r2").logo_state)

    def test_items_that_keep_failing_stop_blocking_the_older_ones(self):
        for i in range(4):
            self.jf.add(f"r{i}", "Canadiens at Blackhawks", NOW - timedelta(hours=4 + i))
        self.run_pass(limit=100)
        from models.database import RecordingArtwork
        for row in self.db.query(RecordingArtwork).all():
            self.jf.remove(row.item_id, "Backdrop")
            row.backdrop_tag = row.backdrop_state = row.backdrop_from = None
        self.db.commit()
        real = self.jf.image

        def image(iid, kind="Primary"):
            if kind == "Thumb" and iid in ("r0", "r1"):     # the two newest
                raise J.requests.HTTPError("404")
            return real(iid, kind)
        with mock.patch.object(self.jf, "image", side_effect=image):
            for _ in range(5):
                self.run_pass()
        self.assertEqual("set", self.row("r3").backdrop_state)

    def test_a_folder_never_gets_a_games_older_frame(self):
        from models.database import EPGProgram
        start = NOW - timedelta(days=1)
        self.jf.add("f1", "Ferencváros - Újpest", NOW - timedelta(days=3), folder=True)
        self.jf.add("r1", "Ferencváros - Újpest", start, minutes=120, parent="f1")
        self.db.add(EPGProgram(channel_id="m4.x", title="Ferencváros - Újpest", start=start,
                               stop=start + timedelta(hours=2), category="Sports"))
        self.db.commit()
        with mock.patch.object(J, "no_frame", return_value=False):      # a frame, before the guide said game
            self.run_pass(grabber=lambda chunk: self.GOOD)
        self.assertEqual("frame", self.row("r1").source)
        for iid in ("r1", "f1"):
            self.jf.backdrops.pop(iid, None)
            row = self.row(iid)
            row.backdrop_tag = row.backdrop_state = row.backdrop_from = None
        self.db.commit()
        with mock.patch.object(J, "upgrade_games", return_value=0):
            self.run_pass()
        self.assertIsNone(self.backdrop("r1"))
        self.assertIsNone(self.backdrop("f1"))
