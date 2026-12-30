# Troubleshooting

Common issues and how to resolve them.

## Connection Issues

### "Cannot connect to Jellyfin" on login

- Verify the Jellyfin URL in Settings is correct and reachable
- Check that the Jellyfin API key is valid (Dashboard → API Keys)
- If using Docker networking, make sure the container name is correct
- The Settings page shows connection status badges — green means connected, red means unreachable

### Settings page shows red connection badges

Each service (Jellyfin, Radarr, Sonarr, TMDB) shows a green/red status:

- **Red** — URL is wrong, API key is invalid, or the service is unreachable
- **Green** — Connected successfully

Double-check the URL and API key for any red service. If using Docker container names, ensure they're on the same Docker network.

---

## Activity & Downloads

### Activity shows nothing while content is downloading

This is almost always a **category mismatch** between Radarr/Sonarr and your download client.

**Diagnosis:**

1. Open Radarr/Sonarr → Activity → Queue
2. If their queue is also empty, the download client category doesn't match

**Fix:**

1. In Radarr/Sonarr → Settings → Download Clients, note the category (e.g., `radarr`, `sonarr`)
2. In your download client (SABnzbd, qBittorrent, etc.), make sure that category exists
3. For SABnzbd: Settings → Categories → Add the category
4. For qBittorrent: The category is created automatically on first use

!!! tip "Quick check"
    If Radarr/Sonarr's own Activity → Queue shows the download with progress, but Tentacle doesn't — that's a different issue (likely Tentacle can't reach Radarr/Sonarr). Check the connection in Settings.

### A title sits under "Searching" for a long time

**Searching** lists titles Radarr/Sonarr are monitoring and that are already released, but that no download has started for yet. It shows how long each one has been waiting. Minutes is normal. Days usually means your indexers have no release that matches the quality profile. A movie still before its release date shows under **Upcoming Releases**, not here.

Searches you start in Radarr or Sonarr themselves (say, re-monitoring an episode and pressing Search) show up here within a few seconds, at the top of the list, with the wait counted from that search.

Episodes you pick (**Manage Episodes**, **Download More**) show up here the same way while Sonarr searches for them, also on a show you don't follow. Sonarr goes through them one at a time, so a long pick can take a while. Each episode moves to Downloading when it's grabbed, and the rest stay here. On a show you don't follow, Sonarr only looks for the picked episodes during that search, so the ones it finds nothing for drop off the list when the search ends.

Open the title from Activity (on the TV, select the card) to act on it:

- **Search again** asks Radarr/Sonarr to search right now (for a series, only the missing aired episodes).
- **Stop looking** (shows only) tells Sonarr to stop searching for the missing episodes and changes nothing else. Episodes you already have stay in Sonarr and Jellyfin. If you follow the show, new episodes are still grabbed as they air. When several episodes are missing, **Choose** lets you pick which ones to give up on, so Sonarr keeps looking for the rest. To undo it, open the show's **Manage Episodes** and tick the episodes again.
- **Remove from Radarr/Sonarr** deletes the title from Radarr/Sonarr together with its folder. It asks for a second press first. For a show with episodes already downloaded, the button says **Delete whole show** with the number of episodes on disk, because those files are deleted too. **Stop looking** is usually what you want there. A series that lives in your VOD folder is removed from Sonarr, but its VOD files are kept.

Admins can do this for any title; everyone else only for titles they requested.

#### Why hasn't it downloaded?

Radarr and Sonarr don't record why their automatic searches came up empty, so Tentacle asks them to search again and reads what comes back. On the dashboard use **Why? / Pick**; in Jellyfin open the title and choose **Why hasn't it downloaded? Check now**; on the TV use **Why? / Pick** in the title's dialog. It asks every indexer, so it can take up to a minute. The result is one of:

- **No releases found.** Nobody seems to have uploaded it yet, or your indexers didn't return it. Check your indexers (see below).
- **Usable releases found.** Radarr/Sonarr should grab one shortly.
- **Held back by your delay profile.** One will be grabbed when the delay ends.
- **None usable**, with the reasons counted, for example "9 quality not in your profile (best was HDTV-720p), 3 wrong size". Widening the quality profile or size limits in Radarr/Sonarr fixes this for next time.

