"""Settings -> Backup & restore: Restore pressed right after picking Replace went
out without the question about what would be removed.

Runs the real functions under node with a stub page. Skipped without node.
Run from the tentacle/ directory:  python -m unittest tests.test_dashboard_restore_waits_for_preview
"""
import json
import re
import unittest

from dashboard_js import DOM_STUB, HAVE_NODE, JS, functions, node

PRE = DOM_STUB + r"""
const toasts = [];
function toast(m, kind) { toasts.push([String(m), kind || 'success']); return { remove() {} }; }
const pending = [];
function api(url, opts) { return new Promise((res, rej) => pending.push({ url, body: opts && opts.body, method: (opts && opts.method) || 'GET', res, rej })); }
async function settle() { for (let i = 0; i < 60; i++) await null; }
const state = { currentUser: { is_admin: false } };
const pages = { lib: { type: 'all', src: 'all', sort: 'date_desc', offset: 0, limit: 2, items: [], total: 0 } };
"""


def run(files, body, extra=""):
    src = "\n".join(functions(f, names) for f, names in files)
    return node(PRE + extra + src + "\n(async () => {\nconst out = {};\n" + body +
                "\nprocess.stdout.write(JSON.stringify(out));\n})();")


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class Restore(unittest.TestCase):
    """Backup & restore: Replace, then Restore before its preview arrived."""
    FILES = [("backup.js", ["_bkBody", "bkReplace", "bkPreview", "bkRestore"])]
    EXTRA = (r"""
const asked = []; const confirm = m => { asked.push(m); return false; };
function _bkRenderRestore() {} async function bkLoad() {}
const _bkN = n => String(n), _bkLabel = id => id;
const file = { parts: ['lists'], people: [] };
const seen = removed => ({ file, providers: [], parts: { lists: { added: 1, changed: 0, removed } } });
const bk = { info: {}, src: { snapshot: 's' }, parts: { lists: { on: true, replace: false } }, people: null,
             providers: {}, preview: seen(0), seq: 0, busy: false, stale: false };
""")

    def test_replace_is_never_restored_without_the_question(self):
        out = run(self.FILES, """
          bkReplace('lists', true); bkRestore(); await settle();
          out.restored = pending.filter(p => p.url.endsWith('/restore')).length;
          pending[0].res(seen(5)); await settle(); bkRestore(); await settle();
          out.asked = asked.length; out.after = pending.filter(p => p.url.endsWith('/restore')).length;""", self.EXTRA)
        self.assertEqual(out["restored"], 0)
        self.assertEqual(out["asked"], 1)
        self.assertEqual(out["after"], 0)


if __name__ == "__main__":
    unittest.main()
