# Tentacle plugin: HTTP API

The Jellyfin plugin (`tentacle-plugin/`, C#) adds these routes to the
Jellyfin server. Clients: the web UI the plugin injects (`home.js`,
`navbar.js`, ...), the Android TV app (jellyfin-tentacle-androidtv, "TV
client" column), and the Tentacle server (`/Tentacle/Refresh` after a sync).

Source of truth: the controllers in `tentacle-plugin/Api/*.cs`. List the
current routes with

```
grep -n -E '\[(Route|Http(Get|Post|Put|Delete))' tentacle-plugin/Api/*.cs
```

and update this table when you add, remove or change one (generated
2026-09-28, 93 routes).

## Auth

- **user**: `[Authorize]`, any signed-in Jellyfin user. Clients send the
  user's own Jellyfin access token (the TV client as `?api_key=`, the web UI
  as the usual Jellyfin auth header) plus `?userId=`.
  `CallerIdentity.ResolveAsync` then checks that the token's user *is* that
  `userId` (a server API key, with no user behind it, may act as anyone),
  and that the user may read the playlist asked for. `[Authorize]` alone only
  proves someone is signed in: every user-scoped endpoint must go through
  `CallerIdentity`, or one account could read or change another's data.
- **admin**: `[Authorize(Policy = "RequiresElevation")]`: a Jellyfin
  administrator or the server API key (the Tentacle server calls
  `/Tentacle/Refresh` with it).
- **none**: no attribute, anonymous on purpose: the injected web assets,
  `/Tentacle/Boot` (must work from any page state), and the image proxy.

Gotchas:

- Jellyfin user ids come with dashes from the SDK; the Tentacle server
  stores them without. Normalize before comparing.
- The TV client's `refreshPluginCache()` calls `/Tentacle/Refresh`, which is
  admin-only, with the user's token (a non-admin gets 403, which it only
  logs). Nothing calls that function today.
- When the plugin cannot read the user's home config from the server
  (timeout, refused, 5xx), `/TentacleHome/Sections` and `/HeroConfig`
  answer **503**, never the `enabled: false` that means "home turned off"
  (#257): clients keep the rows and hero they show. Its `error` says
  "Tentacle refused this sign-in" when the server answered 401/403 for the
  caller's token, "Tentacle did not answer" otherwise (#951; no client reads
  it). `/TentacleHome/Toolbar`
  still answers 200 with the default buttons, marked `fallback: true`, so a
  client that already has the user's own toolbar keeps it.
- **Home version**: `/TentacleHome/Sections`, `/Toolbar` and `/HeroConfig`
  carry `homeVersion`, the user's home version from the server's
  `/api/smartlists/home-config` (0 from an older server). `POST
  /Tentacle/Refresh?userId=<id>&homeVersion=<v>` (a save of one user's home
  or toolbar) clears only that user's home caches and pushes only to that
  user; without `userId` it is the full refresh (every cache, every user).
  The LibraryChanged push carries one `CollectionFolders` entry
  `tentacle-home:<user id without dashes, or *>:<version>`; the TV app
  remembers it and catches up on view, foreground and reconnect.
- **Live TV changed**: `POST /Tentacle/Refresh?scope=livetv&homeVersion=<v>`
  (Tentacle, after every Live TV setup run) clears nothing and sends every
  connected user an empty LibraryChanged with `tentacle-livetv:<v>` in
  `CollectionFolders`; open guides read their channel list again.