For a show, the check covers its newest missing episode. Tentacle also runs this check by itself for titles that have been searching for 45 minutes or more, so the Searching card shows a short reason ("None usable: quality not in your profile") without you asking. It checks again after 12 hours, and each check that says the same as the last waits twice as long for the next (1 day, 2, 4, then weekly), because every check asks every indexer and many limit searches per day. What the checks found is kept when Tentacle restarts.

#### Not found yet

A title whose checks have found no release at all for three days moves from **Searching** to **Not found yet**, with how often and for how long it was searched ("Searched 4 times over 5 days. Nobody has uploaded it yet."). Nobody has to do anything: Radarr/Sonarr keep watching for new uploads, and Tentacle keeps checking, so when it turns up it downloads by itself and whoever asked for it is told when it's ready. If you no longer want it, **Cancel request** (on the dashboard; in Jellyfin and on the TV, open the title and remove it) takes it off your list, and out of Radarr/Sonarr unless someone else asked for it too. Titles whose releases were all turned down by your settings stay under **Searching** with the reasons, since those can be downloaded.

The check lists every release it found. **Download** (or **Download anyway** for one your settings turned down) sends that release straight to your download client, like Interactive Search in Radarr/Sonarr. The list goes stale after about half an hour; if a download says so, press **Check again**.

#### "Searches may not work right now"

Admins get this banner on **Health** when Radarr or Sonarr reports a problem that stops downloads: indexers failing, the download client unreachable, a root folder missing, Tentacle unable to reach Radarr/Sonarr at all, or under 20 GB (or 5%) free on the disk a root folder lives on. The messages are Radarr/Sonarr's own. The banner links to their fix-it pages, and **Hide** keeps it away until the problems change. Activity, which everyone uses, doesn't show it (on the dashboard, in Jellyfin or on the TV).

#### Coming up this week

Activity lists episodes of the shows Sonarr is monitoring that air in the next seven days, from Sonarr's calendar, with the day and time in your own time zone.

### A download is the wrong language, has burned-in subtitles or is broken

Use **Bad copy? Get another one**: in Jellyfin it's in the title's **⋯** menu (for a movie, or for a single downloaded episode), on the TV it's the **Bad copy?** button, and on the dashboard it's on the movie's detail, or the **↻** next to a downloaded episode. Tentacle marks the release the file came from as failed in Radarr/Sonarr (which blocklists it, so it isn't picked again), deletes the file and searches for a different one. The title shows under Activity → Searching until the new copy arrives, and whoever requested it is told when it's ready. Admins can do this for anything downloaded; everyone else for titles they requested. IPTV streams aren't downloads. For those, use **Wrong movie? Fix it**.

### A film's stream looks poor (blocky, low bitrate)

