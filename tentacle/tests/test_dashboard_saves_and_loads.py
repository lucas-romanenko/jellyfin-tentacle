"""Dashboard: a save never drops or doubles a choice, a failed load says so.

- Subtitles & skipping: a choice made while the one before was still saving
  was dropped.
- Library: a slow answer to an older search painted over the newer one; a
  failed or doubled "Load more" lost or mixed 48 titles without a word.
- A second click on Save while the first was on its way added a list twice.
- The notifications switch showed "on" for a change the server refused.

Runs the real functions under node with a stub page. Skipped without node.
Run from the tentacle/ directory:  python -m unittest tests.test_dashboard_saves_and_loads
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
class Watching(unittest.TestCase):
    FILES = [("watching.js", ["wchSave", "wchAddLanguage"])]
    EXTRA = (re.search(r"^const wch = .*$", (JS / "watching.js").read_text(encoding="utf-8"), re.M).group(0) +
             "\nfunction wchRender() {} function _wchStatus() {}\n"
             "const srv = { subtitle_languages: ['eng'], skip_intro: 'button', skip_credits: 'button' };\n"
             "const answer = p => { Object.assign(srv, JSON.parse(p.body)); p.res({ ...srv }); };\n"
             "wch.data = { ...srv };\n")

    def test_a_choice_made_while_saving_is_saved_too(self):
        out = run(self.FILES, """
          wchSave({ skip_intro: 'auto' }); wchSave({ skip_credits: 'auto' });
          while (pending.length) { answer(pending.shift()); await settle(); }
          out.srv = srv; out.shown = wch.data; out.busy = wch.busy;""", self.EXTRA)
        self.assertEqual(out["srv"]["skip_intro"], "auto")
        self.assertEqual(out["srv"]["skip_credits"], "auto")
        self.assertEqual(out["shown"], out["srv"])
        self.assertFalse(out["busy"])

    def test_two_languages_added_quickly_both_stay(self):
        out = run(self.FILES, """
          wchAddLanguage('lit'); wchAddLanguage('fre');
          while (pending.length) { answer(pending.shift()); await settle(); }
          out.langs = srv.subtitle_languages;""", self.EXTRA)
        self.assertEqual(out["langs"], ["eng", "lit", "fre"])

    def test_a_refused_choice_goes_back_to_what_is_saved(self):
        out = run(self.FILES, """
          wchSave({ skip_intro: 'auto' }); pending.shift().rej(new Error('no')); await settle();
          out.shown = wch.data.skip_intro; out.toasts = toasts;""", self.EXTRA)
        self.assertEqual(out["shown"], "button")
        self.assertEqual(out["toasts"], [["no", "error"]])


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class Library(unittest.TestCase):
    @staticmethod
    def files():
        names = ["_libParams", "fetchLibraryPage", "loadMoreLibrary", "escapeAttr"]
        if "function _loadFailed(" in (JS / "pages.js").read_text(encoding="utf-8"):
            names.append("_loadFailed")
        return [("pages.js", names)]
    EXTRA = ("function renderLibCard(i) { return `<b>${i.title}</b>`; } function renderSourceOptions() {}\n"
             "const page = (total, ...t) => ({ total, items: t.map(title => ({ title })), source_breakdown: {} });\n"
             "const grid = () => (written['lib-grid'] || []);\n")

    def test_an_older_slow_answer_does_not_replace_the_newer(self):
        out = run(self.files(), """
          const box = document.getElementById('lib-search');
          box.value = 'a'; fetchLibraryPage(); box.value = 'ab'; fetchLibraryPage();
          pending[1].res(page(1, 'Abba')); await settle();
          pending[0].res(page(2, 'Alpha', 'Avatar')); await settle();
          out.items = pages.lib.items.map(i => i.title); out.grid = grid().join('');""", self.EXTRA)
        self.assertEqual(out["items"], ["Abba"])
        self.assertNotIn("Avatar", out["grid"])

    def test_a_failed_load_more_says_so_and_the_next_one_gets_the_same_titles(self):
        out = run(self.files(), """
          fetchLibraryPage(); pending.shift().res(page(6, 'A', 'B')); await settle();
          loadMoreLibrary(); pending.shift().rej(new Error('x')); await settle();
          out.toasts = toasts.length;
          loadMoreLibrary(); out.url = pending[0].url;""", self.EXTRA)
        self.assertEqual(out["toasts"], 1)
        self.assertIn("offset=2", out["url"])

    def test_a_double_click_on_load_more_asks_once(self):
        out = run(self.files(), """
          fetchLibraryPage(); pending.shift().res(page(6, 'A', 'B')); await settle();
          loadMoreLibrary(); loadMoreLibrary(); out.n = pending.length;
          pending.shift().res(page(6, 'C', 'D')); await settle();
          loadMoreLibrary(); out.url = pending[0].url;""", self.EXTRA)
        self.assertEqual(out["n"], 1)
        self.assertIn("offset=4", out["url"])

    def test_no_match_does_not_tell_a_family_member_to_run_a_sync(self):
        out = run(self.files(), """
          document.getElementById('lib-search').value = 'zzz'; fetchLibraryPage();
          pending.shift().res(page(0)); await settle(); out.grid = grid().slice(-1)[0];""", self.EXTRA)
        self.assertNotIn("Run a sync", out["grid"])
        self.assertIn("No titles match", out["grid"])


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class SavesOnce(unittest.TestCase):
    def test_a_double_click_adds_one_list(self):
        app = (JS / "app.js").read_text(encoding="utf-8")
        files = [("pages.js", ["saveQuickList"])]
        extra = "function loadListCards() {}\n"
        if "function saveOnce(" in app:
            files.append(("app.js", ["saveOnce"]))
            extra += "const _savesRunning = new Set();\n"
        out = run(files, """
          for (const f of ['name', 'url', 'tag', 'type']) document.getElementById('quick-list-' + f).value = 'x';
          saveQuickList(); saveQuickList(); out.posts = pending.length;
          pending[0].res({ id: 1 }); await settle();
          for (const f of ['name', 'url', 'tag']) document.getElementById('quick-list-' + f).value = 'y';
          const n = pending.length; saveQuickList(); out.next = pending.length - n;""", extra)
        self.assertEqual(out["posts"], 1)
        self.assertEqual(out["next"], 1)


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class Notifications(unittest.TestCase):
    FILES = [("pages.js", ["toggleNotificationsFromCheckbox", "updateNotifSlider"])]

    def test_a_refused_change_goes_back_and_says_so(self):
        out = run(self.FILES, """
          const c = document.getElementById('notif-enabled-checkbox'); c.checked = false;
          toggleNotificationsFromCheckbox(false); pending.shift().rej(new Error('no')); await settle();
          out.shown = c.checked; out.toasts = toasts.length;""")
        self.assertTrue(out["shown"])
        self.assertEqual(out["toasts"], 1)

    def test_off_means_off_when_another_tab_switched_it_first(self):
        out = run(self.FILES, """
          let on = false;                       // the other tab switched it off
          const c = document.getElementById('notif-enabled-checkbox'); c.checked = false;
          toggleNotificationsFromCheckbox(false);
          while (pending.length) { on = !on; pending.shift().res({ notifications_enabled: on }); await settle(); }
          out.on = on; out.shown = c.checked;""")
        self.assertFalse(out["on"])
        self.assertFalse(out["shown"])


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class NewGroups(unittest.TestCase):
    FILES = [("newgroups.js", ["nfpLook"])]
    EXTRA = r"""
