"""Sources -> YouTube: Save after the saved settings failed to load sent an
empty proxy and API key, which replaced the saved ones.

Runs the real functions under node with a stub page. Skipped without node.
Run from the tentacle/ directory:  python -m unittest tests.test_dashboard_youtube_traffic_unloaded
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
class YouTubeTraffic(unittest.TestCase):
    FILES = [("pages.js", ["ytLoadTraffic", "ytSaveTraffic"])]
    EXTRA = "let _ytTraffic = null; function ytShowTraffic() {}\n"
    SAVED = "{ background_checks: true, interval_minutes: 90, min_interval_minutes: 30, api_key: 'k', proxy: 'http://vpn:8888' }"

    def test_nothing_is_saved_over_settings_that_never_loaded(self):
        out = run(self.FILES, """
          ytLoadTraffic(); pending.shift().rej(new Error('down')); await settle();
          ytSaveTraffic(); await settle();
          out.first = pending.map(p => p.method);
          pending.shift().res(%s); await settle();
          out.posts = pending.filter(p => p.method === 'POST').length;
          out.proxy = document.getElementById('yt-proxy').value; out.toasts = toasts.length;""" % self.SAVED, self.EXTRA)
        self.assertEqual(out["first"], ["GET"])
        self.assertEqual(out["posts"], 0)
        self.assertEqual(out["proxy"], "http://vpn:8888")
        self.assertEqual(out["toasts"], 1)

    def test_control_a_loaded_form_saves_what_is_on_screen(self):
        out = run(self.FILES, """
          ytLoadTraffic(); pending.shift().res(%s); await settle();
          ytSaveTraffic(); await settle(); out.body = pending[0].body;""" % self.SAVED, self.EXTRA)
        self.assertEqual(out["body"]["proxy"], "http://vpn:8888")
        self.assertEqual(out["body"]["interval_minutes"], 90)


if __name__ == "__main__":
    unittest.main()
