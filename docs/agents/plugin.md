# Tentacle plugin (`tentacle-plugin/`): internals

Reference for coding agents; every route and its auth:
[plugin-api.md](plugin-api.md). Where this and the code disagree, the code
wins.

One plugin instead of five: Tentacle's home screen (hero + playlist rows),
navbar, Discover and Activity tabs, unified TMDB search, an item detail
overlay, the media bar, MDBList and TMDB ratings, Live TV tweaks and
download notifications, all in Jellyfin's web UI. .NET 9, Jellyfin 10.11
(`Jellyfin.Controller`), Harmony for the injection.

## Layout

```
Plugin.cs, PluginServiceRegistrator.cs   entry point; services (HomeScreenManager, PlaylistManager, LibraryDeleteHandler), the MVC filter and the Harmony patch
Configuration/                          PluginConfiguration (TentacleUrl), configPage.html
Api/                                    controllers (see plugin-api.md); CallerIdentity (who may act as which user)
Patching/                               HarmonyInit, IndexHtmlPatch (injects the CSS/JS into index.html), TransformedFileInfo
Services/LiveTvIsolation.cs             Live TV per person: Harmony prefixes on GuideManager.GetChannel (a Tentacle tuner's channel is born with its tag) and GetProgram (+ postfix: programmes get the channel's tag), LiveTvNewUser (a new user blocks every person's own tuner and every YouTube channel's tags, 5 s after the event); a channel whose stream is /api/youtube/live/<id>/stream.ts is born with tentacle-youtube-<id>, and programmes copy it like the places' tags
Services/DeletedUserPlaylists.cs        On UserDeletedEventArgs: removes data/playlists folders whose playlist.xml still names the deleted user and that are no library item (Jellyfin's RemovePlaylistsAsync leaves them; a scan revives them for everyone)
Services/LiveTvProbePatch.cs            Harmony prefix on LiveStreamHelper.AddMediaInfoWithProbe: a Tentacle channel's first open skips Jellyfin's fixed 3 s wait before the probe (jellyfin-notes.md "How long a live channel takes to start")
Services/PlaylistTitles.cs              the titles of a home row or the spotlight from its playlist: every film, one card per show. Reads one episode per show with Jellyfin's own access filter, the show's others only when that one is hidden from the person; remembers which show an episode belongs to until ItemUpdated/ItemRemoved
Services/VodSubtitleExtractionPatch.cs  Harmony prefix on SubtitleEncoder.ExtractSubtitlesForFile, Tentacle VOD inputs only: first asks Tentacle for its copies of the .srt tracks (GET /api/subtitles/{source}/embedded?wait=1200&want=<tracks picked in the last 30 min>, waiting up to 20 min while Tentacle reads, then /stream/{n}.srt, as the person SubtitleCallerFilter remembered for that media source) and writes them into Jellyfin's subtitle cache; when it has none of the asked tracks (no answer, a read still going after 20 min, failed, ASS tracks, no caller) Jellyfin reads the file; when it has some, the rest wait for Tentacle (Tentacle waits whenever a picked track isn't among its copies and the title is still being read or not read for a language added since; else its copies answer at once and the new language is read in the background): the same ffmpeg writes <n>.partial.<ext>, renamed into the cache only after exit 0 with no input error ("Stream ends prematurely")
Services/SubtitleCallerFilter.cs  remembers the caller's token per media source on PlaybackInfo and /Videos/.../Subtitles (Jellyfin extracts every text track in the background at PlaybackInfo, outside any request: no HttpContext there)
Services/VersionOrderFilter.cs  PlaybackInfo + UserLibrary.GetItem: the source named the caller's `audio_version` ("French": Name, or a Path ending " - French.strm") moves to the front, so their language's version of a film is the default (#957); nothing changes without one
Services/SubtitleMenuFilter.cs  PlaybackInfo + UserLibrary.GetItem: subtitle streams cut to the caller's `subtitle_languages` (WatchPrefs: their languages, the household's, else English; `menu_languages` only from an older server without `menu_chosen`; a Tentacle VOD title with none of them: only the files beside it, none of the tracks inside, also while nobody chose (Tentacle never reads other or untagged tracks); a file on disk with none of them, or with at most 4 languages while nobody chose (`menu_chosen` false): left as is, #1017), one per language and kind (plain/SDH/forced), files beside the title before tracks inside, plain titles ("English SDH"; Localized* set to words the title contains so Jellyfin's DisplayTitle adds only the format), DefaultSubtitleStreamIndex moved to the stand-in; a play POSTs /api/subtitles/playing/{item} (once per person and title per 30 min)
Services/SegmentReadAheadFilter.cs  UserLibrary.GetItem/GetItemLegacy of a Series/Season/Episode, after Jellyfin answered: POSTs /api/segments/opened/{item} in the background (caller's token, once per person and title per 30 min) so its next episode is read ahead for Skip intro
Services/WatchPrefs.cs  each person's subtitle/skip choices from /api/watch/prefs (caller's token), kept 10 min, dropped by Notify topic "watch"
Api/SubtitlesController.cs  /TentacleSubs/* for tentacle-subs.js
Services/SegmentProvider.cs  IMediaSegmentProvider "Tentacle" (registered as a singleton): episodes and Live TV recordings (RecordingFiles.IsRecording, #875), never films (#1016; a failed read logged once per outage); reads GET /api/segments/{item} (Intro / Outro / Commercial, ms → ticks)
Api/SegmentsController.cs  POST /Tentacle/Segments/Refresh (admin key): IMediaSegmentManager.RunSegmentPluginProviders(item, library options, overwrite) per item
Services/SegmentRepublisher.cs  ItemUpdated (MetadataImport) on an Episode/Movie left with no segments: RunSegmentPluginProviders again, one at a time in the background (Jellyfin deletes an item's segments when its file's mtime changes, e.g. a rewritten .strm; Tentacle's times didn't change so it never calls Refresh, #1014)
Inject/tentacle-subs.js  Jellyfin Web: the person's skip choice → localStorage "<user>-segmentTypeAction__Intro|Outro" (AskToSkip/Skip/None: Jellyfin Web keeps media segment actions per device), format words off the subtitle menu, "Subtitles wrong? Get another", the "Getting the subtitles ready (34%)…" note after a pick, Jellyfin's "Skip Outro" button relabelled "Skip credits"
Services/VodProbeOncePatch.cs           Harmony prefix on MediaSourceManager.GetPlaybackMediaSources: a Tentacle VOD item that already has a video stream, probed at the address its .strm holds now, is not re-probed at every PlaybackInfo (a re-pointed .strm is, #775) (Jellyfin probes every .strm at every play; ~3.4 s per provider film start)
Services/ShortcutRuntimePatch.cs        Harmony postfix on Movie/EpisodeMetadataService.MergeData: a .strm video with no length keeps the .nfo/TMDB one (Jellyfin keeps a metadata length only for non-video items; a lock or a probe's length wins), plus a once-per-start fill of provider films from their .nfo (#1031)
HomeScreen/                             HomeScreenManager (per-user home config from the server, awaited and shared per user)
Playlists/, Tasks/                      PlaylistManager, SmartListConfig, PlaylistRefreshTask
Services/                               LibraryDeleteHandler (Jellyfin ItemRemoved → server, 2 s debounce), MdbListCacheService,
                                        VodNoVideoCopyFilter (Tentacle VOD as HLS: re-encode the video, never copy it),
                                        VodWebNoDirectPlayFilter (Jellyfin Web, the Chromecast receiver and the Tentacle phone app play Tentacle VOD/Live through Jellyfin, never from Tentacle's address),
                                        StrmDownloadFilter (/Items/{id}/Download of a .strm sends the video through Tentacle's relay, not the .strm text),
                                        PublicUsersFilter (/Users/Public is empty outside Jellyfin's local network),
                                        SimilarItemsFilter (/Items/{id}/Similar: TMDB + library score instead of 10.11's random sample, #292),
                                        OneLiveStreamPerDeviceFilter (a device opening a channel closes its previous live stream first),
                                        LiveAacMainAudioFilter (a browser gets a live channel's AAC Main audio re-encoded, video still copied)
Inject/                                 the injected tentacle-*.js/.css and the logo (embedded resources)
Web/                                    per-user settings page
Assets/                                 rating source icons (served by AssetsController, file names sanitized)
```

