# Tentacle server: HTTP API

Every route of the FastAPI app (`tentacle/routers/*.py`), generated from
the code on 2026-09-28 (268 routes). Update it when you add, remove or
change a route; list them with

```
grep -n -E '@\w+\.(get|post|put|delete|patch)\(' tentacle/routers/*.py
```

Auth, as the handler gets it (router `dependencies`, its `Depends(...)`
parameters, or a helper it calls):

- **admin**: `require_admin` (a router-level dependency on settings,
  providers, sync, radarr, sonarr, duplicates, collections, health, music
  management, most Live TV management).
- **admin or internal**: `require_internal_or_admin`: an admin, or the
  plugin/server calling with the internal secret.
- **user**: `get_user_from_request` / `get_current_user` (dashboard cookie,
  or a verified Jellyfin token from the plugin or the TV app), or a helper
  built on them (`music_user`).
- **none**: no user auth by design: login and the user picker, the
  HDHomeRun emulation and guide (Jellyfin's tuner), stream URLs addressed by
  tokens, the image proxy, `smartlists/version`, the widget, and the
  Radarr/Sonarr webhooks (protected only by the optional `webhook_secret`
  query parameter; set it) and the music webhook (secret always required).

Declared on the app in `main.py` (no router, all **none**; listed in
`tests/test_route_auth_inventory.py` MAIN_PUBLIC): `GET /api/health`
(liveness), `GET /api/version` (build identity: `version` "v1.23.0", or
"v1.23.0+3" for a build of main 3 commits after it, null when unknown;
`commit`, `built`, `code`, `endpoints`), `GET /api/provider-status`
(the provider health check for a monitor: 200 `{"status": "ok"}`, or 503
`{"status": "failing", "since", "checked_at", "problems": [reason], "case":
[down|blocked|account|offline|other]}`; no provider names, URLs or logins). The catch-all `GET /{path}` (`serve_frontend`, `services/web_app.py`):
`/settings/` = the dashboard; with the web app build present `/` = the app,
its files, `/config.json` (`forcedServerUrl`, `pluginMode`), other paths →
307 `/settings/`; without it every path = the dashboard.

| Method | Path | Auth | Handler |
|---|---|---|---|
| GET | `/api/about` | admin | about.py:about (Settings → About: server version and the newest release on GitHub, the Jellyfin plugin against `MIN_PLUGIN_VERSION`, Jellyfin's version, each person's TV app; services/versions.py) |
| GET | `/api/activity` | user | activity.py:get_activity |
| POST | `/api/activity/arr/check` | user | activity.py:check_releases |
| POST | `/api/activity/arr/grab` | user | activity.py:grab_release |
| POST | `/api/activity/arr/remove` | user | activity.py:remove_from_arr |
| POST | `/api/activity/arr/search` | user | activity.py:search_again |
| POST | `/api/activity/arr/stop-missing` | user | activity.py:stop_missing |
| POST | `/api/auth/login` | none | auth.py:login |
| POST | `/api/auth/logout` | none | auth.py:logout |
| GET | `/api/auth/managed-users` | admin | auth.py:get_managed_users |
| GET | `/api/auth/me` | user | auth.py:get_me |
| POST | `/api/auth/set-admin` | admin | auth.py:set_user_admin |
| POST | `/api/auth/app-session` | none (a Jellyfin token in the JSON body, checked with Jellyfin) | auth.py:app_session |
| GET | `/api/auth/users` | none | auth.py:get_jellyfin_users |
| POST | `/api/auth/quick-connect` | none | auth.py:quick_connect_start |
| GET | `/api/auth/quick-connect/{handle}` | none | auth.py:quick_connect_poll |
| GET | `/api/backup` | admin | backup.py:overview (Settings → Backup & restore: the parts with this install's counts, providers, people, the saved backups; services/backup.py) |
| GET | `/api/backup/export` | admin | backup.py:export_file (the setup file to download; `?parts=` ids, `?people=` and `?providers=` names, comma-separated; never a secret) |
| POST | `/api/backup/preview` | admin | backup.py:preview (what a restore of `backup` (a file's content) or `snapshot` (a name) would do with `parts`, `people`, `providers` {file name: id or null = skip}, `replace`; writes nothing) |
| POST | `/api/backup/restore` | admin | backup.py:restore (the same body: saves a "before restore" snapshot, then writes) |
| POST | `/api/backup/snapshots` | admin | backup.py:back_up_now |
| GET | `/api/backup/snapshots/{name}` | admin | backup.py:download_snapshot |
| POST | `/api/collections/sync-artwork` | admin | collections.py:sync_artwork |
| GET | `/api/discover` | user | discover.py:get_discover |
| GET | `/api/discover/config` | none | discover.py:get_discover_config |
| GET | `/api/discover/detail-tvdb/{tvdb_id}` | user | discover.py:get_discover_detail_tvdb |
| GET | `/api/discover/detail/{media_type}/{tmdb_id}` | user | discover.py:get_discover_detail |
| GET | `/api/discover/genre` | user | discover.py:get_discover_by_genre |
| GET | `/api/discover/genres` | user | discover.py:get_discover_genres |
| GET | `/api/discover/image-proxy/{cache_key}` | none | discover.py:image_proxy |
| GET | `/api/discover/list-missing` | user | discover.py:get_discover_list_missing |
| GET | `/api/discover/lists` | user | discover.py:get_discover_lists |
| POST | `/api/discover/manage-episodes` | user | discover.py:manage_episodes |
| GET | `/api/discover/providers` | user | discover.py:get_streaming_providers |
| GET | `/api/discover/search` | user | discover.py:search_discover (the only Discover route open to a kids profile: it answers `{"items": [], "kids": true}`, and clients show Jellyfin's own search) |
| GET | `/api/discover/season-tvdb/{tvdb_id}/{season_number}` | user | discover.py:get_season_episodes_tvdb |
| GET | `/api/discover/season/{tmdb_id}/{season_number}` | user | discover.py:get_season_episodes |
| GET | `/api/discover/seasons-tvdb/{tvdb_id}` | user | discover.py:get_seasons_tvdb |
| GET | `/api/discover/seasons/{tmdb_id}` | user | discover.py:get_seasons |
| GET | `/api/discover/sonarr-episodes/{tmdb_id}` | user | discover.py:get_sonarr_episodes (each episode: `downloaded`, `stream`, `source`, `hasFile` = downloaded, `sonarrHasFile`) |
| GET | `/api/discover/streaming` | user | discover.py:get_new_on_streaming |
| GET | `/api/discover/vod-episodes/{tmdb_id}` | user | discover.py:get_vod_episodes |
| GET | `/api/duplicates` | admin | duplicates.py:get_duplicates |
| POST | `/api/duplicates/resolve-all` | admin | duplicates.py:resolve_all |
| POST | `/api/duplicates/{dup_id}/resolve` | admin | duplicates.py:resolve_duplicate |
| GET | `/api/duplicates/rule` | admin | duplicates.py:get_rule |
| PUT | `/api/duplicates/rule` | admin | duplicates.py:put_rule |
| GET | `/api/duplicates/rule/preview` | admin | duplicates.py:preview_rule |
| POST | `/api/duplicates/rule/run` | admin | duplicates.py:run_rule |
| GET | `/api/duplicates/prefer-download` | admin | duplicates.py:list_prefer_download |
| PUT | `/api/duplicates/prefer-download` | admin | duplicates.py:set_prefer_download |
| GET | `/api/family/kids-channels` | admin | family.py:kids_channels |
| PUT | `/api/family/kids-channels` | admin | family.py:save_kids_channels |
| PUT | `/api/family/addresses` | admin | family.py:save_addresses (Add someone's one question: `{tentacle, jellyfin}` browser addresses; asked once) |
| POST | `/api/family/invite` | admin | family.py:invite (`{name, kids_level, request_mode, location, password, live_tv, home, channels}`; location = a place's slug, none = the household's; password none = made from the name; home `default`/`kids`/a person's id, channels `none`/`kids`/a person's id, none = the household's; the answer's `invite.message` is the text to send) |
| GET | `/api/family/me` | user | family.py:me |
| GET | `/api/family/people` | admin | family.py:people (each person's `location`; `locations` to choose from, `household_location`) |
| PUT | `/api/family/people/{user_id}` | admin | family.py:update_person (only the fields sent: `kids_level`+`set_kids`, `request_mode`, `on_sign_in`, `location` ("" = the household's; the first admin's is the household's)) |
| PUT | `/api/family/people/{user_id}/access` | admin | family.py:update_access |
| POST | `/api/family/people/{user_id}/password` | admin | family.py:reset_password |
| POST | `/api/family/people/{user_id}/tv-code` | admin | family.py:sign_in_tv_for |
| PUT | `/api/family/defaults` | admin | family.py:save_defaults (`{home_from, channels_from, kids: {home, channels}}`) |
| POST | `/api/family/quick-connect` | admin | family.py:turn_on_codes |
| GET | `/api/family/server` | admin | family.py:server_settings |
| PUT | `/api/family/server` | admin | family.py:save_server_settings |
| GET | `/api/family/status` | user | family.py:status (`{"messages": [{"area", "text", and for a provider "kind" down/blocked/account/offline/other/channels/back, "provider", "since", "until", "title"}]}`: services/provider_status.py) |
| POST | `/api/me/pw` | user | family.py:change_my_password (`{current, new}`: the welcome's "pick my own"; current checked with Jellyfin) |
| GET | `/api/welcome` | user | family.py:welcome_state (the first-sign-in welcome: `show`, names, addresses, home rows) |
| POST | `/api/welcome/done` | user | family.py:welcome_done |
| POST | `/api/family/tv-code` | user | family.py:sign_in_my_tv |
| GET | `/api/health/arr-problems` | admin | health.py:arr_problems |
| GET | `/api/health/deletions` | admin | health.py:get_deletions |
| POST | `/api/health/downloads/fix` | admin | health.py:fix_stuck_download |
| POST | `/api/health/downloads/manual-import` | admin | health.py:manual_import_download |
| POST | `/api/health/downloads/remove` | admin | health.py:remove_queued_download |
| GET | `/api/health/downloads/settings` | admin | health.py:get_download_settings |
| POST | `/api/health/downloads/settings` | admin | health.py:save_download_settings |
| GET | `/api/health/missing/diagnose` | admin | health.py:diagnose_missing |
| GET | `/api/health/missing/episodes` | admin | health.py:missing_episodes |
| POST | `/api/health/missing/grab` | admin | health.py:grab_missing_release |
| GET | `/api/health/missing/movies` | admin | health.py:missing_movies |
| POST | `/api/health/missing/search` | admin | health.py:search_missing_item |
| GET | `/api/health/providers` | admin | health.py:provider_health |
| POST | `/api/health/providers/check` | admin | health.py:check_providers_now |
| GET | `/api/health/streams` | admin | health.py:get_stream_health |
| POST | `/api/health/streams/check` | admin | health.py:check_stream_now |
| POST | `/api/health/streams/clear` | admin | health.py:clear_stream_entry |
| POST | `/api/health/streams/recheck` | admin | health.py:recheck_streams |
| POST | `/api/health/streams/remove` | admin | health.py:remove_stream_entry |
| POST | `/api/health/streams/sweep` | admin | health.py:trigger_stream_sweep |
| GET | `/api/library/blocked-streams` | admin | library.py:list_blocked_streams |
| DELETE | `/api/library/blocked-streams/{block_id}` | admin | library.py:unblock_stream |
| DELETE | `/api/library/delete-download/{tmdb_id}` | user | library.py:delete_download |
| POST | `/api/library/fix-match/movie/{tmdb_id}` | admin | library.py:fix_match |
| GET | `/api/library/fix-match/movie/{tmdb_id}/frames` | admin | library.py:fix_match_frames |
| GET | `/api/library/fix-match/movie/{tmdb_id}/suggestions` | admin | library.py:fix_match_suggestions |
| POST | `/api/library/follow/{tmdb_id}` | user | library.py:toggle_follow |
| GET | `/api/library/following` | user | library.py:get_following_series |
| DELETE | `/api/library/item/{media_type}/{tmdb_id}` | user | library.py:delete_library_item |
| GET | `/api/library/item/{media_type}/{tmdb_id}` | user | library.py:get_item_detail |
| GET | `/api/library/items` | user | library.py:get_library_items |
| GET | `/api/library/match-suspects` | admin | library.py:list_match_suspects |
| GET | `/api/library/untracked` | admin | library.py:list_untracked (an old list starts a check in the background) |
| POST | `/api/library/untracked/scan` | admin | library.py:rescan_untracked |
| POST | `/api/library/untracked/add` | admin | library.py:add_untracked |
| POST | `/api/library/untracked/add-sure` | admin | library.py:add_untracked_sure |
| GET | `/api/library/untracked/search` | admin | library.py:search_untracked |
| PUT | `/api/library/untracked/options` | admin | library.py:set_untracked_options |
| POST | `/api/library/match-suspects/check` | admin | library.py:check_match_suspects_now |
| POST | `/api/library/match-suspects/{tmdb_id}/dismiss` | admin | library.py:dismiss_match_suspect |
| POST | `/api/library/replace/{media_type}/{tmdb_id}` | user | library.py:replace_copy |
| GET | `/api/library/stream` | user | library.py:stream_library_events |
| GET | `/api/library/strm-managed` | admin | library.py:list_strm_unmanaged (the titles with .strm management off: Health → Duplicates) |
| POST | `/api/library/strm-managed/{media_type}/{tmdb_id}` | admin | library.py:set_strm_managed |
| GET | `/api/library/tmdb/{media_type}/{tmdb_id}` | user | library.py:get_tmdb_detail |
| POST | `/api/library/wrong-match/movie/{tmdb_id}` | admin | library.py:report_wrong_match |
| GET | `/api/lists` | user | lists.py:get_lists |
| POST | `/api/lists` | user | lists.py:create_list |
| POST | `/api/lists/add-to-radarr` | user | lists.py:add_to_radarr (`better_copy: true`: "Get a better copy", #906, services/better_copy.py) |
| POST | `/api/lists/add-to-sonarr` | user | lists.py:add_to_sonarr |
| GET | `/api/lists/radarr-folders` | user | lists.py:radarr_folders |
| GET | `/api/lists/radarr-profiles` | user | lists.py:radarr_profiles |
| POST | `/api/lists/refresh-all` | user | lists.py:refresh_all_lists (then the tag push and playlist refresh in the background: pipelines.md "A list is fetched") |
| GET | `/api/lists/sonarr-folders` | user | lists.py:sonarr_folders |
| GET | `/api/lists/sonarr-profiles` | user | lists.py:sonarr_profiles |
| DELETE | `/api/lists/{list_id}` | user | lists.py:delete_list (same background follow-up) |
| POST | `/api/lists/{list_id}/add-missing-to-radarr` | user | lists.py:add_missing_to_radarr |
| POST | `/api/lists/{list_id}/add-missing-to-sonarr` | user | lists.py:add_missing_to_sonarr |
| GET | `/api/lists/{list_id}/coverage` | user | lists.py:get_list_coverage |
| POST | `/api/lists/{list_id}/fetch` | user | lists.py:fetch_list (same background follow-up) |
| POST | `/api/lists/{list_id}/playlist-toggle` | user | lists.py:toggle_list_playlist |
| GET | `/api/live/capacity` | admin | livetv.py:live_capacity |
| GET | `/api/live/preview` | signed in | livetv.py:live_preview (may a guide play a muted preview now: `previews` when `free` >= 2 after recordings starting within 10 min; `?previewing=true` when the caller's own preview runs, then >= 1; `free` null = no limit; Jellyfin's timers read at most every 30 s) |
| GET | `/api/live/checker/status` | admin | livetv_checker.py:checker_status (background stream checker: state, paused reason, progress, paused_by_admin) |
| PUT | `/api/live/checker/enabled` | admin | livetv_checker.py:checker_enabled (admin switch {enabled}; off = the checker opens no channel, results kept) |
| GET | `/api/live/catalog/types` | admin | livetv_catalog.py:catalog_types (the channel types) |
| GET | `/api/live/catalog/pool` | admin | livetv_catalog.py:catalog_pool (the folded pool, with "no event" channels) |
| GET | `/api/live/catalog/networks` | admin | livetv_catalog.py:catalog_networks (folded networks with their variants; `?include_empty=1`) |
| POST | `/api/live/catalog/refresh` | admin | livetv_catalog.py:catalog_refresh (fold again now) |
| PUT | `/api/live/catalog/networks/{nid}/variant` | admin | livetv_catalog.py:catalog_set_variant (`{channel_id}`, null = default) |
| PUT | `/api/live/catalog/networks/{nid}` | admin | livetv_catalog.py:catalog_update_network (`{name, excluded}`) |
| POST | `/api/live/catalog/networks/{nid}/split` | admin | livetv_catalog.py:catalog_split (`{channel_ids, name}`; no ids = dissolve) |
| POST | `/api/live/catalog/merge` | admin | livetv_catalog.py:catalog_merge (`{keys: ["n1","c5"], name}`) |
| PUT | `/api/live/catalog/channels/{channel_id}/enabled` | admin | livetv_catalog.py:catalog_tick (`{enabled}`) |
| PUT | `/api/live/catalog/types` | admin | livetv_catalog.py:catalog_set_types (`{key, types}`; [] = automatic) |
| GET | `/api/live/catalog/logos` | admin | livetv_catalog.py:catalog_logos (`?key=c5096`: logos to pick from: the provider's, other versions', same guide's, similar names') |
| PUT | `/api/live/catalog/logo` | admin | livetv_catalog.py:catalog_set_logo (`{key, url}`; "" = automatic; http(s) only) |
| GET, HEAD | `/api/live/net/{nid}` | none | livetv_catalog.py:network_stream (the network's chosen variant through stream_proxy) |
| GET, HEAD | `/api/live/net/{nid}/at/{place}` | none | livetv_catalog.py:network_place_stream (the network's variant for a place, else its chosen one: the lineup's "CTV · Vancouver") |
| GET | `/api/live/new-groups` | admin | provider_new.py:new_groups (new groups read: country, title, tags, `for_you`, samples; `?dismissed=true` also the dismissed; `?country=&lang=` the browser's locale; starts reading their channels in the background) |
| POST | `/api/live/new-groups/add` | admin | provider_new.py:new_groups_add (picked channels into the pool; the groups reviewed) |
| POST | `/api/live/new-groups/channels` | admin | provider_new.py:new_group_channels (step 2: the ticked groups' channels, folded) |
| POST | `/api/live/new-groups/dismiss` | admin | provider_new.py:new_groups_dismiss |
| POST | `/api/live/new-groups/restore` | admin | provider_new.py:new_groups_restore |
| GET | `/api/live/channels` | admin | livetv.py:list_channels |
| POST | `/api/live/channels/bulk` | admin | livetv.py:bulk_update_channels |
| POST | `/api/live/channels/bulk-filter` | admin | livetv.py:bulk_update_channels_by_filter |
| PUT | `/api/live/channels/{channel_id}` | admin | livetv.py:update_channel |
| GET | `/api/live/epg-coverage` | admin | livetv.py:epg_coverage |
| GET | `/api/live/groups` | admin | livetv.py:list_groups |
| PUT | `/api/live/groups/bulk` | admin | livetv.py:bulk_update_groups |
| PUT | `/api/live/groups/{group_id}` | admin | livetv.py:update_group |
| GET | `/api/live/people` | admin | my_livetv.py:live_people |
| GET | `/api/live/playlist.m3u` | none | livetv.py:live_playlist_m3u |
| POST | `/api/live/refresh-guide` | admin | livetv.py:refresh_jellyfin_guide |
| GET | `/api/live/guide-sources` | admin | livetv.py:guide_sources |
| POST | `/api/live/guide-sources` | admin | livetv.py:add_guide_source |
| POST | `/api/live/guide-sources/{source_id}/sync` | admin | livetv.py:sync_guide_source |
| DELETE | `/api/live/guide-sources/{source_id}` | admin | livetv.py:delete_guide_source |
| GET | `/api/live/guide-sources/channels` | admin | livetv.py:guide_source_channels |
| GET | `/api/live/guide-sources/channel/{channel_id}` | admin | livetv.py:guide_source_for_channel |
| POST | `/api/live/reserve` | admin or internal | livetv.py:live_reserve |
| DELETE | `/api/live/reserve/{channel_id}` | admin or internal | livetv.py:live_unreserve |
| POST | `/api/live/setup` | admin | my_livetv.py:live_setup_now |
| GET | `/api/live/status` | admin | livetv.py:live_status |
| GET | `/api/live/logo/{name}` | none | livetv.py:channel_logo_copy (Tentacle's framed copy of a channel logo, also of one that went dead, services/channel_logos.py; only hash-named files of the logo cache) |
| GET | `/api/live/stream/{channel_id}` | none | livetv.py:stream_proxy |
| GET | `/api/live/streams` | admin or internal | livetv.py:live_streams |
| GET | `/api/live/multiview` | signed in | multiview.py:multiview_state (can this person start a multi-view now on `?deviceId=`: `can_start`, `max_tiles` from free connections with recordings starting within 30 min set aside, `message` when not; their running `session` on that device) |
| POST | `/api/live/multiview` | signed in | multiview.py:multiview_start (`{item_ids}` Jellyfin channel ids or `{keys}`, 2-4 from their own lineup; 409 with a plain message when connections are short; replaces their running one on the same `?deviceId=` only, one per device) |
| PUT | `/api/live/multiview/{session_id}` | owner | multiview.py:multiview_change (other channels: kept ones stay open, removed ones go first) |
| POST | `/api/live/multiview/{session_id}/keepalive` | owner | multiview.py:multiview_keepalive (while a channel plays full screen; answers the session, a tile whose stream ended has `live` false) |
| DELETE | `/api/live/multiview/{session_id}` | owner | multiview.py:multiview_close (every connection given back) |
| GET | `/api/live/catchup/channels` | signed in | catchup.py:catchup_channels (#867: their lineup's channels whose provider keeps what they aired: `[{item_id, key, days}]`) |
| GET | `/api/live/catchup/programmes?item_id=` | signed in | catchup.py:catchup_programmes (what one of their channels aired inside its archive, newest first, from Tentacle's guide; `now` on the one on now) |
| POST | `/api/live/catchup` | signed in | catchup.py:open_replay (`{item_id, start, end, title}` epoch s or ms: a replay `{id, start, end, oldest, at}`; 404 not their channel, 409 not in the archive) |
| GET | `/api/live/catchup/{rid}/stream.ts?at=` | public (replay id) | catchup.py:replay_ts (the replay as MPEG-TS from `at`, floored to the minute; one "vod" lease: a recording takes it; a new read of the same replay ends the one before) |
| GET | `/api/live/catchup/{rid}/web.mp4?at=` | public (replay id) | catchup.py:replay_web (the same as fMP4 for a browser: picture copied, first sound track as AAC) |
| GET | `/api/live/multiview/{session_id}/stream.ts` | none; the session id is the secret | multiview.py:multiview_stream (the 1080p picture, one AAC track per tile in tile order) |
| GET | `/api/live/multiview/{session_id}/web.mp4?audio=N` | none; the session id is the secret | multiview.py:multiview_web (for browsers: the same picture copied into fragmented MP4 with tile N's sound only; services/web_stream.py) |
| GET | `/api/live/multiview/{session_id}/hls/{audio}/index.m3u8` (+ `/{segment}`) | none; the session id is the secret | multiview.py:multiview_hls (for iPhones: the picture as HLS with tile `audio`'s sound only; one sound at a time per multi-view, ends 15 s after the last request; services/web_hls.py) |
| GET | `/api/live/preview/{item_id}/stream.mp4` | signed in | multiview.py:preview_stream (the web guide's muted preview: a channel of their own lineup as 360p silent fragmented MP4; 409 unless `/api/live/preview` allows one or the channel is already open) |
| GET | `/api/live/preview/{item_id}/hls/index.m3u8` (+ `/{segment}`) | signed in (own preview only) | multiview.py:preview_hls (for iPhones: the muted preview as 360p silent HLS, same rules as stream.mp4; one per person, given back 15 s after the last request; services/web_hls.py) |
| DELETE | `/api/live/preview/{item_id}/hls` | signed in | multiview.py:preview_hls_stop (gives the channel back now) |
| GET | `/api/live/recordings/busy` | admin or internal | recordings.py:recordings_busy (Jellyfin recording now, or a timer whose padded start is within `soon_minutes`, default 20; `known` false when Jellyfin could not be asked) |
| GET | `/api/live/recording-rules/leagues` | signed in | recordings.py:recording_leagues (the built-in leagues and teams) |
| GET | `/api/live/recording-rules` | signed in | recordings.py:list_rules (every rule, `can_record`, `last_scan`) |
| POST | `/api/live/recording-rules` | can record | recordings.py:create_rule (team / keywords / series; starts in preview) |
| PATCH | `/api/live/recording-rules/{id}` | owner or admin | recordings.py:update_rule |
| DELETE | `/api/live/recording-rules/{id}` | owner or admin | recordings.py:delete_rule (cancels its own upcoming timers) |
| POST | `/api/live/recording-rules/preview` | signed in | recordings.py:preview_rule (what a rule would record now, replays, near misses) |
| POST | `/api/live/recording-rules/run` | can record | recordings.py:run_rules (scan now) |
| GET | `/api/live/recordings/upcoming` | signed in | recordings.py:recordings_upcoming (rules' bookings + Jellyfin's own timers) |
| GET | `/api/live/recordings/history` | signed in | recordings.py:recordings_history |
| GET | `/api/live/recordings/marks` | signed in | recordings.py:recordings_marks (for the guides: Jellyfin channel id + start) |
| POST | `/api/live/recordings/{id}/skip` | can record | recordings.py:skip_booking |
| POST | `/api/live/recordings/{id}/restore` | can record | recordings.py:restore_booking |
| GET | `/api/live/recordings/space` | signed in; `preview` admin | recordings.py:recordings_space (#868: total, count, kept counts, the limit, what would go; `preview=true&limit_gb=&days=` is a dry run at other values; from `recording_sizes`, the last read) |
| PUT | `/api/live/recordings/space` | admin | recordings.py:recordings_space_set (`{"limit_gb": float or null, "days": int or null}`; both null = off; a set limit starts a pass in 5 s) |
| GET | `/api/live/recordings/artwork` | admin | recordings.py:recording_artwork (pictures for recordings: on/off, counts by state and source, matchup cards with team logos, why none can be set) |
| PUT | `/api/live/recordings/artwork` | admin | recordings.py:recording_artwork_set (`{"enabled": bool}`; off removes only Tentacle's own pictures) |
| POST | `/api/live/recordings/cancelled` | none; confirmed with Jellyfin (`/Tentacle/TimerCancelled/{id}`) unless admin or internal | recordings.py:timer_cancelled (the plugin: a person cancelled a timer in Jellyfin) |
| POST | `/api/live/sync-channels/{provider_id}` | admin | livetv.py:sync_live_channels |
| POST | `/api/live/sync-epg/{provider_id}` | admin | livetv.py:sync_epg |
| GET | `/api/live/sync-status` | admin | livetv.py:sync_status_endpoint |
| GET | `/api/live/tuner/all.m3u` | none | livetv.py:live_tuner_all |
| GET | `/api/live/users/{user_id}/tuner.m3u` | none | livetv.py:live_tuner_user |
| POST | `/api/live/sync/{provider_id}` | admin | livetv.py:sync_live_groups |
| GET | `/api/live/xmltv.xml` | none | livetv.py:hdhr_xmltv |
| GET | `/api/new-from-provider/categories` | admin | provider_new.py:new_categories |
| POST | `/api/new-from-provider/categories/add` | admin | provider_new.py:new_categories_add |
| POST | `/api/new-from-provider/categories/dismiss` | admin | provider_new.py:new_categories_dismiss |
| POST | `/api/new-from-provider/categories/restore` | admin | provider_new.py:new_categories_restore |
| GET | `/api/new-from-provider/counts` | admin | provider_new.py:new_counts (the sidebar badge) |
| GET | `/api/music/album/{rgid}` | user | music.py:music_album |
| POST | `/api/music/apply` | admin | music.py:apply_fixes |
| GET | `/api/music/artist/{mbid}` | user | music.py:music_artist |
| POST | `/api/music/artist/{mbid}/picture` | admin | music.py:upload_artist_picture |
| POST | `/api/music/artist/{mbid}/picture/deezer` | admin | music.py:pick_deezer_picture |
| GET | `/api/music/config` | user | music.py:music_config |
| GET | `/api/music/discover` | user | music.py:music_discover |
| GET | `/api/music/discover/list/{series_id}` | user | music.py:music_discover_list |
| POST | `/api/music/discover/refresh` | admin | music.py:refresh_discover |
| GET | `/api/music/imports` | user | music.py:list_imports |
| POST | `/api/music/imports` | user | music.py:create_import |
| DELETE | `/api/music/imports/{import_id}` | user | music.py:delete_import |
| GET | `/api/music/imports/{import_id}` | user | music.py:import_detail |
| POST | `/api/music/imports/{import_id}/refresh` | user | music.py:refresh_import |
| POST | `/api/music/imports/{import_id}/request` | user | music.py:request_from_import |
| GET | `/api/music/library` | user | music.py:music_library |
| POST | `/api/music/lists` | admin | music.py:add_list |
| DELETE | `/api/music/lists/{series_id}` | admin | music.py:remove_list |
| POST | `/api/music/lock` | admin | music.py:lock_right |
| GET | `/api/music/open/{rgid}` | user | music.py:music_open |
| POST | `/api/music/pictures/check` | admin | music.py:check_pictures |
| POST | `/api/music/reconcile` | admin | music.py:start_reconcile |
| POST | `/api/music/request` | user | music.py:music_request |
| GET | `/api/music/review` | admin | music.py:review_page |
| POST | `/api/music/review/{rgid}` | admin | music.py:resolve_review |
| GET | `/api/music/search` | user | music.py:music_search |
| GET | `/api/music/song` | user | music.py:music_song |
| GET | `/api/music/status` | admin or internal | music.py:music_status |
| POST | `/api/music/webhook` | none | music.py:lidarr_webhook |
| GET | `/api/music/webhook-info` | admin | music.py:webhook_info |
| POST | `/api/music/webhook/regenerate` | admin | music.py:regenerate_webhook_secret |
| POST | `/api/music/webhook/test` | admin | music.py:test_webhook |
| GET | `/api/my/channels` | user | my_livetv.py:my_channels |
| PUT | `/api/my/channels/favourite` | user | my_livetv.py:set_my_favourite |
| PUT | `/api/my/channels/favourites` | user | my_livetv.py:set_my_favourites |
| GET | `/api/notifications` | user | notifications.py:get_notifications (kind `offline`, "ready to save" with `url` = Tentacle's #offline, only with `?offline=1`: Jellyfin web asks, the TV app doesn't; an admin's "asked for this" message also has `request_id`, `request_status`, `requested_by`, `requests_url`; nobody else's) |
| POST | `/api/notifications/dismiss-all` | user | notifications.py:dismiss_all |
| PUT | `/api/notifications/others` | user (admins only, 403 otherwise) | notifications.py:show_others_downloads (`{"show": bool}`: other people's downloads in my Activity and messages) |
| POST | `/api/notifications/toggle` | user | notifications.py:toggle_notifications |
| POST | `/api/notifications/{notification_id}/dismiss` | user | notifications.py:dismiss_notification |
| GET | `/api/offline/where` | user | offline.py:where (for Jellyfin's pages through the plugin: the Offline page's address, can_download) |
| GET | `/api/offline/items/{item_id}` | user | offline.py:item (may this person save it: Can save offline, visible to them, not still recording; what the page keeps. A show or a season (`?season=N`: that season of a show): `{kind, name, episodes: [...]}`) |
| GET | `/api/offline/items/{item_id}/poster` | user | offline.py:poster |
| GET | `/api/offline/items/{item_id}/subtitles` | user | offline.py:subtitles (the files beside the title in the person's languages as WebVTT, their mode, `ready`; queues the title) |
| GET | `/api/offline/items/{item_id}/video` | user | offline.py:video (`?can=hevc`: what the browser plays besides H.264/AAC; `device=phone`: the phone copy. An MP4 that fits: Jellyfin's Download, ranges passed through; anything else: the MP4 Tentacle makes (services/offline_convert.py), read as it grows: `X-Offline-Job`, `X-Offline-From`, `X-Offline-Estimate`; a normal file with its size once made) |
| POST | `/api/offline/progress` | user | offline.py:progress (where they stopped offline → Jellyfin, unless Jellyfin's is newer) |
| POST | `/api/offline/saves` | user | offline.py:save (`{items, device: phone\|pc, can, push_endpoint}` → per item `ready` (`direct` or `size`), `preparing` (`fraction`, `estimate`), `failed` or `refused` with words: services/offline_saves.py) |
| GET | `/api/offline/saves` | user | offline.py:saves (`?ids=a,b&device=&can=`: how far the server got, this person's only; `unknown` when it has no such request) |
| DELETE | `/api/offline/saves/{item_id}` | user | offline.py:saved (`?device=&can=`: the device has it, or removed it: the server's copy may go; unfinished and wanted by nobody → stopped) |
| GET | `/api/offline/push` | user | offline.py:push_key (the server's VAPID public key) |
| POST | `/api/offline/push` | user | offline.py:push_subscribe (`{endpoint, keys: {p256dh, auth}}`; 400 unless a browser push service's https address) |
| DELETE | `/api/offline/push` | user | offline.py:push_unsubscribe |
| GET | `/api/watch/prefs` | user | subtitles.py:my_prefs (their languages, mode, skip intro/credits/ads (`skip_ads`), `own`, `menu_chosen` (false while their languages are only the built-in English; the plugin cuts the subtitle menu to `subtitle_languages` either way, a short list on a file on disk kept while false), `menu_languages` (for older plugins: their languages, [] while `menu_chosen` is false = uncut), `audio_language` ("Films in": `original` or a code) and `audio_version` (the version's name the plugin puts first), `kid`, the language list) |
| PUT | `/api/watch/prefs` | user | subtitles.py:save_my_prefs (also written to their Jellyfin user configuration; topic "watch" to their clients) |
| POST | `/api/watch/prefs/reset` | user | subtitles.py:reset_my_prefs (back to the household's) |
| GET | `/api/watch/defaults` | admin | subtitles.py:get_defaults (grown-ups' and kids' starting point) |
| PUT | `/api/watch/defaults` | admin | subtitles.py:save_defaults |
| GET | `/api/providers` | admin | providers.py:list_providers |
| POST | `/api/providers` | admin | providers.py:create_provider |
| DELETE | `/api/providers/{provider_id}` | admin | providers.py:delete_provider |
| PUT | `/api/providers/{provider_id}` | admin | providers.py:update_provider |
| GET | `/api/providers/{provider_id}/addresses` | admin | providers.py:list_addresses |
| POST | `/api/providers/{provider_id}/addresses` | admin | providers.py:add_addresses |
| DELETE | `/api/providers/{provider_id}/addresses/{address_id}` | admin | providers.py:remove_address |
| POST | `/api/providers/{provider_id}/addresses/test` | admin | providers.py:test_addresses |
| POST | `/api/providers/{provider_id}/addresses/{address_id}/use` | admin | providers.py:use_address |
| POST | `/api/providers/{provider_id}/addresses/{address_id}/keep` | admin | providers.py:keep_address (the Health banner's Keep: the address in use stays; that one isn't offered again this incident; 409 when not failing) |
| GET | `/api/providers/{provider_id}/categories` | admin | providers.py:get_categories |
| POST | `/api/providers/{provider_id}/categories/update` | admin | providers.py:update_categories |
| POST | `/api/providers/{provider_id}/categories/{category_id}/tag` | admin | providers.py:update_category_tag |
| POST | `/api/providers/{provider_id}/fetch-categories` | admin | providers.py:fetch_categories |
| GET | `/api/providers/{provider_id}/preview` | admin | providers.py:preview_sync |
| POST | `/api/providers/{provider_id}/test` | admin | providers.py:test_provider |
| GET | `/api/requests` | admin | family.py:all_requests |
| GET | `/api/requests/downloads` | admin | family.py:downloads_by_person |
| GET | `/api/requests/count` | admin | family.py:waiting_count |
| GET | `/api/requests/mine` | user | family.py:my_requests |
| DELETE | `/api/requests/mine/{request_id}` | user | family.py:take_back |
| GET | `/api/requests/mode` | user | family.py:my_request_mode |
| POST | `/api/requests/{request_id}/approve` | admin | family.py:approve |
| POST | `/api/requests/{request_id}/decline` | admin | family.py:decline |
| GET | `/api/radarr/logs/recent` | admin | radarr.py:get_recent_log_entries |
| GET | `/api/radarr/logs/stream` | admin | radarr.py:stream_logs |
| GET | `/api/radarr/migration/preview` | admin | radarr.py:preview_migration_endpoint |
| POST | `/api/radarr/migration/run` | admin | radarr.py:run_migration |
| GET | `/api/radarr/quality-profiles` | admin | radarr.py:get_quality_profiles |
| GET | `/api/radarr/rootfolders` | admin | radarr.py:get_root_folders |
| POST | `/api/radarr/scan` | admin | radarr.py:trigger_radarr_scan |
| GET | `/api/radarr/scan/status` | admin | radarr.py:get_scan_status |
| POST | `/api/radarr/webhook` | none | radarr.py:radarr_webhook |
| POST | `/api/radarr/write-nfos` | admin | radarr.py:write_nfos |
| GET | `/api/settings` | admin | settings.py:get_settings |
| POST | `/api/settings` | admin | settings.py:update_settings |
| POST | `/api/settings/check` | admin | settings.py:check_service |
| GET | `/api/settings/connection-status` | admin | settings.py:connection_status |
| POST | `/api/settings/initial-scan` | admin | settings.py:trigger_initial_scan |
| POST | `/api/settings/jellyfin-login` | admin | settings.py:jellyfin_login |
| POST | `/api/settings/jellyfin-music/create-library` | admin | settings.py:create_jellyfin_music_library |
| GET | `/api/settings/jellyfin-music/libraries` | admin | settings.py:jellyfin_music_libraries |
| GET | `/api/settings/paths` | admin | settings.py:check_paths |
| GET | `/api/settings/plugin-keys` | user | settings.py:get_plugin_keys |
| POST | `/api/segments/opened/{item_id}` | user | subtitles.py:segments_opened (the plugin: someone opened a series/season/episode page; its next episode is read ahead for Skip intro, `{queued}`) |
| GET | `/api/segments/{item_id}` | none (allowlisted: times only) | subtitles.py:segments_for (the plugin's media segment provider: `{segments: [{type: Intro|Outro|Commercial, start_ms, end_ms, source}]}`; Commercial = a recording's ad breaks, services/ad_breaks.py) |
| POST | `/api/subtitles/playing/{item_id}` | user | subtitles.py:playing (the plugin: someone started it; it and its season's next 6 episodes are queued) |
| GET | `/api/subtitles/queue` | admin | subtitles.py:queue_list |
| GET | `/api/subtitles/{item_id}/status` | user (titles Jellyfin shows them; all `{item_id}` routes, 404 otherwise) | subtitles.py:status (state, files, place in line, % read and seconds left) |
| GET | `/api/subtitles/{item_id}/embedded` | user | subtitles.py:embedded_tracks (the plugin's extraction patch: `tracks`: stream indexes Tentacle has a copy of; `?wait=` puts a title not read yet first in line and waits, at most 20 min; `?want=` (tracks picked): a title read before a language was added, or being read again, answers at once when every picked track is among the copies (re-read in the background), else waits too) |
| GET | `/api/subtitles/{item_id}/stream/{index}.srt` | user | subtitles.py:embedded (Tentacle's copy of one embedded track) |
| POST | `/api/subtitles/{item_id}/another` | user | subtitles.py:another (`{"language"}`: "Subtitles wrong? Get another") |
| GET | `/api/similar/{media_type}/{tmdb_id}` | user | similar.py:related (TMDB collection / recommendations / similar ids for the plugin's More Like This, kept 7 days, plus `tentacle_tags` and `library`: the Jellyfin ids of those in the library, from Discover's cached library map (`_get_jellyfin_tmdb_items`, refreshed in the background, never waited for) and Tentacle's rows; #292) |
| GET | `/api/settings/raw` | admin | settings.py:get_settings_raw |
| GET | `/api/settings/artwork-language` | admin | settings.py:get_artwork_language (household artwork language, choices, logo-check progress; #888) |
| POST | `/api/settings/artwork-language` | admin | settings.py:set_artwork_language (`{"language": "fr"}`, "" = same as Jellyfin) |
| GET | `/api/settings/schedule-info` | admin | settings.py:schedule_info |
| POST | `/api/settings/service-options` | admin | settings.py:service_options |
| GET | `/api/settings/stale-files` | admin | settings.py:check_stale_files |
| POST | `/api/settings/stale-files/delete` | admin | settings.py:delete_stale_files |
| POST | `/api/settings/stale-files/dismiss` | admin | settings.py:dismiss_stale_files |
| POST | `/api/settings/test` | admin | settings.py:test_connection |
| POST | `/api/settings/test-pushover` | admin | settings.py:test_pushover |
| POST | `/api/settings/test-webhook` | admin | settings.py:test_webhook |
| GET | `/api/smartlists` | user | smartlists.py:list_smartlists |
| POST | `/api/smartlists/add-row` | user | smartlists.py:add_row |
| GET | `/api/smartlists/all-playlists` | user | smartlists.py:all_playlists |
| GET | `/api/smartlists/auto-playlists` | user | smartlists.py:list_auto_playlists |
| POST | `/api/smartlists/auto-playlists/toggle` | user | smartlists.py:toggle_auto_playlist |
| GET | `/api/smartlists/available-playlists` | user | smartlists.py:available_playlists |
| GET | `/api/smartlists/builtin-sections` | user | smartlists.py:list_builtin_sections |
| POST | `/api/smartlists/card-previews` | user | smartlists.py:set_card_previews |
| GET | `/api/smartlists/health` | user | smartlists.py:playlist_health |
| POST | `/api/smartlists/hero` | user | smartlists.py:set_hero |
| POST | `/api/smartlists/hero-sort` | user | smartlists.py:set_hero_sort |
| GET | `/api/smartlists/home-config` | user | smartlists.py:read_home |
| POST | `/api/smartlists/merge-continue-watching` | user | smartlists.py:set_merge_continue_watching |
| POST | `/api/smartlists/notify` | user | smartlists.py:notify |
| POST | `/api/smartlists/preview-count` | user | smartlists.py:preview_count |
| POST | `/api/smartlists/refresh-playlists` | user | smartlists.py:refresh_playlists |
| POST | `/api/smartlists/remove-row` | user | smartlists.py:remove_row |
| POST | `/api/smartlists/reorder` | user | smartlists.py:reorder |
| POST | `/api/smartlists/row-max-items` | user | smartlists.py:set_row_max_items |
| POST | `/api/smartlists/row-shape` | user | smartlists.py:set_row_shape |
| POST | `/api/smartlists/sort` | user | smartlists.py:set_playlist_sort |
| POST | `/api/smartlists/sync` | user | smartlists.py:sync |
| POST | `/api/smartlists/sync-one` | user | smartlists.py:sync_one |
| GET | `/api/smartlists/sync-status` | user | smartlists.py:sync_status |
| POST | `/api/smartlists/toolbar` | user | smartlists.py:set_toolbar |
| GET | `/api/smartlists/version` | none | smartlists.py:playlist_version |
| POST | `/api/smartlists/write-home-config` | user | smartlists.py:write_home |
| GET | `/api/sonarr/quality-profiles` | admin | sonarr.py:get_quality_profiles |
| GET | `/api/sonarr/rootfolders` | admin | sonarr.py:get_root_folders |
| POST | `/api/sonarr/scan` | admin | sonarr.py:trigger_sonarr_scan |
| GET | `/api/sonarr/scan/status` | admin | sonarr.py:get_scan_status |
| POST | `/api/sonarr/webhook` | none | sonarr.py:sonarr_webhook |
| POST | `/api/sonarr/write-nfos` | admin | sonarr.py:write_nfos |
| GET | `/api/sync/activity` | admin | sync.py:get_activity |
| POST | `/api/sync/cancel` | admin | sync.py:cancel_sync |
| GET | `/api/sync/dashboard` | admin | sync.py:get_dashboard |
| GET | `/api/sync/feed` | admin | sync.py:get_new_additions_feed |
| GET | `/api/sync/history` | admin | sync.py:get_sync_history |
| GET | `/api/sync/progress/{provider_id}` | admin | sync.py:stream_sync_progress |
| GET | `/api/sync/progress/{provider_id}/poll` | admin | sync.py:poll_sync_progress |
| POST | `/api/sync/refresh-tags` | admin | sync.py:refresh_tags |
| POST | `/api/sync/run-now` | admin | sync.py:run_now (Settings → Sync now: the nightly sync, now; one at a time) |
| GET | `/api/sync/run-now` | admin | sync.py:run_now_status |
| GET | `/api/sync/stats` | admin | sync.py:get_library_stats |
| GET | `/api/sync/status` | admin | sync.py:get_sync_status |
| GET | `/api/sync/summary` | admin | sync.py:get_sync_summary |
| POST | `/api/sync/trigger` | admin | sync.py:trigger_sync |
| GET | `/api/tags/condition-options` | user | tags.py:condition_options |
| GET | `/api/tags/rules` | user | tags.py:list_rules |
| POST | `/api/tags/rules` | user | tags.py:create_rule |
| DELETE | `/api/tags/rules/{rule_id}` | user | tags.py:delete_rule |
| PUT | `/api/tags/rules/{rule_id}` | user | tags.py:update_rule |
| GET | `/api/updates` | user | updates.py:updates (server-sent events: the dashboard's live channel, services/live_updates.py) |
| GET | `/api/vod/{kind}/{token_file}` | none | vod.py:vod_stream (with `X-Tentacle-Offline: 1`: a download to watch offline, its own "download" lease) |
| POST | `/api/vod/link` | user (the plugin forwards the downloader's Jellyfin token as `?api_key=`; the body must carry a provider's own login) | vod.py:vod_link (the plugin's Download hook: a direct-provider `.strm` → the relay's path) |
| GET | `/api/stream/problem?item=<Jellyfin item id>` | user | vod.py:stream_problem (why a streamed film/episode can't open: `{"problem": {"reason", "title", "text"}}` or `{"problem": null}`; reasons expired, account, unavailable, busy, unreachable; family words never name the provider, an admin's do; services/stream_problems.py) |
| GET | `/api/widget/status` | none | widget.py:widget_status |
| GET | `/api/youtube/channels` | admin | youtube.py:list_channels |
| POST | `/api/youtube/channels` | admin | youtube.py:add_channel |
| DELETE | `/api/youtube/channels/{channel_id}` | admin | youtube.py:delete_channel |
| POST | `/api/youtube/channels/{channel_id}/live` | admin | youtube.py:toggle_live |
| PUT | `/api/youtube/channels/{channel_id}/followers` | admin | youtube.py:set_followers |
| GET | `/api/youtube/people` | admin | youtube.py:youtube_people |
| GET | `/api/my/youtube` | user | my_youtube.py:my_youtube |
| POST | `/api/my/youtube` | user (not kids) | my_youtube.py:add_my_channel |
| DELETE | `/api/my/youtube/{channel_id}` | user (not kids) | my_youtube.py:remove_my_channel |
| GET | `/api/youtube/diagnose` | admin | youtube.py:diagnose |
| GET | `/api/youtube/live/{channel_id}/master.m3u8` | none | youtube.py:live_master |
| GET | `/api/youtube/live/{channel_id}/stream.ts` | none | youtube.py:live_stream |
| GET | `/api/youtube/ping` | none | youtube.py:ping |
| POST | `/api/youtube/refill` | admin | youtube.py:refill |
| POST | `/api/youtube/refresh` | admin | youtube.py:refresh_now |
| GET | `/api/youtube/refresh/status` | admin | youtube.py:refresh_status |
| POST | `/api/youtube/reprobe` | admin | youtube.py:reprobe |
| POST | `/api/youtube/setup` | admin | youtube.py:save_setup |
| GET | `/api/youtube/status` | admin | youtube.py:status |
| GET | `/api/youtube/traffic` | admin | youtube.py:traffic_status |
| POST | `/api/youtube/traffic` | admin | youtube.py:save_traffic |
| GET | `/api/youtube/v/{video_id}/master.m3u8` | none | youtube.py:master_playlist |
| GET | `/api/youtube/v/{video_id}/r/{token}` | none | youtube.py:proxied |
| GET | `/device.xml` | none | livetv.py:hdhr_device_xml |
| GET | `/discover.json` | none | livetv.py:hdhr_discover |
| GET | `/hdhr/device.xml` | none | livetv.py:hdhr_device_xml |
| GET | `/hdhr/discover.json` | none | livetv.py:hdhr_discover |
| GET | `/hdhr/lineup.json` | none | livetv.py:hdhr_lineup |
| POST | `/hdhr/lineup.post` | none | livetv.py:hdhr_lineup_post |
| GET | `/hdhr/lineup_status.json` | none | livetv.py:hdhr_lineup_status |
| GET | `/hdhr/xmltv.xml` | none | livetv.py:hdhr_xmltv |
| GET | `/lineup.json` | none | livetv.py:hdhr_lineup |
| POST | `/lineup.post` | none | livetv.py:hdhr_lineup_post |
| GET | `/lineup_status.json` | none | livetv.py:hdhr_lineup_status |

Outside `/api`: `GET /tv` (no sign-in, family.py:tv_app_download) redirects
to the newest TV app APK on GitHub; people type Tentacle's address + `/tv`
into the Downloader app on a TV.