const nfp = { groups: [{ id: 1 }, { id: 2 }], ticked: new Set([2]), looking: [], channels: [{ key: 'old' }],
              stepGroups: [], picked: new Set(['old']), poll: null };
window.scrollTo = () => {}; function nfpRenderChannels() {} function _nfpPickedLine() {}
function escHtml(s) { return String(s); }
"""

    def test_a_failed_read_leaves_no_ticks_of_the_groups_before(self):
        out = run(self.FILES, """
          nfpLook(); pending.shift().rej(new Error('down')); await settle();
          out.picked = [...nfp.picked]; out.channels = nfp.channels.length;
          out.disabled = document.getElementById('nfp-add-btn').disabled;""", self.EXTRA)
        self.assertEqual(out["picked"], [])
        self.assertEqual(out["channels"], 0)
        self.assertTrue(out["disabled"])

    def test_a_late_answer_for_other_groups_is_dropped(self):
        out = run(self.FILES, """
          nfpLook(); nfp.ticked = new Set([1]); nfpLook();
          pending[1].res({ channels: [{ key: 'one' }], groups: [] }); await settle();
          pending[0].res({ channels: [{ key: 'two' }], groups: [] }); await settle();
          out.channels = nfp.channels.map(c => c.key);""", self.EXTRA)
        self.assertEqual(out["channels"], ["one"])


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class ProviderPicks(unittest.TestCase):
    """Sources -> Providers: ticked categories, and Save, with a second admin."""
    @staticmethod
    def files():
        src = (JS / "sources.js").read_text(encoding="utf-8")
        names = ["_loadProviderCats", "provCatsSave", "provCatToggle", "_provCatsShown"]
        names += [n for n in ("_provUnsaved", "_provTake", "_provSaved") if f"function {n}(" in src]
        return [("sources.js", names)]
    EXTRA = """
