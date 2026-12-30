"""The reason a stream can't open, shown by the web clients (Dec 2026).

Run from the tentacle/ directory:  python -m unittest discover -s tests

Dec 30 2026: the IPTV subscription ended and every streamed film just spun.
- Tentacle web: Play of a streamed title asks /api/stream/problem first; a
  known reason is shown in a dialog instead of opening Jellyfin, nothing
  known opens Jellyfin as before (pages.js _watchCheck).
- Jellyfin Web (Inject/tentacle-why.js): a play that hasn't started after a
  few seconds asks /Tentacle/StreamProblem once and shows the reason over
  the player; a play that runs asks nothing.
Both run under node with stub browsers; the answers are invented.
"""
import json
import unittest

from dashboard_js import HAVE_NODE, functions, node
from inject_js import INJECT

ITEM = "0123456789abcdef0123456789abcdef"
HREF = f"https://jf.test/web/#/details?id={ITEM}&serverId=s&tentaclePlay=1"
PROBLEM = {"reason": "expired", "title": "Streaming is off",
           "text": "The streaming subscription ended on Dec 30."}


def _web(answer, target="_blank", popup=True):
    script = """
    const shown = {}, asked = [], opened = [], closed = [], focused = [];
    const els = {};
    const document = {
      getElementById(id) { return els[id] || (els[id] = { textContent: '', focus() { focused.push(id); } }); },
      addEventListener() {},
    };
    function showModal(id) { shown.modal = id; }
    const location = { set href(v) { opened.push(['same', v]); } };
    const window = { open(u, t) {
      if (!%s) return null;
      const tab = { location: { set href(v) { opened.push([t, v]); } }, close() { closed.push(t); } };
      return tab; } };
    async function fetch(url) { asked.push(url); return { ok: true, json: async () => (%s) }; }
    %s
    const a = { href: %s, target: %s, getAttribute() { return this.href; } };
    const ev = { target: { closest: () => a }, button: 0, defaultPrevented: false,
                 preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} };
    _watchCheck(ev).then(() => process.stdout.write(JSON.stringify({
      shown, asked, opened, closed, focused, prevented: ev.defaultPrevented,
      anyway: els['stream-problem-play'] && [els['stream-problem-play'].href, els['stream-problem-play'].target],
      title: els['stream-problem-title'] && els['stream-problem-title'].textContent,
      text: els['stream-problem-text'] && els['stream-problem-text'].textContent })));
    """ % ("true" if popup else "false", json.dumps(answer), functions("pages.js", ["_watchItem", "_watchCheck"]),
           json.dumps(HREF), json.dumps(target))
    return node(script)


