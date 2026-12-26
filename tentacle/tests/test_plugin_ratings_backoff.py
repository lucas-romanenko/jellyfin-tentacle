"""Ratings in Jellyfin Web: one wait while Tentacle doesn't answer, and not all
fetched again at every playlist change.

Run from the tentacle/ directory:  python -m unittest discover -s tests

Source-level: the repository has no C# test project.

- A home page asks for one rating per card. The MDBList key and the TMDB token
  come from Tentacle, read behind a lock with a 10 s timeout, and a failure was
  not remembered: with Tentacle hung, N cards took N x 10 s, holding the
  browser's connections to Jellyfin meanwhile. TentacleConfigController already
  waits RetryAfterFailure (#258); the two rating proxies must too.
- `/Tentacle/Refresh` without a user runs at every playlist change of anyone
  and emptied the 7-day ratings cache, so every home page fetched all its
  ratings again, each one a request on the MDBList key's daily limit.
"""
import re
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "tentacle-plugin"


def _code(rel: str) -> str:
    return re.sub(r"//[^\n]*", "", (PLUGIN / rel).read_text(encoding="utf-8"))


def _method(src: str, signature: str) -> str:
    start = src.index(signature)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
        if depth == 0:
            return src[start:i]


KEYS = {
    "Api/MdbListController.cs": ("private async Task<string?> GetMdbListApiKey()", "_cachedApiKey"),
    "Api/TmdbRatingsController.cs": ("private async Task<string?> GetTmdbToken()", "_cachedToken"),
}


class OneWait(unittest.TestCase):
    def test_a_failed_read_is_not_repeated_at_once(self):
        for rel, (sig, last) in KEYS.items():
            get = _method(_code(rel), sig)
            asked = get.index("GetSecuredStringAsync(")
            self.assertRegex(get[:asked], rf"if \(DateTime\.UtcNow < _retryAfter\)\s*\{{?\s*return {last};",
                             f"{rel}: every waiting request asks a hung Tentacle again, 10 s each")
            failed = get[get.index("catch (Exception ex)"):]
            self.assertIn("_retryAfter = DateTime.UtcNow.Add(RetryAfterFailure)", failed)
            self.assertIn(f"return {last};", failed, "the last known key is used while Tentacle can't be read")

    def test_one_persons_refused_token_does_not_stop_the_others(self):
        for rel, (sig, _) in KEYS.items():
            get = _method(_code(rel), sig)
            refused = get[get.index("Unauthorized or HttpStatusCode.Forbidden"):get.index("catch (Exception ex)")]
            self.assertNotIn("_retryAfter", refused)

    def test_a_refresh_from_tentacle_asks_again(self):
        for rel in KEYS:
            clear = _method(_code(rel), "public static void ClearSettingsCache()")
            self.assertIn("_retryAfter = DateTime.MinValue", clear)


class RatingsStay(unittest.TestCase):
    def test_a_playlist_change_keeps_the_ratings(self):
        refresh = _method(_code("Api/TentacleController.cs"), "public async Task<ActionResult> Refresh(")
        self.assertNotIn("MdbListCacheService.Clear()", refresh)
        clear = _method(_code("Api/TmdbRatingsController.cs"), "public static void ClearSettingsCache()")
        self.assertNotIn("_episodeCache", clear)
        self.assertNotIn("_seasonCache", clear)

    def test_the_caches_are_bounded(self):
        self.assertIn("_cache.Count >= MaxEntries", _method(_code("Services/MdbListCacheService.cs"), "public static void Set("))
        self.assertIn("cache.Count >= 5000", _method(_code("Api/TmdbRatingsController.cs"), "private static void Keep("))

    def test_a_used_up_mdblist_key_is_left_alone_for_a_while(self):
        get = _method(_code("Api/MdbListController.cs"), "public async Task<ActionResult> GetRatings(")
        self.assertLess(get.index("DateTime.UtcNow < _limitedUntil"), get.index("client.GetAsync(url)"))
        self.assertIn("_limitedUntil = DateTime.UtcNow.Add(RetryAfterLimit)", get)


if __name__ == "__main__":
    unittest.main()
