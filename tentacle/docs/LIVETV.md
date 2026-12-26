# Tentacle Live TV / IPTV Module

## GOAL

Add universal Live TV / IPTV capabilities to Tentacle so anyone can set up their IPTV provider and watch live TV through Jellyfin. This completely replaces Threadfin. Tentacle becomes the single tool — VOD sync, library management, AND live TV — all in one.

## CURRENT STATUS

Live TV is **fully working**:
- ✅ Channel guide data (EPG) displays in the UI and Jellyfin web client
- ✅ Channel logos/images show correctly
- ✅ HDHomeRun discover.json and lineup.json endpoints work
- ✅ Streams play in Jellyfin via HLS-to-MPEG-TS proxy
- ✅ Provider API (player_api.php) works — account active, channels sync
- ✅ EPG sync: full XMLTV download, disk-cached 8h, stream-parsed for ALL provider channels (not just enabled)
- ✅ EPG dedup within batch (UNIQUE constraint safe)
- ✅ discover.json uses correct BaseURL (from Host header or `hdhr_base_url` setting)
- ✅ VOD and Live TV providers fully separated (same table, `live_tv_enabled` flag)
- ✅ EPG status badges in UI (Has EPG / No EPG) — based on actual program data in DB (`EPGProgram` table), with filter dropdown
- ✅ Channel sync auto-chains into EPG sync — badges are accurate immediately when viewing channels
- ✅ Toggle controls fixed (read state from DOM, not baked-in value)
- ✅ Bulk Enable All / Disable All respects group, search, and EPG filters
- ✅ Stable channel numbering via stream_id (no shifting when channels added/removed)
- ✅ Auto Jellyfin guide refresh after EPG sync (delete+recreate listing provider + RefreshGuide)
- ✅ One-click "Refresh Jellyfin" — auto-detects missing EPG for newly-enabled channels and syncs inline
- ✅ Adding new channels: enable → Refresh Jellyfin → done (EPG data already in DB from first sync)
- ✅ Shared EPG IDs: multiple channels with same `epg_channel_id` all get programs in XMLTV (one-to-many mapping)
- ✅ Stream proxy uses `async with` for httpx clients — no connection leaks
- ✅ Thread-safe sync status with `threading.Lock()`
- ✅ Server address persistence with locked/edit toggle in Jellyfin Setup tab
- ✅ Channel counts shown per group during group sync (before channel sync)
- ✅ EPG timezone offset parsing (converts to UTC correctly)

## HOW STREAMING WORKS

Some IPTV providers are behind Cloudflare. In those cases, `.ts` streams may be blocked (302 → `cloudflare-terms-of-service-abuse.com`). `.m3u8` requests typically get a valid 302 redirect to a tokenized URL on the real streaming server.

**The redirect chain:**
1. `http://PROVIDER/live/USER/PASS/STREAM_ID.m3u8` → 302 redirect
2. `http://RANDOM_SERVER.us9.ip2-st15.me:80/live/play/BASE64_TOKEN/STREAM_ID` → 200 OK
3. Returns HLS playlist (`#EXTM3U`) with relative `.ts` chunk paths like `/hls/HASH/STREAM_ID_407.ts`

**Stream proxy strategy (what we do):**
1. `live_stream_url()` in `xtream_client.py` uses `.m3u8` extension (not `.ts`)
2. Stream proxy at `/api/live/stream/{channel_id}` follows the 302 chain with TiviMate UA
3. Probes the tokenized URL — checks content type
4. If raw TS/binary: pipes bytes directly to Jellyfin
5. If HLS: fetches m3u8 playlist, downloads `.ts` chunks continuously, pipes as raw MPEG-TS
6. Jellyfin's HDHomeRun tuner expects continuous MPEG-TS bytes — it cannot handle HLS playlists

**Why this matters:** Jellyfin's HDHomeRun tuner implementation speaks MPEG-TS only. Returning an m3u8 playlist (even with rewritten absolute URLs) doesn't work — Jellyfin doesn't know how to consume HLS through the HDHomeRun interface. The proxy must consume HLS and output raw TS bytes.

**BaseURL fix:** `discover.json`, `lineup.json`, and `device.xml` derive BaseURL from the `hdhr_base_url` setting if configured, otherwise from the request's `Host` header (not `request.base_url` which returns `localhost` inside Docker).

