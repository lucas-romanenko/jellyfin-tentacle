var Details = {
    container: null,
    currentItem: null,
    isVisible: false,
    _itemHistory: [],
    _navigatingBack: false,
    _trailerOverlay: null,
    _trailerEscHandler: null,
    _trailerPreviousFocus: null,
    _trailerPlayer: null,
    _settingsChangedHandler: null,
    // Opened by the address itself (#/details?id=…) rather than a card click:
    // see onRoute(). _routeId is the title that address holds (being fetched or
    // shown); _sawOtherRoute says this tab was on another Jellyfin page first.
    _route: false,
    _routeId: null,
    _routeSeq: 0,
    _routeRetry: null,
    _playWait: null,
    _routeHold: null,
    _sawOtherRoute: false,
    _nativeIds: {},
    ROUTE_TYPES: ['Movie', 'Series', 'Episode', 'Season', 'Person', 'BoxSet'],
    FAVORITE_INDICATOR_SVG: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="m480-120-58-52q-101-91-167-157T150-447.5Q111-500 95.5-544T80-634q0-94 63-157t157-63q52 0 99 22t81 62q34-40 81-62t99-22q94 0 157 63t63 157q0 46-15.5 90T810-447.5Q771-395 705-329T538-172l-58 52Z"/></svg>',
    WATCHED_INDICATOR_SVG: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 7L9 19l-5.5-5.5 1.41-1.41L9 16.17 19.59 5.59 21 7z"/></svg>',

    buildFavoriteIndicator: function() {
        return '<div class="moonfin-favorite-indicator">' + this.FAVORITE_INDICATOR_SVG + '</div>';
    },

    buildWatchedIndicator: function() {
        return '<div class="moonfin-watched-indicator">' + this.WATCHED_INDICATOR_SVG + '</div>';
    },

    // ── HTML escaping helpers (item data is attacker-influenceable: IPTV + TMDB) ──
    esc: function(str) {
        if (str == null) return '';
        return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    },

    escAttr: function(str) {
        if (str == null) return '';
        return String(str).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    },

    // Validate a trailer/iframe URL against an https + known-host allowlist.
    // Returns the URL string if allowed, otherwise null.
    safeTrailerUrl: function(url) {
        if (!url) return null;
        var parsed;
        try { parsed = new URL(url, window.location.href); } catch (e) { return null; }
        if (parsed.protocol !== 'https:') return null;
        var host = parsed.hostname.toLowerCase();
        var allowed = [
            'www.youtube.com', 'youtube.com', 'youtube-nocookie.com', 'www.youtube-nocookie.com',
            'youtu.be', 'player.vimeo.com', 'vimeo.com', 'www.dailymotion.com', 'dailymotion.com'
        ];
        for (var i = 0; i < allowed.length; i++) {
            if (host === allowed[i] || host.endsWith('.' + allowed[i])) return parsed.href;
        }
        return null;
    },

    init: function() {
        this.createContainer();
        this.setupItemInterception();
    },

    createContainer: function() {
        var existing = document.querySelector('.moonfin-details-overlay');
        if (existing) existing.remove();

        this.container = document.createElement('div');
        this.container.className = 'moonfin-details-overlay';
        this.container.innerHTML = '<div class="moonfin-details-backdrop"></div><div class="moonfin-details-panel"></div>';
        document.body.appendChild(this.container);
        this.applyBackdropSettings();
    },

    applyBackdropSettings: function() {
        var backdrop = this.container ? this.container.querySelector('.moonfin-details-backdrop') : null;
        if (!backdrop) return;

        var opacity = 90;
        var blur = 0;

        var dim = (100 - opacity) / 100;
        backdrop.style.setProperty('--moonfin-details-backdrop-dim', dim.toFixed(2));
        backdrop.style.filter = blur > 0 ? 'blur(' + blur + 'px)' : 'none';
    },

    setupItemInterception: function() {
        var self = this;

        
        var ignoreSelectors = '.videoOsdBottom, .videoOsdTop, .osdHeader, .videoOsd, .subtitleAppearanceDialog, .subtitleSync, .trackSelections, .playerStats, .dialog, .dialogContainer, .focuscontainer-down, .actionSheetContent, .actionSheet, .actionSheetScroller, .videoPlayerContainer, .upNextContainer, .mediaSelectionMenu, .slideshowButtonContainer, .btnVideoOsd, .osdMediaInfo, .osdControls, .skipSegmentContainer, .itemContextMenu, .popupContainer, .toast, .guide, .recordingFields, .formDialogContent, .formDialog, .promptDialog, .confirmDialog, .withPopup, .multiSelectMenu, .moonfin-more-menu, .moonfin-settings-panel';

        document.addEventListener('click', function(e) {
            if (e.target.closest(ignoreSelectors)) {
                return;
            }

            if (document.querySelector('.selectionCommandsPanel')) {
                return;
            }

            var card = e.target.closest('.card, .listItem');
            if (!card) return;

            if (e.target.closest('.cardOverlayButton, .listItemButton, .btnPlayItem, .btnMoreCommands, .btnUserItemRating, .btnItemAction, .paper-icon-button-light, .itemAction[data-action]:not([data-action="link"])')) {
                return;
            }

            if (!card.closest('.homeSection, .section, .itemsContainer, .cardContainer, .listTopPager, .vertical-list, .vertical-wrap, .prefContainer, .libraryPage, .pageTabContent, .sectionTitleContainer, .moonfin-details-panel, .moonfin-mediabar')) {
                return;
            }

            var itemId = self.getItemIdFromCard(card);
            if (!itemId) return;

            var cardType = card.getAttribute('data-type') || 
                          (card.querySelector('[data-type]') ? card.querySelector('[data-type]').getAttribute('data-type') : null) ||
                          self.inferCardType(card);
            
            if (['Movie', 'Series', 'Episode', 'Season'].indexOf(cardType) !== -1) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                self.showDetails(itemId, cardType);
                return false;
            }
            // Only intercept known types — unknown/null type cards (genre, person, playlist,
            // channel, etc.) are left for Jellyfin's native handlers to avoid flash-then-hide.
        }, true);

        document.addEventListener('click', function(e) {
            if (e.target.closest(ignoreSelectors)) {
                return;
            }

            if (document.querySelector('.selectionCommandsPanel')) {
                return;
            }

            var link = e.target.closest('a[href*="id="], a[href*="/details"]');
            if (!link) return;
            
            var card = link.closest('.card, .listItem');
            if (!card) return;
            
            var itemId = self.getItemIdFromCard(card) || self.getItemIdFromLink(link);
            if (!itemId) return;
            
            var cardType = card.getAttribute('data-type') || self.inferCardType(card);
            
            if (!cardType || ['Movie', 'Series', 'Episode', 'Season'].indexOf(cardType) !== -1) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                self.showDetails(itemId, cardType);
                return false;
            }
        }, true);

        document.addEventListener('keydown', function(e) {
            if (e.key === 'Enter' || e.keyCode === 13) {
                if (e.target.closest(ignoreSelectors)) {
                    return;
                }

                var focused = document.activeElement;
                var card = (focused ? focused.closest('.card, .listItem') : null) || 
                          (focused && focused.classList.contains('card') ? focused : null);
                
                if (card) {
                    var itemId = self.getItemIdFromCard(card);
                    var cardType = card.getAttribute('data-type') || self.inferCardType(card);
                    
                    if (itemId && (!cardType || ['Movie', 'Series', 'Episode', 'Season'].indexOf(cardType) !== -1)) {
                        e.preventDefault();
                        e.stopPropagation();
                        e.stopImmediatePropagation();
                        self.showDetails(itemId, cardType);
                        return false;
                    }
                }
            }
        }, true);

        // Close on back button — keyCodes 461 (LG) and 10009 (Samsung) are TV remote back buttons
        document.addEventListener('keydown', function(e) {
            if (self.isVisible && (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009)) {
                e.preventDefault();
                e.stopPropagation();
                if (self.closeTrailerOverlay()) {
                    return;
                }
                self.hide();
            }
        }, true);
    },

    getItemIdFromCard: function(card) {
        var idFromAttr = card.getAttribute('data-id') || card.getAttribute('data-itemid');
        if (idFromAttr) return idFromAttr;
        
        var dataIdEl = card.querySelector('[data-id]');
        if (dataIdEl) return dataIdEl.getAttribute('data-id');
        
        var link = card.querySelector('a');
        if (link && link.href) {
            var match = link.href.match(/id=([a-f0-9]+)/i) || link.href.match(/\/([a-f0-9]{32})/i);
            if (match) return match[1];
        }
        return null;
    },

    getItemIdFromLink: function(link) {
        if (!link || !link.href) return null;
        var match = link.href.match(/id=([a-f0-9]+)/i) || 
                   link.href.match(/\/details\?id=([a-f0-9]+)/i) ||
                   link.href.match(/\/([a-f0-9]{32})/i);
        return match ? match[1] : null;
    },

    inferCardType: function(card) {
        var classList = card.className.toLowerCase();
        if (classList.indexOf('movie') !== -1) return 'Movie';
        if (classList.indexOf('series') !== -1) return 'Series';
        if (classList.indexOf('episode') !== -1) return 'Episode';
        if (classList.indexOf('season') !== -1) return 'Season';
        
        var section = card.closest('.homeSection, .section');
        if (section) {
            var sectionTitle = section.querySelector('.sectionTitle');
            var title = sectionTitle ? sectionTitle.textContent.toLowerCase() : '';
            if (title.indexOf('movie') !== -1) return 'Movie';
            if (title.indexOf('series') !== -1 || title.indexOf('show') !== -1) return 'Series';
            if (title.indexOf('episode') !== -1) return 'Episode';
        }
        
        return null;
    },

    goBack: function() {
        if (this._itemHistory.length > 0) {
            var prev = this._itemHistory.pop();
            this._navigatingBack = true;
            this.showDetails(prev.id, prev.type);
            this._navigatingBack = false;
        } else {
            this.hide();
        }
    },

    _updateBackButtons: function() {
        var navbarBack = document.querySelector('.moonfin-nav-back');
        var sidebarBack = document.querySelector('.moonfin-details-sidebar-back');
        var show = this.isVisible;
        console.log('[Tentacle] Details _updateBackButtons: show=' + show + ', navbarBack=' + !!navbarBack);
        if (navbarBack) navbarBack.style.display = show ? '' : 'none';
        if (sidebarBack) sidebarBack.style.display = show ? '' : 'none';

        // Also tell navbar directly: closed, the page under it decides (#877)
        if (window.TentacleNavbar && window.TentacleNavbar.updateBackButton) {
            window.TentacleNavbar.updateBackButton();
        } else if (window.TentacleNavbar && window.TentacleNavbar.showBackButton) {
            window.TentacleNavbar.showBackButton(show);
        }
    },

    // The item id in a details address (#/details?id=…&serverId=…), or null.
    routeItemId: function(hash) {
        var m = /^#!?\/details\?(.*)$/.exec(hash || '');
        if (!m) return null;
        var id = /(?:^|&)id=([^&]+)/.exec(m[1]);
        if (!id) return null;
        try { return decodeURIComponent(id[1]).replace(/-/g, ''); } catch (e) { return null; }
    },

    // Jellyfin Web shows its own details page for #/details?id=…; only card
    // clicks were turned into this one. Anything else that opens the address
    // (Tentacle's Play / Open in Jellyfin links, a bookmark, a reload,
    // Back/Forward, the redirect after signing in, scripts that set the hash)
    // got the stock page. So the address opens it too, for the types drawn here,
    // over Jellyfin's page, which html.tentacle-details-route keeps hidden
    // meanwhile (tentacle-details.css). Other types keep Jellyfin's page.
    onRoute: function() {
        var self = this;
        var root = document.documentElement;
        var hash = window.location.hash || '';
        var id = this.routeItemId(hash);
        if (!id) {
            if (!/^#!?\/(login|selectserver|addserver|forgotpassword|wizard|startup)/i.test(hash)) this._sawOtherRoute = true;
            root.classList.remove('tentacle-details-route');
            if (this._route && this.isVisible) this.hide(true);
            this._route = false;
            this._routeId = null;
            this._routeHold = null;
            return;
        }
        if (this._routeHold === id) return;   // closed for the player: see _showAgainLater
        this._routeHold = null;
        if (this._routeId === id && (this._routeSeq < 0 || this.isVisible)) return;   // already there (hashchange + viewshow)
        if (this._nativeIds[id]) { root.classList.remove('tentacle-details-route'); return; }
        var api = window.ApiClient;
        var signedIn = false;
        try { signedIn = !!(api && api.getCurrentUserId() && api.accessToken()); } catch (e) { }
        if (!signedIn) return;   // the sign-in brings Jellyfin back here: viewshow again
        root.classList.add('tentacle-details-route');
        if (this._playPending(hash)) {
            // A Play link (tentacle-play.js): the player opens instead, so this
            // page waits until it has or hasn't (then shows the page).
            this._routeId = null;
            this._waitForPlay();
            return;
        }
        this._routeId = id;
        var seq = this._routeSeq = -(Math.abs(this._routeSeq) + 1);   // < 0: being fetched
        var stop = function() {
            if (self._routeSeq !== seq) return false;
            self._routeSeq = -seq;
            return self.routeItemId(window.location.hash) === id;
        };
        this.fetchItem(api, id).then(function(item) {
            if (!stop()) return;
            if (self.ROUTE_TYPES.indexOf(item.Type) === -1) {
                self._nativeIds[id] = true;
                root.classList.remove('tentacle-details-route');
                return;
            }
            self.showDetails(id, item.Type, { route: true });
        }, function() {
            if (!stop()) return;
            self._nativeIds[id] = true;   // Jellyfin's page says what's wrong
            root.classList.remove('tentacle-details-route');
        });
    },

    _playPending: function(hash) {
        if (/[?&]tentaclePlay=1(&|$)/.test(hash)) return true;
        var tp = window.TentaclePlay;
        try { return !!(tp && tp.pending && tp.pending()); } catch (e) { return false; }
    },

    _waitForPlay: function() {
        var self = this;
        if (this._playWait) return;
        var done = function(e) {
            window.removeEventListener('tentacle-play-done', done);
            clearTimeout(self._playWait);
            self._playWait = null;
            if (e && e.detail && e.detail.started) self._showAgainLater();
            else self.onRoute();
        };
        window.addEventListener('tentacle-play-done', done);
        this._playWait = setTimeout(function() { done(null); }, 20000);
    },

    // Still on the details address with this page closed (Play, a menu action):
    // Jellyfin's page stays hidden, and this one comes back unless something
    // plays (playback that failed to start leaves the person here).
    _showAgainLater: function() {
        var self = this;
        this._routeId = null;
        this._routeHold = this.routeItemId(window.location.hash);
        if (this._routeRetry) clearTimeout(this._routeRetry);
        this._routeRetry = setTimeout(function() {
            self._routeRetry = null;
            self._routeHold = null;
            var pm = window.playbackManager;
            try { if (pm && pm.isPlaying && pm.isPlaying()) return; } catch(e) {}
            if (!self.isVisible) self.onRoute();
        }, 15000);
    },

    // opts.route: opened by the address (onRoute), which is in history already.
    // opts.restore: Forward back onto a title a card had opened.
    showDetails: function(itemId, itemType, opts) {
        var self = this;
        opts = opts || {};
        this.closeTrailerOverlay();
        if (this._routeRetry) { clearTimeout(this._routeRetry); this._routeRetry = null; }

        var api = window.ApiClient;
        if (!api) return;

        // Re-create container if removed by SPA navigation (defensive check)
        if (!this.container || !this.container.parentElement) {
            this.createContainer();
        }

        var wasAlreadyVisible = this.isVisible;
        if (opts.route) this._route = true;
        else if (!wasAlreadyVisible) this._route = false;

        if (wasAlreadyVisible && !opts.route && this.currentItem && this.currentItem.Id && this.currentItem.Id !== itemId && !this._navigatingBack) {
            this._itemHistory.push({ id: this.currentItem.Id, type: this.currentItem.Type });
        }

        // Clear old content BEFORE making visible to prevent flash of previous item
        var panel = this.container.querySelector('.moonfin-details-panel');
        panel.innerHTML = '<div class="moonfin-details-loading"><div class="moonfin-spinner"></div><span>Loading...</span></div>';
        panel.scrollTop = 0;
        var backdrop = this.container.querySelector('.moonfin-details-backdrop');
        if (backdrop) backdrop.style.backgroundImage = '';

        this.container.classList.add('visible');
        this.isVisible = true;
        document.body.classList.add('moonfin-details-visible');
        this._updateBackButtons();

        if (!wasAlreadyVisible && !this._route && !opts.restore) {
            history.pushState({ moonfinDetails: true, id: itemId, type: itemType || null }, '');
        }

        // Only the newest title opened may draw. On a slow server the one clicked
        // before it, or one already closed, can answer last: it was drawn over
        // the title on screen, and Play then played it.
        var load = this._load = (this._load || 0) + 1;
        var stale = function() { return load !== self._load; };

        this.fetchItem(api, itemId).then(function(item) {
            if (stale()) return;
            self.currentItem = item;

            if (self.ROUTE_TYPES.indexOf(item.Type) === -1) {
                self._nativeIds[itemId] = true;
                self.hide(true);
                window.location.hash = '#/details?id=' + itemId;
                return;
            }

            if (item.Type === 'Person') {
                var personItemsPromise = self.fetchPersonItems(api, itemId).catch(function() { return []; });
                return personItemsPromise.then(function(personItems) {
                    if (stale()) return;
                    self.renderPersonDetails(item, personItems);

                    setTimeout(function() {
                        var firstBtn = panel.querySelector('.moonfin-btn, .moonfin-btn-wrapper, .moonfin-focusable');
                        if (firstBtn) firstBtn.focus();
                    }, 100);
                });
            }

            // More Like This takes seconds on a large library: it joins the page
            // when it is there, the rest doesn't wait. A season doesn't show it.
            var similar = [], drawn = false;
            if (item.Type !== 'Season') {
                self.fetchSimilar(api, itemId).catch(function() { return []; }).then(function(list) {
                    if (stale()) return;
                    similar = list;
                    if (drawn) self.addSimilar(panel, similar);
                });
            }
            var castPromise = Promise.resolve(item.People || []);
            var seasonsPromise = item.Type === 'Series' ? self.fetchSeasons(api, itemId).catch(function() { return []; }) : Promise.resolve([]);
            var episodesPromise = (item.Type === 'Episode' && item.SeasonId) ? self.fetchEpisodes(api, item.SeriesId, item.SeasonId).catch(function() { return []; }) : ((item.Type === 'Season' && item.SeriesId) ? self.fetchEpisodes(api, item.SeriesId, item.Id).catch(function() { return []; }) : Promise.resolve([]));

            return Promise.all([castPromise, seasonsPromise, episodesPromise]).then(function(results) {
                if (stale()) return;
                var cast = results[0];
                var seasons = results[1];
                var episodes = results[2];
                
                if (item.Type === 'Season') {
                    self.renderSeasonDetails(item, episodes);
                } else {
                    self.renderDetails(item, similar, cast, seasons, episodes, [], { title: '', items: [] });
                    drawn = true;
                    Promise.all([
                        self.fetchSpecialFeatures(api, item).catch(function() { return []; }),
                        self.fetchCollectionItems(api, item).catch(function() { return { title: '', items: [] }; })
                    ]).then(function(auxResults) {
                        if (stale() || !self.currentItem || self.currentItem.Id !== item.Id) return;

                        var features = auxResults[0] || [];
                        var collections = auxResults[1] || { title: '', items: [] };
                        var hasFeatures = features.length > 0;
                        var hasCollectionItems = collections && collections.items && collections.items.length > 0;

                        if (!hasFeatures && !hasCollectionItems) return;
                        self.renderDetails(item, similar, cast, seasons, episodes, features, collections);
                    });
                }

                // MDBList ratings
                if (typeof MdbList !== 'undefined' && MdbList.isEnabled()) {
                    MdbList.fetchRatings(item).then(function(ratings) {
                        if (ratings && ratings.length > 0 && self.currentItem && self.currentItem.Id === item.Id) {
                            self.renderMdbListRatings(ratings);
                        }
                    });
                }

                // TMDB episode ratings
                if (typeof Tmdb !== 'undefined' && Tmdb.isEnabled() && item.Type === 'Episode') {
                    Tmdb.fetchRatingForEpisode(item).then(function(rating) {
                        if (rating && self.currentItem && self.currentItem.Id === item.Id) {
                            self.renderTmdbEpisodeRating(rating);
                        }
                    });
                    if (item.SeriesId && episodes.length > 0) {
                        self.fetchTmdbRatingsForEpisodeList(item, episodes);
                    }
                }

                setTimeout(function() {
                    var firstBtn = panel.querySelector('.moonfin-btn');
                    if (firstBtn) firstBtn.focus();
                }, 100);
            });
        }).catch(function(err) {
            if (stale()) return;
            console.error('[Moonfin] Details: Error loading item', err);
            panel.innerHTML = '<div class="moonfin-details-error"><span>Failed to load details</span><button class="moonfin-btn moonfin-focusable" onclick="Details.hide()">Close</button></div>';
        });
    },

    fetchItem: function(api, itemId) {
        var userId = api.getCurrentUserId();
        return api.getItem(userId, itemId);
    },

    fetchSimilar: function(api, itemId) {
        var userId = api.getCurrentUserId();
        return api.getSimilarItems(itemId, {
            userId: userId,
            limit: 12,
            fields: 'PrimaryImageAspectRatio,UserData'
        }).then(function(result) {
            return result.Items || [];
        });
    },

    fetchSeasons: function(api, seriesId) {
        var userId = api.getCurrentUserId();
        return api.getSeasons(seriesId, {
            userId: userId,
            fields: 'PrimaryImageAspectRatio,UserData'
        }).then(function(result) {
            return result.Items || [];
        });
    },

    fetchEpisodes: function(api, seriesId, seasonId) {
        var userId = api.getCurrentUserId();
        var serverUrl = api.serverAddress();
        var headers = this.getAuthHeaders();

        return fetch(serverUrl + '/Shows/' + seriesId + '/Episodes?UserId=' + userId + '&SeasonId=' + seasonId + '&Fields=Overview,PrimaryImageAspectRatio', {
            headers: headers
        }).then(function(resp) {
            return resp.json();
        }).then(function(result) {
            return result.Items || [];
        });
    },

    fetchPersonItems: function(api, personId) {
        var userId = api.getCurrentUserId();
        var serverUrl = api.serverAddress();
        var headers = this.getAuthHeaders();

        return fetch(serverUrl + '/Users/' + userId + '/Items?PersonIds=' + personId + '&Recursive=true&IncludeItemTypes=Movie,Series&SortBy=PremiereDate,SortName&SortOrder=Descending&Fields=PrimaryImageAspectRatio,Overview&Limit=50', {
            headers: headers
        }).then(function(resp) {
            return resp.json();
        }).then(function(result) {
            return result.Items || [];
        });
    },

    fetchSpecialFeatures: function(api, item) {
        if (!item || !item.Id) return Promise.resolve([]);
        if (!item.SpecialFeatureCount) return Promise.resolve([]);

        var userId = api.getCurrentUserId();
        var serverUrl = api.serverAddress();
        var headers = this.getAuthHeaders();

        return fetch(serverUrl + '/Users/' + userId + '/Items/' + item.Id + '/SpecialFeatures?Fields=PrimaryImageAspectRatio,UserData', {
            headers: headers
        }).then(function(resp) {
            if (!resp.ok) throw new Error('Failed to fetch special features');
            return resp.json();
        }).then(function(result) {
            if (Array.isArray(result)) return result;
            return result.Items || [];
        });
    },

    fetchCollectionItems: function(api, item) {
        if (!item || !item.Id) return Promise.resolve({ title: '', items: [] });

        var type = item.Type;
        var supportsCollections = ['Movie', 'Series', 'BoxSet'];
        if (supportsCollections.indexOf(type) === -1) {
            return Promise.resolve({ title: '', items: [] });
        }

        var userId = api.getCurrentUserId();
        var serverUrl = api.serverAddress();
        var headers = this.getAuthHeaders();
        var self = this;

        if (type === 'BoxSet') {
            return fetch(serverUrl + '/Users/' + userId + '/Items?ParentId=' + item.Id + '&SortBy=SortName&SortOrder=Ascending&Fields=PrimaryImageAspectRatio,UserData', {
                headers: headers
            }).then(function(resp) {
                if (!resp.ok) throw new Error('Failed to fetch boxset items');
                return resp.json();
            }).then(function(result) {
                var items = result.Items || [];
                return {
                    title: item.Name || 'Collection',
                    items: items
                };
            });
        }

        return self._findBoxSetForItem(serverUrl, userId, headers, item).then(function(boxSet) {
            if (!boxSet || !boxSet.Id) {
                return { title: '', items: [] };
            }

            return fetch(serverUrl + '/Users/' + userId + '/Items?ParentId=' + boxSet.Id + '&SortBy=PremiereDate,SortName&SortOrder=Ascending&Fields=PrimaryImageAspectRatio,UserData', {
                headers: headers
            }).then(function(itemsResp) {
                if (!itemsResp.ok) throw new Error('Failed to fetch parent collection items');
                return itemsResp.json();
            }).then(function(result) {
                return {
                    title: boxSet.Name || 'Collection',
                    items: result.Items || []
                };
            });
        }).catch(function() {
            return { title: '', items: [] };
        });
    },

    _findBoxSetForItem: function(serverUrl, userId, headers, item) {
        return fetch(serverUrl + '/Users/' + userId + '/Items?Ids=' + item.Id + '&IncludeItemTypes=Movie,Series,BoxSet&Recursive=true&CollapseBoxSetItems=true&Fields=BasicSyncInfo', {
            headers: headers
        }).then(function(resp) {
            if (!resp.ok) return null;
            return resp.json();
        }).then(function(result) {
            var items = (result && result.Items) || [];
            for (var i = 0; i < items.length; i++) {
                if (items[i] && items[i].Type === 'BoxSet' && items[i].Id) {
                    return items[i];
                }
            }

            return fetch(serverUrl + '/Users/' + userId + '/Items?IncludeItemTypes=BoxSet&Recursive=true&SortBy=SortName&Fields=BasicSyncInfo', {
                headers: headers
            }).then(function(resp) {
                if (!resp.ok) return null;
                return resp.json();
            }).then(function(boxSetsResult) {
                var boxSets = (boxSetsResult && boxSetsResult.Items) || [];
                if (boxSets.length === 0) return null;

                var checkBoxSet = function(index) {
                    if (index >= boxSets.length) return Promise.resolve(null);
                    var bs = boxSets[index];
                    if (!bs || !bs.Id) return checkBoxSet(index + 1);

                    return fetch(serverUrl + '/Users/' + userId + '/Items?ParentId=' + bs.Id + '&Fields=BasicSyncInfo', {
                        headers: headers
                    }).then(function(resp) {
                        if (!resp.ok) return checkBoxSet(index + 1);
                        return resp.json();
                    }).then(function(childrenResult) {
                        var children = (childrenResult && childrenResult.Items) || [];
                        for (var j = 0; j < children.length; j++) {
                            if (children[j] && children[j].Id === item.Id) {
                                return bs;
                            }
                        }
                        return checkBoxSet(index + 1);
                    });
                };

                return checkBoxSet(0);
            });
        }).catch(function() {
            return null;
        });
    },

    SECTION_ARROWS: '<div class="moonfin-section-arrows">' +
        '<button class="moonfin-section-arrow moonfin-arrow-left" aria-label="Scroll left">' +
            '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M15.41 7.41L14 6l-6 6 6 6 1.41-1.41L10.83 12z"/></svg>' +
        '</button>' +
        '<button class="moonfin-section-arrow moonfin-arrow-right" aria-label="Scroll right">' +
            '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M10 6L8.59 7.41 13.17 12l-4.58 4.59L10 18l6-6z"/></svg>' +
        '</button>' +
    '</div>',

    similarSection: function(similar) {
        if (!similar.length) return '';
        var self = this;
        var serverUrl = window.ApiClient.serverAddress();
        var cards = similar.slice(0, 12).map(function(sim) {
            var simPosterTag = sim.ImageTags ? sim.ImageTags.Primary : null;
            var simPosterUrl = simPosterTag ? serverUrl + '/Items/' + sim.Id + '/Images/Primary?maxHeight=400&quality=80' : '';
            var simWatched = sim.UserData && sim.UserData.Played;
            var simFavorite = sim.UserData && sim.UserData.IsFavorite;
            return '<div class="moonfin-similar-card moonfin-focusable" data-item-id="' + self.escAttr(sim.Id) + '" data-type="' + self.escAttr(sim.Type) + '" tabindex="0">' +
                '<div class="moonfin-similar-poster">' +
                    (simPosterUrl ? '<img src="' + simPosterUrl + '" alt="" loading="lazy">' : '') +
                    (simFavorite ? self.buildFavoriteIndicator() : '') +
                    (simWatched ? self.buildWatchedIndicator() : '') +
                '</div>' +
                '<span class="moonfin-similar-title">' + self.esc(sim.Name) + '</span>' +
            '</div>';
        }).join('');
        return '<div class="moonfin-section moonfin-more-like-this">' +
            '<div class="moonfin-section-header">' +
                '<h3 class="moonfin-section-title">More Like This</h3>' +
                this.SECTION_ARROWS +
            '</div>' +
            '<div class="moonfin-section-scroll">' + cards + '</div>' +
        '</div>';
    },

    // The page is already on screen: add the row below it, and leave what is
    // there (focus, scroll position, ratings, an open menu) alone.
    addSimilar: function(panel, similar) {
        var sections = panel.querySelector('.moonfin-sections');
        if (!sections || !similar.length || sections.querySelector('.moonfin-more-like-this')) return;
        sections.insertAdjacentHTML('beforeend', this.similarSection(similar));
        var row = sections.querySelector('.moonfin-more-like-this');
        this.setupSimilarCards(row);
        this.setupScrollArrows(row);
    },

    renderDetails: function(item, similar, cast, seasons, episodes, features, collections) {
        var self = this;
        var panel = this.container.querySelector('.moonfin-details-panel');
        var api = window.ApiClient;
        var serverUrl = api.serverAddress();

        var backdropId = (item.BackdropImageTags && item.BackdropImageTags.length > 0) ? item.Id : 
                        (item.ParentBackdropItemId || item.Id);
        var backdropUrl = serverUrl + '/Items/' + backdropId + '/Images/Backdrop?maxWidth=1920&quality=90';
        
        var posterId = item.Id;
        var posterTag = item.ImageTags ? item.ImageTags.Primary : null;
        var thumbTag = item.ImageTags ? item.ImageTags.Thumb : null;
        // Landscape artwork belongs in a landscape frame. Episodes always are.
        // Anything else is judged by the artwork itself rather than by what
        // kind of item it is, so 16:9 content — a YouTube video, a home video —
        // is framed correctly without the detail view having to know where it
        // came from. A 16:9 image in a 2:3 frame is letterboxed into a strip
        // with dead space above and below it.
        var aspect = item.PrimaryImageAspectRatio || 0;
        var isLandscape = (item.Type === 'Episode') || aspect > 1.2 || (!posterTag && !!thumbTag);
        var posterUrl;
        if (isLandscape && thumbTag) {
            posterUrl = serverUrl + '/Items/' + posterId + '/Images/Thumb?maxWidth=500&quality=90';
        } else if (isLandscape && posterTag) {
            // No Thumb — the Primary is already landscape, so size it by width.
            posterUrl = serverUrl + '/Items/' + posterId + '/Images/Primary?maxWidth=500&quality=90';
        } else {
            posterUrl = posterTag ? serverUrl + '/Items/' + posterId + '/Images/Primary?maxHeight=500&quality=90' : '';
        }
        
        var logoTag = item.ImageTags ? item.ImageTags.Logo : null;
        var logoUrl = logoTag ? serverUrl + '/Items/' + item.Id + '/Images/Logo?maxWidth=400&quality=90' : null;

        var runtime = item.RunTimeTicks ? this.formatRuntime(item.RunTimeTicks) : '';
        
        var year = item.ProductionYear || (item.PremiereDate ? new Date(item.PremiereDate).getFullYear() : '');
        
        var rating = item.OfficialRating || '';
        
        var communityRating = item.CommunityRating ? item.CommunityRating.toFixed(1) : '';
        
        var criticRating = item.CriticRating;
        
        var genres = (item.Genres || []).join(', ');
        
        var directors = (item.People || []).filter(function(p) { return p.Type === 'Director'; })
            .map(function(p) { return p.Name; }).join(', ');
        
        var writers = (item.People || []).filter(function(p) { return p.Type === 'Writer'; })
            .map(function(p) { return p.Name; }).join(', ');
        
        var studios = (item.Studios || []).map(function(s) { return s.Name; }).join(', ');
        
        var tagline = (item.Taglines && item.Taglines.length > 0) ? item.Taglines[0] : '';
        
        var badges = this.getMediaBadges(item);
        
        var isFavorite = item.UserData ? item.UserData.IsFavorite : false;
        var isPlayed = item.UserData ? item.UserData.Played : false;
        var resumePosition = item.UserData ? (item.UserData.PlaybackPositionTicks || 0) : 0;
        var hasResume = resumePosition > 0;
        var isEpisode = item.Type === 'Episode';
        var isSeries = item.Type === 'Series';
        var seasonCount = item.ChildCount || seasons.length || 0;

        var infoItems = [];
        if (year) infoItems.push('<span class="moonfin-info-item">' + year + '</span>');
        if (rating) infoItems.push('<span class="moonfin-info-pill">' + this.esc(rating) + '</span>');
        if (runtime && item.Type !== 'Series') infoItems.push('<span class="moonfin-info-item">' + this.esc(runtime) + '</span>');
        if (communityRating) infoItems.push('<span class="moonfin-info-item moonfin-star-rating"><svg viewBox="0 -960 960 960" fill="currentColor" width="16" height="16"><path d="m354-287 126-76 126 77-33-144 111-96-146-13-58-136-58 135-146 13 111 97-33 143ZM233-120l65-281L80-590l288-25 112-265 112 265 288 25-218 189 65 281-247-149-247 149Z"/></svg> ' + communityRating + '</span>');
        if (isSeries && seasonCount > 0) {
            infoItems.push('<span class="moonfin-info-item">' + seasonCount + ' Season' + (seasonCount !== 1 ? 's' : '') + '</span>');
        }
        badges.forEach(function(badge) { infoItems.push(badge); });
        var infoRowHtml = infoItems.length > 0 ? '<div class="moonfin-info-row">' + infoItems.join('') + '</div>' : '';

        var episodeHeader = '';
        if (isEpisode) {
            var epInfo = '';
            if (item.ParentIndexNumber !== undefined && item.IndexNumber !== undefined) {
                epInfo = 'S' + item.ParentIndexNumber + ' E' + item.IndexNumber;
            }
            episodeHeader = '<div class="moonfin-episode-header">' +
                (item.SeriesName ? '<span class="moonfin-series-name">' + this.esc(item.SeriesName) + '</span>' : '') +
                (epInfo ? '<span class="moonfin-episode-number">' + this.esc(epInfo) + '</span>' : '') +
            '</div>';
        }

        var actionBtns = [];
        
        if (hasResume) {
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="play" tabindex="0">' +
                    '<div class="moonfin-btn-circle moonfin-btn-primary">' +
                        '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">Resume</span>' +
                '</div>'
            );
        }
        
        actionBtns.push(
            '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="' + (hasResume ? 'restart' : 'play') + '" tabindex="0">' +
                '<div class="moonfin-btn-circle">' +
                    (hasResume ?
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-80q-75 0-140.5-28.5t-114-77q-48.5-48.5-77-114T120-440h80q0 117 81.5 198.5T480-160q117 0 198.5-81.5T760-440q0-117-81.5-198.5T480-720h-6l62 62-56 58-160-160 160-160 56 58-62 62h6q75 0 140.5 28.5t114 77q48.5 48.5 77 114T840-440q0 75-28.5 140.5t-77 114q-48.5 48.5-114 77T480-80Z"/></svg>' :
                        '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>') +
                '</div>' +
                '<span class="moonfin-btn-label">' + (hasResume ? 'Restart' : 'Play') + '</span>' +
            '</div>'
        );
        
        var hasTrailer = (item.RemoteTrailers && item.RemoteTrailers.length > 0) || (item.LocalTrailerCount > 0);
        if (hasTrailer) {
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="trailer" tabindex="0">' +
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M160-120v-720h80v80h80v-80h320v80h80v-80h80v720h-80v-80h-80v80H320v-80h-80v80h-80Zm80-160h80v-80h-80v80Zm0-160h80v-80h-80v80Zm0-160h80v-80h-80v80Zm400 320h80v-80h-80v80Zm0-160h80v-80h-80v80Zm0-160h80v-80h-80v80ZM400-200h160v-560H400v560Zm0-560h160-160Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">Trailer</span>' +
                '</div>'
            );
        }

        if (isSeries) {
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="shuffle" tabindex="0">' +
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M560-160v-80h104L537-367l57-57 126 126v-102h80v240H560Zm-344 0-56-56 504-504H560v-80h240v240h-80v-104L216-160Zm151-377L160-744l56-56 207 207-56 56Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">Shuffle</span>' +
                '</div>'
            );
        }
        
        actionBtns.push(
            '<div class="moonfin-btn-wrapper moonfin-focusable ' + (isPlayed ? 'active' : '') + '" data-action="played" tabindex="0">' +
                '<div class="moonfin-btn-circle">' +
                    '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 7L9 19l-5.5-5.5 1.41-1.41L9 16.17 19.59 5.59 21 7z"/></svg>' +
                '</div>' +
                '<span class="moonfin-btn-label">' + (isPlayed ? 'Watched' : 'Unwatched') + '</span>' +
            '</div>'
        );
        
        actionBtns.push(
            '<div class="moonfin-btn-wrapper moonfin-focusable ' + (isFavorite ? 'active' : '') + '" data-action="favorite" tabindex="0">' +
                '<div class="moonfin-btn-circle">' +
                    '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="' + (isFavorite ? 
                        'm480-120-58-52q-101-91-167-157T150-447.5Q111-500 95.5-544T80-634q0-94 63-157t157-63q52 0 99 22t81 62q34-40 81-62t99-22q94 0 157 63t63 157q0 46-15.5 90T810-447.5Q771-395 705-329T538-172l-58 52Z' :
                        'M480-120q-14 0-28.5-5T426-140q-43-38-97.5-82.5T232-308q-41.5-41.5-72-83T122-475q-8-32-11-60.5T108-596q0-86 57-147t147-61q52 0 99 22t69 62q22-40 69-62t99-22q90 0 147 61t57 147q0 32-3 60.5T837-475q-7 42-37.5 83.5T728-308q-42 42-96.5 86.5T534-140q-11 10-25.5 15t-28.5 5Zm0-80q41-37 88.5-75t83-68.5q35.5-30.5 61-58T746-456q9-27 11.5-49t2.5-43q0-53-34.5-91.5T636-678q-43 0-77.5 24T507-602h-54q-17-28-51.5-52T324-678q-55 0-89.5 38.5T200-548q0 21 2.5 43t11.5 49q9 27 34.5 54.5t61 58Q345-313 392.5-275T480-200Z') +
                    '"/></svg>' +
                '</div>' +
                '<span class="moonfin-btn-label">' + (isFavorite ? 'Favorited' : 'Favorite') + '</span>' +
            '</div>'
        );
        
        if (item.MediaSources && item.MediaSources.length > 1) {
            this._selectedMediaSourceId = item.MediaSources[0].Id;
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="version" tabindex="0">' +
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M320-280h320v-80H320v80Zm0-160h320v-80H320v80ZM240-80q-33 0-56.5-23.5T160-160v-640q0-33 23.5-56.5T240-880h320l240 240v480q0 33-23.5 56.5T720-80H240Zm280-560v-160H240v640h480v-480H520ZM240-800v160-160 640-640Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">' + this.esc(item.MediaSources[0].Name || 'Version') + '</span>' +
                '</div>'
            );
        } else {
            this._selectedMediaSourceId = (item.MediaSources && item.MediaSources[0]) ? item.MediaSources[0].Id : null;
        }

        var selectedMediaSource = this._getSelectedMediaSource(item);
        var mediaStreams = this._getMediaStreams(item);

        var audioTracks = mediaStreams.filter(function(s) { return s.Type === 'Audio'; });
        if (audioTracks.length > 1) {
            var defaultAudio = selectedMediaSource ? selectedMediaSource.DefaultAudioStreamIndex : null;
            var selectedAudioTrack = null;
            for (var ai = 0; ai < audioTracks.length; ai++) {
                if (audioTracks[ai].Index === defaultAudio) { selectedAudioTrack = audioTracks[ai]; break; }
            }
            var audioLabel = selectedAudioTrack ? (selectedAudioTrack.DisplayTitle || 'Audio') : 'Audio';
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="audio" tabindex="0">' +
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M400-120q-66 0-113-47t-47-113q0-66 47-113t113-47q23 0 42.5 5.5T480-418v-422h240v160H560v400q0 66-47 113t-113 47Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">' + this.esc(audioLabel) + '</span>' +
                '</div>'
            );
            this._selectedAudioIndex = defaultAudio;
        } else {
            this._selectedAudioIndex = null;
        }

        var subtitleTracks = mediaStreams.filter(function(s) { return s.Type === 'Subtitle'; });
        if (subtitleTracks.length > 0) {
            var defaultSub = selectedMediaSource ? selectedMediaSource.DefaultSubtitleStreamIndex : -1;
            if (defaultSub == null) defaultSub = -1;
            var selectedSubTrack = null;
            for (var si = 0; si < subtitleTracks.length; si++) {
                if (subtitleTracks[si].Index === defaultSub) { selectedSubTrack = subtitleTracks[si]; break; }
            }
            var subLabel = defaultSub === -1 ? 'Off' : (selectedSubTrack ? (selectedSubTrack.DisplayTitle || 'Subtitles') : 'Subtitles');
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="subtitle" tabindex="0">' +
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M200-160q-33 0-56.5-23.5T120-240v-480q0-33 23.5-56.5T200-800h560q33 0 56.5 23.5T840-720v480q0 33-23.5 56.5T760-160H200Zm0-80h560v-480H200v480Zm80-120h120q17 0 28.5-11.5T440-400v-40h-60v20h-80v-120h80v20h60v-40q0-17-11.5-28.5T400-600H280q-17 0-28.5 11.5T240-560v160q0 17 11.5 28.5T280-360Zm280 0h120q17 0 28.5-11.5T720-400v-40h-60v20h-80v-120h80v20h60v-40q0-17-11.5-28.5T680-600H560q-17 0-28.5 11.5T520-560v160q0 17 11.5 28.5T560-360ZM200-240v-480 480Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">' + this.esc(subLabel) + '</span>' +
                '</div>'
            );
            this._selectedSubtitleIndex = defaultSub;
        } else {
            this._selectedSubtitleIndex = -1;
        }

        if (isEpisode && item.SeriesId) {
            actionBtns.push(
                '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="series" tabindex="0">' +
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M320-120v-80l40-40H160q-33 0-56.5-23.5T80-320v-440q0-33 23.5-56.5T160-840h640q33 0 56.5 23.5T880-760v440q0 33-23.5 56.5T800-240H680l40 40v80H320Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">Go to Series</span>' +
                '</div>'
            );
        }
        
        actionBtns.push(
            '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="more" tabindex="0">' +
                '<div class="moonfin-btn-circle">' +
                    '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 8c1.1 0 2-.9 2-2s-.9-2-2-2-2 .9-2 2 .9 2 2 2zm0 2c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm0 6c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2z"/></svg>' +
                '</div>' +
                '<span class="moonfin-btn-label">More</span>' +
            '</div>'
        );

        var metadataRows = [];
        if (genres) metadataRows.push('<div class="moonfin-metadata-cell"><span class="moonfin-metadata-label">Genres</span><span class="moonfin-metadata-value">' + this.esc(genres) + '</span></div>');
        if (directors) metadataRows.push('<div class="moonfin-metadata-cell"><span class="moonfin-metadata-label">Director</span><span class="moonfin-metadata-value">' + this.esc(directors) + '</span></div>');
        if (writers) metadataRows.push('<div class="moonfin-metadata-cell"><span class="moonfin-metadata-label">Writers</span><span class="moonfin-metadata-value">' + this.esc(writers) + '</span></div>');
        if (studios) metadataRows.push('<div class="moonfin-metadata-cell"><span class="moonfin-metadata-label">Studio</span><span class="moonfin-metadata-value">' + this.esc(studios) + '</span></div>');
        if (runtime) metadataRows.push('<div class="moonfin-metadata-cell"><span class="moonfin-metadata-label">Runtime</span><span class="moonfin-metadata-value">' + runtime + '</span></div>');
        if (isSeries && seasonCount > 0) metadataRows.push('<div class="moonfin-metadata-cell"><span class="moonfin-metadata-label">Seasons</span><span class="moonfin-metadata-value">' + seasonCount + '</span></div>');
        
        var metadataHtml = metadataRows.length > 0 ? '<div class="moonfin-metadata-group">' + metadataRows.join('') + '</div>' : '';

        var arrowsHtml = this.SECTION_ARROWS;

        var castHtml = cast.slice(0, 15).map(function(person) {
            var personImg = person.PrimaryImageTag ? 
                serverUrl + '/Items/' + person.Id + '/Images/Primary?maxHeight=280&quality=80' : '';
            return '<div class="moonfin-cast-card moonfin-focusable" data-person-id="' + person.Id + '" tabindex="0">' +
                '<div class="moonfin-cast-photo">' +
                    (personImg ? '<img src="' + personImg + '" alt="" loading="lazy">' : '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M12 4a4 4 0 0 1 4 4 4 4 0 0 1-4 4 4 4 0 0 1-4-4 4 4 0 0 1 4-4m0 10c4.42 0 8 1.79 8 4v2H4v-2c0-2.21 3.58-4 8-4"/></svg>') +
                '</div>' +
                '<span class="moonfin-cast-name">' + self.esc(person.Name) + '</span>' +
                '<span class="moonfin-cast-role">' + self.esc(person.Role || person.Type || '') + '</span>' +
            '</div>';
        }).join('');

        var similarHtml = this.similarSection(similar);

        var seasonsHtml = seasons.length > 0 ? (
            '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">Seasons</h3>' +
                    arrowsHtml +
                '</div>' +
                '<div class="moonfin-section-scroll">' +
                    seasons.map(function(season) {
                        var seasonPosterTag = season.ImageTags ? season.ImageTags.Primary : null;
                        var seasonPoster = seasonPosterTag
                            ? serverUrl + '/Items/' + season.Id + '/Images/Primary?maxHeight=350&quality=80'
                            : (item.ImageTags && item.ImageTags.Primary
                                ? serverUrl + '/Items/' + item.Id + '/Images/Primary?maxHeight=350&quality=80'
                                : '');
                        var seasonWatched = season.UserData && season.UserData.Played;
                        var seasonFavorite = season.UserData && season.UserData.IsFavorite;
                        var seasonUnplayed = season.UserData ? season.UserData.UnplayedItemCount : null;
                        return '<div class="moonfin-season-card moonfin-focusable" data-item-id="' + season.Id + '" data-type="Season" tabindex="0">' +
                            '<div class="moonfin-season-poster">' +
                                (seasonPoster ? '<img src="' + seasonPoster + '" alt="" loading="lazy">' : '<span>' + self.esc(season.Name) + '</span>') +
                                (seasonFavorite ? self.buildFavoriteIndicator() : '') +
                                (seasonWatched ? self.buildWatchedIndicator() :
                                (seasonUnplayed > 0 ? '<div class="moonfin-unplayed-count">' + seasonUnplayed + '</div>' : '')) +
                            '</div>' +
                            '<span class="moonfin-season-name">' + self.esc(season.Name) + '</span>' +
                        '</div>';
                    }).join('') +
                '</div>' +
            '</div>'
        ) : '';

        var episodesArr = episodes || [];
        var episodesHtml = '';
        if (isEpisode && episodesArr.length > 0) {
            var seasonLabel = item.ParentIndexNumber !== undefined ? 'Season ' + item.ParentIndexNumber + ' Episodes' : 'Episodes';
            var epCards = episodesArr.map(function(ep) {
                var epThumbTag = ep.ImageTags ? ep.ImageTags.Primary : null;
                var epThumbUrl = epThumbTag ? serverUrl + '/Items/' + ep.Id + '/Images/Primary?maxWidth=400&quality=80' : '';
                var isCurrentEp = ep.Id === item.Id;
                var epRuntime = ep.RunTimeTicks ? self.formatRuntime(ep.RunTimeTicks) : '';
                var epWatched = ep.UserData && ep.UserData.Played;
                var epFavorite = ep.UserData && ep.UserData.IsFavorite;
                return '<div class="moonfin-episode-card moonfin-focusable' + (isCurrentEp ? ' moonfin-episode-current' : '') + '" data-item-id="' + ep.Id + '" data-type="Episode" tabindex="0">' +
                    '<div class="moonfin-episode-thumb">' +
                        (epThumbUrl ? '<img src="' + epThumbUrl + '" alt="" loading="lazy">' : '<div class="moonfin-episode-thumb-placeholder"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 3H3c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h18c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm0 16H3V5h18v14zM9.5 7.5l7 4.5-7 4.5z"/></svg></div>') +
                        (epFavorite ? self.buildFavoriteIndicator() : '') +
                        (epWatched ? self.buildWatchedIndicator() : '') +
                        (ep.UserData && ep.UserData.PlayedPercentage ? '<div class="moonfin-episode-progress"><div class="moonfin-episode-progress-bar" style="width:' + Math.min(ep.UserData.PlayedPercentage, 100) + '%"></div></div>' : '') +
                    '</div>' +
                    '<div class="moonfin-episode-info">' +
                        '<span class="moonfin-episode-ep-number">E' + self.esc(ep.IndexNumber || '?') + '</span>' +
                        '<span class="moonfin-episode-ep-title">' + self.esc(ep.Name) + '</span>' +
                        (epRuntime ? '<span class="moonfin-episode-ep-runtime">' + self.esc(epRuntime) + '</span>' : '') +
                    '</div>' +
                '</div>';
            }).join('');

            episodesHtml = '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">' + seasonLabel + '</h3>' +
                    arrowsHtml +
                '</div>' +
                '<div class="moonfin-section-scroll">' + epCards + '</div>' +
            '</div>';
        }

        var chapters = item.Chapters || [];
        var chaptersHtml = chapters.length > 0 ? (
            '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">Chapters</h3>' +
                    arrowsHtml +
                '</div>' +
                '<div class="moonfin-section-scroll">' +
                    chapters.map(function(chapter, index) {
                        var chapterName = (chapter.Name && chapter.Name.trim()) ? chapter.Name : ('Chapter ' + (index + 1));
                        var startTicks = chapter.StartPositionTicks || 0;
                        var chapterTag = chapter.ImageTag ? '&tag=' + encodeURIComponent(chapter.ImageTag) : '';
                        var chapterImage = serverUrl + '/Items/' + item.Id + '/Images/Chapter/' + index + '?maxWidth=600&quality=80' + chapterTag;
                        var chapterStart = self.formatTimePosition(startTicks);

                        return '<div class="moonfin-chapter-card moonfin-focusable" data-start-ticks="' + startTicks + '" tabindex="0">' +
                            '<div class="moonfin-chapter-thumb">' +
                                '<img src="' + chapterImage + '" alt="" loading="lazy" onerror="this.style.display=\'none\';this.parentNode.classList.add(\'moonfin-chapter-thumb-empty\')">' +
                            '</div>' +
                            '<div class="moonfin-chapter-info">' +
                                '<span class="moonfin-chapter-title">' + self.esc(chapterName) + '</span>' +
                                '<span class="moonfin-chapter-time">' + self.esc(chapterStart) + '</span>' +
                            '</div>' +
                        '</div>';
                    }).join('') +
                '</div>' +
            '</div>'
        ) : '';

        var featureItems = features || [];
        var featuresHtml = featureItems.length > 0 ? (
            '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">Features</h3>' +
                    arrowsHtml +
                '</div>' +
                '<div class="moonfin-section-scroll">' +
                    featureItems.slice(0, 20).map(function(feature) {
                        var featurePosterTag = feature.ImageTags ? (feature.ImageTags.Primary || feature.ImageTags.Thumb) : null;
                        var featurePosterUrl = featurePosterTag ? serverUrl + '/Items/' + feature.Id + '/Images/Primary?maxHeight=400&quality=80' : '';
                        var featureWatched = feature.UserData && feature.UserData.Played;
                        var featureFavorite = feature.UserData && feature.UserData.IsFavorite;
                        return '<div class="moonfin-similar-card moonfin-focusable" data-item-id="' + feature.Id + '" data-type="' + (feature.Type || 'Video') + '" tabindex="0">' +
                            '<div class="moonfin-similar-poster">' +
                                (featurePosterUrl ? '<img src="' + featurePosterUrl + '" alt="" loading="lazy">' : '') +
                                (featureFavorite ? self.buildFavoriteIndicator() : '') +
                                (featureWatched ? self.buildWatchedIndicator() : '') +
                            '</div>' +
                            '<span class="moonfin-similar-title">' + self.esc(feature.Name || 'Feature') + '</span>' +
                        '</div>';
                    }).join('') +
                '</div>' +
            '</div>'
        ) : '';

        var collectionTitle = collections && collections.title ? collections.title : 'Collection';
        var collectionItems = collections && collections.items ? collections.items : [];
        var collectionsHtml = collectionItems.length > 0 ? (
            '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">' + this.esc(collectionTitle) + '</h3>' +
                    arrowsHtml +
                '</div>' +
                '<div class="moonfin-section-scroll">' +
                    collectionItems.slice(0, 30).map(function(col) {
                        var colPosterTag = col.ImageTags ? (col.ImageTags.Primary || col.ImageTags.Thumb) : null;
                        var colPosterUrl = colPosterTag ? serverUrl + '/Items/' + col.Id + '/Images/Primary?maxHeight=400&quality=80' : '';
                        var colWatched = col.UserData && col.UserData.Played;
                        return '<div class="moonfin-similar-card moonfin-focusable" data-item-id="' + col.Id + '" data-type="' + (col.Type || '') + '" tabindex="0">' +
                            '<div class="moonfin-similar-poster">' +
                                (colPosterUrl ? '<img src="' + colPosterUrl + '" alt="" loading="lazy">' : '') +
                                (colWatched ? '<div class="moonfin-watched-indicator"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 7L9 19l-5.5-5.5 1.41-1.41L9 16.17 19.59 5.59 21 7z"/></svg></div>' : '') +
                            '</div>' +
                            '<span class="moonfin-similar-title">' + self.esc(col.Name || '') + '</span>' +
                        '</div>';
                    }).join('') +
                '</div>' +
            '</div>'
        ) : '';

        var backdrop = this.container.querySelector('.moonfin-details-backdrop');
        if (backdrop) {
            backdrop.style.backgroundImage = 'url(\'' + backdropUrl + '\')';
            backdrop.className = 'moonfin-details-backdrop';
        }

        panel.innerHTML = 
            '<button class="moonfin-details-back moonfin-focusable" title="Back" tabindex="0">' +
                '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"/></svg>' +
            '</button>' +
            
            '<div class="moonfin-details-content">' +
                '<div class="moonfin-details-header">' +
                    '<div class="moonfin-info-section">' +
                        episodeHeader +
                        '<div class="moonfin-title-section">' +
                            (logoUrl ? '<img class="moonfin-logo" src="' + this.escAttr(logoUrl) + '" alt="' + this.escAttr(item.Name) + '">' : '<h1 class="moonfin-title">' + this.esc(item.Name) + '</h1>') +
                        '</div>' +
                        infoRowHtml +
                        '<div class="moonfin-mdblist-ratings-row" id="moonfin-details-mdblist"></div>' +
                        (tagline ? '<p class="moonfin-tagline">&ldquo;' + this.esc(tagline) + '&rdquo;</p>' : '') +
                        (item.Overview ? '<p class="moonfin-overview">' + this.esc(item.Overview) + '</p>' : '') +
                    '</div>' +
                    
                    '<div class="moonfin-poster-section' + (isLandscape ? ' moonfin-poster-landscape' : '') + '">' +
                        '<div class="moonfin-poster">' +
                            (posterUrl ? '<img src="' + posterUrl + '" alt="" loading="lazy">' : '') +
                        '</div>' +
                    '</div>' +
                '</div>' +
                
                '<div class="moonfin-actions">' +
                    actionBtns.join('') +
                '</div>' +
                
                metadataHtml +
                
                '<div class="moonfin-sections">' +
                    collectionsHtml +
                    seasonsHtml +
                    episodesHtml +
                    chaptersHtml +
                    featuresHtml +
                    
                    (cast.length > 0 ? 
                        '<div class="moonfin-section">' +
                            '<div class="moonfin-section-header">' +
                                '<h3 class="moonfin-section-title">Cast & Crew</h3>' +
                                arrowsHtml +
                            '</div>' +
                            '<div class="moonfin-section-scroll">' + castHtml + '</div>' +
                        '</div>' : '') +
                    
                    similarHtml +
                '</div>' +
            '</div>';

        this.applyBackdropSettings();
        this.setupPanelListeners(panel, item);

        // For Series, fetch Tentacle detail to show Manage/Download More button
        if (isSeries) {
            this.fetchEpisodeManagementButton(panel, item);
        }
    },

    fetchEpisodeManagementButton: function(panel, item) {
        var self = this;
        var tmdbId = item.ProviderIds && item.ProviderIds.Tmdb;
        if (!tmdbId) return;

        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        fetch(serverUrl + '/TentacleDiscover/Detail/series/' + tmdbId, { headers: headers })
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(detail) {
                if (!detail || !self.currentItem || self.currentItem.Id !== item.Id) return;

                var actionsBar = panel.querySelector('.moonfin-actions');
                if (!actionsBar) return;

                // A VOD show Sonarr holds too is one show (#889): Manage Episodes
                var isSonarr = detail.library_source === 'sonarr' || !!detail.in_sonarr;
                var isVod = !isSonarr && detail.library_source && detail.library_source.indexOf('provider_') === 0;
                if (!isSonarr && !isVod) return;

                var label = isSonarr ? 'Manage Episodes' : 'Download More';
                var moreBtn = actionsBar.querySelector('[data-action="more"]');

                var wrapper = document.createElement('div');
                wrapper.className = 'moonfin-btn-wrapper moonfin-focusable';
                wrapper.setAttribute('tabindex', '0');
                wrapper.innerHTML =
                    '<div class="moonfin-btn-circle">' +
                        '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M320-280h320v-80H320v80Zm0-160h320v-80H320v80ZM240-80q-33 0-56.5-23.5T160-160v-640q0-33 23.5-56.5T240-880h320l240 240v480q0 33-23.5 56.5T720-80H240Zm280-560v-160H240v640h480v-480H520ZM240-800v160-160 640-640Z"/></svg>' +
                    '</div>' +
                    '<span class="moonfin-btn-label">' + label + '</span>';

                if (moreBtn) {
                    actionsBar.insertBefore(wrapper, moreBtn);
                } else {
                    actionsBar.appendChild(wrapper);
                }

                wrapper.addEventListener('click', function() {
                    var discoverItem = {
                        tmdb_id: parseInt(tmdbId, 10),
                        title: item.Name || '',
                        year: item.ProductionYear ? String(item.ProductionYear) : '',
                        media_type: 'series',
                        poster_path: null,
                        backdrop_path: detail.backdrop_path || null,
                        overview: item.Overview || detail.overview || '',
                        rating: detail.rating || null,
                        in_library: true,
                        library_source: detail.library_source,
                        in_sonarr: !!detail.in_sonarr,
                    };
                    if (window.TentacleDiscover) {
                        if (isSonarr) {
                            window.TentacleDiscover.showManageEpisodes(discoverItem);
                        } else {
                            window.TentacleDiscover.showDownloadMore(discoverItem);
                        }
                        // Bump modal above the details overlay (z-index 10000)
                        setTimeout(function() {
                            var modal = document.getElementById('mdDetailModal');
                            if (modal) modal.style.zIndex = '10001';
                        }, 50);
                    }
                });
            })
            .catch(function() { /* silently skip if Tentacle unavailable */ });
    },

    getMediaBadges: function(item) {
        var badges = [];
        
        if (item.MediaStreams) {
            var video = null;
            var audio = null;
            
            for (var i = 0; i < item.MediaStreams.length; i++) {
                if (item.MediaStreams[i].Type === 'Video' && !video) video = item.MediaStreams[i];
                if (item.MediaStreams[i].Type === 'Audio' && !audio) audio = item.MediaStreams[i];
            }
            
            if (video) {
                if (video.Width >= 3800) badges.push('<span class="moonfin-badge moonfin-badge-4k">4K</span>');
                else if (video.Width >= 1900) badges.push('<span class="moonfin-badge moonfin-badge-hd">HD</span>');
                
                var hdrRangeTypes = ['HDR10', 'HDR10Plus', 'HLG', 'DOVI', 'DOVIWithHDR10', 'DOVIWithHDR10Plus', 'DOVIWithHLG', 'DOVIWithSDR'];
                if (video.VideoRange === 'HDR' || (video.VideoRangeType && hdrRangeTypes.indexOf(video.VideoRangeType) !== -1)) badges.push('<span class="moonfin-badge moonfin-badge-hdr">HDR</span>');
                
                if (video.VideoDoViTitle || (video.Title && video.Title.indexOf('Dolby Vision') !== -1)) {
                    badges.push('<span class="moonfin-badge moonfin-badge-dv">DV</span>');
                }

                var videoCodecLabel = this.getCodecBadgeLabel(video.Codec, 'Video');
                if (videoCodecLabel) {
                    badges.push('<span class="moonfin-badge moonfin-badge-codec">' + videoCodecLabel + '</span>');
                }
            }
            
            if (audio) {
                var audioCodecLabel = this.getCodecBadgeLabel(audio.Codec, 'Audio');
                if (audioCodecLabel) {
                    badges.push('<span class="moonfin-badge moonfin-badge-codec">' + audioCodecLabel + '</span>');
                }

                if ((audio.DisplayTitle && audio.DisplayTitle.indexOf('Atmos') !== -1) || (audio.Profile && audio.Profile.indexOf('Atmos') !== -1)) {
                    badges.push('<span class="moonfin-badge moonfin-badge-atmos">ATMOS</span>');
                } else if ((audio.DisplayTitle && audio.DisplayTitle.indexOf('DTS:X') !== -1) || (audio.Profile && audio.Profile.indexOf('DTS:X') !== -1)) {
                    badges.push('<span class="moonfin-badge moonfin-badge-dtsx">DTS:X</span>');
                } else if (audio.Channels >= 6) {
                    badges.push('<span class="moonfin-badge moonfin-badge-surround">' + (audio.Channels >= 8 ? '7.1' : '5.1') + '</span>');
                }
            }
        }
        
        return badges;
    },

    getCodecBadgeLabel: function(codec, streamType) {
        if (!codec) return '';

        var normalized = String(codec).toUpperCase();

        if (streamType === 'Video') {
            if (normalized === 'H264' || normalized === 'AVC') return 'H.264';
            if (normalized === 'H265' || normalized === 'HEVC') return 'HEVC';
        }

        if (streamType === 'Audio') {
            if (normalized === 'EAC3') return 'E-AC3';
            if (normalized === 'TRUEHD') return 'TRUEHD';
        }

        return normalized;
    },

    formatRuntime: function(ticks) {
        var minutes = Math.floor(ticks / 600000000);
        if (minutes < 60) return minutes + 'm';
        var hours = Math.floor(minutes / 60);
        var mins = minutes % 60;
        return mins > 0 ? hours + 'h ' + mins + 'm' : hours + 'h';
    },

    formatTimePosition: function(ticks) {
        var totalSeconds = Math.floor((ticks || 0) / 10000000);
        var hours = Math.floor(totalSeconds / 3600);
        var minutes = Math.floor((totalSeconds % 3600) / 60);
        var seconds = totalSeconds % 60;

        var mm = minutes < 10 ? '0' + minutes : '' + minutes;
        var ss = seconds < 10 ? '0' + seconds : '' + seconds;
        if (hours > 0) {
            var hh = hours < 10 ? '0' + hours : '' + hours;
            return hh + ':' + mm + ':' + ss;
        }
        return mm + ':' + ss;
    },

    toggleFavorite: function(item) {
        var self = this;
        var api = window.ApiClient;
        var userId = api.getCurrentUserId();
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        var isFav = item.UserData ? item.UserData.IsFavorite : false;
        fetch(serverUrl + '/Users/' + userId + '/FavoriteItems/' + item.Id, {
            method: isFav ? 'DELETE' : 'POST',
            headers: headers
        }).then(function(resp) {
            if (resp.ok) {
                if (!item.UserData) item.UserData = {};
                item.UserData.IsFavorite = !isFav;
                var wrapper = self.container.querySelector('[data-action="favorite"]');
                if (wrapper) {
                    wrapper.classList.toggle('active');
                    var label = wrapper.querySelector('.moonfin-btn-label');
                    if (label) label.textContent = item.UserData.IsFavorite ? 'Favorited' : 'Favorite';
                }
                self.updateItemIndicators(item.Id);
            }
        }).catch(function(err) { console.error('[Moonfin] Details: Failed to toggle favorite', err); });
    },

    togglePlayed: function(item) {
        var self = this;
        var api = window.ApiClient;
        var userId = api.getCurrentUserId();
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        var isPlayed = item.UserData ? item.UserData.Played : false;
        fetch(serverUrl + '/Users/' + userId + '/PlayedItems/' + item.Id, {
            method: isPlayed ? 'DELETE' : 'POST',
            headers: headers
        }).then(function(resp) {
            if (resp.ok) {
                if (!item.UserData) item.UserData = {};
                item.UserData.Played = !isPlayed;
                var wrapper = self.container.querySelector('[data-action="played"]');
                if (wrapper) {
                    wrapper.classList.toggle('active');
                    var label = wrapper.querySelector('.moonfin-btn-label');
                    if (label) label.textContent = item.UserData.Played ? 'Watched' : 'Unwatched';
                }
                self.updateItemIndicators(item.Id);
            }
        }).catch(function(err) { console.error('[Moonfin] Details: Failed to toggle played', err); });
    },

    updateItemIndicators: function(itemId) {
        if (!itemId || !this.currentItem || this.currentItem.Id !== itemId) return;
        
        var self = this;
        var item = this.currentItem;
        
        var panel = this.container.querySelector('.moonfin-details-panel');
        if (panel) {
            panel.querySelectorAll('[data-item-id="' + itemId + '"]').forEach(function(card) {
                var posterDiv = card.querySelector('.moonfin-similar-poster') || 
                               card.querySelector('.moonfin-season-poster') || 
                               card.querySelector('.moonfin-episode-thumb') || 
                               card.querySelector('.moonfin-season-ep-thumb');
                if (!posterDiv) return;
                posterDiv.querySelectorAll('.moonfin-favorite-indicator, .moonfin-watched-indicator').forEach(function(el) { el.remove(); });
                if (item.UserData && item.UserData.IsFavorite) {
                    var fav = document.createElement('div');
                    fav.className = 'moonfin-favorite-indicator';
                    fav.innerHTML = self.FAVORITE_INDICATOR_SVG;
                    posterDiv.appendChild(fav);
                }
                if (item.UserData && item.UserData.Played) {
                    var watched = document.createElement('div');
                    watched.className = 'moonfin-watched-indicator';
                    watched.innerHTML = self.WATCHED_INDICATOR_SVG;
                    posterDiv.appendChild(watched);
                }
            });
        }
        
        var libraryOverlay = document.querySelector('.moonfin-library-overlay.visible');
        if (libraryOverlay) {
            libraryOverlay.querySelectorAll('[data-item-id="' + itemId + '"]').forEach(function(card) {
                var posterDiv = card.querySelector('.moonfin-genre-item-poster');
                if (!posterDiv) return;
                posterDiv.querySelectorAll('.moonfin-library-favorite-indicator, .moonfin-library-watched-indicator').forEach(function(el) { el.remove(); });
                if (item.UserData && item.UserData.IsFavorite) {
                    var fav = document.createElement('div');
                    fav.className = 'moonfin-library-favorite-indicator';
                    fav.setAttribute('data-item-id', itemId);
                    fav.innerHTML = self.FAVORITE_INDICATOR_SVG;
                    posterDiv.appendChild(fav);
                }
                if (item.UserData && item.UserData.Played) {
                    var watched = document.createElement('div');
                    watched.className = 'moonfin-library-watched-indicator';
                    watched.setAttribute('data-item-id', itemId);
                    watched.innerHTML = self.WATCHED_INDICATOR_SVG;
                    posterDiv.appendChild(watched);
                }
            });
        }
        
        document.querySelectorAll('.card[data-id="' + itemId + '"], .listItem[data-id="' + itemId + '"]').forEach(function(card) {
            var posterContainer = card.querySelector('.cardImageContainer') || card.querySelector('.listItemImageContainer');
            if (!posterContainer) return;
            posterContainer.querySelectorAll('.moonfin-library-favorite-indicator, .moonfin-library-watched-indicator').forEach(function(el) { el.remove(); });
            if (item.UserData && item.UserData.IsFavorite) {
                var fav = document.createElement('div');
                fav.className = 'moonfin-library-favorite-indicator';
                fav.innerHTML = self.FAVORITE_INDICATOR_SVG;
                posterContainer.appendChild(fav);
            }
            if (item.UserData && item.UserData.Played) {
                var watched = document.createElement('div');
                watched.className = 'moonfin-library-watched-indicator';
                watched.innerHTML = self.WATCHED_INDICATOR_SVG;
                posterContainer.appendChild(watched);
            }
        });
    },

    setupScrollArrows: function(panel) {
        var arrowBtns = panel.querySelectorAll('.moonfin-section-arrow');
        for (var m = 0; m < arrowBtns.length; m++) {
            (function(btn) {
                btn.addEventListener('click', function(e) {
                    e.stopPropagation();
                    var section = btn.closest('.moonfin-section');
                    if (!section) return;
                    var scrollContainer = section.querySelector('.moonfin-section-scroll');
                    if (!scrollContainer) return;
                    var scrollAmount = scrollContainer.clientWidth * 0.7;
                    var isLeft = btn.classList.contains('moonfin-arrow-left');
                    scrollContainer.scrollBy({
                        left: isLeft ? -scrollAmount : scrollAmount,
                        behavior: 'smooth'
                    });
                });
            })(arrowBtns[m]);
        }
    },

    setupSimilarCards: function(root) {
        var self = this;
        var similarCards = root.querySelectorAll('.moonfin-similar-card');
        for (var j = 0; j < similarCards.length; j++) {
            (function(card) {
                card.addEventListener('click', function() {
                    self.showDetails(card.getAttribute('data-item-id'), card.getAttribute('data-type'));
                });
            })(similarCards[j]);
        }
    },

    setupPanelListeners: function(panel, item) {
        var self = this;
        
        var backBtn = panel.querySelector('.moonfin-details-back');
        if (backBtn) backBtn.addEventListener('click', function() { self.hide(); });

        var actionBtns = panel.querySelectorAll('[data-action]');
        for (var i = 0; i < actionBtns.length; i++) {
            (function(btn) {
                btn.addEventListener('click', function(e) {
                    self.handleAction(e.currentTarget.getAttribute('data-action'), item);
                });
            })(actionBtns[i]);
        }

        this.setupSimilarCards(panel);

        var seasonCards = panel.querySelectorAll('.moonfin-season-card');
        for (var k = 0; k < seasonCards.length; k++) {
            (function(card) {
                card.addEventListener('click', function() {
                    self.showDetails(card.getAttribute('data-item-id'), 'Season');
                });
            })(seasonCards[k]);
        }

        var episodeCards = panel.querySelectorAll('.moonfin-episode-card');
        for (var n = 0; n < episodeCards.length; n++) {
            (function(card) {
                card.addEventListener('click', function() {
                    var epId = card.getAttribute('data-item-id');
                    self.showDetails(epId, 'Episode');
                });
            })(episodeCards[n]);
        }

        var chapterCards = panel.querySelectorAll('.moonfin-chapter-card');
        for (var o = 0; o < chapterCards.length; o++) {
            (function(card) {
                card.addEventListener('click', function() {
                    var startTicks = parseInt(card.getAttribute('data-start-ticks') || '0', 10);
                    if (isNaN(startTicks)) startTicks = 0;
                    self.hide(true);
                    self.playItem(item.Id, startTicks, self._selectedAudioIndex, self._selectedSubtitleIndex, self._selectedMediaSourceId);
                });
            })(chapterCards[o]);
        }

        var personCards = panel.querySelectorAll('.moonfin-cast-card');
        for (var l = 0; l < personCards.length; l++) {
            (function(card) {
                card.addEventListener('click', function() {
                    self.showDetails(card.getAttribute('data-person-id'), 'Person');
                });
            })(personCards[l]);
        }

        this.setupScrollArrows(panel);
    },

    getAuthHeaders: function() {
        var token = window.ApiClient.accessToken();
        return {
            'Authorization': 'MediaBrowser Token="' + token + '"',
            'Content-Type': 'application/json'
        };
    },

    getServerUrl: function() {
        return window.ApiClient.serverAddress();
    },

    getSessionId: function() {
        var api = window.ApiClient;
        var serverUrl = this.getServerUrl();
        var deviceId = api.deviceId();

        return fetch(serverUrl + '/Sessions?DeviceId=' + encodeURIComponent(deviceId), {
            headers: this.getAuthHeaders()
        }).then(function(resp) {
            return resp.json();
        }).then(function(sessions) {
            return (sessions && sessions.length > 0) ? sessions[0].Id : null;
        });
    },

    playItem: function(itemId, startPositionTicks, audioStreamIndex, subtitleStreamIndex, mediaSourceId) {
        var self = this;

        var pm = (typeof playbackManager !== 'undefined') ? playbackManager : null;
        if (pm) {
            var opts = {
                ids: [itemId],
                startPositionTicks: startPositionTicks || 0,
                serverId: window.ApiClient.serverId()
            };
            if (mediaSourceId) opts.mediaSourceId = mediaSourceId;
            if (audioStreamIndex != null) opts.audioStreamIndex = audioStreamIndex;
            if (subtitleStreamIndex != null && subtitleStreamIndex !== -1) {
                opts.subtitleStreamIndex = subtitleStreamIndex;
            }
            try {
                pm.play(opts).catch(function(e) {
                    console.error('[Moonfin] Details: playback failed, falling back to session play', e);
                    self._playViaSession(itemId, startPositionTicks, audioStreamIndex, subtitleStreamIndex, mediaSourceId);
                });
            } catch(e) {
                console.error('[Moonfin] Details: playbackManager.play() failed', e);
                self._playViaSession(itemId, startPositionTicks, audioStreamIndex, subtitleStreamIndex, mediaSourceId);
            }
            return;
        }

        var api = window.ApiClient;
        if (api && typeof api.sendPlayCommand === 'function') {
            var deviceId = api.deviceId();
            api.getSessions({ DeviceId: deviceId }).then(function(sessions) {
                if (sessions && sessions.length > 0) {
                    return api.sendPlayCommand(sessions[0].Id, {
                        ItemIds: [itemId],
                        PlayCommand: 'PlayNow',
                        StartPositionTicks: startPositionTicks || 0,
                        MediaSourceId: mediaSourceId || undefined,
                        AudioStreamIndex: audioStreamIndex != null ? audioStreamIndex : undefined,
                        SubtitleStreamIndex: (subtitleStreamIndex != null && subtitleStreamIndex !== -1) ? subtitleStreamIndex : undefined
                    });
                }
                throw new Error('No session');
            }).catch(function() {
                self._playViaSession(itemId, startPositionTicks, audioStreamIndex, subtitleStreamIndex, mediaSourceId);
            });
            return;
        }

        self._playViaSession(itemId, startPositionTicks, audioStreamIndex, subtitleStreamIndex, mediaSourceId);
    },

    _playViaSession: function(itemId, startPositionTicks, audioStreamIndex, subtitleStreamIndex, mediaSourceId) {
        var self = this;
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        this.getSessionId().then(function(sessionId) {
            if (!sessionId) {
                throw new Error('No session found');
            }

            var params = 'PlayCommand=PlayNow&ItemIds=' + encodeURIComponent(itemId) +
                '&StartPositionTicks=' + (startPositionTicks || 0);
            if (mediaSourceId) params += '&MediaSourceId=' + encodeURIComponent(mediaSourceId);
            if (audioStreamIndex != null) params += '&AudioStreamIndex=' + audioStreamIndex;
            if (subtitleStreamIndex != null && subtitleStreamIndex !== -1) {
                params += '&SubtitleStreamIndex=' + subtitleStreamIndex;
            }

            return fetch(serverUrl + '/Sessions/' + sessionId + '/Playing?' + params, {
                method: 'POST',
                headers: headers
            }).then(function(resp) {
                if (!resp.ok) throw new Error('Play command failed: ' + resp.status);
            });
        }).catch(function(err) {
            console.error('[Moonfin] Details: Sessions API failed, using fallback', err);
            self._playViaFallback(itemId);
        });
    },

    // Fallback: navigate to native details page and auto-click play
    _playViaFallback: function(itemId) {
        window.location.hash = '#/details?id=' + itemId;
        // Wait for the Jellyfin details page to load, then click its play button
        var attempts = 0;
        var tryClick = setInterval(function() {
            attempts++;
            var playBtn = document.querySelector('.btnPlay, .detailButton-primary, [data-action="resume"], [data-action="play"]');
            if (playBtn) {
                clearInterval(tryClick);
                playBtn.click();
            } else if (attempts > 20) {
                clearInterval(tryClick);
            }
        }, 250);
    },

    shuffleItem: function(itemId) {
        var self = this;
        var api = window.ApiClient;
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        var userId = api.getCurrentUserId();

        fetch(serverUrl + '/Shows/' + itemId + '/Episodes?UserId=' + userId + '&Fields=MediaSources', {
            headers: headers
        }).then(function(resp) {
            return resp.json();
        }).then(function(result) {
            var items = result.Items || [];
            if (items.length === 0) return;

            var ids = items.map(function(i) { return i.Id; });
            for (var i = ids.length - 1; i > 0; i--) {
                var j = Math.floor(Math.random() * (i + 1));
                var temp = ids[i];
                ids[i] = ids[j];
                ids[j] = temp;
            }

            var pm = (typeof playbackManager !== 'undefined') ? playbackManager : null;
            if (pm) {
                try {
                    pm.play({ ids: ids, startPositionTicks: 0, serverId: window.ApiClient.serverId() }).catch(function(e) {
                        console.error('[Moonfin] Details: shuffle playback failed', e);
                    });
                    return;
                } catch(e) {
                    console.error('[Moonfin] Details: playbackManager.play() failed for shuffle', e);
                }
            }

            if (typeof api.sendPlayCommand === 'function') {
                var deviceId = api.deviceId();
                return api.getSessions({ DeviceId: deviceId }).then(function(sessions) {
                    if (sessions && sessions.length > 0) {
                        return api.sendPlayCommand(sessions[0].Id, {
                            ItemIds: ids,
                            PlayCommand: 'PlayNow',
                            StartPositionTicks: 0
                        });
                    }
                    throw new Error('No session');
                }).catch(function() {
                    return self._shuffleViaSession(ids);
                });
            }

            return self._shuffleViaSession(ids);
        }).catch(function(err) {
            console.error('[Moonfin] Details: Failed to shuffle', err);
        });
    },

    _shuffleViaSession: function(ids) {
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        return this.getSessionId().then(function(sessionId) {
            if (!sessionId) return;

            var params = 'PlayCommand=PlayNow&ItemIds=' + encodeURIComponent(ids.join(',')) +
                '&StartPositionTicks=0';

            return fetch(serverUrl + '/Sessions/' + sessionId + '/Playing?' + params, {
                method: 'POST',
                headers: headers
            });
        });
    },

    playTrailer: function(item) {
        var self = this;
        this.resolveTrailerSource(item).then(function(source) {
            if (!source) {
                self.playLocalTrailer(item);
                return;
            }
            self.openTrailerOverlay(source, item.Name || 'Trailer');
        }).catch(function(err) {
            console.error('[Moonfin] Details: Failed to open trailer', err);
            self.playLocalTrailer(item);
        });
    },

    resolveTrailerSource: function(item) {
        var self = this;
        var existingUrl = this.getFirstTrailerUrl(item.RemoteTrailers);
        if (existingUrl) return Promise.resolve(this.buildTrailerSource(existingUrl));

        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        return fetch(serverUrl + '/Users/' + window.ApiClient.getCurrentUserId() + '/Items/' + item.Id + '/LocalTrailers', { headers: headers }).then(function(r) { return r.json(); }).then(function(trailers) {
            item.RemoteTrailers = trailers || [];
            var url = self.getFirstTrailerUrl(item.RemoteTrailers);
            return url ? self.buildTrailerSource(url) : null;
        }).catch(function() {
            return null;
        });
    },

    buildTrailerSource: function(url) {
        var videoId = this.extractYouTubeIdFromUrl(url);
        if (videoId) {
            return { type: 'youtube', videoId: videoId };
        }
        return { type: 'iframe', url: url };
    },

    getFirstTrailerUrl: function(trailers) {
        if (!trailers || !trailers.length) return null;
        for (var i = 0; i < trailers.length; i++) {
            var trailer = trailers[i] || {};
            var url = trailer.Url || trailer.url;
            if (url) return url;
        }
        return null;
    },

    extractYouTubeIdFromUrl: function(url) {
        if (!url) return null;
        var match = url.match(/(?:youtube\.com\/(?:watch\?v=|embed\/)|youtu\.be\/)([a-zA-Z0-9_-]{11})/);
        return match ? match[1] : null;
    },

    openTrailerOverlay: function(source, title) {
        var self = this;
        this.closeTrailerOverlay();

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-trailer-overlay';
        overlay.innerHTML =
            '<div class="moonfin-trailer-modal" role="dialog" aria-modal="true" aria-label="' + this.escAttr(title || 'Trailer') + '">' +
                '<button class="moonfin-trailer-close moonfin-focusable" aria-label="Close trailer" tabindex="0">' +
                    '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M18.3 5.71 12 12l6.3 6.29-1.41 1.42L10.59 13.4 4.29 19.71 2.88 18.3 9.17 12 2.88 5.71 4.29 4.29l6.3 6.3 6.29-6.3z"/></svg>' +
                '</button>' +
                '<div class="moonfin-trailer-player-host"></div>' +
            '</div>';

        overlay.addEventListener('click', function(e) {
            if (e.target === overlay) {
                self.closeTrailerOverlay();
            }
        });

        var closeBtn = overlay.querySelector('.moonfin-trailer-close');
        if (closeBtn) {
            closeBtn.addEventListener('click', function() {
                self.closeTrailerOverlay();
            });
        }

        this._trailerEscHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault();
                e.stopPropagation();
                self.closeTrailerOverlay();
            }
        };

        this._trailerPreviousFocus = document.activeElement;
        this._trailerOverlay = overlay;
        document.addEventListener('keydown', this._trailerEscHandler, true);
        document.body.appendChild(overlay);

        this.loadTrailerOverlayPlayer(source);

        setTimeout(function() {
            if (closeBtn) closeBtn.focus();
        }, 0);
    },

    loadTrailerOverlayPlayer: function(source) {
        if (!this._trailerOverlay) return;

        var host = this._trailerOverlay.querySelector('.moonfin-trailer-player-host');
        if (!host) return;

        if (source.type === 'youtube' && source.videoId) {
            this._loadTrailerYouTubePlayer(host, source.videoId);
            return;
        }

        var safeUrl = this.safeTrailerUrl(source.url);
        if (!safeUrl) {
            host.innerHTML = '<div class="moonfin-details-error"><span>Unable to load trailer</span></div>';
            return;
        }
        host.innerHTML =
            '<iframe class="moonfin-trailer-iframe visible" src="' + this.escAttr(safeUrl) + '" allow="autoplay; fullscreen; encrypted-media; picture-in-picture" allowfullscreen loading="eager" referrerpolicy="origin"></iframe>';
    },

    _ensureYTApi: function(callback) {
        if (window.YT && window.YT.Player) {
            callback();
            return;
        }

        if (!document.querySelector('script[src*="youtube.com/iframe_api"]')) {
            var tag = document.createElement('script');
            tag.src = 'https://www.youtube.com/iframe_api';
            document.head.appendChild(tag);
        }

        var checkInterval = setInterval(function() {
            if (window.YT && window.YT.Player) {
                clearInterval(checkInterval);
                callback();
            }
        }, 100);

        setTimeout(function() { clearInterval(checkInterval); }, 10000);
    },

    _loadTrailerYouTubePlayer: function(host, videoId) {
        var self = this;
        host.innerHTML = '<div class="moonfin-trailer-loading"><div class="moonfin-spinner"></div><span>Loading trailer...</span></div>';

        this._ensureYTApi(function() {
            if (!self._trailerOverlay) return;

            if (self._trailerPlayer) {
                try { self._trailerPlayer.destroy(); } catch(e) {}
                self._trailerPlayer = null;
            }

            var playerDiv = document.createElement('div');
            playerDiv.id = 'moonfin-details-yt-player-' + Date.now();
            playerDiv.className = 'moonfin-trailer-iframe';
            host.innerHTML = '';
            host.appendChild(playerDiv);

            try {
                self._trailerPlayer = new YT.Player(playerDiv.id, {
                    videoId: videoId,
                    playerVars: {
                        autoplay: 1,
                        controls: 1,
                        rel: 0,
                        modestbranding: 1,
                        playsinline: 1,
                        iv_load_policy: 3,
                        fs: 1,
                        origin: window.location.origin
                    },
                    events: {
                        onReady: function(event) {
                            event.target.playVideo();
                            var iframe = host.querySelector('iframe');
                            if (iframe) iframe.classList.add('visible');
                        },
                        onError: function(event) {
                            console.warn('[Moonfin] Details: YouTube player error:', event.data);
                            host.innerHTML = '<div class="moonfin-details-error"><span>Unable to load trailer</span></div>';
                        }
                    }
                });
            } catch(e) {
                console.warn('[Moonfin] Details: Failed to create YouTube player:', e);
                host.innerHTML = '<div class="moonfin-details-error"><span>Unable to load trailer</span></div>';
            }
        });
    },

    closeTrailerOverlay: function() {
        if (!this._trailerOverlay) return false;

        if (this._trailerEscHandler) {
            document.removeEventListener('keydown', this._trailerEscHandler, true);
            this._trailerEscHandler = null;
        }

        if (this._trailerPlayer) {
            try { this._trailerPlayer.destroy(); } catch(e) {}
            this._trailerPlayer = null;
        }

        var iframe = this._trailerOverlay.querySelector('.moonfin-trailer-iframe');
        if (iframe && iframe.tagName === 'IFRAME') iframe.src = 'about:blank';

        this._trailerOverlay.remove();
        this._trailerOverlay = null;

        if (this._trailerPreviousFocus && typeof this._trailerPreviousFocus.focus === 'function') {
            this._trailerPreviousFocus.focus();
        }
        this._trailerPreviousFocus = null;
        return true;
    },

    playLocalTrailer: function(item) {
        var self = this;
        if (!item.LocalTrailerCount || item.LocalTrailerCount <= 0) return;

        var api = window.ApiClient;
        var userId = api.getCurrentUserId();
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        fetch(serverUrl + '/Users/' + userId + '/Items/' + item.Id + '/LocalTrailers', {
            headers: headers
        }).then(function(resp) {
            return resp.json();
        }).then(function(trailers) {
            if (trailers && trailers.length > 0) {
                self.hide(true);
                self.playItem(trailers[0].Id, 0);
            }
        }).catch(function(err) {
            console.error('[Moonfin] Details: Failed to load local trailers', err);
        });
    },

    renderMdbListRatings: function(ratings) {
        var container = this.container.querySelector('#moonfin-details-mdblist');
        if (!container) return;
        if (typeof MdbList === 'undefined') return;

        var html = MdbList.buildRatingsHtml(ratings, 'full');
        if (html) {
            container.innerHTML = html;
            container.style.display = '';
        }
    },

    renderTmdbEpisodeRating: function(rating) {
        var container = this.container.querySelector('#moonfin-details-mdblist');
        if (!container) return;
        if (typeof Tmdb === 'undefined') return;

        var html = Tmdb.buildRatingHtml(rating);
        if (html) {
            container.insertAdjacentHTML('beforeend', html);
            container.style.display = '';
        }
    },

    fetchTmdbRatingsForEpisodeList: function(item, episodes) {
        var self = this;
        if (!item.SeriesId || typeof Tmdb === 'undefined') return;

        Tmdb.resolveSeriesTmdbId(item.SeriesId).then(function(tmdbId) {
            if (!tmdbId) return;
            var season = item.ParentIndexNumber;
            if (season == null) return;

            Tmdb.fetchSeasonRatings(tmdbId, season).then(function(tmdbEpisodes) {
                if (!tmdbEpisodes || tmdbEpisodes.length === 0) return;
                if (!self.currentItem || self.currentItem.Id !== item.Id) return;

                var ratingMap = {};
                for (var i = 0; i < tmdbEpisodes.length; i++) {
                    if (tmdbEpisodes[i].episodeNumber != null) {
                        ratingMap[tmdbEpisodes[i].episodeNumber] = tmdbEpisodes[i];
                    }
                }

                var epCards = self.container.querySelectorAll('.moonfin-episode-card');
                for (var j = 0; j < epCards.length; j++) {
                    var epId = epCards[j].getAttribute('data-item-id');
                    for (var k = 0; k < episodes.length; k++) {
                        if (episodes[k].Id === epId && episodes[k].IndexNumber != null) {
                            var tmdbRating = ratingMap[episodes[k].IndexNumber];
                            if (tmdbRating) {
                                var infoEl = epCards[j].querySelector('.moonfin-episode-info');
                                if (infoEl) {
                                    infoEl.insertAdjacentHTML('beforeend', Tmdb.buildCompactRatingHtml(tmdbRating));
                                }
                            }
                            break;
                        }
                    }
                }
            });
        });
    },

    handleAction: function(action, item) {
        switch (action) {
            case 'play':
                this.hide(true);
                var resumeTicks = (item.UserData && item.UserData.PlaybackPositionTicks) ? item.UserData.PlaybackPositionTicks : 0;
                this.playItem(item.Id, resumeTicks, this._selectedAudioIndex, this._selectedSubtitleIndex, this._selectedMediaSourceId);
                break;

            case 'restart':
                this.hide(true);
                this.playItem(item.Id, 0, this._selectedAudioIndex, this._selectedSubtitleIndex, this._selectedMediaSourceId);
                break;

            case 'version':
                this.showVersionPicker(item);
                break;

            case 'audio':
                this.showAudioPicker(item);
                break;

            case 'subtitle':
                this.showSubtitlePicker(item);
                break;

            case 'trailer':
                this.playTrailer(item);
                break;

            case 'shuffle':
                this.hide(true);
                this.shuffleItem(item.Id);
                break;

            case 'favorite':
                this.toggleFavorite(item);
                break;

            case 'played':
                this.togglePlayed(item);
                break;

            case 'series':
                Details.showDetails(item.SeriesId, 'Series');
                break;

            case 'more':
                this.showMoreMenu(item);
                break;
        }
    },


    // Where this person's Offline page is (Tentacle's address) and whether they
    // may download: {url, can_download}, asked once (the plugin asks Tentacle).
    _loadOffline: function() {
        var self = this;
        if (!this._offlinePromise) {
            this._offlinePromise = fetch(this.getServerUrl() + '/Tentacle/Offline', { headers: this.getAuthHeaders() })
                .then(function(r) { return r.ok ? r.json() : null; })
                .catch(function() { return null; })
                .then(function(info) { self._offline = info || { url: '', can_download: false }; return self._offline; });
        }
        return this._offlinePromise;
    },

    // The file name a download is saved under: a provider's title (.strm) is
    // saved as the video it is (its stream's extension), not as a .strm.
    _downloadName: function(item) {
        var name = (item.Path || item.Name || 'download').replace(/^.*[\\/]/, '');
        if (!this._isStrm(item)) return name;
        var src = (item.MediaSources && item.MediaSources[0]) || {};
        var ext = ((src.Path || '').split('?')[0].match(/\.([A-Za-z0-9]{2,5})$/) || [])[1] || '';
        ext = ext.toLowerCase();
        if (!ext || ext === 'strm') ext = ((src.Container || '').split(',')[0] || '').toLowerCase();
        if (!/^[a-z0-9]{2,5}$/.test(ext) || ext === 'strm') ext = 'mp4';
        return name.replace(/\.strm$/i, '') + '.' + ext;
    },

    showMoreMenu: function(item) {
        var self = this;

        this.closeMoreMenu();
        this._loadOffline().then(function() { self._showMoreMenu(item); });
    },

    _showMoreMenu: function(item) {
        var self = this;

        window.ApiClient.getCurrentUser().then(function(user) {
            // For Movie/Series: fetch Tentacle can_delete to control delete button visibility
            var tmdbId = item.ProviderIds && item.ProviderIds.Tmdb;
            if (tmdbId && (item.Type === 'Movie' || item.Type === 'Series')) {
                var mediaType = item.Type === 'Series' ? 'series' : 'movie';
                var serverUrl = self.getServerUrl();
                var headers = self.getAuthHeaders();
                fetch(serverUrl + '/TentacleDiscover/Detail/' + mediaType + '/' + tmdbId, { headers: headers })
                    .then(function(r) { return r.ok ? r.json() : null; })
                    .then(function(detail) {
                        self._buildMoreMenu(item, user, detail && detail.can_delete, detail && detail.can_report_wrong,
                            item.Type === 'Movie' && detail && detail.can_replace,
                            item.Type === 'Movie' && detail && detail.can_better_copy ? detail : null);
                    })
                    .catch(function() {
                        self._buildMoreMenu(item, user, false);
                    });
            } else if (item.Type === 'Episode' && item.SeriesId && !self._isStrm(item)) {
                // A downloaded episode: "Bad copy?" is decided by its show.
                window.ApiClient.getItem(window.ApiClient.getCurrentUserId(), item.SeriesId).then(function(series) {
                    var seriesTmdb = series && series.ProviderIds && series.ProviderIds.Tmdb;
                    if (!seriesTmdb) { self._buildMoreMenu(item, user, false); return; }
                    return fetch(self.getServerUrl() + '/TentacleDiscover/Detail/series/' + seriesTmdb, { headers: self.getAuthHeaders() })
                        .then(function(r) { return r.ok ? r.json() : null; })
                        .then(function(detail) {
                            item._tentacleSeriesTmdb = seriesTmdb;
                            self._buildMoreMenu(item, user, false, false, !!(detail && detail.can_replace));
                        });
                }).catch(function() {
                    self._buildMoreMenu(item, user, false);
                });
            } else {
                self._buildMoreMenu(item, user, false);
            }
        }).catch(function() {
            self._buildMoreMenu(item, null, false);
        });
    },

    // A Jellyfin app (iOS, Android, Media Player) that takes downloads itself.
    _appCanDownload: function() {
        return !!(window.NativeShell && typeof window.NativeShell.downloadFile === 'function');
    },

    _isStrm: function(item) {
        var path = item.Path || (item.MediaSources && item.MediaSources[0] && item.MediaSources[0].Path) || '';
        return /\.strm$/i.test(path);
    },

    _buildMoreMenu: function(item, user, tentacleCanDelete, tentacleCanReportWrong, tentacleCanReplace, tentacleBetterCopy) {
        var self = this;
        var policy = (user && user.Policy) || {};
        var isAdmin = policy.IsAdministrator || false;

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';

        var menuItems = [];

        // Add to Playlist — available for media items (has MediaType or IsFolder)
        if (item.MediaType || item.IsFolder) {
            menuItems.push({ id: 'addtoplaylist', name: 'Add to Playlist', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-120v-80h280v80H480Zm0-160v-80h280v80H480Zm0-160v-80h280v80H480ZM200-360v-240h80v240h-80Zm120-120v-120h80v120h-80Z"/></svg>' });
        }

        // Add to Collection — admin or user with EnableCollectionManagement, and item supports it
        var collectionInvalidTypes = ['Genre', 'MusicGenre', 'Studio', 'UserView', 'CollectionFolder', 'Audio', 'Program', 'Timer', 'SeriesTimer'];
        if ((isAdmin || policy.EnableCollectionManagement) && !item.CollectionType && collectionInvalidTypes.indexOf(item.Type) === -1) {
            menuItems.push({ id: 'addtocollection', name: 'Add to Collection', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M260-160q-91 0-155.5-63T40-377q0-78 47-139t121-71q17-91 90-147t163-56q100 0 172.5 69T707-554q71 5 122 57t51 127q0 75-52.5 127.5T700-190H260Zm0-80h440q42 0 71-29t29-71q0-42-29-71t-71-29h-60v-80q0-66-47-113t-113-47q-57 0-100 34t-56 89l-8 33h-42q-58 2-98 42.5T136-377q0 58 41 97.5t83 39.5Zm220-160Z"/></svg>' });
        }

        // Instant Mix — only for music-type items
        if (item.MediaType === 'Audio' || item.Type === 'MusicAlbum' || item.Type === 'MusicArtist' || item.Type === 'MusicGenre') {
            menuItems.push({ id: 'instantmix', name: 'Instant Mix', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M400-120q-66 0-113-47t-47-113q0-66 47-113t113-47q23 0 42.5 5.5T480-418v-422h240v160H560v400q0 66-47 113t-113 47Z"/></svg>' });
        }

        // Media Info — only if MediaSources exist
        if (item.MediaSources) {
            menuItems.push({ id: 'mediainfo', name: 'Media Info', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M440-280h80v-240h-80v240Zm40-320q17 0 28.5-11.5T520-640q0-17-11.5-28.5T480-680q-17 0-28.5 11.5T440-640q0 17 11.5 28.5T480-600Zm0 520q-83 0-156-31.5T197-197q-54-54-85.5-127T80-480q0-83 31.5-156T197-763q54-54 127-85.5T480-880q83 0 156 31.5T763-763q54 54 85.5 127T880-480q0 83-31.5 156T763-197q-54 54-127 85.5T480-80Z"/></svg>' });
        }

        // Download — requires EnableContentDownloading permission and CanDownload on item.
        // A provider's title (.strm) downloads as its video too: the plugin's
        // Download hook (StrmDownloadFilter) sends the video, not the .strm text.
        // A recording still recording isn't offered: its file isn't finished (#877).
        var canDownload = policy.EnableContentDownloading && item.CanDownload && item.Status !== 'InProgress';
        if (canDownload) {
            menuItems.push({ id: 'download', name: 'Download', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-320 280-520l56-58 104 104v-326h80v326l104-104 56 58-200 200ZM240-160q-33 0-56.5-23.5T160-240v-120h80v120h480v-120h80v120q0 33-23.5 56.5T720-160H240Z"/></svg>' });
        }
        // Save offline — in a browser (Jellyfin's apps have their own
        // Downloads): keeps a movie or an episode, or every episode of a show
        // or a season, on Tentacle's Offline page, to watch with no internet.
        // Opens that page, which saves it.
        var offline = this._offline || {};
        var savable = (canDownload && item.MediaType === 'Video' && (item.Type === 'Movie' || item.Type === 'Episode')) ||
            (policy.EnableContentDownloading && (item.Type === 'Series' || item.Type === 'Season'));
        if (savable && !this._appCanDownload() && offline.url && offline.can_download) {
            menuItems.push({ id: 'saveoffline', name: 'Save offline', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-80q-83 0-156-31.5T197-197q-54-54-85.5-127T80-480q0-83 31.5-156T197-763q54-54 127-85.5T480-880q83 0 156 31.5T763-763q54 54 85.5 127T880-480q0 83-31.5 156T763-197q-54 54-127 85.5T480-80Zm-40-260 220-220-56-56-124 124v-268h-80v268L276-616l-56 56 220 220Z"/></svg>' });
        }

        // Delete — only for downloaded content (Tentacle-controlled permission)
        if (tentacleCanDelete) {
            menuItems.push({ id: 'delete', name: 'Delete', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M280-120q-33 0-56.5-23.5T200-200v-520h-40v-80h200v-40h240v40h200v80h-40v520q0 33-23.5 56.5T680-120H280Zm400-600H280v520h400v-520ZM360-280h80v-360h-80v360Zm160 0h80v-360h-80v360ZM280-720v520-520Z"/></svg>', className: 'moonfin-more-item-danger' });
        }

        // Bad copy — a downloaded movie or episode (admin or requester): blocklist
        // the release it came from, delete the file, search for another.
        if (tentacleCanReplace) {
            menuItems.push({ id: 'badcopy', name: 'Bad copy? Get another one', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-160q-134 0-227-93t-93-227q0-134 93-227t227-93q69 0 132 28.5T720-690v-110h80v280H520v-80h168q-32-56-87.5-88T480-720q-100 0-170 70t-70 170q0 100 70 170t170 70q77 0 139-44t87-116h84q-28 106-114 173t-196 67Z"/></svg>' });
        }

        // Get a better copy (#906) — a film that plays from a provider stream and
        // has no download: download it at a quality picked from Radarr's list; the
        // download then replaces the stream and stays. A request like any other.
        if (tentacleBetterCopy) {
            this._betterCopyDetail = tentacleBetterCopy;
            menuItems.push({ id: 'bettercopy', name: 'Get a better copy', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-320 280-520l56-58 104 104v-326h80v326l104-104 56 58-200 200ZM240-160q-33 0-56.5-23.5T160-240v-120h80v120h480v-120h80v120q0 33-23.5 56.5T720-160H240Z"/></svg>' });
        }

        // Wrong movie — admin, IPTV (VOD) movie: the provider's stream is a different
        // film than its label. Blocks the stream and removes this copy.
        if (tentacleCanReportWrong) {
            menuItems.push({ id: 'wrongmovie', name: 'Wrong movie? Fix it', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="m40-120 440-760 440 760H40Zm138-80h604L480-720 178-200Zm302-40q17 0 28.5-11.5T520-280q0-17-11.5-28.5T480-320q-17 0-28.5 11.5T440-280q0 17 11.5 28.5T480-240Zm-40-120h80v-200h-80v200Z"/></svg>', className: 'moonfin-more-item-danger' });
        }

        var hasAdminItems = false;

        // Edit Metadata — admin only
        if (isAdmin && item.Type !== 'Program' && item.Type !== 'Timer' && item.Type !== 'SeriesTimer') {
            hasAdminItems = true;
            menuItems.push({ id: 'editmetadata', name: 'Edit Metadata', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M200-200h57l391-391-57-57-391 391v57Zm-80 80v-170l528-527q12-11 26.5-17t30.5-6q16 0 31 6t26 18l55 56q12 11 17.5 26t5.5 30q0 16-5.5 30.5T817-647L290-120H120Zm640-584-56-56 56 56Zm-141 85-28-29 57 57-29-28Z"/></svg>' });
        }

        // Edit Images — admin only
        if (isAdmin && item.Type !== 'Timer' && item.Type !== 'SeriesTimer') {
            hasAdminItems = true;
            menuItems.push({ id: 'editimages', name: 'Edit Images', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M200-120q-33 0-56.5-23.5T120-200v-560q0-33 23.5-56.5T200-840h560q33 0 56.5 23.5T840-760v560q0 33-23.5 56.5T760-120H200Zm0-80h560v-560H200v560Zm40-80h480L570-480 450-320l-90-120-120 160Zm-40 80v-560 560Z"/></svg>' });
        }

        // Edit Subtitles — admin or EnableSubtitleManagement, and Video media type
        if ((isAdmin || policy.EnableSubtitleManagement) && item.MediaType === 'Video') {
            hasAdminItems = true;
            menuItems.push({ id: 'editsubtitles', name: 'Edit Subtitles', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M200-160q-33 0-56.5-23.5T120-240v-480q0-33 23.5-56.5T200-800h560q33 0 56.5 23.5T840-720v480q0 33-23.5 56.5T760-160H200Zm0-80h560v-480H200v480Zm80-120h120v-80H280v80Zm200 0h200v-80H480v80ZM280-480h200v-80H280v80Zm280 0h120v-80H560v80Z"/></svg>' });
        }

        // Identify — admin only, specific item types
        var identifyTypes = ['Movie', 'Trailer', 'Series', 'BoxSet', 'Person', 'Book', 'MusicAlbum', 'MusicArtist', 'MusicVideo'];
        if (isAdmin && identifyTypes.indexOf(item.Type) !== -1) {
            hasAdminItems = true;
            menuItems.push({ id: 'identify', name: 'Identify', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M784-120 532-372q-30 24-69 38t-83 14q-109 0-184.5-75.5T120-580q0-109 75.5-184.5T380-840q109 0 184.5 75.5T640-580q0 44-14 83t-38 69l252 252-56 56ZM380-400q75 0 127.5-52.5T560-580q0-75-52.5-127.5T380-760q-75 0-127.5 52.5T200-580q0 75 52.5 127.5T380-400Z"/></svg>' });
        }

        // Refresh Metadata — admin only
        if (isAdmin) {
            hasAdminItems = true;
            menuItems.push({ id: 'refresh', name: 'Refresh Metadata', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M480-160q-134 0-227-93t-93-227q0-134 93-227t227-93q69 0 132 28.5T720-690v-110h80v280H520v-80h168q-32-56-87.5-88T480-720q-100 0-170 70t-70 170q0 100 70 170t170 70q77 0 139-44t87-116h84q-28 106-114 173t-196 67Z"/></svg>' });
        }

        // Open in Jellyfin — always available
        menuItems.push({ id: 'opennative', name: 'Open in Jellyfin', icon: '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M200-120q-33 0-56.5-23.5T120-200v-560q0-33 23.5-56.5T200-840h280v80H200v560h560v-280h80v280q0 33-23.5 56.5T760-120H200Zm188-212-56-56 372-372H560v-80h280v280h-80v-144L388-332Z"/></svg>' });

        var menuHtml = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">' + this.esc(item.Name || 'Options') + '</h3>' +
            '<div class="moonfin-more-items">';

        for (var i = 0; i < menuItems.length; i++) {
            menuHtml += '<button class="moonfin-more-item moonfin-focusable' + (menuItems[i].className ? ' ' + menuItems[i].className : '') + '" data-more-action="' + menuItems[i].id + '" tabindex="0">' +
                '<span class="moonfin-more-item-icon">' + menuItems[i].icon + '</span>' +
                '<span class="moonfin-more-item-text">' + menuItems[i].name + '</span>' +
            '</button>';
        }

        menuHtml += '</div></div>';
        overlay.innerHTML = menuHtml;

        overlay.addEventListener('click', function(e) {
            if (e.target === overlay) self.closeMoreMenu();
        });

        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault();
                e.stopPropagation();
                self.closeMoreMenu();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);

        var buttons = overlay.querySelectorAll('[data-more-action]');
        for (var j = 0; j < buttons.length; j++) {
            (function(btn) {
                btn.addEventListener('click', function() {
                    var actionId = btn.getAttribute('data-more-action');
                    self.handleMoreAction(actionId, item);
                });
            })(buttons[j]);
        }

        document.body.appendChild(overlay);
        setTimeout(function() {
            var first = overlay.querySelector('.moonfin-more-item');
            if (first) first.focus();
        }, 50);
    },

    closeMoreMenu: function() {
        var existing = document.querySelector('.moonfin-more-overlay');
        if (existing) {
            if (existing._escHandler) {
                document.removeEventListener('keydown', existing._escHandler, true);
            }
            existing.remove();
        }
    },

    handleMoreAction: function(actionId, item) {
        var self = this;
        var api = window.ApiClient;
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        this.closeMoreMenu();

        switch (actionId) {
            case 'addtoplaylist':
                this.showPlaylistPicker(item);
                break;

            case 'addtocollection':
                this.showCollectionPicker(item);
                break;

            case 'mediainfo':
                this.showMediaInfo(item);
                break;

            case 'refresh':
                fetch(serverUrl + '/Items/' + item.Id + '/Refresh', {
                    method: 'POST',
                    headers: headers,
                    body: JSON.stringify({
                        Recursive: true,
                        MetadataRefreshMode: 'Default',
                        ImageRefreshMode: 'Default',
                        ReplaceAllMetadata: false,
                        ReplaceAllImages: false
                    })
                }).then(function() {
                    console.log('[Moonfin] Details: Metadata refresh queued');
                    self.showToast('Metadata refresh queued');
                }).catch(function(err) {
                    console.error('[Moonfin] Details: Failed to refresh metadata', err);
                });
                break;

            case 'instantmix':
                this.hide(true);
                var instantMixUrl = serverUrl + '/Items/' + item.Id + '/InstantMix?UserId=' + api.getCurrentUserId() + '&Limit=50';
                fetch(instantMixUrl, { headers: headers }).then(function(resp) {
                    return resp.json();
                }).then(function(result) {
                    var mixIds = (result.Items || []).map(function(i) { return i.Id; });
                    if (mixIds.length > 0) self.playItem(mixIds[0], 0);
                }).catch(function(err) {
                    console.error('[Moonfin] Details: Instant mix failed', err);
                });
                break;

            case 'download':
                var downloadUrl = serverUrl + '/Items/' + item.Id + '/Download?ApiKey=' + encodeURIComponent(api.accessToken());
                // In Jellyfin's phone apps a link to a file opens in the page itself
                // (a black page with no way back): hand it to the app's own download
                // queue, as Jellyfin web's Download does (#877).
                if (this._appCanDownload()) {
                    window.NativeShell.downloadFile({
                        url: downloadUrl,
                        item: item,
                        itemId: item.Id,
                        serverId: item.ServerId || (api.serverId && api.serverId()),
                        title: item.Name,
                        filename: this._downloadName(item)
                    });
                    break;
                }
                var a = document.createElement('a');
                a.href = downloadUrl;
                a.download = this._downloadName(item);
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                break;

            case 'saveoffline':
                this.hide(true);
                var off = (this._offline && this._offline.url) || '';
                if (off) window.open(off + '/save-' + String(item.Id).replace(/-/g, ''), '_blank', 'noopener');
                break;

            case 'editmetadata':
                self.hide(true);
                window.location.hash = '#/details?id=' + item.Id;
                break;

            case 'editimages':
                self.hide(true);
                window.location.hash = '#/details?id=' + item.Id;
                break;

            case 'editsubtitles':
                self.hide(true);
                window.location.hash = '#/details?id=' + item.Id;
                break;

            case 'identify':
                self.hide(true);
                window.location.hash = '#/details?id=' + item.Id;
                break;

            case 'opennative':
                this.hide(true);
                window.location.hash = '#/details?id=' + item.Id;
                break;

            case 'delete':
                self.confirmDelete(item);
                break;
            case 'wrongmovie':
                self.showFixMatch(item);
                break;
            case 'badcopy':
                self.confirmReplace(item);
                break;
            case 'bettercopy':
                self.showBetterCopy(item, self._betterCopyDetail || {});
                break;
        }
    },

    // "This plays a different film" — find which film it really is (Tentacle
    // ranks candidates by the stream's real length), and move it there. Removing
    // the copy is the fallback when it is none of them.
    showFixMatch: function(item) {
        var self = this;
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        var tmdbId = item.ProviderIds && item.ProviderIds.Tmdb;
        if (!tmdbId) return;
        var uid = (window.ApiClient && window.ApiClient.getCurrentUserId) ? window.ApiClient.getCurrentUserId() : '';
        var withUser = function(url) { return url + (url.indexOf('?') === -1 ? '?' : '&') + 'userId=' + encodeURIComponent(uid); };

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';
        overlay.innerHTML = '<div class="moonfin-more-menu tfm-panel">' +
            '<h3 class="moonfin-more-title">Which movie is this really?</h3>' +
            '<p class="tfm-intro">Your IPTV provider labelled this stream <strong>' + this.esc(item.Name || '') + '</strong>, ' +
                'but it plays something else. <span class="tfm-actual"></span></p>' +
            '<div class="tfm-frames-wrap">' +
                '<button class="moonfin-more-item moonfin-focusable tfm-show-frames" tabindex="0"><span class="moonfin-more-item-text">Not sure? Show pictures from the stream</span></button>' +
                '<div class="tfm-frames"></div>' +
            '</div>' +
            '<div class="tfm-search"><input class="tfm-q" type="text" placeholder="Search for the right title" />' +
                '<button class="moonfin-more-item moonfin-focusable tfm-go" tabindex="0"><span class="moonfin-more-item-text">Search</span></button></div>' +
            '<div class="tfm-list"><div class="tfm-note">Looking for likely matches…</div></div>' +
            '<div class="tfm-status"></div>' +
            '<div class="tfm-footer">' +
                '<button class="moonfin-more-item moonfin-focusable moonfin-more-item-danger tfm-remove" tabindex="0"><span class="moonfin-more-item-text">None of these — remove it</span></button>' +
                '<button class="moonfin-more-item moonfin-focusable tfm-cancel" tabindex="0"><span class="moonfin-more-item-text">Not sure — leave it for now</span></button>' +
            '</div>' +
        '</div>';

        var close = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };
        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault(); e.stopPropagation(); close();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);
        overlay.addEventListener('click', function(e) { if (e.target === overlay) close(); });
        overlay.querySelector('.tfm-cancel').addEventListener('click', close);

        var list = overlay.querySelector('.tfm-list');
        var status = overlay.querySelector('.tfm-status');
        var say = function(text, ok) { status.textContent = text || ''; status.style.color = ok ? '#50be82' : '#f87171'; };
        var busy = false;

        var render = function(data) {
            var actual = data && data.actual_minutes;
            var langs = ((data && data.audio_languages) || []).map(function(l) { return l.name; });
            var clues = [];
            if (actual) clues.push('it plays ' + actual + ' minutes');
            if (langs.length === 1) clues.push('its audio is ' + langs[0]);
            overlay.querySelector('.tfm-actual').textContent = clues.length
                ? 'Clues: ' + clues.join(', ') + ' — films that fit are listed first.'
                : 'Pick the film it really is, or search for it.';
            var cands = (data && data.candidates) || [];
            if (!cands.length) {
                list.innerHTML = '<div class="tfm-note">No matches found — try searching for the title you saw.</div>';
                return;
            }
            list.innerHTML = cands.map(function(c, i) {
                var poster = c.poster_path ? '<img src="https://image.tmdb.org/t/p/w92' + self.escAttr(c.poster_path) + '" loading="lazy">' : '<div class="tfm-noposter"></div>';
                var meta = [c.year, c.runtime ? c.runtime + ' min' : '', c.language_name || ''].filter(Boolean).join(' · ');
                return '<button class="moonfin-focusable tfm-cand" data-idx="' + i + '" tabindex="0">' + poster +
                    '<span class="tfm-cand-text"><span class="tfm-cand-title">' + self.esc(c.title) + '</span>' +
                    '<span class="tfm-cand-meta">' + self.esc(meta) +
                    (c.runtime_matches ? ' <span class="tfm-badge">same length</span>' : '') +
                    (c.language_matches ? ' <span class="tfm-badge">same language</span>' : '') +
                    (c.in_library ? ' <span class="tfm-badge tfm-badge-lib">already in library</span>' : '') + '</span>' +
                    (c.overview ? '<span class="tfm-cand-ov">' + self.esc(c.overview) + '</span>' : '') +
                    '</span></button>';
            }).join('');
            Array.prototype.forEach.call(list.querySelectorAll('.tfm-cand'), function(btn) {
                btn.addEventListener('click', function() {
                    if (busy) return;
                    var c = cands[parseInt(btn.getAttribute('data-idx'), 10)];
                    busy = true;
                    say('Fixing…', true);
                    fetch(withUser(serverUrl + '/TentacleDiscover/FixMatch/movie/' + tmdbId), {
                        method: 'POST',
                        headers: Object.assign({ 'Content-Type': 'application/json' }, headers),
                        body: JSON.stringify({ tmdb_id: c.tmdb_id })
                    }).then(function(resp) {
                        return resp.json().catch(function() { return {}; }).then(function(body) {
                            busy = false;
                            if (resp.ok) {
                                close();
                                self.showToast((body && body.message) || 'Fixed');
                                self.hide();
                            } else {
                                say((body && body.detail) || ('Failed (HTTP ' + resp.status + ')'), false);
                            }
                        });
                    }).catch(function() { busy = false; say("Can't reach the server right now", false); });
                });
            });
            var first = list.querySelector('.tfm-cand');
            if (first) first.focus();
        };

        var load = function(q) {
            list.innerHTML = '<div class="tfm-note">' + (q ? 'Searching…' : 'Looking for likely matches…') + '</div>';
            var url = serverUrl + '/TentacleDiscover/FixMatch/movie/' + tmdbId + '/Suggestions' + (q ? '?q=' + encodeURIComponent(q) : '');
            fetch(withUser(url), { headers: headers })
                .then(function(r) { return r.json().then(function(b) { return { ok: r.ok, b: b }; }); })
                .then(function(res) {
                    if (!res.ok) { list.innerHTML = '<div class="tfm-note">' + self.esc((res.b && res.b.detail) || 'Could not load suggestions') + '</div>'; return; }
                    render(res.b);
                })
                .catch(function() { list.innerHTML = '<div class="tfm-note">Can\'t reach the server right now</div>'; });
        };
        // Stills from the stream: fetched only when asked (it opens a provider connection).
        var framesBtn = overlay.querySelector('.tfm-show-frames');
        var framesBox = overlay.querySelector('.tfm-frames');
        framesBtn.addEventListener('click', function() {
            if (framesBtn.disabled) return;
            framesBtn.disabled = true;
            framesBtn.style.display = 'none';
            framesBox.innerHTML = '<div class="tfm-note">Grabbing pictures from the stream… (can take a few seconds)</div>';
            fetch(withUser(serverUrl + '/TentacleDiscover/FixMatch/movie/' + tmdbId + '/Frames'), { headers: headers })
                .then(function(r) { return r.json().catch(function() { return {}; }).then(function(b) { return { ok: r.ok, b: b }; }); })
                .then(function(res) {
                    var frames = (res.ok && res.b && res.b.frames) || [];
                    if (!frames.length) {
                        framesBox.innerHTML = '<div class="tfm-note">' + self.esc((res.b && res.b.detail) || 'Could not grab pictures from the stream') + '</div>';
                        framesBtn.disabled = false;
                        framesBtn.style.display = '';
                        return;
                    }
                    framesBox.innerHTML = frames.map(function(f) {
                        return '<figure class="tfm-frame"><img src="' + f.image + '" alt=""><figcaption>' + f.at_minutes + ' min</figcaption></figure>';
                    }).join('');
                })
                .catch(function() {
                    framesBox.innerHTML = '<div class="tfm-note">Can\'t reach the server right now</div>';
                    framesBtn.disabled = false;
                    framesBtn.style.display = '';
                });
        });

        var input = overlay.querySelector('.tfm-q');
        overlay.querySelector('.tfm-go').addEventListener('click', function() { load(input.value.trim()); });
        input.addEventListener('keydown', function(e) { if (e.key === 'Enter') { e.preventDefault(); load(input.value.trim()); } });

        // Fallback: it is none of these → remove the copy and block the stream.
        var removeBtn = overlay.querySelector('.tfm-remove');
        var armed = false;
        removeBtn.addEventListener('click', function() {
            if (busy) return;
            if (!armed) {
                armed = true;
                removeBtn.querySelector('.moonfin-more-item-text').textContent = 'Click again: remove this copy and block the stream';
                setTimeout(function() { armed = false; removeBtn.querySelector('.moonfin-more-item-text').textContent = 'None of these — remove it'; }, 5000);
                return;
            }
            busy = true;
            say('Removing…', true);
            fetch(withUser(serverUrl + '/TentacleDiscover/WrongMatch/movie/' + tmdbId), { method: 'POST', headers: headers })
                .then(function(resp) {
                    return resp.json().catch(function() { return {}; }).then(function(body) {
                        busy = false;
                        if (resp.ok) { close(); self.showToast((body && body.message) || 'Removed'); self.hide(); }
                        else say((body && body.detail) || ('Failed (HTTP ' + resp.status + ')'), false);
                    });
                })
                .catch(function() { busy = false; say("Can't reach the server right now", false); });
        });

        document.body.appendChild(overlay);
        load('');
    },

    // What Jellyfin already knows about the stream, without opening it:
    // "1080p · 3.5 Mbps", or null when nobody has played it yet.
    _streamQuality: function(item) {
        var src = item.MediaSources && item.MediaSources[0];
        var streams = (src && src.MediaStreams) || item.MediaStreams || [];
        var video = null;
        for (var i = 0; i < streams.length; i++) { if (streams[i].Type === 'Video') { video = streams[i]; break; } }
        if (!video || !video.Width) return null;
        var w = video.Width, h = video.Height || 0;
        var res = (w >= 3200 || h >= 1800) ? '2160p' : (w >= 1800 || h >= 1000) ? '1080p' : (w >= 1200 || h >= 700) ? '720p' : (h ? h + 'p' : 'SD');
        var bps = video.BitRate || (src && src.Bitrate) || 0;
        return res + (bps ? ' \u00b7 ' + (bps / 1e6).toFixed(1) + ' Mbps' : '');
    },

    showBetterCopy: function(item, detail) {
        var self = this;
        var tmdbId = item.ProviderIds && item.ProviderIds.Tmdb;
        if (!tmdbId) return;
        var uid = (window.ApiClient && window.ApiClient.getCurrentUserId) ? window.ApiClient.getCurrentUserId() : '';
        var ask = detail.request_mode === 'ask';
        var quality = this._streamQuality(item);
        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';
        overlay.innerHTML = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">Get a better copy</h3>' +
            '<p style="color:rgba(255,255,255,0.75);margin:0 0 14px;text-align:center;line-height:1.5"><strong>' + this.esc(item.Name || 'This film') + '</strong> plays from the provider\u2019s stream' +
                (quality ? ' (' + this.esc(quality) + ')' : ' (its quality isn\u2019t known until someone plays it)') + '.<br>' +
                '<span style="font-size:13px;color:rgba(255,255,255,0.55)">A download is searched for at the quality you pick. The stream keeps playing until it\u2019s in; then the download takes its place, with your progress, and is kept.' +
                (ask ? ' Your request waits for ' + this.esc(detail.approver || 'an admin') + ' first.' : '') + '</span></p>' +
            '<label style="display:block;font-size:12px;color:rgba(255,255,255,.6);margin:0 0 4px">Quality</label>' +
            '<select class="tbc-profile" style="width:100%;margin:0 0 18px;padding:8px;background:#222;color:#fff;border:1px solid rgba(255,255,255,.2);border-radius:6px"><option value="">Loading\u2026</option></select>' +
            '<div style="display:flex;gap:12px;justify-content:center">' +
                '<button class="moonfin-more-item moonfin-focusable tbc-cancel" tabindex="0"><span class="moonfin-more-item-text">Cancel</span></button>' +
                '<button class="moonfin-more-item moonfin-focusable tbc-go" tabindex="0"><span class="moonfin-more-item-text">' + (ask ? 'Request it' : 'Get it') + '</span></button>' +
            '</div>' +
        '</div>';
        var close = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };
        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault(); e.stopPropagation(); close();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);
        overlay.addEventListener('click', function(e) { if (e.target === overlay) close(); });
        overlay.querySelector('.tbc-cancel').addEventListener('click', close);
        var sel = overlay.querySelector('.tbc-profile');
        fetch(self.getServerUrl() + '/TentacleDiscover/RadarrProfiles?userId=' + encodeURIComponent(uid), { headers: self.getAuthHeaders() })
            .then(function(r) { return r.ok ? r.json() : []; })
            .then(function(profiles) {
                profiles = Array.isArray(profiles) ? profiles : [];
                var def = null, html = '';
                for (var i = 0; i < profiles.length; i++) { if (profiles[i].is_default) { def = profiles[i]; break; } }
                html = '<option value="">' + (def ? 'Default \u2014 ' + self.esc(def.name) : 'Default') + '</option>';
                for (var j = 0; j < profiles.length; j++) {
                    if (profiles[j].is_default) continue;
                    html += '<option value="' + self.esc(String(profiles[j].id)) + '">' + self.esc(profiles[j].name) + '</option>';
                }
                sel.innerHTML = html;
            })
            .catch(function() { sel.innerHTML = '<option value="">Default</option>'; });
        var go = overlay.querySelector('.tbc-go');
        go.addEventListener('click', function() {
            if (go.disabled) return;
            go.disabled = true;
            go.querySelector('.moonfin-more-item-text').textContent = 'Working\u2026';
            var body = { tmdb_ids: [parseInt(tmdbId, 10)], better_copy: true };
            if (sel.value) body.quality_profile_override = parseInt(sel.value, 10);
            fetch(self.getServerUrl() + '/TentacleDiscover/AddToRadarr?userId=' + encodeURIComponent(uid), {
                method: 'POST',
                headers: Object.assign({ 'Content-Type': 'application/json' }, self.getAuthHeaders()),
                body: JSON.stringify(body)
            }).then(function(resp) {
                return resp.json().catch(function() { return {}; }).then(function(out) {
                    close();
                    if (!resp.ok) { self.showToast((out && out.detail) || ('Failed (HTTP ' + resp.status + ')')); return; }
                    if (out.pending) { self.showToast(out.detail || 'Request sent'); return; }
                    if (out.added || out.already_exists) { self.showToast('Looking for a better copy. The stream plays until it\u2019s in.'); return; }
                    self.showToast(out.detail || 'Radarr didn\u2019t take it');
                });
            }).catch(function() { close(); self.showToast("Can't reach the server right now"); });
        });
        document.body.appendChild(overlay);
        setTimeout(function() { sel.focus(); }, 50);
    },

    confirmReplace: function(item) {
        var self = this;
        var isEpisode = item.Type === 'Episode';
        var tmdbId = isEpisode ? item._tentacleSeriesTmdb : (item.ProviderIds && item.ProviderIds.Tmdb);
        if (!tmdbId) return;
        var label = isEpisode
            ? (item.SeriesName || '') + ' S' + String(item.ParentIndexNumber || 0).padStart(2, '0') + 'E' + String(item.IndexNumber || 0).padStart(2, '0')
            : (item.Name || 'this movie');

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';
        overlay.innerHTML = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">Get another copy?</h3>' +
            '<p style="color:rgba(255,255,255,0.75);margin:0 0 20px;text-align:center;line-height:1.5">For a bad copy of <strong>' + this.esc(label) + '</strong>: ' +
                'wrong language, burned-in subtitles, broken audio or a fake.<br>' +
                '<span style="font-size:13px;color:rgba(255,255,255,0.55)">The current file is deleted, the release it came from is blocked so it isn\u2019t downloaded again, and a different one is searched for.</span></p>' +
            '<div style="display:flex;gap:12px;justify-content:center">' +
                '<button class="moonfin-more-item moonfin-focusable tbc-cancel" tabindex="0"><span class="moonfin-more-item-text">Cancel</span></button>' +
                '<button class="moonfin-more-item moonfin-focusable moonfin-more-item-danger tbc-go" tabindex="0"><span class="moonfin-more-item-text">Get another copy</span></button>' +
            '</div>' +
        '</div>';
        var close = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };
        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault(); e.stopPropagation(); close();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);
        overlay.addEventListener('click', function(e) { if (e.target === overlay) close(); });
        overlay.querySelector('.tbc-cancel').addEventListener('click', close);
        var go = overlay.querySelector('.tbc-go');
        go.addEventListener('click', function() {
            if (go.disabled) return;
            go.disabled = true;
            go.querySelector('.moonfin-more-item-text').textContent = 'Working\u2026';
            var uid = (window.ApiClient && window.ApiClient.getCurrentUserId) ? window.ApiClient.getCurrentUserId() : '';
            fetch(self.getServerUrl() + '/TentacleDiscover/ReplaceCopy/' + (isEpisode ? 'series' : 'movie') + '/' + tmdbId + '?userId=' + encodeURIComponent(uid), {
                method: 'POST',
                headers: Object.assign({ 'Content-Type': 'application/json' }, self.getAuthHeaders()),
                body: JSON.stringify(isEpisode ? { season_number: item.ParentIndexNumber, episode_number: item.IndexNumber } : {})
            }).then(function(resp) {
                return resp.json().catch(function() { return {}; }).then(function(body) {
                    close();
                    if (resp.ok) {
                        self.showToast((body && body.message) || 'Getting another copy');
                        self.hide();
                    } else {
                        self.showToast((body && body.detail) || ('Failed (HTTP ' + resp.status + ')'));
                    }
                });
            }).catch(function() { close(); self.showToast("Can't reach the server right now"); });
        });
        document.body.appendChild(overlay);
        setTimeout(function() { overlay.querySelector('.tbc-cancel').focus(); }, 50);
    },

    confirmDelete: function(item) {
        var self = this;
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';
        overlay.innerHTML = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">Delete</h3>' +
            '<p style="color:rgba(255,255,255,0.7);margin:0 0 20px;text-align:center">Are you sure you want to delete<br><strong>' + this.esc(item.Name || 'this item') + '</strong>?<br><span style="color:#ff6b6b;font-size:13px">This action cannot be undone.</span></p>' +
            '<div style="display:flex;gap:12px;justify-content:center">' +
                '<button class="moonfin-more-item moonfin-focusable moonfin-delete-cancel" tabindex="0"><span class="moonfin-more-item-text">Cancel</span></button>' +
                '<button class="moonfin-more-item moonfin-focusable moonfin-more-item-danger moonfin-delete-confirm" tabindex="0"><span class="moonfin-more-item-text">Delete</span></button>' +
            '</div>' +
        '</div>';

        var closeOverlay = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };

        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault();
                e.stopPropagation();
                closeOverlay();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);
        overlay.addEventListener('click', function(e) { if (e.target === overlay) closeOverlay(); });

        overlay.querySelector('.moonfin-delete-cancel').addEventListener('click', closeOverlay);
        overlay.querySelector('.moonfin-delete-confirm').addEventListener('click', function() {
            // Route delete through Tentacle for full cleanup (disk, DB, playlists)
            var tmdbId = item.ProviderIds && item.ProviderIds.Tmdb;
            var mediaType = item.Type === 'Series' ? 'series' : 'movie';

            if (tmdbId) {
                // Route through Tentacle for full cleanup (disk, DB, playlists).
                // Do NOT silently fall back to a raw Jellyfin item delete — that
                // bypasses Tentacle cleanup. Surface errors to the user instead.
                var deleteUrl = serverUrl + '/TentacleDiscover/LibraryItem/' + mediaType + '/' + tmdbId;
                var params = [];
                if (item.Id) params.push('jellyfinItemId=' + encodeURIComponent(item.Id));
                var currentUserId = (window.ApiClient && window.ApiClient.getCurrentUserId) ? window.ApiClient.getCurrentUserId() : null;
                if (currentUserId) params.push('userId=' + encodeURIComponent(currentUserId));
                if (params.length) deleteUrl += '?' + params.join('&');
                fetch(deleteUrl, {
                    method: 'DELETE',
                    headers: headers
                }).then(function(resp) {
                    if (resp.ok) {
                        self.showToast('Deleted successfully');
                        self.hide();
                    } else if (resp.status === 403) {
                        self.showToast('Permission denied — you can only delete content you downloaded');
                    } else {
                        self.showToast('Failed to delete - check permissions');
                    }
                    closeOverlay();
                }).catch(function(err) {
                    console.error('[Moonfin] Details: Tentacle delete failed', err);
                    self.showToast('Delete failed');
                    closeOverlay();
                });
            } else {
                // No TMDB ID — direct Jellyfin delete (non-Tentacle content)
                fetch(serverUrl + '/Items/' + item.Id, {
                    method: 'DELETE',
                    headers: headers
                }).then(function(resp) {
                    if (resp.ok) {
                        self.showToast('Deleted successfully');
                        self.hide();
                    } else {
                        self.showToast('Failed to delete - check permissions');
                    }
                    closeOverlay();
                }).catch(function(err) {
                    console.error('[Moonfin] Details: Delete failed', err);
                    self.showToast('Delete failed');
                    closeOverlay();
                });
            }
        });

        document.body.appendChild(overlay);
        setTimeout(function() { overlay.querySelector('.moonfin-delete-cancel').focus(); }, 50);
    },

    showToast: function(message) {
        var toast = document.createElement('div');
        toast.className = 'moonfin-toast';
        toast.textContent = message;
        document.body.appendChild(toast);
        setTimeout(function() { toast.classList.add('visible'); }, 10);
        setTimeout(function() {
            toast.classList.remove('visible');
            setTimeout(function() { toast.remove(); }, 300);
        }, 2500);
    },

    _getSelectedMediaSource: function(item) {
        if (!item.MediaSources || !this._selectedMediaSourceId) return item.MediaSources ? item.MediaSources[0] : null;
        return item.MediaSources.find(function(s) { return s.Id === Details._selectedMediaSourceId; }) || item.MediaSources[0];
    },

    _getMediaStreams: function(item) {
        var source = this._getSelectedMediaSource(item);
        return source ? source.MediaStreams || item.MediaStreams || [] : item.MediaStreams || [];
    },

    showVersionPicker: function(item) {
        var self = this;
        if (!item.MediaSources || item.MediaSources.length < 2) return;

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';

        var menuHtml = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">Version</h3>' +
            '<div class="moonfin-more-items">';

        for (var i = 0; i < item.MediaSources.length; i++) {
            var src = item.MediaSources[i];
            var isSelected = src.Id === self._selectedMediaSourceId;
            menuHtml += '<button class="moonfin-more-item moonfin-focusable' + (isSelected ? ' active' : '') + '" data-source-id="' + src.Id + '" tabindex="0">' +
                '<span class="moonfin-more-item-icon"><svg viewBox="0 -960 960 960" fill="currentColor"><path d="M320-280h320v-80H320v80Zm0-160h320v-80H320v80ZM240-80q-33 0-56.5-23.5T160-160v-640q0-33 23.5-56.5T240-880h320l240 240v480q0 33-23.5 56.5T720-80H240Zm280-560v-160H240v640h480v-480H520ZM240-800v160-160 640-640Z"/></svg></span>' +
                '<span class="moonfin-more-item-text">' + self.esc(src.Name || ('Version ' + (i + 1))) + '</span>' +
            '</button>';
        }

        menuHtml += '</div></div>';
        overlay.innerHTML = menuHtml;

        var closeOverlay = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };

        overlay.addEventListener('click', function(e) { if (e.target === overlay) closeOverlay(); });
        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault(); e.stopPropagation(); closeOverlay();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);

        var btns = overlay.querySelectorAll('[data-source-id]');
        for (var j = 0; j < btns.length; j++) {
            (function(btn) {
                btn.addEventListener('click', function() {
                    var sourceId = btn.getAttribute('data-source-id');
                    self._selectedMediaSourceId = sourceId;

                    var versionBtn = self.container ? self.container.querySelector('[data-action="version"]') : null;
                    if (versionBtn) {
                        var label = versionBtn.querySelector('.moonfin-btn-label');
                        if (label) label.textContent = btn.querySelector('.moonfin-more-item-text').textContent;
                    }

                    var newSource = item.MediaSources.find(function(s) { return s.Id === sourceId; });
                    if (newSource) {
                        var streams = newSource.MediaStreams || [];
                        var audioTracks = streams.filter(function(s) { return s.Type === 'Audio'; });
                        var subtitleTracks = streams.filter(function(s) { return s.Type === 'Subtitle'; });

                        self._selectedAudioIndex = newSource.DefaultAudioStreamIndex != null ? newSource.DefaultAudioStreamIndex : null;
                        var audioBtn = self.container ? self.container.querySelector('[data-action="audio"]') : null;
                        if (audioBtn) {
                            if (audioTracks.length > 1) {
                                var audioTrack = audioTracks.find(function(t) { return t.Index === self._selectedAudioIndex; });
                                audioBtn.querySelector('.moonfin-btn-label').textContent = audioTrack ? (audioTrack.DisplayTitle || 'Audio') : 'Audio';
                                audioBtn.style.display = '';
                            } else {
                                audioBtn.style.display = 'none';
                                self._selectedAudioIndex = null;
                            }
                        }

                        self._selectedSubtitleIndex = newSource.DefaultSubtitleStreamIndex != null ? newSource.DefaultSubtitleStreamIndex : -1;
                        var subBtn = self.container ? self.container.querySelector('[data-action="subtitle"]') : null;
                        if (subBtn) {
                            if (subtitleTracks.length > 0) {
                                if (self._selectedSubtitleIndex === -1) {
                                    subBtn.querySelector('.moonfin-btn-label').textContent = 'Off';
                                } else {
                                    var subTrack = subtitleTracks.find(function(t) { return t.Index === self._selectedSubtitleIndex; });
                                    subBtn.querySelector('.moonfin-btn-label').textContent = subTrack ? (subTrack.DisplayTitle || 'Subtitles') : 'Subtitles';
                                }
                                subBtn.style.display = '';
                            } else {
                                subBtn.style.display = 'none';
                                self._selectedSubtitleIndex = -1;
                            }
                        }
                    }

                    closeOverlay();
                });
            })(btns[j]);
        }

        document.body.appendChild(overlay);
        setTimeout(function() {
            var first = overlay.querySelector('.moonfin-more-item');
            if (first) first.focus();
        }, 50);
    },

    showAudioPicker: function(item) {
        var self = this;
        var audioTracks = this._getMediaStreams(item).filter(function(s) { return s.Type === 'Audio'; });
        if (audioTracks.length < 2) return;

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';

        var menuHtml = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">Audio</h3>' +
            '<div class="moonfin-more-items">';

        for (var i = 0; i < audioTracks.length; i++) {
            var isSelected = audioTracks[i].Index === self._selectedAudioIndex;
            menuHtml += '<button class="moonfin-more-item moonfin-focusable' + (isSelected ? ' active' : '') + '" data-audio-index="' + audioTracks[i].Index + '" tabindex="0">' +
                '<span class="moonfin-more-item-icon"><svg viewBox="0 -960 960 960" fill="currentColor"><path d="M400-120q-66 0-113-47t-47-113q0-66 47-113t113-47q23 0 42.5 5.5T480-418v-422h240v160H560v400q0 66-47 113t-113 47Z"/></svg></span>' +
                '<span class="moonfin-more-item-text">' + self.esc(audioTracks[i].DisplayTitle || ('Audio ' + (i + 1))) + '</span>' +
            '</button>';
        }

        menuHtml += '</div></div>';
        overlay.innerHTML = menuHtml;

        var closeOverlay = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };

        overlay.addEventListener('click', function(e) { if (e.target === overlay) closeOverlay(); });
        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault(); e.stopPropagation(); closeOverlay();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);

        var btns = overlay.querySelectorAll('[data-audio-index]');
        for (var j = 0; j < btns.length; j++) {
            (function(btn) {
                btn.addEventListener('click', function() {
                    self._selectedAudioIndex = parseInt(btn.getAttribute('data-audio-index'), 10);
                    var audioBtn = self.container ? self.container.querySelector('[data-action="audio"]') : null;
                    if (audioBtn) {
                        var label = audioBtn.querySelector('.moonfin-btn-label');
                        if (label) label.textContent = btn.querySelector('.moonfin-more-item-text').textContent;
                    }
                    closeOverlay();
                });
            })(btns[j]);
        }

        document.body.appendChild(overlay);
        setTimeout(function() {
            var first = overlay.querySelector('.moonfin-more-item');
            if (first) first.focus();
        }, 50);
    },

    showSubtitlePicker: function(item) {
        var self = this;
        var subtitleTracks = this._getMediaStreams(item).filter(function(s) { return s.Type === 'Subtitle'; });
        if (subtitleTracks.length === 0) return;

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';

        var menuHtml = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">Subtitles</h3>' +
            '<div class="moonfin-more-items">';

        var offSelected = self._selectedSubtitleIndex === -1 || self._selectedSubtitleIndex == null;
        menuHtml += '<button class="moonfin-more-item moonfin-focusable' + (offSelected ? ' active' : '') + '" data-sub-index="-1" tabindex="0">' +
            '<span class="moonfin-more-item-text">Off</span>' +
        '</button>';

        for (var i = 0; i < subtitleTracks.length; i++) {
            var isSelected = subtitleTracks[i].Index === self._selectedSubtitleIndex;
            menuHtml += '<button class="moonfin-more-item moonfin-focusable' + (isSelected ? ' active' : '') + '" data-sub-index="' + subtitleTracks[i].Index + '" tabindex="0">' +
                '<span class="moonfin-more-item-icon"><svg viewBox="0 -960 960 960" fill="currentColor"><path d="M200-160q-33 0-56.5-23.5T120-240v-480q0-33 23.5-56.5T200-800h560q33 0 56.5 23.5T840-720v480q0 33-23.5 56.5T760-160H200Zm0-80h560v-480H200v480Zm80-120h120q17 0 28.5-11.5T440-400v-40h-60v20h-80v-120h80v20h60v-40q0-17-11.5-28.5T400-600H280q-17 0-28.5 11.5T240-560v160q0 17 11.5 28.5T280-360Zm280 0h120q17 0 28.5-11.5T720-400v-40h-60v20h-80v-120h80v20h60v-40q0-17-11.5-28.5T680-600H560q-17 0-28.5 11.5T520-560v160q0 17 11.5 28.5T560-360ZM200-240v-480 480Z\"/></svg></span>' +
                '<span class="moonfin-more-item-text">' + self.esc(subtitleTracks[i].DisplayTitle || ('Subtitle ' + (i + 1))) + '</span>' +
            '</button>';
        }

        menuHtml += '</div></div>';
        overlay.innerHTML = menuHtml;

        var closeOverlay = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };

        overlay.addEventListener('click', function(e) { if (e.target === overlay) closeOverlay(); });
        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault(); e.stopPropagation(); closeOverlay();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);

        var btns = overlay.querySelectorAll('[data-sub-index]');
        for (var j = 0; j < btns.length; j++) {
            (function(btn) {
                btn.addEventListener('click', function() {
                    self._selectedSubtitleIndex = parseInt(btn.getAttribute('data-sub-index'), 10);
                    var subBtn = self.container ? self.container.querySelector('[data-action="subtitle"]') : null;
                    if (subBtn) {
                        var label = subBtn.querySelector('.moonfin-btn-label');
                        if (label) {
                            var text = btn.querySelector('.moonfin-more-item-text').textContent;
                            label.textContent = text;
                        }
                    }
                    closeOverlay();
                });
            })(btns[j]);
        }

        document.body.appendChild(overlay);
        setTimeout(function() {
            var first = overlay.querySelector('.moonfin-more-item');
            if (first) first.focus();
        }, 50);
    },

    showPlaylistPicker: function(item) {
        var self = this;
        var api = window.ApiClient;
        var userId = api.getCurrentUserId();
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        // Names and ids only: with user data Jellyfin counts every playlist's
        // unwatched entries first (13-29 s on a large catalogue, nothing shown meanwhile)
        fetch(serverUrl + '/Users/' + userId + '/Items?IncludeItemTypes=Playlist&Recursive=true&SortBy=SortName&SortOrder=Ascending' +
              '&EnableUserData=false&EnableImages=false', {
            headers: headers
        }).then(function(resp) {
            return resp.json();
        }).then(function(result) {
            var playlists = result.Items || [];

            var overlay = document.createElement('div');
            overlay.className = 'moonfin-more-overlay';

            var menuHtml = '<div class="moonfin-more-menu">' +
                '<h3 class="moonfin-more-title">Add to Playlist</h3>' +
                '<div class="moonfin-more-items">';

            menuHtml += '<button class="moonfin-more-item moonfin-focusable moonfin-playlist-create" tabindex="0">' +
                '<span class="moonfin-more-item-icon"><svg viewBox="0 -960 960 960" fill="currentColor"><path d="M440-440H200v-80h240v-240h80v240h240v80H520v240h-80v-240Z"/></svg></span>' +
                '<span class="moonfin-more-item-text">New Playlist</span>' +
            '</button>';

            if (playlists.length > 0) {
                menuHtml += '<div style="border-top:1px solid rgba(255,255,255,0.1);margin:4px 0"></div>';
            }

            for (var i = 0; i < playlists.length; i++) {
                menuHtml += '<button class="moonfin-more-item moonfin-focusable" data-playlist-id="' + playlists[i].Id + '" tabindex="0">' +
                    '<span class="moonfin-more-item-icon"><svg viewBox="0 -960 960 960" fill="currentColor"><path d="M500-360q42 0 71-29t29-71q0-42-29-71t-71-29q-42 0-71 29t-29 71q0 42 29 71t71 29ZM200-120v-640h560v361q-20-2-40 1t-40 12V-680H280v368l220-140 64 41q-13 17-20.5 37T536-334l-36 22-300-190v382Z"/></svg></span>' +
                    '<span class="moonfin-more-item-text">' + self.esc(playlists[i].Name) + '</span>' +
                '</button>';
            }

            menuHtml += '</div></div>';
            overlay.innerHTML = menuHtml;

            var closeOverlay = function() {
                if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
                overlay.remove();
            };

            overlay.addEventListener('click', function(e) {
                if (e.target === overlay) closeOverlay();
            });

            overlay._escHandler = function(e) {
                if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                    e.preventDefault();
                    e.stopPropagation();
                    closeOverlay();
                }
            };
            document.addEventListener('keydown', overlay._escHandler, true);

            var createBtn = overlay.querySelector('.moonfin-playlist-create');
            if (createBtn) {
                createBtn.addEventListener('click', function() {
                    closeOverlay();
                    self.showCreatePlaylistDialog(item);
                });
            }

            var playlistBtns = overlay.querySelectorAll('[data-playlist-id]');
            for (var j = 0; j < playlistBtns.length; j++) {
                (function(btn) {
                    btn.addEventListener('click', function() {
                        var playlistId = btn.getAttribute('data-playlist-id');
                        fetch(serverUrl + '/Playlists/' + playlistId + '/Items?Ids=' + item.Id + '&UserId=' + userId, {
                            method: 'POST',
                            headers: headers
                        }).then(function(resp) {
                            // fetch resolves on any status. The list holds every playlist
                            // the user can see, including another user's public one, which
                            // Jellyfin refuses with 403: that was reported as added (#279).
                            if (resp.status === 403) {
                                self.showToast("You can't add to this playlist");
                                return;
                            }
                            if (!resp.ok) throw new Error('HTTP ' + resp.status);
                            self.showToast('Added to playlist');
                        }).catch(function(err) {
                            console.error('[Moonfin] Details: Failed to add to playlist', err);
                            self.showToast('Failed to add to playlist');
                        });
                        if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
                        overlay.remove();
                    });
                })(playlistBtns[j]);
            }

            document.body.appendChild(overlay);
            setTimeout(function() {
                var first = overlay.querySelector('.moonfin-more-item');
                if (first) first.focus();
            }, 50);
        }).catch(function(err) {
            console.error('[Moonfin] Details: Failed to fetch playlists', err);
            self.showToast('Failed to load playlists');
        });
    },

    showCreatePlaylistDialog: function(item) {
        var self = this;
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();
        var api = window.ApiClient;
        var userId = api.getCurrentUserId();

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';
        overlay.innerHTML = '<div class="moonfin-more-menu">' +
            '<h3 class="moonfin-more-title">New Playlist</h3>' +
            '<div style="padding:0 8px">' +
                '<input type="text" class="moonfin-playlist-name-input" placeholder="Playlist name" style="' +
                    'width:100%;box-sizing:border-box;padding:10px 14px;margin:8px 0 16px;' +
                    'background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.15);border-radius:8px;' +
                    'color:#fff;font-size:15px;outline:none;font-family:inherit' +
                '" />' +
                '<div style="display:flex;gap:12px;justify-content:flex-end">' +
                    '<button class="moonfin-more-item moonfin-focusable moonfin-playlist-cancel" tabindex="0" style="flex:none;width:auto;padding:8px 20px">' +
                        '<span class="moonfin-more-item-text">Cancel</span>' +
                    '</button>' +
                    '<button class="moonfin-more-item moonfin-focusable moonfin-playlist-confirm" tabindex="0" style="flex:none;width:auto;padding:8px 20px">' +
                        '<span class="moonfin-more-item-text">Create</span>' +
                    '</button>' +
                '</div>' +
            '</div>' +
        '</div>';

        var closeOverlay = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };

        overlay.addEventListener('click', function(e) {
            if (e.target === overlay) closeOverlay();
        });

        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault();
                e.stopPropagation();
                closeOverlay();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);

        overlay.querySelector('.moonfin-playlist-cancel').addEventListener('click', closeOverlay);

        overlay.querySelector('.moonfin-playlist-confirm').addEventListener('click', function() {
            var nameInput = overlay.querySelector('.moonfin-playlist-name-input');
            var playlistName = (nameInput.value || '').trim();
            if (!playlistName) {
                nameInput.style.borderColor = '#ff6b6b';
                nameInput.focus();
                return;
            }

            var mediaType = item.MediaType || 'Video';
            var createHeaders = Object.assign({}, headers, { 'Content-Type': 'application/json' });

            fetch(serverUrl + '/Playlists', {
                method: 'POST',
                headers: createHeaders,
                // Private, like jellyfin-web's own dialog (its "public" box is
                // unticked by default). Leaving IsPublic out makes Jellyfin's
                // CreatePlaylistDto default to true: every user would see it.
                body: JSON.stringify({
                    Name: playlistName,
                    Ids: [item.Id],
                    UserId: userId,
                    MediaType: mediaType,
                    IsPublic: false
                })
            }).then(function(resp) {
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                return resp.json();
            }).then(function() {
                self.showToast('Created playlist & added item');
                closeOverlay();
            }).catch(function(err) {
                console.error('[Moonfin] Details: Failed to create playlist', err);
                self.showToast('Failed to create playlist');
            });
        });

        var nameInput = overlay.querySelector('.moonfin-playlist-name-input');
        nameInput.addEventListener('keydown', function(e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                overlay.querySelector('.moonfin-playlist-confirm').click();
            }
        });

        document.body.appendChild(overlay);
        setTimeout(function() { nameInput.focus(); }, 50);
    },

    showCollectionPicker: function(item) {
        var self = this;
        var api = window.ApiClient;
        var userId = api.getCurrentUserId();
        var serverUrl = this.getServerUrl();
        var headers = this.getAuthHeaders();

        fetch(serverUrl + '/Users/' + userId + '/Items?IncludeItemTypes=BoxSet&Recursive=true&SortBy=SortName&SortOrder=Ascending', {
            headers: headers
        }).then(function(resp) {
            return resp.json();
        }).then(function(result) {
            var collections = result.Items || [];
            if (collections.length === 0) {
                self.showToast('No collections found');
                return;
            }

            var overlay = document.createElement('div');
            overlay.className = 'moonfin-more-overlay';

            var menuHtml = '<div class="moonfin-more-menu">' +
                '<h3 class="moonfin-more-title">Add to Collection</h3>' +
                '<div class="moonfin-more-items">';

            for (var i = 0; i < collections.length; i++) {
                menuHtml += '<button class="moonfin-more-item moonfin-focusable" data-collection-id="' + collections[i].Id + '" tabindex="0">' +
                    '<span class="moonfin-more-item-icon"><svg viewBox="0 -960 960 960" fill="currentColor"><path d="M260-160q-91 0-155.5-63T40-377q0-78 47-139t121-71q17-91 90-147t163-56q100 0 172.5 69T707-554q71 5 122 57t51 127q0 75-52.5 127.5T700-190H260Z"/></svg></span>' +
                    '<span class="moonfin-more-item-text">' + self.esc(collections[i].Name) + '</span>' +
                '</button>';
            }

            menuHtml += '</div></div>';
            overlay.innerHTML = menuHtml;

            overlay.addEventListener('click', function(e) {
                if (e.target === overlay) {
                    if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
                    overlay.remove();
                }
            });

            overlay._escHandler = function(e) {
                if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                    e.preventDefault();
                    e.stopPropagation();
                    document.removeEventListener('keydown', overlay._escHandler, true);
                    overlay.remove();
                }
            };
            document.addEventListener('keydown', overlay._escHandler, true);

            var collBtns = overlay.querySelectorAll('[data-collection-id]');
            for (var j = 0; j < collBtns.length; j++) {
                (function(btn) {
                    btn.addEventListener('click', function() {
                        var collectionId = btn.getAttribute('data-collection-id');
                        fetch(serverUrl + '/Collections/' + collectionId + '/Items?Ids=' + item.Id, {
                            method: 'POST',
                            headers: headers
                        }).then(function() {
                            self.showToast('Added to collection');
                        }).catch(function(err) {
                            console.error('[Moonfin] Details: Failed to add to collection', err);
                            self.showToast('Failed to add to collection');
                        });
                        if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
                        overlay.remove();
                    });
                })(collBtns[j]);
            }

            document.body.appendChild(overlay);
            setTimeout(function() {
                var first = overlay.querySelector('.moonfin-more-item');
                if (first) first.focus();
            }, 50);
        }).catch(function(err) {
            console.error('[Moonfin] Details: Failed to fetch collections', err);
            self.showToast('Failed to load collections');
        });
    },

    showMediaInfo: function(item) {
        var self = this;
        var streams = item.MediaStreams || [];

        var overlay = document.createElement('div');
        overlay.className = 'moonfin-more-overlay';

        var infoHtml = '<div class="moonfin-more-menu moonfin-media-info-menu">' +
            '<h3 class="moonfin-more-title">Media Info</h3>' +
            '<div class="moonfin-media-info-content">';

        if (streams.length === 0) {
            infoHtml += '<p class="moonfin-media-info-empty">No media info available</p>';
        } else {
            for (var i = 0; i < streams.length; i++) {
                var s = streams[i];
                infoHtml += '<div class="moonfin-media-info-stream">';
                infoHtml += '<div class="moonfin-media-info-stream-header">' + this.esc(s.Type) + (s.Language ? ' (' + this.esc(s.Language) + ')' : '') + '</div>';

                if (s.Type === 'Video') {
                    if (s.DisplayTitle) infoHtml += '<div class="moonfin-media-info-row">' + this.esc(s.DisplayTitle) + '</div>';
                    var details = [];
                    if (s.Width && s.Height) details.push(s.Width + 'x' + s.Height);
                    if (s.Codec) details.push(s.Codec.toUpperCase());
                    if (s.BitRate) details.push(Math.round(s.BitRate / 1000000) + ' Mbps');
                    if (s.VideoRange) details.push(s.VideoRange);
                    if (details.length) infoHtml += '<div class="moonfin-media-info-row">' + this.esc(details.join(' · ')) + '</div>';
                } else if (s.Type === 'Audio') {
                    if (s.DisplayTitle) infoHtml += '<div class="moonfin-media-info-row">' + this.esc(s.DisplayTitle) + '</div>';
                    var aDetails = [];
                    if (s.Codec) aDetails.push(s.Codec.toUpperCase());
                    if (s.Channels) aDetails.push(s.Channels + ' ch');
                    if (s.SampleRate) aDetails.push(s.SampleRate + ' Hz');
                    if (s.BitRate) aDetails.push(Math.round(s.BitRate / 1000) + ' kbps');
                    if (aDetails.length) infoHtml += '<div class="moonfin-media-info-row">' + this.esc(aDetails.join(' · ')) + '</div>';
                } else if (s.Type === 'Subtitle') {
                    var subDetails = [];
                    if (s.DisplayTitle) subDetails.push(s.DisplayTitle);
                    else if (s.Title) subDetails.push(s.Title);
                    if (s.Codec) subDetails.push(s.Codec.toUpperCase());
                    if (subDetails.length) infoHtml += '<div class="moonfin-media-info-row">' + this.esc(subDetails.join(' · ')) + '</div>';
                }

                infoHtml += '</div>';
            }

            if (item.Container) {
                infoHtml += '<div class="moonfin-media-info-stream">';
                infoHtml += '<div class="moonfin-media-info-stream-header">Container</div>';
                infoHtml += '<div class="moonfin-media-info-row">' + this.esc(item.Container.toUpperCase()) + '</div>';
                infoHtml += '</div>';
            }
        }

        infoHtml += '</div>' +
            '<button class="moonfin-more-item moonfin-focusable moonfin-media-info-close" tabindex="0">' +
                '<span class="moonfin-more-item-text">Close</span>' +
            '</button>' +
        '</div>';

        overlay.innerHTML = infoHtml;

        var closeMenu = function() {
            if (overlay._escHandler) document.removeEventListener('keydown', overlay._escHandler, true);
            overlay.remove();
        };

        overlay.addEventListener('click', function(e) {
            if (e.target === overlay) closeMenu();
        });

        overlay._escHandler = function(e) {
            if (e.key === 'Escape' || e.keyCode === 27 || e.keyCode === 461 || e.keyCode === 10009) {
                e.preventDefault();
                e.stopPropagation();
                closeMenu();
            }
        };
        document.addEventListener('keydown', overlay._escHandler, true);

        var closeBtn = overlay.querySelector('.moonfin-media-info-close');
        if (closeBtn) closeBtn.addEventListener('click', closeMenu);

        document.body.appendChild(overlay);
        setTimeout(function() {
            if (closeBtn) closeBtn.focus();
        }, 50);
    },

    renderSeasonDetails: function(item, episodes) {
        var self = this;
        var panel = this.container.querySelector('.moonfin-details-panel');
        var api = window.ApiClient;
        var serverUrl = api.serverAddress();

        var backdropId = item.ParentBackdropItemId || item.Id;
        var backdropUrl = serverUrl + '/Items/' + backdropId + '/Images/Backdrop?maxWidth=1920&quality=90';

        var posterTag = item.ImageTags ? item.ImageTags.Primary : null;
        var posterUrl = posterTag
            ? serverUrl + '/Items/' + item.Id + '/Images/Primary?maxHeight=500&quality=90'
            : (item.SeriesId && item.SeriesPrimaryImageTag
                ? serverUrl + '/Items/' + item.SeriesId + '/Images/Primary?maxHeight=500&quality=90'
                : '');

        var isPlayed = item.UserData && item.UserData.Played;
        var isFavorite = item.UserData && item.UserData.IsFavorite;

        var firstUnwatched = null;
        for (var e = 0; e < episodes.length; e++) {
            if (!episodes[e].UserData || !episodes[e].UserData.Played) {
                firstUnwatched = episodes[e];
                break;
            }
        }

        var seasonActions = '';
        if (episodes.length > 0) {
            seasonActions += '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="play" tabindex="0">' +
                '<div class="moonfin-btn-circle moonfin-btn-primary">' +
                    '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>' +
                '</div>' +
                '<span class="moonfin-btn-label">Play</span>' +
            '</div>';

            seasonActions += '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="shuffle" tabindex="0">' +
                '<div class="moonfin-btn-circle">' +
                    '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="M560-160v-80h104L537-367l57-57 126 126v-102h80v240H560Zm-344 0-56-56 504-504H560v-80h240v240h-80v-104L216-160Zm151-377L160-744l56-56 207 207-56 56Z"/></svg>' +
                '</div>' +
                '<span class="moonfin-btn-label">Shuffle</span>' +
            '</div>';
        }

        seasonActions += '<div class="moonfin-btn-wrapper moonfin-focusable ' + (isPlayed ? 'active' : '') + '" data-action="played" tabindex="0">' +
            '<div class="moonfin-btn-circle">' +
                '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 7L9 19l-5.5-5.5 1.41-1.41L9 16.17 19.59 5.59 21 7z"/></svg>' +
            '</div>' +
            '<span class="moonfin-btn-label">' + (isPlayed ? 'Watched' : 'Unwatched') + '</span>' +
        '</div>';

        seasonActions += '<div class="moonfin-btn-wrapper moonfin-focusable ' + (isFavorite ? 'active' : '') + '" data-action="favorite" tabindex="0">' +
            '<div class="moonfin-btn-circle">' +
                '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="' + (isFavorite ?
                    'm480-120-58-52q-101-91-167-157T150-447.5Q111-500 95.5-544T80-634q0-94 63-157t157-63q52 0 99 22t81 62q34-40 81-62t99-22q94 0 157 63t63 157q0 46-15.5 90T810-447.5Q771-395 705-329T538-172l-58 52Z' :
                    'M480-120q-14 0-28.5-5T426-140q-43-38-97.5-82.5T232-308q-41.5-41.5-72-83T122-475q-8-32-11-60.5T108-596q0-86 57-147t147-61q52 0 99 22t69 62q22-40 69-62t99-22q90 0 147 61t57 147q0 32-3 60.5T837-475q-7 42-37.5 83.5T728-308q-42 42-96.5 86.5T534-140q-11 10-25.5 15t-28.5 5Zm0-80q41-37 88.5-75t83-68.5q35.5-30.5 61-58T746-456q9-27 11.5-49t2.5-43q0-53-34.5-91.5T636-678q-43 0-77.5 24T507-602h-54q-17-28-51.5-52T324-678q-55 0-89.5 38.5T200-548q0 21 2.5 43t11.5 49q9 27 34.5 54.5t61 58Q345-313 392.5-275T480-200Z') +
                '"/></svg>' +
            '</div>' +
            '<span class="moonfin-btn-label">' + (isFavorite ? 'Favorited' : 'Favorite') + '</span>' +
        '</div>';

        seasonActions += '<div class="moonfin-btn-wrapper moonfin-focusable" data-action="more" tabindex="0">' +
            '<div class="moonfin-btn-circle">' +
                '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 8c1.1 0 2-.9 2-2s-.9-2-2-2-2 .9-2 2 .9 2 2 2zm0 2c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm0 6c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2z"/></svg>' +
            '</div>' +
            '<span class="moonfin-btn-label">More</span>' +
        '</div>';

        var episodeListHtml = episodes.map(function(ep) {
            var epThumbTag = ep.ImageTags ? ep.ImageTags.Primary : null;
            var epThumbUrl = epThumbTag ? serverUrl + '/Items/' + ep.Id + '/Images/Primary?maxWidth=400&quality=80' : '';
            var epRuntime = ep.RunTimeTicks ? self.formatRuntime(ep.RunTimeTicks) : '';
            var epProgress = ep.UserData ? ep.UserData.PlayedPercentage : 0;
            var isPlayed = ep.UserData && ep.UserData.Played;
            var isFavorite = ep.UserData && ep.UserData.IsFavorite;

            return '<div class="moonfin-season-ep moonfin-focusable" data-item-id="' + ep.Id + '" data-type="Episode" tabindex="0">' +
                '<div class="moonfin-season-ep-thumb">' +
                    (epThumbUrl ? '<img src="' + epThumbUrl + '" alt="" loading="lazy">' : '<div class="moonfin-season-ep-thumb-placeholder"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 3H3c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h18c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm0 16H3V5h18v14zM9.5 7.5l7 4.5-7 4.5z"/></svg></div>') +
                    (isFavorite ? self.buildFavoriteIndicator() : '') +
                    (isPlayed ? self.buildWatchedIndicator() : '') +
                    (epProgress ? '<div class="moonfin-episode-progress"><div class="moonfin-episode-progress-bar" style="width:' + Math.min(epProgress, 100) + '%"></div></div>' : '') +
                '</div>' +
                '<div class="moonfin-season-ep-body">' +
                    '<div class="moonfin-season-ep-top">' +
                        '<span class="moonfin-season-ep-number">Episode ' + self.esc(ep.IndexNumber || '?') + '</span>' +
                        '<span class="moonfin-season-ep-meta">' +
                            (epRuntime ? '<span>' + self.esc(epRuntime) + '</span>' : '') +
                            (isPlayed ? '<svg viewBox="0 0 24 24" fill="currentColor" width="16" height="16" class="moonfin-season-ep-check"><path d="M21 7L9 19l-5.5-5.5 1.41-1.41L9 16.17 19.59 5.59 21 7z"/></svg>' : '') +
                        '</span>' +
                    '</div>' +
                    '<span class="moonfin-season-ep-title">' + self.esc(ep.Name) + '</span>' +
                    (ep.Overview ? '<p class="moonfin-season-ep-overview">' + self.esc(ep.Overview) + '</p>' : '') +
                '</div>' +
            '</div>';
        }).join('');

        var backdrop = this.container.querySelector('.moonfin-details-backdrop');
        if (backdrop) {
            backdrop.style.backgroundImage = 'url(\'' + backdropUrl + '\')';
            backdrop.className = 'moonfin-details-backdrop';
        }

        panel.innerHTML =
            '<button class="moonfin-details-back moonfin-focusable" title="Back" tabindex="0">' +
                '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"/></svg>' +
            '</button>' +

            '<div class="moonfin-details-content">' +
                '<div class="moonfin-season-detail-header">' +
                    '<div class="moonfin-season-detail-poster">' +
                        (posterUrl ? '<img src="' + posterUrl + '" alt="">' : '') +
                    '</div>' +
                    '<div class="moonfin-season-detail-info">' +
                        (item.SeriesName ? '<span class="moonfin-season-detail-series">' + this.esc(item.SeriesName) + '</span>' : '') +
                        '<h1 class="moonfin-season-detail-title">' + this.esc(item.Name) + '</h1>' +
                        '<span class="moonfin-season-detail-count">' + episodes.length + ' Episode' + (episodes.length !== 1 ? 's' : '') + '</span>' +
                    '</div>' +
                '</div>' +
                '<div class="moonfin-actions">' + seasonActions + '</div>' +
                '<div class="moonfin-season-episodes-list">' +
                    episodeListHtml +
                '</div>' +
            '</div>';

        this.applyBackdropSettings();
        this.setupSeasonPanelListeners(panel, item, episodes);

        if (typeof Tmdb !== 'undefined' && Tmdb.isEnabled() && item.SeriesId) {
            this.fetchTmdbRatingsForSeasonView(item, episodes);
        }
    },

    fetchTmdbRatingsForSeasonView: function(item, episodes) {
        var self = this;
        if (typeof Tmdb === 'undefined') return;
        Tmdb.resolveSeriesTmdbId(item.SeriesId).then(function(tmdbId) {
            if (!tmdbId) return;
            var season = item.IndexNumber;
            if (season == null) return;

            Tmdb.fetchSeasonRatings(tmdbId, season).then(function(tmdbEpisodes) {
                if (!tmdbEpisodes || tmdbEpisodes.length === 0) return;
                if (!self.currentItem || self.currentItem.Id !== item.Id) return;

                var ratingMap = {};
                for (var i = 0; i < tmdbEpisodes.length; i++) {
                    if (tmdbEpisodes[i].episodeNumber != null) {
                        ratingMap[tmdbEpisodes[i].episodeNumber] = tmdbEpisodes[i];
                    }
                }

                var epCards = self.container.querySelectorAll('.moonfin-season-ep');
                for (var j = 0; j < epCards.length; j++) {
                    var epId = epCards[j].getAttribute('data-item-id');
                    for (var k = 0; k < episodes.length; k++) {
                        if (episodes[k].Id === epId && episodes[k].IndexNumber != null) {
                            var tmdbRating = ratingMap[episodes[k].IndexNumber];
                            if (tmdbRating) {
                                var metaEl = epCards[j].querySelector('.moonfin-season-ep-meta');
                                if (metaEl) {
                                    metaEl.insertAdjacentHTML('afterbegin', Tmdb.buildCompactRatingHtml(tmdbRating));
                                }
                            }
                            break;
                        }
                    }
                }
            });
        });
    },


    setupSeasonPanelListeners: function(panel, item, episodes) {
        var self = this;

        var backBtn = panel.querySelector('.moonfin-details-back');
        if (backBtn) {
            backBtn.addEventListener('click', function() {
                if (item.SeriesId) {
                    self.showDetails(item.SeriesId, 'Series');
                } else {
                    self.hide();
                }
            });
        }

        var actionBtns = panel.querySelectorAll('[data-action]');
        for (var j = 0; j < actionBtns.length; j++) {
            (function(btn) {
                btn.addEventListener('click', function() {
                    var action = btn.getAttribute('data-action');
                    self.handleSeasonAction(action, item, episodes);
                });
            })(actionBtns[j]);
        }

        var episodeCards = panel.querySelectorAll('.moonfin-season-ep');
        for (var i = 0; i < episodeCards.length; i++) {
            (function(card) {
                card.addEventListener('click', function() {
                    self.showDetails(card.getAttribute('data-item-id'), 'Episode');
                });
            })(episodeCards[i]);
        }
    },

    handleSeasonAction: function(action, item, episodes) {
        var self = this;
        var api = window.ApiClient;

        switch (action) {
            case 'play':
                if (episodes.length === 0) return;
                var firstUnwatched = null;
                for (var i = 0; i < episodes.length; i++) {
                    if (!episodes[i].UserData || !episodes[i].UserData.Played) {
                        firstUnwatched = episodes[i];
                        break;
                    }
                }
                var playTarget = firstUnwatched || episodes[0];
                self.hide(true);
                self.playItem(playTarget.Id, playTarget.UserData && playTarget.UserData.PlaybackPositionTicks ? playTarget.UserData.PlaybackPositionTicks : 0);
                break;

            case 'shuffle':
                if (episodes.length === 0) return;
                self.hide(true);
                var ids = episodes.map(function(ep) { return ep.Id; });
                for (var s = ids.length - 1; s > 0; s--) {
                    var r = Math.floor(Math.random() * (s + 1));
                    var temp = ids[s];
                    ids[s] = ids[r];
                    ids[r] = temp;
                }
                if (typeof api.sendPlayCommand === 'function') {
                    var deviceId = api.deviceId();
                    api.getSessions({ DeviceId: deviceId }).then(function(sessions) {
                        if (sessions && sessions.length > 0) {
                            return api.sendPlayCommand(sessions[0].Id, {
                                ItemIds: ids,
                                PlayCommand: 'PlayNow',
                                StartPositionTicks: 0
                            });
                        }
                        throw new Error('No session');
                    }).catch(function() {
                        self._shuffleViaSession(ids);
                    });
                } else {
                    self._shuffleViaSession(ids);
                }
                break;

            case 'favorite':
                this.toggleFavorite(item);
                break;

            case 'played':
                this.togglePlayed(item);
                break;

            case 'more':
                self.showMoreMenu(item);
                break;
        }
    },

    renderPersonDetails: function(item, personItems) {
        var self = this;
        var panel = this.container.querySelector('.moonfin-details-panel');
        var api = window.ApiClient;
        var serverUrl = api.serverAddress();

        var photoTag = item.ImageTags ? item.ImageTags.Primary : null;
        var photoUrl = photoTag ? serverUrl + '/Items/' + item.Id + '/Images/Primary?maxHeight=500&quality=90' : '';

        var birthDate = item.PremiereDate ? new Date(item.PremiereDate) : null;
        var deathDate = item.EndDate ? new Date(item.EndDate) : null;
        var birthPlace = item.ProductionLocations && item.ProductionLocations.length > 0 ? item.ProductionLocations[0] : '';

        var infoItems = [];
        if (birthDate) {
            var birthStr = birthDate.toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' });
            if (deathDate) {
                var deathStr = deathDate.toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' });
                infoItems.push('<span class="moonfin-info-item">' + birthStr + ' — ' + deathStr + '</span>');
            } else {
                var age = Math.floor((Date.now() - birthDate.getTime()) / 31557600000);
                infoItems.push('<span class="moonfin-info-item">Born ' + birthStr + ' (age ' + age + ')</span>');
            }
        }
        if (birthPlace) {
            infoItems.push('<span class="moonfin-info-item">' + self.esc(birthPlace) + '</span>');
        }
        var infoRowHtml = infoItems.length > 0 ? '<div class="moonfin-info-row">' + infoItems.join('') + '</div>' : '';

        var movies = [];
        var series = [];
        for (var i = 0; i < personItems.length; i++) {
            if (personItems[i].Type === 'Movie') movies.push(personItems[i]);
            else if (personItems[i].Type === 'Series') series.push(personItems[i]);
        }

        var buildFilmCards = function(items) {
            return items.map(function(fi) {
                var fiPosterTag = fi.ImageTags ? fi.ImageTags.Primary : null;
                var fiPosterUrl = fiPosterTag ? serverUrl + '/Items/' + fi.Id + '/Images/Primary?maxHeight=400&quality=80' : '';
                var fiYear = fi.ProductionYear || (fi.PremiereDate ? new Date(fi.PremiereDate).getFullYear() : '');
                var fiWatched = fi.UserData && fi.UserData.Played;
                var fiFavorite = fi.UserData && fi.UserData.IsFavorite;
                return '<div class="moonfin-similar-card moonfin-focusable" data-item-id="' + self.escAttr(fi.Id) + '" data-type="' + self.escAttr(fi.Type) + '" tabindex="0">' +
                    '<div class="moonfin-similar-poster">' +
                        (fiPosterUrl ? '<img src="' + fiPosterUrl + '" alt="" loading="lazy">' : '<div class="moonfin-poster-placeholder"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M21 3H3c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h18c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm0 16H3V5h18v14z"/></svg></div>') +
                        (fiFavorite ? self.buildFavoriteIndicator() : '') +
                        (fiWatched ? self.buildWatchedIndicator() : '') +
                    '</div>' +
                    '<span class="moonfin-similar-title">' + self.esc(fi.Name) + '</span>' +
                    (fiYear ? '<span class="moonfin-person-film-year">' + self.esc(fiYear) + '</span>' : '') +
                '</div>';
            }).join('');
        };

        var moviesHtml = movies.length > 0 ? (
            '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">Movies (' + movies.length + ')</h3>' +
                    '<div class="moonfin-section-arrows">' +
                        '<button class="moonfin-section-arrow moonfin-arrow-left" aria-label="Scroll left"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M15.41 7.41L14 6l-6 6 6 6 1.41-1.41L10.83 12z"/></svg></button>' +
                        '<button class="moonfin-section-arrow moonfin-arrow-right" aria-label="Scroll right"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M10 6L8.59 7.41 13.17 12l-4.58 4.59L10 18l6-6z"/></svg></button>' +
                    '</div>' +
                '</div>' +
                '<div class="moonfin-section-scroll">' + buildFilmCards(movies) + '</div>' +
            '</div>'
        ) : '';

        var seriesHtml = series.length > 0 ? (
            '<div class="moonfin-section">' +
                '<div class="moonfin-section-header">' +
                    '<h3 class="moonfin-section-title">Series (' + series.length + ')</h3>' +
                    '<div class="moonfin-section-arrows">' +
                        '<button class="moonfin-section-arrow moonfin-arrow-left" aria-label="Scroll left"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M15.41 7.41L14 6l-6 6 6 6 1.41-1.41L10.83 12z"/></svg></button>' +
                        '<button class="moonfin-section-arrow moonfin-arrow-right" aria-label="Scroll right"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M10 6L8.59 7.41 13.17 12l-4.58 4.59L10 18l6-6z"/></svg></button>' +
                    '</div>' +
                '</div>' +
                '<div class="moonfin-section-scroll">' + buildFilmCards(series) + '</div>' +
            '</div>'
        ) : '';

        var isFavorite = item.UserData ? item.UserData.IsFavorite : false;

        var backdrop = this.container.querySelector('.moonfin-details-backdrop');
        if (backdrop) {
            backdrop.style.backgroundImage = '';
            backdrop.className = 'moonfin-details-backdrop moonfin-person-backdrop';
        }

        panel.innerHTML =
            '<button class="moonfin-details-back moonfin-focusable" title="Back" tabindex="0">' +
                '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"/></svg>' +
            '</button>' +

            '<div class="moonfin-details-content">' +
                '<div class="moonfin-person-header">' +
                    '<div class="moonfin-person-photo-wrapper">' +
                        (photoUrl ? '<img class="moonfin-person-photo" src="' + photoUrl + '" alt="">' : '<div class="moonfin-person-photo moonfin-person-photo-placeholder"><svg viewBox="0 0 24 24"><path fill="currentColor" d="M12 4a4 4 0 0 1 4 4 4 4 0 0 1-4 4 4 4 0 0 1-4-4 4 4 0 0 1 4-4m0 10c4.42 0 8 1.79 8 4v2H4v-2c0-2.21 3.58-4 8-4"/></svg></div>') +
                    '</div>' +
                    '<div class="moonfin-person-info">' +
                        '<h1 class="moonfin-title">' + this.esc(item.Name) + '</h1>' +
                        infoRowHtml +
                        (item.Overview ? '<p class="moonfin-overview">' + this.esc(item.Overview) + '</p>' : '') +
                        '<div class="moonfin-action-btns" style="margin-top:16px">' +
                            '<div class="moonfin-btn-wrapper moonfin-focusable ' + (isFavorite ? 'active' : '') + '" data-action="favorite" tabindex="0">' +
                                '<div class="moonfin-btn-circle">' +
                                    '<svg viewBox="0 -960 960 960" fill="currentColor"><path d="' + (isFavorite ?
                                        'm480-120-58-52q-101-91-167-157T150-447.5Q111-500 95.5-544T80-634q0-94 63-157t157-63q52 0 99 22t81 62q34-40 81-62t99-22q94 0 157 63t63 157q0 46-15.5 90T810-447.5Q771-395 705-329T538-172l-58 52Z' :
                                        'M480-120q-14 0-28.5-5T426-140q-43-38-97.5-82.5T232-308q-41.5-41.5-72-83T122-475q-8-32-11-60.5T108-596q0-86 57-147t147-61q52 0 99 22t69 62q22-40 69-62t99-22q90 0 147 61t57 147q0 32-3 60.5T837-475q-7 42-37.5 83.5T728-308q-42 42-96.5 86.5T534-140q-11 10-25.5 15t-28.5 5Zm0-80q41-37 88.5-75t83-68.5q35.5-30.5 61-58T746-456q9-27 11.5-49t2.5-43q0-53-34.5-91.5T636-678q-43 0-77.5 24T507-602h-54q-17-28-51.5-52T324-678q-55 0-89.5 38.5T200-548q0 21 2.5 43t11.5 49q9 27 34.5 54.5t61 58Q345-313 392.5-275T480-200Z') +
                                    '"/></svg>' +
                                '</div>' +
                                '<span class="moonfin-btn-label">' + (isFavorite ? 'Favorited' : 'Favorite') + '</span>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +
                '</div>' +

                '<div class="moonfin-sections">' +
                    moviesHtml +
                    seriesHtml +
                '</div>' +
            '</div>';

        this.applyBackdropSettings();
        this.setupPersonPanelListeners(panel, item);
    },

    setupPersonPanelListeners: function(panel, item) {
        var self = this;

        var backBtn = panel.querySelector('.moonfin-details-back');
        if (backBtn) backBtn.addEventListener('click', function() { self.hide(); });

        var favBtn = panel.querySelector('[data-action="favorite"]');
        if (favBtn) favBtn.addEventListener('click', function() { self.toggleFavorite(item); });

        var filmCards = panel.querySelectorAll('.moonfin-similar-card');
        for (var i = 0; i < filmCards.length; i++) {
            (function(card) {
                card.addEventListener('click', function() {
                    self.showDetails(card.getAttribute('data-item-id'), card.getAttribute('data-type'));
                });
            })(filmCards[i]);
        }

        this.setupScrollArrows(panel);
    },

    hide: function(skipHistoryBack) {
        if (!this.isVisible) return;
        this._load = (this._load || 0) + 1;   // closed: a title still loading must not act any more
        this.closeTrailerOverlay();
        if (this.container) this.container.classList.remove('visible');
        this.isVisible = false;
        this.currentItem = null;
        this._itemHistory = [];
        document.body.classList.remove('moonfin-details-visible');
        this._updateBackButtons();

        var onRoute = this._route;
        this._route = false;
        if (onRoute && !skipHistoryBack) {
            // Closed: leave the address. Opened from outside Jellyfin (a link from
            // Tentacle, a bookmark), Back would leave Jellyfin, so go home instead.
            try {
                if (this._sawOtherRoute) history.back();
                else window.location.replace(window.location.pathname + window.location.search + '#/home');
            } catch(e) {}
            return;
        }
        if (onRoute) {
            this._showAgainLater();
            return;
        }

        if (!skipHistoryBack) {
            try { history.back(); } catch(e) {}
        }
    }
};

// Bootstrap: wait for ApiClient, then init
// Config loading moved to tentacle-mdblist.js (loads first) so window.TentacleConfig
// is available to all scripts without race conditions.
(function() {
    // Loaded on a details address: keep Jellyfin's page hidden from the start
    // (onRoute shows it again for a type it doesn't draw).
    if (!(window.TentacleStandAside && window.TentacleStandAside()) && Details.routeItemId(window.location.hash)) {
        document.documentElement.classList.add('tentacle-details-route');
    }

    function boot() {
        if (window.TentacleStandAside && window.TentacleStandAside()) return; // TV layout — native details page (the CSS stands aside too)
        if (window.ApiClient) {
            console.log('[Tentacle] Details overlay initializing');
            if (typeof MdbList !== 'undefined') MdbList.init();
            Details.init();
            window.TentacleDetails = {
                show: function(itemId, itemType) { Details.showDetails(itemId, itemType); },
                hide: function() { Details.hide(); }
            };

            // Back/Forward. Onto a details address: onRoute. Onto the entry a card
            // click pushed: that title again. Anywhere else: close it.
            window.addEventListener('popstate', function(e) {
                var st = e.state;
                if (Details.routeItemId(window.location.hash)) {
                    Details.onRoute();
                } else if (st && st.moonfinDetails) {
                    if (!Details.isVisible && st.id) Details.showDetails(st.id, st.type || null, { restore: true });
                } else {
                    if (Details.isVisible) Details.hide(true); // skipHistoryBack — browser already popped
                    Details.onRoute();
                }
            });
            window.addEventListener('hashchange', function() { Details.onRoute(); });
            document.addEventListener('viewshow', function() { Details.onRoute(); });
            Details.onRoute();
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