- **Requests, activity, notifications changed**: `POST
  /Tentacle/Notify?userIds=<ids>&topics=<requests,activity,notifications,recordings,status,watch>`
  (Tentacle, services/live_updates.py) sends those users' sessions a
  `RefreshProgress` message with Data `{"ItemId": "tentacle", "Progress":
  "0", "Tentacle": "<topics>"}` (only to users with a session). "watch"
  (their subtitle or skip choices changed) also drops the plugin's copy of
  those people's choices (WatchPrefs) before the menus are built again. Not a
  LibraryChanged: TV builds up to 1.25 reload Home on every one; no item
  has the id "tentacle", so Jellyfin's own pages ignore it. Jellyfin Web's
  tentacle-notifications.js and the TV app read again at once. An older
  plugin answers 404 and the clients keep polling. `status` (what's wrong
  with Live TV's provider changed, everyone): Jellyfin Web's guide
  (tentacle-livetv.js) and the TV app's guide read FamilyStatus again; a
  plugin older than this ignores the topic (400 when it is alone).
- `POST /Tentacle/Playlists/PruneDead` with `"Async": true` answers 202
  `{runId}` at once and prunes in the background (one prune at a time); the
  server polls `GET .../PruneDead/{runId}` (running / done with the summary /
  failed; 404 after a Jellyfin restart) and holds its playlist lock until
  then (#181). Without the flag (an older server) it answers the summary
  when done, as before.

## Routes

| Method | Path | Auth | Handler | TV client |
|---|---|---|---|---|
| GET | `/Tentacle/Assets/{fileName}` | none | GetAsset |  |
| GET | `/Tentacle/Boot` | none | GetBoot |  |
| GET | `/Tentacle/Config` | user | GetConfig |  |
| POST | `/Tentacle/Deletions/{mediaType}/{tmdbId}/Confirm` | admin | ConfirmDeletion |  |
| GET | `/Tentacle/HomeConfig` | admin | GetHomeConfig |  |
| GET | `/Tentacle/Offline` | user | GetOffline (asks Tentacle's `/api/offline/where` with the caller's own token: the Offline page's address, can_download) |  |
| GET | `/Tentacle/StreamProblem?itemId=` | user | GetStreamProblem (asks Tentacle's `/api/stream/problem` with the caller's own token: why a streamed title can't open, `{"problem": {reason, title, text}}` or `{"problem": null}`; for every client) |  |
| GET | `/Tentacle/MdbList/Ratings` | user | GetRatings |  |
| POST | `/Tentacle/Notify` | admin | Notify |  |
| POST | `/Tentacle/Segments/Refresh` | admin | SegmentsController.Refresh (`?itemIds=`: Tentacle found or changed their intro/credits or a recording's ad breaks; Jellyfin runs its segment providers for them, overwriting) |  |
| GET | `/Tentacle/TimerCancelled/{timerId}` | admin | TimerCancelled (Tentacle confirms a cancel the plugin passed on) |  |
| POST | `/Tentacle/Recordings/{itemId}/Retime` | admin | RecordingRetimeController.Retime (Tentacle's after-recording clock check, #869; `?dryRun=true` copies and checks only; `?start=` the programme's start, UTC; 409 while it records) |  |
| GET | `/Tentacle/Recordings/{itemId}/growing.m3u8` | user (may see it) | GrowingRecordingController.Playlist (#929: a recording in progress as an HLS EVENT list of ~6 s `#EXT-X-BYTERANGE` segments of its own .ts, `#EXT-X-DISCONTINUITY` at a clock step, `#EXT-X-ENDLIST` once Jellyfin stops recording; segment URIs carry the caller's `ApiKey`; Jellyfin Web is sent here by GrowingRecordingWebFilter) |  |
| GET | `/Tentacle/Recordings/{itemId}/growing.ts` | user (may see it) | GrowingRecordingController.Segment (the recording's bytes by `Range`, 206 `bytes a-b/<size so far>`; from the file as the list opened it) |  |
| POST | `/Tentacle/Recordings/{itemId}/Premiere` | admin | RecordingRetimeController.Premiere (`?date=` UTC; only when PremiereDate is empty) |  |
| GET | `/Tentacle/Playlists/Ownerless` | admin | GetOwnerlessPlaylists |  |
| POST | `/Tentacle/Playlists/PruneDead` | admin | PruneDeadPlaylistEntries |  |
| GET | `/Tentacle/Playlists/PruneDead/{runId}` | admin | GetPruneRun |  |
| POST | `/Tentacle/Playlists/{playlistId}/Items/{entryId}/Move/{newIndex}` | user | MovePlaylistItem |  |
| POST | `/Tentacle/Refresh` | admin | Refresh | yes |
| GET | `/Tentacle/TestConnection` | admin | TestConnection |  |
| GET | `/Tentacle/Tmdb/EpisodeRating` | user | GetEpisodeRating |  |
| GET | `/Tentacle/Tmdb/SeasonRatings` | user | GetSeasonRatings |  |
| GET | `/Tentacle/details.css` | none | GetDetailsCss |  |
| GET | `/Tentacle/details.js` | none | GetDetailsJs |  |
| GET | `/Tentacle/discover.css` | none | GetDiscoverCss |  |
| GET | `/Tentacle/discover.js` | none | GetDiscoverJs |  |
| GET | `/Tentacle/favorites.css` | none | GetFavoritesCss |  |
| GET | `/Tentacle/favorites.js` | none | GetFavoritesJs |  |
| GET | `/Tentacle/home.css` | none | GetHomeCss |  |
| GET | `/Tentacle/home.js` | none | GetHomeJs |  |
| GET | `/Tentacle/livetv.css` | none | GetLiveTvCss |  |
| GET | `/Tentacle/livetv.js` | none | GetLiveTvJs |  |
| GET | `/Tentacle/login.css` | none | GetLoginCss |  |
| GET | `/Tentacle/login.js` | none | GetLoginJs |  |
| GET | `/Tentacle/logo.png` | none | GetLogo |  |
| GET | `/Tentacle/mdblist.css` | none | GetMdbListCss |  |
| GET | `/Tentacle/mdblist.js` | none | GetMdbListJs |  |
| GET | `/Tentacle/mediabar.css` | none | GetMediaBarCss |  |
| GET | `/Tentacle/mediabar.js` | none | GetMediaBarJs |  |
| GET | `/Tentacle/navbar.css` | none | GetNavbarCss |  |
| GET | `/Tentacle/navbar.js` | none | GetNavbarJs |  |
| GET | `/Tentacle/notifications.css` | none | GetNotificationsCss |  |
| GET | `/Tentacle/notifications.js` | none | GetNotificationsJs |  |
| GET | `/Tentacle/play.js` | none | GetPlayJs | Play links from the dashboard (`&tentaclePlay=1`) |
| GET | `/Tentacle/why.js` | none | GetWhyJs | The reason over the player when a stream can't open (asks `/Tentacle/StreamProblem`) |
| GET | `/Tentacle/search.css` | none | GetSearchCss |  |
| GET | `/Tentacle/search.js` | none | GetSearchJs |  |
| GET | `/Tentacle/tmdb.js` | none | GetTmdbJs |  |
| GET | `/TentacleDiscover/Activity` | user | GetActivity | yes |
| POST | `/TentacleDiscover/AddToRadarr` | user | AddToRadarr | yes |
| POST | `/TentacleDiscover/AddToSonarr` | user | AddToSonarr | yes |
| POST | `/TentacleDiscover/ArrCheck` | user | ArrCheck | yes |
| POST | `/TentacleDiscover/ArrGrab` | user | ArrGrab | yes |
| POST | `/TentacleDiscover/ArrRemove` | user | ArrRemove | yes |
| POST | `/TentacleDiscover/ArrSearch` | user | ArrSearch | yes |
| POST | `/TentacleDiscover/ArrStopMissing` | user | ArrStopMissing | yes |
| GET | `/TentacleDiscover/Config` | user | GetDiscoverConfig |  |
| GET | `/TentacleDiscover/Detail/{mediaType}/{tmdbId}` | user | GetDetail | yes |
| GET | `/TentacleDiscover/DetailTvdb/{tvdbId}` | user | GetDetailTvdb | yes |
| POST | `/TentacleDiscover/FixMatch/movie/{tmdbId}` | user | FixMatch | yes |
| GET | `/TentacleDiscover/FixMatch/movie/{tmdbId}/Frames` | user | FixMatchFrames | yes |
| GET | `/TentacleDiscover/FixMatch/movie/{tmdbId}/Suggestions` | user | FixMatchSuggestions | yes |
| POST | `/TentacleDiscover/Follow/{tmdbId}` | user | ToggleFollow | yes |
| GET | `/TentacleDiscover/Genre` | user | GetByGenre | yes |
| GET | `/TentacleDiscover/FamilyStatus` | user | GetFamilyStatus | yes |
| GET | `/TentacleDiscover/LivePreview` | user | GetLivePreview (`/api/live/preview`, caller's token passed on; `?previewing=true`; no answer = `previews` false) | yes |
| GET | `/TentacleDiscover/Recordings/{upcoming,history,marks,rules}` | user | GetRecordings (read-only, caller's token passed on) | yes |
| GET | `/TentacleDiscover/MultiView` | user | GetMultiView (multi-view: can the caller start one, `max_tiles`, their running session; every MultiView call passes the device id of the caller's token on as `deviceId`: one multi-view per device) | yes |
| POST | `/TentacleDiscover/MultiView` | user | StartMultiView (`{item_ids}`; 409 + message when connections are short) | yes |
| PUT | `/TentacleDiscover/MultiView/{id}` | user | ChangeMultiView (swap / remove a channel) | yes |
| POST | `/TentacleDiscover/MultiView/{id}/Keepalive` | user | KeepMultiView (every ~15 s while a channel plays full screen) | yes |
| DELETE | `/TentacleDiscover/MultiView/{id}` | user | CloseMultiView | yes |
| GET | `/TentacleDiscover/CatchUp/Channels` | user | GetCatchUpChannels (#867: the caller's channels with catch-up and their days) | yes |
| GET | `/TentacleDiscover/CatchUp/Programmes?itemId=` | user | GetCatchUpProgrammes (what a channel aired that can be replayed) | yes |
| POST | `/TentacleDiscover/CatchUp` | user | OpenCatchUp (`{item_id, start, end, title}` → `{id, start, end, oldest, at}`; 409 + `detail` when it isn't in the archive) | yes |
| GET | `/TentacleDiscover/CatchUp/{id}/Stream?at=` | anonymous (replay id) | CatchUpStream (MPEG-TS for a player; `at` epoch s, floored to the minute; seek = a new read) | yes |
| GET | `/TentacleDiscover/CatchUp/{id}/Web?at=` | anonymous (replay id) | CatchUpWeb (fragmented MP4 for Jellyfin Web's replay player) | web |
| GET | `/TentacleDiscover/MultiView/{id}/Stream` | anonymous; the session id is the secret | MultiViewStream (the picture passed through, MPEG-TS) | yes |
| GET | `/TentacleDiscover/MultiView/{id}/Web?audio=N` | anonymous; the session id is the secret | MultiViewWeb (`web.mp4`: fragmented MP4 with tile N's sound, for Jellyfin Web) | no (web) |
| GET | `/TentacleDiscover/LivePreview/{itemId}/Stream` | user | LivePreviewStream (`/api/live/preview/{id}/stream.mp4`, caller's token passed on: the web guide's muted preview) | no (web) |
| GET | `/Tentacle/recordings.js`, `/Tentacle/recordings.css` | none | GetRecordingsJs/Css |  |
| GET | `/TentacleDiscover/Genres` | user | GetGenres | yes |
| GET | `/TentacleDiscover/ImageProxy/{cacheKey}` | none | ImageProxy |  |
| GET | `/TentacleDiscover/Items` | user | GetDiscoverItems | yes |
| DELETE | `/TentacleDiscover/LibraryItem/{mediaType}/{tmdbId}` | user | DeleteLibraryItem | yes |
| GET | `/TentacleDiscover/ListMissing` | user | GetListMissing | yes |
| GET | `/TentacleDiscover/Lists` | user | GetLists | yes |
| POST | `/TentacleDiscover/ManageEpisodes` | user | ManageEpisodes | yes |
| GET | `/TentacleDiscover/Notifications` | user | GetNotifications (`?offline=1` forwarded: Save offline's "ready to save" too; Jellyfin web sends it, the TV app doesn't) | yes |
| POST | `/TentacleDiscover/Notifications/DismissAll` | user | DismissAllNotifications |  |
| POST | `/TentacleDiscover/Notifications/Toggle` | user | ToggleNotifications |  |
| POST | `/TentacleDiscover/Notifications/{notificationId}/Dismiss` | user | DismissNotification | yes |
| GET | `/TentacleDiscover/Providers` | user | GetStreamingProviders | yes |
| GET | `/TentacleDiscover/RequestMode` | user | GetRequestMode | yes |
| POST | `/TentacleDiscover/Requests/{requestId}/Approve` | admin | ApproveRequest (`/api/requests/{id}/approve`, caller's token passed on: Tentacle checks again; long client, it can wait on Radarr/Sonarr): the web request toast | no (web) |
| POST | `/TentacleDiscover/Requests/{requestId}/Decline` | admin | DeclineRequest (`/api/requests/{id}/decline`, no reason) | no (web) |
| GET | `/TentacleDiscover/RadarrFolders` | user | GetRadarrFolders |  |
| GET | `/TentacleDiscover/RadarrProfiles` | user | GetRadarrProfiles | yes |
| POST | `/TentacleDiscover/ReplaceCopy/{mediaType}/{tmdbId}` | user | ReplaceCopy | yes |
| GET | `/TentacleDiscover/Search` | user | SearchDiscover | yes |
| GET | `/TentacleSubs/Prefs` | user | SubtitlesController.Prefs (`/api/watch/prefs`, caller's token: their languages, when, skip intro/credits/ads) | web |
| GET | `/TentacleSubs/Status/{itemId}` | user | SubtitlesController.Status (`/api/subtitles/{id}/status`: being read / ready, % and time left) | web |
| POST | `/TentacleSubs/Another/{itemId}` | user | SubtitlesController.Another (body `{"language"}`; `/api/subtitles/{id}/another`, 20-min client: may read the title's sound first) | web |
| GET | `/TentacleDiscover/Season/{tmdbId}/{seasonNumber}` | user | GetSeasonEpisodes | yes |
| GET | `/TentacleDiscover/SeasonTvdb/{tvdbId}/{seasonNumber}` | user | GetSeasonEpisodesTvdb | yes |
| GET | `/TentacleDiscover/Seasons/{tmdbId}` | user | GetSeasons | yes |
| GET | `/TentacleDiscover/SeasonsTvdb/{tvdbId}` | user | GetSeasonsTvdb | yes |
| GET | `/TentacleDiscover/SonarrEpisodes/{tmdbId}` | user | GetSonarrEpisodes | yes |
| GET | `/TentacleDiscover/SonarrFolders` | user | GetSonarrFolders |  |
| GET | `/TentacleDiscover/SonarrProfiles` | user | GetSonarrProfiles | yes |
| GET | `/TentacleDiscover/Streaming` | user | GetNewOnStreaming | yes |
| GET | `/TentacleDiscover/VodEpisodes/{tmdbId}` | user | GetVodEpisodes | yes |
| POST | `/TentacleDiscover/WrongMatch/movie/{tmdbId}` | user | ReportWrongMatch | yes |
| GET | `/TentacleHome/ContinueWatching` | user | GetContinueWatching | yes |
| GET | `/TentacleHome/NextUp` | user | GetNextUpRow (Tentacle's Next Up row) | yes |
| GET | `/TentacleHome/Hero` | user | GetHeroItems | yes |
| POST | `/TentacleHome/Hero` | user | SetHero | yes |
| GET | `/TentacleHome/HeroConfig` | user | GetHeroConfig | yes |
| GET | `/TentacleHome/Playlists` | user | GetPlaylists | yes |
| GET | `/TentacleHome/Recordings` | user | GetRecordingsRow | yes |
| POST | `/TentacleHome/Reorder` | user | ReorderSections | yes |
| GET | `/TentacleHome/Section/{playlistId}` | user | GetSectionItems | yes |
| GET | `/TentacleHome/Sections` | user | GetSections | yes |
| GET | `/TentacleHome/Toolbar` | user | GetToolbar | yes |
| GET | `/TentacleHome/UserSettings` | user | GetUserSettings |  |
| POST | `/TentacleHome/UserSettings` | user | SaveUserSettings |  |
| GET | `/TentacleHome/Version` | user | GetPlaylistVersion |  |
| GET | `/TentacleMusic/Album/{id}` | user | Album |  |
| GET | `/TentacleMusic/Artist/{id}` | user | Artist |  |
| GET | `/TentacleMusic/Config` | user | GetConfig |  |
| POST | `/TentacleMusic/Request` | user | RequestAlbum |  |
| GET | `/TentacleMusic/Search` | user | Search |  |
| GET | `/TentacleMusic/Song` | user | Song |  |