def _jellyfin(answer, plays=False, then_plays=False, fast_fail=False):
    src = (INJECT / "tentacle-why.js").read_text(encoding="utf-8")
    script = """
    const timers = [], asked = [], body = [];
    function el(tag) { return { tagName: tag.toUpperCase(), style: {}, children: [], id: '',
      appendChild(c) { this.children.push(c); }, setAttribute() {}, addEventListener() {}, focus() {},
      remove() { const i = body.indexOf(this); if (i >= 0) body.splice(i, 1); } }; }
    const document = {
      body: { appendChild(c) { body.push(c); } },
      createElement: el,
      getElementById(id) { return body.find(b => b.id === id) || null; },
      querySelector() { return %s ? { error: null, currentTime: 12 } : null; },
      on: {},
      addEventListener(type, fn) { this.on[type] = fn; },
    };
    const window = {
      ApiClient: { accessToken: () => 'tok', getUrl: (p, q) => '/' + p + '?itemId=' + q.itemId },
      fetch: async (url) => { asked.push(url); return { ok: true, json: async () => (%s) }; },
      on: {},
      addEventListener(type, fn) { this.on[type] = fn; },
    };
    const fetch = (...a) => window.fetch(...a);
    function XMLHttpRequest() {}
    XMLHttpRequest.prototype.open = function () {};
    const location = { hash: '#/video' };
    const setTimeout = (fn, ms) => { timers.push([ms, fn]); return timers.length; };
    const dead = new Set();
    const clearTimeout = (id) => dead.add(id);
    %s
    window.fetch('/Items/%s/PlaybackInfo?UserId=u');
    (async () => {
      if (%s) {
        // The player errors at once and Jellyfin Web goes back to the details
        // page before the reason's answer comes
        const vid = { tagName: 'VIDEO', classList: { contains: c => c === 'htmlvideoplayer' } };
        document.on.error({ target: vid });
        location.hash = '#/details?id=x';
        window.on.hashchange();
        timers.length = 0;
        for (let i = 0; i < 4; i++) await new Promise(r => setImmediate(r));
      }
      for (const [ms, fn, id] of timers.map((t, i) => [t[0], t[1], i + 1]).sort((x, y) => x[0] - y[0])) { if (dead.has(id)) continue; fn(); await new Promise(r => setImmediate(r)); await new Promise(r => setImmediate(r)); }
      const box = body[0];
      const card = box && box.children[0];
      const out = { asked, title: card ? card.children[0].textContent : null,
                    text: card ? card.children[1].textContent : null };
      if (%s) document.on.playing({ target: { tagName: 'VIDEO', classList: { contains: c => c === 'htmlvideoplayer' } } });
      out.after = body.length;
      process.stdout.write(JSON.stringify(out));
    })();
    """ % ("true" if plays else "false", json.dumps(answer), src, ITEM, "true" if fast_fail else "false",
           "true" if then_plays else "false")
    return node(script)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class TentacleWeb(unittest.TestCase):
    def test_a_known_reason_is_shown_instead_of_opening_jellyfin(self):
        got = _web({"problem": PROBLEM})
        self.assertEqual([f"/api/stream/problem?item={ITEM}"], got["asked"])
        self.assertEqual("stream-problem-modal", got["shown"].get("modal"))
        self.assertEqual(PROBLEM["text"], got["text"])
        self.assertEqual([], got["opened"])
        self.assertEqual(["_blank"], got["closed"], "the tab opened in the click is closed again")
        self.assertEqual([HREF, "_blank"], got["anyway"], "Play anyway still opens it")
        self.assertEqual(["stream-problem-ok"], got["focused"], "Enter dismisses, it does not play anyway")

    def test_nothing_known_opens_jellyfin_as_before(self):
        got = _web({"problem": None})
        self.assertEqual([["_blank", HREF]], got["opened"])
        self.assertEqual([], got["closed"])
        self.assertEqual([["same", HREF]], _web({"problem": None}, target="")["opened"])

    def test_a_blocked_popup_leaves_the_link_alone(self):
        """Review, Dec 30: a tab opened after the wait is blocked in Safari,
        and the dashboard itself went to Jellyfin. The tab is opened in the
        click now; with none at all the link opens on its own."""
        got = _web({"problem": PROBLEM}, popup=False)
        self.assertFalse(got["prevented"])
        self.assertEqual([], got["asked"])
        self.assertEqual([], got["opened"])


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class JellyfinWeb(unittest.TestCase):
    def test_a_play_that_does_not_start_shows_the_reason_once(self):
        got = _jellyfin({"problem": PROBLEM})
        self.assertEqual([f"/Items/{ITEM}/PlaybackInfo?UserId=u", f"/Tentacle/StreamProblem?itemId={ITEM}"],
                         got["asked"], "asked once, then stopped asking")
        self.assertEqual(PROBLEM["title"], got["title"])
        self.assertEqual(PROBLEM["text"], got["text"])

    def test_a_film_that_starts_late_takes_the_reason_away(self):
        """Review, Dec 30: the box stayed over a film that began after it."""
        got = _jellyfin({"problem": PROBLEM}, then_plays=True)
        self.assertEqual(PROBLEM["title"], got["title"])
        self.assertEqual(0, got["after"])

    def test_a_fast_failure_that_leaves_the_player_still_shows_the_reason(self):
        """Review, Dec 30: the answer came after Jellyfin Web left the player
        and was thrown away."""
        got = _jellyfin({"problem": PROBLEM}, fast_fail=True)
        self.assertIn(f"/Tentacle/StreamProblem?itemId={ITEM}", got["asked"])
        self.assertEqual(PROBLEM["title"], got["title"])

    def test_nothing_known_shows_nothing(self):
        got = _jellyfin({"problem": None})
        self.assertIsNone(got["title"])

    def test_a_play_that_runs_asks_nothing(self):
        got = _jellyfin({"problem": PROBLEM}, plays=True)
        self.assertEqual([f"/Items/{ITEM}/PlaybackInfo?UserId=u"], got["asked"])
        self.assertIsNone(got["title"])


if __name__ == "__main__":
    unittest.main()
