"""Health: "Nothing needs a look. Radarr, Sonarr, Jellyfin and your providers
all answer" showed above "Radarr/Sonarr have 8 problems" (warnings), above
duplicates waiting for a decision, and before Radarr/Sonarr had been asked.

Run from the tentacle/ directory:  python -m unittest tests.test_dashboard_health_all_clear
"""
import unittest
from pathlib import Path

from dashboard_js import DOM_STUB, HAVE_NODE, functions, node


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class AllClear(unittest.TestCase):
    def shown(self, *alerts):
        calls = "".join("setHealthAlert('%s', %d, %s);" % (k, n, "true" if p else "false") for k, n, p in alerts)
        return node(DOM_STUB + "const _healthAlerts = {};\n"
                    + functions("app.js", ["setHealthAlert", "renderHealthBadge"]) + calls
                    + "process.stdout.write(JSON.stringify(document.getElementById('health-all-clear').style.display !== 'none'));")

    ASKED = (("arr", 0, False), ("providers", 0, True), ("jellyfin", 0, True))

    def test_control_all_asked_and_nothing_wrong(self):
        self.assertTrue(self.shown(*self.ASKED, ("duplicates", 0, False)))

    def test_not_above_radarr_warnings(self):
        self.assertFalse(self.shown(*self.ASKED, ("arr", 8, False)))

    def test_not_above_things_to_decide(self):
        self.assertFalse(self.shown(*self.ASKED, ("duplicates", 12, False)))

    def test_not_before_radarr_and_the_providers_were_asked(self):
        self.assertFalse(self.shown(("stale", 0, False), ("wrong", 0, False), ("duplicates", 0, False)))


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class TheReads(unittest.TestCase):
    """The real readers of the providers' and Radarr/Sonarr's state, on a page that said all is well."""

    def after(self, answer, call):
        """(all-clear shown, number in the menu shown)"""
        src = (Path(__file__).resolve().parents[1] / "static" / "js" / "app.js").read_text(encoding="utf-8")
        names = [n for n in ("setHealthAlert", "forgetHealthAlert", "renderHealthBadge", "loadProviderProblems",
                             "loadArrProblems", "_providerOffer") if "function %s(" % n in src]
        return tuple(node(
            DOM_STUB + "const _healthAlerts = {}; let _providerProblemsHidden = '', _arrProblemsHidden = '';\n"
            + "api = async () => { %s };\n" % answer + functions("app.js", names)
            + "for (const k of ['arr', 'providers', 'jellyfin']) setHealthAlert(k, 0, true);"
            + call + "().then(() => process.stdout.write(JSON.stringify(["
            + "document.getElementById('health-all-clear').style.display !== 'none',"
            + "document.getElementById('health-badge').style.display !== 'none'])));"))

    DOWN = "return { providers: [{ id: 1, name: 'TV', state: 'ok', channels_down: ['News One'] }] };"
    WELL = "return { providers: [{ id: 1, name: 'TV', state: 'ok', channels_down: [] }] };"

    def test_not_above_channels_that_dont_come_through(self):
        self.assertEqual((False, False), self.after(self.DOWN, "loadProviderProblems"))

    def test_not_after_a_read_that_failed(self):
        for call in ("loadProviderProblems", "loadArrProblems"):
            self.assertEqual((False, False), self.after("throw new Error('500');", call), call)

    def test_shown_when_all_is_well(self):
        self.assertEqual((True, False), self.after(self.WELL, "loadProviderProblems"))


if __name__ == "__main__":
    unittest.main()