The only setting is `TentacleUrl`: the plugin gets everything else (home
config, discover, activity) from the Tentacle server, calling it with the
user's id forwarded (`GetUserIdParam()`/`AppendUserId()` in
`DiscoverController`) so the server can check permissions.

## Rules learned the hard way

- **Jellyfin 10.11 and 12 from one build** (#1013): the plugin is built
  against Jellyfin.Controller 10.11.0 and must also load on Jellyfin 12
  (.NET 10). A Jellyfin method whose signature changed is called through
  `Services/JellyfinCompat.cs` (IUserManager.Users → GetUsers(),
  GetBaseItemDtos + skipVisibilityCheck, AddItemToPlaylistAsync + position);
  an interface member Jellyfin 12 added is a `public virtual` method
  (SegmentProvider.CleanupExtractedData), since the runtime maps it by name.
  Harmony must know the runtime (2.4.3+ for .NET 10), and nothing in
  RegisterServices may throw: Jellyfin then disables the whole plugin.
  Before calling a new Jellyfin API, or when a Jellyfin release comes out:
  `scripts/jellyfin-compat/run <version>` (every referenced Jellyfin member
  exists there, then a real start with a library on 127.0.0.1; needs the network).
- **Config page**: Jellyfin loads plugin pages as fragments; only what's
  inside the `data-role="page"` div runs. Keep `<script>` inside it.
- **Assembly version**: the `.csproj` must not set
  `GenerateAssemblyInfo=false` (and no hand-written `AssemblyInfo.cs`), or
  the release workflow's `/p:Version` is ignored (versions stuck at 2.0.0.0).
- **Proxying errors**: proxy endpoints (AddToRadarr, AddToSonarr, ...) must
  return `new ContentResult { StatusCode = (int)response.StatusCode, ... }`;
  `Content(...)` always answers 200 and hides the server's errors.
- **Injection order** (IndexHtmlPatch): CSS into `<head>`; JS before
  `</body>`, search after discover (it needs `window.TentacleDiscover`).
  Assets get a cache-buster query.
- **Navbar and tabs**: `tentacle-navbar.js` replaces Jellyfin's
  `skinHeader` but keeps page tabs (Live TV guide, Music); `.sectionTabs`
  shows only under `[data-tentacle-tab-ancestor]`, which the JS sets on
  those pages, never on home. With tabs shown the JS also sets
  `body.tentacle-page-tabs`, and the CSS moves Jellyfin's tab bar and the
  page below Tentacle's header (`--tentacle-tabs-top`), so they never overlap.
- **Details page** (`tentacle-details.js`): an overlay over whatever is
  open. A card click opens it with a history entry of its own (Back closes
  it, Forward brings the title back). The address `#/details?id=…` opens it
  too (`onRoute`, on boot / `hashchange` / `viewshow` / `popstate`): links
  from Tentacle, reloads, Back/Forward, the redirect after signing in and
  scripts that set the hash. It does that for Movie, Series, Season, Episode,
  Person and BoxSet; Live TV channels, music and everything else keep
  Jellyfin's page. `html.tentacle-details-route` keeps Jellyfin's page hidden
  from the script's first line, so it never flashes. Closing a page opened
  from outside goes home (Back would leave Jellyfin). Play from Tentacle
  (`tentacle-play.js`): the page stays closed while `TentaclePlay.pending()`
  is true, until the `tentacle-play-done` event.
- **Search** (`tentacle-search.js`): Jellyfin's search box stays (it drives
  the search); the results are a fixed layer on `<body>` whose `top` is set
  from the box's real bottom (`placeResults`, on show and resize), never a
  fixed offset (it put the filters on top of the box at ~1400 px). Movies and
  shows come from `TentacleDiscover/Search`; Live TV channels from Jellyfin
  itself with the person's token (`Users/{id}/Items?SearchTerm=…&IncludeItemTypes=LiveTvChannel`):
  the names, numbers and logos their guide shows, only channels they may
  watch, played by id. The server's channel hits are provider stream names
  Jellyfin doesn't know, so the client drops them. Under "All": one row of
  channels (`See all N` = the Live TV filter), then Movies & Shows.