const _PROV_PICK = { cats: 'whitelisted', groups: 'enabled' };
const srcState = { cats: {}, groups: {}, catFilter: {}, open: {}, saved: { cats: {}, groups: {} } };
function _updateCatsSummary() {}
const db = { 1: true, 2: false, 3: false };
const rows = () => Object.keys(db).map(id => ({ id: Number(id), name: 'c' + id, type: 'movie', whitelisted: db[id] }));
async function serve() { while (pending.length) { const p = pending.shift();
  if (p.method === 'POST') { for (const id of p.body.category_ids) db[id] = p.body.whitelisted; p.res({}); } else p.res(rows());
  await settle(); } }
"""

    def test_reading_the_card_again_keeps_unsaved_ticks(self):
        out = run(self.files(), """
          _loadProviderCats(7); await serve(); provCatToggle(7, 2, true); provCatToggle(7, 1, false);
          _loadProviderCats(7); await serve();
          out.on = srcState.cats[7].filter(c => c.whitelisted).map(c => c.id);""", self.EXTRA)
        self.assertEqual(out["on"], [2])

    def test_save_leaves_what_someone_else_changed(self):
        out = run(self.files(), """
          _loadProviderCats(7); await serve(); provCatToggle(7, 2, true);
          db[3] = true;                       // the other admin saved category 3
          provCatsSave(7); await serve(); out.db = { ...db };
          provCatToggle(7, 2, false); provCatsSave(7); await serve(); out.off = db[2];""", self.EXTRA)
        self.assertEqual(out["db"], {"1": True, "2": True, "3": True})
        self.assertFalse(out["off"])


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class Activity(unittest.TestCase):
    def test_a_first_failure_is_said_instead_of_loading_for_ever(self):
        names = ["loadActivity", "escapeAttr"]
        if "function _loadFailed(" in (JS / "pages.js").read_text(encoding="utf-8"):
            names.append("_loadFailed")
        out = run([("pages.js", names)], """
          const box = document.getElementById('activity-content');
          loadActivity(); await settle(); out.first = box.innerHTML;
          _activityData = { downloads: [] }; box.innerHTML = 'cards'; loadActivity(); await settle(); out.later = box.innerHTML;""",
                  "let _activitySeq = 0, _activityShownSeq = 0, _activityData = null; function renderActivity() {}\n"
                  "async function _fetchActivity() { throw new Error('x'); }\n")
        self.assertIn("Try again", out["first"])
        self.assertEqual(out["later"], "cards")      # a missed poll leaves what is on screen


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class Answers(unittest.TestCase):
    """What a person reads when the server does not answer, or refuses."""
    def ask(self, fetch, call="api('/api/x')", names=("api",)):
        return node(DOM_STUB + """
          const state = {}, toasts = []; let stopped = 0, shown = 0;
          function stopAllPolling() { stopped++; } function showLoginOverlay() { shown++; }
          function toast(m, k) { toasts.push(k); }
          const fetch = async () => { %s };
        """ % fetch + functions("app.js", names) + """
          (async () => { const out = {};
            try { await %s; } catch (e) { out.message = e.message; out.name = e.name; }
            out.toasts = toasts; out.stopped = stopped; out.shown = shown;
            process.stdout.write(JSON.stringify(out)); })();""" % call)

    def test_no_answer_is_said_in_words(self):
        out = self.ask("throw new TypeError('Failed to fetch')")
        self.assertNotIn("Failed to fetch", out["message"])
        self.assertEqual(out["name"], "TypeError")   # the live feed looks at the name

    def test_a_refused_form_is_readable(self):
        out = self.ask("return { ok: false, status: 422, json: async () => ({ detail: [{ msg: 'Too long' }] }) }")
        self.assertEqual(out["message"], "Too long")

    def test_a_failed_sign_out_says_so_and_changes_nothing(self):
        out = self.ask("throw new TypeError('Failed to fetch')", "doLogout()", ("doLogout",))
        self.assertEqual((out["toasts"], out["stopped"], out["shown"]), (["error"], 0, 0))

    def test_control_sign_out(self):
        out = self.ask("return { ok: true, status: 200 }", "doLogout()", ("doLogout",))
        self.assertEqual((out["toasts"], out["stopped"], out["shown"]), ([], 1, 1))


if __name__ == "__main__":
    unittest.main()
