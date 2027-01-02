"""Live TV channel logos: the fallback chain and the logo cache (#137).

A provider's group picture (one image for many different channels) or a dead
logo gives way to the same channel elsewhere, the guide's icon or the logo
library; a dead logo Tentacle kept a copy of is served from the copy. The
pick lands on LiveChannel.guide_logo, so every lineup follows.

Run from the tentacle/ directory:  python -m unittest tests.test_channel_logos
"""
import logging
import os
import struct
import io
import unittest
import zlib
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models.database as mdb
from services import channel_logos as CL
from tmp_dirs import temp_dir

GROUP = "http://192.0.2.10/logos/320/13797.png"


def _png(side=64) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * side for _ in range(side))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


LIBRARY = {
    "channels": [
        {"id": "MTV.us", "name": "MTV", "alt_names": [], "country": "US"},
        {"id": "MTVCanada.ca", "name": "MTV", "alt_names": ["MTV Canada"], "country": "CA"},
        {"id": "Crave1.ca", "name": "Crave 1", "alt_names": [], "country": "CA"},
        {"id": "Global.ca", "name": "Global", "alt_names": ["Global TV"], "country": "CA"},
        {"id": "Gone.us", "name": "Gone TV", "alt_names": [], "country": "US", "closed": "2020-01-01"},
    ],
    "logos": [
        {"channel": "MTV.us", "feed": None, "in_use": True, "format": "PNG", "width": 500, "url": "https://img.example/mtv-us.png"},
        {"channel": "MTV.us", "feed": "East", "in_use": True, "format": "PNG", "width": 900, "url": "https://img.example/mtv-east.png"},
        {"channel": "MTVCanada.ca", "feed": None, "in_use": True, "format": "PNG", "width": 400, "url": "https://img.example/mtv-ca.png"},
        {"channel": "Crave1.ca", "feed": None, "in_use": True, "format": "PNG", "width": 400, "url": "https://img.example/crave1.png"},
        {"channel": "Global.ca", "feed": None, "in_use": True, "format": "PNG", "width": 400, "url": "https://img.example/global.png"},
        {"channel": "Gone.us", "feed": None, "in_use": True, "format": "PNG", "width": 400, "url": "https://img.example/gone.png"},
    ],
}