- **Back on a details page** is the header's (`.moonfin-nav-back`, which
  calls `Details.goBack()`); the overlay's own `.moonfin-details-back` only
  shows without Tentacle's header. It used to sit under the header's logo.
- **Live TV guide** (`tentacle-livetv.js`): replaces `#/livetv` with no tab,
  tab 0 and tab 1 (Programs, Guide); Channels and Series stay native.
  A dot marks what will record: `GET LiveTv/Timers` plus Tentacle's
  `TentacleDiscover/Recordings/marks` (teams and rules; amber waiting,
  hollow preview), keyed by channel id + start minute, re-read on
  `Timer*`/`SeriesTimer*` socket messages, Tentacle's `recordings` push
  and every minute.
- **Recordings: Recorded | Scheduled** (`tentacle-recordings.js`): `#/livetv?tab=3`
  and `tab=4` (the guide's two buttons) are Tentacle pages styled like the
  guide, with the TV app's names and order (#1149): Scheduled =
  `TentacleDiscover/Recordings/upcoming` (+ rules as chips; Jellyfin's
  `LiveTv/Timers` alone when Tentacle can't answer), preview matches folded;
  Recorded = `LiveTv/Recordings`, read to its end a page at a time, in the TV app's rows (`groupRecordings`, the
  same rules as the TV's `RecordingsLayout.kt`, both checked against
  `tests/fixtures/recordings_layout_cases.json`): Recording now, Recently
  recorded, Shows (one card per title, opening its recordings in place),
  Movies, Sports, Other, Needs attention; a tick on a watched card, a bar
  on a started one. Read-only: teams and rules are set in Tentacle.
- **A recording in progress, by byte range** (#929; `Services/GrowingIndex.cs`,
  `Services/GrowingRecordings.cs`, `Api/GrowingRecordingController.cs`,
  `Services/GrowingRecordingWebFilter.cs`): Jellyfin's own way is a remux
  from 0:00 at 10x that also stops at a provider clock reset
  (jellyfin-notes.md). The plugin lists the growing .ts as an HLS EVENT
  playlist of its own bytes: a segment starts at the last PAT before a
  keyframe (random-access flag, or H.264 IDR/SPS, HEVC IRAP/VPS/SPS NALs:
  some providers never set the flag), ~6 s apart; a video clock step (not
  -1 s..+5 s) cuts one where it is, keyframe or not, and the next carries
  `#EXT-X-DISCONTINUITY` (no segment holds two clocks); the PAT/PMT are
  read again when they change (a re-dial with other ids); lost TS sync (a
  cut packet) is found again; TARGETDURATION starts at 10 and only grows. GrowingRecordings (a BackgroundService) follows
  every recording Jellyfin is writing every 4 s (.ts in the recording
  folders written in the last 3 min that GetActiveRecordingInfo knows; the
  folders are listed for new ones every 30 s), so
  the list is ready when someone presses play; a list unused for 60 min
  whose recording ended is closed, and a list is only ever opened while
  Jellyfin records the file (after that the routes answer 404). The file
  stays open while listed: the retimed copy that replaces it later never
  shifts ranges already handed out. GrowingRecordingWebFilter (PlaybackInfo, LiveStreams/Open; Jellyfin
  Web only) puts the list in the infinite source's TranscodingUrl when the
  file is H.264 + AAC LC only (what hls.js and every browser play as is);
  anything else keeps Jellyfin's remux. tentacle-recordings.js needs no
  change: its catch-up waits are over on the first list. The TV app can ask
  for the same list (not yet). Tests: test_recordings_growing_index.py
  compiles GrowingIndex.cs and runs it on ffmpeg-made recordings.
- **RecordingRetime** (`Services/RecordingRetime.cs`, `Api/RecordingRetimeController.cs`, #869):
  Tentacle's `recording_check` asks per finished recording. Only `.ts` files
  in `IRecordingsManager.GetRecordingFolders()`, never one with
  `GetActiveRecordingInfo` or written to in the last 10 min. Probed
  length (Jellyfin's ffprobe) > 1.25 x (last write - began) + 600 s =
  a clock jump, where began = the earliest of DateCreated, the server's
  `?start=` (booking, else guide) and the file name's start (Jellyfin's
  local time): DateCreated alone is reset to about the last write by a
  refresh as it stops (#900). A window that means over 60 Mbit/s is
  `no_window`, never a copy. A probed length that means over 60 Mbit/s
  for the file's own bytes is a clock that went back (#924: a 4 h game
  probes as seconds) and is copied too, and so is no duration at all
  (#1033: a clock that stepped back twice probes `duration=N/A`; a file
  ffmpeg can't read fails at the copy, a copy without a duration is never
  swapped in). Short for its window alone isn't (split parts, late starts):
  under 0.7 of the window, ffprobe times three 64 MB pieces inside the file
  (`subfile,,start,N,end,M,,:path`, a few MB read), and only when they say the
  file holds over 1.5 x the probed length is it a clock that went back less far
  (a 4 h 37 min game that shows 47 min) and copied. On a clock jump, Jellyfin's ffmpeg (`-fflags +genpts+discardcorrupt -map 0
  -c copy -f mpegts`, nice 19, one at a time) writes `.<name>.retime.tmp`
  beside it; the copy replaces it (one rename, mtime kept) only when its
  length fits the window and its bytes, it has 95 % of the bytes and the file didn't
  change; then a FullRefresh with ReplaceAllMetadata/Images false and the
  old DateCreated put back. No space (size + 2 GB) or a bad copy: the
  recording stays. `Premiere` sets PremiereDate (+ ProductionYear) only
  when empty.
- **TimerCancelForwarder**: Jellyfin's `TimerCancelled` (only API/user
  cancels, never a guide refresh) is posted to Tentacle's
  `/api/live/recordings/cancelled`; Tentacle confirms it with
  `GET /Tentacle/TimerCancelled/{id}` (15 min) and skips that showing. Favorites / All is saved in Jellyfin display
  preferences (`tentacle-livetv`, client `tentacle`, `CustomPrefs.guideView`
  = `favorites`/`all`, the TV app can share it). Date strip = today to the
  day of the furthest programme end (`POST LiveTv/Programs`, StartDate
  descending, Limit 1; Favorites: their channel ids). One `LiveTv/Channels`
  request for the list; rows are virtualized; programmes per day for the
  visible rows, 100 channels per `POST LiveTv/Programs`. Programme cells use
  `overflow: clip`, not hidden (hidden stops the sticky title); programmes
  that overlap anyway are drawn side by side (a later one starts where the
  last ended). Keeps your place: leaving the guide records the view, day,
  top row (by channel id), the time at the left edge (or "now") and the
  channel played (`keepPlace`); coming back draws the list it had at once
  there (`restorePlace`), then re-reads the channels. Channel up/down in the
  player: the guide asks `Sessions?DeviceId=` (this browser) every 3 s on
  the player page, so it comes back on the channel you ended on.
  Live updates: every Jellyfin web tab listens on `ApiClient._webSocket`
  (re-attached after a reconnect). UserDataChanged (a favourite changed
  anywhere, Tentacle included: it sets Jellyfin's favourite) flips the star
  and the Favorites rows in place; LibraryChanged (Jellyfin's, or Tentacle's
  `tentacle-livetv` push) re-reads `LiveTv/Channels` (~60 ms, 1,700
  channels) and redraws only the rows that differ, keeping the scroll.
  Jellyfin sends a browser's messages to ONE socket only (the newest tab's),
  so the tab that gets one relays it on `BroadcastChannel('tentacle-livetv')`.
  No socket: the list is re-read every 10 s; back to the tab: at once.
  A first page load can open the guide before Jellyfin web knows the user
  (`getCurrentUserId()` empty); `learnUser()` fills it in later.
- **Favorites tab** (`tentacle-favorites.js`): replaces Jellyfin's home
  tab 1 with home-style rows (home's `.mh-row`/`.mh-card` markup and CSS):
  Movies, Shows, Live TV, YouTube, Recordings, then Seasons, Episodes,
  Collections, Playlists, Artists, Albums, Songs, Videos, Books, Photos;
  empty rows are not drawn. Three reads, each drawn as it arrives: every
  favourite (`Users/{id}/Items?Filters=IsFavorite&Recursive=true`, paged,
  channels excluded), the favourite channels (`LiveTv/Channels?IsFavorite=true
  &AddCurrentProgram=true`, lineup order, re-read every minute for what's on),
  and which favourites are recordings (`LiveTv/Recordings/Folders`, then the
  favourites under each). YouTube = videos tagged `yt:<slug>` (never the bare
  `youtube` tag: TMDB puts that keyword on ordinary films) and channels tagged
  `tentacle-youtube-<id>`. All with the person's own token, so kids' limits
  and BlockedTags are Jellyfin's. Live updates: listens on
  `ApiClient._webSocket` in every tab and relays on
  `BroadcastChannel('tentacle-favorites')` (also hears the guide's
  `tentacle-livetv` relay); a UserDataChanged of this person with an
  IsFavorite re-reads after 150 ms, LibraryChanged after 1.5 s; rows are
  redrawn only when their cards changed (scroll kept). No socket: every 10 s.
  Measured (Jellyfin 10.11.8, a real install): first row 0.2-0.3 s after the tab opens, 0.9 s
  on a full reload; a star changed in Tentacle shows in 1.3 s in two tabs.
  **See all (#1123):** a row of more than 20 (`SEE_ALL_OVER`) gets a link to
  `#/home?tab=1&fav=<row key>`; `favRoute()` reads it and `showView()` hides
  the rows (kept in the DOM, scroll saved) for a grid drawn from the same
  list (`pageEntries`: search folded for case and accents, sorts per row from
  `sortsFor`, a seeded shuffle so live updates don't reshuffle). "Not watched
  yet" is one ids-only read (`Filters=IsFavorite,IsUnplayed`,
  `EnableImages=false`), read again 300 ms after a UserDataChanged with
  `Played` while it's ticked. Nothing is stored; no setting.
- **Libraries list**: a fixed element on `<body>` (the pill's
  backdrop-filter breaks `position: fixed` inside it), so it must be given a
  top/left on every width, phones included, or it opens far below the
  screen. Hover opens it only for `pointerType === 'mouse'`: a tap also sends
  mouseenter, and the click after it would close the list again.
- **Discover tab**: the JS re-checks `TentacleDiscover/Config` on every home
  visit (no permanent client cache), so turning Discover off removes it.
- **Activity**: the JS polls `TentacleDiscover/Activity` every 3 s while the
  Discover tab is open; the server nudges Radarr/Sonarr's
  `RefreshMonitoredDownloads` (throttled) so progress moves.
- **Home config reads are awaited, never blocked on**: every home endpoint
  (Sections, each row, Hero, HeroConfig, Toolbar) needs the user's home
  config. `HomeScreenManager.GetHomeConfigResultAsync` shares one in-flight
  fetch per user and token and callers `await` it. The old sync-over-async
  fetch behind a per-user `lock` starved Jellyfin's thread pool on a burst of
  home loads and stalled all of Jellyfin (#256). Never add
  `.GetAwaiter().GetResult()` or `.Result` on a request path.
- **More Like This** (`SimilarItemsFilter`, a global MVC action filter on
  `Library.GetSimilarItems`, #292): Jellyfin 10.11 picks `/Items/{id}/Similar`
  at random among items sharing any genre or tag, and Tentacle's own tags
  are on most items. For a Movie or Series (an Episode or Season: its
  series) the filter answers instead: candidates from the server's
  `GET /api/similar/{movie|tv}/{tmdb}` (TMDB collection, recommendations,
  similar; its `library` gives the Jellyfin ids Tentacle knows for them,
  checked in one `ItemIds` query as the caller; at most 10 others looked up
  with `HasAnyProviderId` Tmdb), the director's and first
  five actors' titles (`InternalItemsQuery.Person`, by name), and 300
  top-rated titles sharing a genre, all queried as the caller (libraries,
  parental rating, blocked tags). Score: collection 100, recommendation
  40-r, similar 15-r/2, director 20, actor 10, genre 10 each, keyword tag 5
  each (max 5; not the server's `tentacle_tags`, not a tag on over a sixth
  of the genre pool), studio 3; >= 20 shown, ties by year distance, rating,
  name; one per TMDB id / PresentationUniqueKey; fewer than 4 topped up.
  Ids cached per (item, user) 6 h (a removed title drops out when the row
  is built; not cleared on every library change, which made most opens
  cold); the
  server's answer 6 h here (5 min after a failure; 3 s timeout); the
  lookups run side by side (6 at a time), one computation per title and
  user at a time (Jellyfin Web asks twice per page), logged with its time;
  copies are also told apart by name + year. Nothing
  found, an unknown caller or an error: Jellyfin's own answer. Every
  details page (Tentacle's, Jellyfin's, the TV app) reads this endpoint, so
  no client changed.
- **Names on the login screen only at home** (`PublicUsersFilter`, a
  global MVC action filter like the one below): `GET /Users/Public`
  (`User.GetPublicUsers`; Jellyfin Web asks for `/users/public`) answers
  `[]` to a caller outside Jellyfin's local network
  (`INetworkManager.IsInLocalNetwork(GetNormalizedRemoteIP())`, so its
  LAN and known-proxy settings count) or one a CF-Connecting-IP /
  True-Client-IP / X-Real-IP / X-Forwarded-For / Forwarded header names
  outside it (a tunnel connects from inside the home, and Known proxies is
  usually empty), so every client shows its name form.
  Before the startup wizard is done it leaves Jellyfin alone. The login
  page's look is `tentacle-login.css/js` (scoped to
  `#loginPage.tentacle-login`; words and decoration only, signing in stays
  Jellyfin's; same per-name colours as the dashboard's `LOGIN_COLORS`).
- **A browser gets live AAC Main audio re-encoded** (`LiveAacMainAudioFilter`,
  a global MVC action filter): after `POST /Items/{id}/PlaybackInfo` or
  `/LiveStreams/Open` answered for Jellyfin Web (client claim
  `Jellyfin-Client`), each infinite media source with an AAC Main audio
  stream gets `AllowAudioStreamCopy=false` in its TranscodingUrl. Jellyfin
  labels AAC Main `mp4a.40.2` and copies it; Chrome on a Mac cannot decode
  it, and Jellyfin Web's error path (hls.js recovery twice, then
  PlaybackInfo again without video copy, then without audio copy) made the
  picture flash for ~10 s with three ffmpeg starts and ended up re-encoding
  the video. With the flag: one ffmpeg, video copied, audio encoded to LC.
  AAC LC/HE channels, the TV app (plays AAC Main itself), URLs that already
  set audio copy and users without audio transcoding permission are left
  alone.
- **Tentacle VOD as HLS re-encodes the video** (`VodNoVideoCopyFilter`,
  a global MVC action filter, `Configure<MvcOptions>` in the registrator):
  on `POST /Items/{id}/PlaybackInfo` and the HLS video requests
  (master.m3u8, main.m3u8, segments) of a .strm whose address is
  Tentacle's signed `/api/vod/` link, it sets `allowVideoStreamCopy=false`.
  With the video copied, a resumed play's segments are cut at the
  source's keyframes (~2.7 s) while the playlist says 6 s each, so
  Jellyfin Web runs past what was written and plays the next episode
  (jellyfin/jellyfin#17966). Jellyfin then writes the flag into the
  TranscodingUrl itself; direct play (the TV) is decided as before, and
  library files, Live TV, .strm files pointing straight at a provider and
  users without video transcoding permission (their remux is all they can
  play) are untouched. Turning off the user policy "Allow video playback that
  requires conversion without re-encoding" does not stop the copy.
- **Download of a provider's title sends the video** (`StrmDownloadFilter`, a
  global async action filter on `Library.GetDownload`). Jellyfin's
  `/Items/{id}/Download` serves `item.Path` as it is: for a `.strm` that is the
  text line, which the phone apps used to keep in their Downloads tab. The
  filter lets Jellyfin decide first (signed in, `Policies.Download` =
  EnableContentDownloading, the user can see the item, its CanDownload) and
  replaces only an answer that is a `PhysicalFileResult` ending `.strm`: it
  pulls the address in the `.strm` (`ShortcutPath`) and passes the body on
  with Content-Length, Range/Content-Range (a broken-off download asks for the
  rest), an ETag `"strm-<item>-<size>"` (a resume with another If-Range starts
  over), the type and a video file name (`<strm name>.<stream's extension>`,
  Content-Disposition). Tentacle's signed `/api/vod/` address is pulled with
  `X-Tentacle-Offline: 1` (server.md "Downloads to watch offline"); a
  direct-provider address is first offered to Tentacle's `POST /api/vod/link`
  (with the downloader's Jellyfin token as `?api_key=`) and pulled straight only when Tentacle doesn't know it. A body that ends
  short aborts the connection, so the client sees an interrupted download, not
  a finished one. No timeout on the pull (the relay holds a download while
  someone watches). The official Android app (2.7.3) ignores the URL the page
  hands it and fetches `getDownloadUrl` by item id, naming the file after
  `item.Path` (`… .strm`): its ExoPlayer has no forced MIME type for a
  download, so DefaultExtractorsFactory sniffs the content (not confirmed on a
  phone). The iOS app (jellyfin-expo 1.8.1) fetches the URL and file name
  `NativeShell.downloadFile` gets (tentacle-details.js `_downloadName`: the
  stream's extension).
- **Jellyfin Web, Chromecast and the Tentacle phone app play Tentacle VOD and Live TV through Jellyfin** (`VodWebNoDirectPlayFilter`,
  a global MVC action filter): after `/Items/{id}/PlaybackInfo` answered
  a client that plays with Jellyfin Web's player (client claim
  `Jellyfin-Client` = Jellyfin Web, Jellyfin Media Player, Jellyfin
  Desktop, Jellyfin iOS / iPadOS, and Jellyfin for Android, whose
  ExoPlayer also loads `Path` on direct play), each Tentacle VOD source (Http, `Path` =
  Tentacle's signed `/api/vod/` link) offered as direct play, with direct
  stream offered too, gets `SupportsDirectPlay=false`. Jellyfin Web
  direct-plays a remote Http source by loading its `Path` in the browser:
  Tentacle's LAN http address, blocked as mixed content on an https
  Jellyfin and unreachable away from home, so every film the browser
  could play as it is (MKV/MP4, H.264 + AAC) sat on a black screen.
  Without direct play it takes direct stream,
  `/Videos/{id}/stream.mkv?Static=true`, which Jellyfin passes through
  from Tentacle (Range forwarded, so seeks work); on an error it asks
  again without direct play and gets HLS. Jellyfin offers direct stream
  exactly when it chose direct play (10.11 turns its own direct stream
  off) and builds no TranscodingUrl then, which is why the Tentacle TV
  app (plays `Path` on purpose) and the other native Jellyfin apps (the Android TV
  one finds no stream with direct play off and no TranscodingUrl; they
  play direct play through `/Videos/{id}/stream` anyway) are left alone.
  **Casting (Dec 2026):** the list also has `Chromecast` (Jellyfin's cast
  receiver: `helpers.ts createStreamInfo` loads `Path` when
  `SupportsDirectPlay`, else `videos/{id}/stream.<container>?static=true`
  at the server address the sender gave it, so a TV at a friend's house
  got Tentacle's LAN address) and the Tentacle app's phone, web and
  desktop clients (`Tentacle for Android` / `iOS` / `Web` / `macOS` /
  `Windows` / `Linux`, `Tentacle on Github`: its cast, AirPlay and DLNA
  links come from the same answer, for a TV on another network; it plays
  `/Videos/{id}/stream` itself then). Not the TV apps (`Tentacle`,
  `Tentacle Android TV`, `Tentacle for Android TV`, `Tentacle for tvOS`).
  The same rule covers Tentacle Live TV channels (`Path` =
  `/api/live/stream|net/…` or `/api/youtube/live/<id>/stream.ts`) offered
  as direct play (only a tuner with TunerCount 0 does: Jellyfin's M3U
  tuner turns direct play off otherwise), in PlaybackInfo and in
  `LiveStreams/Open`'s answer. A channel opened as a shared tuner stream
  has `Path` = Jellyfin's own local address (`/LiveTv/LiveStreamFiles/…`,
  anonymous); offered as direct play (TunerCount 0 again) it gets the
  address the client reached Jellyfin at (`X-Forwarded-Proto/Host`, else
  the request, plus PathBase). Recordings are library files.
- **One Live TV stream per device** (`OneLiveStreamPerDeviceFilter`, a
  global async MVC action filter): before `PlaybackInfo` or
  `LiveStreams/Open` opens a Live TV channel for a device (the
  `Jellyfin-DeviceId` claim of the caller's token), it kills that device's
  transcodes of the live streams it opened before and closes those streams
  (through `ISessionManager.CloseLiveStreamIfNeededAsync`, so a later stop
  report doesn't close them twice); after Jellyfin answers it remembers the
  new `LiveStreamId`. A request naming a `liveStreamId` (Jellyfin Web's
  retry with other settings) reuses its stream and closes nothing. Why:
  Jellyfin opens the new stream first and closes the old one only when the
  client reports the old play stopped; on a one-connection IPTV account the
  overlap makes the provider cut the new channel, and a player that never
  reports (still retrying, another tab) kept the old one open. Devices are
  separate (two people, or one on two devices, keep a stream each); tabs of
  one browser share a device id, the newest channel wins. A tune given up
  before the picture (TV #176: Back/Home/standby while the channel opens;
  Jellyfin finishes the open regardless and nothing reports it): 45 s after
  the open (`UnusedGrace`), a remembered stream that no session of the
  device reports (`PlayState.LiveStreamId` or the channel as
  `NowPlayingItem`) and no transcode of its play session reads is given
  back the same way, once. Only the plugin gives these back: the TV app
  must not call `LiveStreams/Close` itself (it would close a stream shared
  with a recording twice).
  A share is given back only while the device still holds it (#794): a
  reported stop already released it (Jellyfin's stop closes the stream
  once), so the filter marks the play session stopped (after the stop
  request ran, before its answer; `ISessionManager.PlaybackStopped` for
  other stops, which Jellyfin queues on the thread pool and may arrive
  after the next open) and from then on only asks the session manager.
  M3U live stream ids are one per channel (a later open of the channel by
  anyone gets the same id), so the filter keeps the `ILiveStream` object
  it saw open and acts only while `GetLiveStreamInfo` still returns that
  object. Before: flipping onto a channel being recorded and away closed
  the recording's stream (it stops being written and still says
  recording, no retry).
  Every open is a share of its own (#909): the TV app's guide preview and
  its player are one Jellyfin session, and Jellyfin keeps one play session
  per session and stream (`_activeLiveStreamSessions`), so two shares of
  one channel from one TV (Back from the player into the guide with focus
  on it: the preview joins before the player's stop) were released by the
  first stop only and the stream ran for hours unwatched. A stop report
  naming its stream whose consumer count didn't move (checked under the
  device's lock) gives that play session's share back once; a channel
  switch gives back every share the device still holds; after
  `SessionEnded` (Jellyfin gave one back, which isn't known) none is given
  back by a stop again. A give-back logs `consumer count A -> B`.
- **The guide plays in its own tab** (`tentacle-livetv.js`): Jellyfin Web
  10.11 has no global `playbackManager`, and `sendPlayCommand` makes the
  server send Play to the browser's newest websocket, which may be another
  tab (a hidden player with sound). The guide triggers Jellyfin Web's own
  websocket message handler locally instead (`Events.trigger(ApiClient,
  'message', [{MessageType: 'Play', ...}])`) and sets that as
  `window.playbackManager` for the other Tentacle pages. It also stops a
  live video still playing off `#/video` (not picture-in-picture): a
  local Playstate Stop, then pause and drop its source.
- **Jellyfin's phone apps** (#877): the iOS app (jellyfin-expo) is one
  WebView with no browser back, no swipe-back, no second window and no
  handler for a link to a file; it injects `window.NativeShell` before load.
  Downloads go through `NativeShell.downloadFile`, outside links through
  `NativeShell.openUrl` (when `AppHost.supports('externallinks')`). Back:
  the navbar shows its back on Favorites/Discover/Activity (overlays on the
  home route) only when `noBrowserBack()`: a NativeShell on a touch screen
  or with the `mobile` layout, or a home-screen web app. Jellyfin Media
  Player has a NativeShell too (desktop layout, a mouse): key touch sizing on
  `(pointer: coarse)`, never on NativeShell alone.
- **Home sections**: when Tentacle's home is on, the server turns
  Jellyfin's own home sections off per user (see server.md).
- **Brand**: `Brand/*.svg` is `scripts/brand.py`'s copy of the server's
  `tentacle/static/brand/` (the plugin must build from `tentacle-plugin/`
  alone: the maintainer's deploy archives only that folder), embedded and served as
  `/Tentacle/Assets/brand-<name>.svg`. `tentacle-home.css` swaps Jellyfin's
  logo for `brand-lockup.svg` (header, admin drawer, splash, home title);
  the login page shows it over "Who's watching?"; the navbar has the small
  mark on wide screens. `/Tentacle/logo.png` (a PNG of the lockup) stays
  for anything that still asks for it.
- **Releasing**: only through a `plugin-vX.Y.Z` tag ([releasing.md](releasing.md)); users'
  Jellyfin reads the catalog from `tentacle-plugin/manifest.json` on main,
  and picks up a new version after a Jellyfin restart.

## Caches

All cleared by `POST /Tentacle/Refresh` (admin: the server calls it with
its API key after the nightly sync and settings changes). With `?userId=`
(a save of one user's home or toolbar) only that user's home config and
home-row entries go. A home-config fetch that started before a clear does
not cache its answer (a generation counter in HomeScreenManager), so an old
config can't be served for 5 s after a save.

| What | Where | Lifetime |
|---|---|---|
| Per-user home config | HomeScreenManager | 5 s |
| Which show an episode belongs to | PlaylistTitles | until Jellyfin changes or removes the episode (Refresh keeps it) |
| Discover items | DiscoverController | 30 min |
| Activity | DiscoverController | none (always fresh) |
| Feature config (masked keys) | ConfigController | 5 min |
| MDBList ratings | MdbListController / MdbListCacheService | 7 days |
| TMDB episode/season ratings | TmdbRatingsController | 24 h |
