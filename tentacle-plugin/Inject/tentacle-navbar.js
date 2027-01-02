// Tentacle Navbar — custom navigation bar replacing Jellyfin's default header
// Adapted from Moonfin navbar.js — uses window.ApiClient directly, no settings storage
// Integrates with Details overlay (global Details object) and Discover tab (TentacleDiscover)
(function () {
    'use strict';

    // ── Compatibility guard ─────────────────────────────────────────────
    // Jellyfin's "TV" layout (Display → Layout) renders a completely
    // different DOM than desktop/mobile — the Tentacle injections (navbar,
    // home, search, overlays) target the standard DOM and would break under
    // it. We used to rewrite localStorage.layout to 'desktop' and reload.
    // That destroyed a deliberate per-device choice — localStorage is permanent,
    // so the setting did not come back when the plugin was disabled — and the
    // loop guard lived in sessionStorage, so it happened again in every new tab,
    // window and session. Stand aside instead: native Jellyfin renders the page,
    // exactly as it does when the backend is unavailable.
    //
    // Standing aside has to be something the other scripts can ASK about. A flag
    // set 1.5 s in, which nothing read, left every script mounted; removing only
    // the body class then un-hid the native home underneath Tentacle's, and the two
    // drew on top of each other. TentacleStandAside() is that question: every
    // injected UI script calls it at its entry point. The device's explicit choice
    // is readable synchronously; the class covers Jellyfin's auto-detected TVs.
    (function layoutGuard() {
        try {
            window.TentacleStandAside = function () {
                try { if (localStorage.getItem('layout') === 'tv') return true; } catch (e) { }
                var html = document.documentElement;
                return !!(html && html.classList.contains('layout-tv'));
            };
            var check = function () {
                if (!window.TentacleStandAside()) return;
                window.TentacleDisabled = true;
                if (document.body) {
                    document.body.classList.remove('tentacle-home-active', 'moonfin-navbar-active');
                }
                var mounted = document.getElementById('tentacle-home');
                if (mounted) mounted.remove();
                console.info('[Tentacle] TV layout active — Tentacle UI disabled for this device.');
            };
            // Layout classes are applied during app boot — check after it settles
            setTimeout(check, 1500);
        } catch (e) { /* never break the page over a guard */ }
    })();

    // ── Staleness watchdog ──────────────────────────────────────────────
    // A tab left open across a plugin update or Jellyfin restart keeps
    // running the OLD injected JS against the new server — subtle breakage
    // (e.g. playback commands silently dying) until a manual hard refresh.
    // The ?v= stamp on our own script tag identifies the server generation
    // this page booted with; GET /Tentacle/Boot returns the current one.
    // On mismatch: reload once — loop-guarded, and never during playback.
    (function stalenessWatchdog() {
        try {
            // One watchdog per page, however many copies of this script loaded.
            if (window.__tentacleWatchdog) return;
            window.__tentacleWatchdog = true;
            // Every stamp the page carries. A page served while an older plugin's
            // patch was still loaded had several copies of the tags; judging by the
            // first one alone saw "server updated" on every check and reloaded the
            // page in a loop. The page is current if ANY copy matches the server.
            var stamps = [];
            Array.prototype.forEach.call(document.querySelectorAll('script[src*="/Tentacle/navbar.js"]'), function (s) {
                var mm = s.src ? s.src.match(/[?&]v=([^&]+)/) : null;
                if (mm) stamps.push(decodeURIComponent(mm[1]));
            });
            if (!stamps.length) return;

            var checking = false;
            var check = function () {
                if (checking || document.hidden) return;
                checking = true;
                var base = (window.ApiClient && window.ApiClient.serverAddress()) || '';
                fetch(base + '/Tentacle/Boot', { cache: 'no-store' })
                    .then(function (r) { return r.ok ? r.json() : null; })
                    .then(function (data) {
                        checking = false;
                        if (!data || !data.boot || stamps.indexOf(data.boot) !== -1) return;
                        // Never interrupt playback — the next focus/interval retries
                        if ((location.hash || '').indexOf('#/video') !== -1) return;
                        var last = 0;
                        try { last = parseInt(sessionStorage.getItem('tentacleBootReload') || '0', 10) || 0; } catch (e) { }
                        if (Date.now() - last < 60000) return; // reload-loop guard
                        try { sessionStorage.setItem('tentacleBootReload', String(Date.now())); } catch (e) { }
                        console.warn('[Tentacle] Server was updated/restarted since this page loaded — reloading to pick up fresh assets.');
                        location.reload();
                    })
                    .catch(function () { checking = false; });
            };

            window.addEventListener('focus', check);
            document.addEventListener('visibilitychange', function () {
                if (!document.hidden) check();
            });
            setInterval(check, 5 * 60 * 1000);
            // Early check catches tabs restored from bfcache/session restore
            setTimeout(check, 10000);
        } catch (e) { /* watchdog must never break the page */ }
    })();

    // Known user-facing routes — everything else is admin
    var USER_ROUTES = [
        'home', 'home.html', 'movies', 'tv', 'tvshows', 'music', 'livetv',
        'details', 'search', 'favorites', 'list', 'homevideos', 'books',
        'mypreferencesmenu', 'mypreferencesmenudisplay', 'mypreferencesmenusubtitles',
        'mypreferencesmenuhome', 'mypreferencesmenuplayback', 'mypreferencesmenuquickconnect',
        'mypreferencesmenucontrol', 'video', 'queue', 'nowplaying', 'playlists',
        // Jellyfin 10.11's own names for the pages under the user menu
        'userprofile', 'quickconnect', 'mypreferencesdisplay', 'mypreferenceshome',
        'mypreferencesplayback', 'mypreferencessubtitles', 'mypreferencescontrols'
    ];

    var Navbar = {
        container: null,
        clockInterval: null,
        initialized: false,
        libraries: [],
        currentUser: null,
        librariesExpanded: false,
        librariesTimeout: null,
        _librariesHoverOpened: false,   // opened by hover/focus: the next click keeps it open
        _onViewShow: null,
        _navObserver: null,
        _lastHash: '',
        toolbarConfig: null,

        getFallbackUserIconSvg: function () {
            return '<svg class="moonfin-user-fallback-icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 -960 960 960" fill="#FFFFFF"><path d="M372-523q-42-42-42-108t42-108q42-42 108-42t108 42q42 42 42 108t-42 108q-42 42-108 42t-108-42ZM160-160v-94q0-38 19-65t49-41q67-30 128.5-45T480-420q62 0 123 15.5T731-360q31 14 50 41t19 65v94H160Zm60-60h520v-34q0-16-9.5-30.5T707-306q-64-31-117-42.5T480-360q-57 0-111 11.5T252-306q-14 7-23 21.5t-9 30.5v34Zm324.5-346.5Q570-592 570-631t-25.5-64.5Q519-721 480-721t-64.5 25.5Q390-670 390-631t25.5 64.5Q441-541 480-541t64.5-25.5ZM480-631Zm0 411Z"/></svg>';
        },

        // ── HTML escaping helpers (library/user names are attacker-influenceable) ──
        esc: function (str) {
            if (str == null) return '';
            return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        },

        escAttr: function (str) {
            if (str == null) return '';
            return String(str).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        },

        isMobile: function () {
            return window.innerWidth <= 768;
        },

        isHomePage: function () {
            var h = (location.hash || '').replace('#', '').replace(/^\//, '').split('?')[0].split('.')[0];
            return h === '' || h === 'home';
        },

        // Discover, Activity and Favorites: overlays on the home route.
        isHomeOverlay: function () {
            var h = location.hash || '';
            if (/[?&]tentacle=(discover|activity)\b/.test(h)) return true;
            return /^#\/home(\.html)?\?/.test(h) && /[?&]tab=1\b/.test(h);
        },

        // No back of its own around the page: Jellyfin's phone and tablet apps
        // (iOS: one WebView, no browser back, no swipe-back) and a web app
        // added to the home screen (#877). Jellyfin Media Player has a
        // NativeShell too, but a mouse and a desktop layout: not this.
        noBrowserBack: function () {
            var mm = window.matchMedia;
            var coarse = !!(mm && mm('(pointer: coarse)').matches);
            var shell = window.NativeShell;
            if (shell) {
                var host = shell.AppHost;
                var layout = '';
                try { layout = host && typeof host.getDefaultLayout === 'function' ? host.getDefaultLayout() : ''; } catch (e) { }
                return coarse || layout === 'mobile';
            }
            return coarse && !!((mm && mm('(display-mode: standalone)').matches) || navigator.standalone);
        },

        // Has this tab shown a page besides Discover/Activity/Favorites? Not
        // when it was opened or reloaded straight onto one of them.
        notePage: function () {
            if ((location.hash || '').length > 2 && !this.isHomeOverlay()) this._visitedOtherPage = true;
        },

        // A Discover/Activity pop-up (its own ✕) closes before back leaves the page.
        closeTopPopup: function () {
            var closers = ['.moonfin-trailer-overlay .moonfin-trailer-close',
                '#mdUpcomingModal.md-visible .md-up-close', '#mdDetailModal.md-visible .md-modal-close'];
            for (var i = 0; i < closers.length; i++) {
                var btn = document.querySelector(closers[i]);
                if (btn) { btn.click(); return true; }
            }
            return false;
        },

        isVideoPage: function () {
            return (location.hash || '').indexOf('#/video') !== -1;
        },

        isUserPage: function () {
            if (this.isVideoPage()) return false;
            var hash = (location.hash || '').replace('#', '').replace(/^\//, '');
            if (hash === '' || hash === '/') return true; // empty = home
            var route = hash.toLowerCase().split('?')[0].split('.')[0];
            for (var i = 0; i < USER_ROUTES.length; i++) {
                if (route === USER_ROUTES[i]) return true;
            }
            return false;
        },

        navigateTo: function (path) {
            try {
                if (window.Emby && window.Emby.Page && window.Emby.Page.show) {
                    window.Emby.Page.show(path);
                } else if (window.appRouter && window.appRouter.show) {
                    window.appRouter.show(path);
                } else {
                    window.location.hash = '#' + path;
                }
            } catch (e) {
                console.warn('[Tentacle] Navigation failed:', e);
                window.location.hash = '#' + path;
            }
        },

        init: function () {
            if (this.initialized) return;
            var self = this;

            console.log('[Tentacle] Initializing navbar...');

            this.waitForApi().then(function () {
                return self.fetchToolbarConfig();
            }).then(function () {
                self.createNavbar();
                self.loadUserData();
                self.addOfflineButton();
                self.setupEventListeners();
                self.startClock();
                self.initialized = true;
                self.updateActiveState(); // Initial state check
                console.log('[Tentacle] Navbar initialized');
            }).catch(function (e) {
                console.error('[Tentacle] Navbar: Failed to initialize -', e.message);
            });
        },

        fetchToolbarConfig: function () {
            var self = this;
            var api = window.ApiClient;
            if (!api) return Promise.resolve();

            var userId = api.getCurrentUserId();
            var serverUrl = '';
            if (typeof api.serverAddress === 'function') serverUrl = api.serverAddress();
            else if (api._serverAddress) serverUrl = api._serverAddress;
            var token = '';
            if (typeof api.accessToken === 'function') token = api.accessToken();
            else if (api._accessToken) token = api._accessToken;

            var url = serverUrl + '/TentacleHome/Toolbar?userId=' + encodeURIComponent(userId);
            // The token goes in a header, not the URL: this runs on every page
            // load, and a URL lands in reverse-proxy/CDN access logs and in the
            // browser history (#149). Same header form as the other plugin calls.
            var headers = token ? { 'Authorization': 'MediaBrowser Token="' + token + '"' } : {};

            // Every answer is tagged with the user and request it belongs to. A
            // late answer for the previous user (after an in-tab user switch) or
            // for an older request must not overwrite the current toolbar.
            var seq = self._toolbarSeq = (self._toolbarSeq || 0) + 1;
            if (self._toolbarUser !== userId) {
                self._toolbarUser = userId;
                self.toolbarConfig = null; // never show the previous user's buttons
            }

            return fetch(url, { headers: headers }).then(function (resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.json();
            }).then(function (data) {
                if (seq !== self._toolbarSeq || api.getCurrentUserId() !== userId) {
                    return 'stale';
                }
                // Defaults the plugin answered because it could not read the
                // user's config: keep the user's own toolbar if we have it (#257).
                if (data && data.fallback && self.toolbarConfig) return;
                if (data && data.buttons && data.buttons.length > 0) {
                    self.toolbarConfig = data.buttons;
                    console.log('[Tentacle] Toolbar config loaded:', self.toolbarConfig.map(function (b) { return b.id + ':' + b.enabled; }));
                }
            }).catch(function (e) {
                console.warn('[Tentacle] Failed to load toolbar config, using defaults:', e.message);
            });
        },

        _isButtonEnabled: function (id) {
            // No local fallback — Tentacle backend always provides toolbar config
            if (!this.toolbarConfig || this.toolbarConfig.length === 0) return false;
            for (var i = 0; i < this.toolbarConfig.length; i++) {
                if (this.toolbarConfig[i].id === id) return this.toolbarConfig[i].enabled;
            }
            return false; // Unknown button = hide (dashboard didn't include it)
        },

        // Re-fetch toolbar config and rebuild buttons in-place (called on version change)
        refreshToolbar: function () {
            var self = this;
            this.fetchToolbarConfig().then(function (result) {
                if (result === 'stale') return; // a newer request will rebuild
                var pill = document.querySelector('.moonfin-nav-pill');
                if (!pill) return;

                // Remove all configurable buttons (keep Home which is always first)
                var btns = pill.querySelectorAll('.moonfin-nav-btn:not(.moonfin-nav-home)');
                for (var i = 0; i < btns.length; i++) btns[i].remove();

                // Rebuild from new config
                var config = self.toolbarConfig;
                var defaultOrder = ['search', 'discover', 'activity', 'favorites', 'libraries'];
                var buttonsHtml = '';

                if (config && config.length > 0) {
                    for (var j = 0; j < config.length; j++) {
                        if (config[j].enabled) buttonsHtml += self._buildButtonHtml(config[j].id);
                    }
                } else {
                    for (var k = 0; k < defaultOrder.length; k++) {
                        buttonsHtml += self._buildButtonHtml(defaultOrder[k]);
                    }
                }

                // Append new buttons after Home
                var temp = document.createElement('div');
                temp.innerHTML = buttonsHtml;
                while (temp.firstChild) pill.appendChild(temp.firstChild);

                self.updateActiveState();
                console.log('[Tentacle] Toolbar refreshed in-place');
            });
        },

        waitForApi: function () {
            return new Promise(function (resolve, reject) {
                var attempts = 0;
                var maxAttempts = 100;

                var check = function () {
                    var api = window.ApiClient;
                    if (api && api.getCurrentUserId && api.getCurrentUserId()) {
                        resolve();
                    } else if (attempts >= maxAttempts) {
                        reject(new Error('API timeout'));
                    } else {
                        attempts++;
                        setTimeout(check, 100);
                    }
                };
                check();
            });
        },

        _buttonDefs: {
            search: {
                cls: 'moonfin-nav-search',
                action: 'search',
                label: 'Search',
                icon: '<svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M15.5 14h-.79l-.28-.27C15.41 12.59 16 11.11 16 9.5 16 5.91 13.09 3 9.5 3S3 5.91 3 9.5 5.91 16 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/></svg>'
            },
            discover: {
                cls: 'moonfin-nav-discover',
                action: 'discover',
                label: 'Discover',
                icon: '<svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M12 10.9c-.61 0-1.1.49-1.1 1.1s.49 1.1 1.1 1.1c.61 0 1.1-.49 1.1-1.1s-.49-1.1-1.1-1.1zM12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm2.19 12.19L6 18l3.81-8.19L18 6l-3.81 8.19z"/></svg>'
            },
            activity: {
                cls: 'moonfin-nav-activity',
                action: 'activity',
                label: 'Activity',
                icon: '<svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M11 7h2v2h-2zm0 4h2v6h-2zm1-9C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8z"/></svg>',
                extra: '<span class="moonfin-activity-badge hidden">0</span>'
            },
            favorites: {
                cls: 'moonfin-nav-favorites',
                action: 'favorites',
                label: 'Favorites',
                icon: '<svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/></svg>'
            },
            libraries: {
                cls: 'moonfin-libraries-group',
                wrapper: true, // Wrapped in a div, not a plain button
                action: 'libraries-toggle',
                label: 'Libraries',
                icon: '<svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M4 6H2v14c0 1.1.9 2 2 2h14v-2H4V6zm16-4H8c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2zm-8 12.5v-9l6 4.5-6 4.5z"/></svg>'
            }
        },

        _buildButtonHtml: function (id) {
            var def = this._buttonDefs[id];
            if (!def) return '';
            if (def.wrapper) {
                return '<div class="' + def.cls + '">' +
                    '<button class="moonfin-nav-btn moonfin-expandable-btn moonfin-libraries-btn" data-action="' + def.action + '" title="' + def.label + '">' +
                    def.icon +
                    '<span class="moonfin-expand-label">' + def.label + '</span>' +
                    '</button></div>';
            }
            return '<button class="moonfin-nav-btn moonfin-expandable-btn ' + def.cls + '" data-action="' + def.action + '" title="' + def.label + '">' +
                def.icon +
                (def.extra || '') +
                '<span class="moonfin-expand-label">' + def.label + '</span>' +
                '</button>';
        },

        createNavbar: function () {
            var existing = document.querySelector('.moonfin-navbar');
            if (existing) existing.remove();

            // Default pill background — semi-transparent dark
            var overlayColor = 'rgba(0, 0, 0, 0.45)';

            // Build configurable buttons in toolbar order
            var buttonsHtml = '';
            var config = this.toolbarConfig;
            var defaultOrder = ['search', 'discover', 'activity', 'favorites', 'libraries'];

            if (config && config.length > 0) {
                for (var i = 0; i < config.length; i++) {
                    if (config[i].enabled) {
                        buttonsHtml += this._buildButtonHtml(config[i].id);
                    }
                }
            } else {
                // No config — show all in default order
                for (var j = 0; j < defaultOrder.length; j++) {
                    buttonsHtml += this._buildButtonHtml(defaultOrder[j]);
                }
            }

            this.container = document.createElement('nav');
            this.container.className = 'moonfin-navbar';
            this.container.innerHTML = [
                '<div class="moonfin-navbar-left">',
                '    <img class="tentacle-nav-brand" src="../Tentacle/Assets/brand-mark-small.svg" alt="" aria-hidden="true">',
                '    <button class="moonfin-user-btn" title="User Menu">',
                '        <div class="moonfin-user-avatar">',
                '            ' + this.getFallbackUserIconSvg(),
                '        </div>',
                '    </button>',
                '    <button class="moonfin-nav-back" title="Back" style="display:none">',
                '        <svg viewBox="0 0 24 24"><path fill="currentColor" d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"/></svg>',
                '    </button>',
                '</div>',
                '',
                '<div class="moonfin-navbar-center">',
                '    <div class="moonfin-nav-pill" style="background: ' + overlayColor + '">',
                '',
                '        <button class="moonfin-nav-btn moonfin-expandable-btn moonfin-nav-home" data-action="home" title="Home">',
                '            <svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M10 20v-6h4v6h5v-8h3L12 3 2 12h3v8z"/></svg>',
                '            <span class="moonfin-expand-label">Home</span>',
                '        </button>',
                '',
                buttonsHtml,
                '',
                '    </div>',
                '</div>',
                '',
                '<div class="moonfin-navbar-right">',
                '    <div class="moonfin-clock">',
                '        <span class="moonfin-clock-time">--:--</span>',
                '    </div>',
                '</div>'
            ].join('\n');

            document.body.insertBefore(this.container, document.body.firstChild);
            document.body.classList.add('moonfin-navbar-active');

            // Create libraries dropdown as a direct child of body to avoid
            // backdrop-filter on .moonfin-nav-pill breaking position:fixed
            this.librariesDropdown = document.createElement('div');
            this.librariesDropdown.className = 'moonfin-libraries-list';
            document.body.appendChild(this.librariesDropdown);
        },

        // Offline, next to Favorites: Tentacle's Offline page (titles saved on
        // this device to watch with no internet). In a browser, for people who
        // may download; Jellyfin's phone apps have their own Downloads.
        addOfflineButton: function () {
            var self = this;
            if (window.NativeShell && typeof window.NativeShell.downloadFile === 'function') return;
            var api = window.ApiClient;
            if (!api) return;
            var serverUrl = typeof api.serverAddress === 'function' ? api.serverAddress() : (api._serverAddress || '');
            var token = typeof api.accessToken === 'function' ? api.accessToken() : (api._accessToken || '');
            fetch(serverUrl + '/Tentacle/Offline', { headers: token ? { 'Authorization': 'MediaBrowser Token="' + token + '"' } : {} })
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (info) {
                    if (!info || !info.url || !info.can_download || !self.container) return;
                    if (self.container.querySelector('.moonfin-nav-offline')) return;
                    var pill = self.container.querySelector('.moonfin-nav-pill');
                    if (!pill) return;
                    var a = document.createElement('a');
                    a.className = 'moonfin-nav-btn moonfin-expandable-btn moonfin-nav-offline';
                    a.href = info.url;
                    a.target = '_blank';
                    a.rel = 'noopener';
                    a.title = 'Offline: what you saved to watch with no internet';
                    a.innerHTML = '<svg class="moonfin-nav-icon" viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-1 5h2v6.17l2.59-2.58L17 12l-5 5-5-5 1.41-1.41L11 13.17V7z"/></svg>' +
                        '<span class="moonfin-expand-label">Offline</span>';
                    var fav = pill.querySelector('.moonfin-nav-favorites');
                    if (fav && fav.nextSibling) pill.insertBefore(a, fav.nextSibling);
                    else if (fav) pill.appendChild(a);
                    else {
                        var libs = pill.querySelector('.moonfin-libraries-group');
                        if (libs) pill.insertBefore(a, libs); else pill.appendChild(a);
                    }
                })
                .catch(function () {});
        },

        loadUserData: function () {
            var self = this;
            var api = window.ApiClient;
            if (!api) return;

            api.getCurrentUser().then(function (user) {
                self.currentUser = user;
                self.updateUserAvatar();
            }).catch(function (e) {
                console.warn('[Tentacle] Failed to load user data:', e);
            });

            this.loadLibraries();
        },

        loadLibraries: function () {
            var self = this;
            var api = window.ApiClient;
            if (!api) return;

            var userId = api.getCurrentUserId();
            if (!userId) {
                console.warn('[Tentacle] No userId for loading libraries');
                return;
            }

            // Try the ApiClient method first, fall back to direct REST call
            var tryApiClient = function () {
                if (typeof api.getUserViews === 'function') {
                    return api.getUserViews(userId).then(function (result) {
                        return (result && result.Items) || [];
                    });
                }
                return Promise.reject(new Error('getUserViews not available'));
            };

            var tryDirectFetch = function () {
                var serverUrl = '';
                if (typeof api.serverAddress === 'function') serverUrl = api.serverAddress();
                else if (api._serverAddress) serverUrl = api._serverAddress;
                var token = '';
                if (typeof api.accessToken === 'function') token = api.accessToken();
                else if (api._accessToken) token = api._accessToken;

                var headers = {};
                if (token) headers['Authorization'] = 'MediaBrowser Token="' + token + '"';

                return fetch(serverUrl + '/Users/' + userId + '/Views', {
                    method: 'GET',
                    headers: headers
                }).then(function (resp) {
                    if (!resp.ok) throw new Error('HTTP ' + resp.status);
                    return resp.json();
                }).then(function (data) {
                    return (data && data.Items) || [];
                });
            };

            tryApiClient().catch(function (e) {
                console.warn('[Tentacle] getUserViews failed, trying direct fetch:', e.message);
                return tryDirectFetch();
            }).then(function (items) {
                self.libraries = items || [];
                console.log('[Tentacle] Loaded ' + self.libraries.length + ' libraries:', self.libraries.map(function (l) { return l.Name; }));
                self.updateLibraries();

                // Hide libraries button if no libraries found
                var group = self.container ? self.container.querySelector('.moonfin-libraries-group') : null;
                if (group) {
                    group.classList.toggle('hidden', self.libraries.length === 0);
                }
            }).catch(function (e) {
                console.error('[Tentacle] Failed to load libraries (all methods):', e);
            });
        },

        updateUserAvatar: function () {
            var avatarContainer = this.container ? this.container.querySelector('.moonfin-user-avatar') : null;
            if (!avatarContainer || !this.currentUser) return;

            var api = window.ApiClient;
            if (this.currentUser.PrimaryImageTag && api) {
                var url = api.getUserImageUrl(this.currentUser.Id, {
                    type: 'Primary',
                    tag: this.currentUser.PrimaryImageTag,
                    height: 88
                });
                if (url) {
                    avatarContainer.innerHTML = '<img src="' + this.escAttr(url) + '" alt="' + this.escAttr(this.currentUser.Name || '') + '" class="moonfin-user-img">';
                    return;
                }
            }
            avatarContainer.innerHTML = this.getFallbackUserIconSvg();
        },

        updateLibraries: function () {
            if (!this.librariesDropdown) return;

            this.librariesDropdown.innerHTML = this.libraries.map(function (lib) {
                var collectionType = lib.CollectionType || '';
                return '<button class="moonfin-nav-btn moonfin-library-btn" data-action="library" data-library-id="' + Navbar.escAttr(lib.Id) + '" data-collection-type="' + Navbar.escAttr(collectionType) + '" title="' + Navbar.escAttr(lib.Name) + '">' +
                    '<span class="moonfin-library-name">' + Navbar.esc(lib.Name) + '</span>' +
                    '</button>';
            }).join('');
        },

        getLibraryUrl: function (libraryId, collectionType) {
            var type = (collectionType || '').toLowerCase();
            var sid = window.ApiClient && window.ApiClient.serverId ? '&serverId=' + window.ApiClient.serverId() : '';
            switch (type) {
                case 'movies':
                    return '/movies?topParentId=' + libraryId + '&collectionType=' + collectionType;
                case 'tvshows':
                    return '/tv?topParentId=' + libraryId + '&collectionType=' + collectionType;
                case 'music':
                    return '/music?topParentId=' + libraryId + '&collectionType=' + collectionType;
                case 'livetv':
                    return '/livetv?collectionType=' + collectionType;
                case 'homevideos':
                    return '/homevideos?topParentId=' + libraryId;
                case 'books':
                    return '/list?parentId=' + libraryId + sid;
                default:
                    return '/list?parentId=' + libraryId + sid;
            }
        },

        positionLibrariesDropdown: function () {
            // Phones too: without a top/left the fixed list falls back to its
            // place at the end of <body>, far below the screen, and a tap
            // seems to do nothing.
            var btn = this.container ? this.container.querySelector('.moonfin-libraries-btn') : null;
            if (!btn || !this.librariesDropdown) return;

            var rect = btn.getBoundingClientRect();
            var width = this.librariesDropdown.offsetWidth;
            var left = Math.min(rect.left, window.innerWidth - width - 8);
            this.librariesDropdown.style.top = (rect.bottom + 8) + 'px';
            this.librariesDropdown.style.left = Math.max(8, left) + 'px';
        },

        toggleLibraries: function () {
            // A mouse already opened it on hover: the click keeps it open
            // instead of closing it under the pointer.
            if (this.librariesExpanded && this._librariesHoverOpened) {
                this._librariesHoverOpened = false;
                this.positionLibrariesDropdown();
                return;
            }
            this._librariesHoverOpened = false;
            this.librariesExpanded = !this.librariesExpanded;
            this.applyLibrariesExpanded();

            if (this.librariesExpanded) {
                this.positionLibrariesDropdown();
            }
        },

        applyLibrariesExpanded: function () {
            var group = this.container ? this.container.querySelector('.moonfin-libraries-group') : null;
            if (group) group.classList.toggle('expanded', this.librariesExpanded);
            if (this.librariesDropdown) this.librariesDropdown.classList.toggle('expanded', this.librariesExpanded);
        },

        collapseLibraries: function () {
            if (this.isMobile()) return;

            var self = this;
            if (this.librariesTimeout) {
                clearTimeout(this.librariesTimeout);
            }
            this.librariesTimeout = setTimeout(function () {
                self._librariesHoverOpened = false;
                self.librariesExpanded = false;
                self.applyLibrariesExpanded();
            }, 150);
        },

        cancelCollapseLibraries: function () {
            if (this.librariesTimeout) {
                clearTimeout(this.librariesTimeout);
                this.librariesTimeout = null;
            }
        },

        setupEventListeners: function () {
            var self = this;

            // Nav button clicks
            this.container.addEventListener('click', function (e) {
                var btn = e.target.closest('.moonfin-nav-btn');
                if (!btn) return;

                var action = btn.dataset.action;
                if (action === 'libraries-toggle') {
                    self.toggleLibraries();
                    return;
                }
                self.handleNavigation(action, btn);
            });

            // User button → preferences
            var userBtn = this.container.querySelector('.moonfin-user-btn');
            if (userBtn) {
                userBtn.addEventListener('click', function () {
                    if (typeof Details !== 'undefined' && Details.isVisible) Details.hide(true);
                    self.navigateTo('/mypreferencesmenu');
                });
            }

            // Back button — works for details overlay or general navigation
            var navBack = this.container.querySelector('.moonfin-nav-back');
            if (navBack) {
                navBack.addEventListener('click', function () {
                    if (self.closeTopPopup()) return;
                    if (typeof Details !== 'undefined' && Details.isVisible) {
                        Details.goBack();
                    } else if (self.isHomeOverlay() && !self._visitedOtherPage) {
                        // Opened straight onto Discover/Activity/Favorites: nothing to go back to
                        self.handleNavigation('home');
                    } else {
                        history.back();
                    }
                });
            }

            // Libraries dropdown hover/focus behavior. Hover means a real mouse:
            // a tap also sends mouseenter (a tablet or a phone held sideways is
            // wider than isMobile), and the click right after it would close
            // the list it had just opened.
            var librariesGroup = this.container.querySelector('.moonfin-libraries-group');
            if (librariesGroup) {
                librariesGroup.addEventListener('pointerenter', function (e) {
                    if (e.pointerType === 'mouse' && !self.isMobile()) {
                        self.cancelCollapseLibraries();
                        if (!self.librariesExpanded) self._librariesHoverOpened = true;
                        self.librariesExpanded = true;
                        self.applyLibrariesExpanded();
                        self.positionLibrariesDropdown();
                    }
                });
                librariesGroup.addEventListener('pointerleave', function (e) {
                    if (e.pointerType === 'mouse' && !self.isMobile()) self.collapseLibraries();
                });
                librariesGroup.addEventListener('focusin', function () {
                    if (!self.isMobile()) {
                        self.cancelCollapseLibraries();
                        if (!self.librariesExpanded) self._librariesHoverOpened = true;
                        self.librariesExpanded = true;
                        self.applyLibrariesExpanded();
                        self.positionLibrariesDropdown();
                    }
                });
                librariesGroup.addEventListener('focusout', function (e) {
                    if (self.isMobile()) return;
                    if (e.relatedTarget && librariesGroup.contains(e.relatedTarget)) return;
                    self.collapseLibraries();
                });
            }

            // Dropdown is a separate element on document.body — needs its own hover listeners
            if (this.librariesDropdown) {
                this.librariesDropdown.addEventListener('pointerenter', function (e) {
                    if (e.pointerType === 'mouse' && !self.isMobile()) self.cancelCollapseLibraries();
                });
                this.librariesDropdown.addEventListener('pointerleave', function (e) {
                    if (e.pointerType === 'mouse' && !self.isMobile()) self.collapseLibraries();
                });
                // Handle clicks on library buttons inside the dropdown
                this.librariesDropdown.addEventListener('click', function (e) {
                    var btn = e.target.closest('.moonfin-nav-btn');
                    if (!btn) return;
                    self.handleNavigation(btn.dataset.action, btn);
                });
            }

            // A tap or click anywhere else closes an open libraries list
            // (touch has no mouseleave to do it)
            document.addEventListener('pointerdown', function (e) {
                if (!self.librariesExpanded) return;
                if (librariesGroup && librariesGroup.contains(e.target)) return;
                if (self.librariesDropdown && self.librariesDropdown.contains(e.target)) return;
                self._librariesHoverOpened = false;
                self.librariesExpanded = false;
                self.applyLibrariesExpanded();
            }, true);
            window.addEventListener('resize', function () {
                if (self.librariesExpanded) self.positionLibrariesDropdown();
            });

            // Track active view — multiple detection methods for Jellyfin SPA
            this._onViewShow = function () {
                self.updateActiveState();
            };
            window.addEventListener('viewshow', this._onViewShow);
            window.addEventListener('hashchange', this._onViewShow);
            window.addEventListener('popstate', this._onViewShow);

            // Observe DOM changes as fallback — Jellyfin SPA doesn't always fire events
            this._lastHash = location.hash;
            this._navObserver = new MutationObserver(function () {
                var currentHash = location.hash;
                if (currentHash !== self._lastHash) {
                    self._lastHash = currentHash;
                    self.updateActiveState();
                }
            });
            this._navObserver.observe(document.body, { childList: true, subtree: false });

            // Listen for activity badge updates from discover module
            window.addEventListener('tentacle-activity-count', function (e) {
                self.updateActivityBadge(e.detail);
            });

        },

        handleNavigation: function (action, btn) {
            // Close overlays when navigating away
            if (action !== 'discover' && action !== 'activity') {
                if (window.TentacleDiscover && window.TentacleDiscover.isActive && window.TentacleDiscover.isActive()) {
                    window.TentacleDiscover.hide();
                }
                if (window.TentacleActivity && window.TentacleActivity.isActive && window.TentacleActivity.isActive()) {
                    window.TentacleActivity.hide();
                }
                // Clear overlay button active state immediately
                var self = this;
                ['moonfin-nav-discover', 'moonfin-nav-activity'].forEach(function (cls) {
                    var b = self.container && self.container.querySelector('.' + cls);
                    if (b) b.classList.remove('active');
                });
            }
            // Close details overlay for navigation actions
            if (typeof Details !== 'undefined' && Details.isVisible) {
                Details.hide(true);
            }

            switch (action) {
                case 'home':
                    // From a home route with params ('?tentacle=...' overlays or
                    // '?tab=1' favorites) the SPA router may no-op (already
                    // "home") and leave the stale param in the URL — force a
                    // clean hash so the route matches reality.
                    if (/^#\/home(\.html)?\?/.test(location.hash || '')) {
                        window.location.hash = '#/home.html';
                    } else {
                        this.navigateTo('/home');
                    }
                    break;
                case 'search':
                    // Hide overlays that may have covered search without changing hash
                    if (window.TentacleDiscover && window.TentacleDiscover.isActive && window.TentacleDiscover.isActive()) window.TentacleDiscover.hide();
                    if (window.TentacleActivity && window.TentacleActivity.isActive && window.TentacleActivity.isActive()) window.TentacleActivity.hide();
                    this.navigateTo('/search');
                    // If hash was already /search, navigateTo is a no-op and no events fire.
                    // Force search to re-initialize if it was hidden by an overlay.
                    if (window.TentacleSearch && !window.TentacleSearch.isActive()) {
                        window.TentacleSearch.activate();
                    }
                    break;
                case 'discover':
                    this.activateDiscover();
                    break;
                case 'activity':
                    this.activateActivity();
                    break;
                case 'favorites':
                    // navigateTo('/home?tab=1') routes via Emby.Page.show, which no-ops
                    // when already on /home (the usual case, since the navbar replaces the
                    // home header), so the Favorites tab never activates. Force a real hash
                    // change so the router re-selects the Favorites tab (index 1 on home).
                    window.location.hash = '#/home.html?tab=1';
                    break;
                case 'library':
                    var libraryId = btn.dataset.libraryId;
                    var collectionType = btn.dataset.collectionType;
                    if (libraryId && window.TentacleRecordings && window.TentacleRecordings.isLibrary(libraryId)) {
                        window.location.hash = '#/livetv?tab=3';    // Jellyfin's Recordings library: the Recordings page
                    } else if (libraryId) {
                        this.navigateTo(this.getLibraryUrl(libraryId, collectionType));
                    }
                    this.librariesExpanded = false;
                    this.applyLibrariesExpanded();
                    break;
            }
        },

        activateDiscover: function () {
            // Route-driven: Discover has a real URL. The discover module opens
            // the overlay on the hashchange, so back/forward and refresh all
            // work, and the overlay covers the home view before it can flash.
            if ((location.hash || '').indexOf('tentacle=discover') !== -1) {
                // Already on the route — hashchange won't fire, re-assert directly
                if (window.TentacleDiscover && window.TentacleDiscover.show) window.TentacleDiscover.show();
            } else {
                window.location.hash = '#/home.html?tentacle=discover';
            }
            this.setOverlayActive('discover');
        },

        activateActivity: function () {
            if ((location.hash || '').indexOf('tentacle=activity') !== -1) {
                if (window.TentacleActivity && window.TentacleActivity.show) window.TentacleActivity.show();
            } else {
                window.location.hash = '#/home.html?tentacle=activity';
            }
            this.setOverlayActive('activity');
        },

        setOverlayActive: function (which) {
            if (!this.container) return;
            this.container.querySelectorAll('.moonfin-nav-btn').forEach(function (btn) {
                btn.classList.remove('active');
            });
            var selectors = {
                discover: '.moonfin-nav-discover',
                activity: '.moonfin-nav-activity',
                favorites: '.moonfin-nav-favorites',
            };
            var btn = this.container.querySelector(selectors[which] || '.moonfin-nav-activity');
            if (btn) btn.classList.add('active');
        },

        updateVisibility: function () {
            if (!this.container) return;
            // Hide completely during video playback (matches Moonfin behavior)
            if (this.isVideoPage()) {
                this.container.classList.add('hidden');
                if (this.librariesDropdown) this.librariesDropdown.style.display = 'none';
                document.body.classList.remove('moonfin-navbar-active');
                document.body.classList.remove('moonfin-mediabar-active');
                document.body.classList.add('tentacle-video-active');
                // Also hide overlays during playback
                if (window.TentacleDiscover && window.TentacleDiscover.isActive && window.TentacleDiscover.isActive()) {
                    window.TentacleDiscover.hide();
                }
                if (window.TentacleActivity && window.TentacleActivity.isActive && window.TentacleActivity.isActive()) {
                    window.TentacleActivity.hide();
                }
                return;
            }
            this.container.classList.remove('hidden');
            document.body.classList.remove('tentacle-video-active');
            if (this.librariesDropdown) this.librariesDropdown.style.display = '';
            var isUser = this.isUserPage();
            this.container.style.display = isUser ? '' : 'none';
            document.body.classList.toggle('moonfin-navbar-active', isUser);

            // Ensure page-specific tabs (Live TV Guide/Channels/Recordings) are visible
            // The CSS hides .skinHeader > *, but tabs may be nested deeper — force ancestors visible via JS
            this.ensurePageTabsVisible();
        },

        ensurePageTabsVisible: function () {
            var self = this;
            this._showPageTabs();
            // Tabs may render after the viewshow event — retry at increasing intervals
            if (this._tabRetryTimer) clearTimeout(this._tabRetryTimer);
            if (this._tabRetryTimer2) clearTimeout(this._tabRetryTimer2);
            this._tabRetryTimer = setTimeout(function () { self._showPageTabs(); }, 300);
            this._tabRetryTimer2 = setTimeout(function () { self._showPageTabs(); }, 1000);

            // Also watch for tabs being added dynamically to the header
            this._watchForTabs();
        },

        _watchForTabs: function () {
            var self = this;
            // Disconnect any previous observer and cancel its pending auto-disconnect
            // timer. Without clearing the old timer, a rapid re-entry would let the
            // stale timeout disconnect the freshly-created observer early.
            if (this._tabObserver) {
                this._tabObserver.disconnect();
                this._tabObserver = null;
            }
            if (this._tabObserverTimer) {
                clearTimeout(this._tabObserverTimer);
                this._tabObserverTimer = null;
            }
            var skinHeader = document.querySelector('.skinHeader');
            if (!skinHeader) return;

            var observer = new MutationObserver(function () {
                self._showPageTabs();
            });
            this._tabObserver = observer;
            observer.observe(skinHeader, { childList: true, subtree: true });

            // Auto-disconnect after 5s to avoid permanent overhead. Only disconnect
            // if this is still the active observer (guards against rapid re-entry).
            this._tabObserverTimer = setTimeout(function () {
                self._tabObserverTimer = null;
                if (self._tabObserver === observer) {
                    observer.disconnect();
                    self._tabObserver = null;
                }
            }, 5000);
        },

        _showPageTabs: function () {
            var skinHeader = document.querySelector('.skinHeader');
            if (!skinHeader) return;

            // Reset any previously forced ancestors
            var prev = skinHeader.querySelectorAll('[data-tentacle-tab-ancestor]');
            for (var i = 0; i < prev.length; i++) {
                prev[i].style.display = '';
                prev[i].removeAttribute('data-tentacle-tab-ancestor');
            }
            // Set again below once the tabs are found: the CSS moves Jellyfin's
            // tab bar (and the page under it) below Tentacle's header
            document.body.classList.remove('tentacle-page-tabs');

            // Only show page tabs on pages that actually need them (Live TV, library views)
            // Do NOT show on home page — those "Home/Favorites/Discover" tabs are replaced by Tentacle navbar
            var hash = (location.hash || '').replace('#', '').replace(/^\//, '').split('?')[0].toLowerCase();
            var pagesWithTabs = ['livetv', 'livetv.html', 'music', 'music.html'];
            var needsTabs = false;
            for (var p = 0; p < pagesWithTabs.length; p++) {
                if (hash === pagesWithTabs[p] || hash.indexOf(pagesWithTabs[p]) === 0) {
                    needsTabs = true;
                    break;
                }
            }
            if (!needsTabs) return;

            // Try multiple selectors for page-specific tabs
            var tabs = skinHeader.querySelector('.sectionTabs, .emby-tabs-slider, [data-role="tabscontainer"], .headerTabs');
            if (!tabs) return;

            // Walk up from tabs to skinHeader, forcing all intermediate ancestors visible
            var el = tabs;
            while (el && el !== skinHeader) {
                el.style.display = '';
                el.setAttribute('data-tentacle-tab-ancestor', '');
                el = el.parentElement;
            }
            document.body.classList.add('tentacle-page-tabs');
        },

        updateActiveState: function () {
            if (!this.container) return;

            this.updateVisibility();
            this.updateBackButton();

            // Route-driven overlays: highlight from the URL, so back/forward
            // navigation into an overlay route highlights the right button
            // even without a click.
            var rawHash = location.hash || '';
            if (rawHash.indexOf('tentacle=discover') !== -1) { this.setOverlayActive('discover'); return; }
            if (rawHash.indexOf('tentacle=activity') !== -1) { this.setOverlayActive('activity'); return; }
            // Favorites is home tab=1 — highlight its own button, not Home
            if (/^#\/home(\.html)?\?/.test(rawHash) && /[?&]tab=1\b/.test(rawHash)) {
                this.setOverlayActive('favorites');
                return;
            }

            // Don't override active state if an overlay is open
            var discoverOpen = window.TentacleDiscover && window.TentacleDiscover.isActive && window.TentacleDiscover.isActive();
            var activityOpen = window.TentacleActivity && window.TentacleActivity.isActive && window.TentacleActivity.isActive();
            if (discoverOpen || activityOpen) return;

            var hash = (location.hash || '').replace('#', '');

            this.container.querySelectorAll('.moonfin-nav-btn').forEach(function (btn) {
                btn.classList.remove('active');
            });

            var isHome = this.isHomePage();

            if (isHome) {
                var homeBtn = this.container.querySelector('.moonfin-nav-home');
                if (homeBtn) homeBtn.classList.add('active');
            } else if (hash.indexOf('/search') !== -1) {
                var searchBtn = this.container.querySelector('.moonfin-nav-search');
                if (searchBtn) searchBtn.classList.add('active');
            }

            // Library active state
            var urlParams = new URLSearchParams(window.location.search);
            var parentId = urlParams.get('parentId') || urlParams.get('topParentId');
            if (parentId) {
                var libraryBtn = this.container.querySelector('[data-library-id="' + parentId + '"]');
                if (libraryBtn) libraryBtn.classList.add('active');
            }
        },

        updateActivityBadge: function (count) {
            var badge = this.container ? this.container.querySelector('.moonfin-activity-badge') : null;
            if (!badge) return;
            if (count > 0) {
                badge.textContent = count;
                badge.classList.remove('hidden');
            } else {
                badge.classList.add('hidden');
            }
        },

        startClock: function () {
            var self = this;
            var updateClock = function () {
                var clockElement = self.container ? self.container.querySelector('.moonfin-clock-time') : null;
                if (!clockElement) return;

                var now = new Date();
                var hours = now.getHours();
                var minutes = now.getMinutes();
                var suffix = hours >= 12 ? ' PM' : ' AM';
                hours = hours % 12 || 12;

                clockElement.textContent = hours + ':' + minutes.toString().padStart(2, '0') + suffix;
            };

            updateClock();
            this.clockInterval = setInterval(updateClock, 1000);
        },

        // Back shows on every page but Home, and over Details. Discover,
        // Activity and Favorites are on the home route too: a browser has its
        // own back there, a Jellyfin phone app doesn't (#877).
        updateBackButton: function () {
            var btn = this.container ? this.container.querySelector('.moonfin-nav-back') : null;
            if (!btn) return;
            var detailsOpen = typeof Details !== 'undefined' && Details.isVisible;
            var show = detailsOpen || !this.isHomePage() || (this.isHomeOverlay() && this.noBrowserBack());
            btn.style.display = show ? '' : 'none';
        },

        // Called by details overlay to force back button visible
        showBackButton: function (show) {
            var btn = this.container ? this.container.querySelector('.moonfin-nav-back') : null;
            if (btn) btn.style.display = show ? '' : 'none';
        }
    };

    // Expose globally for other modules (Details overlay, Discover)
    window.TentacleNavbar = Navbar;

    // From the first page on, before the navbar is up
    Navbar.notePage();
    window.addEventListener('hashchange', function () { Navbar.notePage(); });

    // Boot
    function boot() {
        if (window.TentacleStandAside && window.TentacleStandAside()) return; // TV layout — native header stays
        if (window.ApiClient && window.ApiClient.getCurrentUserId && window.ApiClient.getCurrentUserId()) {
            Navbar.init();
        } else {
            setTimeout(boot, 500);
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})();
