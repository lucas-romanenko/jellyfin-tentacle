"""The web menus' "are you sure?" isn't answered by the press that opened it.

"Delete recording…" opens its question where the line was pressed, with the
keyboard on the answer that deletes. A double click or double tap on the line,
or Enter twice, deleted the recording for everyone, and the question was never
read. The guide's "Cancel this recording…" asks with the same menu.

Runs the real menu under node with a stub page (skipped without node).

Run from the tentacle/ directory:  python tests/hermetic.py test_web_menu_danger
"""
import unittest

from inject_js import HAVE_NODE, INJECT, node

SRC = (INJECT / "tentacle-livetv.js").read_text(encoding="utf-8")
MENU = SRC[SRC.index("  function openMenu(opts) {"):SRC.index("  window.addEventListener('hashchange', closeMenu);")]

PAGE = r"""
var MENU = { el: null, back: null }, now = 1000, did = [], keys = null;
Date.now = function () { return now; };
function esc(s) { return s; } function escAttr(s) { return s; }
function phoneLayout() { return true; }
var document = { activeElement: null, contains: function () { return false; }, body: { appendChild: function () {} },
  addEventListener: function (n, f) { if (n === 'keydown') keys = f; },
  createElement: function () {
    var el = { on: {}, list: [], remove: function () {}, addEventListener: function (n, f) { this.on[n] = f; },
      querySelector: function (s) { return s === '.tmenu' ? {} : el.list[0]; }, querySelectorAll: function () { return el.list; } };
    Object.defineProperty(el, 'innerHTML', { set: function (h) {
      el.list = (h.match(/data-i="\d+"/g) || []).map(function (m, i) {
        var b = { dataset: { i: String(i) }, focus: function () { document.activeElement = b; }, closest: function () { return b; },
          click: function () { el.on.click({ target: b }); } };
        return b;
      });
    } });
    return el;
  } };
function key(k, repeat) { keys({ key: k, repeat: !!repeat, preventDefault: function () {}, stopImmediatePropagation: function () {} }); }
function ask(danger) {
  confirmMenu({ message: 'Sure?', confirm: 'Yes', cancel: 'Keep it', danger: danger, run: function () { did.push('done'); } });
}
"""


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class TheQuestion(unittest.TestCase):
    def run_menu(self, script):
        return node(PAGE + MENU + script + "\nconsole.log(JSON.stringify({ did: did, open: !!MENU.el }));")

    def test_a_double_click_doesnt_answer_it(self):
        r = self.run_menu("ask(true); now += 200; MENU.el.list[0].click();")
        self.assertEqual({"did": [], "open": True}, r)

    def test_enter_twice_keeps_it(self):
        r = self.run_menu("ask(true); now += 200; key('Enter');")
        self.assertEqual({"did": [], "open": False}, r)

    def test_enter_held_down_is_one_press(self):
        r = self.run_menu("ask(true); now += 2000; key('ArrowUp'); key('Enter', true);")
        self.assertEqual({"did": [], "open": True}, r)

    def test_a_real_answer_works(self):
        self.assertEqual(["done"], self.run_menu("ask(true); now += 1000; MENU.el.list[0].click();")["did"])
        self.assertEqual(["done"], self.run_menu("ask(true); now += 1000; key('ArrowUp'); key('Enter');")["did"])

    def test_a_question_that_can_be_undone_is_as_before(self):
        self.assertEqual(["done"], self.run_menu("ask(false); now += 100; key('Enter');")["did"])


if __name__ == "__main__":
    unittest.main()