**EPG fix:** EPG sync deduplicates entries within each batch using a `seen_epg` set keyed on `(channel_id, start)` to prevent UNIQUE constraint crashes.

## CHANNEL NUMBERING

**Uses provider's `stream_id` as stable channel number.** This ensures channel IDs never shift when channels are added/removed.

- In lineup.json: `GuideNumber` = `stream_id` (or fallback to channel DB `id`)
- In XMLTV: channel `id` attribute = same `stream_id`
- Jellyfin auto-maps channels to XMLTV by matching GuideNumber to channel id
- Old approach (sequential 1, 2, 3...) caused stale cache issues — adding channels shifted all numbers, Jellyfin showed wrong logos from cached data

## EPG SYNC FLOW

1. Get ALL provider channels (not just enabled)
2. Determine XMLTV URL (provider's `epg_url` override, or Xtream `get_xmltv_url()`)
3. Stream-parse XMLTV (memory-efficient `ET.iterparse()`, the root emptied after each programme):
   - Download full XMLTV from provider (8-hour disk cache at `/data/xmltv_cache/`)
   - Read the feed's `<channel>` list first (the DTD puts it before the programmes) and match
     every channel to a feed channel (`services/epg_match.py`), in this order:
     1. `epg_id_override`, the admin's own guide id (never touched by a sync);
     2. the provider's tvg-id (`epg_channel_id`), when the feed carries it;
     3. the channel name, normalised by `services/channel_names.py` (country tag, superscripts,
        accents and HD/FHD/RAW markers folded), and only when the normalised name is unique on both
        sides. An ambiguous name is reported, never guessed. The match is stored in `epg_name_match`.
   - Keep programs for every matched channel (not just enabled), with `<sub-title>` and `<icon>`
   - Handle gzip decompression automatically
   - Progress callback updates UI
4. Replace the old guide data for those channels (including ids a channel no longer maps to) and
   batch insert programs into `EPGProgram` (chunks of 5000)
5. Store a coverage report (`GET /api/live/epg-coverage`): how many enabled channels have a guide,
   by which rule, and which do not and why (no tvg-id, a tvg-id the feed lacks, an ambiguous name,
   one tvg-id shared by unrelated channels). Its summary is in the sync status and Activity.
6. Auto-trigger Jellyfin guide refresh if server address configured

A channel's guide id is `LiveChannel.guide_epg_id`: the override, else the name match, else the
tvg-id. The lineup's XMLTV, the M3U's `tvg-id` and the EPG badge all use it.

**Why all channels?** Storing EPG for all channels means newly-enabled channels already have guide data. Users can enable more channels and click "Refresh Jellyfin" without needing a separate EPG sync.

**Shared EPG IDs:** Multiple channels can share the same `epg_channel_id` (e.g. "CP24 HD" and "CP24 HD BACKUP" both use `Cp24.ca`). The XMLTV endpoint uses a one-to-many mapping (`epg_id_to_guide_numbers: dict[str, list[str]]`) to duplicate programs for all channels sharing an EPG ID.

## JELLYFIN GUIDE REFRESH (POST /api/live/refresh-guide)

One-click operation that handles everything needed for new channels to appear in Jellyfin:

1. **Pre-check for missing EPG data:**
   - Queries all enabled channels with EPG IDs
   - Checks which ones have zero programs in the `EPGProgram` table
   - If any are missing, runs EPG sync **inline** (synchronously) before proceeding
   - This is a safety net for channels enabled after the last EPG sync
2. **Delete + Recreate XMLTV listing provider:**
   - GET `/System/Configuration/livetv` to find existing XMLTV provider
   - DELETE it by ID
   - POST as new (without ID) — forces Jellyfin to remap ALL channels
   - **Critical:** Re-POSTing with the same ID does NOT remap new channels. Must delete+recreate.
3. **Trigger RefreshGuide scheduled task:**
   - GET `/ScheduledTasks` → find Key="RefreshGuide"
   - POST `/ScheduledTasks/Running/{taskId}`
   - This fetches lineup from tuner + refreshes EPG data

**Frontend trigger:** After EPG sync completes, `pages.js` automatically calls `POST /api/live/refresh-guide` if `live_setup_host` is configured.

## ADDING NEW CHANNELS WORKFLOW

The intended flow for users adding channels incrementally:

1. Initial setup: enable groups/channels → sync channels → sync EPG → set up Jellyfin tuner
2. Later: go back, enable more channels
3. Click "Refresh Jellyfin" — this single button:
   - Detects the new channels have no EPG → auto-syncs EPG inline
   - Deletes+recreates listing provider → Jellyfin remaps all channels
   - Triggers RefreshGuide → Jellyfin picks up new lineup + EPG
4. New channels appear in Jellyfin with logos and guide data

**Why it works:** EPG sync stores data for ALL provider channels. If the first sync already ran, most new channels already have EPG in the DB. The refresh-guide pre-check catches any edge cases.

## DATABASE MODELS

### LiveChannel
```
id, provider_id (FK), name, channel_number (nullable), stream_id (unique per provider)
stream_url, logo_url, group_title, epg_channel_id (the provider's tvg-id)
custom_name (the admin's name for the guide), epg_id_override (the admin's guide id),
epg_name_match (feed channel matched by name at the last EPG sync)
enabled (default False), sort_order, created_at, updated_at
```

### LiveChannelGroup
```
id, provider_id (FK), name, category_id, enabled (default False), channel_count
Unique: (provider_id, name)
```

### EPGProgram
```
id, channel_id (a channel's guide_epg_id), title, sub_title, description
start, stop, category, icon_url
Unique: (channel_id, start)
```

### Provider (Live TV fields)
```
live_tv_enabled, provider_type (xtream/m3u_url/m3u_file)
m3u_url, epg_url, user_agent, last_live_sync, has_live
require_tmdb_match (per-provider, for VOD only)
```

## SETTINGS

| Key | Default | Purpose |
|-----|---------|---------|
| hdhr_tuner_count | "3" | Virtual tuners reported to Jellyfin |
| hdhr_device_id | "TENTACLE1" | HDHomeRun device ID |
| hdhr_base_url | "" | Explicit base URL (falls back to Host header) |
| live_setup_host | "" | Server IP for Jellyfin Setup tab |
| live_setup_port | "" | Server port (default 8888 in UI) |

Provider connection settings (all via `POST /api/settings` with a body of
`{"settings": {"key": "value", ...}}`; each is optional). A film playing through `/api/vod`
counts as provider activity in the same way as a live stream: it holds a slot and it keeps the
background jobs below waiting.

| Key | Default | Purpose |
|-----|---------|---------|
| livetv_max_concurrent_streams | "6" (0 = unlimited) | Provider connection limit, counted per upstream (a channel watched and recorded at once is one). Priority: recording > viewer > VOD. At the limit a newcomer takes the slot of a strictly lower-priority stream (a recording takes a viewer's or a VOD's, a viewer takes a VOD's; never an equal's), otherwise waits 5 s and is refused with 503. Pulls waiting for a slot are served most important first, then in arrival order |
| livetv_reconnect_budget_seconds | "120" (0 = until the client leaves) | How long a viewer's pull keeps retrying a retryable upstream failure (timeouts, resets, 429/509, 5xx) inside the same response. A pull that is being recorded retries retryable failures for as long as Jellyfin keeps the tuner open, whatever this says; a 401/403/404 ends any stream |
| livetv_stream_format | "m3u8" | `m3u8`, `ts`, or `auto` (the provider's advertised format, remembered at channel sync). `ts` = one long-lived connection per channel instead of playlist polling |
| provider_jobs_defer_while_live_seconds | "14400" (4 h) | Scheduled and manual syncs and discovery wait while a live stream, recording or VOD playback is running — one cumulative budget per run, then they go ahead. A waiting sync shows "Waiting for live TV…" in its progress and can be cancelled. (The stream-health sweep and the known-bad recheck do not wait: they skip and report `deferred`, and run at their next turn) |
| livetv_protect_recordings | "false" | Recording protection, for accounts that carry one heavy connection well and punish a second one on the stream already open. It holds only the recording's own account: the same server host and username (two provider rows on one account count as one), so with several providers another account's viewers, films and background work carry on; a pull that names no provider and work that covers every provider (the nightly EPG, discovery, Check now on Health, a stream check, a provider migration) still count every account. While a recording is being pulled: a new viewer upstream or VOD playback (GET or HEAD) is refused with 503 — a viewer of a channel already being pulled still attaches to that pull, and a second recording always opens (within `livetv_max_concurrent_streams`, like any pull). The viewer does not see the reason: Jellyfin ignores the tuner's HTTP status and shows a generic playback error, and the Android TV app retries 4 times, then says "Too many errors" — the reason is in Tentacle's log and in `last_protected_refusal`; a recording that starts first stops every running viewer and VOD playback (the viewer's stream ends, the film's provider connection closes); the scheduled sync and discovery wait for the recording to end without spending `provider_jobs_defer_while_live_seconds` (and wait even when that is 0; a run waiting for a recording is not failed as stuck); the nightly EPG download waits at most 1 h, then is skipped until the next night; the provider-contacting buttons (provider test, category fetch, sync preview, channel/group/EPG sync, single stream check) answer 503; Refresh Jellyfin skips its inline EPG download. When Jellyfin cannot say in time what is being recorded, a live open is let through (it may be the next recording) and a recording stops VOD only; a viewer let through that way is stopped once Jellyfin answers. A tuner open under protection needs an answer from Jellyfin issued after it began: with Jellyfin slow it can take up to ~6 s (an older lookup still in flight, then a fresh one, each waited for at most 3 s) — well inside the 20 s a tuner open already allows for provider retries; past that it is let through. "Recording" is Jellyfin's timer, not the file: protection starts up to 2 min before a timer (pre-padding included), lasts through its post-padding, and lasts while Jellyfin still lists the timer as recording — including an orphaned tuner stream Jellyfin holds for a timer it re-fired inside its post-padding — `recording_active` in `/api/live/streams` shows it. Only what goes through Tentacle is covered: `.strm` files that point straight at the provider (VOD through Tentacle off) and other apps on the same account are not. Visible in `GET /api/live/streams` and `/api/live/capacity`: `protect_recordings`, `recording_active`, `protected_refusals`, `protected_preemptions`, `last_protected_refusal`; refusals are logged at most once a minute |
| livetv_emit_subtitles | "false" | Serve each programme's `<sub-title>` in the XMLTV guide. Off by default: Jellyfin 10.11 treats a programme with an episode title as a series, so its recordings are named "<title> - <sub-title>" and get tvshow/episodedetails NFOs instead of a `<movie>` one — turning it on re-files the recordings of every feed that sends sub-titles. The sub-title is stored either way. |
| vod_via_tentacle_enabled | unset (= on) | On unless "false": Xtream `.strm` files play through `/api/vod/...` (signed, resumable, counted against the connection limit, one provider connection per playback) instead of direct provider URLs. No dashboard switch. Existing files follow 90 s after start-up and after a save that changes it (`provider_relink.start_vod_route_relink`, then a Jellyfin scan and a `vod_route_relinked` Activity entry); every sync applies it too |
| vod_base_url | "" (worked out, then saved) | The address written into those `.strm` files. Players fetch it themselves on direct play (the Android TV app included), so it must be reachable from wherever they play. Unset, Tentacle tries the Jellyfin plugin's Tentacle URL, then the YouTube Tentacle address, skips loopback and one-word (container) names, and saves the first that answers as Tentacle; with none, the files keep direct provider links and the log says why |
| vod_lease_idle_seconds | "45" (minimum 5) | How long a VOD playback (one per title per client address) keeps its slot between requests (seeks) before it is released. A player that leaves mid-request frees it within ~3 s, one that leaves while the provider is refusing the open within one retry. A playback that loses its slot to a recording or viewer closes its provider connection at once, paused or not. A newer range closes the older one's connection |
| vod_token_secret | made by the first sync with VOD through Tentacle on | HMAC key for `/api/vod` links; masked in `GET /api/settings` (and a masked value posted back is ignored). Changing it invalidates every `.strm` until the next sync. Without it every `/api/vod` request is 404 |

The home-row card previews policy is not a setting row: it is per user, in the home config,
set with `POST /api/smartlists/card-previews` `{"mode": "all" | "local_only" | "off"}` (default
`local_only`: a provider title's preview opens a provider connection, androidtv#47) and served to the plugin/clients as `cardPreviews` on `/TentacleHome/Toolbar` and `/Sections`.

`GET /api/live/streams` (internal secret or admin) lists every open upstream — one entry per live
channel or VOD playback: `channel_id`, `channel`, `client`, `stream_id` (the GuideNumber), `kind`
(`recording` | `live` | `vod`), `state` (`streaming` | `reconnecting` | `idle` | `stopped`),
`for_seconds` (in that state), `open_seconds`, `last_error`, `subscribers`; plus the recording
protection fields (`protect_recordings`, `recording_active`, `protected_refusals`,
`protected_preemptions`, `last_protected_refusal`). Not listed = no
upstream any more. Alongside `streams`, `placeholders` lists every channel the provider answered
with a placeholder segment instead of the channel since Tentacle started (`channel_id`, `count`,
`segment`, `at`). A placeholder (`black.ts`, tuliprox's `channel_unavailable.ts` family) is never
fetched: while the channel is opening it is refused with a 503, so Jellyfin fails the timer and
retries it a minute later instead of recording minutes of black, and a running stream waits it out
like a 509. Each one is logged, and gets an Activity line (shown on Health → Recent Activity) at most once
an hour per channel.
`POST /api/live/reserve` `{channel_id|stream_id, seconds}` holds recording
priority for a channel ahead of a timer (for schedulers that know the start time before Jellyfin
does); `DELETE /api/live/reserve/{channel_id}` drops it. Recording identity otherwise comes from
Jellyfin's timers (InProgress, or New and due within 120 s and not yet past its end), asked
for at most every 5 s while a live stream is open and on every tuner open (≤ 3 s wait; 3 s
connect / 5 s read timeout); when Jellyfin cannot be reached the last answer is kept, one warning is
logged and routine lookups wait 5 s doubling to a minute before asking again (a tuner
open at the limit always asks).

The known-bad stream recheck (Health → Recheck bad) tests 10 entries per press, least recently
checked first, 3 s apart, and answers how many remain; it stands aside while live TV runs and
stops if the provider says it is over its connection limit.

## API ENDPOINTS

```
POST     /api/live/sync/{provider_id}    — Phase 1: fetch groups with channel counts
POST     /api/live/sync-channels/{id}    — Phase 2: fetch channels for enabled groups
POST     /api/live/sync-epg/{id}         — Fetch EPG data (XMLTV, cached 8h)
GET      /api/live/sync-status           — Sync progress polling
GET      /api/live/epg-coverage          — Last EPG sync's matching report per provider
GET      /api/live/channels              — List channels (filter: group, enabled, search, has_epg)
PUT      /api/live/channels/{id}         — Update channel
POST     /api/live/channels/bulk         — Bulk enable/disable by ID list
POST     /api/live/channels/bulk-filter  — Bulk enable/disable by filter
GET      /api/live/groups                — List groups
PUT      /api/live/groups/{id}           — Enable/disable group + its channels
PUT      /api/live/groups/bulk           — Bulk enable/disable groups
GET      /api/live/status                — Counts: total/enabled channels, groups, EPG programs
POST     /api/live/refresh-guide         — Delete+recreate listing provider + RefreshGuide
GET      /api/live/stream/{channel_id}   — Stream proxy (redirect-follow, UA spoof, HLS→MPEG-TS)
HEAD     /api/live/stream/{channel_id}   — Stream validation (returns 200 + video/mp2t)
GET      /api/live/playlist.m3u          — M3U playlist for enabled channels
GET      /api/live/xmltv.xml             — XMLTV guide data (alias: /hdhr/xmltv.xml)
GET      /hdhr/discover.json             — HDHomeRun device discovery
GET      /hdhr/lineup.json               — Channel lineup (enabled channels)
GET      /hdhr/lineup_status.json        — Scan status
POST     /hdhr/lineup.post               — Scan trigger (no-op)
GET      /hdhr/device.xml                — UPnP device descriptor
```

## UI TABS

### Groups tab
- Sync groups button fetches categories + channel counts per category
- Toggle switches to enable/disable groups
- "Save & Sync Channels" fetches channels for enabled groups

### Channels tab
- Paginated list (100/page) with logos, EPG badges, toggle switches
- EPG badge = "Has EPG" / "EPG (by name)" / "EPG (set)" if program data exists in the DB for the channel's guide id (accurate after first EPG sync, which auto-chains from channel sync). Its tooltip says how the guide was found; clicking it sets `epg_id_override`
- "Rename" sets the name Jellyfin's guide shows (`custom_name`), kept across syncs
- Filters: search, group dropdown, EPG status dropdown
- Shift-click for range selection
- "Sync EPG" button downloads guide data and auto-refreshes Jellyfin

### Jellyfin Setup tab
- Server address input with locked/edit toggle (persisted to settings)
- Tuner URL and XMLTV URL displayed with copy buttons
- Instructions for initial Jellyfin tuner setup

## SYNC FLOW

### Xtream Provider (2-phase + auto EPG)
1. **Phase 1: Groups** — `get_live_categories()` + `get_live_streams()` for channel counts per category. Fast, no channel details.
2. **Phase 2: Channels** — For each enabled group: `get_live_streams(category_id)`. Upserts `LiveChannel` records by `stream_id`.
3. **Auto EPG chain** — After channel sync completes, background thread automatically runs EPG sync (`_run_epg_sync_background()`). This ensures EPG badges are accurate when the user views the channels tab. The UI sync poll handles the channel→EPG phase transition.

### M3U Provider (1-phase)
- Download M3U (cached 8h for URLs), parse all channels, upsert by stable ID (sha256 hash of name+URL). Auto-create groups.
- Upsert preserves user customizations (enabled, sort_order, channel_number) — no delete-all/re-insert.

### Background tracking
- Global `_sync_status[provider_id]` dict with phase, progress, message, status
- Thread-safe: protected by `threading.Lock()` via `_set_sync_status()` / `_get_sync_status()`
- UI polls `/api/live/sync-status` every 1.5-2s

## XMLTV TIMEZONE PARSING

`_parse_xmltv_time()` in `services/xmltv.py` correctly handles timezone offsets:
- Any initial substring of `YYYYMMDDhhmmss` is accepted and padded as Jellyfin's own reader
  pads it (`202609241800 +0200` is minute precision); a zone that is not a numeric offset is UTC
- Input: `20260324060000 +0100`
- Parses datetime portion: `2026-03-24 06:00:00`
- Parses offset: `+0100` → 1 hour ahead of UTC
- Subtracts offset to convert to UTC: `2026-03-24 05:00:00`
- Stored in DB as UTC, displayed by Jellyfin in user's local timezone

## KNOWN GOTCHAS

1. **`.ts` streams blocked, `.m3u8` works** — Cloudflare-fronted providers block raw TS but allow HLS
2. **HLS chunk URLs are relative** — Must resolve against redirected server, not original provider
3. **Tokenized redirect URLs are temporary** — Don't cache redirect URLs
4. **Provider blocks `get.php` but allows `player_api.php`** — Always prefer JSON API
5. **User-Agent required** — TiviMate UA or provider rejects
6. **Jellyfin `Favorite` field** — Must be boolean, not number (Jellyfin crashes on numbers)
7. **Jellyfin listing provider remap** — Must DELETE+recreate, not re-POST with same ID
8. **EPG sync must use upsert** — Plain INSERT crashes on duplicate (channel_id, start)
9. **discover.json BaseURL** — Must not be localhost; use real IP or Docker hostname
10. **46K+ channels** — Some providers have massive channel lists, handle efficiently
11. **Sequential channel numbers caused cache issues** — Fixed by using stream_id as GuideNumber
12. **Stream proxy connection leaks** — httpx.AsyncClient must use `async with` context manager; raw TS path needs dedicated client owned by generator
13. **EPG cleanup must scope by provider** — Delete by all provider channel EPG IDs, not just the ones being synced, to prevent unbounded growth
14. **M3U channel IDs must be stable** — Array indices shift when channels are added/removed; use sha256(name+URL) hash instead
15. **Shared EPG IDs** — Multiple channels can share one `epg_channel_id`. XMLTV must map programs to ALL matching channels, not just the last one (use list, not dict)
16. **EPG auto-chain DB session** — Channel sync background thread must close its DB session before chaining EPG sync, otherwise EPG sync gets a stale session. Set `db = None` after `db.close()` before calling `_run_epg_sync_background()`
