// Tentacle Discover & Activity — standalone overlays for Jellyfin
// v6 — Moonfin pattern: body-level overlays, scoped DOM queries, generation counters
//
// Architecture:
//   - Discover and Activity overlays mount on document.body (stable, immune to view transitions)
//   - tryInject() scopes .emby-tabs-slider query to the active view (avoids stale hidden views)
//   - Generation counter on API calls cancels stale renders on rapid navigation
//   - viewshow listener added for reliable SPA navigation detection
//   - Badge polling stops reliably on non-home navigation
(function () {
  'use strict';
  console.log('[Tentacle] v6 — Discover + Activity standalone overlays (Moonfin pattern)');

  // Helper: build image URL — use as-is if already absolute (e.g. TheTVDB), else prepend TMDB CDN
  function _imgUrl(path, size) {
    if (!path) return '';
    if (path.startsWith('http')) return path;
    if (path.startsWith('/TentacleDiscover/')) return path;
    return 'https://image.tmdb.org/t/p/' + size + path;
  }

  // ── Shared state ────────────────────────────────────────────────────
  var MD = {
    initialized: false,
    enabled: null,
    sections: null,
    mediaFilter: 'movies',
    activeSection: null,
    active: false,
    loaded: false,
    loadedAt: 0,          // timestamp of last render — stale after 5 min
    activityData: null,   // shared — used for download badges on discover cards
    generation: 0,        // incremented on navigation, stale API responses check this
    view: 0,              // incremented whenever the grid is repainted for another tab/pill
    _pendingAction: null, // 'manage' or 'downloadMore' — auto-trigger after modal render
    _adding: false,       // an Add to Radarr/Sonarr is on its way (#896)
    streamingProviders: null, // [{slug,name}] once loaded
    streamingActive: null,    // active provider slug
    streamingSection: null,   // {id:'streaming', items:[...]} for findItem
    genreList: null,          // [{id,name}] for current media type
    genreListType: null,      // which type genreList was loaded for
    genreActive: null,
    genreMode: 'top_rated',
    genreSection: null,
    missingLists: null,
    missingListType: null,
    missingActive: 'all',
    missingSection: null,
  };

  var ACT = {
    active: false,
    loaded: false,
    timer: null,
    pollSince: 0,   // when the outstanding Activity poll started, 0 = none
    pollToken: 0,
  };
  // A poll still out after this long is given up on, so one request that
  // never answers can't stop the polling for good.
  var POLL_STALE_MS = 90000;
  // Monotonic where available, so a wall-clock jump can't stall the poll.
  function pollClock() {
    return (window.performance && window.performance.now) ? window.performance.now() : Date.now();
  }

  // ── Bootstrap ───────────────────────────────────────────────────────
  function apiReady() {
    return !!(window.ApiClient && window.ApiClient.getCurrentUserId());
  }

  function waitForReady() {
    if (apiReady()) {
      init();
    } else {
      setTimeout(waitForReady, 300);
    }
  }

  function init() {
    if (MD.initialized) return;
    MD.initialized = true;
    tryInject();
    // Navigation listeners are registered once at the bottom of the IIFE (navHandler)
    // to avoid duplicate firing. hashchange/popstate/pushState/replaceState all
    // funnel through navHandler which handles hide + tryInject.
    // Loaded straight on Discover/Activity: navHandler left it to us
    if (navHandler && overlayRouteParam()) navHandler();
  }

  function isHomePage() {
    var h = location.hash || '';
    if (h === '' || h === '#/') return true;
    // Accept query params — '#/home.html?tab=1' (Favorites) IS the home page.
    // Strict equality here used to make nav events tear down overlays that
    // were opened from the Favorites tab.
    return /^#\/home(\.html)?(\?|$)/.test(h);
  }

  var _tryInjectTimer = null;
  var _tryInjectRetries = 0;

  // Find the active (visible) view's tab slider — avoids stale hidden views
  function findActiveSlider() {
    var views = document.querySelectorAll('.view');
    for (var i = views.length - 1; i >= 0; i--) {
      var v = views[i];
      if (v.offsetParent !== null || v.style.display !== 'none') {
        var s = v.querySelector('.emby-tabs-slider');
        if (s) return s;
      }
    }
    // Fallback: last view in DOM (most recently added)
    if (views.length) {
      var s = views[views.length - 1].querySelector('.emby-tabs-slider');
      if (s) return s;
    }
    // Final fallback: unscoped query (for non-standard layouts)
    return document.querySelector('.emby-tabs-slider');
  }

  function tryInject() {
    if (window.TentacleStandAside && window.TentacleStandAside()) return; // TV layout
    if (_tryInjectTimer) { clearTimeout(_tryInjectTimer); _tryInjectTimer = null; }
    if (!isHomePage()) { _tryInjectRetries = 0; return; }
    var slider = findActiveSlider();
    if (!slider) {
      if (_tryInjectRetries < 20) {
        _tryInjectRetries++;
        _tryInjectTimer = setTimeout(tryInject, 300);
      }
      return;
    }
    _tryInjectRetries = 0;

    apiGet('TentacleDiscover/Config').then(function (cfg) {
      // The backend now always returns true (the global toggle is retired —
      // per-user toolbar config governs tab visibility); the C# proxy returns
      // false when the backend is unreachable, so this is a reachability check.
      MD.enabled = !!(cfg && cfg.discover_in_jellyfin === true);
      var existingTab = slider.querySelector('#mdDiscoverTab');
      if (MD.enabled && !existingTab) {
        addTab(slider);
      } else if (!MD.enabled && existingTab) {
        existingTab.remove();
        if (MD.active) hideDiscover();
      }
    }).catch(function () {
      MD.enabled = false;
    });

    // Always start background polling for navbar badge
    startBadgePolling();
  }

  // ── Tab button ──────────────────────────────────────────────────────
  function addTab(slider) {
    if (slider.querySelector('#mdDiscoverTab')) return;

    var title = document.createElement('div');
    title.classList.add('emby-button-foreground');
    title.textContent = 'Discover';

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute('is', 'emby-button');
    btn.classList.add('emby-tab-button', 'emby-button');
    btn.setAttribute('data-index', '99');
    btn.id = 'mdDiscoverTab';
    slider.appendChild(btn);
    btn.appendChild(title);

    btn.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopPropagation();
      // Go through the route so the URL reflects the overlay (back/refresh work)
      if ((location.hash || '').indexOf('tentacle=discover') === -1) {
        window.location.hash = '#/home.html?tentacle=discover';
      } else {
        showDiscover();
      }
    });

    slider.addEventListener('click', function (e) {
      var tabBtn = e.target.closest('.emby-tab-button');
      if (tabBtn && tabBtn.id !== 'mdDiscoverTab' && MD.active) {
        hideDiscover();
      }
    });
  }

  // ── API helpers ─────────────────────────────────────────────────────
  function apiGet(path) {
    return window.ApiClient.getJSON(window.ApiClient.getUrl(path));
  }

  function apiPost(path, body) {
    return window.ApiClient.fetch({
      url: window.ApiClient.getUrl(path),
      type: 'POST',
      dataType: 'json',
      contentType: 'application/json',
      data: JSON.stringify(body),
      headers: { accept: 'application/json' }
    }).catch(function (err) {
      // ApiClient.fetch rejects a non-2xx with the raw Response, which has no
      // .message, so every caller showed "Error: Failed". Surface the
      // server's/plugin's `detail` (or at least the HTTP status) instead.
      if (err && typeof err.json === 'function') {
        var status = err.status;
        return err.json().catch(function () { return null; }).then(function (b) {
          var e = new Error((b && b.detail) || ('Request failed (HTTP ' + status + ')'));
          e.status = status;
          throw e;
        });
      }
      throw (err instanceof Error) ? err : new Error('Could not reach the server');
    });
  }

  function esc(str) {
    if (!str) return '';
    var d = document.createElement('div');
    d.textContent = str;
    return d.innerHTML;
  }

  // Attribute-context escaping (escapes quotes, unlike esc()).
  function escAttr(str) {
    if (str == null) return '';
    return String(str).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  // "IMDb 8.0 · Rotten Tomatoes 94%" for a title ('' when neither is known)
  function mdScores(item) {
    return typeof TentacleScores !== 'undefined' ? TentacleScores.tentacleText(item) : '';
  }

  // A trailer address for a link or an embedded player: https on a known
  // video host only (as tentacle-details.js checks), otherwise null.
  function safeTrailerUrl(url) {
    if (!url) return null;
    var parsed;
    try { parsed = new URL(url, window.location.href); } catch (e) { return null; }
    if (parsed.protocol !== 'https:') return null;
    var host = parsed.hostname.toLowerCase();
    var allowed = ['www.youtube.com', 'youtube.com', 'youtube-nocookie.com', 'www.youtube-nocookie.com',
      'youtu.be', 'player.vimeo.com', 'vimeo.com', 'www.dailymotion.com', 'dailymotion.com'];
    for (var i = 0; i < allowed.length; i++) {
      if (host === allowed[i] || host.endsWith('.' + allowed[i])) return parsed.href;
    }
    return null;
  }

  // ════════════════════════════════════════════════════════════════════
  //  DISCOVER MODULE
  // ════════════════════════════════════════════════════════════════════

  function getOrCreateDiscoverOverlay() {
    var el = document.getElementById('mdDiscoverOverlay');
    if (el) return el;
    el = document.createElement('div');
    el.id = 'mdDiscoverOverlay';
    el.className = 'md-discover-overlay';
    el.style.display = 'none';
    document.body.appendChild(el);
    return el;
  }

  function showDiscover() {
    // Dismiss all other Tentacle overlays — only one should be visible at a time
    if (ACT.active) hideActivity();
    if (window.TentacleSearch && window.TentacleSearch.isActive && window.TentacleSearch.isActive()) window.TentacleSearch.hide();
    // Live TV / Favorites overlays sit at z-index 900 — anything opened under them is invisible
    if (window.TentacleLiveTV && window.TentacleLiveTV.isActive && window.TentacleLiveTV.isActive()) window.TentacleLiveTV.hide();
    if (window.TentacleFavorites && window.TentacleFavorites.isActive && window.TentacleFavorites.isActive()) window.TentacleFavorites.hide();

    MD.active = true;
    ++MD.generation;

    // Scope tab button query to active view's slider
    var activeSlider = findActiveSlider();
    if (activeSlider) {
      activeSlider.querySelectorAll('.emby-tab-button').forEach(function (b) {
        b.classList.remove('emby-tab-button-active');
      });
    }
    var btn = document.getElementById('mdDiscoverTab');
    if (btn) btn.classList.add('emby-tab-button-active');

    // Reset loaded flag if overlay was removed from DOM (SPA cleanup)
    if (MD.loaded && !document.getElementById('mdDiscoverOverlay')) {
      MD.loaded = false;
    }

    var overlay = getOrCreateDiscoverOverlay();
    overlay.style.display = 'block';

    var stale = MD.loadedAt && (Date.now() - MD.loadedAt > 5 * 60 * 1000);
    if (!MD.loaded || stale) {
      MD.loaded = true;
      MD.loadedAt = Date.now();
      renderDiscoverPage(overlay);
    }
  }

  function hideDiscover() {
    MD.active = false;
    MD.generation++;

    var btn = document.getElementById('mdDiscoverTab');
    if (btn) btn.classList.remove('emby-tab-button-active');

    var overlay = document.getElementById('mdDiscoverOverlay');
    if (overlay) overlay.style.display = 'none';
  }

  // ── Render discover page skeleton ───────────────────────────────────
  function renderDiscoverPage(container) {
    container.innerHTML =
      '<div class="md-discover-header">' +
        '<div class="md-discover-title">Discover</div>' +
        '<div class="md-filter-group">' +
          '<button class="md-filter-btn md-active" data-mdtype="movies">Movies</button>' +
          '<button class="md-filter-btn" data-mdtype="series">TV Shows</button>' +
        '</div>' +
      '</div>' +
      '<div class="md-section-tabs" id="mdSectionTabs"></div>' +
      '<div id="mdDiscoverContent" class="md-discover-content">' +
        '<div class="md-loading"><div class="md-spinner"></div><br>Loading...</div>' +
      '</div>';

    // Media type filter
    container.querySelectorAll('.md-filter-btn').forEach(function (b) {
      b.addEventListener('click', function () {
        container.querySelectorAll('.md-filter-btn').forEach(function (x) { x.classList.remove('md-active'); });
        b.classList.add('md-active');
        MD.mediaFilter = b.getAttribute('data-mdtype');
        if (MD.activeSection !== 'streaming' && MD.activeSection !== 'genres') MD.activeSection = null;
        fetchDiscoverData();
      });
    });

    fetchDiscoverData();
  }

  // ── Fetch discover sections ─────────────────────────────────────────
  function fetchDiscoverData() {
    var gen = MD.generation;
    MD.view++;
    var content = document.getElementById('mdDiscoverContent');
    if (content) content.innerHTML = '<div class="md-loading"><div class="md-spinner"></div><br>Loading...</div>';

    var typeParam = MD.mediaFilter === 'series' ? 'series' : 'movies';

    // Fetch discover items and activity data (for download badges) in parallel
    var itemsPromise = apiGet('TentacleDiscover/Items?type=' + typeParam + '&userId=' + window.ApiClient.getCurrentUserId());
    var activityPromise = apiGet('TentacleDiscover/Activity?userId=' + window.ApiClient.getCurrentUserId()).catch(function () {
      return { downloads: [], unreleased: [] };
    });

    Promise.all([itemsPromise, activityPromise]).then(function (results) {
      // Stale check — did user navigate away during the API call?
      if (gen !== MD.generation) return;

      var data = results[0];
      var activity = results[1];
      MD.activityData = activity;
      MD.sections = data.sections || [];

      // Dispatch activity count for navbar badge
      var actCount = activityCount(activity);
      window.dispatchEvent(new CustomEvent('tentacle-activity-count', { detail: actCount }));

      renderSectionTabs();
      if (MD.sections.length > 0) {
        var targetId = MD.activeSection || MD.sections[0].id;
        var found = targetId === 'streaming' || targetId === 'genres' || MD.sections.find(function (s) { return s.id === targetId; });
        if (!found) targetId = MD.sections[0].id;
        switchSection(targetId);
      } else {
        var c = document.getElementById('mdDiscoverContent');
        var why = failureMessage(data);
        if (c) c.innerHTML = '<div class="md-loading">' + (why ? esc(why) : 'No content found') + '</div>';
      }
    }).catch(function () {
      if (gen !== MD.generation) return;
      var c = document.getElementById('mdDiscoverContent');
      if (c) c.innerHTML = '<div class="md-loading">Failed to load discover content</div>';
    });
  }

  // ── Section tabs ────────────────────────────────────────────────────
  var SECTION_LABELS = {
    popular: 'Popular',
    now_playing: 'Now Playing',
    upcoming: 'Upcoming',
    on_the_air: 'On the Air',
    top_rated: 'Top Rated',
    missing: 'From My Lists',
  };

  function renderSectionTabs() {
    var tabsEl = document.getElementById('mdSectionTabs');
    if (!tabsEl || !MD.sections) return;

    tabsEl.innerHTML = MD.sections.map(function (sec) {
      var count = sec.items.length;
      return '<button class="md-section-tab" data-section="' + sec.id + '">' +
        esc(SECTION_LABELS[sec.id] || sec.title) +
        '<span class="md-section-count">' + count + '</span>' +
      '</button>';
    }).join('') +
      '<button class="md-section-tab" data-section="streaming">New on Streaming</button>' +
      '<button class="md-section-tab" data-section="genres">Genres</button>';

    tabsEl.querySelectorAll('.md-section-tab').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchSection(btn.getAttribute('data-section'));
      });
    });
  }

  function switchSection(sectionId) {
    MD.activeSection = sectionId;
    MD.view++;

    document.querySelectorAll('.md-section-tab').forEach(function (btn) {
      btn.classList.toggle('md-section-active', btn.getAttribute('data-section') === sectionId);
    });

    if (sectionId === 'streaming') { renderStreaming(); return; }
    if (sectionId === 'genres') { renderGenres(); return; }
    if (sectionId === 'missing') { renderLists(); return; }

    var section = MD.sections && MD.sections.find(function (s) { return s.id === sectionId; });
    if (!section) return;

    renderGrid(section);
  }

  // ── New on Streaming ────────────────────────────────────────────────
  function renderStreaming() {
    var content = document.getElementById('mdDiscoverContent');
    if (!content) return;
    var gen = MD.generation;

    function paint() {
      var provs = MD.streamingProviders || [];
      if (!provs.length) {
        content.innerHTML = '<div class="md-loading">No streaming services configured.</div>';
        return;
      }
      if (!MD.streamingActive || !provs.find(function (p) { return p.slug === MD.streamingActive; })) {
        MD.streamingActive = provs[0].slug;
      }
      var pills = '<div class="md-stream-pills">' + provs.map(function (p) {
        var on = p.slug === MD.streamingActive ? ' md-stream-pill-active' : '';
        return '<button class="md-stream-pill' + on + '" data-prov="' + escAttr(p.slug) + '">' + esc(p.name) + '</button>';
      }).join('') + '</div>';
      content.innerHTML = pills + '<div id="mdStreamGrid"><div class="md-loading"><div class="md-spinner"></div><br>Loading...</div></div>';
      content.querySelectorAll('.md-stream-pill').forEach(function (btn) {
        btn.addEventListener('click', function () {
          MD.streamingActive = btn.getAttribute('data-prov');
          renderStreaming();
        });
      });
      var typeParam = MD.mediaFilter === 'series' ? 'series' : 'movies';
      // A later pill, tab or type switch reuses #mdStreamGrid: an answer for
      // the earlier one must not land in it.
      var view = ++MD.view;
      apiGet('TentacleDiscover/Streaming?provider=' + encodeURIComponent(MD.streamingActive) + '&type=' + typeParam + '&userId=' + window.ApiClient.getCurrentUserId())
        .then(function (data) {
          if (gen !== MD.generation || view !== MD.view) return;
          MD.streamingSection = { id: 'streaming', items: (data && data.items) || [], failure: failureMessage(data) };
          var wrap = document.getElementById('mdStreamGrid');
          if (wrap) renderGrid(MD.streamingSection, wrap);
        })
        .catch(function () {
          if (gen !== MD.generation || view !== MD.view) return;
          var wrap = document.getElementById('mdStreamGrid');
          if (wrap) wrap.innerHTML = '<div class="md-loading">Failed to load.</div>';
        });
    }

    if (!MD.streamingProviders) {
      apiGet('TentacleDiscover/Providers?userId=' + window.ApiClient.getCurrentUserId())
        .then(function (data) { MD.streamingProviders = (data && data.providers) || []; if (gen === MD.generation && MD.activeSection === 'streaming') paint(); })
        .catch(function () { MD.streamingProviders = []; if (gen === MD.generation && MD.activeSection === 'streaming') paint(); });
    } else {
      paint();
    }
  }

  // ── Grid rendering ──────────────────────────────────────────────────
  function renderGrid(section, target) {
    var content = target || document.getElementById('mdDiscoverContent');
    if (!content) return;

    var items = section.items || [];
    if (!items.length) {
      content.innerHTML = '<div class="md-loading">' + (section.failure ? esc(section.failure) : 'No content in this section') + '</div>';
      return;
    }

    content.innerHTML = '<div class="md-discover-grid">' +
      items.map(function (item) {
        var poster = item.poster_path
          ? '<img src="' + escAttr(_imgUrl(item.poster_path, 'w185')) + '" loading="lazy" onerror="this.style.display=\'none\'">'
          : '<div class="md-card-poster-placeholder">&#9707;</div>';
        var dlInfo = getDownloadInfo(item.tmdb_id);
        var ulInfo = !dlInfo ? getUnreleasedInfo(item.tmdb_id) : null;
        var badge, addBtn;
        if (dlInfo) {
          var pct = (dlInfo.progress || 0).toFixed(1);
          var statusText = dlInfo.status === 'importing' ? 'Importing' : dlInfo.status === 'queued' ? 'Queued' : dlInfo.status === 'paused' ? 'Paused' : dlInfo.status === 'stuck' ? 'Stuck' : dlInfo.status === 'import_blocked' ? 'Import blocked' : 'Downloading ' + pct + '%';
          badge = '<div class="md-card-badge md-badge-downloading">' + statusText + '</div>';
          addBtn = '';
        } else if (item.in_library) {
          badge = '<div class="md-card-badge md-badge-inlib">In Library</div>';
          addBtn = '';
        } else if (ulInfo) {
          badge = '<div class="md-card-badge md-badge-unreleased">Awaiting Release</div>';
          addBtn = '';
        } else if (item.requested) {
          // In Radarr/Sonarr but no file yet (searching / no release found)
          badge = '<div class="md-card-badge md-badge-requested">' + (item.media_type === 'series' ? 'In Sonarr' : 'In Radarr') + '</div>';
          addBtn = '';
        } else {
          badge = '<div class="md-card-badge md-badge-type">' + (item.media_type === 'movie' ? 'Movie' : 'Show') + '</div>';
          addBtn = '<button class="md-card-add" data-tmdb="' + (item.tmdb_id || 0) + '" data-tvdb="' + (item.tvdb_id || 0) + '">+</button>';
        }
        var listTag = item.list_name
          ? '<div class="md-card-list-tag">' + esc(item.list_name) + '</div>'
          : '';
        return '<div class="md-card" data-tmdb="' + (item.tmdb_id || 0) + '" data-tvdb="' + (item.tvdb_id || 0) + '" data-type="' + (item.media_type || 'movie') + '">' +
          '<div class="md-card-poster">' + poster + badge + addBtn + '</div>' +
          '<div class="md-card-info">' +
            '<div class="md-card-title">' + esc(item.title) + '</div>' +
            '<div class="md-card-meta">' + esc([item.year || '\u2014', mdScores(item)].filter(Boolean).join(' \u00b7 ')) + '</div>' +
            listTag +
          '</div></div>';
      }).join('') +
    '</div>';

    // Card click -> detail modal
    content.querySelectorAll('.md-card').forEach(function (card) {
      card.addEventListener('click', function (e) {
        if (e.target.closest('.md-card-add')) return;
        var tmdb = parseInt(card.getAttribute('data-tmdb'), 10) || 0;
        var tvdb = parseInt(card.getAttribute('data-tvdb'), 10) || 0;
        var item = findItem(tmdb, tvdb, card.getAttribute('data-type'));
        if (item) showDetailModal(item);
      });
    });

    // Add button click -> detail modal
    content.querySelectorAll('.md-card-add').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        var tmdb = parseInt(btn.getAttribute('data-tmdb'), 10) || 0;
        var tvdb = parseInt(btn.getAttribute('data-tvdb'), 10) || 0;
        var card = btn.closest('.md-card');
        var item = findItem(tmdb, tvdb, card && card.getAttribute('data-type'));
        if (item) showDetailModal(item);
      });
    });
  }

  // ── From My Lists ───────────────────────────────────────────────────
  function renderLists() {
    var content = document.getElementById('mdDiscoverContent');
    if (!content) return;
    var gen = MD.generation;
    var typeParam = MD.mediaFilter === 'series' ? 'series' : 'movies';

    function paint() {
      var lists = MD.missingLists || [];
      var tabs = [{ id: 'all', name: 'All' }].concat(lists.map(function (l) { return { id: String(l.id), name: l.name }; }));
      if (!tabs.find(function (t) { return t.id === MD.missingActive; })) MD.missingActive = 'all';
      var pills = '<div class="md-stream-pills">' + tabs.map(function (t) {
        var on = t.id === MD.missingActive ? ' md-stream-pill-active' : '';
        return '<button class="md-stream-pill' + on + '" data-list="' + esc(t.id) + '">' + esc(t.name) + '</button>';
      }).join('') + '</div>';
      content.innerHTML = pills + '<div id="mdStreamGrid"><div class="md-loading"><div class="md-spinner"></div><br>Loading...</div></div>';
      content.querySelectorAll('.md-stream-pill').forEach(function (btn) {
        btn.addEventListener('click', function () {
          MD.missingActive = btn.getAttribute('data-list');
          renderLists();
        });
      });
      var view = ++MD.view;
      apiGet('TentacleDiscover/ListMissing?list_id=' + encodeURIComponent(MD.missingActive) + '&type=' + typeParam + '&userId=' + window.ApiClient.getCurrentUserId())
        .then(function (data) {
          if (gen !== MD.generation || view !== MD.view) return;
          MD.missingSection = { id: 'missing', items: (data && data.items) || [], failure: failureMessage(data) };
          var wrap = document.getElementById('mdStreamGrid');
          if (wrap) renderGrid(MD.missingSection, wrap);
        })
        .catch(function () {
          if (gen !== MD.generation || view !== MD.view) return;
          var wrap = document.getElementById('mdStreamGrid');
          if (wrap) wrap.innerHTML = '<div class="md-loading">Failed to load.</div>';
        });
    }

    if (!MD.missingLists || MD.missingListType !== typeParam) {
      apiGet('TentacleDiscover/Lists?type=' + typeParam + '&userId=' + window.ApiClient.getCurrentUserId())
        .then(function (data) { MD.missingLists = (data && data.lists) || []; MD.missingListType = typeParam; if (gen === MD.generation && MD.activeSection === 'missing') paint(); })
        .catch(function () { MD.missingLists = []; MD.missingListType = typeParam; if (gen === MD.generation && MD.activeSection === 'missing') paint(); });
    } else {
      paint();
    }
  }

  // ── Genres ──────────────────────────────────────────────────────────
  function renderGenres() {
    var content = document.getElementById('mdDiscoverContent');
    if (!content) return;
    var gen = MD.generation;
    var typeParam = MD.mediaFilter === 'series' ? 'series' : 'movies';

    function paint() {
      var genres = MD.genreList || [];
      if (!genres.length) {
        content.innerHTML = '<div class="md-loading">No genres available.</div>';
        return;
      }
      if (!MD.genreActive || !genres.find(function (g) { return g.id === MD.genreActive; })) {
        MD.genreActive = genres[0].id;
      }
      function modeBtn(m, label) {
        var on = MD.genreMode === m ? ' md-stream-pill-active' : '';
        return '<button class="md-stream-pill md-genre-mode' + on + '" data-mode="' + m + '">' + label + '</button>';
      }
      var modeRow = '<div class="md-genre-modes">' + modeBtn('top_rated', 'Top Rated') + modeBtn('new', 'Newly Released') + '</div>';
      var genrePills = '<div class="md-stream-pills">' + genres.map(function (g) {
        var on = g.id === MD.genreActive ? ' md-stream-pill-active' : '';
        return '<button class="md-stream-pill' + on + '" data-genre="' + g.id + '">' + esc(g.name) + '</button>';
      }).join('') + '</div>';
      content.innerHTML = modeRow + genrePills + '<div id="mdStreamGrid"><div class="md-loading"><div class="md-spinner"></div><br>Loading...</div></div>';
      content.querySelectorAll('.md-genre-mode').forEach(function (btn) {
        btn.addEventListener('click', function () {
          MD.genreMode = btn.getAttribute('data-mode');
          renderGenres();
        });
      });
      content.querySelectorAll('.md-stream-pills .md-stream-pill').forEach(function (btn) {
        if (btn.classList.contains('md-genre-mode')) return;
        btn.addEventListener('click', function () {
          MD.genreActive = parseInt(btn.getAttribute('data-genre'), 10);
          renderGenres();
        });
      });
      var view = ++MD.view;
      apiGet('TentacleDiscover/Genre?genre_id=' + MD.genreActive + '&type=' + typeParam + '&mode=' + MD.genreMode + '&userId=' + window.ApiClient.getCurrentUserId())
        .then(function (data) {
          if (gen !== MD.generation || view !== MD.view) return;
          MD.genreSection = { id: 'genres', items: (data && data.items) || [], failure: failureMessage(data) };
          var wrap = document.getElementById('mdStreamGrid');
          if (wrap) renderGrid(MD.genreSection, wrap);
        })
        .catch(function () {
          if (gen !== MD.generation || view !== MD.view) return;
          var wrap = document.getElementById('mdStreamGrid');
          if (wrap) wrap.innerHTML = '<div class="md-loading">Failed to load.</div>';
        });
    }

    if (!MD.genreList || MD.genreListType !== typeParam) {
      apiGet('TentacleDiscover/Genres?type=' + typeParam + '&userId=' + window.ApiClient.getCurrentUserId())
        .then(function (data) { MD.genreList = (data && data.genres) || []; MD.genreListType = typeParam; if (gen === MD.generation && MD.activeSection === 'genres') paint(); })
        .catch(function () { MD.genreList = []; MD.genreListType = typeParam; if (gen === MD.generation && MD.activeSection === 'genres') paint(); });
    } else {
      paint();
    }
  }

  function findItem(tmdbId, tvdbId, mediaType) {
    // The grid on screen first: an older From My Lists / Genres / Streaming
    // answer stays in memory, and a movie and a show can share a TMDB number.
    var byTab = { missing: MD.missingSection, genres: MD.genreSection, streaming: MD.streamingSection };
    var pools = [];
    var current = byTab[MD.activeSection] ||
      (MD.sections && MD.sections.find(function (s) { return s.id === MD.activeSection; }));
    if (current) pools.push(current.items || []);
    [MD.missingSection, MD.genreSection, MD.streamingSection].forEach(function (sec) { if (sec) pools.push(sec.items || []); });
    (MD.sections || []).forEach(function (sec) { pools.push(sec.items || []); });
    for (var p = 0; p < pools.length; p++) {
      for (var i = 0; i < pools[p].length; i++) {
        var it = pools[p][i];
        if (mediaType && (it.media_type || 'movie') !== mediaType) continue;
        if ((tmdbId && (it.tmdb_id || 0) === tmdbId) || (tvdbId && (it.tvdb_id || 0) === tvdbId)) return it;
      }
    }
    return null;
  }

  function getDownloadInfo(tmdbId) {
    if (!tmdbId || !MD.activityData || !MD.activityData.downloads) return null;
    return MD.activityData.downloads.find(function (dl) { return dl.tmdb_id == tmdbId; }) || null;
  }

  function getUnreleasedInfo(tmdbId) {
    if (!tmdbId || !MD.activityData || !MD.activityData.unreleased) return null;
    return MD.activityData.unreleased.find(function (u) { return u.tmdb_id == tmdbId; }) || null;
  }

  // ── Detail Modal ────────────────────────────────────────────────────
  function showDetailModal(item) {
    var mediaType = item.media_type === 'series' ? 'series' : 'movie';
    var detailUrl = (item.tmdb_id && item.tmdb_id > 0)
      ? 'TentacleDiscover/Detail/' + mediaType + '/' + item.tmdb_id
      : 'TentacleDiscover/DetailTvdb/' + (item.tvdb_id || 0);
    apiGet(detailUrl).then(function (details) {
      if (details && !details.error) {
        item.overview = details.overview || item.overview || '';
        item.rating = details.rating || item.rating;
        if (details.imdb_rating != null) item.imdb_rating = details.imdb_rating;
        if (details.rt_score != null) item.rt_score = details.rt_score;
        item.backdrop_path = details.backdrop_path || item.backdrop_path || null;
        item.year = details.year || item.year;
        if (details.trailer_url) item.trailer_url = details.trailer_url;
        if (details.library_source) item.library_source = details.library_source;
        if (details.in_sonarr) item.in_sonarr = true;
        // Exact Jellyfin item id resolved server-side by TMDB id, so "Watch"
        // works for VOD titles (whose rows carry no stored id).
        if (details.jellyfin_item_id) item.jellyfin_item_id = details.jellyfin_item_id;
        // In Radarr/Sonarr with no file yet: show search/remove, not "Add to …".
        if (details.requested !== undefined && !item._fromSearching) item.requested = details.requested;
        if (details.can_manage !== undefined && !item._fromSearching) item.can_manage = details.can_manage;
        // Family: a request of theirs waiting for an admin, and whether theirs
        // wait at all ("ask": the button reads "Request"). Older servers: none.
        item.request = details.request || null;
        item.request_mode = details.request_mode || 'direct';
        // Opened from Activity → Searching: it IS still being searched for, even
        // when some episodes are already downloaded — keep that state so Search
        // again / Remove are offered (Remove then deletes the downloaded ones too).
        if (details.in_library !== undefined && !item._fromSearching) {
          item.in_library = details.in_library;
          // Update the grid card badge if in_library changed
          if (details.in_library) {
            var cardSelector = (item.tmdb_id && item.tmdb_id > 0)
              ? '.md-card[data-tmdb="' + item.tmdb_id + '"]'
              : '.md-card[data-tvdb="' + (item.tvdb_id || 0) + '"]';
            var card = document.querySelector(cardSelector);
            if (card) {
              var oldBadge = card.querySelector('.md-card-badge');
              if (oldBadge && !oldBadge.classList.contains('md-badge-inlib')) {
                oldBadge.className = 'md-card-badge md-badge-inlib';
                oldBadge.textContent = 'In Library';
              }
              var addBtn = card.querySelector('.md-card-add');
              if (addBtn) addBtn.remove();
            }
          }
        }
      }
      renderModal(item);
    }).catch(function () {
      renderModal(item);
    });
  }

  function renderModal(item) {
    var old = document.getElementById('mdDetailModal');
    if (old) old.remove();
    MD._currentItem = item;

    var backdrop = item.backdrop_path
      ? '<img src="' + escAttr(_imgUrl(item.backdrop_path, 'w780')) + '">'
      : '';

    var downloadSection = '';
    var modalDlInfo = getDownloadInfo(item.tmdb_id);
    if (modalDlInfo) {
      var dlPct = (modalDlInfo.progress || 0).toFixed(1);
      var dlStatus = modalDlInfo.status === 'importing' ? 'Importing...' : modalDlInfo.status === 'queued' ? 'Queued' : modalDlInfo.status === 'paused' ? 'Paused' : modalDlInfo.status === 'stuck' ? 'Stuck' : modalDlInfo.status === 'import_blocked' ? 'Import blocked' : 'Downloading ' + dlPct + '%';
      var dlEta = modalDlInfo.eta ? ' \u00b7 ETA ' + modalDlInfo.eta : '';
      var dlSize = modalDlInfo.size_remaining ? ' \u00b7 ' + modalDlInfo.size_remaining + ' left' : '';
      downloadSection =
        '<div class="md-inlib-row">' +
          '<div class="md-downloading-badge">' + dlStatus + dlEta + dlSize + '</div>' +
        '</div>';
    } else if (getUnreleasedInfo(item.tmdb_id)) {
      var ulItem = getUnreleasedInfo(item.tmdb_id);
      var ulLabel = ulItem.release_date ? (ulItem.release_type && ulItem.release_type !== 'TBA' ? ulItem.release_type + ' release: ' + ulItem.release_date : ulItem.release_date) : 'No date yet';
      downloadSection =
        '<div class="md-inlib-row">' +
          '<div class="md-unreleased-badge">\u23F3 Awaiting Release</div>' +
          '<div class="md-unreleased-date">' + esc(ulLabel) + '</div>' +
        '</div>';
    } else if (item.in_library) {
      var isSonarr = item.media_type === 'series' && (item.library_source === 'sonarr' || !!item.in_sonarr);
      var isVod = item.media_type === 'series' && !isSonarr && item.library_source && item.library_source.indexOf('provider_') === 0;
      var isSeries = isSonarr || isVod;
      downloadSection =
        '<div class="md-inlib-row">' +
          '<div class="md-inlib-badge">\u2713 Already in library</div>' +
          '<button id="mdViewInLibrary" class="md-view-library-btn">' +
            (isSeries ? 'Watch' : 'View in Library') +
          '</button>' +
        '</div>' +
        '<div id="mdManageSection" style="display:none">' +
          '<div class="md-ep-picker">' +
            '<div class="md-ep-picker-header">' +
              '<span>Episodes</span>' +
              '<span><button class="md-ep-btn" onclick="window._mdEpSelectAll()">All</button>' +
              '<button class="md-ep-btn" onclick="window._mdEpSelectNone()">None</button></span>' +
            '</div>' +
            '<div id="mdEpSeasons" class="md-ep-seasons"></div>' +
          '</div>' +
          '<div id="mdDownloadMoreQuality" style="display:none;margin-top:8px">' +
            '<label style="font-size:12px;color:rgba(255,255,255,.6)">Quality Profile</label>' +
            '<select id="mdDownloadMoreProfile" class="md-select" style="margin-top:4px"></select>' +
          '</div>' +
          '<div style="margin-top:10px;display:flex;gap:8px;justify-content:flex-end">' +
            '<button id="mdManageSaveBtn" class="md-download-btn" style="font-size:13px;padding:8px 20px">Save Changes</button>' +
          '</div>' +
          '<div id="mdDownloadStatus" class="md-download-status"></div>' +
        '</div>';
    } else if (item.requested) {
      // In Radarr/Sonarr but no file yet — adding it again makes no sense;
      // offer what you would otherwise have to do in Radarr/Sonarr by hand.
      var reqArr = item.media_type === 'series' ? 'Sonarr' : 'Radarr';
      downloadSection =
        '<div class="md-inlib-row">' +
          '<div class="md-requested-badge">⏳ In ' + reqArr + ' — searching for release</div>' +
        '</div>' +
        (item.can_manage
          ? '<div class="md-arr-why">' +
              (item.check ? '<div class="md-arr-why-summary">' + esc(item.check.summary) + '</div>' : '') +
              '<button id="mdArrWhyBtn" class="md-arr-link" type="button">' +
                (item.check ? 'See the releases and pick one' : 'Why hasn\u2019t it downloaded? Check now') + '</button>' +
              '<div id="mdArrWhy" class="md-arr-why-body" style="display:none"></div>' +
            '</div>'
          : '') +
        (item.can_manage
          ? '<div class="md-download-row" style="margin-top:12px">' +
              '<button id="mdArrSearchBtn" class="md-download-btn">Search again</button>' +
              (item.media_type === 'series'
                ? '<button id="mdArrStopBtn" class="md-download-btn md-arr-stop-btn">' + esc(stopLabel(item, null)) + '</button>'
                : '') +
              (item.media_type === 'series' ? '' : '<button id="mdArrRemoveBtn" class="md-download-btn md-arr-remove-btn">' + esc(removeLabel(item)) + '</button>') +
            '</div>' +
            (item.media_type === 'series' && (item.missing_labels || []).length > 1
              ? '<div class="md-arr-choose">' +
                  '<button id="mdArrChooseBtn" class="md-arr-link" type="button">Choose episodes\u2026</button>' +
                  '<div id="mdArrChooseList" class="md-arr-choose-list" style="display:none">' +
                    item.missing_labels.map(function (l) {
                      return '<label class="md-arr-choose-row"><input type="checkbox" checked value="' + escAttr(l) + '"> ' + esc(l) + '</label>';
                    }).join('') +
                  '</div>' +
                '</div>'
              : '') +
            (item.media_type === 'series' && item.episodes_on_disk > 0
              ? '<div class="md-arr-note">Stopping keeps the ' + item.episodes_on_disk + ' downloaded episode' +
                  (item.episodes_on_disk === 1 ? '' : 's') + ' and new episodes as they air. Undo it from Manage Episodes.</div>'
              : '') +
            // Shows: deleting sits apart, below the safe actions.
            (item.media_type === 'series'
              ? '<div class="md-download-row" style="margin-top:12px">' +
                  '<button id="mdArrRemoveBtn" class="md-download-btn md-arr-remove-btn">' + esc(removeLabel(item)) + '</button>' +
                '</div>'
              : '') +
            '<div id="mdDownloadStatus" class="md-download-status"></div>'
          : '');
    } else if (item.request && item.request.status === 'pending') {
      downloadSection =
        '<div class="md-inlib-row">' +
          '<div class="md-requested-badge">\u23F3 Asked \u2014 waiting for approval</div>' +
        '</div>';
    } else {
      var isSeries = item.media_type === 'series';
      var arrLabel = isSeries ? 'Sonarr' : 'Radarr';
      var asking = item.request_mode === 'ask';
      var monitorSelect = isSeries
        ? '<select id="mdMonitorSelect" class="md-select">' +
            '<option value="all">All Episodes (including future)</option>' +
            '<option value="firstSeason">First Season</option>' +
            '<option value="lastSeason">Last Season</option>' +
            '<option value="pilot">Pilot Only</option>' +
            '<option value="custom">Pick Episodes...</option>' +
          '</select>'
        : '';
      var episodePicker = isSeries
        ? '<div id="mdEpisodePicker" class="md-ep-picker" style="display:none">' +
            '<div class="md-ep-picker-header">' +
              '<span>Episodes</span>' +
              '<span><button class="md-ep-btn" onclick="window._mdEpSelectAll()">All</button>' +
              '<button class="md-ep-btn" onclick="window._mdEpSelectNone()">None</button></span>' +
            '</div>' +
            '<div id="mdEpSeasons" class="md-ep-seasons"></div>' +
          '</div>'
        : '';
      var declined = item.request && item.request.status === 'declined'
        ? '<div class="md-arr-note">' + esc(item.request.decided_by || 'Your admin') + ' said no last time' +
            (item.request.note ? ': ' + esc(item.request.note) : '.') + '</div>'
        : '';
      downloadSection = declined +
        '<div class="md-download-row">' +
          // Family members don't pick quality: the admin's default is used.
          '<select id="mdProfileSelect" class="md-select"' + (asking ? ' style="display:none"' : '') + '><option>Loading...</option></select>' +
          monitorSelect +
          '<button id="mdDownloadBtn" class="md-download-btn">' + (asking ? 'Request' : 'Add to ' + arrLabel) + '</button>' +
        '</div>' +
        episodePicker +
        // "Add to my favourites too" (#956): off each time; set when it arrives.
        (item.tmdb_id > 0
          ? '<label class="md-fav-row"><input type="checkbox" id="mdFavouriteToo"> Add to my favourites too</label>'
          : '') +
        '<div id="mdDownloadStatus" class="md-download-status"></div>';
    }

    var trailerBtn = item.trailer_url
      ? '<button id="mdTrailerBtn" class="md-trailer-btn">' +
          '<svg viewBox="0 0 24 24" fill="currentColor" width="16" height="16" style="vertical-align:-2px"><path d="M8 5v14l11-7z"/></svg> Trailer' +
        '</button>'
      : '';

    var overlay = document.createElement('div');
    overlay.id = 'mdDetailModal';
    overlay.className = 'md-modal-overlay';
    overlay.innerHTML =
      '<div class="md-modal">' +
        '<button class="md-modal-close">&times;</button>' +
        '<div class="md-modal-backdrop">' + backdrop + '<div class="md-modal-backdrop-gradient"></div></div>' +
        '<div class="md-modal-body">' +
          '<div class="md-modal-title">' + esc(item.title) + '</div>' +
          '<div class="md-modal-subtitle">' + (item.year || '') + ' \u00b7 ' + (item.media_type === 'movie' ? 'Movie' : 'TV Show') + (mdScores(item) ? ' \u00b7 ' + esc(mdScores(item)) : '') + trailerBtn + '</div>' +
          (item.overview ? '<div class="md-modal-overview">' + esc(item.overview) + '</div>' : '') +
          downloadSection +
        '</div>' +
      '</div>';

    document.body.appendChild(overlay);
    requestAnimationFrame(function () { overlay.classList.add('md-visible'); });

    overlay.querySelector('.md-modal-close').addEventListener('click', closeModal);
    overlay.addEventListener('click', function (e) {
      if (e.target === overlay) closeModal();
    });

    var trailerBtnEl = overlay.querySelector('#mdTrailerBtn');
    if (trailerBtnEl && item.trailer_url) {
      trailerBtnEl.addEventListener('click', function (e) {
        e.stopPropagation();
        playDiscoverTrailer(item.trailer_url, item.title);
      });
    }

    if (!item.in_library && item.requested) {
      wireArrActions(overlay, item);
    } else if (item.in_library) {
      var viewBtn = overlay.querySelector('#mdViewInLibrary');
      if (viewBtn) {
        viewBtn.addEventListener('click', function () {
          viewBtn.disabled = true;
          viewBtn.textContent = 'Finding\u2026';
          findJellyfinItem(item).then(function (itemId) {
            if (itemId) {
              closeModal();
              var itemType = item.media_type === 'series' ? 'Series' : 'Movie';
              if (window.TentacleDetails && window.TentacleDetails.show) {
                window.TentacleDetails.show(itemId, itemType);
              } else {
                window.location.hash = '#/details?id=' + itemId;
              }
            } else {
              viewBtn.textContent = 'Not found';
              viewBtn.disabled = true;
            }
          });
        });
      }
      // Auto-expand episode picker for in-library series
      var isSonarrSeries = item.media_type === 'series' && (item.library_source === 'sonarr' || !!item.in_sonarr);
      var isVodSeries = item.media_type === 'series' && !isSonarrSeries && item.library_source && item.library_source.indexOf('provider_') === 0;
      if (isSonarrSeries) {
        _mdLoadManageEpisodes(item);
      } else if (isVodSeries) {
        _mdLoadDownloadMore(item);
      }
    } else if (!item.requested) {
      loadDownloadOptions(item);
      var monitorSel = overlay.querySelector('#mdMonitorSelect');
      if (monitorSel) {
        MD._epSeasons = [];
        MD._epLoaded = {};
        monitorSel.addEventListener('change', function () {
          var picker = document.getElementById('mdEpisodePicker');
          if (!picker) return;
          if (monitorSel.value !== 'custom') { picker.style.display = 'none'; return; }
          picker.style.display = 'block';
          if (MD._epSeasons.length > 0) return;
          var container = document.getElementById('mdEpSeasons');
          container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Loading seasons...</div>';
          var seasonsUrl = (item.tmdb_id && item.tmdb_id > 0)
            ? 'TentacleDiscover/Seasons/' + item.tmdb_id
            : 'TentacleDiscover/SeasonsTvdb/' + (item.tvdb_id || 0);
          apiGet(seasonsUrl).then(function (data) {
            MD._epSeasons = (data.seasons || []).filter(function (s) { return s.season_number > 0; });
            _mdRenderSeasons();
          }).catch(function () {
            container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Failed to load</div>';
          });
        });
      }
    }

    MD._pendingAction = null;
  }

  // ── Search again / Remove for a requested title ─────────────────────
  function arrTitleBody(item) {
    return {
      media_type: item.media_type === 'series' ? 'series' : 'movie',
      tmdb_id: item.tmdb_id > 0 ? item.tmdb_id : 0,
      tvdb_id: item.tvdb_id || 0,
    };
  }

  function stopLabel(item, chosen) {
    var n = chosen ? chosen.length : (item.missing_episodes || 0);
    if (n === 1) return 'Stop looking for ' + (chosen ? chosen[0] : (item.missing_labels || [])[0] || '1 episode');
    return n ? 'Stop looking for ' + n + (chosen ? ' chosen' : ' missing') + ' episodes' : 'Stop looking for missing episodes';
  }

  function removeLabel(item) {
    if (item.media_type === 'series' && item.episodes_on_disk > 0) {
      return 'Delete whole show (' + item.episodes_on_disk + ' episode' + (item.episodes_on_disk === 1 ? '' : 's') + ' on disk)';
    }
    return 'Remove from ' + (item.media_type === 'series' ? 'Sonarr' : 'Radarr');
  }

  function fmtSize(b) {
    if (!b) return '';
    return b >= 1073741824 ? (b / 1073741824).toFixed(1) + ' GB' : Math.round(b / 1048576) + ' MB';
  }

  function checkedAgo(iso) {
    var ms = iso ? Date.now() - new Date(iso).getTime() : 0;
    return ms >= 60000 ? 'checked ' + waitedFor(iso) + ' ago' : 'checked just now';
  }

  // "Why hasn't it downloaded?": Radarr/Sonarr's interactive search summed up,
  // and the releases to pick from (including ones the profile turned down).
  function wireWhy(overlay, item, afterChange) {
    var btn = overlay.querySelector('#mdArrWhyBtn');
    var body = overlay.querySelector('#mdArrWhy');
    if (!btn || !body) return;
    var data = null, busy = false;
    var load = function (fresh) {
      btn.style.display = 'none';
      body.style.display = '';
      body.innerHTML = '<div class="md-arr-why-wait">Asking your indexers\u2026 this can take up to a minute.</div>';
      var req = arrTitleBody(item);
      req.fresh = !!fresh;
      apiPost('TentacleDiscover/ArrCheck', req).then(function (d) {
        data = d;
        var summary = overlay.querySelector('.md-arr-why-summary');
        if (summary) summary.remove();
        body.innerHTML =
          '<div class="md-arr-why-summary">' + esc(d.summary) + '</div>' +
          '<div class="md-arr-why-meta">' + (d.scope ? esc(d.scope) + ' \u00b7 ' : '') + esc(checkedAgo(d.checked_at)) +
            ' \u00b7 <button class="md-arr-link" type="button" data-why-again>Check again</button></div>' +
          '<div class="md-arr-rel-list">' + (d.releases || []).map(function (r, i) {
            var facts = [r.quality, fmtSize(r.size_bytes),
              r.protocol === 'torrent' && r.seeders != null ? r.seeders + ' seeders' : r.protocol,
              r.languages, r.indexer].filter(Boolean).map(esc).join(' \u00b7 ');
            return '<div class="md-arr-rel' + (r.rejected ? ' md-arr-rel-rejected' : '') + '">' +
              '<div class="md-arr-rel-info">' +
                '<div class="md-arr-rel-title">' + esc(r.title) + '</div>' +
                '<div class="md-arr-rel-facts">' + facts + '</div>' +
                (r.rejected ? '<div class="md-arr-rel-why" title="' + escAttr((r.raw_reasons || []).join('\n')) + '">' + esc((r.reasons || []).join(', ') || 'rejected') + '</div>' : '') +
              '</div>' +
              '<button class="md-download-btn md-arr-rel-btn" type="button" data-rel="' + i + '">' + (r.rejected ? 'Download anyway' : 'Download') + '</button>' +
            '</div>';
          }).join('') + '</div>';
      }).catch(function (e) {
        body.innerHTML = '<div class="md-arr-why-summary md-arr-why-error">' + esc(e.message || 'The check failed') + '</div>' +
          '<button class="md-arr-link" type="button" data-why-again>Try again</button>';
      });
    };
    btn.addEventListener('click', function () { load(false); });
    body.addEventListener('click', function (e) {
      if (e.target.closest('[data-why-again]')) { load(true); return; }
      var b = e.target.closest('[data-rel]');
      if (!b || !data || busy) return;
      var r = data.releases[parseInt(b.getAttribute('data-rel'), 10)];
      busy = true;
      b.disabled = true;
      b.textContent = 'Sending\u2026';
      var req = arrTitleBody(item);
      req.guid = r.guid;
      req.indexer_id = r.indexer_id;
      apiPost('TentacleDiscover/ArrGrab', req).then(function (res) {
        var status = overlay.querySelector('#mdDownloadStatus');
        if (status) { status.textContent = (res && res.message) || 'Sent to your download client'; status.style.color = 'rgb(80, 190, 130)'; }
        afterChange();
        setTimeout(closeModal, 1500);
      }).catch(function (err) {
        busy = false;
        b.disabled = false;
        b.textContent = r.rejected ? 'Download anyway' : 'Download';
        var status = overlay.querySelector('#mdDownloadStatus');
        if (status) { status.textContent = err.message || 'Download failed'; status.style.color = '#f87171'; }
      });
    });
  }

  function wireArrActions(overlay, item) {
    var status = overlay.querySelector('#mdDownloadStatus');
    var searchBtn = overlay.querySelector('#mdArrSearchBtn');
    var removeBtn = overlay.querySelector('#mdArrRemoveBtn');
    var stopBtn = overlay.querySelector('#mdArrStopBtn');
    var chooseBtn = overlay.querySelector('#mdArrChooseBtn');
    var chooseList = overlay.querySelector('#mdArrChooseList');
    var onDisk = item.media_type === 'series' && item.episodes_on_disk > 0;
    var say = function (text, ok) {
      if (!status) return;
      status.textContent = text;
      status.style.color = ok ? 'rgb(80, 190, 130)' : '#f87171';
    };
    var afterChange = function () {
      // Activity and the Discover badges both come from /Activity — refresh it.
      apiGet('TentacleDiscover/Activity?userId=' + window.ApiClient.getCurrentUserId()).then(function (data) {
        MD.activityData = data;
        if (ACT.active) renderActivityContent(data);
        window.dispatchEvent(new CustomEvent('tentacle-activity-count', { detail: activityCount(data) }));
      }).catch(function () {});
    };

    wireWhy(overlay, item, afterChange);

    if (searchBtn) {
      searchBtn.addEventListener('click', function () {
        searchBtn.disabled = true;
        say('Asking ' + (item.media_type === 'series' ? 'Sonarr' : 'Radarr') + ' to search\u2026', true);
        apiPost('TentacleDiscover/ArrSearch', arrTitleBody(item)).then(function (r) {
          say((r && r.message) || 'Search started', true);
          searchBtn.textContent = 'Search started';
        }).catch(function (e) {
          say(e.message || 'Search failed', false);
          searchBtn.disabled = false;
        });
      });
    }

    // "Choose episodes": the checklist of missing episodes; the stop button
    // then covers only the ticked ones.
    var chosen = function () {
      if (!chooseList || chooseList.style.display === 'none') return null;
      return Array.prototype.map.call(chooseList.querySelectorAll('input:checked'), function (cb) { return cb.value; });
    };
    if (chooseBtn && chooseList) {
      chooseBtn.addEventListener('click', function () {
        var open = chooseList.style.display === 'none';
        chooseList.style.display = open ? '' : 'none';
        chooseBtn.textContent = open ? 'Use all missing episodes' : 'Choose episodes\u2026';
        if (stopBtn) stopBtn.textContent = stopLabel(item, chosen());
      });
      chooseList.addEventListener('change', function () {
        var c = chosen();
        if (stopBtn) {
          stopBtn.textContent = stopLabel(item, c);
          stopBtn.disabled = !!c && c.length === 0;
        }
      });
    }

    if (stopBtn) {
      stopBtn.addEventListener('click', function () {
        var c = chosen();
        var body = arrTitleBody(item);
        // Some unticked: just those. All ticked: the whole card (below).
        if (c && c.length < (item.missing_labels || []).length) {
          body.episodes = c;
        } else if ((item.missing_labels || []).length) {
          // The whole card: its labels plus its count (labels are capped at
          // 50). The server stops what the card counted, never every episode.
          body.episodes = item.missing_labels;
          body.episode_count = item.missing_episodes || item.missing_labels.length;
        }
        stopBtn.disabled = true;
        if (searchBtn) searchBtn.disabled = true;
        say('Telling Sonarr\u2026', true);
        apiPost('TentacleDiscover/ArrStopMissing', body).then(function (r) {
          say((r && r.message) || 'Stopped', true);
          stopBtn.textContent = 'Stopped';
          afterChange();
          setTimeout(closeModal, 1200);
        }).catch(function (e) {
          say(e.message || 'Failed', false);
          stopBtn.disabled = false;
          if (searchBtn) searchBtn.disabled = false;
        });
      });
    }

    if (removeBtn) {
      var armed = false, disarm = null;
      var label = removeBtn.textContent;
      removeBtn.addEventListener('click', function () {
        if (!armed) {
          // Two clicks, no browser popup: the first says exactly what will go.
          armed = true;
          removeBtn.classList.add('md-arr-remove-armed');
          removeBtn.textContent = onDisk
            ? 'Click again: delete the show and all ' + item.episodes_on_disk + ' downloaded episode' + (item.episodes_on_disk === 1 ? '' : 's')
            : item.media_type === 'series'
              ? 'Click again: delete series + folder'
              : 'Click again: delete movie + folder';
          disarm = setTimeout(function () {
            armed = false;
            removeBtn.classList.remove('md-arr-remove-armed');
            removeBtn.textContent = label;
          }, 5000);
          return;
        }
        clearTimeout(disarm);
        removeBtn.disabled = true;
        if (searchBtn) searchBtn.disabled = true;
        removeBtn.textContent = 'Removing\u2026';
        var removeBody = arrTitleBody(item);
        if (onDisk) removeBody.delete_downloaded = true;
        if (stopBtn) stopBtn.disabled = true;
        apiPost('TentacleDiscover/ArrRemove', removeBody).then(function (r) {
          say((r && r.message) || 'Removed', true);
          item.requested = false;
          afterChange();
          setTimeout(closeModal, 900);
        }).catch(function (e) {
          say(e.message || 'Remove failed', false);
          removeBtn.disabled = false;
          if (searchBtn) searchBtn.disabled = false;
          if (stopBtn) stopBtn.disabled = false;
          armed = false;
          removeBtn.classList.remove('md-arr-remove-armed');
          removeBtn.textContent = label;
        });
      });
    }
  }

  // ── Episode picker helpers (shared by Discover modal) ───────────────
  function _mdRenderSeasons() {
    var container = document.getElementById('mdEpSeasons');
    if (!container) return;
    container.innerHTML = MD._epSeasons.map(function (s) {
      var sn = s.season_number;
      var airYear = s.air_date ? ' (' + s.air_date.substring(0, 4) + ')' : '';
      var total = s.episode_count || 0;
      var vodEps = (MD._vodEpisodes || {})[String(sn)] || (MD._vodEpisodes || {})[sn] || [];
      var dlEps = (MD._dlEpisodes || {})[String(sn)] || (MD._dlEpisodes || {})[sn] || [];
      var haveSet = {}; vodEps.forEach(function(e){haveSet[e]=1}); dlEps.forEach(function(e){haveSet[e]=1});
      var haveCount = Object.keys(haveSet).length;
      var countText, countClass, checked;
      if (haveCount === 0) { countText = total + ' ep'; countClass = 'md-ep-count'; checked = false; }
      else if (haveCount >= total) { countText = total + '/' + total; countClass = 'md-ep-count md-count-full'; checked = true; }
      else { countText = haveCount + '/' + total; countClass = 'md-ep-count md-count-partial'; checked = false; }
      return '<div class="md-ep-season" data-season="' + sn + '">' +
        '<div class="md-ep-season-hdr" onclick="window._mdToggleSeason(' + sn + ')">' +
          '<span class="md-ep-arrow" id="mdEpArrow' + sn + '">&#9654;</span>' +
          '<input type="checkbox" ' + (checked ? 'checked' : '') + ' ' + (haveCount >= total && total > 0 ? 'disabled' : '') + ' onclick="event.stopPropagation();window._mdToggleSeasonAll(' + sn + ',this.checked)">' +
          '<span>' + esc(s.name || 'Season ' + sn) + airYear + '</span>' +
          '<span class="' + countClass + '">' + countText + '</span>' +
        '</div>' +
        '<div class="md-ep-list" id="mdEpList' + sn + '"></div>' +
      '</div>';
    }).join('');
  }

  window._mdToggleSeason = function (sn) {
    var list = document.getElementById('mdEpList' + sn);
    var arrow = document.getElementById('mdEpArrow' + sn);
    if (!list) return;
    var isOpen = list.classList.contains('open');
    if (isOpen) { list.classList.remove('open'); if (arrow) arrow.classList.remove('open'); return Promise.resolve(); }
    list.classList.add('open'); if (arrow) arrow.classList.add('open');
    if (!MD._epLoaded[sn]) {
      list.innerHTML = '<div style="padding:8px 12px;color:#999;font-size:12px">Loading...</div>';
      var epUrl = (MD._currentItem.tmdb_id && MD._currentItem.tmdb_id > 0)
        ? 'TentacleDiscover/Season/' + MD._currentItem.tmdb_id + '/' + sn
        : 'TentacleDiscover/SeasonTvdb/' + (MD._currentItem.tvdb_id || 0) + '/' + sn;
      return apiGet(epUrl).then(function (data) {
        MD._epLoaded[sn] = data.episodes || [];
        _mdRenderEpisodes(sn);
      }).catch(function () {
        list.innerHTML = '<div style="padding:8px 12px;color:#999;font-size:12px">Failed</div>';
      });
    }
    return Promise.resolve();
  };

  function _mdRenderEpisodes(sn) {
    var eps = MD._epLoaded[sn] || [];
    var list = document.getElementById('mdEpList' + sn);
    if (!list) return;
    var vodEps = (MD._vodEpisodes || {})[String(sn)] || (MD._vodEpisodes || {})[sn] || [];
    var dlEps = (MD._dlEpisodes || {})[String(sn)] || (MD._dlEpisodes || {})[sn] || [];
    list.innerHTML = eps.map(function (ep) {
      var num = 'S' + String(sn).padStart(2, '0') + 'E' + String(ep.episode_number).padStart(2, '0');
      var airDate = ep.air_date ? ep.air_date.substring(0, 10) : '';
      var isVod = vodEps.indexOf(ep.episode_number) !== -1;
      var isDl = dlEps.indexOf(ep.episode_number) !== -1;
      if (isVod || isDl) {
        var badgeText = isVod ? 'VOD' : 'DL';
        var badgeClass = isVod ? 'md-badge-vod' : 'md-badge-dl';
        return '<label class="md-ep-row md-ep-have">' +
          '<input type="checkbox" checked disabled data-season="' + sn + '" data-episode="' + ep.episode_number + '">' +
          '<span class="md-ep-num">' + num + '</span>' +
          '<span class="md-ep-title">' + esc(ep.name || '') + '</span>' +
          '<span class="md-ep-dl ' + badgeClass + '">' + badgeText + '</span>' +
        '</label>';
      }
      return '<label class="md-ep-row">' +
        '<input type="checkbox" data-season="' + sn + '" data-episode="' + ep.episode_number + '" onchange="window._mdUpdateSeasonCb(' + sn + ')">' +
        '<span class="md-ep-num">' + num + '</span>' +
        '<span class="md-ep-title">' + esc(ep.name || '') + '</span>' +
        '<span class="md-ep-date">' + airDate + '</span>' +
      '</label>';
    }).join('');
    _mdUpdateSeasonStatus(sn, eps.length);
  }

  function _mdUpdateSeasonStatus(sn, totalEps) {
    var vodEps = (MD._vodEpisodes || {})[String(sn)] || (MD._vodEpisodes || {})[sn] || [];
    var dlEps = (MD._dlEpisodes || {})[String(sn)] || (MD._dlEpisodes || {})[sn] || [];
    var haveSet = {}; vodEps.forEach(function(e){haveSet[e]=1}); dlEps.forEach(function(e){haveSet[e]=1});
    var haveCount = Object.keys(haveSet).length;
    var seasonEl = document.querySelector('.md-ep-season[data-season="' + sn + '"]');
    if (!seasonEl) return;
    var seasonCb = seasonEl.querySelector('.md-ep-season-hdr input[type="checkbox"]');
    // Ticked and disabled when the whole season is owned; otherwise left as the user set it.
    if (seasonCb) { var full = haveCount >= totalEps && totalEps > 0; if (full) seasonCb.checked = true; seasonCb.disabled = full; }
    var countEl = seasonEl.querySelector('.md-ep-count');
    if (!countEl) return;
    if (haveCount === 0) { countEl.textContent = totalEps + ' ep'; countEl.className = 'md-ep-count'; }
    else if (haveCount >= totalEps) { countEl.textContent = totalEps + '/' + totalEps; countEl.className = 'md-ep-count md-count-full'; }
    else { countEl.textContent = haveCount + '/' + totalEps; countEl.className = 'md-ep-count md-count-partial'; }
  }

  window._mdToggleSeasonAll = function (sn, checked) {
    var list = document.getElementById('mdEpList' + sn);
    if (!list) return;
    // Tick once the season's episodes are on the page, however long they take.
    // Open the season either way, so what the box changed is on screen.
    var opened = !list.classList.contains('open') ? window._mdToggleSeason(sn) : Promise.resolve();
    return opened.then(function () {
      list.querySelectorAll('input[type="checkbox"]:not(:disabled)').forEach(function (cb) { cb.checked = checked; });
      window._mdUpdateSeasonCb(sn);
    });
  };

  window._mdUpdateSeasonCb = function (sn) {
    var list = document.getElementById('mdEpList' + sn);
    if (!list) return;
    var cbs = list.querySelectorAll('input[type="checkbox"]:not(:disabled)');
    var allChecked = Array.from(cbs).length > 0 && Array.from(cbs).every(function (cb) { return cb.checked; });
    var seasonCb = document.querySelector('.md-ep-season[data-season="' + sn + '"] .md-ep-season-hdr input[type="checkbox"]');
    if (seasonCb) seasonCb.checked = allChecked;
  };

  window._mdEpSelectAll = function () {
    document.querySelectorAll('#mdEpSeasons input[type="checkbox"]:not(:disabled)').forEach(function (cb) { cb.checked = true; });
  };

  window._mdEpSelectNone = function () {
    document.querySelectorAll('#mdEpSeasons input[type="checkbox"]:not(:disabled)').forEach(function (cb) { cb.checked = false; });
  };

  function _mdGetSelectedEpisodes() {
    var selected = [];
    document.querySelectorAll('#mdEpSeasons .md-ep-row input[type="checkbox"]:checked:not(:disabled)').forEach(function (cb) {
      selected.push({ season: parseInt(cb.dataset.season, 10), episode: parseInt(cb.dataset.episode, 10) });
    });
    return selected;
  }

  // Where an episode plays from (#889): the server's `source` (both,
  // download, stream, upcoming, missing); an older server only says hasFile.
  function _mdSourceBadges(ep) {
    var src = ep.source || (ep.hasFile ? 'download' : 'missing');
    var out = '';
    if (src === 'download' || src === 'both') out += '<span class="md-ep-dl md-badge-dl" title="Downloaded">DL</span>';
    if (src === 'stream' || src === 'both') out += '<span class="md-ep-dl md-badge-vod" title="Plays from the provider">VOD</span>';
    if (src === 'upcoming') out += '<span class="md-ep-dl md-badge-none">Not aired</span>';
    if (src === 'missing') out += '<span class="md-ep-dl md-badge-none">Missing</span>';
    return out;
  }

  function _mdLoadManageEpisodes(item) {
    var section = document.getElementById('mdManageSection');
    if (!section) return;
    section.style.display = 'block';
    var container = document.getElementById('mdEpSeasons');
    container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Loading episodes...</div>';
    // Save sends the ticked episodes and the server unmonitors the rest: only
    // once a list is shown, never for one that is loading or failed (#764).
    var saveBtn = document.getElementById('mdManageSaveBtn');
    if (saveBtn) saveBtn.disabled = true;

    var uid = window.ApiClient.getCurrentUserId();
    apiGet('TentacleDiscover/SonarrEpisodes/' + item.tmdb_id + '?userId=' + uid).then(function (data) {
      if (!data.in_sonarr) {
        container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Series not found in Sonarr</div>';
        return;
      }
      var seasonMap = {};
      (data.episodes || []).forEach(function (ep) {
        if (ep.seasonNumber === 0) return;
        if (!seasonMap[ep.seasonNumber]) seasonMap[ep.seasonNumber] = [];
        seasonMap[ep.seasonNumber].push(ep);
      });
      var seasonNums = Object.keys(seasonMap).map(Number).sort(function (a, b) { return a - b; });

      container.innerHTML = seasonNums.map(function (sn) {
        var eps = seasonMap[sn];
        var allMonitored = eps.every(function (e) { return e.monitored; });
        return '<div class="md-ep-season" data-season="' + sn + '">' +
          '<div class="md-ep-season-hdr" onclick="window._mdToggleSeason(' + sn + ')">' +
            '<span class="md-ep-arrow" id="mdEpArrow' + sn + '">&#9654;</span>' +
            '<input type="checkbox" ' + (allMonitored ? 'checked' : '') + ' onclick="event.stopPropagation();window._mdToggleSeasonAll(' + sn + ',this.checked)">' +
            '<span>Season ' + sn + '</span>' +
            '<span class="md-ep-count">' + eps.length + ' ep</span>' +
          '</div>' +
          '<div class="md-ep-list" id="mdEpList' + sn + '"></div>' +
        '</div>';
      }).join('');

      MD._epLoaded = {};
      seasonNums.forEach(function (sn) {
        MD._epLoaded[sn] = true;
        var list = document.getElementById('mdEpList' + sn);
        list.innerHTML = seasonMap[sn].map(function (ep) {
          var num = 'S' + String(sn).padStart(2, '0') + 'E' + String(ep.episodeNumber).padStart(2, '0');
          var dlBadge = _mdSourceBadges(ep);
          return '<label class="md-ep-row">' +
            '<input type="checkbox" ' + (ep.monitored ? 'checked' : '') + ' data-season="' + sn + '" data-episode="' + ep.episodeNumber + '" onchange="window._mdUpdateSeasonCb(' + sn + ')">' +
            '<span class="md-ep-num">' + num + '</span>' +
            '<span class="md-ep-title">' + esc(ep.title || '') + '</span>' +
            dlBadge +
          '</label>';
        }).join('');
      });
      if (saveBtn) saveBtn.disabled = !seasonNums.length;
    }).catch(function () {
      container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Failed to load</div>';
    });

    if (saveBtn) {
      saveBtn.addEventListener('click', function () {
        var selected = _mdGetSelectedEpisodes();
        saveBtn.disabled = true;
        saveBtn.textContent = 'Saving...';
        var status = document.getElementById('mdDownloadStatus');
        var uid2 = window.ApiClient.getCurrentUserId();
        apiPost('TentacleDiscover/ManageEpisodes?userId=' + uid2, {
          tmdb_id: item.tmdb_id,
          selected_episodes: selected,
          unmonitor_all: !selected.length,
        }).then(function (r) {
          if (status) { status.style.color = '#4caf50'; status.textContent = '\u2713 Updated \u2014 monitoring ' + (r.monitored || 0) + ' episode(s)' + (r.searching ? ', searching ' + r.searching + ' new' : ''); }
          saveBtn.textContent = 'Saved!';
        }).catch(function (err) {
          if (status) { status.style.color = '#f44336'; status.textContent = 'Error: ' + (err.message || 'Failed'); }
          saveBtn.disabled = false;
          saveBtn.textContent = 'Save Changes';
        });
      });
    }
  }

  function _mdLoadDownloadMore(item) {
    var section = document.getElementById('mdManageSection');
    if (!section) return;
    section.style.display = 'block';
    var container = document.getElementById('mdEpSeasons');
    container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Loading episodes...</div>';

    var qualityDiv = document.getElementById('mdDownloadMoreQuality');
    if (qualityDiv) qualityDiv.style.display = 'block';
    var profileSelect = document.getElementById('mdDownloadMoreProfile');
    if (profileSelect) {
      profileSelect.innerHTML = '<option value="">Loading...</option>';
      var uid = window.ApiClient.getCurrentUserId();
      apiGet('TentacleDiscover/SonarrProfiles?userId=' + uid).then(function (profiles) {
        profileSelect.innerHTML = profileOptionsHtml(profiles);
      }).catch(function () {
        profileSelect.innerHTML = '<option value="">Default (couldn\'t load the list)</option>';
      });
    }

    MD._vodEpisodes = {};
    MD._dlEpisodes = {};
    MD._epSeasons = [];
    MD._epLoaded = {};

    var uid = window.ApiClient.getCurrentUserId();
    var seasonsUrl2 = (item.tmdb_id && item.tmdb_id > 0)
      ? 'TentacleDiscover/Seasons/' + item.tmdb_id
      : 'TentacleDiscover/SeasonsTvdb/' + (item.tvdb_id || 0);
    Promise.all([
      apiGet(seasonsUrl2),
      apiGet('TentacleDiscover/VodEpisodes/' + item.tmdb_id),
      apiGet('TentacleDiscover/SonarrEpisodes/' + item.tmdb_id + '?userId=' + uid).catch(function () { return { in_sonarr: false }; }),
    ]).then(function (results) {
      var seasonsData = results[0];
      var vodData = results[1];
      var sonarrData = results[2];

      if (vodData && vodData.has_episodes) {
        MD._vodEpisodes = vodData.episodes || {};
      }

      if (sonarrData && sonarrData.in_sonarr && sonarrData.episodes) {
        sonarrData.episodes.forEach(function (ep) {
          if (ep.hasFile && ep.seasonNumber > 0) {
            var vodList = (MD._vodEpisodes || {})[String(ep.seasonNumber)] || (MD._vodEpisodes || {})[ep.seasonNumber] || [];
            if (vodList.indexOf(ep.episodeNumber) !== -1) return;
            if (!MD._dlEpisodes[ep.seasonNumber]) MD._dlEpisodes[ep.seasonNumber] = [];
            MD._dlEpisodes[ep.seasonNumber].push(ep.episodeNumber);
          }
        });
      }

      MD._epSeasons = (seasonsData.seasons || []).filter(function (s) { return s.season_number > 0; });
      _mdRenderSeasons();
    }).catch(function () {
      container.innerHTML = '<div style="padding:12px;color:#999;font-size:13px">Failed to load</div>';
    });

    var saveBtn = document.getElementById('mdManageSaveBtn');
    if (saveBtn) {
      saveBtn.textContent = 'Add to Sonarr';
      saveBtn.addEventListener('click', function () {
        var selected = _mdGetSelectedEpisodes();
        if (selected.length === 0) {
          var status = document.getElementById('mdDownloadStatus');
          if (status) { status.style.color = '#f44336'; status.textContent = 'Select at least one episode'; }
          return;
        }
        saveBtn.disabled = true;
        saveBtn.textContent = 'Adding...';
        var uid2 = window.ApiClient.getCurrentUserId();
        var profileId = profileSelect ? profileSelect.value : '';
        var body = {
          selected_episodes: selected,
        };
        if (item.tmdb_id && item.tmdb_id > 0) {
          body.tmdb_ids = [item.tmdb_id];
        } else if (item.tvdb_id && item.tvdb_id > 0) {
          body.tvdb_ids = [item.tvdb_id];
        }
        if (profileId) body.quality_profile_override = parseInt(profileId, 10);
        apiPost('TentacleDiscover/AddToSonarr?userId=' + uid2, body).then(function (r) {
          var status2 = document.getElementById('mdDownloadStatus');
          if (r && r.pending > 0) {
            if (status2) { status2.style.color = '#4caf50'; status2.textContent = '\u2713 ' + (r.detail || 'Sent for approval'); }
            saveBtn.textContent = 'Requested';
          } else if (r.added > 0) {
            if (status2) { status2.style.color = '#4caf50'; status2.textContent = '\u2713 Added \u2014 downloading ' + selected.length + ' episode(s)'; }
            saveBtn.textContent = 'Done!';
          } else if (r.already_exists > 0) {
            if (status2) { status2.style.color = '#ff9800'; status2.textContent = 'Already in Sonarr'; }
            saveBtn.disabled = false;
            saveBtn.textContent = 'Add to Sonarr';
          } else {
            if (status2) { status2.style.color = '#f44336'; status2.textContent = r.detail || 'Failed to add'; }
            saveBtn.disabled = false;
            saveBtn.textContent = 'Add to Sonarr';
          }
        }).catch(function (err) {
          var status3 = document.getElementById('mdDownloadStatus');
          if (status3) { status3.style.color = '#f44336'; status3.textContent = 'Error: ' + (err.message || 'Failed'); }
          saveBtn.disabled = false;
          saveBtn.textContent = 'Add to Sonarr';
        });
      });
    }
  }

  function findJellyfinItem(item) {
    // The detail endpoint resolves this server-side by TMDB id, which is exact,
    // but it does so with Tentacle's API key. Confirm the signed-in user can
    // open that item (library access is per user) before navigating to it;
    // otherwise fall back to the user's own title search.
    var userId = window.ApiClient.getCurrentUserId();
    if (item.jellyfin_item_id) {
      return window.ApiClient.getItem(userId, item.jellyfin_item_id).then(function (found) {
        return (found && found.Id) ? found.Id : searchJellyfinItem(item, userId);
      }).catch(function () {
        return searchJellyfinItem(item, userId);
      });
    }
    return searchJellyfinItem(item, userId);
  }

  function searchJellyfinItem(item, userId) {
    var itemType = item.media_type === 'series' ? 'Series' : 'Movie';
    var url = window.ApiClient.getUrl('Users/' + userId + '/Items', {
      searchTerm: item.title,
      IncludeItemTypes: itemType,
      Recursive: true,
      Limit: 5,
    });
    return window.ApiClient.getJSON(url).then(function (result) {
      var items = (result && result.Items) || [];
      var match = items.find(function (i) {
        var titleMatch = (i.Name || '').toLowerCase() === (item.title || '').toLowerCase();
        var yearMatch = !item.year || String(i.ProductionYear || '') === String(item.year);
        return titleMatch && yearMatch;
      });
      // Exact title (+ year) only, like the Android TV client: the first fuzzy
      // search hit can be a different title that merely contains the search term.
      return match ? match.Id : null;
    }).catch(function () {
      return null;
    });
  }

  function closeModal() {
    closeDiscoverTrailer();
    var m = document.getElementById('mdDetailModal');
    if (m) {
      m.classList.remove('md-visible');
      setTimeout(function () { m.remove(); }, 200);
    }
  }

  // ── Trailer playback (reuses Details overlay CSS) ────────────────────
  var _trailerOverlay = null;
  var _trailerEscHandler = null;

  function playDiscoverTrailer(url, title) {
    closeDiscoverTrailer();

    var videoId = null;
    var match = url.match(/(?:youtube\.com\/(?:watch\?v=|embed\/)|youtu\.be\/)([a-zA-Z0-9_-]{11})/);
    if (match) videoId = match[1];

    var overlay = document.createElement('div');
    overlay.className = 'moonfin-trailer-overlay';
    overlay.innerHTML =
      '<div class="moonfin-trailer-modal" role="dialog" aria-modal="true" aria-label="' + escAttr(title || 'Trailer') + '">' +
        '<button class="moonfin-trailer-close" aria-label="Close trailer" tabindex="0">' +
          '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M18.3 5.71 12 12l6.3 6.29-1.41 1.42L10.59 13.4 4.29 19.71 2.88 18.3 9.17 12 2.88 5.71 4.29 4.29l6.3 6.3 6.29-6.3z"/></svg>' +
        '</button>' +
        '<div class="moonfin-trailer-player-host"></div>' +
      '</div>';

    overlay.addEventListener('click', function (e) {
      if (e.target === overlay) closeDiscoverTrailer();
    });
    overlay.querySelector('.moonfin-trailer-close').addEventListener('click', function () {
      closeDiscoverTrailer();
    });

    _trailerEscHandler = function (e) {
      if (e.key === 'Escape' || e.keyCode === 27) {
        e.preventDefault();
        e.stopPropagation();
        closeDiscoverTrailer();
      }
    };

    _trailerOverlay = overlay;
    document.addEventListener('keydown', _trailerEscHandler, true);
    document.body.appendChild(overlay);

    var host = overlay.querySelector('.moonfin-trailer-player-host');
    if (videoId) {
      host.innerHTML =
        '<iframe class="moonfin-trailer-iframe visible" src="https://www.youtube.com/embed/' + videoId + '?autoplay=1&rel=0" ' +
        'allow="autoplay; fullscreen; encrypted-media; picture-in-picture" allowfullscreen loading="eager" referrerpolicy="origin"></iframe>';
    } else if (safeTrailerUrl(url)) {
      host.innerHTML =
        '<iframe class="moonfin-trailer-iframe visible" src="' + escAttr(safeTrailerUrl(url)) + '" ' +
        'allow="autoplay; fullscreen; encrypted-media; picture-in-picture" allowfullscreen loading="eager" referrerpolicy="origin"></iframe>';
    }

    setTimeout(function () {
      var closeBtn = overlay.querySelector('.moonfin-trailer-close');
      if (closeBtn) closeBtn.focus();
    }, 0);
  }

  function closeDiscoverTrailer() {
    if (_trailerEscHandler) {
      document.removeEventListener('keydown', _trailerEscHandler, true);
      _trailerEscHandler = null;
    }
    if (_trailerOverlay) {
      _trailerOverlay.remove();
      _trailerOverlay = null;
    }
  }

  // Quality profile picker: "Default" (the profile picked in Tentacle's
  // settings) first, sending nothing; any other choice is this request's
  // override. Never preselect the *arr's first profile: it is usually "Any".
  function profileOptionsHtml(profiles) {
    profiles = profiles || [];
    var def = null;
    for (var i = 0; i < profiles.length; i++) { if (profiles[i].is_default) { def = profiles[i]; break; } }
    var html = def
      ? '<option value="">Default \u2014 ' + esc(def.name) + '</option>'
      : '<option value="">Default (none picked yet in Tentacle)</option>';
    for (var j = 0; j < profiles.length; j++) {
      if (profiles[j].is_default) continue;
      html += '<option value="' + esc(String(profiles[j].id)) + '">' + esc(profiles[j].name) + '</option>';
    }
    return html;
  }

  function loadDownloadOptions(item) {
    var isSeries = item.media_type === 'series';
    var uid = window.ApiClient.getCurrentUserId();
    var profileEp = isSeries ? 'TentacleDiscover/SonarrProfiles?userId=' + uid : 'TentacleDiscover/RadarrProfiles?userId=' + uid;

    // This dialog's own controls (#896): when the dialog is drawn again before
    // the profiles arrive, a lookup by id then found the newer dialog's button
    // and each load added one more listener, so one tap sent the add twice.
    var ps = document.getElementById('mdProfileSelect');
    var btn = document.getElementById('mdDownloadBtn');
    apiGet(profileEp).then(function (profiles) {
      profiles = profiles || [];
      if (!ps || ps.isConnected === false) return;

      ps.innerHTML = profileOptionsHtml(profiles);

      if (btn && btn.isConnected !== false) {
        btn.onclick = function () {
          doDownload(item, ps.value);
        };
      }
    }).catch(function () {
      var s = document.getElementById('mdDownloadStatus');
      if (s) { s.style.color = '#f44336'; s.textContent = 'Failed to load profiles'; }
    });
  }

  function doDownload(item, profileId) {
    var btn = document.getElementById('mdDownloadBtn');
    var status = document.getElementById('mdDownloadStatus');
    if (!btn || !status) return;
    if (MD._adding) return;  // one add on its way at a time (#896)

    btn.disabled = true;
    btn.textContent = 'Adding...';
    status.textContent = '';

    var isSeries = item.media_type === 'series';
    var uid = window.ApiClient.getCurrentUserId();
    var ep = isSeries ? 'TentacleDiscover/AddToSonarr?userId=' + uid : 'TentacleDiscover/AddToRadarr?userId=' + uid;

    // "Default" sends nothing: Tentacle applies the profile picked in its settings.
    var body = {};
    if (profileId) body.quality_profile_override = parseInt(profileId, 10);
    if (item.tmdb_id && item.tmdb_id > 0) {
      body.tmdb_ids = [item.tmdb_id];
      var favEl = document.getElementById('mdFavouriteToo');
      if (favEl && favEl.checked) body.favourite = true;
    } else if (item.tvdb_id && item.tvdb_id > 0) {
      body.tvdb_ids = [item.tvdb_id];
    }
    if (isSeries) {
      var monitorEl = document.getElementById('mdMonitorSelect');
      var monitorVal = monitorEl ? monitorEl.value : 'all';
      body.season_folder = true;
      if (monitorVal === 'custom') {
        var selected = _mdGetSelectedEpisodes();
        if (selected.length === 0) {
          status.style.color = '#f44336';
          status.textContent = 'Select at least one episode';
          btn.disabled = false;
          btn.textContent = item.request_mode === 'ask' ? 'Request' : 'Add to Sonarr';
          return;
        }
        body.monitor = 'none';
        body.selected_episodes = selected;
      } else {
        body.monitor = monitorVal;
      }
    }

    var arrName = isSeries ? 'Sonarr' : 'Radarr';
    MD._adding = true;
    apiPost(ep, body).then(function (r) {
      MD._adding = false;
      r = r || {};
      // The backend returns 200 with counts \u2014 inspect them instead of
      // blind-trusting the status code ("added: 0" is not a success)
      if (r.pending > 0) {
        // Waiting for an admin (a family member's request): good news.
        status.style.color = '#4caf50';
        status.textContent = '\u2713 ' + (r.detail || 'Sent for approval');
        btn.textContent = 'Requested';
        item.request = { status: 'pending' };
      } else if (r.added > 0) {
        status.style.color = '#4caf50';
        var extra = r.release_date
          ? ' \u2014 releases ' + r.release_date + ', will download when available'
          : ' \u2014 searching for release';
        if (r.favourite) extra += ' \u2014 it will be in your favourites when it arrives';
        status.textContent = '\u2713 Added to ' + arrName + extra;
        btn.textContent = 'Added!';
        item.in_library = true;
      } else if (r.already_exists > 0) {
        status.style.color = '#ff9800';
        status.textContent = 'Already in ' + arrName +
          (r.favourite ? ' \u2014 it will be in your favourites when it arrives' : '');
        btn.disabled = false;
        btn.textContent = item.request_mode === 'ask' ? 'Request' : 'Add to ' + arrName;
      } else {
        status.style.color = '#f44336';
        status.textContent = r.detail || ('Failed to add \u2014 check ' + arrName + ' settings/logs');
        btn.disabled = false;
        btn.textContent = 'Retry';
      }
    }).catch(function (err) {
      MD._adding = false;
      status.style.color = '#f44336';
      status.textContent = 'Error: ' + (err.message || 'Failed');
      btn.disabled = false;
      btn.textContent = 'Retry';
    });
  }


  // ════════════════════════════════════════════════════════════════════
  //  ACTIVITY MODULE (standalone overlay)
  // ════════════════════════════════════════════════════════════════════

  function getOrCreateActivityOverlay() {
    var el = document.getElementById('mdActivityOverlay');
    if (el) return el;
    el = document.createElement('div');
    el.id = 'mdActivityOverlay';
    el.className = 'md-activity-overlay';
    el.style.display = 'none';
    document.body.appendChild(el);
    return el;
  }

  function showActivity() {
    // Dismiss all other Tentacle overlays — only one should be visible at a time
    if (MD.active) hideDiscover();
    if (window.TentacleSearch && window.TentacleSearch.isActive && window.TentacleSearch.isActive()) window.TentacleSearch.hide();
    // Live TV / Favorites overlays sit at z-index 900 — anything opened under them is invisible
    if (window.TentacleLiveTV && window.TentacleLiveTV.isActive && window.TentacleLiveTV.isActive()) window.TentacleLiveTV.hide();
    if (window.TentacleFavorites && window.TentacleFavorites.isActive && window.TentacleFavorites.isActive()) window.TentacleFavorites.hide();

    ACT.active = true;

    // Reset loaded flag if overlay was removed from DOM (SPA cleanup)
    if (ACT.loaded && !document.getElementById('mdActivityOverlay')) {
      ACT.loaded = false;
    }

    var overlay = getOrCreateActivityOverlay();
    overlay.style.display = 'block';

    if (!ACT.loaded) {
      ACT.loaded = true;
      renderActivityPage(overlay);
    } else {
      // Refresh data on re-open
      fetchActivityData();
    }

    startActivityPolling();
  }

  function hideActivity() {
    ACT.active = false;
    stopActivityPolling();

    var overlay = document.getElementById('mdActivityOverlay');
    if (overlay) overlay.style.display = 'none';
  }

  // The plugin answers an empty list with {error, message} when Tentacle could
  // not be asked (busy, not set up, refused this account) — show that rather
  // than "no results", which reads as "there is nothing".
  function failureMessage(data) {
    return (data && data.error && data.message) ? String(data.message) : '';
  }

  // Posters that failed to load once. Activity re-renders every 3s; without this
  // a broken poster would be retried — and blink — on every poll.
  var _badPosters = {};
  window.__tentacleBadPoster = function (img, phClass) {
    _badPosters[img.getAttribute('src')] = 1;
    // Replace just the image: its box also holds the status badge.
    img.outerHTML = '<div class="' + phClass + '">&#9707;</div>';
  };
  function actPoster(path, phClass) {
    var src = path ? _imgUrl(path, 'w185') : '';
    if (!src || _badPosters[src]) return '<div class="' + phClass + '">&#9707;</div>';
    return '<img src="' + escAttr(src) + '" loading="lazy" onerror="__tentacleBadPoster(this,\'' + phClass + '\')">';
  }

  // Patch `from` (live) to match `to` (freshly built) in place, keeping every
  // node that did not change. Activity polls every 3s; replacing innerHTML
  // threw away and re-created every <img>, which painted blank for a frame
  // before the cached poster decoded — the whole page flashed each poll.
  function morphNode(from, to) {
    if (from.nodeType !== to.nodeType || from.nodeName !== to.nodeName) {
      from.parentNode.replaceChild(to, from);
      return;
    }
    if (from.nodeType === 3 || from.nodeType === 8) {
      if (from.nodeValue !== to.nodeValue) from.nodeValue = to.nodeValue;
      return;
    }
    if (from.nodeType !== 1) return;
    var i, a;
    for (i = from.attributes.length - 1; i >= 0; i--) {
      a = from.attributes[i].name;
      if (!to.hasAttribute(a)) from.removeAttribute(a);
    }
    for (i = 0; i < to.attributes.length; i++) {
      a = to.attributes[i];
      if (from.getAttribute(a.name) !== a.value) from.setAttribute(a.name, a.value);
    }
    morphChildren(from, to);
  }
  // Cards carry data-morph-key: a card whose title moved (one arrived above it,
  // or one above it left) is moved, not rewritten — patching by position gave
  // every card below a new poster src, and each of those flashed.
  function morphKey(n) { return n.nodeType === 1 ? n.getAttribute('data-morph-key') : null; }
  function actKey() {
    return Array.prototype.map.call(arguments, function (x) {
      return String(x == null ? '' : x).replace(/[^A-Za-z0-9_-]/g, '');
    }).join(':');
  }
  function morphChildren(from, to) {
    var keyed = {};
    Array.prototype.forEach.call(from.childNodes, function (n) {
      var k = morphKey(n);
      if (k && !keyed.hasOwnProperty(k)) keyed[k] = n;
    });
    var tc = Array.prototype.slice.call(to.childNodes);
    var wanted = {};
    tc.forEach(function (n) { var k = morphKey(n); if (k) wanted[k] = 1; });
    for (var i = 0; i < tc.length; i++) {
      var n = tc[i], cur = from.childNodes[i] || null, k = morphKey(n);
      // A card that is gone: drop it here rather than moving every card after it.
      while (cur && morphKey(cur) && !wanted.hasOwnProperty(morphKey(cur))) {
        from.removeChild(cur); cur = from.childNodes[i] || null;
      }
      var match = k && keyed.hasOwnProperty(k) ? keyed[k] : null;
      if (match) {
        delete keyed[k];
        if (match !== cur) from.insertBefore(match, cur);
        morphNode(match, n);
      } else if (!k && cur && !morphKey(cur)) {
        morphNode(cur, n);
      } else {
        from.insertBefore(n, cur);
      }
    }
    while (from.childNodes.length > tc.length) from.removeChild(from.childNodes[tc.length]);
  }
  function morphInto(el, html) {
    var tpl = document.createElement('div');
    tpl.innerHTML = html;
    morphChildren(el, tpl);
  }

  // Everything the badge counts: downloading, searching for a release, upcoming.
  function activityCount(data) {
    data = data || {};
    return (data.downloads || []).length + (data.searching || []).length +
      (data.unreleased || []).length;
  }

  // "5m" / "3h" / "2d" since an ISO timestamp, or '' when unknown.
  function waitedFor(iso) {
    if (!iso) return '';
    var ms = Date.now() - new Date(iso).getTime();
    if (!isFinite(ms) || ms < 0) return '';
    var mins = Math.floor(ms / 60000);
    if (mins < 60) return Math.max(mins, 1) + 'm';
    var hrs = Math.floor(mins / 60);
    if (hrs < 48) return hrs + 'h';
    return Math.floor(hrs / 24) + 'd';
  }

  // "Today 9 PM" / "Tomorrow 9 PM" / "Thu 9 PM" in the viewer's time zone.
  function airDay(iso) {
    if (!iso) return '';
    var d = new Date(iso), now = new Date();
    var days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 86400000);
    var time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    if (days <= 0) return 'Today ' + time;
    if (days === 1) return 'Tomorrow ' + time;
    return d.toLocaleDateString([], { weekday: 'short' }) + ' ' + time;
  }

  function renderActivityPage(container) {
    container.innerHTML =
      '<div class="md-act-header">' +
        '<div class="md-act-title-row">' +
          '<div class="md-act-title">Activity</div>' +
          '<div class="md-act-summary" id="mdActSummary"></div>' +
        '</div>' +
      '</div>' +
      '<div id="mdActContent" class="md-act-content">' +
        '<div class="md-loading"><div class="md-spinner"></div><br>Loading...</div>' +
      '</div>';

    fetchActivityData();
  }

  function fetchActivityData() {
    apiGet('TentacleDiscover/Activity?userId=' + window.ApiClient.getCurrentUserId()).then(function (data) {
      MD.activityData = data;
      renderActivityContent(data);

      // Update navbar badge
      var count = activityCount(data);
      window.dispatchEvent(new CustomEvent('tentacle-activity-count', { detail: count }));
    }).catch(function () {
      var c = document.getElementById('mdActContent');
      if (c) c.innerHTML = '<div class="md-loading">Failed to load activity data</div>';
    });
  }

  // Whose it is, for an admin looking at someone else's ("for Sam"). A server
  // that says so (for_names) sends "for" only there; an older one sends
  // requested_by on every item an admin sees.
  function forLabel(item, tag) {
    var who = MD.forNames ? item['for'] : item.requested_by;
    return who ? '<' + tag + ' class="md-act-requested-by"' + (tag === 'div' ? ' style="margin-top:2px"' : '') + '>for ' + esc(who) + '</' + tag + '>' : '';
  }

  function renderActivityContent(data) {
    MD.forNames = !!(data && data.for_names);
    var content = document.getElementById('mdActContent');
    if (!content) return;

    var downloads = data.downloads || [];
    var unreleased = data.unreleased || [];
    var searching = data.searching || [];
    var recent = data.recently_downloaded || [];
    MD._unreleased = unreleased;
    MD._searching = searching;
    MD._recent = recent;

    // Update summary
    var summary = document.getElementById('mdActSummary');
    if (summary) {
      var parts = [];
      if (downloads.length > 0) parts.push(downloads.length + ' downloading');
      if (searching.length > 0) parts.push(searching.length + ' searching');
      if (recent.length > 0) parts.push(recent.length + ' ready to watch');
      if (unreleased.length > 0) parts.push(unreleased.length + ' upcoming');
      summary.textContent = parts.length > 0 ? parts.join(' \u00b7 ') : (failureMessage(data) ? 'Unavailable' : 'All clear');
    }

    var html = '';

    // What in Radarr/Sonarr is stopping downloads (indexers, download client, disk).
    var problems = data.problems || [];
    if (problems.length > 0) {
      html += '<div class="md-act-problems' + (problems.some(function (p) { return p.level === 'error'; }) ? ' md-act-problems-error' : '') + '">' +
        '<div class="md-act-problems-head">\u26A0 Searches may not work right now</div>' +
        '<ul>' + problems.slice(0, 4).map(function (p) {
          return '<li><strong>' + esc(p.app) + ':</strong> ' + esc(p.message) + '</li>';
        }).join('') + '</ul>' +
      '</div>';
    }

    if (downloads.length > 0) {
      html += '<div class="md-act-section">' +
        '<div class="md-act-section-header">' +
          '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z"/></svg>' +
          '<span>Downloads</span>' +
          '<span class="md-act-section-count">' + downloads.length + '</span>' +
        '</div>' +
        '<div class="md-act-dl-grid">' +
        downloads.map(function (dl) {
          var poster = actPoster(dl.poster_path, 'md-act-poster-ph');
          var statusClass = dl.status === 'importing' ? 'importing' :
            dl.status === 'queued' || dl.status === 'paused' ? 'queued' :
            dl.status === 'warning' ? 'warning' :
            dl.status === 'stuck' ? 'stuck' :
            dl.status === 'import_blocked' ? 'blocked' : 'downloading';
          var statusLabel = dl.status === 'importing' ? 'Importing' :
            dl.status === 'queued' ? 'Queued' :
            dl.status === 'paused' ? 'Paused' :
            dl.status === 'warning' ? 'Warning' :
            dl.status === 'stuck' ? 'Stuck' :
            dl.status === 'import_blocked' ? 'Import blocked' : 'Downloading';
          var progressPct = Math.min(Math.max(dl.progress || 0, 0), 100);
          var epLabel = dl.episode ? ' \u00b7 ' + esc(dl.episode) : '';
          var etaLabel = dl.eta ? esc(dl.eta) : '';
          var speedLabel = dl.speed ? esc(dl.speed) : '';
          var sizeLabel = dl.size_remaining ? esc(dl.size_remaining) + ' left' : '';
          var qualityLabel = dl.quality ? esc(dl.quality) : '';

          return '<div class="md-act-card md-act-status-' + statusClass + '" data-morph-key="' + actKey('dl', dl.source, dl.queue_id) + '">' +
            '<div class="md-act-poster">' + poster + '</div>' +
            '<div class="md-act-info">' +
              '<div class="md-act-card-title">' + esc(dl.title) + epLabel + '</div>' +
              '<div class="md-act-card-meta">' +
                '<span class="md-act-status-badge md-act-badge-' + statusClass + '">' + statusLabel + '</span>' +
                (qualityLabel ? '<span>' + qualityLabel + '</span>' : '') +
                (sizeLabel ? '<span>' + sizeLabel + '</span>' : '') +
                forLabel(dl, 'span') +
              '</div>' +
              '<div class="md-act-progress-row">' +
                '<div class="md-act-progress-bar"><div class="md-act-progress-fill md-act-fill-' + statusClass + '" style="width:' + progressPct + '%"></div></div>' +
                '<span class="md-act-progress-text">' + progressPct.toFixed(1) + '%' + (speedLabel ? ' \u00b7 ' + speedLabel : '') + (etaLabel ? ' \u00b7 ' + etaLabel : '') + '</span>' +
              '</div>' +
            '</div>' +
          '</div>';
        }).join('') +
        '</div></div>';
    }

    // Not found yet (#907): searched for days, nobody has uploaded it. The
    // server flags these inside "searching"; the cards keep their index in
    // MD._searching, which opens the title's detail (manage / cancel).
    var searchingCard = function (item, idx) {
      var nf = item.not_found;
      var poster = actPoster(item.poster_path, 'md-act-upcoming-ph');
      var waited = waitedFor(item.waiting_since);
      var epLabel = item.episode ? '<div class="md-act-upcoming-type">' + esc(item.episode) + '</div>' : '';
      var badge = nf ? 'Not found yet' : (waited ? 'Searching \u00b7 ' + esc(waited) : 'Searching');
      var line = nf
        ? '<div class="md-act-upcoming-date md-act-check md-act-check-none">' + esc(nf.line) + '</div>'
        : (item.check
          ? '<div class="md-act-upcoming-date md-act-check md-act-check-' + escAttr(item.check.state) + '" title="' + escAttr(item.check.summary) + '">' + esc(item.check.short) + '</div>'
          : '<div class="md-act-upcoming-date">Looking for a release</div>');
      return '<div class="md-act-upcoming-card" data-searching-idx="' + idx + '" data-morph-key="' + actKey(nf ? 'n' : 's', item.media_type, item.tmdb_id, item.tvdb_id) + '" style="cursor:pointer">' +
        '<div class="md-act-upcoming-poster">' + poster +
          '<div class="md-act-countdown-badge md-act-cd-searching">' + badge + '</div>' +
        '</div>' +
        '<div class="md-act-upcoming-info">' +
          '<div class="md-act-upcoming-title">' + esc(item.title) + '</div>' +
          epLabel + line +
          forLabel(item, 'div') +
        '</div>' +
      '</div>';
    };
    var stillSearching = [], notFound = [];
    searching.forEach(function (item, idx) { (item.not_found ? notFound : stillSearching).push([item, idx]); });
    var searchIcon = '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M15.5 14h-.79l-.28-.27A6.47 6.47 0 0 0 16 9.5 6.5 6.5 0 1 0 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/></svg>';
    if (stillSearching.length > 0) {
      html += '<div class="md-act-section">' +
        '<div class="md-act-section-header">' + searchIcon +
          '<span>Searching</span>' +
          '<span class="md-act-section-count">' + stillSearching.length + '</span>' +
        '</div>' +
        '<div class="md-act-upcoming-grid">' +
        stillSearching.map(function (p) { return searchingCard(p[0], p[1]); }).join('') +
        '</div></div>';
    }
    if (notFound.length > 0) {
      html += '<div class="md-act-section">' +
        '<div class="md-act-section-header">' + searchIcon +
          '<span>Not found yet</span>' +
          '<span class="md-act-section-count">' + notFound.length + '</span>' +
        '</div>' +
        '<div class="md-act-section-note">Searched for days, and nobody has uploaded these yet. Keep waiting and they download by themselves when they turn up, or open one to cancel the request.</div>' +
        '<div class="md-act-upcoming-grid">' +
        notFound.map(function (p) { return searchingCard(p[0], p[1]); }).join('') +
        '</div></div>';
    }

    if (recent.length > 0) {
      html += '<div class="md-act-section">' +
        '<div class="md-act-section-header">' +
          '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"/></svg>' +
          '<span>Recently Downloaded</span>' +
          '<span class="md-act-section-count">' + recent.length + '</span>' +
        '</div>' +
        '<div class="md-act-upcoming-grid">' +
        recent.map(function (item, idx) {
          var poster = actPoster(item.poster_path, 'md-act-upcoming-ph');
          var hrs = item.hours_remaining;
          var chip = (hrs != null) ? '<div class="md-act-countdown-badge md-act-cd-ready">' + hrs + 'h</div>' : '';
          var epLabel = item.episode ? '<div class="md-act-upcoming-type">' + esc(item.episode) + '</div>' : '';
          return '<div class="md-act-upcoming-card" data-recent-idx="' + idx + '" data-morph-key="' + actKey('r', item.media_type, item.tmdb_id, item.episode) + '" style="cursor:pointer">' +
            '<div class="md-act-upcoming-poster">' + poster + chip + '</div>' +
            '<div class="md-act-upcoming-info">' +
              '<div class="md-act-upcoming-title">' + esc(item.title) + '</div>' +
              epLabel +
              '<div class="md-act-upcoming-date">Ready to watch</div>' +
              forLabel(item, 'div') +
            '</div>' +
          '</div>';
        }).join('') +
        '</div></div>';
    }

    var coming = data.coming_up || [];
    if (coming.length > 0) {
      html += '<div class="md-act-section">' +
        '<div class="md-act-section-header">' +
          '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M19 4h-1V2h-2v2H8V2H6v2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2zm0 16H5V10h14v10zm0-12H5V6h14v2z"/></svg>' +
          '<span>Coming up this week</span>' +
          '<span class="md-act-section-count">' + coming.length + '</span>' +
        '</div>' +
        '<div class="md-act-upcoming-grid">' +
        coming.map(function (item) {
          return '<div class="md-act-upcoming-card" data-morph-key="' + actKey('c', item.tmdb_id || item.tvdb_id, item.episode) + '">' +
            '<div class="md-act-upcoming-poster">' + actPoster(item.poster_path, 'md-act-upcoming-ph') +
              '<div class="md-act-countdown-badge md-act-cd-week">' + esc(airDay(item.air_date_utc)) + '</div>' +
            '</div>' +
            '<div class="md-act-upcoming-info">' +
              '<div class="md-act-upcoming-title">' + esc(item.title) + '</div>' +
              '<div class="md-act-upcoming-type">' + esc(item.episode) + '</div>' +
              '<div class="md-act-upcoming-date">' + esc(item.episode_title || '') + '</div>' +
              forLabel(item, 'div') +
            '</div>' +
          '</div>';
        }).join('') +
        '</div></div>';
    }

    if (unreleased.length > 0) {
      html += '<div class="md-act-section">' +
        '<div class="md-act-section-header">' +
          '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M11.99 2C6.47 2 2 6.48 2 12s4.47 10 9.99 10C17.52 22 22 17.52 22 12S17.52 2 11.99 2zM12 20c-4.42 0-8-3.58-8-8s3.58-8 8-8 8 3.58 8 8-3.58 8-8 8zm.5-13H11v6l5.25 3.15.75-1.23-4.5-2.67z"/></svg>' +
          '<span>Upcoming Releases</span>' +
          '<span class="md-act-section-count">' + unreleased.length + '</span>' +
        '</div>' +
        '<div class="md-act-upcoming-grid">' +
        unreleased.map(function (item, idx) {
          var poster = actPoster(item.poster_path, 'md-act-upcoming-ph');
          var countdown = '';
          var countdownClass = '';
          if (item.release_date) {
            var rd = new Date(item.release_date + 'T00:00:00');
            var now = new Date();
            var diff = Math.ceil((rd - now) / 86400000);
            if (diff <= 0) { countdown = 'Releasing soon'; countdownClass = 'md-act-cd-soon'; }
            else if (diff === 1) { countdown = 'Tomorrow'; countdownClass = 'md-act-cd-soon'; }
            else if (diff <= 7) { countdown = diff + ' days'; countdownClass = 'md-act-cd-week'; }
            else { countdown = diff + ' days'; countdownClass = 'md-act-cd-later'; }
          }
          var releaseLabel = item.release_type ? '<div class="md-act-upcoming-type">' + esc(item.release_type) + '</div>' : '';
          return '<div class="md-act-upcoming-card" data-upcoming-idx="' + idx + '" data-morph-key="' + actKey('u', item.media_type, item.tmdb_id || item.tvdb_id) + '" style="cursor:pointer">' +
            '<div class="md-act-upcoming-poster">' + poster +
              (countdown ? '<div class="md-act-countdown-badge ' + countdownClass + '">' + countdown + '</div>' : '') +
            '</div>' +
            '<div class="md-act-upcoming-info">' +
              '<div class="md-act-upcoming-title">' + esc(item.title) + '</div>' +
              releaseLabel +
              '<div class="md-act-upcoming-date">' + esc(item.release_date || '') + '</div>' +
              forLabel(item, 'div') +
            '</div>' +
          '</div>';
        }).join('') +
        '</div></div>';
    }

    if (!html) {
      html =
        '<div class="md-act-empty">' +
          '<svg viewBox="0 0 24 24" width="48" height="48"><path fill="currentColor" opacity="0.3" d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"/></svg>' +
          '<div>' + (failureMessage(data) ? esc(failureMessage(data)) : 'No active downloads, searches or upcoming releases') + '</div>' +
        '</div>';
    }

    morphInto(content, html);

    // One delegated click handler for the lifetime of the container: cards are
    // patched in place on every poll, so per-card listeners would pile up.
    if (!content.__tentacleActClicks) {
      content.__tentacleActClicks = true;
      content.addEventListener('click', function (e) {
        var card = e.target.closest && e.target.closest('.md-act-upcoming-card');
        if (!card || !content.contains(card)) return;
        var idx;
        if (card.hasAttribute('data-recent-idx')) {
          // Recently downloaded — open the item in the library
          var it = MD._recent && MD._recent[parseInt(card.getAttribute('data-recent-idx'), 10)];
          if (it && it.jellyfin_item_id && window.TentacleDetails && window.TentacleDetails.show) {
            window.TentacleDetails.show(it.jellyfin_item_id, it.media_type === 'series' ? 'Series' : 'Movie');
          }
        } else if (card.hasAttribute('data-searching-idx')) {
          // Searching — the title's Discover detail (manage / episodes / delete)
          var sit = MD._searching && MD._searching[parseInt(card.getAttribute('data-searching-idx'), 10)];
          // Everything in Searching is in Radarr/Sonarr, and every viewer may
        // manage what they see there (non-admins only see their own requests).
        if (sit) showDetailModal(Object.assign({}, sit, { requested: true, can_manage: true, in_library: false, _fromSearching: true }));
        } else if (card.hasAttribute('data-upcoming-idx')) {
          idx = parseInt(card.getAttribute('data-upcoming-idx'), 10);
          var uit = MD._unreleased && MD._unreleased[idx];
          if (uit) showUpcomingModal(uit);
        }
      });
    }
  }

  // ── Upcoming Release Modal ──────────────────────────────────────────
  function showUpcomingModal(item) {
    var old = document.getElementById('mdUpcomingModal');
    if (old) old.remove();

    var backdrop = item.poster_path
      ? _imgUrl(item.poster_path, 'w780')
      : '';
    var poster = item.poster_path
      ? '<img src="' + escAttr(_imgUrl(item.poster_path, 'w342')) + '">'
      : '';

    // Build release dates list
    var datesHtml = '';
    var allDates = item.all_dates || {};
    var dateEntries = Object.keys(allDates);
    if (dateEntries.length > 0) {
      datesHtml = '<div class="md-up-dates">' +
        '<div class="md-up-dates-title">Release Dates</div>' +
        dateEntries.map(function (label) {
          var d = allDates[label];
          var isCurrent = (d === item.release_date && label === item.release_type);
          var now = new Date();
          var rd = new Date(d + 'T00:00:00');
          var isPast = rd <= now;
          var cls = isCurrent ? ' md-up-date-active' : (isPast ? ' md-up-date-past' : '');
          var suffix = isCurrent ? ' <span class="md-up-date-countdown">(countdown)</span>' : (isPast ? ' <span class="md-up-date-past-label">(released)</span>' : '');
          return '<div class="md-up-date-row' + cls + '">' +
            '<span class="md-up-date-label">' + esc(label) + '</span>' +
            '<span class="md-up-date-value">' + esc(d) + suffix + '</span>' +
          '</div>';
        }).join('') +
      '</div>';
    }

    // Countdown
    var countdownHtml = '';
    if (item.release_date && item.release_type) {
      var rd = new Date(item.release_date + 'T00:00:00');
      var diff = Math.ceil((rd - new Date()) / 86400000);
      var countdownText = diff <= 0 ? 'Releasing soon' : diff === 1 ? 'Tomorrow' : diff + ' days';
      countdownHtml = '<div class="md-up-countdown">' +
        '<span class="md-up-countdown-num">' + countdownText + '</span>' +
        '<span class="md-up-countdown-label">until ' + esc(item.release_type) + ' release</span>' +
      '</div>';
    }

    // Trailer button
    var trailerHref = safeTrailerUrl(item.trailer_url);
    var trailerBtn = trailerHref
      ? '<a href="' + escAttr(trailerHref) + '" target="_blank" rel="noopener" class="md-up-trailer-btn">' +
          '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M8 5v14l11-7z"/></svg>' +
          'Watch Trailer' +
        '</a>'
      : '';

    var overlay = document.createElement('div');
    overlay.id = 'mdUpcomingModal';
    overlay.className = 'md-up-overlay';
    overlay.innerHTML =
      '<div class="md-up-modal">' +
        (backdrop ? '<div class="md-up-backdrop"></div>' : '') +
        '<button class="md-up-close">&times;</button>' +
        '<div class="md-up-body">' +
          '<div class="md-up-poster">' + poster + '</div>' +
          '<div class="md-up-info">' +
            '<div class="md-up-title">' + esc(item.title) + '</div>' +
            '<div class="md-up-meta">' + esc(item.year || '') + ' \u00b7 Movie</div>' +
            (item.overview ? '<div class="md-up-overview">' + esc(item.overview) + '</div>' : '') +
            countdownHtml +
            datesHtml +
            '<div class="md-up-actions">' + trailerBtn + '</div>' +
          '</div>' +
        '</div>' +
      '</div>';

    var upBackdrop = backdrop && overlay.querySelector('.md-up-backdrop');
    // Set as a style property: an address is never parsed as markup or CSS text.
    if (upBackdrop) upBackdrop.style.backgroundImage = 'url("' + String(backdrop).replace(/["\\\n\r\f]/g, encodeURIComponent) + '")';
    document.body.appendChild(overlay);
    requestAnimationFrame(function () { overlay.classList.add('md-visible'); });

    // Jellyfin's phone apps have no second window for target="_blank": open the
    // trailer through the app (an in-app browser), as Jellyfin's own links do (#877).
    var upTrailer = overlay.querySelector('.md-up-trailer-btn');
    if (upTrailer) upTrailer.addEventListener('click', function (e) {
      var shell = window.NativeShell;
      var host = shell && shell.AppHost;
      if (shell && typeof shell.openUrl === 'function' && host && typeof host.supports === 'function' && host.supports('externallinks')) {
        e.preventDefault();
        shell.openUrl(upTrailer.getAttribute('href'));
      }
    });

    overlay.querySelector('.md-up-close').addEventListener('click', function () {
      overlay.classList.remove('md-visible');
      setTimeout(function () { overlay.remove(); }, 200);
    });
    overlay.addEventListener('click', function (e) {
      if (e.target === overlay) {
        overlay.classList.remove('md-visible');
        setTimeout(function () { overlay.remove(); }, 200);
      }
    });
  }

  // ── Polling (shared) ────────────────────────────────────────────────
  function startActivityPolling() {
    stopActivityPolling();
    ACT.timer = setInterval(function () {
      if (!ACT.active && !MD.active) {
        stopActivityPolling();
        return;
      }
      // One poll at a time: behind a slow backend every 3 s tick used to add
      // another request on top of the ones still outstanding.
      if (ACT.pollSince && pollClock() - ACT.pollSince < POLL_STALE_MS) return;
      var tok = ++ACT.pollToken;
      ACT.pollSince = pollClock();
      apiGet('TentacleDiscover/Activity?userId=' + window.ApiClient.getCurrentUserId()).then(function (data) {
        if (tok !== ACT.pollToken) return;   // given up on; a newer poll owns the page
        ACT.pollSince = 0;
        MD.activityData = data;
        var count = activityCount(data);
        window.dispatchEvent(new CustomEvent('tentacle-activity-count', { detail: count }));

        // Re-render activity page if visible
        if (ACT.active) {
          renderActivityContent(data);
        }
      }).catch(function () { if (tok === ACT.pollToken) ACT.pollSince = 0; });
    }, 3000);
  }

  function stopActivityPolling() {
    if (ACT.timer) {
      clearInterval(ACT.timer);
      ACT.timer = null;
    }
    ACT.pollSince = 0;
    ACT.pollToken++;   // an answer still on its way belongs to the stopped poller
  }

  // Background badge polling — runs on home page even when overlays are closed
  var _badgeTimer = null;
  var _badgeIdleTicks = 0; // consecutive empty polls, used for idle backoff
  function startBadgePolling() {
    if (_badgeTimer) return; // already running
    _badgeIdleTicks = 0;
    // The first look at once: the badge used to stay empty for the first 10 s
    setTimeout(badgeTick, 0);
    _badgeTimer = setInterval(badgeTick, 10000); // slower interval for background
  }

  function badgeTick() {
    if (!_badgeTimer) return;
    if (!isHomePage()) { stopBadgePolling(); return; }
    // Don't poll if either overlay has its own polling
    if (ACT.timer) return;
    // Skip the network request when Discover is disabled (config fetched).
    // null = config not yet known, so we still poll once to seed the badge.
    if (MD.enabled === false) return;
    // Idle backoff — once nothing is active, only poll every other tick (~20s)
    // instead of every 10s, until activity resumes.
    if (_badgeIdleTicks > 0 && (_badgeIdleTicks % 2) === 1) { _badgeIdleTicks++; return; }
    apiGet('TentacleDiscover/Activity?userId=' + window.ApiClient.getCurrentUserId()).then(function (data) {
      MD.activityData = data;
      var count = activityCount(data);
      _badgeIdleTicks = count > 0 ? 0 : (_badgeIdleTicks + 1);
      window.dispatchEvent(new CustomEvent('tentacle-activity-count', { detail: count }));
    }).catch(function () {});
  }

  function stopBadgePolling() {
    if (_badgeTimer) {
      clearInterval(_badgeTimer);
      _badgeTimer = null;
    }
  }


  // ── Live: Tentacle says requests or downloads changed ────────────────
  // tentacle-notifications.js hears it on Jellyfin's socket (an approval, a
  // decline, a download that started, finished or was removed) and sends
  // "tentacle-changed": the navbar badge and an open Activity follow at once.
  var _live = { busy: false, again: false };
  function refreshActivityNow() {
    if (MD.enabled === false || !window.ApiClient || !window.ApiClient.getCurrentUserId()) return;
    if (_live.busy) { _live.again = true; return; }
    _live.busy = true;
    apiGet('TentacleDiscover/Activity?userId=' + window.ApiClient.getCurrentUserId()).then(function (data) {
      MD.activityData = data;
      window.dispatchEvent(new CustomEvent('tentacle-activity-count', { detail: activityCount(data) }));
      if (ACT.active) renderActivityContent(data);
    }).catch(function () {}).then(function () {
      _live.busy = false;
      if (_live.again) { _live.again = false; refreshActivityNow(); }
    });
  }
  window.addEventListener('tentacle-changed', function (e) {
    var topics = (e && e.detail && e.detail.topics) || [];
    if (topics.indexOf('activity') !== -1 || topics.indexOf('requests') !== -1) refreshActivityNow();
  });

  // ── Public API ──────────────────────────────────────────────────────
  window.TentacleDiscover = {
    show: function () {
      showDiscover();
    },
    // Backwards compat — now opens standalone Activity
    showActivity: function () {
      window.TentacleActivity.show();
    },
    hide: function () {
      hideDiscover();
    },
    isActive: function () {
      return MD.active;
    },
    // Shared functions for tentacle-search.js and tentacle-details.js
    showDetailModal: showDetailModal,
    getDownloadInfo: getDownloadInfo,
    esc: esc,
    // Open modal with episode management auto-triggered
    showManageEpisodes: function (item) {
      MD._pendingAction = 'manage';
      showDetailModal(item);
    },
    showDownloadMore: function (item) {
      MD._pendingAction = 'downloadMore';
      showDetailModal(item);
    },
  };

  window.TentacleActivity = {
    show: function () {
      showActivity();
    },
    hide: function () {
      hideActivity();
    },
    isActive: function () {
      return ACT.active;
    }
  };

  // ── Start ───────────────────────────────────────────────────────────
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', waitForReady);
  } else {
    waitForReady();
  }

  // Route param for the overlays — '#/home.html?tentacle=discover|activity'.
  // Gives Discover/Activity real URLs: direct navigation from ANY page,
  // browser back/forward, and refresh all work. The Jellyfin router treats
  // the route as home (and ignores the unknown param), so home renders
  // behind the overlay as before.
  function overlayRouteParam() {
    var m = (location.hash || '').match(/[?&]tentacle=(discover|activity)\b/);
    return m ? m[1] : null;
  }

  var _navTimer = null;
  var navHandler = function () {
    if (window.TentacleStandAside && window.TentacleStandAside()) return; // TV layout — no overlays, no injected tab
    closeModal();
    var route = overlayRouteParam();
    // A page (re)loaded here gets its events before Jellyfin has its ApiClient;
    // opening now would fail and stay on "Loading...". init() opens it.
    if (route && !apiReady()) return;
    if (route === 'discover') {
      if (!MD.active) showDiscover();
    } else if (route === 'activity') {
      if (!ACT.active) showActivity();
    } else {
      // No overlay route — hide overlays if they were open
      if (MD.active) hideDiscover();
      if (ACT.active) hideActivity();
      if (!isHomePage()) stopBadgePolling();
    }
    // Debounce tryInject to avoid multiple concurrent calls from rapid nav events
    if (_navTimer) clearTimeout(_navTimer);
    _navTimer = setTimeout(function () { _navTimer = null; tryInject(); }, 300);
  };
  // Primary: viewshow — Jellyfin's own SPA navigation event (most reliable)
  document.addEventListener('viewshow', navHandler);
  // Fallback: hashchange + popstate for edge cases (browser back/forward)
  window.addEventListener('hashchange', navHandler);
  window.addEventListener('popstate', navHandler);
  window.addEventListener('pageshow', navHandler);

  // Deep link / refresh: if the page loaded directly on an overlay route,
  // open it once the app has booted (viewshow usually covers this, but not
  // every load path fires one).
  setTimeout(function () {
    if (overlayRouteParam()) navHandler();
  }, 800);

})();
