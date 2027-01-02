"""Jellyfin's "Recordings" library opens Tentacle's Recordings page.

Jellyfin makes a library for its recordings, a plain folder list to it. The
drawer, the home tile and Tentacle's bar opened that list; the guide's
Recordings button opened the Recordings page: two different views of the same
recordings. The TV app opens its Recordings page for both.

Only the library without a type. Jellyfin's movie recording path can be the
folder of someone's Movies library; it then names that whole library in
LiveTv/Recordings/Folders too, and the films must stay reachable.

Runs the real script under node with stubs (skipped without node).

Run from the tentacle/ directory:  python tests/hermetic.py test_recordings_library_opens_page
"""
import json
import unittest

from inject_js import ESC_DOM, HAVE_NODE, INJECT, node

JS = INJECT / "tentacle-recordings.js"
NAVBAR = INJECT / "tentacle-navbar.js"
REC, MOVIES = "79a2726d3c50e769a8af1e4184e4fccf", "f137a2dd21bbc1b99aa5c0f6bf02a805"
FOLDERS = [{"Id": MOVIES, "Name": "Movies", "CollectionType": "movies", "ServerId": "s"},
           {"Id": REC, "Name": "Recordings", "ServerId": "s"}]

RUN = ESC_DOM + r"""
  var on = {}, asked = [];
  document.addEventListener = function (ev, f) { (on[ev] = on[ev] || []).push(f); };
  var location = { hash: '#/home' }, history = {};
  var window = { addEventListener: function () {}, ApiClient: {
    getCurrentUserId: function () { return 'u1'; }, getUrl: function (p) { return p; },
    getJSON: function (p) { asked.push(p); return ANSWER; } } };
  STAND
  var setInterval = function () {}, BroadcastChannel;
  require('vm').runInThisContext('0');
  SRC
  function el(attrs, up) {
    var e = { classList: { contains: function (c) { return (attrs['class'] || '').split(' ').indexOf(c) >= 0; } },
      getAttribute: function (n) { return n in attrs ? attrs[n] : null; },
      closest: function (sel) {
        var hit = sel.split(',').some(function (s) {
          s = s.trim();
          if (s === '[data-action]') return 'data-action' in attrs;
          if (s === 'a[href]') return 'href' in attrs;
          if (s === '[data-id]') return 'data-id' in attrs;
          return s.charAt(0) === '.' && e.classList.contains(s.slice(1)); });
        return hit ? e : up ? up.closest(sel) : null; } };
    return e;
  }
  function click(target, keys) {
    location.hash = '#/home';
    var e = Object.assign({ target: target, button: 0, stopped: false,
      preventDefault: function () { this.defaultPrevented = true; }, stopPropagation: function () { this.stopped = true; } }, keys || {});
    (on.click || []).forEach(function (f) { f(e); });
    return [location.hash, !!e.defaultPrevented];
  }
  function link(id, more, cls) { return el({ href: '#/list?parentId=' + id + '&serverId=s' + (more || ''), 'class': cls || '' }); }
  setTimeout(function () {
    var R = 'REC', M = 'MOVIES', card = function (id) { return el({ 'data-id': id }); };
    console.log(JSON.stringify({
      drawer: click(link(R)), dashed: click(link('79a2726d-3c50-e769-a8af-1e4184e4fccf')), overlay: click(el({ 'data-action': 'link' }, card(R))),
      movies: click(link(M)), moviesOverlay: click(el({ 'data-action': 'link' }, card(M))),
      play: click(el({ 'data-action': 'resume' }, card(R))), menu: click(el({ 'data-action': 'menu' }, card(R))),
      subfolder: click(link('00000000000000000000000000000001')), filtered: click(link(R, '&genreId=7')),
      folders: click(link(R, '', 'tr-folders')), newTab: click(link(R), { ctrlKey: true }), nothing: click(null),
      isLibrary: window.TentacleRecordings.isLibrary ? [window.TentacleRecordings.isLibrary(R), window.TentacleRecordings.isLibrary(M)] : null,
      links: window.TentacleRecordings.internals.folderLinks ? window.TentacleRecordings.internals.folderLinks() : '', asked: asked }));
  }, 20);
"""
STAYS, OPENS = ["#/home", False], ["#/livetv?tab=3", True]


def run(answer=None, stand=""):
    reply = "Promise.reject(new Error('403'))" if answer is None else "Promise.resolve(%s)" % json.dumps({"Items": answer})
    script = RUN.replace("ANSWER", reply).replace("STAND", stand).replace("'REC'", f"'{REC}'").replace("'MOVIES'", f"'{MOVIES}'")
    return node(script.replace("  SRC\n", JS.read_text(encoding="utf-8")).replace("require('vm').runInThisContext('0');", ""))


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class TheLibraryOpensThePage(unittest.TestCase):
    def test_its_links_and_its_tile_open_the_recordings_page(self):
        r = run(FOLDERS)
        for way in ("drawer", "dashed", "overlay"):
            self.assertEqual(OPENS, r[way], way)

    def test_everything_else_opens_as_before(self):
        r = run(FOLDERS)
        for way in ("movies", "moviesOverlay", "play", "menu", "subfolder", "filtered", "newTab", "nothing"):
            self.assertEqual(STAYS, r[way], way)

    def test_the_page_has_a_link_to_the_folders_that_is_left_alone(self):
        r = run(FOLDERS)
        self.assertIn(f"parentId={REC}", r["links"])
        self.assertNotIn(MOVIES, r["links"])
        self.assertEqual(STAYS, r["folders"])

    def test_the_bar_is_told_only_about_the_recordings_library(self):
        self.assertEqual([True, False], run(FOLDERS)["isLibrary"])
        src = NAVBAR.read_text(encoding="utf-8")
        case = src[src.index("case 'library':"):]
        self.assertIn("TentacleRecordings.isLibrary(libraryId)", case[:case.index("break;")])

    def test_no_live_tv_for_this_user_or_the_tv_layout_changes_nothing(self):
        for r in (run(None), run(FOLDERS, "window.TentacleStandAside = function () { return true; };")):
            self.assertEqual(STAYS, r["drawer"])
            self.assertEqual(STAYS, r["overlay"])


if __name__ == "__main__":
    unittest.main()