Use **Get a better copy** in the film's **⋯** menu in Jellyfin. It is offered for a film that plays from your IPTV provider and has no download yet. The dialog shows what Jellyfin knows about the stream (for example "1080p · 3.5 Mbps"; nothing until someone has played it) and lets you pick a quality profile from Radarr's list. Radarr then looks for a download; the stream keeps playing meanwhile. When the download is in, it takes the stream's place (if someone is watching the film just then, a little later, once they stop): watched state and progress move over, the stream's files go, and the nightly sync doesn't bring the stream back. The duplicates rule keeps it in every mode, also when the rule is off, and Radarr's entry gets the tag `tentacle-keep`, so a cleaner outside Tentacle (Janitorr's exclusion tags, for example) can be told to leave it. It is a request like any other: if your requests wait for an admin, this one does too. If nothing is found in 14 days you're told once; the stream plays as before and Radarr keeps looking. For a show, use **Download More** on the show's page: downloaded episodes replace their streams the same way.

### Discover or Activity says "Tentacle is busy" or "Can't reach Tentacle"

The Jellyfin plugin couldn't get an answer from the Tentacle dashboard, so it says why instead of showing an empty page:

| Message | What to check |
|---|---|
| Tentacle isn't set up yet | Set the Tentacle URL in the Jellyfin plugin's settings |
| Tentacle is busy and didn't answer in time | Usually temporary (for example, right after sign-in or during a sync). Try again in a moment |
| Tentacle didn't accept this account | Open the Tentacle dashboard once so setup finishes, then check that the account exists in Jellyfin |
| Can't reach Tentacle | Check that the Tentacle container is running and the plugin's Tentacle URL is correct |

### A title plays a completely different movie

Your IPTV provider labelled that stream wrong: its catalogue says one film, but the stream is another. Tentacle can only go by the provider's label, so the library shows the right poster and "In Library" while Play gives you something else. It also hides the real film: if you requested it, Radarr's search looks already satisfied.

Fix it from the title itself (admins only):

- **Jellyfin web:** open the title, **⋯ → Wrong movie? Fix it**
- **Android TV:** the **Wrong movie? Fix it** button on the title's page
- **Dashboard:** open the title in Library, **Wrong movie? Fix it**

Tentacle asks **which movie it really is** and suggests candidates. Once the title has been played, Jellyfin knows the stream's real length, and films of that length are listed first (a mislabelled stream is usually a similarly named film). Pick the right one and the copy becomes that film: the right metadata, same stream. The file stays where it is, so Jellyfin keeps the title and everyone's watched state, resume point, favourites and playlist entries; only its folder keeps the old label's name. (If a download shares that folder, the copy moves to the right film's own folder instead, or to `<Title (Year)> [tmdbid-N]` when another film already has that name.) Tentacle remembers the fix so the nightly sync keeps it. On the web and the dashboard you can also search for the title yourself.

**Not sure which film it is?** Two more clues help:

- **Audio language.** Jellyfin also records the language of the stream's audio. When the stream has a single audio language, films originally in that language get a **same language** badge and move up the list. The length still counts first: a film of exactly the stream's length comes before one in the same language that is a few minutes off, since a single audio track is often a dub. A stream with several audio tracks (an original plus dubs) says little about the film, so it isn't used.
- **Pictures from the stream.** **Not sure? Show pictures** grabs three stills from the stream, spread across its length, so you can see what it actually is before you pick. The pictures come straight from your provider, so they take a few seconds. If the provider only allows one stream at a time and someone is watching, try again later. They are cached for two weeks.

If you still can't tell, **Leave it for now** closes the panel and changes nothing. The title stays flagged under **Server → Health → Possible wrong movies**, so you can come back to it.

If it's none of them, **None of these — remove it** removes the copy and blocks that provider stream so it is never re-added. Either way, if you had requested the film on the label, Radarr keeps searching for it. Blocked streams are listed under **Server → Health → Possible wrong movies**, where you can unblock one.

Tentacle also flags likely cases itself, each night, without anyone playing them. It uses what your provider already tells it about each stream (no extra requests to the provider): the TMDB id many providers attach to a stream, the stream's length from the nightly stream check, and the name and year on the label. A title is flagged only when one of these disagrees with the film it's filed under, for example "your provider says this stream is “The Decline” (2020)", "plays 119 min — this film is 98 min", a different part number ("Film 2" filed as "Film") or a label year two or more years off. Once a title has been played, its real length is checked too. Flagged titles appear in **Server → Health → Possible wrong movies** with the reason, **Fix it** (the film the evidence points to is listed first) and **It's fine**. Admins get one message in Jellyfin when new titles are flagged. Nothing is changed automatically.

This check is for streamed films only: a downloaded film is the file Radarr picked for that exact film.

### Download progress stuck at 0%

Tentacle triggers `RefreshMonitoredDownloads` on Radarr/Sonarr every 5 seconds to get fresh progress. If progress stays at 0%, the download client may not be reporting progress correctly, or the download just started.

---

## Playlists

### Playlists not appearing in Jellyfin

1. Check that the Jellyfin API key is valid (Settings → green "Connected" badge)
2. Verify the playlist is toggled on (Jellyfin → Playlists page)
3. Check if the playlist has any matching content (empty playlists may not be created)
4. An invalid API key means playlists can't be created via the Jellyfin API