class LogoCase(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.tmp = temp_dir(self)
        env = mock.patch.dict(os.environ, {"DATA_DIR": self.tmp})
        env.start()
        self.addCleanup(env.stop)
        CL._library.update({"data": None, "mtime": 0.0, "tried": 0.0})
        engine = create_engine(f"sqlite:///{self.tmp}/t.db")
        self.addCleanup(engine.dispose)
        mdb.Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        p = mdb.Provider(name="P", server_url="http://192.0.2.10", username="u", password="p", live_tv_enabled=True)
        self.db.add(p)
        self.db.commit()
        self.pid = p.id
        self.n = 0
        os.makedirs(CL.cache_dir(), exist_ok=True)
        with open(CL._library_path(), "w") as f:
            import json
            json.dump(CL.build_library(LIBRARY["channels"], LIBRARY["logos"]), f)
        no_guide = mock.patch.object(CL, "guide_icons", return_value={})
        self.icons = no_guide.start()
        self.addCleanup(no_guide.stop)

    def ch(self, name, logo=None, enabled=True, gid=None):
        self.n += 1
        c = mdb.LiveChannel(id=self.n, provider_id=self.pid, name=name, stream_id=str(self.n),
                            stream_url=f"http://192.0.2.10/live/{self.n}.ts", logo_url=logo,
                            enabled=enabled, epg_channel_id=gid)
        self.db.add(c)
        self.db.commit()
        return c

    def run_pass(self, answers=None):
        """A pass where each logo address answers from `answers` (url -> result
        of fetch_logo); anything else is a 64 px PNG."""
        answers = answers or {}
        fetched = []

        def fake(url):
            fetched.append(url)
            return answers.get(url) or ("ok", _png(), "png")
        with mock.patch.object(CL, "fetch_logo", side_effect=fake), mock.patch.object(CL.time, "sleep"):
            done = CL.run_pass(self.db, fetch=True)
        self.fetched = fetched
        return done


class GroupPictures(unittest.TestCase):
    def test_a_picture_of_many_brands_is_a_group_picture_a_brand_logo_is_not(self):
        pairs = [("CA: ABC NEWS", GROUP), ("CA: GLOBAL", GROUP + "?1"), ("TV: ZENLIFE", GROUP),
                 ("TV: YAHOO FINANCE", GROUP),
                 ("US: FOX 10 PHOENIX", "http://x/fox.png"), ("US: FOX 11 TUCSON", "http://x/fox.png"),
                 ("US: FOX 5 ATLANTA", "http://x/fox.png"),
                 ("ESPN+ PPV 1", "http://x/ppv.png"), ("ESPN+ PPV 2", "http://x/ppv.png"), ("ESPN+ PPV 3", "http://x/ppv.png"),
                 ("CA: TSN 1", "http://x/tsn.png"), ("CA: TSN 2", "http://x/tsn.png")]
        self.assertEqual({GROUP.lower()}, CL.group_logos(pairs))

    def test_a_source_word_in_front_of_every_name_is_no_brand(self):
        pairs = [("PRIME: AMC", GROUP), ("PRIME: CNN HEADLINES", GROUP), ("US: PRIME: SHOWCASE", GROUP)]
        self.assertEqual({GROUP.lower()}, CL.group_logos(pairs))

    def test_own_name(self):
        for name, own in (("PRIME: AMC", "AMC"), ("US: PRIME: AMC", "US: AMC"), ("|US| SLING: AMC", "|US| AMC"),
                          ("CA EN: AMC HD", "CA EN: AMC HD"), ("PRIME VIDEO", "PRIME VIDEO"), ("PRIME: ", "PRIME: "),
                          ("CNN: PRIME", "CNN: PRIME"), (None, "")):
            self.assertEqual(own, CL.own_name(name))

    def test_two_channels_never_make_a_group(self):
        self.assertEqual(set(), CL.group_logos([("A ONE", GROUP), ("B TWO", GROUP)]))


class Chain(LogoCase):
    def test_a_good_provider_logo_is_left_alone(self):
        c = self.ch("US: TBS HD", "http://192.0.2.10/logos/tbs.png?5")
        done = self.run_pass()
        self.assertIsNone(c.auto_logo_url)
        self.assertEqual("http://192.0.2.10/logos/tbs.png?5", c.guide_logo)
        self.assertEqual({"provider": 1}, done["sources"])
        row = self.db.get(mdb.LiveLogo, "http://192.0.2.10/logos/tbs.png")
        self.assertEqual("ok", row.state)
        self.assertTrue(os.path.isfile(os.path.join(CL.cache_dir(), row.file)))

    def test_a_group_picture_gives_way_to_the_same_channel_elsewhere(self):
        mtv = self.ch("TV: MTV ᴿᴬᵂ", GROUP)
        self.ch("CA: GLOBAL", GROUP)
        self.ch("TV: ZENLIFE", GROUP)
        self.ch("CA EN: MTV HD", "http://192.0.2.10/logos/mtv.png", enabled=False)
        self.run_pass()
        self.assertEqual(("same channel", "http://192.0.2.10/logos/mtv.png"), (mtv.auto_logo_source, mtv.auto_logo_url))
        self.assertEqual("http://192.0.2.10/logos/mtv.png", mtv.guide_logo)

    def test_then_the_guide_icon_then_the_library_by_guide_id_then_by_name_and_country(self):
        crave = self.ch("CA EN: CRAVE1 HD", GROUP, gid="crave1.ca")
        glob = self.ch("CA: GLOBAL", GROUP)
        zen = self.ch("TV: ZENLIFE", GROUP, gid="Zen.us")
        mtv = self.ch("CA EN: MTV", GROUP)
        self.icons.return_value = {"zen.us": "http://guide.example/zen.png"}
        self.run_pass()
        self.assertEqual(("library", "https://img.example/crave1.png"), (crave.auto_logo_source, crave.auto_logo_url))
        self.assertEqual(("library", "https://img.example/global.png"), (glob.auto_logo_source, glob.auto_logo_url))
        self.assertEqual(("guide", "http://guide.example/zen.png"), (zen.auto_logo_source, zen.auto_logo_url))
        # "MTV" is in the library twice: the channel's "CA" prefix picks Canada's.
        self.assertEqual("https://img.example/mtv-ca.png", mtv.auto_logo_url)

    def test_a_name_behind_a_source_word_is_found_in_its_groups_country(self):
        mtv = self.ch("PRIME: MTV", GROUP)
        mtv.group_title = "CA| PRIME"
        glob = self.ch("PRIME: GLOBAL", GROUP)
        self.ch("PRIME: NOBODY KNOWS THIS", GROUP)
        self.run_pass()
        self.assertEqual("https://img.example/mtv-ca.png", mtv.auto_logo_url)
        self.assertEqual("https://img.example/global.png", glob.auto_logo_url)

    def test_nothing_better_keeps_the_group_picture(self):
        a = self.ch("TV: SOMETHING ONE", GROUP)
        self.ch("TV: OTHER TWO", GROUP)
        self.ch("TV: THIRD THREE", GROUP)
        self.run_pass()
        self.assertIsNone(a.auto_logo_url)
        self.assertEqual(GROUP, a.guide_logo)

    def test_the_admins_logo_still_wins(self):
        c = self.ch("CA: GLOBAL", GROUP)
        self.ch("TV: ZENLIFE", GROUP)
        self.ch("TV: ABC NEWS", GROUP)
        c.custom_logo_url = "https://mine.example/global.png"
        self.db.commit()
        self.run_pass()
        self.assertEqual("https://img.example/global.png", c.auto_logo_url)
        self.assertEqual("https://mine.example/global.png", c.guide_logo)


class Checks(LogoCase):
    def test_a_dead_logo_falls_to_its_copy_and_only_after_two_failures(self):
        url = "http://192.0.2.10/logos/tsn.png"
        c = self.ch("CA: TSN 1", url)
        mdb.set_setting(self.db, "youtube_base_url", "http://tentacle.lan:8888")
        self.run_pass()
        file = self.db.get(mdb.LiveLogo, url).file
        later = datetime.utcnow() - timedelta(days=8)
        for _ in range(2):
            self.db.get(mdb.LiveLogo, url).checked_at = later
            self.db.commit()
            self.run_pass({url: ("dead", None, "HTTP 404")})
            if _ == 0:
                self.assertEqual("provider", c.auto_logo_source, "one failure is not dead yet")
        self.assertEqual("dead", self.db.get(mdb.LiveLogo, url).state)
        self.assertEqual(("cache", f"http://tentacle.lan:8888/api/live/logo/{file}"), (c.auto_logo_source, c.auto_logo_url))
        path, kind = CL.cached_file(file)
        self.assertEqual("image/png", kind)

    def test_a_logo_that_is_no_picture_is_skipped(self):
        bad = "http://192.0.2.10/logos/err.png"
        c = self.ch("CA EN: MTV", bad)
        self.ch("US: MTV", "http://192.0.2.10/logos/mtv.png")
        self.run_pass({bad: ("bad", None, "not a picture")})
        self.assertEqual(("same channel", "http://192.0.2.10/logos/mtv.png"), (c.auto_logo_source, c.auto_logo_url))

    def test_checks_stay_within_the_budget_and_are_not_repeated(self):
        for i in range(5):
            self.ch(f"CHANNEL {i}", f"http://192.0.2.10/logos/{i}.png")
        with mock.patch.object(CL, "fetch_logo", return_value=("ok", _png(), "png")) as f, \
                mock.patch.object(CL.time, "sleep"):
            CL.run_pass(self.db, budget=3)
            self.assertEqual(3, f.call_count)
            CL.run_pass(self.db, budget=3)
            self.assertEqual(5, f.call_count)
            CL.run_pass(self.db, budget=3)
            self.assertEqual(5, f.call_count, "checked within a week: not again")

    def test_sniff_and_placeholders(self):
        self.assertEqual("png", CL.sniff(_png()))
        self.assertEqual("svg", CL.sniff(b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'))
        self.assertIsNone(CL.sniff(b"<html>Not found</html>"))
        self.assertTrue(CL._too_small(_png(1), "png"))
        self.assertFalse(CL._too_small(_png(64), "png"))

    def test_the_copy_route_only_serves_copies(self):
        self.assertIsNone(CL.cached_file("../t.db"))
        self.assertIsNone(CL.cached_file("0123456789abcdef0123.png"))


def _pic(side, fill=(0, 0, 0, 0), box=None, ink=(200, 30, 30, 255), size=None) -> bytes:
    """A PNG `side` square (or `size`), background `fill`, with a block of
    `ink` over `box` (left, top, right, bottom); the whole picture when None."""
    from io import BytesIO
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", size or (side, side), fill)
    ImageDraw.Draw(img).rectangle(box or (0, 0, img.width - 1, img.height - 1), fill=ink)
    buf = BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _open(data):
    from io import BytesIO
    from PIL import Image
    img = Image.open(BytesIO(data))
    img.load()
    return img.convert("RGBA")


class SizeCounts(LogoCase):
    """#1043: a provider's small resized copy gives way to a big library logo."""
    SMALL = "http://192.0.2.10/logos/crave-96.png"
    LIB = "https://img.example/crave1.png"

    def test_a_small_provider_logo_gives_way_to_a_big_library_logo(self):
        c = self.ch("CA EN: CRAVE1 HD", self.SMALL, gid="crave1.ca")
        done = self.run_pass({self.SMALL: ("ok", _pic(96), "png"), self.LIB: ("ok", _pic(400), "png")})
        self.assertEqual(("library", self.LIB), (c.auto_logo_source, c.auto_logo_url))
        self.assertEqual({"library": 1}, done["sources"])
        self.assertEqual([self.SMALL, self.LIB], self.fetched)

    def test_a_small_library_logo_or_none_keeps_the_providers(self):
        c = self.ch("CA EN: CRAVE1 HD", self.SMALL, gid="crave1.ca")
        self.run_pass({self.SMALL: ("ok", _pic(96), "png"), self.LIB: ("ok", _pic(150), "png")})
        self.assertIsNone(c.auto_logo_url)
        d = self.ch("TV: NOWHERE ELSE", "http://192.0.2.10/logos/n.png")
        self.run_pass({"http://192.0.2.10/logos/n.png": ("ok", _pic(96), "png")})
        self.assertIsNone(d.auto_logo_url)
        self.assertEqual("http://192.0.2.10/logos/n.png", d.guide_logo)

    def test_a_big_provider_logo_is_kept_and_the_library_never_fetched(self):
        c = self.ch("CA EN: CRAVE1 HD", self.SMALL, gid="crave1.ca")
        self.run_pass({self.SMALL: ("ok", _pic(256), "png")})
        self.assertIsNone(c.auto_logo_url)
        self.assertEqual([self.SMALL], self.fetched)

    def test_a_dead_library_logo_keeps_the_small_one(self):
        c = self.ch("CA EN: CRAVE1 HD", self.SMALL, gid="crave1.ca")
        self.run_pass({self.SMALL: ("ok", _pic(96), "png"), self.LIB: ("bad", None, "not a picture")})
        self.assertIsNone(c.auto_logo_url)

    def test_the_admins_logo_still_comes_first(self):
        c = self.ch("CA EN: CRAVE1 HD", self.SMALL, gid="crave1.ca")
        c.custom_logo_url = "https://mine.example/crave.png"
        self.db.commit()
        self.run_pass({self.SMALL: ("ok", _pic(96), "png"), self.LIB: ("ok", _pic(400), "png")})
        self.assertEqual("https://mine.example/crave.png", c.guide_logo)


class OneMargin(LogoCase):
    """#1043: every copy is trimmed and framed with the same room around it."""

    def test_a_logo_to_the_edge_gets_room_on_a_transparent_square(self):
        data, fmt = CL.frame(_pic(0, size=(200, 100), box=(0, 20, 199, 79)), "png")
        img = _open(data)
        self.assertEqual("png", fmt)
        self.assertEqual(img.width, img.height)
        self.assertEqual((25, 95, 225, 155), img.getchannel("A").getbbox())   # 200 / 0.8 = 250
        self.assertEqual(0, img.getpixel((0, 0))[3])

    def test_an_empty_border_is_trimmed_first(self):
        data, _ = CL.frame(_pic(300, box=(100, 120, 179, 159)), "png")   # an 80 x 40 logo
        img = _open(data)
        self.assertEqual((100, 100), img.size)
        self.assertEqual((10, 30, 90, 70), img.getchannel("A").getbbox())

    def test_a_solid_background_keeps_its_colour_in_the_margin(self):
        white = (255, 255, 255, 255)
        data, _ = CL.frame(_pic(120, fill=white, box=(40, 40, 79, 79)), "png")
        img = _open(data)
        self.assertEqual((50, 50), img.size)
        self.assertEqual(white, img.getpixel((0, 0)))
        self.assertEqual((200, 30, 30, 255), img.getpixel((25, 25)))

    def _logo(self, *parts, size=(200, 100)):
        """A see-through PNG with filled boxes: (box, colour) each."""
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", size, (0, 0, 0, 0))
        for box, colour in parts:
            ImageDraw.Draw(img).rectangle(box, fill=colour)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()

    def _framed(self, data):
        from PIL import Image
        return Image.open(io.BytesIO(CL.frame(data, "png")[0])).convert("RGBA")

    def test_dark_letters_on_nothing_get_a_white_square(self):
        # Black, dark blue, and a red logo with a third of its letters in black
        for parts in ([((20, 20, 179, 79), (20, 20, 20, 255))],
                      [((20, 20, 179, 79), (0, 0, 110, 255))],
                      [((20, 20, 179, 39), (20, 20, 20, 255)), ((20, 40, 179, 79), (255, 0, 0, 255))]):
            with self.subTest(parts=parts):
                out = self._framed(self._logo(*parts))
                self.assertEqual((255, 255, 255, 255), out.getpixel((0, 0)))
                self.assertEqual(out.width, out.height)

    def test_a_logo_a_dark_page_shows_stays_see_through(self):
        # White, red, and white letters with a dark box under them (a white square would hide the letters)
        for parts in ([((20, 20, 179, 79), (255, 255, 255, 255))],
                      [((20, 20, 179, 79), (230, 20, 20, 255))],
                      [((20, 20, 179, 59), (255, 255, 255, 255)), ((20, 60, 179, 79), (20, 20, 20, 255))]):
            with self.subTest(parts=parts):
                self.assertEqual(0, self._framed(self._logo(*parts)).getpixel((0, 0))[3])

    def test_a_tight_logo_whose_ink_touches_a_corner_gets_its_margin_too(self):
        out = self._framed(self._logo(((0, 0, 39, 99), (255, 200, 0, 255)), ((60, 30, 199, 69), (255, 255, 255, 255))))
        self.assertEqual((250, 250), out.size)              # 200 wide + 10 % of the square on each side
        self.assertEqual(0, out.getpixel((0, 0))[3])
        self.assertEqual((255, 200, 0, 255), out.getpixel((30, 80)))

    def test_soft_edges_stay_as_soft_as_they_were(self):
        data = self._logo(((20, 20, 179, 79), (230, 20, 20, 255)), ((20, 80, 179, 89), (230, 20, 20, 100)))
        once = CL.frame(data, "png")[0]
        for framed in (once, CL.frame(once, "png")[0]):
            self.assertIn((230, 20, 20, 100), {c for _, c in self._framed(framed).getcolors(maxcolors=9999)})

    def test_framing_a_framed_copy_again_changes_no_colour(self):
        dark = CL.frame(self._logo(((20, 20, 179, 79), (20, 20, 20, 255))), "png")[0]
        again = self._framed(dark)
        self.assertEqual((255, 255, 255, 255), again.getpixel((0, 0)))
        self.assertEqual((20, 20, 20, 255), again.getpixel((again.width // 2, again.height // 2)))

    def test_a_photo_or_an_svg_is_kept_as_it_came(self):
        from io import BytesIO
        from PIL import Image
        img = Image.new("RGB", (60, 60), (0, 0, 0))
        img.putpixel((59, 59), (255, 255, 255))
        buf = BytesIO()
        img.save(buf, "PNG")
        self.assertEqual((buf.getvalue(), "png"), CL.frame(buf.getvalue(), "png"))
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
        self.assertEqual((svg, "svg"), CL.frame(svg, "svg"))
        self.assertEqual((b"junk", "jpg"), CL.frame(b"junk", "jpg"))

    def test_the_guide_gets_tentacles_framed_copy(self):
        url = "http://192.0.2.10/logos/tbs.png"
        c = self.ch("US: TBS HD", url)
        mdb.set_setting(self.db, "youtube_base_url", "http://tentacle.lan:8888")
        self.run_pass({url: ("ok", _pic(0, size=(96, 48), box=(0, 10, 95, 37)), "png")})
        file = self.db.get(mdb.LiveLogo, url).file
        self.assertEqual(("provider", f"http://tentacle.lan:8888/api/live/logo/{file}"),
                         (c.auto_logo_source, c.auto_logo_url))
        path, kind = CL.cached_file(file)
        self.assertEqual("image/png", kind)
        self.assertEqual((120, 120), Image_size(path))

    def test_a_copy_kept_before_framing_is_framed_without_a_fetch(self):
        import hashlib
        url = "http://192.0.2.10/logos/old.png"
        c = self.ch("US: OLD ONE", url)
        old = hashlib.sha1(url.encode()).hexdigest()[:20] + ".png"
        with open(os.path.join(CL.cache_dir(), old), "wb") as f:
            f.write(_pic(64, box=(0, 16, 63, 47)))
        self.db.add(mdb.LiveLogo(url=url, state="ok", fails=0, file=old, checked_at=datetime.utcnow()))
        mdb.set_setting(self.db, "youtube_base_url", "http://tentacle.lan:8888")
        self.db.commit()
        done = self.run_pass()
        self.assertEqual([], self.fetched)
        self.assertEqual(1, done["framed"])
        row = self.db.get(mdb.LiveLogo, url)
        self.assertNotEqual(old, row.file)
        self.assertFalse(os.path.exists(os.path.join(CL.cache_dir(), old)))
        self.assertEqual((80, 80), Image_size(os.path.join(CL.cache_dir(), row.file)))
        self.assertTrue(c.auto_logo_url.endswith(row.file))
        self.assertEqual(0, self.run_pass()["framed"], "framed once")


class DashboardLogoSrc(unittest.TestCase):
    """The dashboard loads Tentacle's copy from its own origin: the copy's
    address is the one Jellyfin reaches Tentacle by."""

    def test_a_copy_loads_from_the_pages_origin_anything_else_is_kept(self):
        from dashboard_js import HAVE_NODE, functions, node
        if not HAVE_NODE:
            self.skipTest("node not installed")
        urls = ["http://192.168.1.5:8888/api/live/logo/0123456789abcdef0123.png",
                "https://img.example/crave1.png", "http://x/api/live/logo/../t.db", None]
        out = node(functions("app.js", ["logoSrc"]) + "console.log(JSON.stringify(%s.map(logoSrc)))"
                   % __import__("json").dumps(urls))
        self.assertEqual(["/api/live/logo/0123456789abcdef0123.png", "https://img.example/crave1.png",
                          "http://x/api/live/logo/../t.db", ""], out)


def Image_size(path):
    from PIL import Image
    with Image.open(path) as img:
        return img.size


class Library(unittest.TestCase):
    def test_closed_channels_and_feed_logos_are_left_out(self):
        lib = CL.build_library(LIBRARY["channels"], LIBRARY["logos"])
        self.assertNotIn("gone.us", lib["ids"])
        self.assertEqual("https://img.example/mtv-us.png", lib["ids"]["mtv.us"][2])
        self.assertEqual(["mtv.us", "mtvcanada.ca"], sorted(lib["names"]["mtv"]))

    def test_a_name_in_several_countries_needs_a_country(self):
        lib = CL.build_library(LIBRARY["channels"], LIBRARY["logos"])
        self.assertIsNone(CL.library_match(lib, None, ["TV: MTV"], []))
        self.assertEqual("https://img.example/mtv-us.png", CL.library_match(lib, None, ["TV: MTV"], ["US"]))
        self.assertEqual("https://img.example/global.png", CL.library_match(lib, None, ["Global TV"], []))


class NetworkVote(unittest.TestCase):
    def test_a_folded_network_votes_with_each_versions_logo_after_the_chain(self):
        from types import SimpleNamespace
        from services.livetv_catalog import network_logo

        def v(own, auto=None):
            return SimpleNamespace(logo_url=own, auto_logo_url=auto, custom_logo_url=None,
                                   automatic_logo=auto or own)
        net = SimpleNamespace(custom_logo_url=None)
        a, b, c = v(GROUP, "https://img.example/mtv-us.png"), v(GROUP, "https://img.example/mtv-us.png"), v("http://x/mtv.png")
        self.assertEqual("https://img.example/mtv-us.png", network_logo(net, a, [a, b, c]))


class LocalStations(unittest.TestCase):
    LIB = {"ids": {i: [i, "US", i] for i in ("abc.us", "nbc.us", "cbs.us", "fox.us", "thecw.us")}, "names": {}}
    GROUP, OWN = "https://p/group.png", "https://p/wjbk.png"

    def pick(self, name, logo, same=None, guide=None):
        """What the channel shows when every provider logo is small and the library's are big."""
        ch = mdb.LiveChannel(id=1, name=name, logo_url=logo, group_title="US| LOCAL", epg_channel_id="x.us" if guide else None)
        by_key = {}
        if same:
            by_key = {CL.channel_name_key(CL.own_name(name)): [mdb.LiveChannel(id=2, name=name, logo_url=same)]}
        cands = CL.candidates(ch, {CL._base_key(self.GROUP)}, by_key, {"x.us": guide} if guide else {}, self.LIB, ["US"])
        rows = {CL.logo_base(u): mdb.LiveLogo(url=CL.logo_base(u), state="ok", file=f"{'big' if src == 'library' else 'small'}.png")
                for src, u in cands}
        with mock.patch.object(CL, "long_side", lambda f: 500 if f == "big.png" else 96):
            return CL.choose(cands, rows, None)

    def test_a_station_under_the_groups_picture_gets_the_networks_logo(self):
        self.assertEqual(self.pick("PRIME: ABC BUFFALO NEWS (WKBW)", self.GROUP), ("library", "abc.us"))
        self.assertEqual(self.pick("FOX 10 PHOENIX", None), ("library", "fox.us"))

    def test_a_station_with_a_small_logo_of_its_own_keeps_it(self):
        self.assertEqual(self.pick("FOX 2 (WJBK) DETROIT", self.OWN), ("provider", self.OWN))
        self.assertEqual(self.pick("FOX 2 (WJBK) DETROIT", self.GROUP, same=self.OWN), ("same channel", self.OWN))
        self.assertEqual(self.pick("FOX 2 (WJBK) DETROIT", self.GROUP, guide=self.OWN), ("guide", self.OWN))

    def test_stations(self):
        for name, want in (("ABC CHARLESTON NEWS (WCIV.2)", "abc.us"), ("CBS HOUSTON NEWS (KHOU 11)", "cbs.us"),
                           ("NBC ATLANTA NEWS (11ALIVE WXIA)", "nbc.us"), ("NBC BAY AREA NEWS", "nbc.us"),
                           ("FOX 5 NEW YORK", "fox.us"), ("ABC7 NEW YORK", "abc.us"), ("US: CW 11 (WPIX)", "thecw.us"),
                           ("|US| NBC 4 (WNBC) NEW YORK", "nbc.us")):
            self.assertEqual(CL.network_logo(self.LIB, name, ["US"]), want, name)

    def test_other_channels_of_a_network_and_other_countries(self):
        for name in ("ABC", "ABC NEWS", "ABC NEWS LIVE", "ABC 20/20", "CBS NEWS 24/7", "CBS SPORTS NEWS", "FOX SPORTS 1", "FOX 4K",
                     "NBC (WNBA)", "FOX (WWE RAW)", "FOXTEL 10 NEWS", "CW GOLD", "WSOC CHARLOTTE (ABC)", "ABCD 5 NEWS",
                     "NBC BRAVO (WEST) (D)", "NBC E! (WEST)", "ABC (WEST)", "CBS (EAST)", "NBC (WSNS) TELEMUNDO",
                     "NBC 44 (WSNS) TELEMUNDO CHICAGO", "NBC NEW ENGLAND CABLE NEWS (NECN)", "", None):
            self.assertIsNone(CL.network_logo(self.LIB, name, ["US"]), name)
        self.assertIsNone(CL.network_logo(self.LIB, "ABC 1 SYDNEY", ["AU"]))
        self.assertIsNone(CL.network_logo({}, "FOX 5 NEW YORK", ["US"]))


if __name__ == "__main__":
    unittest.main()