### Playlist content is wrong or outdated

Playlists are refreshed automatically but if something seems off:

1. Go to Jellyfin → Playlists
2. Toggle the playlist off and back on
3. This triggers a full re-sync of that playlist

### Custom playlist doesn't find all content

- **Genre/Rating/Year filters** query Jellyfin directly — they see all library content
- **Source/Source Tag filters** use Tentacle's tag system — they only see content Tentacle has tagged
- If you mixed both types, the query falls back to tag-based (which may be more restrictive)

---

## Home Screen

### Home screen not showing custom layout in Jellyfin

1. Verify the [Tentacle plugin](integrations/jellyfin-plugin.md) is installed
2. Check the Tentacle URL in plugin settings (Dashboard → Plugins → Tentacle)
3. Restart Jellyfin after installing the plugin
4. Hard refresh your browser (Ctrl+Shift+R)

### Home screen not updating after changes

The plugin caches home config for 5 seconds per user. After making changes:

1. Wait a few seconds
2. Refresh the Jellyfin page
3. If still not updated, clear plugin cache by visiting any page then returning to home

### Rows disappeared after a sync

If playlists were recreated during a sync (new Jellyfin playlist IDs), Tentacle remaps rows by name. If a playlist was renamed, the row may be lost. Re-add it from the Home Screen page.

---

## VOD / Streaming Provider

### Sync completes but no content appears in Jellyfin

1. Check that VOD volume mounts are correct: Health → Media folders should show green for `/media/vod/movies` and `/media/vod/shows`
2. Verify Jellyfin has a library pointing to the same folders
3. Run a Jellyfin library scan after VOD sync
4. Check if "Require TMDB Match" is enabled — unmatched content is skipped by default

### "No categories found" on provider

Click the Categories tab — Tentacle auto-fetches categories on first visit. If nothing loads:

1. Test the provider connection (click Test on the provider's card in Sources → IPTV providers)
2. Verify credentials are correct
3. Some providers may be temporarily unavailable

### A red banner says the provider is failing

Every hour Tentacle logs in to each provider once, on the address in use
(no test stream, and nothing at all while anything plays or records). When
the login fails twice in a row (two minutes apart), every dashboard page
shows a red banner. Its headline says which kind of trouble
it is ("IPTV Bears is down", "... is refusing this home's connection", "The
IPTV Bears account has expired", "Some channels aren't coming through"),
then the plain words everyone else sees and the technical reason below
([what each means](features/live-tv.md#when-the-provider-has-trouble)).
It goes away by itself once the check passes; **Check now** checks again at
once, **Hide** hides it until the reason changes. When live TV or a
recording starts during a check, a failure is confirmed by asking the
provider's address for its front page with no login, which uses no
connection.

When the provider has [other addresses](features/live-tv.md#several-addresses)
and the one in use fails, Tentacle logs in to the others (one at a time, no
stream) and the banner names the failing address and one that works, with
**Switch to ...** and **Keep ...**. Nothing changes until you choose:
**Switch** moves the provider to that address (nothing is imported again),
**Keep** leaves it and stops offering that address until the next failure.

What the syncs and live streams see counts too, with no extra connection:
when the provider refuses a library or channel sync, or a live stream, with
401/403 twice at least two minutes apart, the banner comes, even while a
recording runs. It clears by itself once a sync reads the provider again
(for a refused login) or a live channel plays for 10 seconds (for refused
streams), without **Check now**. A channel refused while another channel
of the same provider is playing or recording doesn't count: that channel is
likely not in your package.

| The banner says | Usually means |
|---|---|
| Provider refusing: 403 | The provider blocks your IP, the account has expired, or the server URL has moved. Ask the provider. |
| Provider refusing: 403 (Cloudflare error 1020) ... This home's connection is blocked | Cloudflare in front of the provider refuses your connection (1006-1008: your IP is banned; 1010: the player's User-Agent; 1020: a firewall rule). Another address of the provider, or ask them. |
| Provider's panel shows a database error | The provider's own server is broken; it passes by itself. |
| Provider refusing streams: 403 (the login still works) | IP block, or the account is over its connection limit (another device is using it). |
| Provider rejects the login | Wrong username or password, or the account has expired. Check them in Sources → IPTV providers. |
| Provider address not found (404) / answers with a web page | The server URL has moved, or a block page answers instead of the provider. |
| Provider server error (HTTP 5xx) | A problem on the provider's side; usually passes. |
| Provider unreachable | No answer, connection refused, or the name does not resolve: the provider is down or the URL is wrong. |
| Provider account expired on ... / Provider account is ... | What the provider itself reports about the account. |

**Alerts on your phone:** in Settings → Schedule & notifications → Pushover, enter an
application token (create an application at pushover.net) and your user
key, Save, then press **Send test**. Tentacle then sends one message when a
provider starts failing and one when it works again.

**For a monitor** (Uptime Kuma, rmnk, ...): `GET /api/provider-status`
needs no sign-in and answers 200 `{"status": "ok"}`, or 503 with the
reasons and the kind of each (`case`: down, blocked, account, offline, other) while
a provider is failing. It names no provider and carries no URL or login.

### An episode stops, shows the backdrop and jumps to the next one

The provider dropped the connection mid-episode. A `.strm` that points
straight at the provider is read by Jellyfin's ffmpeg in one long
connection; when the provider closes it early, ffmpeg logs `partial file`
or `Stream ends prematurely`, then exits as if the file had ended.
Jellyfin takes that as the end of the episode and autoplays the next one.

Tentacle prevents this by default: films and episodes play through
Tentacle (`/api/vod/...` in the `.strm` files), which reconnects to the
provider and carries on from the byte where it stopped, so the player never
sees the drop. If it still happens:

- Open a `.strm` file: if it holds the provider's address instead of
  `/api/vod/`, Tentacle did not know an address Jellyfin can reach it at.
  The log says so (`VOD keeps direct provider links`). Check the Jellyfin
  plugin's Tentacle URL, or set `vod_base_url`; the files are rewritten a
  minute and a half after Tentacle starts, and at every sync.
- The setting `vod_via_tentacle_enabled` set to `false` turns this off on
  purpose.
- Xtream providers play through Tentacle, and so do the films of a playlist (M3U) whose links are an Xtream panel's; any other playlist link is kept as it is.

### VOD content missing metadata

If titles appear without posters or proper names:

- The TMDB match may have failed — check the provider's title naming
- Provider prefixes (NF -, AMZ -, etc.) are stripped automatically, but unusual prefixes may not be recognized
- Disable "Require TMDB Match" to see unmatched titles, then verify they exist on TMDB

---

## Live TV

### Channels not appearing in Jellyfin

1. Verify the HDHomeRun tuner is added in Jellyfin (Dashboard → Live TV → Tuner Devices)
2. Make sure channels are enabled in Tentacle (not just the groups)
3. Save Tentacle's address in **Settings → Services**, then click **Update TV guide** on Sources → Live TV → More → Every channel the provider lists — when it finishes, Tentacle recreates the XMLTV listing provider in Jellyfin, forcing a full channel remap
4. Simply refreshing guide data in Jellyfin alone won't pick up new channels

### No EPG data for channels

1. Run an EPG sync in Tentacle (usually auto-chains after channel sync)
2. In Jellyfin, refresh the TV guide
3. EPG badges in Tentacle show "Has EPG" / "No EPG" based on actual data — if "No EPG", the provider may not have guide data for that channel
4. If the guide download fails (the provider refuses it, times out or sends a broken feed), Tentacle keeps the old guide and tries again after 5, 15 and 30 minutes, then every hour until it works. If it still fails after 6 hours, or the stored guide runs out, admins get a message in Jellyfin (and on Pushover when it's set up) and the dashboard shows it

### Streams not playing

1. Check if your provider requires a specific User-Agent — set it in the provider settings
2. Tentacle proxies streams and handles HLS-to-MPEG-TS conversion, but some streams may have compatibility issues
3. Try playing the stream URL directly in VLC to isolate the issue

---

## Plugin

### Discover tab not appearing in Jellyfin

1. Enable it in Tentacle: Jellyfin → Discover → toggle "Show in Jellyfin"
2. The plugin re-checks this setting on every page visit — just refresh Jellyfin
3. Verify the plugin is installed and Tentacle URL is configured

### "Add to Radarr/Sonarr" fails from Jellyfin Discover tab

The failure message says why — read it first, it names the actual cause
("Radarr refused it: …", "Sonarr could not find this show in its TVDB metadata
source", "Could not read Radarr's root folders…"). The common ones:

| Message | What to do |
|---------|-----------|
| Could not read Radarr's/Sonarr's root folders | The *arr was busy or down. Nothing was added — retry in a moment. |
| Sonarr could not find this show in its TVDB metadata source | The show isn't on TheTVDB yet (usually very new). Nothing you can fix in Tentacle. |
| Pick a default Radarr/Sonarr quality profile in Tentacle's settings | Pick one under Radarr/Sonarr in Settings → Services. Tentacle won't guess. |
| Requests aren't set up yet / aren't working right now: an admin has to… | What a non-admin sees for the same problems (they can't open Settings). An admin fixes it as in the rows around this one. |
| the root folder Tentacle used does not exist | Add a root folder in the *arr (Settings → Media Management), or pick another default root folder in Settings → Services. |
| the quality profile Tentacle used no longer exists / Your default quality profile no longer exists | Pick another default in Settings → Services. |
| another series/movie is already using that folder | A folder collision in the *arr — rename or remove the existing one. |

If it's an authorization problem instead, the plugin passes the Jellyfin user ID
for admin verification:

1. Make sure you're logged in as an admin user in Jellyfin
2. Check that the user has admin permissions in Tentacle (People)
3. Verify Radarr/Sonarr connections in Tentacle Settings

!!! tip "A slow *arr is no longer reported as a failure"
    Radarr and Sonarr do a metadata refresh, artwork download and disk scan
    before answering an add, which on a large library can take well over a
    minute. Tentacle waits up to 90 seconds and, if it still times out, checks
    whether the title landed anyway before reporting anything.

### Plugin shows old version

1. Check for updates in Jellyfin → Dashboard → Plugins → Catalog
2. Restart Jellyfin to apply the update
3. Hard refresh browser (Ctrl+Shift+R) to clear cached JS/CSS

---

## Webhooks

### Webhooks not triggering

1. Verify the webhook URL uses the internal IP: `http://<tentacle-ip>:8888/api/radarr/webhook`
2. Don't use external/Cloudflare tunnel URLs — webhooks must reach Tentacle directly
3. Check that all required triggers are enabled in Radarr/Sonarr
4. Use the webhook test in Settings → Services to verify

### Webhook test fails from browser

The test is proxied through the Tentacle backend to avoid mixed-content issues (HTTPS page → HTTP webhook). If the test still fails, Tentacle can't reach the webhook URL configured in Radarr/Sonarr.

---

## Docker & General

### Container won't start

Check logs:

```bash
docker logs tentacle
```

Common causes:

- Port 8888 already in use
- Volume mount paths don't exist on the host
- Permission issues on the data directory

### Database issues after update

The SQLite database at `/data/tentacle.db` is migrated automatically. If you encounter issues after an update:

1. Check logs for migration errors
2. As a last resort, back up and delete the database for a fresh start

### Stale files banner on dashboard

If Tentacle detects `.strm` files in VOD folders but has an empty database (e.g., migrating from another tool), it shows a banner. Either:

- **Delete and start fresh** — Recommended, lets Tentacle create properly tagged files
- **Dismiss** — Keeps old files (they won't have proper metadata/tags)

---

## Viewing Logs

```bash
# Follow logs in real time
docker logs -f tentacle

# Last 100 lines
docker logs --tail 100 tentacle

# Logs from the last hour
docker logs --since 1h tentacle
```

Look for `ERROR` or `WARNING` level messages for clues about issues.
