// Tentacle - Pages JS
// History, Library, Collections, Duplicates, Lists page logic

// ── Shared state ──────────────────────────────────────────────────────────
const pages = {
  lib: { type: 'all', src: 'all', sourceTag: null, listId: null, listStatus: null, sort: 'date_desc', offset: 0, limit: 48, items: [], total: 0 },
  dup: { filter: 'pending', items: [] },
  history: { runs: [], snapshots: {} },
  chart: null,
};

// ── Utility ───────────────────────────────────────────────────────────────
function escapeAttr(str) {
  if (!str) return '';
  return String(str).replace(/&/g,'&amp;').replace(/'/g,'&#39;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}
// A title's scores as the pages show them: "IMDb 8.0" and "Rotten Tomatoes
// 94%", each left out when the title has none (never a dash or 0).
function scoreParts(d) {
  const out = [];
  const imdb = Number(d && d.imdb_rating);
  const rt = Number(d && d.rt_score);
  if (imdb > 0) out.push(`IMDb ${imdb.toFixed(1)}`);
  if (rt > 0) out.push(`Rotten Tomatoes ${Math.round(rt)}%`);
  return out;
}
// Year · runtime · scores, without empty parts
function detailMetaLine(year, runtime, d) {
  return [year || '—', runtime ? runtime + 'm' : '', ...scoreParts(d)].filter(Boolean).map(escapeAttr).join(' · ');
}
// The scores under a card's title, one per line so "Rotten Tomatoes 94%" is
// never cut off on a narrow card ('' when it has none)
function cardScoresLine(d) {
  return scoreParts(d).map(p => `<div class="lib-card-meta lib-card-scores">${escapeAttr(p)}</div>`).join('');
}
// For a value inside a quoted JS string in an inline handler:
// onclick="f('${escapeJS(x)}')". The browser decodes character references in
// the attribute before the JS runs, so & < > are escaped too (a title that
// contains the text "&#39;" stays that text), and so are line breaks, which
// would end the string.
function escapeJS(str) {
  if (!str) return '';
  return String(str).replace(/\\/g,'\\\\').replace(/'/g,'\\x27').replace(/"/g,'\\x22').replace(/`/g,'\\x60').replace(/\u2018/g,'\\x27').replace(/\u2019/g,'\\x27').replace(/\u201C/g,'\\x22').replace(/\u201D/g,'\\x22')
    .replace(/&/g,'\\x26').replace(/</g,'\\x3c').replace(/>/g,'\\x3e').replace(/\r/g,'\\r').replace(/\n/g,'\\n').replace(/\u2028/g,'\\u2028').replace(/\u2029/g,'\\u2029');
}
// Quality profile picker for an add. "Default" (the profile picked in
// Settings) sends nothing; any other choice is sent as this request's
// override. Never preselect the *arr's first profile: it is usually "Any".
// Only an admin can open Settings, so anyone else is told an admin picks it.
function _profileOptionsHtml(profiles) {
  const def = (profiles || []).find(p => p.is_default);
  const first = def
    ? `<option value="">Default — ${escapeAttr(def.name)}</option>`
    : state.currentUser?.is_admin
      ? '<option value="">Default (none picked yet — set one in Settings)</option>'
      : '<option value="">Default (none picked yet — an admin has to pick one)</option>';
  return first + (profiles || []).filter(p => !p.is_default)
    .map(p => `<option value="${escapeAttr(String(p.id))}">${escapeAttr(p.name)}</option>`).join('');
}
function _trailerBtn(url) {
  if (!url) return '';
  return ` <button class="btn btn-secondary btn-sm" onclick="event.stopPropagation();_playTrailerInModal('${escapeJS(url)}')" style="margin-left:6px"><svg viewBox="0 0 24 24" fill="currentColor" width="14" height="14" style="vertical-align:-2px;margin-right:4px"><path d="M8 5v14l11-7z"/></svg>Trailer</button>`;
}
function _playTrailerInModal(url) {
  const match = url.match(/[?&]v=([^&]+)/);
  if (!match) return window.open(url, '_blank');
  const id = match[1];
  const overlay = document.createElement('div');
  overlay.id = 'trailer-overlay';
  overlay.style.cssText = 'position:fixed;inset:0;z-index:99999;background:rgba(0,0,0,0.85);display:flex;align-items:center;justify-content:center;cursor:pointer';
  overlay.innerHTML = `<iframe src="https://www.youtube-nocookie.com/embed/${id}?autoplay=1&rel=0" style="width:80vw;max-width:960px;aspect-ratio:16/9;border:none;border-radius:8px" allow="autoplay;encrypted-media" allowfullscreen></iframe>`;
  overlay.addEventListener('click', function(e) { if (e.target === overlay) overlay.remove(); });
  var escHandler = function(e) { if (e.key === 'Escape') { overlay.remove(); document.removeEventListener('keydown', escHandler); } };
  document.addEventListener('keydown', escHandler);
  document.body.appendChild(overlay);
}

// ── HISTORY PAGE ──────────────────────────────────────────────────────────
async function loadHistory() {
  try {
    const data = await api('/api/sync/history?limit=50');
    pages.history.runs = data.runs;
    renderHistorySummary(data.runs);
    renderHistoryRuns(data.runs);
    populateChartCategories(data.runs);
  } catch (e) {
    document.getElementById('history-runs').innerHTML =
      '<div class="empty-state"><p>Failed to load history</p></div>';
  }
}

function renderHistorySummary(runs) {
  const el = document.getElementById('history-summary');
  if (!runs.length) { el.innerHTML = ''; return; }

  const totalMovies = runs.reduce((s, r) => s + (r.movies_new || 0), 0);
  const totalSeries = runs.reduce((s, r) => s + (r.series_new || 0), 0);
  const avgDuration = runs.filter(r => r.duration_seconds)
    .reduce((s, r, _, a) => s + r.duration_seconds / a.length, 0);

  el.innerHTML = `
    <div class="stat-card">
      <div class="stat-accent" style="background:var(--accent)"></div>
      <div class="stat-label">Total Runs</div>
      <div class="stat-value">${runs.length}</div>
      <div class="stat-sub">${runs.filter(r=>r.status==='completed').length} successful</div>
    </div>
    <div class="stat-card">
      <div class="stat-accent" style="background:var(--green)"></div>
      <div class="stat-label">Movies Added</div>
      <div class="stat-value">${totalMovies.toLocaleString()}</div>
      <div class="stat-sub">across all runs</div>
    </div>
    <div class="stat-card">
      <div class="stat-accent" style="background:var(--pink)"></div>
      <div class="stat-label">Series Added</div>
      <div class="stat-value">${totalSeries.toLocaleString()}</div>
      <div class="stat-sub">avg ${Math.round(avgDuration/60)}m per sync</div>
    </div>`;
}

function renderHistoryRuns(runs) {
  const el = document.getElementById('history-runs');
  if (!runs.length) {
    el.innerHTML = '<div class="empty-state" style="padding:40px"><p>No sync runs yet. Run your first sync to see history here.</p></div>';
    return;
  }

  el.innerHTML = runs.map(run => {
    const date = run.started_at ? new Date(run.started_at) : null;
    const dateStr = date ? date.toLocaleDateString() + ' ' + date.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}) : '—';
    const duration = run.duration_seconds ? `${Math.round(run.duration_seconds/60)}m ${run.duration_seconds%60}s` : '—';
    const statusColor = run.status === 'completed' ? 'green' : (run.status === 'running' || run.status === 'finishing') ? 'amber' : 'red';

    const catStats = run.category_stats || {};
    const catPills = Object.entries(catStats)
      .sort((a,b) => (b[1].new||0) - (a[1].new||0))
      .slice(0, 8)
      .map(([name, stats]) => `
        <span class="run-cat-pill ${stats.new > 0 ? 'has-new' : ''}">
          ${escapeAttr(name.split(' - ').pop())} ${stats.new > 0 ? `+${Number(stats.new) || 0}` : escapeAttr(String(stats.total || ''))}
        </span>`).join('');

    return `
      <div class="run-row">
        <div class="run-header">
          <div class="dot dot-${statusColor}"></div>
          <span style="font-size:13px;font-weight:500">${escapeAttr(run.provider_name)}</span>
          <span class="badge badge-gray">${escapeAttr(run.sync_type)}</span>
          ${run.status === 'finishing' ? '<span class="badge badge-amber" title="The VOD part is done; Jellyfin is still being updated (library scan, tags, playlists)">updating Jellyfin</span>' : ''}
          <span style="font-size:12px;color:var(--text3);font-family:'DM Mono',monospace">${dateStr}</span>
          <span style="font-size:11px;color:var(--text3);margin-left:auto">⏱ ${duration}</span>
        </div>
        <div class="run-numbers">
          <div class="run-number"><span>+${run.movies_new||0}</span>movies new</div>
          <div class="run-number"><span>${run.movies_existing||0}</span>existing</div>
          <div class="run-number"><span>${run.movies_skipped||0}</span>skipped</div>
          <div class="run-number"><span>+${run.series_new||0}</span>series new</div>
          ${run.movies_failed > 0 ? `<div class="run-number" style="color:var(--red)"><span>${run.movies_failed}</span>failed</div>` : ''}
        </div>
        ${catPills ? `<div class="run-cats">${catPills}</div>` : ''}
        ${run.error_message ? `<div style="margin-top:8px;font-size:12px;color:var(--red);font-family:'DM Mono',monospace">${escapeAttr(run.error_message)}</div>` : ''}
      </div>`;
  }).join('');
}

function populateChartCategories(runs) {
  const cats = new Set();
  runs.forEach(run => {
    Object.keys(run.category_stats || {}).forEach(c => cats.add(c));
  });

  const sel = document.getElementById('chart-category');
  const current = sel.value;
  sel.innerHTML = '<option value="">Select a category...</option>' +
    [...cats].sort().map(c => `<option value="${c}" ${c===current?'selected':''}>${c}</option>`).join('');
}

function renderCategoryChart() {
  const category = document.getElementById('chart-category').value;
  const canvas = document.getElementById('category-chart');
  const empty = document.getElementById('chart-empty');

  if (!category) {
    canvas.style.display = 'none';
    empty.style.display = 'block';
    return;
  }

  const runs = pages.history.runs.filter(r =>
    r.category_stats && r.category_stats[category] && r.started_at
  ).reverse();

  if (!runs.length) {
    canvas.style.display = 'none';
    empty.style.display = 'block';
    empty.textContent = 'No data for this category yet';
    return;
  }

  canvas.style.display = 'block';
  empty.style.display = 'none';

  const labels = runs.map(r => new Date(r.started_at).toLocaleDateString());
  const totals = runs.map(r => r.category_stats[category].total || 0);
  const news = runs.map(r => r.category_stats[category].new || 0);

  if (pages.chart) pages.chart.destroy();

  pages.chart = new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          label: 'Total',
          data: totals,
          backgroundColor: 'rgba(139,128,255,0.2)',
          borderColor: 'rgba(139,128,255,0.7)',
          borderWidth: 1,
          type: 'line',
          tension: 0.3,
          fill: true,
          yAxisID: 'y',
        },
        {
          label: 'New',
          data: news,
          backgroundColor: 'rgba(74,222,128,0.5)',
          borderColor: 'rgba(74,222,128,0.8)',
          borderWidth: 1,
          yAxisID: 'y1',
        }
      ]
    },
    options: {
      responsive: true,
      interaction: { mode: 'index', intersect: false },
      plugins: { legend: { labels: { color: '#9090a8', font: { family: 'DM Mono', size: 11 } } } },
      scales: {
        x: { ticks: { color: '#5a5a72', font: { family: 'DM Mono', size: 10 } }, grid: { color: 'rgba(255,255,255,0.05)' } },
        y: { ticks: { color: '#5a5a72', font: { family: 'DM Mono', size: 10 } }, grid: { color: 'rgba(255,255,255,0.05)' }, position: 'left' },
        y1: { ticks: { color: '#4ade80', font: { family: 'DM Mono', size: 10 } }, grid: { drawOnChartArea: false }, position: 'right' },
      }
    }
  });
}

// ── LIBRARY PAGE ──────────────────────────────────────────────────────────
let _libRefreshTimer = null;

function _debouncedLibRefresh() {
  clearTimeout(_libRefreshTimer);
  _libRefreshTimer = setTimeout(async () => {
    const grid = document.getElementById('lib-grid');
    if (!grid) return;
    grid.style.transition = 'opacity 0.3s ease';
    grid.style.opacity = '0.4';
    pages.lib.offset = 0;
    pages.lib.items = [];
    await fetchLibraryPage();
    grid.style.opacity = '1';
  }, 2000);
}

// A title left the library (live.js: the live channel's "library" notes).
function libRemoveCard(tmdbId) {
  const grid = document.getElementById('lib-grid');
  if (!grid) return;
  const card = grid.querySelector(`[data-tmdb-id="${CSS.escape(String(tmdbId))}"]`);
  if (card) {
    card.classList.add('lib-card-exit');
    card.addEventListener('animationend', () => card.remove());
    pages.lib.items = pages.lib.items.filter(i => i.tmdb_id !== tmdbId);
    pages.lib.total = Math.max(0, pages.lib.total - 1);
  }
}

async function loadLibrary() {
  pages.lib.offset = 0;
  pages.lib.items = [];
  loadLibListPills();
  // Library is content only: the admin notices (problems, new categories,
  // duplicates, the last sync) are on Health, counted in the sidebar.
  await fetchLibraryPage();
  // Update following tab badge
  _updateFollowBadge();
}

// ── Library Stats Bar ──
async function loadLibStats() {
  try {
    const d = await api('/api/sync/dashboard');
    const lib = d.library || {};
    const el = (id, val) => { const e = document.getElementById(id); if (e) e.textContent = val; };
    el('lib-stat-movies', (lib.total_movies ?? 0).toLocaleString());
    el('lib-stat-series', (lib.total_series ?? 0).toLocaleString());
    el('lib-stat-downloaded', ((lib.radarr_movies || 0) + (lib.sonarr_series || 0)).toLocaleString());
    el('lib-stat-vod', ((lib.vod_movies || 0) + (lib.vod_series || 0)).toLocaleString());
    // Jellyfin connection banner (Health)
    const cfg = d.config || {};
    const jfBanner = document.getElementById('jellyfin-error-banner');
    if (jfBanner) {
      if (!cfg.jellyfin_url_configured) {
        document.getElementById('jellyfin-banner-title').textContent = 'Jellyfin is not set up';
        document.getElementById('jellyfin-banner-msg').textContent = 'Add its address and API key in Settings → Services.';
        jfBanner.style.display = '';
      } else if (cfg.jellyfin_connected === false) {
        document.getElementById('jellyfin-banner-title').textContent = 'Tentacle can\'t reach Jellyfin';
        document.getElementById('jellyfin-banner-msg').textContent = 'Check its address and API key in Settings → Services.';
        jfBanner.style.display = '';
      } else {
        jfBanner.style.display = 'none';
      }
      if (typeof setHealthAlert === 'function') setHealthAlert('jellyfin', jfBanner.style.display === '' ? 1 : 0, true);
    }
    // Update sidebar last sync
    const ts = d.status?.vod_sync?.timestamp;
    if (ts) {
      const sidebarSync = document.getElementById('sidebar-last-sync');
      if (sidebarSync) sidebarSync.textContent = dashTimeAgo(ts) || '—';
    }
  } catch (e) {   // the numbers can wait, but Health can't say Jellyfin answers
    if (typeof forgetHealthAlert === 'function') forgetHealthAlert('jellyfin');
  }
}

// ── Library Downloads Section ──
let _dlPollTimer = null;
let _dlPollActive = false;

async function loadLibDownloads() {
  try {
    const data = await _fetchActivity();
    renderLibDownloads(data);
    // Start polling only if there are active downloads
    const hasActive = data.downloads && data.downloads.length > 0;
    if (hasActive && !_dlPollTimer) {
      _dlPollActive = true;
      _dlPollTimer = setInterval(pollLibDownloads, 5000);
    } else if (!hasActive) {
      stopDownloadPolling();
    }
  } catch (e) {
    if (e && e.sessionExpired) return;
    const el = document.getElementById('lib-downloads');
    // Gave up after POLL_STALE_MS, or the connection failed: say so and let the
    // poller fill the panel in, instead of hiding it until the next visit.
    if (e && (e.name === 'AbortError' || e.name === 'TypeError')) {
      const body = document.getElementById('lib-dl-body');
      const countEl = document.getElementById('lib-dl-count');
      if (el) el.style.display = '';
      if (countEl) countEl.textContent = '';
      if (body) body.innerHTML = '<div class="dl-item" style="color:var(--text3)">Couldn\'t load downloads — retrying…</div>';
      if (!_dlPollTimer && !state.sessionExpired) {
        _dlPollActive = true;
        _dlPollTimer = setInterval(pollLibDownloads, 5000);
      }
      return;
    }
    // Endpoint not available: hide the section silently
    if (el) el.style.display = 'none';
  }
}

// ── One request at a time, per poller ──
// A slow Radarr/Sonarr can make one /api/activity answer take longer than the
// poll interval, so a poller skips its tick while its last request is out.
// api() has no timeout: a request still out after POLL_STALE_MS is given up on
// and CANCELLED. Merely dropping its answer would leave the connection open,
// and six open requests to one host (HTTP/1.1) block every other request the
// page makes. Without AbortController (very old browsers) an abandoned request
// can't be cancelled, so a poller keeps at most one of them.
const POLL_STALE_MS = 90000;
const _canAbort = typeof AbortController === 'function';
// Monotonic where available: a wall-clock jump (NTP fixing the time after
// boot) must not stall or rush the pollers.
function _pollClock() {
  return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
}
// GET /api/activity. Never through the HTTP cache: while a request for a URL is
// out, Chromium makes later identical GETs wait behind it (the cache lock), so
// one stuck request stalled every poll after it. A call without its own signal
// (a one-off refresh) gets one that gives up after POLL_STALE_MS.
function _fetchActivity(signal) {
  let timer = null;
  if (!signal && _canAbort) {
    const ctrl = new AbortController();
    timer = setTimeout(() => ctrl.abort(), POLL_STALE_MS);
    signal = ctrl.signal;
  }
  const opts = signal ? { signal, cache: 'no-store' } : { cache: 'no-store' };
  return api('/api/activity', opts).finally(() => { if (timer) clearTimeout(timer); });
}
function _newPoller() { return { since: 0, token: 0, ctrl: null, current: null, abandoned: 0 }; }
// A new request for this tick ({ req, signal }), or null to skip the tick.
function _pollStart(p) {
  if (p.current) {
    if (_pollClock() - p.since < POLL_STALE_MS || !_pollAbandon(p)) return null;
  }
  const ctrl = _canAbort ? new AbortController() : null;
  const req = { tok: ++p.token, abandoned: false };
  p.current = req; p.ctrl = ctrl; p.since = _pollClock();
  return { req, signal: ctrl ? ctrl.signal : undefined };
}
// Give up on the outstanding request. False when it can't be (no
// AbortController and one abandoned request is already out).
function _pollAbandon(p) {
  if (!p.current) return true;
  if (p.ctrl) p.ctrl.abort();
  else if (p.abandoned >= 1) return false;
  else { p.abandoned++; p.current.abandoned = true; }
  p.current = null; p.ctrl = null; p.since = 0;
  return true;
}
// A request finished (answer, error or abort). True when its answer is still wanted.
function _pollEnd(p, req) {
  if (req.abandoned) { p.abandoned--; return false; }
  if (p.current === req) { p.current = null; p.ctrl = null; p.since = 0; }
  return req.tok === p.token;
}
// Stop: an answer still on its way belongs to the stopped poller.
function _pollStop(p) {
  p.token++;
  _pollAbandon(p);   // if it can't be abandoned it keeps the slot; its answer is ignored
}

const _dlPoller = _newPoller();
let _dlPollErrors = 0;    // failed polls in a row
let _dlPollRetryAt = 0;   // _pollClock() before which a tick is skipped after an error
async function pollLibDownloads() {
  if (state.currentPage !== 'library') { stopDownloadPolling(); return; }
  if (_dlPollErrors && _pollClock() < _dlPollRetryAt) return;
  const start = _pollStart(_dlPoller);
  if (!start) return;
  let data = null, failed = false;
  try {
    data = await _fetchActivity(start.signal);
  } catch (e) { failed = true; if (e && e.sessionExpired) { stopDownloadPolling(); return; } }
  if (!_pollEnd(_dlPoller, start.req)) return;   // given up on, or polling stopped
  if (failed) {
    // A backend restart or a dropped connection: keep polling, backing off to
    // one try a minute, instead of freezing the panel until the next visit.
    _dlPollErrors++;
    _dlPollRetryAt = _pollClock() + Math.min(5000 * 2 ** (_dlPollErrors - 1), 60000);
    return;
  }
  _dlPollErrors = 0;
  renderLibDownloads(data);
  if (!data.downloads || data.downloads.length === 0) {
    stopDownloadPolling();
  }
}

function stopDownloadPolling() {
  if (_dlPollTimer) { clearInterval(_dlPollTimer); _dlPollTimer = null; }
  _dlPollActive = false;
  _dlPollErrors = 0;
  _pollStop(_dlPoller);
}

function renderLibDownloads(data) {
  const container = document.getElementById('lib-downloads');
  const body = document.getElementById('lib-dl-body');
  const countEl = document.getElementById('lib-dl-count');
  const badge = document.getElementById('dl-badge');
  if (!container || !body) return;

  const dls = data.downloads || [];
  if (badge) {
    badge.style.display = dls.length > 0 ? '' : 'none';
    badge.textContent = dls.length;
  }
  if (dls.length === 0) {
    container.style.display = 'none';
    return;
  }
  container.style.display = '';
  countEl.textContent = `(${dls.length})`;
  body.innerHTML = dls.map(d => {
    const pct = d.progress != null ? Math.round(d.progress) : 0;
    const rawStatus = (d.status || 'downloading').toLowerCase();
    const status = rawStatus === 'import_blocked' ? 'import blocked' : rawStatus;
    const statusClass = rawStatus === 'stuck' ? 'stuck' :
      rawStatus === 'import_blocked' ? 'blocked' :
      rawStatus.includes('import') ? 'importing' : rawStatus.includes('queue') || rawStatus === 'paused' ? 'queued' : 'downloading';
    const eta = d.eta ? ` · ${escapeAttr(d.eta)}` : '';
    const qual = d.quality ? ` · ${escapeAttr(d.quality)}` : '';
    const reqBy = d.requested_by ? `<span class="dl-requested-by">${escapeAttr(d.requested_by)}</span>` : '';
    return `<div class="dl-item">
      <div class="dl-item-title">${escapeAttr(d.title || 'Unknown')}${d.episode ? ' — ' + escapeAttr(d.episode) : ''}</div>
      ${reqBy}
      <div class="dl-item-status ${statusClass}">${escapeAttr(status)}${qual}${eta}</div>
      <div class="dl-item-bar"><div class="dl-item-bar-fill" style="width:${pct}%"></div></div>
      <div class="dl-item-pct">${pct}%</div>
    </div>`;
  }).join('');
}

// ── Library Sync Summary ──
let _lastSyncData = null;

async function loadLibSyncSummary() {
  const container = document.getElementById('lib-sync-summary');
  const timeEl = document.getElementById('lib-sync-time');
  const briefEl = document.getElementById('lib-sync-brief');
  if (!container) return;
  try {
    const data = await api('/api/sync/summary');
    if (!data || !data.completed_at) {
      container.style.display = 'none';
      return;
    }
    _lastSyncData = data;
    container.style.display = '';
    timeEl.textContent = dashTimeAgo(data.completed_at) || data.completed_at || '';
    // Build brief inline summary
    let brief = [];
    const totalNew = (data.providers || []).reduce((s, p) => s + (p.new_movies || 0) + (p.new_series || 0), 0);
    if (totalNew > 0) brief.push(`${totalNew} new VOD`);
    if (data.radarr_new > 0) brief.push(`${data.radarr_new} Radarr`);
    if (data.sonarr_new > 0) brief.push(`${data.sonarr_new} Sonarr`);
    // Check for any failures
    const hasFailure = (data.providers_detail || []).some(p => p.status === 'failed')
      || data.radarr_status === 'failed' || data.sonarr_status === 'failed'
      || data.jellyfin_status === 'failed';
    if (hasFailure) brief.push('<span style="color:var(--red)">errors</span>');
    if (brief.length === 0) brief.push('no changes');
    briefEl.innerHTML = '· ' + brief.join(' · ');
  } catch (e) {
    container.style.display = 'none';
  }
}

function openSyncDetailModal() {
  if (!_lastSyncData) return;
  const overlay = document.getElementById('modal-sync-detail');
  const body = document.getElementById('sync-detail-body');
  if (!overlay || !body) return;
  body.innerHTML = _buildSyncDetailHtml(_lastSyncData);
  showModal('modal-sync-detail');
}

function closeSyncDetailModal() {
  closeModal('modal-sync-detail');
}

function _syncStepHtml(icon, label, status, detail) {
  const colors = { ok: 'var(--green)', failed: 'var(--red)', skipped: 'var(--text3)' };
  const icons = { ok: '✓', failed: '✗', skipped: '–' };
  const c = colors[status] || 'var(--text3)';
  const ic = icons[status] || icon;
  return `<div style="display:flex;gap:10px;padding:10px 0;border-bottom:1px solid var(--border)">
    <div style="color:${c};font-size:14px;width:18px;text-align:center;flex-shrink:0;padding-top:1px">${ic}</div>
    <div style="flex:1;min-width:0">
      <div style="font-weight:500;color:var(--text);margin-bottom:2px">${label}</div>
      <div style="font-size:12px;color:var(--text3)">${detail}</div>
    </div>
  </div>`;
}

function _buildSyncDetailHtml(d) {
  let html = '';
  // Header with time info
  const timeAgo = dashTimeAgo(d.completed_at) || '';
  const duration = d.total_duration ? _fmtDuration(d.total_duration) : '';
  html += `<div style="margin-bottom:14px;padding-bottom:10px;border-bottom:1px solid var(--border)">
    <div style="font-size:12px;color:var(--text3)">Completed ${timeAgo}${duration ? ' · Duration: ' + duration : ''}</div>
  </div>`;

  // 1. Lists
  if (d.lists_updated && d.lists_updated.length > 0) {
    const parts = d.lists_updated.map(l => {
      let ch = [];
      if (l.added > 0) ch.push(`<span style="color:var(--green)">+${l.added}</span>`);
      if (l.removed > 0) ch.push(`<span style="color:var(--red)">-${l.removed}</span>`);
      return `${escapeAttr(l.name)} (${ch.join(', ')})`;
    });
    html += _syncStepHtml('↻', 'List Refresh', 'ok', parts.join(' · '));
  } else {
    html += _syncStepHtml('↻', 'List Refresh', 'ok', 'No list changes');
  }

  // 2. VOD Sync per provider
  const providers = d.providers_detail || d.providers || [];
  if (providers.length > 0) {
    providers.forEach(p => {
      if (p.status === 'failed') {
        html += _syncStepHtml('⟳', `VOD: ${escapeAttr(p.name)}`, 'failed', escapeAttr(p.error || 'Sync failed'));
        return;
      }
      let lines = [];
      const nm = p.new_movies || 0, ns = p.new_series || 0;
      const em = p.existing_movies || 0, es = p.existing_series || 0;
      const fm = p.failed_movies || 0, fs = p.failed_series || 0;
      const sm = p.skipped_movies || 0, ss = p.skipped_series || 0;
      // Movies line
      if (nm > 0 || em > 0) {
        let mParts = [];
        if (nm > 0) mParts.push(`<span style="color:var(--green)">${nm} new</span>`);
        mParts.push(`${em} existing`);
        if (fm > 0) mParts.push(`<span style="color:var(--red)">${fm} failed</span>`);
        if (sm > 0) mParts.push(`${sm} skipped`);
        lines.push(`Movies: ${mParts.join(', ')}`);
      }
      // Series line
      if (ns > 0 || es > 0) {
        let sParts = [];
        if (ns > 0) sParts.push(`<span style="color:var(--green)">${ns} new</span>`);
        sParts.push(`${es} existing`);
        if (fs > 0) sParts.push(`<span style="color:var(--red)">${fs} failed</span>`);
        if (ss > 0) sParts.push(`${ss} skipped`);
        lines.push(`Series: ${sParts.join(', ')}`);
      }
      // New titles
      if (p.movie_titles && p.movie_titles.length > 0) {
        lines.push(`<span style="color:var(--text3)">New movies: ${escapeAttr(p.movie_titles.join(', '))}</span>`);
      }
      if (p.series_titles && p.series_titles.length > 0) {
        lines.push(`<span style="color:var(--text3)">New series: ${escapeAttr(p.series_titles.join(', '))}</span>`);
      }
      // New categories
      if (p.new_categories && p.new_categories.length > 0) {
        lines.push(`<span style="color:var(--amber)">${p.new_categories.length} new categories: ${escapeAttr(p.new_categories.join(', '))}</span>`);
      }
      const dur = p.duration_seconds ? ` (${_fmtDuration(p.duration_seconds)})` : '';
      html += _syncStepHtml('⟳', `VOD: ${escapeAttr(p.name)}${dur}`, 'ok', lines.join('<br>') || 'No changes');
    });
  }

  // 3. Radarr
  if (d.radarr_status) {
    const detail = d.radarr_status === 'failed' ? '<span style="color:var(--red)">Scan failed</span>'
      : d.radarr_new > 0 ? `<span style="color:var(--green)">${d.radarr_new} new movie${d.radarr_new !== 1 ? 's' : ''} imported</span>`
      : 'No new movies';
    html += _syncStepHtml('⬇', 'Radarr Scan', d.radarr_status, detail);
  }

  // 4. Sonarr
  if (d.sonarr_status) {
    const detail = d.sonarr_status === 'failed' ? '<span style="color:var(--red)">Scan failed</span>'
      : d.sonarr_new > 0 ? `<span style="color:var(--green)">${d.sonarr_new} new series imported</span>`
      : 'No new series';
    html += _syncStepHtml('⬇', 'Sonarr Scan', d.sonarr_status, detail);
  }

  // 5. Jellyfin Pipeline
  if (d.jellyfin_status) {
    const detail = d.jellyfin_status === 'failed' ? '<span style="color:var(--red)">Pipeline failed</span>'
      : d.tags_pushed > 0 ? `${d.tags_pushed} tags pushed, playlists refreshed`
      : 'Playlists refreshed';
    html += _syncStepHtml('☁', 'Jellyfin Pipeline', d.jellyfin_status, detail);
  }

  // 6. EPG
  if (d.epg_synced) {
    html += _syncStepHtml('📡', 'TV guide', 'ok', escapeAttr(d.epg_details || 'TV guide refreshed'));
  }

  // 7. Cleanup
  if (d.orphans_removed > 0 || d.vod_orphans_removed > 0) {
    let parts = [];
    if (d.orphans_removed > 0) parts.push(`${d.orphans_removed} orphaned download(s)`);
    if (d.vod_orphans_removed > 0) parts.push(`${d.vod_orphans_removed} orphaned VOD record(s)`);
    html += _syncStepHtml('🧹', 'Cleanup', 'ok', 'Removed ' + parts.join(', '));
  }

  // Remove last border
  html = html.replace(/border-bottom:1px solid var\(--border\)"><\/div>\s*$/, '"></div>');

  return html;
}

function _fmtDuration(secs) {
  if (secs < 60) return `${secs}s`;
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  if (m < 60) return s > 0 ? `${m}m ${s}s` : `${m}m`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  return rm > 0 ? `${h}h ${rm}m` : `${h}h`;
}

// ── Stale files check (moved from Dashboard) ──
let _staleChecked = false;
async function checkStaleFiles() {
  if (_staleChecked) return;
  _staleChecked = true;
  if (!state.currentUser?.is_admin) return;
  try {
    const data = await api('/api/settings/stale-files');
    const show = !!(data.show || data.has_stale);
    if (show) {
      document.getElementById('stale-files-banner').style.display = '';
      document.getElementById('stale-strm-count').textContent = data.strm_count || 0;
    }
    if (typeof setHealthAlert === 'function') setHealthAlert('stale', show ? 1 : 0, false);
  } catch (e) { /* ignore */ }
}

// The user's lists are a group in the Source dropdown ("list:<id>"): a list
// shows the titles of it that are in the library.
async function loadLibListPills() {
  try {
    pages.lib.lists = await api('/api/lists');
  } catch (e) {
    pages.lib.lists = [];
  }
  renderSourceOptions(pages.lib.breakdown || {});
}

function _enterListMode() {
  pages.lib.type = 'all';
  pages.lib.src = 'all';
  pages.lib.sourceTag = null;
  pages.lib.listStatus = 'in_library';  // Library is browse-only — no missing items
  document.querySelectorAll('[data-libtype]').forEach(b => b.classList.remove('active'));
  const typeGrp = document.getElementById('lib-type-group');
  if (typeGrp) typeGrp.style.opacity = '0.35';
}

function _exitListMode() {
  pages.lib.listId = null;
  pages.lib.listStatus = null;
  document.querySelector('[data-libtype="all"]')?.classList.add('active');
  const typeGrp = document.getElementById('lib-type-group');
  if (typeGrp) typeGrp.style.opacity = '1';
}

function setLibSort(value) {
  pages.lib.sort = value;
  pages.lib.offset = 0;
  pages.lib.items = [];
  fetchLibraryPage();
}

function _libParams(offset, limit) {
  const { type, src, sourceTag, listId, listStatus, sort } = pages.lib;
  const params = new URLSearchParams({ limit, offset });
  if (listId) {
    params.set('list_id', listId);
    if (listStatus) params.set('list_status', listStatus);
  } else {
    if (type !== 'all') params.set('media_type', type);
    if (src !== 'all') params.set('source', src);
    if (sourceTag) params.set('source_tag', sourceTag);
  }
  if (sort && sort !== 'date_desc') params.set('sort', sort);
  const search = document.getElementById('lib-search')?.value.trim();
  if (search) params.set('search', search);
  return params;
}

async function fetchLibraryPage() {
  const { listId, sourceTag, offset, limit } = pages.lib;
  const el = document.getElementById('lib-grid');
  // Only the newest request may paint: a slow answer to an older search,
  // filter or sort must not replace the one on screen.
  const turn = pages.lib.turn = (pages.lib.turn || 0) + 1;

  if (offset === 0) {
    el.innerHTML = '<div class="loading-state" style="grid-column:1/-1"><div class="spinner"></div></div>';
  }

  try {
    const params = _libParams(offset, limit);
    const data = await api(`/api/library/items?${params}`);
    if (turn !== pages.lib.turn) return;
    pages.lib.total = data.total;

    if (offset === 0) {
      pages.lib.items = data.items;
      el.innerHTML = '';
      if (!listId && !sourceTag) renderSourceOptions(data.source_breakdown || {});
      // Update stats bar
      const statsEl = document.getElementById('lib-stats');
      if (statsEl) statsEl.textContent = `${data.total.toLocaleString()} item${data.total !== 1 ? 's' : ''}`;
    } else {
      pages.lib.items = [...pages.lib.items, ...data.items];
    }

    data.items.forEach(item => {
      el.insertAdjacentHTML('beforeend', renderLibCard(item));
    });

    const loadMore = document.getElementById('lib-load-more');
    loadMore.style.display = pages.lib.items.length < pages.lib.total ? 'block' : 'none';

    if (!data.items.length && offset === 0) {
      el.innerHTML = `<div class="empty-state" style="grid-column:1/-1">
        <img class="empty-mark" src="/static/brand/mark-white.svg" alt="">
        <p>${params.get('search') ? 'No titles match your search.'
          : listId ? 'No items found. Fetch the list first.'
          : params.get('media_type') || params.get('source') || params.get('source_tag') ? 'Nothing here with these filters.'
          : state.currentUser && state.currentUser.is_admin ? 'No content yet. Run a sync to populate your library.' : 'Nothing in the library yet.'}</p>
      </div>`;
    }
  } catch (e) {
    if (turn !== pages.lib.turn) return;
    if (offset === 0) el.innerHTML = _loadFailed('The library could not be loaded.', 'fetchLibraryPage()');
    else toast('More titles could not be loaded. Try again.', 'error');
  }
}

// ── ▶ Play / Open in Jellyfin ──
// Titles that can be watched now carry `jellyfin: {play, open}`
// (services/watch_links.py). Plain links into Jellyfin Web: on a phone an
// ordinary tap, so Android opens the Jellyfin app (PWA) when it is installed;
// on a computer a new tab, so Tentacle stays open. Play starts it in
// Jellyfin (where the person stopped, or a show's next episode).
const _WATCH_ICON_PLAY = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M8 5.5v13a1 1 0 0 0 1.5.86l10.4-6.5a1 1 0 0 0 0-1.72L9.5 4.64A1 1 0 0 0 8 5.5z"/></svg>';
// Save offline (the Offline page, offline.js): a movie, or a show's every
// episode; shown only to people who may save offline (offShowDownloadButtons).
function _offSaveBtn(itemId, isSeries) {
  if (!itemId) return '';
  const what = isSeries ? 'every episode of it' : 'it';
  return ` <span class="watch-btns"><button class="btn btn-sm btn-secondary off-dl" style="display:none" title="Save ${what} on this device to watch with no internet (Offline)"
    onclick="offlineSave('${escapeJS(itemId)}', this)">${_WATCH_ICON_DOWNLOAD}<span>Save offline</span></button></span>`;
}

const _WATCH_ICON_DOWNLOAD = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/></svg>';
const _WATCH_ICON_OPEN = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>';
function _watchTarget() {
  const touch = window.matchMedia && window.matchMedia('(hover: none) and (pointer: coarse)').matches;
  return touch ? '' : ' target="_blank" rel="noopener"';
}
// Play of a streamed title: ask Tentacle first whether it can open
// (/api/stream/problem, Dec 2026: an ended subscription made every streamed
// film spin and stop). A known reason is shown here, with "Play anyway"
// (a short-lived reason may be over already); nothing known (or no answer
// within 3 s) opens Jellyfin as before. The new tab is opened inside the
// click (Safari and Firefox block one opened after a wait) and pointed at
// Jellyfin, or closed, once the answer is in.
function _watchItem(href) {
  const m = /[?&]id=([0-9a-fA-F-]{32,36})/.exec(href || '');
  return m ? m[1].replace(/-/g, '') : '';
}
async function _watchCheck(ev) {
  const a = ev.target.closest && ev.target.closest('a.watch-play, a.watch-card-play, a.ep-play-btn');
  if (!a || ev.defaultPrevented || ev.button > 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
  const item = _watchItem(a.getAttribute('href'));
  if (!item) return;
  const href = a.href, blank = a.target === '_blank';
  const w = blank ? window.open('', '_blank') : null;
  if (blank && !w) return;      // no tab of our own: let the link open as it always did
  ev.preventDefault();
  ev.stopPropagation();
  if (w) w.opener = null;
  let problem = null;
  try {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 3000);
    const r = await fetch(`/api/stream/problem?item=${encodeURIComponent(item)}`, { signal: ctl.signal });
    clearTimeout(timer);
    if (r.ok) problem = (await r.json()).problem || null;
  } catch (e) { /* no answer: play as before */ }
  if (problem) {
    if (w) w.close();
    document.getElementById('stream-problem-title').textContent = problem.title || 'Can’t play this right now';
    document.getElementById('stream-problem-text').textContent = problem.text || '';
    const anyway = document.getElementById('stream-problem-play');
    anyway.href = href;
    if (blank) { anyway.target = '_blank'; anyway.rel = 'noopener'; } else { anyway.target = ''; }
    showModal('stream-problem-modal');
    const ok = document.getElementById('stream-problem-ok');
    if (ok) ok.focus();     // Enter dismisses, it doesn't play the title anyway
    return;
  }
  if (w) w.location.href = href;
  else location.href = href;
}
document.addEventListener('click', _watchCheck, true);
function _watchOk(links) {
  return !!(links && /^https?:\/\//.test(links.play || '') && /^https?:\/\//.test(links.open || ''));
}
// Two buttons, for a details view or a card's row of actions.
function watchButtons(links, cls = 'btn btn-sm') {
  if (!_watchOk(links)) return '';
  const t = _watchTarget();
  return `<span class="watch-btns"><a class="${cls} btn-primary watch-play" href="${escapeAttr(links.play)}"${t} onclick="event.stopPropagation()">${_WATCH_ICON_PLAY}<span>Play</span></a>`
    + `<a class="${cls} btn-secondary watch-open" href="${escapeAttr(links.open)}"${t} onclick="event.stopPropagation()" title="The title's page in Jellyfin">${_WATCH_ICON_OPEN}<span>Open in Jellyfin</span></a></span>`;
}
// Round buttons on a poster.
function watchCardButtons(links, title = '') {
  if (!_watchOk(links)) return '';
  const t = _watchTarget();
  const name = title ? ` ${title}` : '';
  return `<div class="watch-card-btns"><a class="watch-card-play" href="${escapeAttr(links.play)}"${t} onclick="event.stopPropagation()" title="Play${escapeAttr(name)}" aria-label="Play${escapeAttr(name)}">${_WATCH_ICON_PLAY}</a>`
    + `<a class="watch-card-open" href="${escapeAttr(links.open)}"${t} onclick="event.stopPropagation()" title="Open in Jellyfin" aria-label="Open${escapeAttr(name)} in Jellyfin">${_WATCH_ICON_OPEN}</a></div>`;
}

// A download became ready to watch (or went): the cards shown get ▶ Play /
// Open in Jellyfin, or lose them, without redrawing the grid (live.js).
async function libRefreshWatch() {
  const grid = document.getElementById('lib-grid');
  const shown = pages.lib.items.length;
  if (!grid || !shown) return;
  let data;
  try { data = await api(`/api/library/items?${_libParams(0, shown)}`); } catch (_) { return; }
  for (const item of data.items || []) {
    const card = grid.querySelector(`.lib-card[data-tmdb-id="${CSS.escape(String(item.tmdb_id))}"][data-media-type="${CSS.escape(item.media_type || '')}"]`);
    const poster = card && card.querySelector('.lib-card-poster');
    if (!poster) continue;
    const old = poster.querySelector('.watch-card-btns');
    const was = old ? old.querySelector('.watch-card-play')?.getAttribute('href') || '' : '';
    if (was === (_watchOk(item.jellyfin) ? item.jellyfin.play : '')) continue;
    if (old) old.remove();
    const html = watchCardButtons(item.jellyfin, item.title);
    if (html) poster.insertAdjacentHTML('beforeend', html);
  }
}

function renderLibCard(item) {
  // Library is browse-only — skip missing items entirely
  if (item.in_library === false) return '';

  // Normal in-library card
  const poster = item.poster_path
    ? `<img alt="" src="https://image.tmdb.org/t/p/w185${escapeAttr(item.poster_path)}" loading="lazy" onerror="this.outerHTML='<div class=\\'lib-card-poster-placeholder\\'>◫</div>'">`
    : `<div class="lib-card-poster-placeholder">◫</div>`;

  let badges = '';
  if (item.source === 'radarr' || item.source === 'sonarr') badges += `<span class="badge badge-green" style="font-size:9px;padding:1px 5px">DL</span>`;
  if (item.source_tag) badges += `<span class="badge badge-accent" style="font-size:9px;padding:1px 5px">${escapeAttr(item.source_tag)}</span>`;
  const sourceBadge = badges ? `<div class="lib-card-source" style="display:flex;flex-direction:column;gap:3px;align-items:flex-end">${badges}</div>` : '';

  return `
    <div class="lib-card" data-tmdb-id="${item.tmdb_id}" data-media-type="${escapeAttr(item.media_type || '')}" onclick="showMediaDetail(${item.tmdb_id}, '${escapeJS(item.media_type)}')">
      <div class="lib-card-poster">
        ${poster}
        ${sourceBadge}
        ${watchCardButtons(item.jellyfin, item.title)}
      </div>
      <div class="lib-card-info">
        <div class="lib-card-title" role="button" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();this.click()}" title="${escapeAttr(item.title)}">${escapeAttr(item.title)}</div>
        <div class="lib-card-meta">${item.year || '—'} · ${item.media_type === 'movie' ? '🎬' : '📺'}</div>
        ${cardScoresLine(item)}
      </div>
    </div>`;
}

let _addArrTmdbId = null;
let _addArrTvdbId = null;
let _addArrMediaType = 'movie';
let _epPickerSeasons = [];  // cached season list for current series
let _epPickerLoaded = {};   // season_number -> episodes array
// Add, Manage Episodes and Download More share one modal and one picker. Each
// opening clears everything the picker knows about the last title and takes a
// new token; an answer that arrives after the modal was opened again belongs to
// the earlier title and is dropped.
let _epPickerToken = 0;
function _resetEpisodePicker() {
  _epPickerSeasons = [];
  _epPickerLoaded = {};
  _vodEpisodes = {};
  _dlEpisodes = {};
  _unairedPerSeason = {};
  return ++_epPickerToken;
}

// Helper: resolve poster/backdrop URLs (TVDB sends full URLs, TMDB sends relative paths)
function _imgUrl(path, size) {
  if (!path) return '';
  if (path.startsWith('http') || path.startsWith('/api/discover/image-proxy/')) return path;
  return 'https://image.tmdb.org/t/p/' + size + path;
}

// What the add button says: family members whose requests wait for an admin
// "Request" (services/approvals.py), everyone else "Add to Radarr/Sonarr".
function _arrAddLabel(isSeries) {
  return state.requestMode && state.requestMode.mode === 'ask' ? 'Request' : `Add to ${isSeries ? 'Sonarr' : 'Radarr'}`;
}

// A request that now waits for an admin: say so, as good news.
function _arrPending(r) {
  if (!r || !(r.pending > 0)) return false;
  toast(r.detail || 'Sent for approval', 'success', 6000);
  closeModal('modal-add-to-radarr');
  return true;
}

// "Add to my favourites too" (#956): only when adding, off each time; the
// favourite is set in Jellyfin when the title arrives (stream or download).
function _arrFavouriteRow(show) {
  const row = document.getElementById('add-arr-favourite-row');
  if (!row) return;
  row.style.display = show ? 'flex' : 'none';
  document.getElementById('add-arr-favourite').checked = false;
}

async function showAddToRadarrModal(tmdbId, title, year, posterPath) {
  showAddToArrModal(tmdbId, title, year, posterPath, 'movie');
}

async function showAddToArrModal(tmdbId, title, year, posterPath, mediaType, tvdbId) {
  _resetManageMode(); // ensure modal is in add mode
  const tok = _resetEpisodePicker();
  _addArrTmdbId = tmdbId;
  _addArrTvdbId = tvdbId || 0;
  _addArrMediaType = mediaType || 'movie';
  const isSeries = _addArrMediaType === 'series';
  const arrName = isSeries ? 'Sonarr' : 'Radarr';

  document.getElementById('add-arr-modal-title').textContent = _arrAddLabel(isSeries);
  // Family members don't pick quality: the admin's default is used.
  const asking = state.requestMode && state.requestMode.mode === 'ask';
  document.getElementById('add-radarr-quality-group').style.display = asking ? 'none' : '';

  const modalBox = document.getElementById('add-arr-modal-box');
  modalBox.className = 'modal modal-arr';

  const info = document.getElementById('add-radarr-movie-info');
  const posterSrc = _imgUrl(posterPath, 'w185');
  const posterImg = posterSrc
    ? `<img alt="" src="${escapeAttr(posterSrc)}" style="border-radius:8px;width:80px;height:120px;object-fit:cover">`
    : `<div style="width:80px;height:120px;background:var(--bg3);border-radius:8px;display:flex;align-items:center;justify-content:center;color:var(--text3)">&#9707;</div>`;
  info.innerHTML = `${posterImg}<div style="display:flex;flex-direction:column;justify-content:center"><div style="font-weight:600;font-size:17px">${escapeAttr(title || 'Unknown')}</div><div style="color:var(--text2);font-size:14px">${escapeAttr(year || '')}</div></div>`;

  const select = document.getElementById('add-radarr-quality');
  select.innerHTML = '<option value="">Loading...</option>';
  try {
    const endpoint = isSeries ? '/api/lists/sonarr-profiles' : '/api/lists/radarr-profiles';
    const profiles = await api(endpoint);
    if (tok !== _epPickerToken) return;
    select.innerHTML = _profileOptionsHtml(profiles);
  } catch (e) {
    if (tok !== _epPickerToken) return;
    select.innerHTML = '<option value="">Default (couldn\'t load the list)</option>';
  }

  document.getElementById('sonarr-extra-fields').style.display = isSeries ? 'block' : 'none';
  const monitorWrap = document.getElementById('dl-more-monitor-wrap');
  if (monitorWrap) monitorWrap.style.display = 'none';

  // Reset episode picker state
  document.getElementById('episode-picker').style.display = 'none';
  document.getElementById('episode-picker-seasons').innerHTML = '';
  document.getElementById('add-sonarr-monitor').value = 'all';
  // A TVDB-only show has no TMDB id to find it by when it arrives.
  _arrFavouriteRow(!!_addArrTmdbId);

  const btn = document.getElementById('add-radarr-confirm-btn');
  btn.disabled = false;
  btn.textContent = _arrAddLabel(isSeries);
  showModal('modal-add-to-radarr');
}

async function confirmAddToArr() {
  if (!_addArrTmdbId && !_addArrTvdbId) return;
  const isSeries = _addArrMediaType === 'series';
  const arrName = isSeries ? 'Sonarr' : 'Radarr';
  const btn = document.getElementById('add-radarr-confirm-btn');
  btn.disabled = true;
  btn.textContent = 'Adding...';
  const qualityId = document.getElementById('add-radarr-quality').value;
  const isTvdbOnly = !_addArrTmdbId && _addArrTvdbId;
  const body = isTvdbOnly ? { tvdb_ids: [_addArrTvdbId] } : { tmdb_ids: [_addArrTmdbId] };
  if (qualityId) body.quality_profile_override = parseInt(qualityId);
  const favourite = !isTvdbOnly && document.getElementById('add-arr-favourite').checked;
  if (favourite) body.favourite = true;
  if (isSeries) {
    const monitorVal = document.getElementById('add-sonarr-monitor').value;
    body.season_folder = document.getElementById('add-sonarr-season-folder').checked;
    if (monitorVal === 'custom') {
      const selected = _getSelectedEpisodes();
      if (selected.length === 0) {
        toast('Select at least one episode', 'error');
        btn.disabled = false;
        btn.textContent = _arrAddLabel(isSeries);
        return;
      }
      body.monitor = 'none';
      body.selected_episodes = selected;
    } else {
      body.monitor = monitorVal;
    }
  }
  const endpoint = isSeries ? '/api/lists/add-to-sonarr' : '/api/lists/add-to-radarr';
  try {
    const r = await api(endpoint, { method: 'POST', body });
    if (_arrPending(r)) return;
    if (r.added > 0) {
      if (r.release_date && new Date(r.release_date) > new Date()) {
        const rd = new Date(r.release_date);
        const label = rd.toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' });
        toast(`Added to ${arrName} — releases ${label}, will download when available`, 'info', 6000);
      } else {
        toast(`Added to ${arrName}` + (r.favourite ? ' — it will be in your favourites when it arrives' : ''));
      }
      closeModal('modal-add-to-radarr');
    } else if (r.already_exists > 0) {
      toast(`Already in ${arrName}` + (r.favourite ? ' — it will be in your favourites when it arrives' : ''), 'info');
      closeModal('modal-add-to-radarr');
    } else {
      // The backend returns a plain-english reason in `detail` whenever it has
      // one — a bare "Failed to add" leaves the user nothing to act on.
      toast(r.detail || 'Failed to add', 'error', r.detail ? 8000 : undefined);
      btn.disabled = false;
      btn.textContent = _arrAddLabel(isSeries);
    }
  } catch (e) {
    toast(e.message, 'error');
    btn.disabled = false;
    btn.textContent = _arrAddLabel(isSeries);
  }
}

function confirmAddToRadarr() { confirmAddToArr(); }

// ── Episode Picker ──────────────────────────────────
async function onMonitorPresetChange(val) {
  const picker = document.getElementById('episode-picker');
  const modalBox = document.getElementById('add-arr-modal-box');
  if (val !== 'custom') {
    picker.style.display = 'none';
    modalBox.classList.remove('ep-expanded');
    return;
  }
  picker.style.display = 'block';
  modalBox.classList.add('ep-expanded');
  if (_epPickerSeasons.length > 0) return; // already loaded
  const tok = _epPickerToken;
  const loading = document.getElementById('episode-picker-loading');
  loading.style.display = 'block';
  try {
    const isTvdbOnly = !_addArrTmdbId && _addArrTvdbId;
    const seasonsUrl = isTvdbOnly
      ? `/api/discover/seasons-tvdb/${_addArrTvdbId}`
      : `/api/discover/seasons/${_addArrTmdbId}`;
    const data = await api(seasonsUrl);
    if (tok !== _epPickerToken) return;
    _epPickerSeasons = (data.seasons || []).filter(s => s.season_number > 0);
    _renderSeasons();
  } catch (e) {
    if (tok !== _epPickerToken) return;
    document.getElementById('episode-picker-seasons').innerHTML = '<div style="padding:12px;color:var(--text3)">Failed to load seasons</div>';
  }
  loading.style.display = 'none';
}

function _renderSeasons() {
  const container = document.getElementById('episode-picker-seasons');
  container.innerHTML = _epPickerSeasons.map(s => {
    const airYear = s.air_date ? ` (${s.air_date.substring(0, 4)})` : '';
    return `<div class="ep-picker-season" data-season="${s.season_number}">
      <div class="ep-picker-season-header" onclick="toggleSeasonAccordion(${s.season_number})">
        <span class="ep-arrow" id="ep-arrow-${s.season_number}">▶</span>
        <input type="checkbox" class="ep-picker-season-check" aria-label="${escapeAttr(s.name || 'Season ' + s.season_number)}: every episode" onclick="event.stopPropagation();toggleSeasonAll(${s.season_number}, this.checked)">
        <span>${escapeAttr(s.name || 'Season ' + s.season_number)}${airYear}</span>
        <span class="ep-count">${s.episode_count} ep</span>
      </div>
      <div class="ep-picker-episodes" id="ep-list-${s.season_number}"></div>
    </div>`;
  }).join('');
}

async function toggleSeasonAccordion(seasonNum) {
  const arrow = document.getElementById(`ep-arrow-${seasonNum}`);
  const list = document.getElementById(`ep-list-${seasonNum}`);
  const isOpen = list.classList.contains('open');
  if (isOpen) {
    list.classList.remove('open');
    arrow.classList.remove('open');
    return;
  }
  list.classList.add('open');
  arrow.classList.add('open');
  if (!_epPickerLoaded[seasonNum]) {
    const tok = _epPickerToken;
    const tmdbId = _downloadMoreTmdbId || _addArrTmdbId;
    const isTvdbOnly = !tmdbId && _addArrTvdbId;
    list.innerHTML = '<div style="padding:8px 28px;color:var(--text3);font-size:12px">Loading...</div>';
    try {
      const epUrl = isTvdbOnly
        ? `/api/discover/season-tvdb/${_addArrTvdbId}/${seasonNum}`
        : `/api/discover/season/${tmdbId}/${seasonNum}`;
      const data = await api(epUrl);
      if (tok !== _epPickerToken) return;
      _epPickerLoaded[seasonNum] = data.episodes || [];
      _renderEpisodes(seasonNum);
    } catch (e) {
      if (tok !== _epPickerToken) return;
      list.innerHTML = '<div style="padding:8px 28px;color:var(--text3);font-size:12px">Failed to load</div>';
    }
  }
}

function _renderEpisodes(seasonNum) {
  const eps = _epPickerLoaded[seasonNum] || [];
  const list = document.getElementById(`ep-list-${seasonNum}`);
  const vodEps = _vodEpisodes[String(seasonNum)] || _vodEpisodes[seasonNum] || [];
  const dlEps = _dlEpisodes[String(seasonNum)] || _dlEpisodes[seasonNum] || [];
  list.innerHTML = eps.map(ep => {
    const airDate = ep.air_date ? ep.air_date.substring(0, 10) : '';
    const epNum = `S${String(seasonNum).padStart(2, '0')}E${String(ep.episode_number).padStart(2, '0')}`;
    const title = ep.name || '';
    const isVod = vodEps.includes(ep.episode_number);
    const isDl = dlEps.includes(ep.episode_number);
    if (isVod || isDl) {
      const badgeText = isVod ? 'VOD' : 'DL';
      const badgeClass = isVod ? 'ep-badge-vod' : 'ep-badge-dl';
      return `<label class="ep-picker-ep ep-have">
        <input type="checkbox" checked disabled data-season="${seasonNum}" data-episode="${ep.episode_number}">
        <span class="ep-num">${epNum}</span>
        <span class="ep-title" title="${escapeAttr(title)}">${escapeAttr(title)}</span>
        <span class="ep-dl-badge ${badgeClass}">${badgeText}</span>
      </label>`;
    }
    return `<label class="ep-picker-ep">
      <input type="checkbox" data-season="${seasonNum}" data-episode="${ep.episode_number}" onchange="updateSeasonCheckbox(${seasonNum})">
      <span class="ep-num">${epNum}</span>
      <span class="ep-title" title="${escapeAttr(title)}">${escapeAttr(title)}</span>
      <span class="ep-date">${escapeAttr(airDate)}</span>
    </label>`;
  }).join('');
  _updateSeasonStatus(seasonNum, eps.length);
}

async function toggleSeasonAll(seasonNum, checked) {
  const list = document.getElementById(`ep-list-${seasonNum}`);
  // Open the season either way, so what the box changed is on screen (an untick
  // in Manage Episodes unmonitors the whole season on Save).
  if (!list.classList.contains('open')) {
    await toggleSeasonAccordion(seasonNum);
  }
  list.querySelectorAll('input[type="checkbox"]:not(:disabled)').forEach(cb => cb.checked = checked);
  updateSeasonCheckbox(seasonNum);
}

function updateSeasonCheckbox(seasonNum) {
  const list = document.getElementById(`ep-list-${seasonNum}`);
  if (!list) return;
  const cbs = list.querySelectorAll('input[type="checkbox"]');
  const allChecked = cbs.length > 0 && [...cbs].every(cb => cb.checked);
  const seasonCb = document.querySelector(`.ep-picker-season[data-season="${seasonNum}"] .ep-picker-season-check`);
  if (seasonCb) seasonCb.checked = allChecked;
}

function _updateSeasonStatus(seasonNum, totalEps) {
  const vodEps = _vodEpisodes[String(seasonNum)] || _vodEpisodes[seasonNum] || [];
  const dlEps = _dlEpisodes[String(seasonNum)] || _dlEpisodes[seasonNum] || [];
  const haveCount = new Set([...vodEps, ...dlEps]).size;
  const seasonEl = document.querySelector(`.ep-picker-season[data-season="${seasonNum}"]`);
  if (!seasonEl) return;
  // Counted as the season header counts it (_renderSeasonsWithVod): episodes
  // Sonarr says haven't aired don't make a season incomplete.
  totalEps = Math.max(0, totalEps - (_unairedPerSeason[seasonNum] || 0));

  // Season checkbox: ticked and disabled when the whole season is already
  // owned; otherwise left as the user set it (a tick that opened the season
  // stays ticked).
  const seasonCb = seasonEl.querySelector('.ep-picker-season-check');
  if (seasonCb) {
    const full = haveCount >= totalEps && totalEps > 0;
    if (full) seasonCb.checked = true;
    seasonCb.disabled = full;
  }

  // Update coverage indicator
  const countEl = seasonEl.querySelector('.ep-count');
  if (!countEl) return;
  if (haveCount === 0) {
    countEl.textContent = `${totalEps} ep`;
    countEl.className = 'ep-count';
  } else if (haveCount >= totalEps) {
    countEl.textContent = `${totalEps}/${totalEps}`;
    countEl.className = 'ep-count ep-count-full';
  } else {
    countEl.textContent = `${haveCount}/${totalEps}`;
    countEl.className = 'ep-count ep-count-partial';
  }
}

async function epPickerSelectAll() {
  // Expand all seasons so lazy-loaded episodes are rendered
  const seasons = document.querySelectorAll('#episode-picker-seasons .ep-picker-season');
  for (const s of seasons) {
    const sn = parseInt(s.dataset.season);
    const list = document.getElementById(`ep-list-${sn}`);
    if (list && !list.classList.contains('open')) {
      await toggleSeasonAccordion(sn);
    }
  }
  document.querySelectorAll('#episode-picker-seasons input[type="checkbox"]:not(:disabled)').forEach(cb => cb.checked = true);
}

async function epPickerSelectNone() {
  const seasons = document.querySelectorAll('#episode-picker-seasons .ep-picker-season');
  for (const s of seasons) {
    const sn = parseInt(s.dataset.season);
    const list = document.getElementById(`ep-list-${sn}`);
    if (list && !list.classList.contains('open')) {
      await toggleSeasonAccordion(sn);
    }
  }
  document.querySelectorAll('#episode-picker-seasons input[type="checkbox"]:not(:disabled)').forEach(cb => cb.checked = false);
}

function _getSelectedEpisodes() {
  const selected = [];
  document.querySelectorAll('#episode-picker-seasons .ep-picker-ep input[type="checkbox"]:checked:not(:disabled)').forEach(cb => {
    selected.push({ season: parseInt(cb.dataset.season), episode: parseInt(cb.dataset.episode) });
  });
  return selected;
}

// ── Manage Episodes (existing Sonarr series) ────────
let _manageTmdbId = null;

async function showManageEpisodesModal(tmdbId, title, year, posterPath) {
  _manageTmdbId = tmdbId;
  const tok = _resetEpisodePicker();

  const modalBox = document.getElementById('add-arr-modal-box');
  modalBox.className = 'modal modal-arr ep-expanded';

  document.getElementById('add-arr-modal-title').textContent = 'Manage Episodes';

  const info = document.getElementById('add-radarr-movie-info');
  const managePosterSrc = _imgUrl(posterPath, 'w185');
  const posterImg = managePosterSrc
    ? `<img alt="" src="${escapeAttr(managePosterSrc)}" style="border-radius:8px;width:80px;height:120px;object-fit:cover">`
    : `<div style="width:80px;height:120px;background:var(--bg3);border-radius:8px;display:flex;align-items:center;justify-content:center;color:var(--text3)">&#9707;</div>`;
  info.innerHTML = `${posterImg}<div style="display:flex;flex-direction:column;justify-content:center"><div style="font-weight:600;font-size:17px">${escapeAttr(title || 'Unknown')}</div><div style="color:var(--text2);font-size:14px">${escapeAttr(year || '')}</div></div>`;

  // Hide add-specific fields (and Download More's toggle, which Save here ignores)
  document.getElementById('add-radarr-quality').parentElement.style.display = 'none';
  _arrFavouriteRow(false);
  document.getElementById('sonarr-extra-fields').style.display = 'none';
  const monitorWrap = document.getElementById('dl-more-monitor-wrap');
  if (monitorWrap) monitorWrap.style.display = 'none';

  // Show episode picker directly
  const picker = document.getElementById('episode-picker');
  picker.style.display = 'block';
  const container = document.getElementById('episode-picker-seasons');
  container.innerHTML = '';
  const loading = document.getElementById('episode-picker-loading');
  loading.style.display = 'block';

  const btn = document.getElementById('add-radarr-confirm-btn');
  // Enabled once a list is shown: Save unmonitors every episode not ticked (#764).
  btn.disabled = true;
  btn.textContent = 'Save Changes';
  btn.setAttribute('onclick', 'confirmManageEpisodes()');

  showModal('modal-add-to-radarr');

  // Load episodes from Sonarr
  try {
    const data = await api(`/api/discover/sonarr-episodes/${tmdbId}`);
    if (tok !== _epPickerToken) return;
    if (!data.in_sonarr) {
      container.innerHTML = '<div style="padding:12px;color:var(--text3)">Series not found in Sonarr</div>';
      loading.style.display = 'none';
      return;
    }
    // Group episodes by season
    const seasonMap = {};
    for (const ep of data.episodes) {
      const sn = ep.seasonNumber;
      if (sn === 0) continue; // skip specials
      if (!seasonMap[sn]) seasonMap[sn] = [];
      seasonMap[sn].push(ep);
    }
    const seasonNums = Object.keys(seasonMap).map(Number).sort((a, b) => a - b);

    container.innerHTML = seasonNums.map(sn => {
      const eps = seasonMap[sn];
      const allMonitored = eps.every(e => e.monitored);
      return `<div class="ep-picker-season" data-season="${sn}">
        <div class="ep-picker-season-header" onclick="toggleSeasonAccordion(${sn})">
          <span class="ep-arrow" id="ep-arrow-${sn}">▶</span>
          <input type="checkbox" class="ep-picker-season-check" aria-label="Season ${sn}: every episode" onclick="event.stopPropagation();toggleSeasonAll(${sn}, this.checked)" ${allMonitored ? 'checked' : ''}>
          <span>Season ${sn}</span>
          <span class="ep-count">${eps.length} ep</span>
        </div>
        <div class="ep-picker-episodes" id="ep-list-${sn}"></div>
      </div>`;
    }).join('');

    // Pre-render episodes (we already have the data from Sonarr)
    for (const sn of seasonNums) {
      _epPickerLoaded[sn] = true; // mark as loaded so toggleSeasonAccordion doesn't re-fetch
      const list = document.getElementById(`ep-list-${sn}`);
      list.innerHTML = seasonMap[sn].map(ep => {
        const epNum = `S${String(sn).padStart(2, '0')}E${String(ep.episodeNumber).padStart(2, '0')}`;
        const dlBadge = _epSourceBadges(ep);
        return `<label class="ep-picker-ep">
          <input type="checkbox" ${ep.monitored ? 'checked' : ''} data-season="${sn}" data-episode="${ep.episodeNumber}" onchange="updateSeasonCheckbox(${sn})">
          <span class="ep-num">${epNum}</span>
          <span class="ep-title" title="${escapeAttr(ep.title || '')}">${escapeAttr(ep.title || '')}</span>
          ${dlBadge}
        </label>`;
      }).join('');
    }
    btn.disabled = !seasonNums.length;
  } catch (e) {
    if (tok !== _epPickerToken) return;
    container.innerHTML = '<div style="padding:12px;color:var(--text3)">Failed to load episodes</div>';
  }
  loading.style.display = 'none';
}

// Where an episode plays from, as Manage Episodes shows it (#889): the
// server's `source` (both, download, stream, upcoming, missing).
function _epSourceBadges(ep) {
  const src = ep.source || (ep.hasFile ? 'download' : 'missing');
  const out = [];
  if (src === 'download' || src === 'both') out.push('<span class="ep-dl-badge ep-badge-dl" title="Downloaded">DL</span>');
  if (src === 'stream' || src === 'both') out.push('<span class="ep-dl-badge ep-badge-vod" title="Plays from the provider">VOD</span>');
  if (src === 'upcoming') out.push('<span class="ep-dl-badge ep-badge-none">Not aired</span>');
  if (src === 'missing') out.push('<span class="ep-dl-badge ep-badge-none">Missing</span>');
  return out.join('');
}

async function confirmManageEpisodes() {
  if (!_manageTmdbId) return;
  const btn = document.getElementById('add-radarr-confirm-btn');
  btn.disabled = true;
  btn.textContent = 'Saving...';
  const selected = _getSelectedEpisodes();
  try {
    const r = await api('/api/discover/manage-episodes', {
      method: 'POST',
      body: { tmdb_id: _manageTmdbId, selected_episodes: selected, unmonitor_all: !selected.length },
    });
    if (r.success) {
      toast(`Updated — monitoring ${r.monitored} episode${r.monitored !== 1 ? 's' : ''}${r.searching ? `, searching ${r.searching} new` : ''}`);
      closeModal('modal-add-to-radarr');
    } else {
      toast('Failed to update', 'error');
      btn.disabled = false;
      btn.textContent = 'Save Changes';
    }
  } catch (e) {
    toast(e.message, 'error');
    btn.disabled = false;
    btn.textContent = 'Save Changes';
  }
}

// ── Download More Episodes (VOD series → Sonarr) ────────
let _downloadMoreTmdbId = null;
let _vodEpisodes = {};  // {season: [ep1, ep2, ...]} from VOD scan
let _dlEpisodes = {};   // {season: [ep1, ep2, ...]} from Sonarr (hasFile=true)
let _unairedPerSeason = {};  // {season: count} unaired episodes from Sonarr

async function showDownloadMoreModal(tmdbId, title, year, posterPath) {
  _downloadMoreTmdbId = tmdbId;
  const tok = _resetEpisodePicker();

  const modalBox = document.getElementById('add-arr-modal-box');
  modalBox.className = 'modal modal-arr ep-expanded';

  document.getElementById('add-arr-modal-title').textContent = 'Download More Episodes';

  const info = document.getElementById('add-radarr-movie-info');
  const dlMorePosterSrc = _imgUrl(posterPath, 'w185');
  const posterImg = dlMorePosterSrc
    ? `<img alt="" src="${escapeAttr(dlMorePosterSrc)}" style="border-radius:8px;width:80px;height:120px;object-fit:cover">`
    : `<div style="width:80px;height:120px;background:var(--bg3);border-radius:8px;display:flex;align-items:center;justify-content:center;color:var(--text3)">&#9707;</div>`;
  info.innerHTML = `${posterImg}<div style="display:flex;flex-direction:column;justify-content:center"><div style="font-weight:600;font-size:17px">${escapeAttr(title || 'Unknown')}</div><div style="color:var(--text2);font-size:14px">${escapeAttr(year || '')}</div></div>`;

  // Show quality profile selector (needed for Sonarr add), not to family
  // members whose requests wait for an admin (the default profile is used).
  document.getElementById('add-radarr-quality').parentElement.style.display =
    state.requestMode && state.requestMode.mode === 'ask' ? 'none' : '';
  document.getElementById('sonarr-extra-fields').style.display = 'none';

  // Load Sonarr quality profiles
  const select = document.getElementById('add-radarr-quality');
  select.innerHTML = '<option value="">Loading...</option>';
  try {
    const profiles = await api('/api/lists/sonarr-profiles');
    if (tok !== _epPickerToken) return;
    select.innerHTML = _profileOptionsHtml(profiles);
  } catch (e) {
    if (tok !== _epPickerToken) return;
    select.innerHTML = '<option value="">Default (couldn\'t load the list)</option>';
  }

  // Show monitor new episodes toggle
  let monitorToggle = document.getElementById('dl-more-monitor-new');
  if (!monitorToggle) {
    const wrap = document.createElement('div');
    wrap.id = 'dl-more-monitor-wrap';
    wrap.style.cssText = 'margin-bottom:16px;display:flex;align-items:center;gap:8px';
    wrap.innerHTML = '<input type="checkbox" id="dl-more-monitor-new" checked><label for="dl-more-monitor-new" style="font-size:13px;color:var(--text2);cursor:pointer">Auto-download new episodes</label>';
    document.getElementById('add-radarr-quality').parentElement.after(wrap);
    monitorToggle = document.getElementById('dl-more-monitor-new');
  }
  document.getElementById('dl-more-monitor-wrap').style.display = 'flex';
  monitorToggle.checked = true;
  _arrFavouriteRow(false);

  // Show episode picker
  const picker = document.getElementById('episode-picker');
  picker.style.display = 'block';
  const container = document.getElementById('episode-picker-seasons');
  container.innerHTML = '';
  const loading = document.getElementById('episode-picker-loading');
  loading.style.display = 'block';

  const btn = document.getElementById('add-radarr-confirm-btn');
  btn.disabled = false;
  btn.textContent = _arrAddLabel(true);
  btn.setAttribute('onclick', 'confirmDownloadMore()');

  showModal('modal-add-to-radarr');

  // Fetch TMDB seasons + VOD episodes + Sonarr episodes in parallel
  try {
    const [seasonsData, vodData, sonarrData] = await Promise.all([
      api(`/api/discover/seasons/${tmdbId}`),
      api(`/api/discover/vod-episodes/${tmdbId}`),
      api(`/api/discover/sonarr-episodes/${tmdbId}`).catch(() => ({ in_sonarr: false })),
    ]);
    if (tok !== _epPickerToken) return;

    if (vodData.has_episodes) {
      _vodEpisodes = vodData.episodes;
    }

    // Build downloaded episodes map and unaired counts from Sonarr
    const now = new Date();
    _unairedPerSeason = {};
    if (sonarrData.in_sonarr && sonarrData.episodes) {
      for (const ep of sonarrData.episodes) {
        if (ep.seasonNumber > 0) {
          // Track unaired episodes
          if (ep.airDateUtc && new Date(ep.airDateUtc) > now) {
            _unairedPerSeason[ep.seasonNumber] = (_unairedPerSeason[ep.seasonNumber] || 0) + 1;
          }
          // Track downloaded episodes (skip VOD — Sonarr sees .strm as hasFile)
          if (ep.hasFile) {
            const vodList = _vodEpisodes[String(ep.seasonNumber)] || _vodEpisodes[ep.seasonNumber] || [];
            if (vodList.includes(ep.episodeNumber)) continue;
            if (!_dlEpisodes[ep.seasonNumber]) _dlEpisodes[ep.seasonNumber] = [];
            _dlEpisodes[ep.seasonNumber].push(ep.episodeNumber);
          }
        }
      }
    }

    _epPickerSeasons = (seasonsData.seasons || []).filter(s => s.season_number > 0);
    _renderSeasonsWithVod();
  } catch (e) {
    if (tok !== _epPickerToken) return;
    container.innerHTML = '<div style="padding:12px;color:var(--text3)">Failed to load seasons</div>';
  }
  loading.style.display = 'none';
}

function _renderSeasonsWithVod() {
  const container = document.getElementById('episode-picker-seasons');
  container.innerHTML = _epPickerSeasons.map(s => {
    const sn = s.season_number;
    const airYear = s.air_date ? ` (${s.air_date.substring(0, 4)})` : '';
    const total = s.episode_count || 0;
    const unaired = _unairedPerSeason[sn] || 0;
    const aired = Math.max(0, total - unaired);
    const vodEps = _vodEpisodes[String(sn)] || _vodEpisodes[sn] || [];
    const dlEps = _dlEpisodes[String(sn)] || _dlEpisodes[sn] || [];
    const haveCount = new Set([...vodEps, ...dlEps]).size;
    let countText, countClass, checked;
    if (haveCount === 0) {
      countText = `${aired} ep`;
      countClass = 'ep-count';
      checked = false;
    } else if (haveCount >= aired) {
      countText = `${aired}/${aired}`;
      countClass = 'ep-count ep-count-full';
      checked = true;
    } else {
      countText = `${haveCount}/${aired}`;
      countClass = 'ep-count ep-count-partial';
      checked = false;
    }
    const unairedLabel = unaired > 0 ? ` <span style="color:var(--text3);font-size:11px">+${unaired} upcoming</span>` : '';
    return `<div class="ep-picker-season" data-season="${sn}">
      <div class="ep-picker-season-header" onclick="toggleSeasonAccordion(${sn})">
        <span class="ep-arrow" id="ep-arrow-${sn}">▶</span>
        <input type="checkbox" class="ep-picker-season-check" aria-label="Season ${sn}: every episode" ${checked ? 'checked' : ''} ${haveCount >= aired && aired > 0 ? 'disabled' : ''} onclick="event.stopPropagation();toggleSeasonAll(${sn}, this.checked)">
        <span>Season ${sn}${airYear}</span>
        <span class="${countClass}">${countText}</span>${unairedLabel}
      </div>
      <div class="ep-picker-episodes" id="ep-list-${sn}"></div>
    </div>`;
  }).join('');
}

async function confirmDownloadMore() {
  if (!_downloadMoreTmdbId) return;
  const selected = _getSelectedEpisodes();
  if (selected.length === 0) {
    toast('Select at least one episode', 'error');
    return;
  }

  const btn = document.getElementById('add-radarr-confirm-btn');
  btn.disabled = true;
  btn.textContent = 'Adding...';

  const qualityId = document.getElementById('add-radarr-quality').value;
  try {
    const r = await api('/api/lists/add-to-sonarr', {
      method: 'POST',
      body: {
        tmdb_ids: [_downloadMoreTmdbId],
        quality_profile_override: qualityId ? parseInt(qualityId) : undefined,
        selected_episodes: selected,
        monitor_new: document.getElementById('dl-more-monitor-new')?.checked || false,
      },
    });
    if (_arrPending(r)) return;
    if (r.added > 0) {
      const monitorMsg = document.getElementById('dl-more-monitor-new')?.checked ? ' + monitoring new episodes' : '';
      toast(`Added to Sonarr — downloading ${selected.length} episode${selected.length !== 1 ? 's' : ''}${monitorMsg}`);
      closeModal('modal-add-to-radarr');
    } else if (r.already_exists > 0) {
      toast('Already in Sonarr', 'error');
      btn.disabled = false;
      btn.textContent = _arrAddLabel(true);
    } else {
      toast(r.detail || 'Failed to add', 'error');
      btn.disabled = false;
      btn.textContent = _arrAddLabel(true);
    }
  } catch (e) {
    toast(e.message, 'error');
    btn.disabled = false;
    btn.textContent = _arrAddLabel(true);
  }
}

async function toggleFollow(tmdbId, follow) {
  try {
    await api(`/api/library/follow/${tmdbId}`, {
      method: 'POST',
      body: { follow },
    });
    toast(follow ? 'Following — new episodes will download automatically' : 'Unfollowed — no longer tracking new episodes');
  } catch (e) {
    toast(e.message || 'Failed to update', 'error');
    // Revert checkbox
    const cb = document.querySelector('.detail-follow-toggle input[type="checkbox"]');
    if (cb) cb.checked = !follow;
  }
}

function _resetManageMode() {
  // Restore add modal to normal state when closing
  document.getElementById('add-radarr-quality').parentElement.style.display = '';
  document.getElementById('add-radarr-confirm-btn').setAttribute('onclick', 'confirmAddToArr()');
  _manageTmdbId = null;
  _downloadMoreTmdbId = null;
  _addArrTvdbId = null;
  _vodEpisodes = {};
}

async function loadMoreLibrary() {
  if (pages.lib.loadingMore) return;
  pages.lib.loadingMore = true;
  const btn = document.querySelector('#lib-load-more button');
  if (btn) btn.disabled = true;
  try {
    pages.lib.offset = pages.lib.items.length;
    await fetchLibraryPage();
  } finally {
    pages.lib.loadingMore = false;
    if (btn) btn.disabled = false;
  }
}

// A part of a page that could not be loaded: what, and a way to try again.
function _loadFailed(text, retry) {
  return `<div class="empty-state" role="alert" style="grid-column:1/-1"><p>${escapeAttr(text)}</p>
    <button class="btn btn-secondary btn-sm" onclick="${escapeAttr(retry)}">Try again</button></div>`;
}

function setLibType(type, btn) {
  if (pages.lib.listId) {
    _exitListMode();
    const sel = document.getElementById('lib-source');
    if (sel) sel.value = 'all';
  }
  document.querySelectorAll('[data-libtype]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  _showLibMusic(type === 'music');
  if (type === 'music') {
    if (typeof loadMusicLibrary === 'function') loadMusicLibrary();
    setRoute('library', 'music');
    return;
  }
  setRoute('library', null);
  pages.lib.type = type;
  pages.lib.sourceTag = null;
  loadLibrary();
}

// Music has its own list and filters: it replaces the grid, the search, Source and Sort.
function _showLibMusic(on) {
  const show = (id, visible) => {
    const el = document.getElementById(id);
    if (el) el.style.display = visible ? (id === 'lib-grid' ? 'grid' : '') : 'none';
  };
  show('lib-music-panel', on);
  ['lib-grid', 'lib-search', 'lib-source', 'lib-sort', 'lib-stats'].forEach(id => show(id, !on));
  if (on) show('lib-load-more', false);
}

// The Source dropdown: everything, downloads, everything from providers, or
// one provider source ("Netflix Movies"), each with its own value.
function setLibSource(value) {
  if (String(value).startsWith('list:')) {
    pages.lib.listId = parseInt(String(value).slice(5), 10) || null;
    _enterListMode();
    pages.lib.offset = 0;
    pages.lib.items = [];
    fetchLibraryPage();
    return;
  }
  if (pages.lib.listId) _exitListMode();
  if (String(value).startsWith('tag:')) { pages.lib.src = 'all'; pages.lib.sourceTag = String(value).slice(4); }
  else { pages.lib.src = value || 'all'; pages.lib.sourceTag = null; }
  loadLibrary();
}

let libSearchTimer;
function searchLibrary() {
  clearTimeout(libSearchTimer);
  pages.lib.sourceTag = null;
  libSearchTimer = setTimeout(loadLibrary, 350);
}

function renderSourceOptions(breakdown) {
  const sel = document.getElementById('lib-source');
  if (!sel) return;
  pages.lib.breakdown = breakdown || {};
  const tags = Object.entries(breakdown || {}).sort((a, b) => b[1] - a[1]);
  const lists = pages.lib.lists || [];
  const current = pages.lib.listId ? 'list:' + pages.lib.listId
    : pages.lib.sourceTag ? 'tag:' + pages.lib.sourceTag : (pages.lib.src || 'all');
  const opt = (value, label) => `<option value="${escapeAttr(value)}">${escapeAttr(label)}</option>`;
  sel.innerHTML = opt('all', 'All sources') + opt('radarr', 'Downloaded') + opt('vod', 'From IPTV providers')
    + (tags.length ? '<optgroup label="Provider sources">' + tags.map(([tag, n]) => opt('tag:' + tag, `${tag} (${n})`)).join('') + '</optgroup>' : '')
    + (lists.length ? '<optgroup label="Your lists">' + lists.map(l => opt('list:' + l.id, l.name)).join('') + '</optgroup>' : '');
  sel.value = current;
  if (sel.value !== current) sel.value = 'all';
}

function filterByTag(tag) {
  const search = document.getElementById('lib-search');
  if (search) search.value = '';
  if (pages.lib.listId) _exitListMode();
  pages.lib.sourceTag = tag || null;
  const sel = document.getElementById('lib-source');
  if (sel) sel.value = tag ? 'tag:' + tag : 'all';
  loadLibrary();
}

// Which opening of the shared title-detail modal an answer belongs to (#170).
// The modal showed whichever answer arrived LAST: a slow detail for an
// earlier title replaced the one clicked, and a series' episode state from an
// earlier title fed the next one's "Bad copy?" buttons, which then asked to
// replace an episode of the wrong show. Every opener takes a new number and
// every await checks it.
let _detailSeq = 0;
// The Discover detail open now, for live.js to read again when its title's
// state changes (asked, approved, downloading, declined); null for others.
let _discoverDetailArgs = null;
function _detailOpening() {
  _detailEpState = {};
  _discoverDetailArgs = null;
  return ++_detailSeq;
}

async function showMediaDetail(tmdbId, mediaType) {
  const seq = _detailOpening();
  showModal('modal-media-detail');
  document.getElementById('detail-title').textContent = 'Loading...';
  document.getElementById('detail-body').innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';

  try {
    const data = await api(`/api/library/item/${mediaType}/${tmdbId}`);
    if (seq !== _detailSeq) return;
    document.getElementById('detail-title').textContent = data.title;
    const isSeries = mediaType === 'series';
    document.getElementById('detail-body').innerHTML = `
      <div class="detail-layout" style="display:flex;gap:20px">
        ${data.poster_path ? `<img alt="" src="${escapeAttr(_imgUrl(data.poster_path, 'w185'))}" class="detail-poster" style="width:120px;height:180px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
        <div style="flex:1">
          <div style="font-size:13px;color:var(--text2);margin-bottom:12px">${detailMetaLine(data.year, data.runtime, data)}</div>
          ${_watchOk(data.jellyfin) ? `<div class="watch-row">${watchButtons(data.jellyfin)}${_offSaveBtn(data.jellyfin.item, isSeries)}</div>` : ''}
          <p style="font-size:13px;color:var(--text2);line-height:1.6;margin-bottom:16px">${escapeAttr(data.overview || 'No overview available.')}</p>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">
            ${(data.genres||[]).map(g => `<span class="badge badge-gray">${escapeAttr(g)}</span>`).join('')}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${(data.tags||[]).map(t => `<span class="badge badge-accent">${escapeAttr(t)}</span>`).join('')}
          </div>
          <div style="margin-top:16px;font-size:11px;color:var(--text3);font-family:'DM Mono',monospace">
            Source: ${escapeAttr(data.source)} · Added: ${data.date_added ? new Date(data.date_added).toLocaleDateString() : '—'}
            ${data.strm_path ? `<br>Path: ${escapeAttr(data.strm_path)}` : ''}
          </div>
          ${data.better_copy ? `<div style="margin-top:10px;font-size:13px;color:var(--text2)">${data.better_copy.state === 'kept'
            ? `Kept: ${data.better_copy.by ? escapeAttr(data.better_copy.by) + ' asked' : 'someone asked'} for a better copy than the stream`
            : `Looking for a better copy than the stream${data.better_copy.by ? ' (' + escapeAttr(data.better_copy.by) + ' asked)' : ''}; the stream plays until it's in`}</div>` : ''}
          ${data.source === 'radarr' ? `<div style="margin-top:10px">
            <button class="btn btn-secondary btn-sm" title="Wrong language, burned-in subtitles, broken audio or a fake: delete this file, block its release, find another"
              onclick="replaceCopy('movie', ${tmdbId}, null, null, this)">Bad copy? Get another one</button>
          </div>` : ''}
          ${data.is_vod && !isSeries && state.currentUser?.is_admin ? `<div style="margin-top:10px">
            <button class="btn btn-danger btn-sm" title="The provider's stream is a different film than this title" onclick="openFixMatch(${tmdbId}, '${escapeJS(data.title || '')}')">Wrong movie? Fix it</button>
          </div>` : ''}
          <div id="detail-trailer-slot" style="margin-top:10px"></div>
        </div>
      </div>
      ${isSeries ? '<div id="detail-episodes" style="margin-top:20px"><div class="loading-state" style="padding:16px 0"><div class="spinner"></div></div></div>' : ''}`;

    // Save offline for people who may save offline (offline.js)
    if (typeof offShowDownloadButtons === 'function') offShowDownloadButtons(document.getElementById('detail-body'));
    // For series, load episode breakdown
    if (isSeries) _loadSeriesEpisodes(tmdbId, data, seq);

    // Fetch trailer URL from TMDB in background
    api(`/api/library/tmdb/${mediaType}/${tmdbId}`).then(tmdbData => {
      if (seq !== _detailSeq) return;
      const slot = document.getElementById('detail-trailer-slot');
      if (slot && tmdbData.trailer_url) slot.innerHTML = _trailerBtn(tmdbData.trailer_url);
    }).catch(() => {});
  } catch (e) {
    if (seq !== _detailSeq) return;
    document.getElementById('detail-body').innerHTML = '<div class="empty-state"><p>Failed to load details</p></div>';
  }
}

// ── Wrong movie: the provider's stream is a different film than its label ──
async function reportWrongMovie(tmdbId, title, confirmed = false) {
  if (!confirmed && !confirm(
    `Does "${title}" play a different film?\n\n` +
    'Your IPTV provider labelled that stream wrong. This removes this copy from the library ' +
    'and stops that stream from being added again (you can undo the block under Library).\n\n' +
    'If you requested the real movie, Radarr keeps looking for it.'
  )) return false;
  try {
    const r = await api(`/api/library/wrong-match/movie/${tmdbId}`, { method: 'POST' });
    toast(r.message || `Removed the wrong copy of ${title}`);
    closeModal('modal-media-detail');
    closeModal('modal-fix-match');
    loadMatchSuspects();
    if (typeof fetchLibraryPage === 'function') { pages.lib.offset = 0; pages.lib.items = []; fetchLibraryPage(); }
    return true;
  } catch (e) {
    toast(e.message, 'error');
    return false;
  }
}

// Which film is this stream really? Candidates are ranked by the stream's real
// length (Jellyfin's probe) when known; picking one moves the copy there.
let _fm = { tmdbId: null, title: '', cands: [], armed: false, busy: false };

function openFixMatch(tmdbId, title) {
  _fm = { tmdbId, title, cands: [], armed: false, busy: false };
  let m = document.getElementById('modal-fix-match');
  if (!m) {
    m = document.createElement('div');
    m.className = 'modal-overlay'; m.id = 'modal-fix-match'; m.style.display = 'none';
    m.innerHTML = `<div class="modal" style="max-width:620px">
      <div class="modal-header"><div class="modal-title">Which movie is this really?</div>
        <button class="modal-close" onclick="closeModal('modal-fix-match')">✕</button></div>
      <div style="padding:0 20px 20px">
        <p class="fm-intro" id="fm-intro"></p>
        <div class="fm-frames-wrap"><button class="btn btn-secondary btn-sm" id="fm-show-frames" onclick="_fmFrames()">Not sure? Show pictures from the stream</button>
          <div id="fm-frames" class="fm-frames"></div></div>
        <div class="fm-search"><input id="fm-q" class="form-input" placeholder="Search for the right title"
          onkeydown="if(event.key==='Enter'){event.preventDefault();_fmLoad(this.value.trim())}">
          <button class="btn btn-secondary btn-sm" onclick="_fmLoad(document.getElementById('fm-q').value.trim())">Search</button></div>
        <div id="fm-list" class="fm-list"></div>
        <div id="fm-status" class="fm-status"></div>
        <div class="fm-footer"><button class="btn btn-danger btn-sm" id="fm-remove" onclick="_fmRemove()">None of these — remove it</button>
          <button class="btn btn-secondary btn-sm" onclick="closeModal('modal-fix-match')">Not sure — leave it for now</button></div>
      </div></div>`;
    document.body.appendChild(m);
  }
  document.getElementById('fm-q').value = '';
  document.getElementById('fm-status').textContent = '';
  document.getElementById('fm-remove').textContent = 'None of these — remove it';
  document.getElementById('fm-frames').innerHTML = '';
  document.getElementById('fm-show-frames').style.display = '';
  document.getElementById('fm-intro').innerHTML = `Your IPTV provider labelled this stream <strong>${escapeAttr(title)}</strong>, but it plays something else. <span id="fm-actual"></span>`;
  closeModal('modal-media-detail');
  showModal('modal-fix-match');
  _fmLoad('');
}

// "Bad copy? Get another one": blocklist the release, delete the file, search
// for a different one. Two clicks: the first says what will happen.
async function replaceCopy(mediaType, tmdbId, season, episode, btn) {
  if (btn.dataset.armed !== '1') {
    btn.dataset.armed = '1';
    btn.dataset.label = btn.textContent;
    btn.textContent = mediaType === 'movie' ? 'Click again: delete this file and find another' : 'Again: replace';
    btn.classList.add('armed');
    setTimeout(() => { if (btn.dataset.armed === '1') { btn.dataset.armed = ''; btn.textContent = btn.dataset.label; btn.classList.remove('armed'); } }, 5000);
    return;
  }
  btn.dataset.armed = '';
  btn.disabled = true;
  try {
    const body = mediaType === 'series' ? { season_number: season, episode_number: episode } : {};
    const r = await api(`/api/library/replace/${mediaType}/${tmdbId}`, { method: 'POST', body });
    toast(r.message || 'Getting another copy');
    btn.textContent = mediaType === 'movie' ? 'Getting another copy…' : '…';
  } catch (e) {
    toast(e.message || 'Failed', 'error');
    btn.disabled = false; btn.textContent = btn.dataset.label; btn.classList.remove('armed');
  }
}

let _fmSeq = 0;
async function _fmLoad(q) {
  const list = document.getElementById('fm-list');
  // Only the newest request may fill the list: an older answer (the previous
  // title's, or an earlier search) arriving late would otherwise replace it,
  // and picking from it would re-match THIS title to the other one's film.
  const seq = ++_fmSeq, id = _fm.tmdbId;
  const stale = () => seq !== _fmSeq || id !== _fm.tmdbId;
  list.innerHTML = `<div class="fm-note">${q ? 'Searching…' : 'Looking for likely matches…'}</div>`;
  try {
    const d = await api(`/api/library/fix-match/movie/${id}/suggestions${q ? '?q=' + encodeURIComponent(q) : ''}`);
    if (stale()) return;
    const langs = (d.audio_languages || []).map(l => l.name);
    const clues = [];
    if (d.actual_minutes) clues.push(`it plays ${d.actual_minutes} minutes`);
    if (langs.length === 1) clues.push(`its audio is ${langs[0]}`);
    document.getElementById('fm-actual').textContent = clues.length
      ? `Clues: ${clues.join(', ')} — films that fit are listed first.`
      : 'Pick the film it really is, or search for it.';
    _fm.cands = d.candidates || [];
    list.innerHTML = _fm.cands.length ? _fm.cands.map((c, i) => `
      <button class="fm-cand" onclick="_fmPick(${i})">
        ${c.poster_path ? `<img alt="" src="${escapeAttr(_imgUrl(c.poster_path, 'w92'))}" loading="lazy">` : '<div class="fm-noposter"></div>'}
        <span class="fm-cand-text"><span class="fm-cand-title">${escapeAttr(c.title)}</span>
          <span class="fm-cand-meta">${escapeAttr([c.year, c.runtime ? c.runtime + ' min' : '', c.language_name || ''].filter(Boolean).join(' · '))}
            ${c.suggested ? '<span class="badge badge-green">your provider says this one</span>' : ''}
            ${c.runtime_matches ? '<span class="badge badge-green">same length</span>' : ''}
            ${c.language_matches ? '<span class="badge badge-green">same language</span>' : ''}
            ${c.in_library ? '<span class="badge badge-amber">already in library</span>' : ''}</span>
          ${c.overview ? `<span class="fm-cand-ov">${escapeAttr(c.overview)}</span>` : ''}</span>
      </button>`).join('') : '<div class="fm-note">No matches found — try searching for the title you saw.</div>';
  } catch (e) {
    if (stale()) return;
    list.innerHTML = `<div class="fm-note">${escapeAttr(e.message || 'Could not load suggestions')}</div>`;
  }
}

// Stills from the stream — only on request, since it opens a provider connection.
async function _fmFrames() {
  const btn = document.getElementById('fm-show-frames');
  const box = document.getElementById('fm-frames');
  const id = _fm.tmdbId;
  btn.style.display = 'none';
  box.innerHTML = '<div class="fm-note">Grabbing pictures from the stream… (can take a few seconds)</div>';
  try {
    const d = await api(`/api/library/fix-match/movie/${id}/frames`);
    if (_fm.tmdbId !== id) return;
    box.innerHTML = (d.frames || []).map(f =>
      `<figure class="fm-frame"><img src="${f.image}" alt=""><figcaption>${f.at_minutes} min</figcaption></figure>`).join('');
  } catch (e) {
    if (_fm.tmdbId !== id) return;
    box.innerHTML = `<div class="fm-note">${escapeAttr(e.message || 'Could not grab pictures from the stream')}</div>`;
    btn.style.display = '';
  }
}

async function _fmPick(i) {
  const c = _fm.cands[i];
  if (!c || _fm.busy) return;
  _fm.busy = true;
  const st = document.getElementById('fm-status');
  st.style.color = 'var(--text2)'; st.textContent = 'Fixing…';
  try {
    const r = await api(`/api/library/fix-match/movie/${_fm.tmdbId}`, { method: 'POST', body: { tmdb_id: c.tmdb_id } });
    toast(r.message || `Fixed: ${c.title}`);
    closeModal('modal-fix-match');
    loadMatchSuspects();
    pages.lib.offset = 0; pages.lib.items = []; fetchLibraryPage();
  } catch (e) {
    st.style.color = 'var(--red)'; st.textContent = e.message || 'Failed';
  } finally { _fm.busy = false; }
}

function _fmRemove() {
  const b = document.getElementById('fm-remove');
  if (!_fm.armed) {
    _fm.armed = true;
    b.textContent = 'Click again: remove this copy and block the stream';
    setTimeout(() => { _fm.armed = false; if (b) b.textContent = 'None of these — remove it'; }, 5000);
    return;
  }
  _fm.armed = false;
  reportWrongMovie(_fm.tmdbId, _fm.title, true);
}

async function loadMatchSuspects() {
  const card = document.getElementById('wrong-match-card');
  if (!card || !state.currentUser?.is_admin) return;
  try {
    const [s, b] = await Promise.all([api('/api/library/match-suspects'), api('/api/library/blocked-streams')]);
    const suspects = s.suspects || [], blocked = b.blocked || [];
    if (typeof setHealthAlert === 'function') setHealthAlert('wrong', suspects.length, false);
    if (!suspects.length && !blocked.length) { card.style.display = 'none'; return; }
    card.style.display = '';
    document.getElementById('wrong-match-list').innerHTML = suspects.length ? suspects.map(x => `
      <div class="wm-row">
        ${x.poster_path ? `<img alt="" src="${escapeAttr(_imgUrl(x.poster_path, 'w92'))}" class="wm-poster" loading="lazy" onerror="this.style.visibility='hidden'">` : '<div class="wm-poster"></div>'}
        <div class="wm-info">
          <div class="wm-title">${escapeAttr(x.title || '')}</div>
          <div class="wm-meta">${x.reason === 'relist_followed' ? 'Your provider re-listed its stream under a new id; your fix followed it'
            : x.reason === 'relist_blocked' ? 'A re-listed stream, labelled like one you blocked as the wrong movie'
            : x.reason === 'evidence' ? escapeAttr(x.detail || 'Your provider describes this stream as another film')
            : `Plays <strong>${x.actual_minutes} min</strong> — this film is ${x.expected_minutes} min`}</div>
        </div>
        <div class="wm-actions">
          ${x.reason === 'relist_followed' ? `<button class="btn btn-primary btn-sm" onclick="undoFollowedFix(${x.tmdb_id})">Undo</button>`
            : `<button class="btn btn-primary btn-sm" onclick="openFixMatch(${x.tmdb_id}, '${escapeJS(x.title || '')}')">Fix it</button>`}
          <button class="btn btn-secondary btn-sm" onclick="dismissMatchSuspect(${x.tmdb_id})">It's fine</button>
        </div>
      </div>`).join('') : '<div class="wm-meta" style="padding:4px 0">Nothing flagged right now.</div>';
    const bl = document.getElementById('wrong-match-blocked');
    bl.innerHTML = blocked.length ? `<details><summary>${blocked.length} blocked stream${blocked.length === 1 ? '' : 's'}</summary>` +
      blocked.map(x => `<div class="wm-blocked-row"><span>${escapeAttr(x.title || '')} <span class="wm-meta">· ${escapeAttr(x.provider)} stream ${escapeAttr(x.stream)}</span></span>
        <button class="btn btn-secondary btn-sm" onclick="unblockStream(${x.id})">Unblock</button></div>`).join('') + '</details>' : '';
  } catch (e) { card.style.display = 'none'; }
}

async function dismissMatchSuspect(tmdbId) {
  try { await api(`/api/library/match-suspects/${tmdbId}/dismiss`, { method: 'POST' }); loadMatchSuspects(); }
  catch (e) { toast(e.message, 'error'); }
}

async function undoFollowedFix(tmdbId) {
  if (!confirm('The re-listed stream is not this film? Your fix goes back to the old stream, and the re-listed one is added by its own name on the next sync. If the old stream stays gone, this copy is removed after two syncs, like any film your provider dropped.')) return;
  try { const r = await api(`/api/library/match-suspects/${tmdbId}/undo-follow`, { method: 'POST' }); toast(r.message || 'Undone'); loadMatchSuspects(); }
  catch (e) { toast(e.message, 'error'); }
}

async function unblockStream(id) {
  if (!confirm('Unblock this stream? It will be imported again on the next sync.')) return;
  try { await api(`/api/library/blocked-streams/${id}`, { method: 'DELETE' }); toast('Unblocked'); loadMatchSuspects(); }
  catch (e) { toast(e.message, 'error'); }
}

async function toggleStrmManaged(mediaType, tmdbId, enabled) {
  // Off = keep the title in the catalog but stop writing/repairing its .strm
  // files. Offer to remove the ones already on disk, since the usual reason to
  // switch this off is that the provider's stream is broken and the title has
  // been replaced by downloaded copies.
  let deleteFiles = false;
  if (!enabled) {
    deleteFiles = confirm(
      'Stop managing .strm files for this title.\n\n' +
      'OK: also delete the .strm/.nfo files Tentacle wrote (downloaded episodes are left alone).\n' +
      'Cancel: leave the existing files in place.'
    );
  }
  try {
    const r = await api(`/api/library/strm-managed/${mediaType}/${tmdbId}`, {
      method: 'POST',
      body: { enabled, delete_files: deleteFiles },
    });
    toast(enabled
      ? 'Tentacle will keep .strm files for this title up to date'
      : `.strm management off${r.files_deleted ? ` — ${r.files_deleted} file(s) removed` : ''}`);
  } catch (e) {
    toast(e.message, 'error');
  }
}

let _detailEpState = {}; // { vodEps, dlEps, tmdbId, loaded: {sn: true} }

async function _loadSeriesEpisodes(tmdbId, seriesData, seq = _detailSeq) {
  const container = document.getElementById('detail-episodes');
  if (!container) return;

  try {
    const [seasonsData, vodData, sonarrData] = await Promise.all([
      api(`/api/discover/seasons/${tmdbId}`),
      api(`/api/discover/vod-episodes/${tmdbId}`),
      api(`/api/discover/sonarr-episodes/${tmdbId}`).catch(() => ({ in_sonarr: false })),
    ]);
    // Another title's detail since: its episode state must not become this one's.
    if (seq !== _detailSeq) return;

    const seasons = (seasonsData.seasons || []).filter(s => s.season_number > 0);
    const vodEps = vodData.episodes || {};
    const dlEps = {};
    const sonarrEpMap = {};
    if (sonarrData.in_sonarr && sonarrData.episodes) {
      for (const ep of sonarrData.episodes) {
        if (ep.seasonNumber > 0) {
          sonarrEpMap[`${ep.seasonNumber}-${ep.episodeNumber}`] = ep;
          if (ep.hasFile) {
            // Skip if this episode is also VOD — Sonarr sees .strm as hasFile
            const vodList = vodEps[String(ep.seasonNumber)] || vodEps[ep.seasonNumber] || [];
            if (vodList.includes(ep.episodeNumber)) continue;
            if (!dlEps[ep.seasonNumber]) dlEps[ep.seasonNumber] = [];
            dlEps[ep.seasonNumber].push(ep.episodeNumber);
          }
        }
      }
    }

    // Build per-season unaired counts from Sonarr air dates
    const unairedPerSeason = {};
    if (sonarrData.in_sonarr && sonarrData.episodes) {
      const now = new Date();
      for (const ep of sonarrData.episodes) {
        if (ep.seasonNumber > 0 && ep.airDateUtc) {
          const airDate = new Date(ep.airDateUtc);
          if (airDate > now) {
            unairedPerSeason[ep.seasonNumber] = (unairedPerSeason[ep.seasonNumber] || 0) + 1;
          }
        }
      }
    }

    _detailEpState = { vodEps, dlEps, sonarrEpMap, tmdbId, loaded: {}, unairedPerSeason };

    // Compute totals (exclude unaired episodes from the available count)
    let totalOwned = 0, totalAvailable = 0;
    for (const s of seasons) {
      const sn = s.season_number;
      const total = s.episode_count || 0;
      const unaired = unairedPerSeason[sn] || 0;
      const aired = Math.max(0, total - unaired);
      const vod = vodEps[String(sn)] || vodEps[sn] || [];
      const dl = dlEps[String(sn)] || dlEps[sn] || [];
      const have = new Set([...vod, ...dl]).size;
      totalOwned += have;
      totalAvailable += aired;
    }

    const isComplete = totalOwned >= totalAvailable && totalAvailable > 0;
    const countClass = isComplete ? 'ep-count-full' : (totalOwned > 0 ? 'ep-count-partial' : '');
    const downloadMoreBtn = !isComplete ? `<button class="btn btn-primary btn-sm" onclick="closeModal('modal-media-detail');showDownloadMoreModal(${tmdbId},'${escapeJS(seriesData.title||'')}','${escapeJS(seriesData.year||'')}','${escapeJS(seriesData.poster_path||'')}')">Download More</button>` : '';

    // Following toggle — only for ongoing series in Sonarr (not ended/canceled)
    const inSonarr = sonarrData.in_sonarr;
    const isFollowing = seriesData.following || false;
    const seriesEnded = ['Ended', 'Canceled'].includes(seriesData.status);
    const followToggle = inSonarr && !seriesEnded ? `<label class="detail-follow-toggle" title="Auto-download new episodes">
      <input type="checkbox" ${isFollowing ? 'checked' : ''} onchange="toggleFollow(${tmdbId}, this.checked)">
      <span class="detail-follow-label">Following</span>
    </label>` : '';

    let html = `<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px">
      <div style="font-size:14px;font-weight:600;color:var(--text)">Episodes <span class="${countClass}" style="font-weight:400;font-size:13px">${totalOwned}/${totalAvailable}</span></div>
      <div style="display:flex;align-items:center;gap:8px">${followToggle}${downloadMoreBtn}</div>
    </div>`;

    // Save a whole season offline (the show's Jellyfin item and its number)
    const showItem = _watchOk(seriesData.jellyfin) ? seriesData.jellyfin.item : '';
    html += '<div class="detail-ep-seasons">';
    for (const s of seasons) {
      const sn = s.season_number;
      const total = s.episode_count || 0;
      const unaired = unairedPerSeason[sn] || 0;
      const aired = Math.max(0, total - unaired);
      const vod = vodEps[String(sn)] || vodEps[sn] || [];
      const dl = dlEps[String(sn)] || dlEps[sn] || [];
      const haveSet = new Set([...vod, ...dl]);
      const haveCount = haveSet.size;
      if (haveCount === 0) continue; // Only show seasons we have episodes for

      const seasonFull = haveCount >= aired && aired > 0;
      const cClass = seasonFull ? 'ep-count-full' : 'ep-count-partial';
      const airYear = s.air_date ? ` (${s.air_date.substring(0, 4)})` : '';
      const unairedLabel = unaired > 0 ? ` <span style="color:var(--text3);font-size:11px">+${unaired} upcoming</span>` : '';

      html += `<div class="detail-ep-season" data-season="${sn}">
        <div class="detail-ep-season-hdr" onclick="detailToggleSeason(${sn})">
          <span class="ep-arrow">▶</span>
          <span>Season ${sn}${airYear}</span>
          <span class="ep-count ${cClass}">${haveCount}/${aired}</span>${unairedLabel}
          ${showItem ? `<button class="ep-replace-btn off-dl off-season" style="display:none" title="Save season ${sn} offline"
            aria-label="Save season ${sn} offline" onclick="event.stopPropagation();offlineSave('${escapeJS(showItem)}', this, ${sn})">⤓</button>` : ''}
        </div>
        <div class="detail-ep-list" id="detail-ep-list-${sn}"></div>
      </div>`;
    }
    html += '</div>';

    if (totalOwned === 0) {
      html = `<div style="font-size:13px;color:var(--text3);padding:12px 0">No episodes in library yet. ${downloadMoreBtn}</div>`;
    }

    container.innerHTML = html;
    if (typeof offShowDownloadButtons === 'function') offShowDownloadButtons(container);
  } catch (e) {
    if (seq !== _detailSeq) return;
    container.innerHTML = '<div style="font-size:13px;color:var(--text3);padding:8px 0">Could not load episode data</div>';
  }
}

async function detailToggleSeason(sn) {
  const seasonEl = document.querySelector(`.detail-ep-season[data-season="${sn}"]`);
  if (!seasonEl) return;
  const isOpen = seasonEl.classList.contains('open');
  if (isOpen) { seasonEl.classList.remove('open'); return; }
  seasonEl.classList.add('open');

  const list = document.getElementById(`detail-ep-list-${sn}`);
  // The state of the title this season belongs to, taken now: everything
  // below (the replace buttons included) is built from it, never from a
  // later title's.
  const epState = _detailEpState;
  const seq = _detailSeq;
  if (!epState.loaded || epState.loaded[sn]) return; // not ready, or already loaded

  list.innerHTML = '<div style="padding:8px 12px;color:var(--text3);font-size:12px">Loading...</div>';
  try {
    const [data, watch] = await Promise.all([
      api(`/api/discover/season/${epState.tmdbId}/${sn}`),
      api(`/api/library/watch/series/${epState.tmdbId}/season/${sn}`).catch(() => ({})),
    ]);
    if (seq !== _detailSeq || epState !== _detailEpState || !list.isConnected) return;
    const epLinks = (watch && watch.episodes) || {};
    epState.loaded[sn] = true;
    const tmdbEps = data.episodes || [];
    const vodEps = epState.vodEps;
    const dlEps = epState.dlEps;
    const vod = vodEps[String(sn)] || vodEps[sn] || [];
    const dl = dlEps[String(sn)] || dlEps[sn] || [];
    const haveSet = new Set([...vod, ...dl]);
    const ownedNums = [...haveSet].sort((a, b) => a - b);

    // Build name lookup from TMDB
    const nameMap = {};
    for (const ep of tmdbEps) nameMap[ep.episode_number] = ep.name || '';
    // Fallback to Sonarr names
    for (const epNum of ownedNums) {
      if (!nameMap[epNum]) {
        const key = `${sn}-${epNum}`;
        if (epState.sonarrEpMap[key]) nameMap[epNum] = epState.sonarrEpMap[key].title || '';
      }
    }

    // Build air date lookup for unaired detection
    const now = new Date();
    const airDateMap = {};
    for (const ep of tmdbEps) {
      if (ep.air_date) airDateMap[ep.episode_number] = ep.air_date;
    }

    let rows = '';
    for (const epNum of ownedNums) {
      const isVod = vod.includes(epNum);
      const isDl = dl.includes(epNum);
      const badges = [];
      if (isVod) badges.push('<span class="ep-dl-badge ep-badge-vod">VOD</span>');
      if (isDl) badges.push('<span class="ep-dl-badge ep-badge-dl">DL</span>');

      const links = epLinks[String(epNum)];
      const play = _watchOk(links)
        ? `<a class="ep-play-btn" href="${escapeAttr(links.play)}"${_watchTarget()} title="Play episode ${epNum} in Jellyfin" aria-label="Play episode ${epNum}">${_WATCH_ICON_PLAY}</a>`
        : (Object.keys(epLinks).length ? '<span class="ep-play-btn ep-play-none" aria-hidden="true"></span>' : '');
      rows += `<div class="detail-ep-row">
        ${play}
        <span class="ep-num">${epNum}</span>
        <span class="detail-ep-name">${escapeAttr(nameMap[epNum] || '')}</span>
        ${badges.join('')}
        ${isDl && !isVod ? `<button class="ep-replace-btn" title="Bad copy? Get another one" aria-label="Bad copy? Get another one"
          onclick="replaceCopy('series', ${epState.tmdbId}, ${sn}, ${epNum}, this)">↻</button>` : ''}
        ${links && links.item ? `<button class="ep-replace-btn off-dl" style="display:none" title="Save episode ${epNum} offline"
          aria-label="Save episode ${epNum} offline" onclick="offlineSave('${escapeJS(links.item)}', this)">⤓</button>` : ''}
      </div>`;
    }

    // Show unaired episodes at the end
    for (const ep of tmdbEps) {
      if (haveSet.has(ep.episode_number)) continue;
      const airDate = ep.air_date ? new Date(ep.air_date + 'T00:00:00') : null;
      if (!airDate || airDate > now) {
        const dateLabel = ep.air_date ? new Date(ep.air_date + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) : 'TBA';
        rows += `<div class="detail-ep-row" style="opacity:0.5">
          <span class="ep-num">${ep.episode_number}</span>
          <span class="detail-ep-name">${escapeAttr(ep.name || '')}</span>
          <span class="ep-dl-badge" style="background:var(--bg3);color:var(--text3)">${dateLabel}</span>
        </div>`;
      }
    }
    list.innerHTML = rows;
    if (typeof offShowDownloadButtons === 'function') offShowDownloadButtons(list);
  } catch {
    if (seq !== _detailSeq) return;
    list.innerHTML = '<div style="padding:8px 12px;color:var(--text3);font-size:12px">Failed to load</div>';
  }
}

async function showCoverageDetail(tmdbId, mediaType, title, year, posterPath) {
  const seq = _detailOpening();
  const isSeries = mediaType === 'series';
  showModal('modal-media-detail');
  document.getElementById('detail-title').textContent = 'Loading...';
  document.getElementById('detail-body').innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';

  try {
    const data = await api(`/api/library/item/${mediaType}/${tmdbId}`);
    if (seq !== _detailSeq) return;
    document.getElementById('detail-title').textContent = data.title;
    document.getElementById('detail-body').innerHTML = `
      <div class="detail-layout" style="display:flex;gap:20px">
        ${data.poster_path ? `<img alt="" src="${escapeAttr(_imgUrl(data.poster_path, 'w185'))}" class="detail-poster" style="width:120px;height:180px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
        <div style="flex:1">
          <div style="font-size:13px;color:var(--text2);margin-bottom:12px">${detailMetaLine(data.year, data.runtime, data)}</div>
          ${_watchOk(data.jellyfin) ? `<div class="watch-row">${watchButtons(data.jellyfin)}${_offSaveBtn(data.jellyfin.item, isSeries)}</div>` : ''}
          <p style="font-size:13px;color:var(--text2);line-height:1.6;margin-bottom:16px">${escapeAttr(data.overview || 'No overview available.')}</p>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">
            ${(data.genres||[]).map(g => `<span class="badge badge-gray">${escapeAttr(g)}</span>`).join('')}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${(data.tags||[]).map(t => `<span class="badge badge-accent">${escapeAttr(t)}</span>`).join('')}
          </div>
          <div style="margin-top:16px;font-size:11px;color:var(--text3);font-family:'DM Mono',monospace">
            Source: ${escapeAttr(data.source)} · Added: ${data.date_added ? new Date(data.date_added).toLocaleDateString() : '—'}
            ${data.strm_path ? `<br>Path: ${escapeAttr(data.strm_path)}` : ''}
          </div>
        </div>
      </div>`;
  } catch {
    if (seq !== _detailSeq) return;
    // Item not in library — fetch from TMDB for overview
    try {
      const data = await api(`/api/library/tmdb/${mediaType}/${tmdbId}`);
      if (seq !== _detailSeq) return;
      const isSeries = mediaType === 'series';
      const arrLabel = isSeries ? 'Sonarr' : 'Radarr';
      document.getElementById('detail-title').textContent = data.title || title || 'Unknown';
      document.getElementById('detail-body').innerHTML = `
        <div class="detail-layout" style="display:flex;gap:20px">
          ${data.poster_path ? `<img alt="" src="${escapeAttr(_imgUrl(data.poster_path, 'w185'))}" class="detail-poster" style="width:120px;height:180px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
          <div style="flex:1">
            <div style="font-size:13px;color:var(--text2);margin-bottom:12px">${detailMetaLine(data.year, data.runtime, data)}</div>
            <p style="font-size:13px;color:var(--text2);line-height:1.6;margin-bottom:16px">${escapeAttr(data.overview || 'No overview available.')}</p>
            <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">
              ${(data.genres||[]).map(g => `<span class="badge badge-gray">${escapeAttr(g)}</span>`).join('')}
            </div>
            <div style="margin-top:8px;padding-top:12px;border-top:1px solid var(--border)">
              <span class="badge" style="background:var(--red-dim);color:var(--red);margin-bottom:8px">Not in library</span>
              <div style="margin-top:8px">
                <button class="btn btn-primary btn-sm" onclick="closeModal('modal-media-detail');showAddToArrModal(${tmdbId},'${escapeJS(data.title||'')}','${escapeJS(data.year||'')}','${escapeJS(data.poster_path||'')}','${escapeJS(mediaType)}')">Add to ${arrLabel}</button>${_trailerBtn(data.trailer_url)}
              </div>
            </div>
          </div>
        </div>`;
    } catch {
      if (seq !== _detailSeq) return;
      document.getElementById('detail-title').textContent = title || 'Unknown';
      document.getElementById('detail-body').innerHTML = `
        <div class="detail-layout" style="display:flex;gap:20px">
          ${posterPath ? `<img alt="" src="${escapeAttr(_imgUrl(posterPath, 'w185'))}" class="detail-poster" style="width:120px;height:180px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
          <div style="flex:1">
            <div style="font-size:13px;color:var(--text2);margin-bottom:12px">${escapeAttr(year || '—')}</div>
            <p style="font-size:13px;color:var(--text2);line-height:1.6;margin-bottom:16px">Not in library yet.</p>
          </div>
        </div>`;
    }
  }
}

// ── LISTS PAGE ───────────────────────────────────────────────────────────
async function loadLists() {
  try {
    await loadListCards();
  } catch (e) {
    const el = document.getElementById('lists-active');
    if (el) el.innerHTML = _loadFailed('Your lists could not be loaded.', 'loadLists()');
  }
}

async function loadListCards() {
  const el = document.getElementById('lists-active');
  if (!el) return;

  try {
    const lists = await api('/api/lists');
    if (!lists.length) {
      el.innerHTML = '<div style="padding:40px;text-align:center;color:var(--text3)">No lists added yet. Add your first list below.</div>';
      return;
    }

    const typeLabels = { trakt: 'Trakt List', letterboxd: 'Letterboxd List', imdb_rss: 'IMDb List' };
    el.innerHTML = lists.map(list => {
      const icon = list.type === 'trakt' ? '🎬' : list.type === 'letterboxd' ? '📋' : '⭐';
      const typeLabel = typeLabels[list.type] || list.type;
      const lastFetched = list.last_fetched ? timeAgo(new Date(list.last_fetched)) : 'never';
      return `
      <div class="card list-card" style="margin-bottom:12px" id="list-card-${list.id}">
        <div style="padding:16px">
          <div style="display:flex;align-items:flex-start;gap:12px">
            <div style="width:36px;height:36px;background:var(--bg3);border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:16px;flex-shrink:0">${icon}</div>
            <div style="flex:1;min-width:0">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <span style="font-size:15px;font-weight:600;color:var(--text)">${escapeAttr(list.name)}</span>
                ${list.auto_add_radarr ? '<span class="badge badge-green">Auto-grab</span>' : ''}
                <div style="margin-left:auto;display:flex;gap:6px">
                  <button class="btn btn-secondary btn-sm" onclick="fetchList(${list.id})">Fetch</button>
                  <button class="btn btn-danger btn-sm" onclick="deleteList(${list.id})">Delete</button>
                </div>
              </div>
              <div style="font-size:12px;color:var(--text3);margin-top:4px">
                ${typeLabel} · Last fetched: ${lastFetched}${list.last_item_count ? ` · ${list.last_item_count} items` : ''}
              </div>
              ${list.last_fetch_note ? `<div class="list-fetch-note" style="font-size:12px;color:var(--amber);margin-top:4px">⚠️ ${escapeHtml(list.last_fetch_note)}</div>` : ''}
            </div>
          </div>
          ${list.last_item_count ? `
          <div id="list-coverage-bar-${list.id}" style="margin-top:12px">
            <button class="btn btn-secondary btn-sm" onclick="loadListCoverageInline(${list.id})">View Coverage</button>
          </div>` : ''}
        </div>
      </div>`;
    }).join('');
  } catch (e) {
    el.innerHTML = _loadFailed('Your lists could not be loaded.', 'loadListCards()');
  }
}

function timeAgo(date) {
  const s = Math.floor((Date.now() - date.getTime()) / 1000);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

async function loadListCoverageInline(listId) {
  const el = document.getElementById(`list-coverage-bar-${listId}`);
  if (!el) return;
  el.innerHTML = '<div style="display:flex;align-items:center;gap:8px"><div class="spinner" style="width:16px;height:16px"></div><span style="font-size:12px;color:var(--text3)">Loading coverage...</span></div>';

  try {
    const data = await api(`/api/lists/${listId}/coverage`);
    const total = data.total || 0;
    const vodPct = total ? Math.round(data.vod_count / total * 100) : 0;
    const radarrPct = total ? Math.round(data.radarr_count / total * 100) : 0;
    const sonarrPct = total ? Math.round((data.sonarr_count || 0) / total * 100) : 0;

    // Build downloaded stats line
    let dlStats = '';
    if (data.radarr_count) dlStats += `<span style="color:var(--blue)">⬇️ ${data.radarr_count} in Radarr</span>`;
    if (data.sonarr_count) dlStats += `<span style="color:var(--blue)">⬇️ ${data.sonarr_count} in Sonarr</span>`;
    if (!dlStats) dlStats = `<span style="color:var(--blue)">⬇️ 0 downloaded</span>`;

    // Build add-all buttons based on missing media types
    let addBtns = '';
    if (data.missing_movies > 0) {
      addBtns += `<button class="btn btn-primary btn-sm" onclick="addAllMissingFromCard(${listId}, 'radarr')">Add ${data.missing_movies} Missing to Radarr</button>`;
    }
    if (data.missing_series > 0) {
      addBtns += `<button class="btn btn-primary btn-sm" onclick="addAllMissingFromCard(${listId}, 'sonarr')">Add ${data.missing_series} Missing to Sonarr</button>`;
    }

    el.innerHTML = `
      <div style="margin-bottom:8px">
        <div style="display:flex;height:6px;border-radius:3px;overflow:hidden;background:var(--bg3)">
          <div style="width:${vodPct}%;background:var(--green);transition:width 0.3s"></div>
          <div style="width:${radarrPct}%;background:var(--blue);transition:width 0.3s"></div>
          <div style="width:${sonarrPct}%;background:var(--blue);transition:width 0.3s"></div>
        </div>
        <div style="display:flex;gap:14px;margin-top:6px;font-size:12px">
          <span style="color:var(--green)">✅ ${data.vod_count} in VOD</span>
          ${dlStats}
          <span style="color:var(--red)">❌ ${data.missing_count} missing</span>
        </div>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="btn btn-secondary btn-sm" onclick="showListCoverage(${listId}, '${escapeJS(data.name)}')">View Coverage</button>
        ${addBtns}
      </div>`;
  } catch (e) {
    el.innerHTML = `<div style="font-size:12px;color:var(--red)">${escapeAttr(e.message)}</div>`;
  }
}

async function addAllMissingFromCard(listId, target = 'radarr') {
  const label = target === 'sonarr' ? 'Sonarr' : 'Radarr';
  try {
    const r = await api(`/api/lists/${listId}/add-missing-to-${target}`, { method: 'POST', body: {} });
    const summary = `Added ${r.added} to ${label}${r.already_exists ? `, ${r.already_exists} already existed` : ''}${r.failed ? `, ${r.failed} failed` : ''}`;
    toast(r.detail ? `${summary}. ${r.detail}` : summary, r.failed ? 'error' : 'success', r.detail ? 8000 : undefined);
    loadListCoverageInline(listId);
  } catch (e) {
    toast(e.message, 'error');
  }
}

function onQuickListNameInput() {
  const name = document.getElementById('quick-list-name').value;
  const tagEl = document.getElementById('quick-list-tag');
  if (!tagEl.dataset.manualEdit) tagEl.value = name;
}

function onQuickListUrlInput() {
  const url = document.getElementById('quick-list-url').value;
  const urlLower = url.toLowerCase();
  const typeEl = document.getElementById('quick-list-type');
  const nameEl = document.getElementById('quick-list-name');
  const tagEl = document.getElementById('quick-list-tag');
  const hintEl = document.getElementById('quick-list-hint');

  // Auto-detect type
  let detectedName = '';
  if (urlLower.includes('imdb.com/list/') || urlLower.includes('imdb.com/chart/') || urlLower.includes('imdb.com/user/')) {
    typeEl.value = 'imdb_rss';
  } else if (urlLower.includes('trakt.tv')) {
    typeEl.value = 'trakt';
  } else if (urlLower.includes('letterboxd.com')) {
    typeEl.value = 'letterboxd';
  }

  // Auto-fill name from URL pattern
  if (urlLower.includes('imdb.com/chart/top')) {
    detectedName = 'IMDB TOP 250';
    hintEl.textContent = 'IMDb Top 250 chart';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('imdb.com/chart/moviemeter')) {
    detectedName = 'IMDb Most Popular';
    hintEl.textContent = 'IMDb Most Popular Movies';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('imdb.com/chart/bottom')) {
    detectedName = 'IMDb Bottom 100';
    hintEl.textContent = 'IMDb Bottom 100 chart';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.match(/imdb\.com\/user\/ur\d+/)) {
    detectedName = 'My IMDB Watchlist';
    hintEl.textContent = 'IMDb user watchlist detected';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.match(/imdb\.com\/list\/ls\d+/)) {
    detectedName = 'IMDB List';
    hintEl.textContent = 'IMDb custom list detected';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('trakt.tv')) {
    const m = url.match(/\/lists\/([^/?]+)/);
    detectedName = m ? m[1].replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase()) : 'Trakt List';
    hintEl.textContent = 'Trakt list detected';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('letterboxd.com')) {
    const m = url.match(/\/list\/([^/?]+)/);
    detectedName = m ? m[1].replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase()) : 'Letterboxd List';
    hintEl.textContent = 'Letterboxd list detected';
    hintEl.style.color = 'var(--accent-text)';
  } else if (url.trim()) {
    hintEl.textContent = 'Paste an IMDb, Trakt, or Letterboxd URL';
    hintEl.style.color = 'var(--text3)';
  } else {
    hintEl.textContent = 'Supports IMDb lists, charts, watchlists, Trakt lists, and Letterboxd lists';
    hintEl.style.color = 'var(--text3)';
  }

  // Auto-fill name and tag if user hasn't manually edited them
  if (detectedName && !nameEl.dataset.manualEdit) {
    nameEl.value = detectedName;
    if (!tagEl.dataset.manualEdit) tagEl.value = detectedName;
  }
}

async function saveQuickList() {
  const body = {
    name: document.getElementById('quick-list-name').value.trim(),
    type: document.getElementById('quick-list-type').value,
    url: document.getElementById('quick-list-url').value.trim(),
    tag: document.getElementById('quick-list-tag').value.trim(),
    auto_add_radarr: document.getElementById('quick-list-radarr').checked,
  };

  if (!body.name || !body.url || !body.tag) {
    toast('Name, URL and tag are required', 'error');
    return;
  }

  try {
    if (!await saveOnce('list', () => api('/api/lists', { method: 'POST', body }))) return;
    toast('List added');
    document.getElementById('quick-list-name').value = '';
    document.getElementById('quick-list-url').value = '';
    document.getElementById('quick-list-tag').value = '';
    document.getElementById('quick-list-radarr').checked = false;
    loadListCards();
  } catch (e) {
    toast(e.message, 'error');
  }
}

// ── PLAYLISTS PAGE ────────────────────────────────────────────────────────
let _smartlistSortCache = {};

async function loadJellyfinPage() {
  // Fetch sort info for all playlists
  try {
    const data = await api('/api/smartlists');
    _smartlistSortCache = {};
    for (const sl of (data.smartlists || [])) {
      _smartlistSortCache[sl.name] = { sort_by: sl.sort_by, sort_order: sl.sort_order };
    }
  } catch {}

  // Load the currently active tab's content
  const activeTab = document.querySelector('[data-jftab].active');
  const tab = activeTab ? activeTab.getAttribute('data-jftab') : 'home';
  if (tab === 'home') loadHomeScreen();
  if (tab === 'playlists') {
    const banner = document.getElementById('auto-playlist-banner');
    if (banner && !localStorage.getItem('tentacle_dismiss_auto_banner')) banner.style.display = '';
    loadAutoPlaylists();
    loadTagRules();
  }
}

async function loadDiscoverPage() {
  // Load the active discover tab's content
  const activeTab = document.querySelector('[data-discovertab].active');
  const tab = activeTab ? activeTab.getAttribute('data-discovertab') : 'browse';
  if (tab === 'browse') loadDiscover();
  if (tab === 'lists') loadLists();
  if (tab === 'activity') { startActivityPolling(); renderActivity(); }
  else { stopActivityPolling(); loadActivity(); } // Fetch badge count even when not on activity tab
}

function dismissAutoPlaylistBanner() {
  localStorage.setItem('tentacle_dismiss_auto_banner', '1');
  const el = document.getElementById('auto-playlist-banner');
  if (el) el.style.display = 'none';
}

// toggleHomeScreenSection removed — Home Screen is now a full tab

// ── Auto Playlists ──────────────────────────────────────────────────────

const _autoCategoryLabels = { source: 'Sources', youtube: 'YouTube Channels', list: 'Lists', builtin: 'Built-in' };
const _autoCategoryOrder = ['source', 'youtube', 'list', 'builtin'];

async function loadAutoPlaylists() {
  const el = document.getElementById('auto-playlists-list');
  try {
    const data = await api('/api/smartlists/auto-playlists');
    const playlists = data.auto_playlists || [];

    if (!playlists.length) {
      el.innerHTML = `<div style="padding:24px;text-align:center;color:var(--text3);font-size:13px">
        No auto playlists yet. Sync a provider, import a list, or scan Radarr to see playlists here.
      </div>`;
      return;
    }

    // Group by category
    const groups = {};
    for (const p of playlists) {
      const cat = p.category || 'other';
      if (!groups[cat]) groups[cat] = [];
      groups[cat].push(p);
    }

    let html = '';
    for (const cat of _autoCategoryOrder) {
      const items = groups[cat];
      if (!items || !items.length) continue;
      html += `<div style="padding:8px 16px 4px;font-size:11px;font-weight:600;color:var(--text3);text-transform:uppercase;letter-spacing:0.5px">${_autoCategoryLabels[cat] || cat}</div>`;
      for (const p of items) {
        const checked = p.enabled ? 'checked' : '';
        const toggleBg = p.enabled ? 'var(--accent)' : 'var(--bg3)';
        const togglePos = p.enabled ? '18px' : '2px';
        const countBadge = p.item_count ? `<span style="font-size:11px;color:var(--text3);font-family:'DM Mono',monospace">${p.item_count}</span>` : '';
        const sortDrop = p.enabled ? _sortDropdown(p.name) : '';
        // A locked playlist is always on: the thing that created it (a YouTube
        // channel) is the decision, and taking it away means removing that.
        const control = p.locked
          ? `<span title="Always on — remove the channel from the YouTube page to remove this" style="display:inline-block;width:36px;text-align:center;color:var(--green);font-size:14px;flex-shrink:0">&#10003;</span>`
          : `<label style="position:relative;display:inline-block;width:36px;height:20px;flex-shrink:0;cursor:pointer">
              <input type="checkbox" ${checked} aria-label="${escapeAttr(p.name || p.key)}" onchange="toggleAutoPlaylist('${escapeJS(p.key)}')"
                style="opacity:0;width:0;height:0;position:absolute">
              <span style="position:absolute;top:0;left:0;right:0;bottom:0;background:${toggleBg};border-radius:10px;transition:0.2s"></span>
              <span style="position:absolute;top:2px;left:${togglePos};width:16px;height:16px;background:white;border-radius:50%;transition:0.2s"></span>
            </label>`;
        html += `
          <div class="auto-pl-row">
            ${control}
            <div class="auto-pl-info">
              <div style="font-size:13px;font-weight:500">${escapeAttr(p.name)}</div>
              <div style="font-size:11px;color:var(--text3)">${escapeAttr(p.origin)}</div>
            </div>
            <div class="auto-pl-actions">
              ${sortDrop}
              ${countBadge}
            </div>
          </div>`;
      }
    }
    el.innerHTML = html;

    // Hide banner if user already has enabled playlists
    if (playlists.some(p => p.enabled)) {
      dismissAutoPlaylistBanner();
    }
  } catch (e) {
    el.innerHTML = _loadFailed('These playlists could not be loaded.', 'loadAutoPlaylists()');
  }
}

async function toggleAutoPlaylist(key) {
  // Find current state from the checkbox (it already toggled)
  const el = document.getElementById('auto-playlists-list');
  const checkbox = el.querySelector(`input[onchange*="${CSS.escape(key)}"]`);
  const enabled = checkbox ? checkbox.checked : true;

  // Optimistically update toggle visual
  if (checkbox) {
    const label = checkbox.closest('label');
    if (label) {
      const spans = label.querySelectorAll('span');
      if (spans[0]) spans[0].style.background = enabled ? 'var(--accent)' : 'var(--bg3)';
      if (spans[1]) spans[1].style.left = enabled ? '18px' : '2px';
    }
  }

  try {
    const r = await api('/api/smartlists/auto-playlists/toggle', {
      method: 'POST',
      body: { key, enabled },
    });
    if (r.jellyfin_error) {
      toast(`Playlist ${enabled ? 'enabled' : 'disabled'} but Jellyfin sync failed \u2014 ${r.jellyfin_error}`, 'warning');
    } else {
      toast(r.message || (enabled ? 'Playlist enabled' : 'Playlist disabled'));
    }
    // Reload all playlist sections to reflect updated state
    loadAutoPlaylists();
    loadTagRules();
    if (typeof loadHomeScreen === 'function') loadHomeScreen();
  } catch (e) {
    toast(e.message, 'error');
    loadAutoPlaylists();
  }
}

async function setPlaylistSort(name, combined) {
  const [sortBy, dir] = combined.split('_');
  const sortOrder = dir === 'asc' ? 'Ascending' : 'Descending';
  try {
    const r = await api('/api/smartlists/sort', {
      method: 'POST',
      body: { name, sort_by: sortBy, sort_order: sortOrder },
    });
    if (r.success) {
      toast('Sort updated');
      _smartlistSortCache[name] = { sort_by: sortBy, sort_order: sortOrder };
    } else {
      toast(r.message || 'Failed to update sort', 'error');
    }
  } catch (e) {
    toast('Failed: ' + e.message, 'error');
  }
}

async function syncPlaylistsToJellyfin() {
  toast('Syncing playlists to Jellyfin...', 'info');
  try {
    const r = await api('/api/smartlists/sync', { method: 'POST' });
    const created = r.created || 0;
    const updated = r.updated || 0;
    const removed = r.removed || 0;
    const artUpdated = (r.artwork || {}).updated || 0;
    const itemCounts = (r.refresh || {}).item_counts || {};
    const parts = [];
    if (created) parts.push(`${created} created`);
    if (updated) parts.push(`${updated} updated`);
    if (removed) parts.push(`${removed} removed`);
    if (artUpdated) parts.push(`${artUpdated} artwork uploaded`);
    // Show item counts for changed playlists
    const countParts = Object.entries(itemCounts).map(([name, count]) => `${name}: ${count} items`);
    if (countParts.length) parts.push(...countParts);
    toast(parts.length ? `Synced: ${parts.join(', ')}` : 'Playlists up to date');
  } catch (e) {
    toast('Sync failed: ' + e.message, 'error');
  }
}

async function resyncAllPlaylists() {
  const btn = document.getElementById('resync-all-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'Syncing...'; }
  try {
    // Full resync runs in the background on the server and returns immediately —
    // rebuilding every playlist can take minutes, which used to trip the gateway
    // timeout. We poll /sync-status for completion.
    const r = await api('/api/smartlists/sync', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({full: true}) });
    if (r.status === 'already_running') {
      toast('A resync is already running — watching progress…', 'info');
    } else {
      toast('Resync started — running in the background', 'info');
    }
    pollResyncStatus();
  } catch (e) {
    toast('Resync failed to start: ' + e.message, 'error');
    if (btn) { btn.disabled = false; btn.textContent = 'Resync All'; }
  }
}

async function pollResyncStatus() {
  const btn = document.getElementById('resync-all-btn');
  let s;
  try {
    s = await api('/api/smartlists/sync-status');
  } catch (e) {
    if (e && e.sessionExpired) return;   // signing in reloads the page
    setTimeout(pollResyncStatus, 5000); // transient error — keep polling
    return;
  }
  if (s.running) {
    setTimeout(pollResyncStatus, 3000);
    return;
  }
  // Finished
  if (btn) { btn.disabled = false; btn.textContent = 'Resync All'; }
  if (s.error) {
    toast('Resync failed: ' + s.error, 'error');
  } else if (s.summary) {
    const parts = [];
    if (s.summary.created) parts.push(`${s.summary.created} created`);
    if (s.summary.updated) parts.push(`${s.summary.updated} updated`);
    if (s.summary.removed) parts.push(`${s.summary.removed} removed`);
    if (s.summary.errors) parts.push(`${s.summary.errors} errors`);
    const t = s.summary.elapsed_seconds != null ? ` in ${s.summary.elapsed_seconds}s` : '';
    toast(`Resync complete${t}: ${parts.join(', ') || 'all up to date'}`, s.summary.errors ? 'error' : 'success');
  } else {
    toast('Resync complete');
  }
  loadAutoPlaylists();
  loadTagRules();
  loadHomeScreen();
}

async function loadListSubscriptions() {
  loadListCards();
}

function showAddList() {
  document.getElementById('list-modal-title').textContent = 'Add List';
  document.getElementById('l-name').value = '';
  document.getElementById('l-url').value = '';
  document.getElementById('l-tag').value = '';
  document.getElementById('l-tag').dataset.manualEdit = '';
  document.getElementById('l-type').value = 'imdb_rss';
  document.getElementById('l-auto-fetch').checked = true;
  document.getElementById('l-url-hint').textContent = 'Supports IMDb lists, charts, watchlists, Trakt, and Letterboxd';
  document.getElementById('l-url-hint').style.color = '';
  showModal('modal-add-list');
}

function onModalUrlInput() {
  const url = document.getElementById('l-url').value;
  const urlLower = url.toLowerCase();
  const typeEl = document.getElementById('l-type');
  const hintEl = document.getElementById('l-url-hint');

  // Auto-detect type
  if (urlLower.includes('imdb.com/list/') || urlLower.includes('imdb.com/chart/') || urlLower.includes('imdb.com/user/')) {
    typeEl.value = 'imdb_rss';
  } else if (urlLower.includes('trakt.tv')) {
    typeEl.value = 'trakt';
  } else if (urlLower.includes('letterboxd.com')) {
    typeEl.value = 'letterboxd';
  }

  // Update hint to confirm detection
  if (urlLower.includes('imdb.com/chart/top')) {
    hintEl.textContent = 'IMDb Top 250 chart';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('imdb.com/chart/moviemeter')) {
    hintEl.textContent = 'IMDb Most Popular Movies';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.match(/imdb\.com\/user\/ur\d+/)) {
    hintEl.textContent = 'IMDb user watchlist';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.match(/imdb\.com\/list\/ls\d+/)) {
    hintEl.textContent = 'IMDb custom list';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('trakt.tv')) {
    hintEl.textContent = 'Trakt list';
    hintEl.style.color = 'var(--accent-text)';
  } else if (urlLower.includes('letterboxd.com')) {
    hintEl.textContent = 'Letterboxd list';
    hintEl.style.color = 'var(--accent-text)';
  } else if (url.trim()) {
    hintEl.textContent = 'Paste an IMDb, Trakt, or Letterboxd URL';
    hintEl.style.color = '';
  } else {
    hintEl.textContent = 'Supports IMDb lists, charts, watchlists, Trakt, and Letterboxd';
    hintEl.style.color = '';
  }
}

function onModalNameInput() {
  const name = document.getElementById('l-name').value;
  const tagEl = document.getElementById('l-tag');
  // Auto-fill tag from name unless user manually edited tag
  if (!tagEl.dataset.manualEdit) {
    tagEl.value = name;
  }
}

async function saveList() {
  const autoFetch = document.getElementById('l-auto-fetch').checked;
  const body = {
    name: document.getElementById('l-name').value.trim(),
    type: document.getElementById('l-type').value,
    url: document.getElementById('l-url').value.trim(),
    tag: document.getElementById('l-tag').value.trim() || document.getElementById('l-name').value.trim(),
  };

  if (!body.name || !body.url) {
    toast('Name and URL are required', 'error');
    return;
  }
  if (!body.tag) body.tag = body.name;

  try {
    const created = await saveOnce('list', () => api('/api/lists', { method: 'POST', body }));
    if (!created) return;
    closeModal('modal-add-list');
    loadListCards();
    if (autoFetch && created.id) {
      fetchList(created.id);
    } else {
      toast('List subscription added');
    }
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function fetchList(id) {
  const loading = toast('Fetching list — this may take a moment...', 'loading', 0);
  try {
    const r = await api(`/api/lists/${id}/fetch`, { method: 'POST' });
    loading.remove();
    let msg = `Fetched ${r.fetched} items — ${r.stored} stored`;
    if (r.skipped_no_tmdb) msg += `, ${r.skipped_no_tmdb} skipped (no TMDB match)`;
    if (r.skipped_duplicate) msg += `, ${r.skipped_duplicate} skipped (duplicate)`;
    if (r.tagged) msg += `, ${r.tagged} tagged in library`;
    if (r.note) msg += `. ${r.note}`;
    toast(msg, r.note ? 'info' : 'success', r.note ? 12000 : 8000);
    loadListCards();
  } catch (e) {
    loading.remove();
    toast(e.message, 'error');
  }
}

async function deleteList(id) {
  if (!confirm('Delete this list subscription?')) return;
  try {
    await api(`/api/lists/${id}`, { method: 'DELETE' });
    toast('List deleted');
    loadListCards();
  } catch (e) {
    toast(e.message, 'error');
  }
}

// ── LIST COVERAGE ────────────────────────────────────────────────────────

let _coverageListId = null;

async function showListCoverage(listId, listName) {
  _coverageListId = listId;
  document.getElementById('coverage-modal-title').textContent = listName;
  document.getElementById('coverage-loading').style.display = 'block';
  document.getElementById('coverage-content').style.display = 'none';
  showModal('modal-list-coverage');

  try {
    const data = await api(`/api/lists/${listId}/coverage`);
    renderCoverage(data);
  } catch (e) {
    document.getElementById('coverage-loading').innerHTML =
      `<div style="color:var(--red);font-size:13px">${escapeAttr(e.message)}</div>`;
  }
}

let _coverageData = null;
let _coverageFilter = 'all';

function renderCoverage(data) {
  document.getElementById('coverage-loading').style.display = 'none';
  document.getElementById('coverage-content').style.display = 'block';

  _coverageData = data;
  _coverageData._allDownloaded = [...data.radarr, ...(data.sonarr || [])];
  _coverageFilter = 'all';

  const total = data.total;
  const vodCount = data.vod_count ?? data.vod.length;
  const downloadedCount = _coverageData._allDownloaded.length;
  const missingCount = data.missing_count ?? data.missing.length;
  const vodPct = total ? Math.round(vodCount / total * 100) : 0;
  const downloadedPct = total ? Math.round(downloadedCount / total * 100) : 0;
  const missingPct = total ? Math.round(missingCount / total * 100) : 0;

  // Downloaded subtitle
  const radarrCount = data.radarr_count ?? data.radarr.length;
  const sonarrCount = data.sonarr_count ?? (data.sonarr || []).length;
  let dlSub = '';
  if (radarrCount && sonarrCount) dlSub = `${radarrCount} Radarr, ${sonarrCount} Sonarr`;
  else if (radarrCount) dlSub = 'In Radarr';
  else if (sonarrCount) dlSub = 'In Sonarr';
  else dlSub = 'Downloaded';

  document.getElementById('coverage-summary').innerHTML = `
    <div class="coverage-filter-btn active" onclick="setCoverageFilter('all')" data-filter="all" style="flex:1;min-width:120px;background:var(--bg2);border:2px solid var(--accent);border-radius:var(--radius-sm);padding:12px;cursor:pointer;transition:border-color 0.15s,opacity 0.15s">
      <div style="font-size:22px;font-weight:700;color:var(--text)">${total}</div>
      <div style="font-size:11px;color:var(--text3)">All Items</div>
    </div>
    <div class="coverage-filter-btn" onclick="setCoverageFilter('vod')" data-filter="vod" style="flex:1;min-width:120px;background:var(--green-dim);border:2px solid transparent;border-radius:var(--radius-sm);padding:12px;cursor:pointer;transition:border-color 0.15s,opacity 0.15s">
      <div style="font-size:22px;font-weight:700;color:var(--green)">${vodCount}<span style="font-size:12px;font-weight:400;margin-left:4px">${vodPct}%</span></div>
      <div style="font-size:11px;color:var(--text3)">In VOD</div>
    </div>
    <div class="coverage-filter-btn" onclick="setCoverageFilter('downloaded')" data-filter="downloaded" style="flex:1;min-width:120px;background:var(--blue-dim);border:2px solid transparent;border-radius:var(--radius-sm);padding:12px;cursor:pointer;transition:border-color 0.15s,opacity 0.15s">
      <div style="font-size:22px;font-weight:700;color:var(--blue)">${downloadedCount}<span style="font-size:12px;font-weight:400;margin-left:4px">${downloadedPct}%</span></div>
      <div style="font-size:11px;color:var(--text3)">${dlSub}</div>
    </div>
    <div class="coverage-filter-btn" onclick="setCoverageFilter('missing')" data-filter="missing" style="flex:1;min-width:120px;background:var(--red-dim);border:2px solid transparent;border-radius:var(--radius-sm);padding:12px;cursor:pointer;transition:border-color 0.15s,opacity 0.15s">
      <div style="font-size:22px;font-weight:700;color:var(--red)">${missingCount}<span style="font-size:12px;font-weight:400;margin-left:4px">${missingPct}%</span></div>
      <div style="font-size:11px;color:var(--text3)">Missing</div>
    </div>`;

  _applyCoverageFilter();
}

function setCoverageFilter(filter) {
  _coverageFilter = filter;
  // Update button styles
  document.querySelectorAll('.coverage-filter-btn').forEach(btn => {
    const isActive = btn.dataset.filter === filter;
    btn.classList.toggle('active', isActive);
    btn.style.borderColor = isActive ? 'var(--accent)' : 'transparent';
    btn.style.opacity = isActive ? '1' : '0.7';
  });
  _applyCoverageFilter();
}

function _applyCoverageFilter() {
  const data = _coverageData;
  if (!data) return;

  const grid = document.getElementById('coverage-grid');
  const actions = document.getElementById('coverage-actions');
  const oldBtn = document.getElementById('coverage-add-all-btn');

  let items = [];
  let showAdd = false;

  switch (_coverageFilter) {
    case 'vod':
      items = data.vod.map(m => coverageCard(m));
      break;
    case 'downloaded':
      items = data._allDownloaded.map(m => coverageCard(m));
      break;
    case 'missing':
      items = data.missing.map(m => coverageCard(m, true));
      showAdd = true;
      break;
    default: // 'all'
      items = [
        ...data.vod.map(m => coverageCard(m)),
        ...data._allDownloaded.map(m => coverageCard(m)),
        ...data.missing.map(m => coverageCard(m, true)),
      ];
      break;
  }

  grid.innerHTML = items.join('');

  // Add-all buttons
  oldBtn.style.display = 'none';
  let wrapper = document.getElementById('coverage-add-all-wrapper');
  if (!wrapper) {
    wrapper = document.createElement('span');
    wrapper.id = 'coverage-add-all-wrapper';
    wrapper.style.display = 'flex';
    wrapper.style.gap = '8px';
    actions.appendChild(wrapper);
  }

  if (showAdd) {
    const missingMovies = data.missing_movies ?? data.missing.filter(m => m.media_type !== 'series').length;
    const missingSeries = data.missing_series ?? data.missing.filter(m => m.media_type === 'series').length;
    let btnsHtml = '';
    if (missingMovies > 0) {
      btnsHtml += `<button class="btn btn-primary btn-sm coverage-add-all-action" data-target="radarr" onclick="addAllMissingToArr('radarr')">Add ${missingMovies} to Radarr</button>`;
    }
    if (missingSeries > 0) {
      btnsHtml += `<button class="btn btn-primary btn-sm coverage-add-all-action" data-target="sonarr" onclick="addAllMissingToArr('sonarr')">Add ${missingSeries} to Sonarr</button>`;
    }
    wrapper.innerHTML = btnsHtml;
    actions.style.display = btnsHtml ? 'flex' : 'none';
  } else {
    wrapper.innerHTML = '';
    actions.style.display = 'none';
  }
}

function coverageCard(item, showAdd = false) {
  const poster = item.poster_path
    ? `<img src="${escapeAttr(_imgUrl(item.poster_path, 'w200'))}" alt="" loading="lazy">`
    : `<div class="no-poster">🎬</div>`;
  const year = item.year ? ` (${item.year})` : '';
  const isSeries = (item.media_type || 'movie') === 'series';
  const addBtn = showAdd
    ? `<button class="card-add-btn" title="Add to ${isSeries ? 'Sonarr' : 'Radarr'}" data-tmdb="${item.tmdb_id}" onclick="event.stopPropagation();showAddToArrModal(${item.tmdb_id},'${escapeJS(item.title)}','${escapeJS(item.year||'')}','${escapeJS(item.poster_path||'')}','${escapeJS(isSeries ? 'series' : 'movie')}')">+</button>`
    : '';
  const mt = item.media_type || 'movie';
  const clickAttr = item.tmdb_id
    ? `onclick="showCoverageDetail(${item.tmdb_id},'${escapeJS(mt)}','${escapeJS(item.title||'')}','${escapeJS(item.year||'')}','${escapeJS(item.poster_path||'')}')" style="cursor:pointer"`
    : '';
  return `<div class="coverage-card" ${clickAttr}>
    ${poster}${addBtn}
    <div class="card-title" title="${escapeAttr((item.title || '') + year)}">${escapeAttr(item.title || 'Unknown')}${escapeAttr(year)}</div>
  </div>`;
}

async function addAllMissingToArr(target = 'radarr') {
  const label = target === 'sonarr' ? 'Sonarr' : 'Radarr';
  const btn = document.querySelector(`.coverage-add-all-action[data-target="${target}"]`);
  if (btn) { btn.disabled = true; btn.textContent = 'Adding...'; }
  try {
    const r = await api(`/api/lists/${_coverageListId}/add-missing-to-${target}`, { method: 'POST', body: {} });
    const summary = `Added ${r.added} to ${label}${r.already_exists ? `, ${r.already_exists} already existed` : ''}${r.failed ? `, ${r.failed} failed` : ''}`;
    toast(r.detail ? `${summary}. ${r.detail}` : summary, r.failed ? 'error' : 'success', r.detail ? 8000 : undefined);
    if (btn) btn.textContent = `Done (${r.added} added)`;
  } catch (err) {
    toast(err.message, 'error');
    if (btn) { btn.disabled = false; btn.textContent = `Add all to ${label}`; }
  }
}

// Keep old function name for backwards compat
function addAllMissingToRadarr() { addAllMissingToArr('radarr'); }

// ── YOUTUBE ──────────────────────────────────────────────────────────────

async function loadYouTubePage() {
  const box = document.getElementById('yt-channels');
  const warn = document.getElementById('yt-unavailable');
  const addCard = document.getElementById('yt-add-card');
  try {
    const st = await api('/api/youtube/status');

    // Blockers the user can't fix from here.
    const blockers = [];
    if (!st.yt_dlp_available) blockers.push('This Tentacle image has no yt-dlp — pull a newer image.');
    if (!st.media_root_mounted) blockers.push(`<code>${escapeAttr(st.media_root)}</code> is not mounted. Add it to Tentacle&rsquo;s volumes and recreate the container.`);
    warn.style.display = blockers.length ? '' : 'none';
    if (blockers.length) warn.querySelector('.card-body').innerHTML = blockers.join('<br>');

    // There is no turn-on step: adding a channel is the decision, and the
    // address every pointer file carries is worked out then. The advanced
    // block shows what was worked out, and lets it be overridden.
    addCard.style.display = '';
    ytShowAddress('yt-address', st);
    const summary = document.getElementById('yt-address-summary');
    if (summary) {
      const r = st.reachable;
      summary.textContent = st.base_url
        ? `— ${st.base_url}${r ? (r.ok ? ' ✓' : ' ✕') : ''}`
        : (st.detected && st.detected.url ? `— will use ${st.detected.url}` : '— not worked out yet');
      summary.style.color = (r && !r.ok) ? 'var(--red)' : 'var(--text3)';
    }

    await loadYouTubeChannels();
    ytLoadTraffic();

    // An index started earlier may still be running — pick the progress back up.
    try {
      const rs = await api('/api/youtube/refresh/status');
      if (rs.running && !_ytPoll) ytStartPolling();
    } catch { /* not fatal */ }
  } catch (e) {
    box.innerHTML = `<div class="empty-state"><p>Could not load: ${escapeAttr(e.message)}</p></div>`;
  }
}

async function ytDiagnose() {
  const card = document.getElementById('yt-diag-card');
  const box = document.getElementById('yt-diag');
  card.style.display = '';
  box.innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';
  try {
    const d = await api('/api/youtube/diagnose');
    const rows = d.checks.map(c => `
      <div style="display:flex;gap:10px;padding:7px 0;border-bottom:1px solid var(--border);align-items:flex-start">
        <span style="color:var(--${c.ok ? 'green' : 'red'});font-weight:700;width:16px;flex-shrink:0">${c.ok ? '✓' : '✕'}</span>
        <div style="flex:1">
          <div style="font-size:13px;font-weight:${c.ok ? '400' : '600'}">${escapeAttr(c.name)}</div>
          <div style="font-size:12px;color:var(--text3);font-family:'DM Mono',monospace;word-break:break-all">${escapeAttr(String(c.detail))}</div>
          ${!c.ok && c.fix ? `<div style="font-size:12px;color:var(--text2);margin-top:4px">→ ${escapeAttr(c.fix)}</div>` : ''}
        </div>
      </div>`).join('');
    const head = d.blocking
      ? `<div style="font-size:13px;margin-bottom:10px">First thing to fix: <strong>${escapeAttr(d.blocking.name)}</strong></div>`
      : '<div style="font-size:13px;margin-bottom:10px;color:var(--green)">Everything checks out. If a video still won&rsquo;t play, check that the Tentacle address works <em>from the Jellyfin server</em>.</div>';
    box.innerHTML = head + rows;
  } catch (e) {
    box.innerHTML = `<div class="empty-state"><p>${escapeAttr(e.message)}</p></div>`;
  }
}

function ytShowAddress(inputId, st) {
  const input = document.getElementById(inputId);
  const status = document.getElementById(inputId + '-status');
  if (!input) return;
  if (document.activeElement !== input) input.value = st.base_url || '';
  if (!status) return;
  const r = st.reachable;
  const found = st.detected && st.detected.url;
  // Offer what was worked out whenever the saved address is missing or does
  // not answer — one click, no LAN address to know.
  const offer = found && (!st.base_url || (r && !r.ok))
    ? ` Detected <code>${escapeAttr(found)}</code> <a href="#" onclick="ytUseAddress('${escapeJS(inputId)}', '${escapeJS(found)}');return false" style="color:var(--accent-text)">use it</a>`
    : '';
  if (!st.base_url) {
    status.innerHTML = 'Not set.' + offer;
    status.style.color = found ? 'var(--text2)' : 'var(--red)';
    return;
  }
  if (!r) { status.textContent = ''; return; }
  status.innerHTML = (r.ok ? '✓ ' : '✕ ') + escapeAttr(r.detail) + offer;
  status.style.color = r.ok ? 'var(--green)' : 'var(--red)';
}

async function ytUseAddress(inputId, url) {
  const input = document.getElementById(inputId);
  if (input) input.value = url;
  await ytSaveAddress(inputId);
}

async function ytDetectAddress(inputId) {
  const status = document.getElementById(inputId + '-status');
  if (status) { status.textContent = 'Working it out…'; status.style.color = 'var(--text3)'; }
  try {
    const st = await api('/api/youtube/status');
    const found = st.detected && st.detected.url;
    if (found) {
      const input = document.getElementById(inputId);
      if (input) input.value = found;
      if (status) { status.innerHTML = `Detected <code>${escapeAttr(found)}</code> — press Save to use it.`; status.style.color = 'var(--green)'; }
    } else if (st.reachable && st.reachable.ok) {
      if (status) { status.innerHTML = '✓ The saved address already answers as Tentacle.'; status.style.color = 'var(--green)'; }
    } else {
      const tried = ((st.detected && st.detected.tried) || []).map(t => `${escapeAttr(t.url)}: ${escapeAttr(t.detail)}`).join('<br>');
      if (status) { status.innerHTML = 'Nothing answered as Tentacle.' + (tried ? '<br>' + tried : ''); status.style.color = 'var(--red)'; }
    }
  } catch (e) {
    if (status) { status.textContent = e.message; status.style.color = 'var(--red)'; }
  }
}

async function ytSaveAddress(inputId) {
  // Same endpoint the setup card uses: it validates the address, refuses
  // one that cannot be Tentacle, and repoints every existing video. The
  // on/off state is left exactly as it was.
  const base = (document.getElementById(inputId)?.value || '').trim();
  if (!base) { toast('Enter Tentacle\'s own address', 'error'); return false; }
  try {
    const st = await api('/api/youtube/status');
    const r = await api('/api/youtube/setup', { method: 'POST', body: { enabled: !!st.enabled, base_url: base } });
    toast(r.rewritten
      ? `Address saved — ${r.rewritten} video${r.rewritten === 1 ? '' : 's'} repointed at it`
      : 'Address saved', r.reachable && !r.reachable.ok ? 'info' : 'success', 6000);
    const fresh = await api('/api/youtube/status');
    ytShowAddress('settings-tentacle-address', fresh);
    return true;
  } catch (e) {
    toast(e.message, 'error', 10000);
    return false;
  }
}

// ── How Tentacle talks to YouTube ─────────────────────────────────────────
function ytTrafficCounts(byPurpose) {
  const parts = Object.entries(byPurpose || {}).map(([purpose, hosts]) =>
    `${purpose} ${Object.values(hosts).reduce((a, b) => a + b, 0)}`);
  const total = Object.values(byPurpose || {}).reduce(
    (sum, hosts) => sum + Object.values(hosts).reduce((a, b) => a + b, 0), 0);
  return parts.length ? `${total} (${parts.join(', ')})` : '0';
}

function ytShowTraffic(t) {
  const summary = document.getElementById('yt-traffic-summary');
  const status = document.getElementById('yt-traffic-status');
  const apiStatus = document.getElementById('yt-api-status');
  if (summary) {
    summary.textContent = t.proxy_error ? "— held: the saved proxy can't be used"
      : t.pause && t.pause.paused
      ? `— paused after a bot check until ${String(t.pause.until || '').replace('T', ' ')}`
      : (t.api && t.api.configured ? '— API key in use' : '');
    summary.style.color = t.proxy_error || (t.pause && t.pause.paused) ? 'var(--red)' : 'var(--text3)';
  }
  if (apiStatus) {
    const api = t.api || {};
    apiStatus.textContent = !api.configured ? 'Not set: RSS feeds are used for new uploads.'
      : (api.off_for_seconds ? `Not in use right now (${api.reason}); RSS feeds and yt-dlp stand in.` : 'In use.');
    apiStatus.style.color = api.configured && api.off_for_seconds ? 'var(--red)' : 'var(--text3)';
  }
  if (status) {
    const lines = [`Requests to YouTube so far this hour: ${escapeAttr(ytTrafficCounts(t.this_hour))}`];
    if (t.last_hour && t.last_hour.at) lines.push(`Last full hour: ${escapeAttr(ytTrafficCounts(t.last_hour.counts))}`);
    if (t.proxy_error) {
      // A saved proxy that can't be used holds every YouTube request, so
      // nothing goes out from this network's own address by accident.
      lines.push(`<span style="color:var(--red)">Nothing is sent to YouTube: the saved proxy can't be used ` +
        `(${escapeAttr(t.proxy_error)}). Fix it below, or clear it to connect directly.</span>`);
    }
    if (t.pause && t.pause.paused) {
      lines.push(`<span style="color:var(--red)">Paused after a bot check until ${escapeAttr(String(t.pause.until).replace('T', ' '))} ` +
        `(block ${t.pause.blocks_in_a_row} in a row). Videos already found keep playing.</span>`);
    }
    status.innerHTML = lines.join('<br>');
  }
}

let _ytTraffic = null;
async function ytLoadTraffic() {
  try {
    const t = await api('/api/youtube/traffic');
    _ytTraffic = t;
    const set = (id, fn) => { const el = document.getElementById(id); if (el && document.activeElement !== el) fn(el); };
    set('yt-bg-checks', el => { el.checked = !!t.background_checks; });
    set('yt-interval', el => { el.value = t.interval_minutes; el.min = t.min_interval_minutes; });
    set('yt-api-key', el => { el.value = t.api_key || ''; });
    set('yt-proxy', el => { el.value = t.proxy || ''; });
    ytShowTraffic(t);
  } catch { /* the rest of the page does not depend on it; Save refuses until it loads */ }
}

async function ytSaveTraffic() {
  // Every field is sent: without the saved values on screen, an empty proxy
  // or key would replace the saved one (and YouTube would see the home address).
  if (!_ytTraffic) {
    await ytLoadTraffic();
    toast(_ytTraffic ? 'The saved settings are loaded now. Check them, then Save again.'
                     : 'The saved settings could not be loaded, so nothing was saved. Try again in a moment.', 'error', 8000);
    return;
  }
  const body = {
    background_checks: document.getElementById('yt-bg-checks')
      ? !!document.getElementById('yt-bg-checks').checked : (_ytTraffic ? _ytTraffic.background_checks !== false : true),
    interval_minutes: parseInt(document.getElementById('yt-interval')?.value || (_ytTraffic && _ytTraffic.interval_minutes) || '60', 10) || 60,
    api_key: (document.getElementById('yt-api-key')?.value || '').trim(),
    proxy: (document.getElementById('yt-proxy')?.value || '').trim(),
  };
  try {
    const t = await api('/api/youtube/traffic', { method: 'POST', body });
    _ytTraffic = t;
    document.getElementById('yt-api-key').value = t.api_key || '';
    const iv = document.getElementById('yt-interval');
    if (iv) iv.value = t.interval_minutes;
    ytShowTraffic(t);
    if (t.api_check && !t.api_check.ok) toast(`Saved, but the API key did not work: ${t.api_check.detail}`, 'error', 10000);
    else toast('Saved', 'success');
  } catch (e) {
    toast(e.message, 'error', 10000);
  }
}

async function loadTentacleAddress() {
  // Settings → Services: populate from the same source of truth.
  try {
    const st = await api('/api/youtube/status');
    ytShowAddress('settings-tentacle-address', st);
    const input = document.getElementById('settings-tentacle-address');
    if (input) input.dataset.saved = (st.base_url || '').trim();
    // IPTV files made with an address of their own keep it: say so
    const note = document.getElementById('settings-tentacle-address-vod');
    if (note) {
      const vod = (((await api('/api/settings/raw')).vod_base_url) || '').trim().replace(/\/+$/, '');
      const own = (st.base_url || '').trim().replace(/\/+$/, '');
      note.textContent = vod && own && vod !== own
        ? `IPTV video files use ${vod} (how Jellyfin reached Tentacle when they were made). Save an address here to move them to it.`
        : '';
      note.style.display = note.textContent ? '' : 'none';
    }
  } catch { /* the YouTube page shows the same thing */ }
}

// Everyone a channel can be for (Sources → YouTube): GET /api/youtube/people.
let _ytPeople = [];

function _ytPeopleOptions() {
  const sel = document.getElementById('yt-for');
  if (!sel) return;
  const was = sel.value;
  sel.innerHTML = _ytPeople.map(p => `<option value="${escapeAttr(p.id)}">${escapeAttr(p.me ? `Me (${p.name})` : p.name)}${p.kids ? ' · kids' : ''}</option>`).join('');
  if (was && _ytPeople.some(p => p.id === was)) sel.value = was;
  else { const me = _ytPeople.find(p => p.me); if (me) sel.value = me.id; }
}

// Who sees a channel: its followers (only they have it in Jellyfin), each
// removable, and anyone else can be given it.
function _ytFollowers(c) {
  const chips = (c.followers || []).map(f => `<span class="yt-follower">${escapeAttr(f.name)}${f.kids ? ' <span class="myt-dim">kids</span>' : ''}`
    + `<button title="Take it away from ${escapeAttr(f.name)}" aria-label="Take ${escapeAttr(c.title)} away from ${escapeAttr(f.name)}" onclick="ytSetFollower(${c.id}, '${escapeJS(f.id)}', false)">✕</button></span>`).join('');
  const others = _ytPeople.filter(p => !(c.followers || []).some(f => f.id === p.id));
  const add = others.length
    ? `<select class="form-input yt-follow-add" aria-label="Give ${escapeAttr(c.title)} to someone" onchange="if(this.value)ytSetFollower(${c.id}, this.value, true)">`
      + `<option value="">+ Someone else</option>${others.map(p => `<option value="${escapeAttr(p.id)}">${escapeAttr(p.name)}${p.kids ? ' · kids' : ''}</option>`).join('')}</select>`
    : '';
  return `<div class="yt-followers"><span class="myt-dim">Seen by</span> ${chips || '<span class="myt-dim">nobody</span>'} ${add}</div>`;
}

async function ytSetFollower(id, person, on) {
  const channels = state._ytChannels || [];
  const c = channels.find(x => x.id === id);
  if (!c) return;
  const now = (c.followers || []).map(f => f.id);
  const want = on ? [...new Set([...now, person])] : now.filter(p => p !== person);
  if (!want.length && !confirm(`Nobody else has "${c.title}".\n\nRemove it from the server, with its videos, playlist and home rows?`)) {
    loadYouTubeChannels();
    return;
  }
  try {
    const r = await api(`/api/youtube/channels/${id}/followers`, { method: 'PUT', body: { people: want } });
    const name = (_ytPeople.find(p => p.id === person) || {}).name || 'them';
    toast(r.removed ? `Removed ${c.title}` : on ? `${c.title} is ${name}'s now too` : `${c.title} is no longer ${name}'s`, 'success', 3000);
  } catch (e) {
    toast(e.message, 'error');
  }
  loadYouTubeChannels();
}

async function loadYouTubeChannels() {
  const box = document.getElementById('yt-channels');
  let channels, people;
  try {
    [channels, people] = await Promise.all([
      api('/api/youtube/channels'), api('/api/youtube/people').catch(() => _ytPeople)]);
  } catch (e) {
    box.innerHTML = _loadFailed('The channels could not be loaded.', 'loadYouTubeChannels()');
    return;
  }
  _ytPeople = people || [];
  state._ytChannels = channels;
  _ytPeopleOptions();
  if (!channels.length) {
    box.innerHTML = '<div class="empty-state"><p>No channels yet. Paste a channel URL above — its newest videos appear in Jellyfin and stream on demand.</p></div>';
    return;
  }
  box.innerHTML = channels.map(c => {
    const blocked = c.blocked_until ? `<span class="badge badge-amber">backing off until ${new Date(c.blocked_until).toLocaleTimeString()}</span>` : '';
    const live = c.live_enabled ? `<span class="badge badge-blue">Live TV</span>${ytLiveState(c)}` : '';
    const shorts = c.include_shorts ? ' · Shorts' : '';
    const replays = c.include_streams ? ' · past live streams' : '';
    // Spelled out rather than hidden behind a hover: "indexed with 1 error"
    // with the reason only in a tooltip meant nobody ever saw the reason.
    const err = c.last_error
      ? `<div style="font-size:11px;margin-top:3px;color:var(--red)">Last run failed: ${escapeAttr(c.last_error)}</div>`
      : '';
    const checked = c.last_checked ? new Date(c.last_checked).toLocaleString() : 'not yet';
    return `<div style="display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid var(--border)">
      ${c.avatar_url ? `<img alt="" src="${escapeAttr(c.avatar_url)}" style="width:40px;height:40px;border-radius:50%;object-fit:cover">` : '<div style="width:40px;height:40px;border-radius:50%;background:var(--bg3)"></div>'}
      <div style="flex:1">
        <div style="font-weight:600">${escapeAttr(c.title)} ${live} ${blocked}</div>
        <div style="font-size:12px;color:var(--text3)">${c.library_count} in library · keeps newest ${c.keep_count}${shorts}${replays} · checked ${escapeAttr(checked)}</div>
        ${err}
        ${ytSkipNote(c)}
        ${_ytFollowers(c)}
      </div>
      <button class="btn btn-secondary btn-sm" title="For everyone: its videos leave the server" onclick="ytDeleteChannel(${c.id}, '${escapeJS(c.title)}')">Remove for everyone</button>
    </div>`;
  }).join('');
}

async function ytRefill() {
  const t = toast('Filling playlists…', 'loading', 0);
  try {
    const r = await api('/api/youtube/refill', { method: 'POST' });
    t.remove();
    toast(r.refilled
      ? `Refilled ${r.refilled} playlist${r.refilled === 1 ? '' : 's'}.`
      : (r.still_behind ? 'Jellyfin has not imported all the videos yet — give it a minute and try again.'
                        : 'Every playlist already holds its videos.'),
      r.refilled ? 'success' : 'info', 7000);
    ytDiagnose();
  } catch (e) {
    t.remove();
    toast(e.message, 'error');
  }
}

async function ytReprobe() {
  // Jellyfin probes a .strm once and keeps the answer. When what Tentacle
  // serves changes, an already-scanned item plays by the old description and
  // fails, with nothing visibly wrong on either side.
  const t = toast('Asking Jellyfin to re-check…', 'loading', 0);
  try {
    const r = await api('/api/youtube/reprobe', { method: 'POST' });
    t.remove();
    toast(r.scan_triggered
      ? `Marked ${r.touched} video${r.touched === 1 ? '' : 's'} — Jellyfin is re-scanning. Give it a minute, then try playing again.`
      : `Marked ${r.touched} video${r.touched === 1 ? '' : 's'}, but Jellyfin could not be reached. Check the Jellyfin settings.`,
      r.scan_triggered ? 'success' : 'error', 8000);
  } catch (e) {
    t.remove();
    toast(`Could not re-check: ${e.message || e}`, 'error');
  }
}

async function ytAddChannel() {
  const url = document.getElementById('yt-url').value.trim();
  if (!url) { toast('Paste a channel or playlist URL', 'error'); return; }
  const body = {
    url,
    keep_count: Math.max(1, Math.min(100, parseInt(document.getElementById('yt-keep').value) || 10)),
    include_shorts: document.getElementById('yt-inc-shorts').checked,
    live: document.getElementById('yt-live').checked,
    people: document.getElementById('yt-for')?.value ? [document.getElementById('yt-for').value] : [],
  };
  const t = toast('Looking up channel…', 'loading', 0);
  try {
    const r = await api('/api/youtube/channels', { method: 'POST', body });
    t.remove();
    if (r.existing) toast(`${r.title} was already on the server: it's theirs now too`, 'success', 5000);
    document.getElementById('yt-url').value = '';
    loadYouTubeChannels();
    // Indexing started on its own; the poll shows progress and says what to
    // do when it finishes. Nothing else is required of the user.
    ytStartPolling();
  } catch (e) {
    t.remove();
    toast(e.message, 'error', 8000);
  }
}

function ytSkipNote(c) {
  // Skips used to be silent, so a setting that excluded every upload looked
  // identical to nothing having been indexed.
  // Not looked at yet: the first index is running (or queued). An empty
  // library is expected for the next couple of minutes, not a problem.
  if (!c.last_checked) {
    return `<div style="font-size:11px;margin-top:3px;color:var(--text3)">Fetching its newest ${c.keep_count} videos…</div>`;
  }
  const skips = c.last_skips || {};
  const keys = Object.keys(skips);
  if (!keys.length && c.library_count > 0) return '';
  const parts = keys.map(k => `${skips[k]}× ${escapeAttr(k)}`).join(' · ');
  const warn = c.library_count === 0;
  // "Nothing to show" has two opposite causes — YouTube listed no uploads, or
  // it listed plenty and something excluded them all. Name which. Uploads are
  // always looked at, so "videos turned off" is not a case any more.
  const listing = c.last_listing || {};
  let why = '';
  if (warn) {
    if (listing.videos === 0) why = c.include_streams
      ? 'This channel has no uploads, so its past live streams are kept instead. '
      : 'This channel has no uploads or past live streams yet. ';
    else why = 'Nothing available for a home row. ';
  }
  return `<div style="font-size:11px;margin-top:3px;color:var(--${warn ? 'red' : 'text3'})">`
    + why
    + (parts ? `Skipped: ${parts}` : '')
    + (warn ? ` <a href="#" onclick="ytDiagnose();return false">why?</a>` : '')
    + '</div>';
}

function ytLiveState(c) {
  // A Live TV channel with nothing on returns "not streaming" and Jellyfin
  // shows that as a playback error, so say so here before anyone presses play.
  if (c.live_now) return ' <span class="badge badge-red">● LIVE</span>';
  if (c.upcoming) return ` <span class="badge badge-amber">${c.upcoming} upcoming</span>`;
  return ' <span class="badge badge-gray">nothing on</span>';
}

async function ytDeleteChannel(id, title) {
  // One action, and it does the whole thing: the channel, its videos, its
  // playlist and its home rows all go. A channel half-removed — gone from the
  // list but still in Jellyfin — is the state that used to need explaining.
  if (!confirm(`Remove "${title}" for everyone?\n\nIts videos, playlist and home rows are removed from Jellyfin too.`)) return;
  try {
    const r = await api(`/api/youtube/channels/${id}`, { method: 'DELETE' });
    toast(`Removed ${title}${r.files_deleted ? ` — ${r.files_deleted} file(s) cleaned up` : ''}`);
    loadYouTubeChannels();
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function ytRefreshNow() {
  try {
    await api('/api/youtube/refresh', { method: 'POST' });
  } catch (e) {
    toast(e.message, 'error', 8000);
    return;
  }
  // Indexing takes minutes (YouTube rate-limits guest lookups, so videos are
  // fetched a few seconds apart), so it runs in the background and we poll.
  ytStartPolling();
}

let _ytPoll = null;   // the progress poll's interval handle, while an index runs
function stopYouTubePolling() { if (_ytPoll) { clearInterval(_ytPoll); _ytPoll = null; } }

function ytStartPolling() {
  if (_ytPoll) clearInterval(_ytPoll);
  const t = toast('Indexing…', 'loading', 0);
  const tick = async () => {
    let st;
    try {
      st = await api('/api/youtube/refresh/status');
    } catch {
      return;
    }
    if (st.running) {
      const chans = st.channels_total > 1 ? ` (${st.channels_done + 1}/${st.channels_total})` : '';
      // Progress in the user's terms — how many of the newest N are in hand —
      // matching the channel card's "Fetching its newest N videos…". What is
      // being looked at internally (a margin past N, a peek at the streams
      // tab) is not a number anyone asked for.
      const line = st.keep
        ? `Fetching newest videos for ${escapeAttr(st.channel || 'channel')}${chans} — ${Math.min(st.kept || 0, st.keep)} of ${st.keep}`
        : `${escapeAttr(st.channel || 'Working')}${chans}…`;
      t.innerHTML = `<span class="toast-spinner"></span> ${line}`;
      return;
    }
    clearInterval(_ytPoll); _ytPoll = null; t.remove();
    if (st.errors) {
      toast(`Indexed with ${st.errors} error(s): ${st.error_detail || ''}`, 'error', 10000);
    } else {
      // "filling" means Jellyfin is still importing: the playlist is topped
      // up in the background as videos land, and the row appears on its own.
      const added = st.new ? `${st.new} new video${st.new === 1 ? '' : 's'} added.` : 'Nothing new since last time.';
      toast(st.filling
        ? `${added} Jellyfin is still picking them up — the playlist fills in on its own over the next minute or two.`
        : `${added}${st.new ? ' Playlist is ready; add it as a row on the Home Screen tab.' : ''}`,
        'success', 10000);
    }
    loadYouTubeChannels();
  };
  tick();
  _ytPoll = setInterval(tick, 2000);
}

// ── SMARTLISTS ───────────────────────────────────────────────────────────

async function syncSmartLists() {
  toast('Syncing playlists to Jellyfin...', 'info');
  try {
    const r = await api('/api/smartlists/sync', { method: 'POST' });
    toast(`Playlists synced: ${r.created} created, ${r.updated} updated, ${r.total} total`);
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function refreshTags() {
  toast('Refreshing tags...', 'info');
  try {
    const r = await api('/api/sync/refresh-tags', { method: 'POST' });
    toast(`Updated ${r.updated_movies} movies, ${r.updated_series} series`);
  } catch (e) {
    toast(e.message, 'error');
  }
}

// ── HOME SCREEN ──────────────────────────────────────────────────────────

let homeRows = [];
// Which home the page changes: 'mine', or for admins 'default', the home
// everyone sees until they change their own (services/default_home.py).
let homeScope = 'mine';
let homeFollowsDefault = false;

function homeUrl(path) {
  return homeScope === 'default' ? `${path}${path.includes('?') ? '&' : '?'}scope=default` : path;
}

function setHomeScope(scope) {
  homeScope = scope === 'default' && state.currentUser && state.currentUser.is_admin ? 'default' : 'mine';
  for (const s of ['mine', 'default']) {
    const b = document.getElementById(`home-scope-${s}`);
    if (!b) continue;
    b.classList.toggle('active', s === homeScope);
    b.setAttribute('aria-checked', s === homeScope ? 'true' : 'false');
  }
  document.getElementById('jf-tab-home')?.classList.toggle('home-scope-default', homeScope === 'default');
  hideAddHomeRow();
  loadHomeScreen();
}

function renderHomeScopeNote(data) {
  const note = document.getElementById('home-scope-note');
  const actions = document.getElementById('home-scope-actions');
  if (!note || !actions) return;
  if (homeScope === 'default') {
    const names = data.followers || [];
    const who = names.length
      ? `${names.length === 1 ? 'One person uses' : `${names.length} people use`} it now: ${names.join(', ')}.`
      : 'Nobody uses it right now.';
    note.textContent = `Everyone sees this home until they change their own, and new people start with it. Kids see only what their age limit allows. ${who}`;
    actions.innerHTML = '<button class="btn btn-secondary btn-sm" onclick="defaultHomeFromMine()">Copy my home here</button>'
      + (data.custom ? '<button class="btn btn-secondary btn-sm" onclick="defaultHomeSuggested()">Back to Tentacle’s suggestion</button>' : '');
  } else if (homeFollowsDefault) {
    note.textContent = 'You’re on the default home. Change anything below and it becomes your own.';
    actions.innerHTML = '';
  } else {
    note.textContent = 'This is your own home.';
    actions.innerHTML = '<button class="btn btn-secondary btn-sm" onclick="resetHomeToDefault()">Reset to default</button>';
  }
}

// A change to your own rows or spotlight makes the home yours.
function homeChangedByMe() {
  if (homeScope === 'mine' && homeFollowsDefault) {
    homeFollowsDefault = false;
    renderHomeScopeNote({});
  }
}

async function resetHomeToDefault() {
  if (!confirm('Go back to the default home? Your own rows and spotlight are replaced by the default.')) return;
  try {
    await api('/api/smartlists/home/reset-to-default', { method: 'POST' });
    toast('Your home is the default again');
    loadHomeScreen();
  } catch (e) {
    toast('Could not reset: ' + e.message, 'error');
  }
}

async function defaultHomeFromMine() {
  if (!confirm('Make your home the default for everyone who hasn’t made their own? Your own lists and custom playlists are left out: nobody else has them.')) return;
  try {
    const r = await api('/api/smartlists/default-home/from-mine', { method: 'POST' });
    toast(`Default home now has ${r.rows} rows — everyone on it sees them in a moment`);
    loadHomeScreen();
  } catch (e) {
    toast('Could not copy your home: ' + e.message, 'error');
  }
}

async function defaultHomeSuggested() {
  if (!confirm('Go back to Tentacle’s suggested default home?')) return;
  try {
    await api('/api/smartlists/default-home/suggested', { method: 'POST' });
    toast('Default home is Tentacle’s suggestion again');
    loadHomeScreen();
  } catch (e) {
    toast('Could not change the default home: ' + e.message, 'error');
  }
}

// Which home's spotlight the controls show. Each change sends all of them, so
// they work only once the saved ones are on screen.
let homeShown = null;
let homeLoadSeq = 0;

function heroControls(on) {
  for (const id of ['select', 'sort', 'item-count', 'require-logo', 'require-trailer', 'trailer-audio']) {
    const el = document.getElementById(`home-hero-${id}`);
    if (el) el.disabled = !on;
  }
}

async function loadHomeScreen() {
  const listEl = document.getElementById('home-rows-list');
  const heroSelect = document.getElementById('home-hero-select');
  const seq = ++homeLoadSeq;   // My home / Default for everyone: only the newest answer is shown
  if (homeShown !== homeScope) {
    heroControls(false);
    listEl.innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';
  }

  try {
    const data = await api(homeUrl('/api/smartlists/home-config'));
    if (seq !== homeLoadSeq) return;
    const config = data.exists ? data.config : {};
    homeFollowsDefault = data.follows_default === true;
    renderHomeScopeNote(data);
    homeRows = (config.rows || []).sort((a, b) => a.order - b.order);

    // Populate hero dropdown from ALL available playlists, not just home rows
    try {
      const allPlaylists = await api(homeUrl('/api/smartlists/all-playlists'));
      if (seq !== homeLoadSeq) return;
      const playlists = (allPlaylists.playlists || []).sort((a, b) => a.name.localeCompare(b.name));
      heroSelect.innerHTML = '<option value="">-- disabled --</option>';
      for (const p of playlists) {
        const selected = config.hero && config.hero.playlist_id === p.playlist_id ? ' selected' : '';
        heroSelect.innerHTML += `<option value="${escapeAttr(p.playlist_id)}"${selected}>${escapeAttr(p.name)}</option>`;
      }
    } catch (_) {
      if (seq !== homeLoadSeq) return;
      // Fallback to home rows if endpoint fails, and the saved pick if it isn't one of them
      heroSelect.innerHTML = '<option value="">-- disabled --</option>';
      const hero = config.hero;
      if (hero && hero.playlist_id && !homeRows.some(r => r.playlist_id === hero.playlist_id)) {
        heroSelect.innerHTML += `<option value="${escapeAttr(hero.playlist_id)}" selected>${escapeAttr(hero.display_name || 'Your saved playlist')}</option>`;
      }
      for (const r of homeRows) {
        const selected = config.hero && config.hero.playlist_id === r.playlist_id ? ' selected' : '';
        heroSelect.innerHTML += `<option value="${escapeAttr(r.playlist_id)}"${selected}>${escapeAttr(r.display_name)}</option>`;
      }
    }

    // Set hero sort dropdown and require_logo checkbox
    const heroSortEl = document.getElementById('home-hero-sort');
    if (heroSortEl && config.hero) {
      const sortBy = config.hero.sort_by || 'random';
      const sortOrder = config.hero.sort_order === 'Ascending' ? 'asc' : 'desc';
      heroSortEl.value = sortBy + '_' + sortOrder;
    }
    const itemCountEl = document.getElementById('home-hero-item-count');
    if (itemCountEl && config.hero) {
      itemCountEl.value = String(config.hero.item_count || 10);
    }
    const logoCheckbox = document.getElementById('home-hero-require-logo');
    if (logoCheckbox && config.hero) {
      logoCheckbox.checked = config.hero.require_logo !== false;
    }
    const trailerCheckbox = document.getElementById('home-hero-require-trailer');
    if (trailerCheckbox && config.hero) {
      trailerCheckbox.checked = config.hero.require_trailer === true;
    }
    const trailerAudioCheckbox = document.getElementById('home-hero-trailer-audio');
    if (trailerAudioCheckbox && config.hero) {
      trailerAudioCheckbox.checked = config.hero.trailer_audio === true;
    }

    homeShown = homeScope;
    heroControls(true);

    // Continue Watching's "Next episodes" switch (shown on its row)
    homeIncludeNextUp = config.merge_continue_watching !== false;

    // Card focus previews: all / local_only / off (absent = local_only, androidtv#47)

    if (!homeRows.length) {
      listEl.innerHTML = '<div style="padding:16px;text-align:center;color:var(--text3);font-size:13px">No rows yet — add one with + Add Row.</div>';
    } else {
      renderHomeRows();
    }

    // Load notification preference
    loadNotificationState();

    // Load toolbar buttons
    renderToolbarButtons(config.toolbar || [
      {id: 'search', enabled: true},
      {id: 'discover', enabled: true},
      {id: 'activity', enabled: true},
      {id: 'favorites', enabled: true},
      {id: 'libraries', enabled: true},
      {id: 'shuffle', enabled: false},
      {id: 'genres', enabled: false},
    ]);
  } catch (e) {
    if (seq !== homeLoadSeq) return;
    homeShown = null;
    heroControls(false);
    listEl.innerHTML = _loadFailed('Your home screen could not be loaded.', 'loadHomeScreen()');
  }
}

function rowKey(row) {
  if (row.type === 'builtin') return `builtin:${row.section_id}`;
  return `playlist:${row.playlist_id}`;
}

const TOOLBAR_LABELS = {search: 'Search', discover: 'Discover', activity: 'Activity', favorites: 'Favorites', libraries: 'Libraries', shuffle: 'Shuffle (Android TV)', genres: 'Genres (Android TV)'};
const TOOLBAR_ICONS = {
  search: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M15.5 14h-.79l-.28-.27C15.41 12.59 16 11.11 16 9.5 16 5.91 13.09 3 9.5 3S3 5.91 3 9.5 5.91 16 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/></svg>',
  discover: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M12 10.9c-.61 0-1.1.49-1.1 1.1s.49 1.1 1.1 1.1c.61 0 1.1-.49 1.1-1.1s-.49-1.1-1.1-1.1zM12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm2.19 12.19L6 18l3.81-8.19L18 6l-3.81 8.19z"/></svg>',
  activity: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M11 7h2v2h-2zm0 4h2v6h-2zm1-9C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8z"/></svg>',
  favorites: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/></svg>',
  libraries: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M4 6H2v14c0 1.1.9 2 2 2h14v-2H4V6zm16-4H8c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2zm-8 12.5v-9l6 4.5-6 4.5z"/></svg>',
  shuffle: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M10.59 9.17L5.41 4 4 5.41l5.17 5.17 1.42-1.41zM14.5 4l2.04 2.04L4 18.59 5.41 20 17.96 7.46 20 9.5V4h-5.5zM14.83 13.41l-1.41 1.41 3.13 3.13L14.5 20H20v-5.5l-2.04 2.04-3.13-3.13z"/></svg>',
  genres: '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M8.11,19.45C5.94,18.65 4.22,16.78 3.71,14.35L2.05,6.54C1.81,5.46 2.5,4.4 3.58,4.17L13.35,2.1L13.38,2.09C14.45,1.88 15.5,2.57 15.72,3.63L16.07,5.3L20.42,6.23H20.45C21.5,6.47 22.18,7.53 21.96,8.59L20.3,16.41C19.5,20.18 15.78,22.6 12,21.79C10.42,21.46 9.08,20.61 8.11,19.45M20,8.18L10.23,6.1L8.57,13.92V13.95C8,16.63 9.73,19.27 12.42,19.84C15.11,20.41 17.77,18.69 18.34,16L20,8.18M16,16.5C15.37,17.57 14.11,18.16 12.83,17.89C11.56,17.62 10.65,16.57 10.5,15.34L16,16.5M8.47,5.17L4,6.13L5.66,13.94L5.67,13.97C5.82,14.68 6.12,15.32 6.53,15.87C6.43,15.1 6.45,14.3 6.62,13.5L7.05,11.5C6.6,11.42 6.21,11.17 6,10.81C6.06,10.2 6.56,9.66 7.25,9.5C7.33,9.5 7.4,9.5 7.5,9.5L8.28,5.69C8.32,5.5 8.38,5.33 8.47,5.17M15.03,12.23C15.35,11.7 16.03,11.42 16.72,11.57C17.41,11.71 17.91,12.24 18,12.86C17.67,13.38 17,13.66 16.3,13.5C15.61,13.37 15.11,12.84 15.03,12.23M10.15,11.19C10.47,10.66 11.14,10.38 11.83,10.53C12.5,10.67 13.03,11.21 13.11,11.82C12.78,12.34 12.11,12.63 11.42,12.5C10.73,12.33 10.23,11.8 10.15,11.19M11.97,4.43L13.93,4.85L13.77,4.05L11.97,4.43Z"/></svg>',
};
let toolbarButtons = [];

// ── List reordering that works with a mouse AND a finger ──────────────────
// HTML5 drag-and-drop never fires on touch screens (and is flaky on the ones
// that half-support it), so rows are moved with Pointer Events instead: press
// the grip (any pointer) or the row itself (mouse only, so a swipe still
// scrolls the list), a floating copy follows the pointer, and the row's
// placeholder is re-slotted as neighbours are crossed. onReorder(from, to)
// fires once, on release, only when the position actually changed.
function makeSortable(listEl, itemSelector, onReorder) {
  if (!listEl) return;
  listEl._sortableOnReorder = onReorder;   // re-render keeps the same element; refresh the callback
  if (listEl._sortableBound) return;
  listEl._sortableBound = true;

  let drag = null;
  const items = () => Array.from(listEl.querySelectorAll(itemSelector));

  listEl.addEventListener('pointerdown', e => {
    if (drag) return;
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const item = e.target.closest(itemSelector);
    if (!item || !listEl.contains(item)) return;
    const onGrip = !!e.target.closest('.row-grip');
    if (!onGrip && (e.pointerType !== 'mouse' || e.target.closest('input,select,button,label,a,textarea'))) return;
    e.preventDefault();
    const rect = item.getBoundingClientRect();
    const ghost = item.cloneNode(true);
    ghost.classList.add('sortable-ghost');
    ghost.style.width = rect.width + 'px';
    ghost.style.transform = `translate(${rect.left}px, ${rect.top}px)`;
    document.body.appendChild(ghost);
    item.classList.add('sorting-placeholder');
    drag = { el: item, ghost, left: rect.left, offsetY: e.clientY - rect.top, startIdx: items().indexOf(item), pointerId: e.pointerId };
    try { listEl.setPointerCapture(e.pointerId); } catch (_) {}
  });

  listEl.addEventListener('pointermove', e => {
    if (!drag || e.pointerId !== drag.pointerId) return;
    e.preventDefault();
    drag.ghost.style.transform = `translate(${drag.left}px, ${e.clientY - drag.offsetY}px)`;
    // Slot the placeholder before the first neighbour whose midpoint is below the pointer
    const others = items().filter(el => el !== drag.el);
    const next = others.find(el => { const r = el.getBoundingClientRect(); return e.clientY < r.top + r.height / 2; });
    if (next) { if (drag.el.nextElementSibling !== next) listEl.insertBefore(drag.el, next); }
    else if (listEl.lastElementChild !== drag.el) listEl.appendChild(drag.el);
    // Nudge the page when dragging near the top or bottom edge of the screen
    const edge = 56;
    if (e.clientY < edge) window.scrollBy(0, -12);
    else if (e.clientY > window.innerHeight - edge) window.scrollBy(0, 12);
  });

  // The same with the keyboard: arrow up and down on a row's grip.
  listEl.addEventListener('keydown', e => {
    if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
    const grip = e.target.closest('.row-grip');
    if (!grip || drag) return;
    e.preventDefault();
    const all = items();
    const from = all.indexOf(grip.closest(itemSelector));
    const to = from + (e.key === 'ArrowUp' ? -1 : 1);
    if (from < 0 || to < 0 || to >= all.length) return;
    listEl._sortableOnReorder(from, to);
    items()[to]?.querySelector('.row-grip')?.focus();   // the rows were drawn again
  });

  const finish = e => {
    if (!drag || (e && e.pointerId != null && e.pointerId !== drag.pointerId)) return;
    const { el, ghost, startIdx } = drag;
    drag = null;
    ghost.remove();
    el.classList.remove('sorting-placeholder');
    const endIdx = items().indexOf(el);
    if (endIdx >= 0 && endIdx !== startIdx) listEl._sortableOnReorder(startIdx, endIdx);
  };
  listEl.addEventListener('pointerup', finish);
  listEl.addEventListener('pointercancel', finish);
  listEl.addEventListener('lostpointercapture', finish);
  listEl.addEventListener('contextmenu', e => { if (drag) e.preventDefault(); });
}

// A card that folds away (class "collapsible"): the header opens and closes
// it, and the browser remembers which are open.
function toggleCard(header) {
  const card = header.closest('.card.collapsible');
  if (!card) return;
  const open = card.classList.toggle('collapsed') === false;
  header.setAttribute('aria-expanded', open ? 'true' : 'false');
  try { localStorage.setItem(`card-open:${card.id}`, open ? '1' : '0'); } catch (e) { /* private mode */ }
}

function restoreCardStates() {
  document.querySelectorAll('.card.collapsible[id]').forEach(card => {
    let open = null;
    try { open = localStorage.getItem(`card-open:${card.id}`); } catch (e) { /* private mode */ }
    if (open === null) return;
    card.classList.toggle('collapsed', open !== '1');
    card.querySelector('.card-header')?.setAttribute('aria-expanded', open === '1' ? 'true' : 'false');
  });
}

function renderToolbarButtons(buttons) {
  toolbarButtons = buttons;
  const listEl = document.getElementById('toolbar-buttons-list');
  if (!listEl) return;
  restoreCardStates();
  const sum = document.getElementById('toolbar-buttons-sum');
  if (sum) sum.textContent = `— ${toolbarButtons.filter(b => b.enabled).length} of ${toolbarButtons.length} shown`;

  listEl.innerHTML = toolbarButtons.map((btn, i) => `
    <div class="home-row-item" data-toolbar-idx="${i}" style="padding:8px 12px;border-radius:6px;margin-bottom:0">
      <span class="row-grip" aria-label="Drag to reorder" title="Drag to reorder">⠿</span>
      <span style="display:flex;align-items:center;color:var(--text2);flex-shrink:0">${TOOLBAR_ICONS[btn.id] || ''}</span>
      <span class="row-name">${TOOLBAR_LABELS[btn.id] || btn.id}</span>
      <label style="position:relative;display:inline-block;width:36px;height:20px;flex-shrink:0;margin-left:auto">
        <input type="checkbox" ${btn.enabled ? 'checked' : ''} aria-label="Show the ${escapeAttr(TOOLBAR_LABELS[btn.id] || btn.id)} button" onchange="toggleToolbarButton(${i}, this.checked)" style="opacity:0;width:0;height:0">
        <span style="position:absolute;cursor:pointer;top:0;left:0;right:0;bottom:0;background:${btn.enabled ? 'var(--accent)' : 'var(--bg3)'};border-radius:10px;transition:.2s"></span>
        <span style="position:absolute;height:14px;width:14px;left:${btn.enabled ? '19px' : '3px'};bottom:3px;background:white;border-radius:50%;transition:.2s"></span>
      </label>
    </div>
  `).join('');

  makeSortable(listEl, '.home-row-item', (from, to) => {
    const item = toolbarButtons.splice(from, 1)[0];
    toolbarButtons.splice(to, 0, item);
    renderToolbarButtons(toolbarButtons);
    saveToolbarConfig();
  });
}

function toggleToolbarButton(idx, enabled) {
  toolbarButtons[idx].enabled = enabled;
  renderToolbarButtons(toolbarButtons);
  saveToolbarConfig();
}

async function saveToolbarConfig() {
  try {
    const r = await api('/api/smartlists/toolbar', {
      method: 'POST',
      body: { buttons: toolbarButtons },
    });
    if (r.success) pushHomeConfig(false);
    else toast(r.message || 'Failed to save toolbar', 'error');
  } catch (e) {
    toast('Failed to save toolbar config', 'error');
  }
}

function renderHomeRows() {
  const listEl = document.getElementById('home-rows-list');
  if (!homeRows.length) {
    listEl.innerHTML = '<div class="empty-state" style="padding:24px"><p>No rows</p></div>';
    return;
  }

  listEl.innerHTML = homeRows.map((row, i) => {
    const key = rowKey(row);
    const isBuiltin = row.type === 'builtin';
    // Every row is Tentacle's (no Jellyfin home sections since 2026-10-26).
    // On Now draws its own square channel cards: no shape or limit to pick.
    const ownCards = isBuiltin && row.section_id === 'onnow';
    const shape = row.shape || (row.section_id === 'resumevideo' ? 'wide' : 'poster');
    const nextUpToggle = isBuiltin && row.section_id === 'resumevideo' ? `
      <label onclick="event.stopPropagation()" onmousedown="event.stopPropagation()"
        style="display:inline-flex;align-items:center;gap:4px;font-size:11px;color:var(--text2);cursor:pointer;white-space:nowrap"
        title="The next episode of shows you're watching joins this row. Off: Next Up can be added as a row of its own">
        <input type="checkbox" ${homeIncludeNextUp ? 'checked' : ''} onchange="saveMergeContinueWatching(this.checked)"
          aria-label="Include next episodes" style="margin:0;accent-color:var(--accent)">Next episodes</label>` : '';
    const maxItemsInput = ownCards ? '' : `
      <input type="number" min="5" max="30" value="${Math.min(row.max_items || 20, 30)}"
        onclick="event.stopPropagation()" onmousedown="event.stopPropagation()"
        onchange="saveRowMaxItemsByKey('${escapeJS(key)}', this.value)"
        style="width:52px;padding:3px 4px;font-size:11px;text-align:center;background:var(--bg1);border:1px solid var(--border);border-radius:4px;color:var(--text);cursor:text"
        title="Max items in this row" aria-label="Most items in ${escapeAttr(row.display_name)}">`;
    // Card shape. Some content has no portrait artwork — a YouTube thumbnail
    // in a poster slot is cropped to a strip of its middle — so each row picks.
    const shapeSelect = ownCards ? '' : `
      <select onclick="event.stopPropagation()" onmousedown="event.stopPropagation()"
        onchange="saveRowShapeByKey('${escapeJS(key)}', this.value)"
        style="padding:3px 4px;font-size:11px;background:var(--bg1);border:1px solid var(--border);border-radius:4px;color:var(--text);cursor:pointer"
        title="Card shape for this row" aria-label="Card shape for ${escapeAttr(row.display_name)}">
        <option value="poster" ${shape !== 'wide' ? 'selected' : ''}>Poster</option>
        <option value="wide" ${shape === 'wide' ? 'selected' : ''}>Wide</option>
      </select>`;
    return `
    <div class="home-row-item" data-idx="${i}">
      <span style="color:var(--text3);font-size:11px;width:20px;text-align:center;flex-shrink:0">${i + 1}</span>
      <span class="row-grip" role="button" tabindex="0" aria-label="Move ${escapeAttr(row.display_name)}: arrow up or down" title="Drag to reorder, or use the arrow keys">&#x2630;</span>
      <span class="row-name">${escapeAttr(row.display_name)}</span>
      <div class="row-controls">
        ${nextUpToggle}
        ${shapeSelect}
        ${maxItemsInput}
        <button onclick="event.stopPropagation();removeHomeRowByKey('${escapeJS(key)}')"
          style="background:none;border:none;color:var(--text3);cursor:pointer;font-size:14px;padding:6px 8px;border-radius:4px"
          onmouseover="this.style.color='var(--red)'" onmouseout="this.style.color='var(--text3)'"
          title="Remove row" aria-label="Remove ${escapeAttr(row.display_name)}">&#10005;</button>
      </div>
    </div>`;
  }).join('');

  makeSortable(listEl, '.home-row-item', reorderHomeRows);
}

async function reorderHomeRows(fromIdx, toIdx) {
  if (fromIdx === toIdx) return;
  const moved = homeRows.splice(fromIdx, 1)[0];
  homeRows.splice(toIdx, 0, moved);
  for (let i = 0; i < homeRows.length; i++) homeRows[i].order = i + 1;
  renderHomeRows();
  try {
    await api(homeUrl('/api/smartlists/reorder'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ order: homeRows.map(r => rowKey(r)) }),
    });
    pushHomeConfig();
  } catch (err) {
    toast('The new order was not saved: ' + err.message, 'error');
    loadHomeScreen();   // back to the order that is saved
  }
}

async function updateHeroPick() {
  const heroSelect = document.getElementById('home-hero-select');
  try {
    const r = await api(homeUrl('/api/smartlists/hero'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playlist_id: heroSelect.value }),
    });
    if (r.success) { pushHomeConfig(); return; }
    toast(r.message || 'Failed to update hero', 'error');
  } catch (e) {
    toast('Failed to save hero: ' + e.message, 'error');
  }
  loadHomeScreen();   // back to the pick that is saved
}

async function updateHeroSort() {
  const el = document.getElementById('home-hero-sort');
  const [sortBy, dir] = el.value.split('_');
  const sortOrder = dir === 'asc' ? 'Ascending' : 'Descending';
  const requireLogo = document.getElementById('home-hero-require-logo')?.checked ?? true;
  const requireTrailer = document.getElementById('home-hero-require-trailer')?.checked ?? false;
  const trailerAudio = document.getElementById('home-hero-trailer-audio')?.checked ?? false;
  const itemCount = parseInt(document.getElementById('home-hero-item-count')?.value) || 10;
  try {
    const r = await api(homeUrl('/api/smartlists/hero-sort'), {
      method: 'POST',
      body: { sort_by: sortBy, sort_order: sortOrder, require_logo: requireLogo, require_trailer: requireTrailer, trailer_audio: trailerAudio, item_count: itemCount },
    });
    if (r.success) { pushHomeConfig(); return; }
    toast(r.message || 'Failed', 'error');
  } catch (e) {
    toast('Failed: ' + e.message, 'error');
  }
  loadHomeScreen();   // back to what is saved
}

async function pushHomeConfig(layout = true) {
  if (homeScope === 'default') {
    toast('Saved — everyone on the default home sees it in a moment');
    return;
  }
  if (layout) homeChangedByMe();
  try {
    const r = await api('/api/smartlists/notify', { method: 'POST' });
    if (r.notified) {
      toast('Jellyfin notified — home screen will update shortly');
    } else {
      toast('Saved but Jellyfin plugin didn\'t respond — ' + (r.error || 'check plugin is installed'), 'warning');
    }
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function saveRowMaxItems(playlistId, val) {
  const v = Math.max(5, Math.min(100, parseInt(val) || 20));
  try {
    await api(homeUrl('/api/smartlists/row-max-items'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playlist_id: playlistId, max_items: v }),
    });
    const row = homeRows.find(r => r.playlist_id === playlistId);
    if (row) row.max_items = v;
    toast(`Row limit set to ${v}`);
  } catch (e) {
    toast('Failed to save: ' + e.message, 'error');
  }
}

async function saveRowMaxItemsByKey(key, val) {
  const v = Math.max(5, Math.min(30, parseInt(val) || 20));
  try {
    await api(homeUrl('/api/smartlists/row-max-items'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ row_key: key, max_items: v }),
    });
    const row = homeRows.find(r => rowKey(r) === key);
    if (row) row.max_items = v;
    homeChangedByMe();
    toast(`Row limit set to ${v}`);
  } catch (e) {
    toast('Failed to save: ' + e.message, 'error');
  }
}

async function saveRowShapeByKey(key, shape) {
  try {
    const resp = await api(homeUrl('/api/smartlists/row-shape'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ row_key: key, shape }),
    });
    const row = homeRows.find(r => rowKey(r) === key);
    if (row) row.shape = shape;
    homeChangedByMe();
    if (resp.notified === false) {
      // Saved, but clients that rely on the plugin broadcast (Android TV) won't see it.
      toast('Saved, but the Jellyfin plugin was not notified — ' + (resp.error || 'check the plugin is installed')
        + '. Android TV will not update until this is fixed.', 'warning', 8000);
    } else {
      toast(shape === 'wide' ? 'Row now uses wide cards' : 'Row now uses poster cards');
    }
  } catch (e) {
    toast('Failed to save: ' + e.message, 'error');
  }
}

// ── HOME ROW MANAGEMENT ──────────────────────────────────────────────────

async function showAddHomeRow() {
  const wrapper = document.getElementById('add-row-inline');
  const select = document.getElementById('add-row-select');
  wrapper.style.display = '';

  try {
    const [playlistData, builtinData] = await Promise.all([
      api(homeUrl('/api/smartlists/available-playlists')),
      api(homeUrl('/api/smartlists/builtin-sections')),
    ]);
    const playlists = playlistData.playlists || [];
    const builtins = builtinData.sections || [];

    select.innerHTML = '<option value="">Select a row to add...</option>';
    if (builtins.length) {
      select.innerHTML += '<optgroup label="Tentacle rows">';
      for (const s of builtins) {
        select.innerHTML += `<option value="builtin:${s.section_id}">${escapeAttr(s.display_name)}</option>`;
      }
      select.innerHTML += '</optgroup>';
    }
    const youtube = playlists.filter(p => p.is_youtube);
    const others = playlists.filter(p => !p.is_youtube);
    if (youtube.length) {
      select.innerHTML += '<optgroup label="YouTube Channels">';
      for (const p of youtube) {
        select.innerHTML += `<option value="playlist:${escapeAttr(p.playlist_id)}">${escapeAttr(p.name)}</option>`;
      }
      select.innerHTML += '</optgroup>';
    }
    if (others.length) {
      select.innerHTML += '<optgroup label="Tentacle Playlists">';
      for (const p of others) {
        select.innerHTML += `<option value="playlist:${escapeAttr(p.playlist_id)}">${escapeAttr(p.name)}</option>`;
      }
      select.innerHTML += '</optgroup>';
    }
    if (!playlists.length && !builtins.length) {
      select.innerHTML = '<option value="">All rows already added</option>';
    }
  } catch (e) {
    select.innerHTML = '<option value="">Failed to load options</option>';
  }
}

function hideAddHomeRow() {
  document.getElementById('add-row-inline').style.display = 'none';
}

async function confirmAddHomeRow() {
  const select = document.getElementById('add-row-select');
  const val = select.value;
  if (!val) { toast('Select a row first', 'error'); return; }

  const body = {};
  if (val.startsWith('builtin:')) {
    body.section_id = val.replace('builtin:', '');
  } else if (val.startsWith('playlist:')) {
    body.playlist_id = val.replace('playlist:', '');
  } else {
    body.playlist_id = val;  // backwards compat
  }

  try {
    const r = await api(homeUrl('/api/smartlists/add-row'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (r.success) {
      toast(body.section_id === 'my_downloads'
        ? 'My Downloads added: what you download shows here once it’s ready to watch'
        : 'Row added');
      hideAddHomeRow();
      loadHomeScreen();
      pushHomeConfig();
    } else {
      toast(r.message || 'Failed to add row', 'error');
    }
  } catch (e) {
    toast('Failed to add row: ' + e.message, 'error');
  }
}

async function removeHomeRow(playlistId) {
  try {
    const r = await api(homeUrl('/api/smartlists/remove-row'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playlist_id: playlistId }),
    });
    if (r.success) {
      toast('Row removed');
      loadHomeScreen();
      pushHomeConfig();
    } else {
      toast(r.message || 'Failed to remove row', 'error');
    }
  } catch (e) {
    toast('Failed to remove row: ' + e.message, 'error');
  }
}

async function removeHomeRowByKey(key) {
  try {
    const r = await api(homeUrl('/api/smartlists/remove-row'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ row_key: key }),
    });
    if (r.success) {
      toast('Row removed');
      loadHomeScreen();
      pushHomeConfig();
    } else {
      toast(r.message || 'Failed to remove row', 'error');
    }
  } catch (e) {
    toast('Failed to remove row: ' + e.message, 'error');
  }
}

// ── TAG RULES ─────────────────────────────────────────────────────────────
const RULE_FIELDS = [
  { value: 'genre', label: 'Genre', operators: ['contains'] },
  { value: 'rating', label: 'IMDb rating', operators: ['greater_than', 'less_than'] },
  { value: 'year', label: 'Year', operators: ['equals', 'greater_than', 'less_than'] },
  { value: 'source', label: 'Provider', operators: ['equals'] },
  { value: 'list', label: 'Imported List', operators: ['equals'] },
  { value: 'runtime', label: 'Runtime (min)', operators: ['greater_than', 'less_than'] },
  { value: 'downloaded', label: 'Downloaded', operators: ['equals'] },
];

const OP_LABELS = { contains: 'contains', equals: 'equals', greater_than: '>', less_than: '<' };

const _LOCKED_SORT_PLAYLISTS = ['Recently Added Movies', 'Recently Added TV'];

function _sortDropdown(name) {
  // Built-in playlists with forced sort show a locked label instead of a dropdown
  if (_LOCKED_SORT_PLAYLISTS.includes(name)) {
    return `<span style="font-size:11px;padding:3px 8px;background:var(--bg2);color:var(--text3);border:1px solid var(--border);border-radius:4px;white-space:nowrap"
      title="Sort is locked for this playlist">Recently Added</span>`;
  }
  const info = _smartlistSortCache[name] || { sort_by: 'releasedate', sort_order: 'Descending' };
  const val = info.sort_by + '_' + (info.sort_order === 'Ascending' ? 'asc' : 'desc');
  const opts = [
    ['releasedate_desc', 'Newest First'],
    ['releasedate_asc', 'Oldest First'],
    ['name_asc', 'A \u2192 Z'],
    ['name_desc', 'Z \u2192 A'],
    ['communityrating_desc', 'Top Rated'],
    ['datecreated_desc', 'Recently Added'],
    ['random_asc', 'Random'],
  ];
  return `<select onchange="setPlaylistSort('${escapeJS(name)}', this.value)"
    style="font-size:11px;padding:3px 8px;background:var(--bg2);color:var(--text2);border:1px solid var(--border);border-radius:4px;cursor:pointer"
    title="Sort order">${opts.map(([v, l]) => `<option value="${v}"${v === val ? ' selected' : ''}>${l}</option>`).join('')}</select>`;
}

async function loadTagRules() {
  const el = document.getElementById('tag-rules-list');
  try {
    const rules = await api('/api/tags/rules');
    _tagRulesCache = rules;
    if (!rules.length) {
      el.innerHTML = `<div class="empty-state" style="padding:32px">
        <div class="empty-icon" style="font-size:24px">&#9881;</div>
        <p style="margin-bottom:12px">No custom playlists yet</p>
        <button class="btn btn-primary btn-sm" onclick="showAddTagRule()">Create Playlist</button>
      </div>`;
      return;
    }

    const typeLabels = { both: 'Movies & Series', movies: 'Movies', series: 'Series' };

    el.innerHTML = rules.map(rule => {
      const condStr = (rule.conditions || []).map(c => {
        const fld = RULE_FIELDS.find(f => f.value === c.field);
        let display = `${fld ? fld.label : c.field} ${OP_LABELS[c.operator] || c.operator} ${c.value}`;
        if (c.field === 'downloaded') display = c.value === 'yes' ? 'Downloaded (Radarr)' : 'VOD only';
        else if (c.field === 'list') display = `List: ${c.value}`;
        else if (c.field === 'source') display = `Provider: ${c.value}`;
        return `<span class="badge badge-gray">${escapeAttr(display)}</span>`;
      }).join(' ');

      return `
        <div class="list-item">
          <div class="list-info" style="flex:1">
            <div class="list-name">${escapeAttr(rule.name)}</div>
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px">
              <span class="badge badge-accent">${typeLabels[rule.apply_to] || rule.apply_to}</span>
              ${condStr}
            </div>
            <div class="list-meta" style="margin-top:4px">${rule.active ? '<span style="color:var(--green)">Active</span>' : '<span style="color:var(--text3)">Inactive</span>'}</div>
          </div>
          <div class="list-actions" style="display:flex;gap:6px;align-items:center">
            ${_sortDropdown(rule.output_tag)}
            <div class="dot ${rule.active ? 'dot-green' : 'dot-gray'}"></div>
            <button class="btn btn-secondary btn-sm" onclick="editTagRule(${rule.id})">Edit</button>
            <button class="btn btn-danger btn-sm" onclick="deleteTagRule(${rule.id})">&#10005;</button>
          </div>
        </div>`;
    }).join('');
  } catch (e) {
    el.innerHTML = _loadFailed('Your playlists could not be loaded.', 'loadTagRules()');
  }
}

let _tagRulesCache = [];
let _conditionOptions = null;
let _matchCountTimer = null;

async function _ensureConditionOptions() {
  if (!_conditionOptions) {
    try { _conditionOptions = await api('/api/tags/condition-options'); }
    catch (_) { _conditionOptions = { sources: [], lists: [], genres: [] }; }
  }
  return _conditionOptions;
}

function _renderGenreChips(selected = []) {
  const container = document.getElementById('tr-genre-chips');
  if (!container) return;
  const genres = _conditionOptions?.genres || [];
  const selSet = new Set(selected.map(s => s.toLowerCase()));
  container.innerHTML = genres.map(g => {
    const sel = selSet.has(g.toLowerCase()) ? ' selected' : '';
    return `<span class="genre-chip${sel}" data-genre="${escapeAttr(g)}" onclick="toggleGenreChip(this)">${escapeAttr(g)}</span>`;
  }).join('');
  if (!genres.length) {
    container.innerHTML = '<span style="font-size:12px;color:var(--text3)">No genres found</span>';
  }
}

function toggleGenreChip(el) {
  el.classList.toggle('selected');
  // Show AND/OR toggle when 2+ genres selected
  const count = document.querySelectorAll('#tr-genre-chips .genre-chip.selected').length;
  const logicEl = document.getElementById('tr-genre-logic');
  if (logicEl) logicEl.style.display = count >= 2 ? '' : 'none';
  _scheduleMatchCount();
}

function _getSelectedGenres() {
  return Array.from(document.querySelectorAll('#tr-genre-chips .genre-chip.selected'))
    .map(el => el.dataset.genre);
}

function _scheduleMatchCount() {
  clearTimeout(_matchCountTimer);
  _matchCountTimer = setTimeout(_updateMatchCount, 400);
}

async function _updateMatchCount() {
  const el = document.getElementById('tr-match-count');
  if (!el || document.getElementById('tr-simple-filters').style.display === 'none') {
    if (el) el.style.display = 'none';
    return;
  }
  const conditions = _buildFriendlyConditions();
  if (!conditions.length) { el.style.display = 'none'; return; }
  const apply_to = document.getElementById('tr-apply-to').value;
  try {
    const r = await api('/api/smartlists/preview-count', { method: 'POST', body: { apply_to, conditions } });
    if (r.count === -1) {
      el.innerHTML = 'Preview not available for these filters';
      el.style.display = '';
    } else {
      el.innerHTML = `<span class="count-num">${r.count}</span> item${r.count !== 1 ? 's' : ''} match`;
      el.style.display = '';
    }
  } catch { el.style.display = 'none'; }
}

function _buildFriendlyConditions() {
  const conditions = [];
  const contentSource = document.querySelector('input[name="tr-content-source"]:checked')?.value || 'all';
  if (contentSource === 'source') {
    const src = document.getElementById('tr-source-pick').value;
    if (src) conditions.push({ field: 'source', operator: 'equals', value: src });
  } else if (contentSource === 'list') {
    const lst = document.getElementById('tr-list-pick').value;
    if (lst) conditions.push({ field: 'list', operator: 'equals', value: lst });
  } else if (contentSource === 'downloaded') {
    conditions.push({ field: 'downloaded', operator: 'equals', value: 'yes' });
  }
  const genres = _getSelectedGenres();
  const genreLogic = (genres.length >= 2 && document.getElementById('tr-genre-logic')?.value) || 'and';
  for (const g of genres) {
    conditions.push({ field: 'genre', operator: 'contains', value: g, genre_logic: genreLogic });
  }
  const rating = document.getElementById('tr-filter-rating').value.trim();
  if (rating) conditions.push({ field: 'rating', operator: 'greater_than', value: rating });
  const year = document.getElementById('tr-filter-year').value.trim();
  if (year) conditions.push({ field: 'year', operator: 'greater_than', value: year });
  return conditions;
}

async function showAddTagRule() {
  document.getElementById('tag-rule-modal-title').textContent = 'Create Playlist';
  document.getElementById('edit-rule-id').value = '';
  document.getElementById('tr-name').value = '';
  document.getElementById('tr-tag').value = '';
  document.getElementById('tr-tag').dataset.manualEdit = '';
  document.getElementById('tr-apply-to').value = 'both';
  document.getElementById('tr-active').checked = true;
  document.getElementById('tr-conditions').innerHTML = '';

  // Reset friendly builder
  const radios = document.querySelectorAll('input[name="tr-content-source"]');
  for (const r of radios) r.checked = r.value === 'all';
  document.getElementById('tr-source-pick').style.display = 'none';
  document.getElementById('tr-list-pick').style.display = 'none';
  document.getElementById('tr-filter-rating').value = '';
  document.getElementById('tr-filter-year').value = '';
  const glEl = document.getElementById('tr-genre-logic');
  if (glEl) { glEl.value = 'and'; glEl.style.display = 'none'; }
  document.getElementById('tr-source-section').style.display = '';
  document.getElementById('tr-simple-filters').style.display = '';
  document.getElementById('tr-advanced-section').style.display = 'none';
  document.getElementById('tr-advanced-label').textContent = 'Show advanced filters';
  document.getElementById('tr-match-count').style.display = 'none';

  // Populate source/list dropdowns + genre chips
  await _ensureConditionOptions();
  const srcPick = document.getElementById('tr-source-pick');
  srcPick.innerHTML = '<option value="">Select...</option>' +
    (_conditionOptions?.sources || []).map(s => `<option value="${escapeAttr(s)}">${escapeAttr(s)}</option>`).join('');
  const listPick = document.getElementById('tr-list-pick');
  listPick.innerHTML = '<option value="">Select...</option>' +
    (_conditionOptions?.lists || []).map(l => `<option value="${escapeAttr(l.tag)}">${escapeAttr(l.name)}</option>`).join('');
  _renderGenreChips([]);

  showModal('modal-tag-rule');
}

function onContentSourceChange() {
  const selected = document.querySelector('input[name="tr-content-source"]:checked')?.value || 'all';
  document.getElementById('tr-source-pick').style.display = selected === 'source' ? '' : 'none';
  document.getElementById('tr-list-pick').style.display = selected === 'list' ? '' : 'none';
  _scheduleMatchCount();
}

function toggleAdvancedFilters() {
  const section = document.getElementById('tr-advanced-section');
  const label = document.getElementById('tr-advanced-label');
  const sourceSection = document.getElementById('tr-source-section');
  const simpleFilters = document.getElementById('tr-simple-filters');
  if (section.style.display === 'none') {
    section.style.display = '';
    sourceSection.style.display = 'none';
    simpleFilters.style.display = 'none';
    label.textContent = 'Use simple builder';
    if (!document.getElementById('tr-conditions').children.length) {
      addRuleCondition();
    }
  } else {
    section.style.display = 'none';
    sourceSection.style.display = '';
    simpleFilters.style.display = '';
    label.textContent = 'Show advanced filters';
  }
}

function onCollectionNameInput() {
  const name = document.getElementById('tr-name').value;
  const tagEl = document.getElementById('tr-tag');
  if (!tagEl.dataset.manualEdit) {
    tagEl.value = name.trim();
  }
}

async function editTagRule(id) {
  if (!_tagRulesCache.length) _tagRulesCache = await api('/api/tags/rules');
  const rule = _tagRulesCache.find(r => r.id === id);
  if (!rule) { toast('Rule not found', 'error'); return; }

  document.getElementById('tag-rule-modal-title').textContent = 'Edit Playlist';
  document.getElementById('edit-rule-id').value = id;
  document.getElementById('tr-name').value = rule.name;
  document.getElementById('tr-tag').value = rule.output_tag;
  document.getElementById('tr-tag').dataset.manualEdit = rule.output_tag !== rule.name ? 'true' : '';
  document.getElementById('tr-apply-to').value = rule.apply_to;
  document.getElementById('tr-active').checked = rule.active;

  // Always populate advanced mode conditions
  const condEl = document.getElementById('tr-conditions');
  condEl.innerHTML = '';
  for (const cond of (rule.conditions || [])) addRuleCondition(cond.field, cond.operator, cond.value);

  await _ensureConditionOptions();

  // Check if conditions can be shown in friendly mode
  const conds = rule.conditions || [];
  const canUseFriendly = conds.every(c => ['genre', 'rating', 'year', 'source', 'list', 'downloaded'].includes(c.field));

  if (canUseFriendly) {
    // Populate friendly builder from conditions
    const radios = document.querySelectorAll('input[name="tr-content-source"]');
    const srcCond = conds.find(c => c.field === 'source');
    const listCond = conds.find(c => c.field === 'list');
    const dlCond = conds.find(c => c.field === 'downloaded');
    for (const r of radios) {
      r.checked = srcCond ? r.value === 'source' : listCond ? r.value === 'list' : dlCond ? r.value === 'downloaded' : r.value === 'all';
    }
    const srcPick = document.getElementById('tr-source-pick');
    srcPick.innerHTML = '<option value="">Select...</option>' +
      (_conditionOptions?.sources || []).map(s => `<option value="${escapeAttr(s)}">${escapeAttr(s)}</option>`).join('');
    if (srcCond) { srcPick.value = srcCond.value; srcPick.style.display = ''; }
    else srcPick.style.display = 'none';
    const listPick = document.getElementById('tr-list-pick');
    listPick.innerHTML = '<option value="">Select...</option>' +
      (_conditionOptions?.lists || []).map(l => `<option value="${escapeAttr(l.tag)}">${escapeAttr(l.name)}</option>`).join('');
    if (listCond) { listPick.value = listCond.value; listPick.style.display = ''; }
    else listPick.style.display = 'none';

    const selectedGenres = conds.filter(c => c.field === 'genre').map(c => c.value);
    _renderGenreChips(selectedGenres);

    // Restore AND/OR genre logic
    const genreLogicVal = conds.find(c => c.field === 'genre' && c.genre_logic)?.genre_logic || 'and';
    const glEl = document.getElementById('tr-genre-logic');
    if (glEl) { glEl.value = genreLogicVal; glEl.style.display = selectedGenres.length >= 2 ? '' : 'none'; }

    const ratingCond = conds.find(c => c.field === 'rating');
    document.getElementById('tr-filter-rating').value = ratingCond ? ratingCond.value : '';
    const yearCond = conds.find(c => c.field === 'year');
    document.getElementById('tr-filter-year').value = yearCond ? yearCond.value : '';

    document.getElementById('tr-source-section').style.display = '';
    document.getElementById('tr-simple-filters').style.display = '';
    document.getElementById('tr-advanced-section').style.display = 'none';
    document.getElementById('tr-advanced-label').textContent = 'Show advanced filters';
    _scheduleMatchCount();
  } else {
    // Complex conditions — use advanced mode
    document.getElementById('tr-source-section').style.display = 'none';
    document.getElementById('tr-simple-filters').style.display = 'none';
    document.getElementById('tr-advanced-section').style.display = '';
    document.getElementById('tr-advanced-label').textContent = 'Use simple builder';
  }
  document.getElementById('tr-match-count').style.display = 'none';

  showModal('modal-tag-rule');
}

async function addRuleCondition(field = 'genre', operator = 'contains', value = '') {
  await _ensureConditionOptions();
  const el = document.getElementById('tr-conditions');
  const fieldOpts = RULE_FIELDS.map(f =>
    `<option value="${f.value}" ${f.value === field ? 'selected' : ''}>${f.label}</option>`
  ).join('');

  const row = document.createElement('div');
  row.className = 'form-row';
  row.style.marginBottom = '8px';
  row.style.alignItems = 'center';
  row.innerHTML = `
    <select class="form-input" style="flex:1" aria-label="Filter on" onchange="updateCondOps(this)" data-cond-field>${fieldOpts}</select>
    <select class="form-input" style="flex:1" aria-label="Condition" data-cond-op></select>
    <div data-cond-val-wrap style="flex:1"></div>
    <button class="btn btn-danger btn-sm" onclick="this.parentElement.remove()" style="flex-shrink:0;padding:4px 8px">&#10005;</button>`;
  el.appendChild(row);

  const fieldDef = RULE_FIELDS.find(f => f.value === field);
  const opSel = row.querySelector('[data-cond-op]');
  opSel.innerHTML = (fieldDef ? fieldDef.operators : ['equals']).map(op =>
    `<option value="${op}" ${op === operator ? 'selected' : ''}>${OP_LABELS[op] || op}</option>`
  ).join('');

  _renderCondValueInput(row, field, value);
}

function _renderCondValueInput(row, field, value) {
  const wrap = row.querySelector('[data-cond-val-wrap]');
  if (field === 'source') {
    const opts = (_conditionOptions?.sources || []).map(s =>
      `<option value="${escapeAttr(s)}" ${s === value ? 'selected' : ''}>${escapeAttr(s)}</option>`
    ).join('');
    wrap.innerHTML = `<select class="form-input" aria-label="Value" data-cond-val><option value="">Select source...</option>${opts}</select>`;
  } else if (field === 'list') {
    const opts = (_conditionOptions?.lists || []).map(l =>
      `<option value="${escapeAttr(l.tag)}" ${l.tag === value ? 'selected' : ''}>${escapeAttr(l.name)}</option>`
    ).join('');
    wrap.innerHTML = `<select class="form-input" aria-label="Value" data-cond-val><option value="">Select list...</option>${opts}</select>`;
  } else if (field === 'downloaded') {
    wrap.innerHTML = `<select class="form-input" aria-label="Value" data-cond-val>
      <option value="yes" ${value === 'yes' || !value ? 'selected' : ''}>Yes (Radarr)</option>
      <option value="no" ${value === 'no' ? 'selected' : ''}>No (VOD only)</option>
    </select>`;
  } else {
    wrap.innerHTML = `<input class="form-input" aria-label="Value" placeholder="Value" value="${escapeAttr(value)}" data-cond-val>`;
  }
}

function updateCondOps(fieldSelect) {
  const row = fieldSelect.parentElement;
  const opSel = row.querySelector('[data-cond-op]');
  const field = fieldSelect.value;
  const fieldDef = RULE_FIELDS.find(f => f.value === field);
  opSel.innerHTML = (fieldDef ? fieldDef.operators : ['equals']).map(op =>
    `<option value="${op}">${OP_LABELS[op] || op}</option>`
  ).join('');
  _renderCondValueInput(row, field, '');
}

async function saveTagRule() {
  const ruleId = document.getElementById('edit-rule-id').value;
  const name = document.getElementById('tr-name').value.trim();
  let output_tag = document.getElementById('tr-tag').value.trim();
  const apply_to = document.getElementById('tr-apply-to').value;
  const active = document.getElementById('tr-active').checked;

  if (!output_tag && name) output_tag = name;
  if (!name || !output_tag) { toast('Playlist name is required', 'error'); return; }

  const isAdvanced = document.getElementById('tr-advanced-section').style.display !== 'none';
  const conditions = [];

  if (isAdvanced) {
    // Read from raw condition builder
    const condRows = document.getElementById('tr-conditions').children;
    for (const row of condRows) {
      const field = row.querySelector('[data-cond-field]').value;
      const operator = row.querySelector('[data-cond-op]').value;
      const value = row.querySelector('[data-cond-val]').value.trim();
      if (!value) { toast('All condition values are required', 'error'); return; }
      conditions.push({ field, operator, value });
    }
  } else {
    // Build from friendly builder
    conditions.push(..._buildFriendlyConditions());
  }

  if (!conditions.length) { toast('At least one filter is required', 'error'); return; }

  try {
    const saved = await saveOnce('rule', () => api(ruleId ? `/api/tags/rules/${ruleId}` : '/api/tags/rules',
      { method: ruleId ? 'PUT' : 'POST', body: { name, output_tag, apply_to, active, conditions } }));
    if (!saved) return;
    _tagRulesCache = [];
    closeModal('modal-tag-rule');
    // Fast sync: only this one playlist (not all 20+)
    const r = await api('/api/smartlists/sync-one', { method: 'POST', body: { name, output_tag, apply_to, conditions } });
    loadTagRules();
    loadAutoPlaylists();
    if (typeof loadHomeScreen === 'function') loadHomeScreen();
    if (r.item_count !== undefined) {
      toast(`${r.is_new ? 'Created' : 'Updated'}: ${name} — ${r.item_count} items`);
    } else {
      toast(r.error || 'Sync failed', 'error');
    }
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function deleteTagRule(id) {
  if (!confirm('Delete this playlist?')) return;
  try {
    await api(`/api/tags/rules/${id}`, { method: 'DELETE' });
    toast('Playlist deleted');
    _tagRulesCache = [];
    loadTagRules();
    loadAutoPlaylists();
    if (typeof loadHomeScreen === 'function') loadHomeScreen();
  } catch (e) {
    toast(e.message, 'error');
  }
}

// ── FOLLOWING TAB ─────────────────────────────────────────────────────────
async function loadFollowing() {
  const grid = document.getElementById('following-grid');
  const empty = document.getElementById('following-empty');
  grid.innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';
  empty.style.display = 'none';
  try {
    const items = await api('/api/library/following');
    if (!items.length) {
      grid.innerHTML = '';
      empty.style.display = '';
      return;
    }
    grid.innerHTML = items.map(item => renderLibCard(item)).join('');
    // Update badge
    const badge = document.getElementById('lib-follow-badge');
    if (badge) { badge.textContent = items.length; badge.style.display = ''; }
  } catch (e) {
    grid.innerHTML = _loadFailed('The shows you follow could not be loaded.', 'loadFollowing()');
  }
}

// ── DUPLICATES PAGE ───────────────────────────────────────────────────────
async function loadDuplicates() {
  loadDupRule();
  try {
    const data = await api('/api/duplicates');
    pages.dup.items = data.duplicates;
    renderDupStats(data);
    renderDupList();
  } catch (e) {
    document.getElementById('dup-list').innerHTML = '<div class="empty-state"><p>Failed to load duplicates</p></div>';
  }
}

function renderDupStats(data) {
  // One line in the card's title instead of three big tiles
  const el = document.getElementById('dup-stats');
  if (!el) return;
  el.textContent = data.total ? `(${data.pending || 0} to decide, ${data.resolved || 0} done)` : '';
}

function showAllDuplicates() {
  pages.dup.showAll = true;
  renderDupList();
}

function setDupFilter(filter, btn) {
  pages.dup.filter = filter;
  document.querySelectorAll('[data-dupfilter]').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  renderDupList();
}

function renderDupList() {
  const el = document.getElementById('dup-list');
  const filter = pages.dup.filter;
  let items = pages.dup.items;

  if (filter === 'pending') items = items.filter(d => d.resolution === 'pending');
  else if (filter === 'resolved') items = items.filter(d => d.resolution !== 'pending');

  if (!items.length) {
    el.innerHTML = `<div class="empty-state" style="padding:40px">
      <div class="empty-icon" style="font-size:24px">⊕</div>
      <p>${filter === 'pending' ? 'No pending duplicates — your library is clean!' : 'No resolved duplicates yet'}</p>
    </div>`;
    return;
  }

  // Health shows a few at a time; the rest one click away
  const total = items.length;
  if (!pages.dup.showAll) items = items.slice(0, 5);
  el.innerHTML = items.map(dup => {
    const sources = dup.sources || [];
    // A series' downloaded copy comes from Sonarr, not Radarr.
    const hasRadarr = sources.some(s => s.source === 'radarr' || s.source === 'sonarr');
    const hasVod = sources.some(s => s.source.startsWith('provider_'));
    const sourceCards = sources.map(s => {
      const isRadarr = s.source === 'radarr' || s.source === 'sonarr';
      const sourceLabel = isRadarr ? `Downloaded (${s.source === 'sonarr' ? 'Sonarr' : 'Radarr'})` :
        s.source.startsWith('provider_') ? 'VOD (Streamed)' : s.source;
      const icon = isRadarr ? '&#11015;' : '&#128225;';
      const color = isRadarr ? 'var(--green)' : 'var(--amber)';
      return `
        <div class="dup-source-card" style="border-left:3px solid ${color}">
          <div style="font-size:12px;font-weight:500;margin-bottom:4px">${icon} ${sourceLabel}</div>
          <div style="font-size:11px;color:var(--text3);font-family:'DM Mono',monospace;word-break:break-all">${escapeAttr(s.path || '(path not recorded)')}</div>
        </div>`;
    }).join('');

    const title = dup.title || `TMDB #${dup.tmdb_id}`;
    const poster = dup.poster_path ? `https://image.tmdb.org/t/p/w92${dup.poster_path}` : '';
    const resLabel = { keep_radarr: 'Kept Downloaded', keep_vod: 'Kept VOD', keep_both: 'Kept Both' };

    return `
      <div class="dup-row" style="display:flex;gap:16px;align-items:flex-start">
        ${poster ? `<img src="${escapeAttr(poster)}" style="width:48px;border-radius:6px;flex-shrink:0" alt="">` : ''}
        <div style="flex:1;min-width:0">
          <div class="dup-header">
            <span class="badge ${dup.resolution === 'pending' ? 'badge-amber' : 'badge-green'}"${dup.resolved_why ? ` title="${escapeAttr(dup.resolved_why)}"` : ''}>${dup.resolution === 'pending' ? 'Pending' : (resLabel[dup.resolution] || dup.resolution) + (dup.resolved_by === 'rule' ? ' (rule)' : dup.resolved_by === 'one_series' ? ' · one series' : '')}</span>
            <span class="badge badge-gray">${dup.media_type}</span>
            <span style="font-size:13px;font-weight:500">${escapeAttr(title)}</span>
          </div>
          <div class="dup-sources">${sourceCards}</div>
          ${dup.resolution === 'pending' ? `
            <div class="dup-actions">
              ${hasRadarr ? `<button class="btn btn-success btn-sm" onclick="resolveDup(${dup.id}, 'keep_radarr')">Keep Downloaded</button>` : ''}
              ${hasVod ? `<button class="btn btn-secondary btn-sm" onclick="resolveDup(${dup.id}, 'keep_vod', '${escapeJS(dup.media_type)}')">Keep VOD</button>` : ''}
              <button class="btn btn-secondary btn-sm" onclick="resolveDup(${dup.id}, 'keep_both')">Keep Both</button>
            </div>` : ''}
        </div>
      </div>`;
  }).join('');
  // After the list is written: added inside the map, the list replaced it (#800)
  if (items.length < total) {
    el.insertAdjacentHTML('beforeend', `<div style="text-align:center;padding:10px"><button class="btn btn-secondary btn-sm" onclick="showAllDuplicates()">Show all ${total}</button></div>`);
  }
}

// ── The automatic rule (#872): off / download first / stream first ──
const _DUP_RULE_SAY = {
  off: 'Off: every duplicate waits here for you. Preview shows what the rule would do.',
  download: 'Download first: the download stays and the stream (.strm) goes, as Keep Downloaded. '
    + 'A show with episodes that exist only as streams is left for you.',
  stream: 'Stream first: the stream stays and the download is deleted through Radarr/Sonarr '
    + '(their recycle bin, when one is set), as Keep VOD. The download stays when the title is on the '
    + 'prefer-download list, its stream is known bad, or it came from a protected indexer. Left for you: '
    + 'the provider not answering, a torrent still seeding, a download nobody has watched yet, episodes only the download has, '
    + 'a film downloaded before the provider offered it (no stream copy to keep).',
};
const _DUP_ACTION = { keep_download: 'Keep download', keep_stream: 'Keep stream', skip: 'Leave for you' };

async function loadDupRule() {
  const el = document.getElementById('dup-rule');
  if (!el) return;
  try {
    const [rule, prefer, strmOff] = await Promise.all([api('/api/duplicates/rule'), api('/api/duplicates/prefer-download'),
      api('/api/library/strm-managed')]);
    pages.dup.rule = rule;
    pages.dup.ruleMode = rule.mode;
    pages.dup.prefer = prefer;
    pages.dup.strmOff = strmOff;
    renderDupRule();
  } catch (e) {
    el.innerHTML = '';
  }
}

function _dupRuleCounts(r) {
  const c = r.counts || {};
  const parts = [];
  if (c.keep_download) parts.push(`${c.keep_download} keep the download`);
  if (c.keep_stream) parts.push(`${c.keep_stream} keep the stream`);
  if (c.skip) parts.push(`${c.skip} left for you`);
  if (c.failed) parts.push(`${c.failed} failed`);
  return parts.join(', ') || 'nothing pending';
}

// The rule's inputs, by element id: the saved rule's key for each. What the
// admin typed is kept in pages.dup.ruleEdits until Save, so a re-render (a
// resolved duplicate, Run now, another mode, a list change) never drops it (#899).
const _DUP_RULE_FIELDS = {
  'dup-rule-cap': 'cap', 'dup-rule-indexers': 'protected_indexers', 'dup-rule-qb-url': 'qbittorrent_url',
  'dup-rule-qb-user': 'qbittorrent_username', 'dup-rule-qb-pass': 'qbittorrent_password', 'dup-rule-qb-tag': 'qbittorrent_tag',
};

function dupRuleEdit(input) {
  if (!input || !(input.id in _DUP_RULE_FIELDS)) return;
  pages.dup.ruleEdits = pages.dup.ruleEdits || {};
  pages.dup.ruleEdits[input.id] = input.value;
  _dupRuleUnsavedHint();
}

function _dupRuleUnsavedHint() {
  const dirty = Object.keys(pages.dup.ruleEdits || {}).length > 0;
  for (const id of ['dup-rule-unsaved', 'dup-rule-unsaved-more']) {
    const e = document.getElementById(id);
    if (e) e.textContent = dirty ? 'Not saved yet' : '';
  }
}

function renderDupRule() {
  const el = document.getElementById('dup-rule');
  const rule = pages.dup.rule;
  if (!el || !rule) return;
  const mode = pages.dup.ruleMode;
  const edits = pages.dup.ruleEdits || {};
  const val = id => (id in edits ? edits[id] : rule[_DUP_RULE_FIELDS[id]]) ?? '';
  const edit = 'oninput="dupRuleEdit(this)"';
  const unsaved = Object.keys(edits).length ? 'Not saved yet' : '';
  const moreEdited = Object.keys(edits).some(id => id !== 'dup-rule-cap');
  const last = rule.last;
  const modeBtn = (m, label) => `<button class="filter-btn ${mode === m ? 'active' : ''}" onclick="setDupRuleMode('${escapeJS(m)}')">${label}</button>`;
  const when = last ? new Date(last.at).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : '';
  const lastLine = !last ? '' : last.state === 'held'
    ? `<div class="dup-rule-held"><span>&#9888; Waiting since ${escapeAttr(when)}: ${escapeAttr(last.note)}</span>
         <button class="btn btn-secondary btn-sm" onclick="showDupRulePlan('last')">Review</button>
         ${rule.mode !== 'off' ? `<button class="btn btn-primary btn-sm" onclick="runDupRule(${last.changes})">Apply ${last.changes} change${last.changes === 1 ? '' : 's'}</button>` : ''}</div>`
    : `<div class="dup-rule-last">Last run ${escapeAttr(when)} (${last.mode === 'stream' ? 'stream' : 'download'} first): ${escapeAttr(_dupRuleCounts(last))}.
         ${last.pending ? `<a href="#" onclick="showDupRulePlan('last');return false">Show</a>` : ''}</div>`;
  const bins = Object.entries(rule.recycle_bins || {}).filter(([, v]) => v === false).map(([k]) => k);
  const prefer = pages.dup.prefer || [], strmOff = pages.dup.strmOff || [];
  const chips = (list, undo, label) => list.length
    ? `<div class="dup-rule-chips">${list.map(p => `<span class="badge badge-gray dup-rule-chip">${escapeAttr(p.title || 'tmdb:' + p.tmdb_id)}
        <button title="${label}" aria-label="${label}: ${escapeAttr(p.title || '')}" onclick="${undo}('${escapeJS(p.media_type)}', ${Number(p.tmdb_id)})">&times;</button></span>`).join('')}</div>`
    : ' <span>none</span>';
  el.innerHTML = `
    <div class="dup-rule-row">
      <div class="form-group">
        <label class="form-label">Automatic rule</label>
        <div class="filter-group dup-rule-modes">${modeBtn('off', 'Off')}${modeBtn('download', 'Download first')}${modeBtn('stream', 'Stream first')}</div>
      </div>
      <div class="form-group" style="max-width:220px">
        <label class="form-label" for="dup-rule-cap">Ask me first above</label>
        <input class="form-input" id="dup-rule-cap" type="number" min="0" max="10000" value="${escapeAttr(String(val('dup-rule-cap')))}" ${edit} title="When one run would change more titles than this, it changes nothing and waits for you">
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="btn btn-primary btn-sm" onclick="saveDupRule(this)">Save</button>
        <span class="form-hint" id="dup-rule-unsaved">${unsaved}</span>
        <button class="btn btn-secondary btn-sm" onclick="previewDupRule(this)" title="What the selected mode would do now; nothing is changed">Preview</button>
        ${rule.mode !== 'off' ? `<button class="btn btn-secondary btn-sm" onclick="runDupRule(null, this)">Run now</button>` : ''}
      </div>
    </div>
    <p class="dup-rule-say">${escapeAttr(_DUP_RULE_SAY[mode] || '')}${mode !== 'off' ? ` Runs every ${Number(rule.every_minutes)} minutes; every change is in the Deletion Log.` : ''}</p>
    ${mode === 'stream' && bins.length ? `<div class="dup-rule-warn">&#9888; ${escapeAttr(bins.join(' and '))} ${bins.length === 1 ? 'has' : 'have'} no recycle bin: downloads the rule deletes can't be recovered. Set one in ${bins.length === 1 ? 'its' : 'their'} Media Management settings.</div>` : ''}
    ${mode === 'stream' ? `<details class="dup-rule-more" ${(rule.protected_indexers || rule.qbittorrent_url) && !moreEdited ? '' : 'open'}>
      <summary>Downloads that stay (stream first)</summary>
      <div class="dup-rule-grid">
        <div class="form-group"><label class="form-label" for="dup-rule-indexers">Protected indexers</label>
          <input class="form-input" id="dup-rule-indexers" value="${escapeAttr(val('dup-rule-indexers'))}" ${edit} placeholder="Names, comma separated">
          <div class="form-hint">As Radarr/Sonarr name them; their downloads always stay</div></div>
        <div class="form-group"><label class="form-label" for="dup-rule-qb-url">qBittorrent address</label>
          <input class="form-input" id="dup-rule-qb-url" value="${escapeAttr(val('dup-rule-qb-url'))}" ${edit} placeholder="http://qbittorrent:8080">
          <div class="form-hint">Read only: a torrent still in it is still seeding</div></div>
        <div class="form-group"><label class="form-label" for="dup-rule-qb-user">User</label>
          <input class="form-input" id="dup-rule-qb-user" value="${escapeAttr(val('dup-rule-qb-user'))}" ${edit} autocomplete="off"></div>
        <div class="form-group"><label class="form-label" for="dup-rule-qb-pass">Password</label>
          <input class="form-input" id="dup-rule-qb-pass" type="password" value="${escapeAttr(val('dup-rule-qb-pass'))}" ${edit} autocomplete="new-password">
          <div class="form-hint">${rule.qbittorrent_password ? 'Password saved' : 'No password saved'}</div></div>
        <div class="form-group"><label class="form-label" for="dup-rule-qb-tag">Only torrents tagged</label>
          <input class="form-input" id="dup-rule-qb-tag" value="${escapeAttr(val('dup-rule-qb-tag'))}" ${edit} placeholder="Any torrent">
          <div class="form-hint">e.g. your private tracker's tag</div></div>
      </div>
      <div style="display:flex;gap:6px;align-items:center">
        <button class="btn btn-primary btn-sm" onclick="saveDupRule(this)">Save</button>
        <span class="form-hint" id="dup-rule-unsaved-more">${unsaved}</span>
      </div>
    </details>` : ''}
    <div class="dup-titles">
      <div class="dup-rule-last"><strong>Prefer the download</strong>: stream first keeps the download of these.${chips(prefer, 'dupTitlePreferOff', 'Take it off the list')}</div>
      <div class="dup-rule-last"><strong>No .strm files</strong>: Tentacle doesn&rsquo;t write or repair the stream files of these (titles moved to downloads).${chips(strmOff, 'dupTitleStrmOn', 'Write its .strm files again')}</div>
      <div class="dup-title-add">
        <input class="form-input" id="dup-title-q" placeholder="Add a title: type its name" aria-label="Add a title to these lists" autocomplete="off" oninput="dupTitleSearch()">
        <div id="dup-title-results"></div>
      </div>
    </div>
    ${lastLine}
    <div id="dup-rule-plan" class="dup-rule-plan"></div>`;
  if (pages.dup.plan) _renderDupRulePlan(pages.dup.plan);
}

function setDupRuleMode(m) {
  pages.dup.ruleMode = m;
  pages.dup.plan = null;
  renderDupRule();
}

async function saveDupRule(btn) {
  const edits = pages.dup.ruleEdits || {};
  const v = id => (id in edits ? edits[id] : document.getElementById(id)?.value);
  const rule = pages.dup.rule;
  const body = {
    mode: pages.dup.ruleMode,
    cap: parseInt(v('dup-rule-cap'), 10) || 0,
    protected_indexers: v('dup-rule-indexers') ?? rule.protected_indexers ?? '',
    qbittorrent_url: v('dup-rule-qb-url') ?? rule.qbittorrent_url ?? '',
    qbittorrent_username: v('dup-rule-qb-user') ?? rule.qbittorrent_username ?? '',
    qbittorrent_password: v('dup-rule-qb-pass') ?? null,
    qbittorrent_tag: v('dup-rule-qb-tag') ?? rule.qbittorrent_tag ?? '',
  };
  const sent = { ...edits };
  if (btn) btn.disabled = true;
  try {
    pages.dup.rule = await api('/api/duplicates/rule', { method: 'PUT', body });
    pages.dup.ruleMode = pages.dup.rule.mode;
    // Keep only what was typed while the save was on its way.
    for (const id of Object.keys(sent)) if (edits[id] === sent[id]) delete edits[id];
    toast(body.mode === 'off' ? 'Automatic rule off' : `Automatic rule on: ${body.mode} first`);
    renderDupRule();
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function previewDupRule(btn) {
  const mode = pages.dup.ruleMode === 'off' ? 'download' : pages.dup.ruleMode;
  const el = document.getElementById('dup-rule-plan');
  if (btn) btn.disabled = true;
  if (el) el.innerHTML = '<div class="loading-state" style="padding:8px 0"><div class="spinner"></div></div>';
  try {
    pages.dup.plan = await api(`/api/duplicates/rule/preview?mode=${encodeURIComponent(mode)}`);
    pages.dup.planAll = false;
    _renderDupRulePlan(pages.dup.plan);
  } catch (e) {
    if (el) el.innerHTML = '';
    toast(e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function showDupRulePlan(which) {
  pages.dup.planAll = which === 'all';
  pages.dup.plan = which === 'last' ? pages.dup.rule.last : pages.dup.plan;
  if (pages.dup.plan) _renderDupRulePlan(pages.dup.plan);
}

function hideDupRulePlan() {
  pages.dup.plan = null;
  const el = document.getElementById('dup-rule-plan');
  if (el) el.innerHTML = '';
}

function _renderDupRulePlan(plan) {
  const el = document.getElementById('dup-rule-plan');
  if (!el) return;
  const items = plan.items || [];
  const head = plan.state === 'dry-run'
    ? `Preview, ${plan.mode === 'stream' ? 'stream' : 'download'} first (nothing changed): ${_dupRuleCounts(plan)}.`
    : `${plan.state === 'held' ? 'Waiting' : 'Last run'}: ${_dupRuleCounts(plan)}.`;
  el.innerHTML = `<div style="display:flex;justify-content:space-between;gap:8px;align-items:center">
      <strong>${escapeAttr(head)}</strong>
      <button class="btn btn-secondary btn-sm" onclick="hideDupRulePlan()">Hide</button></div>
    ${items.length ? `<table>${items.slice(0, pages.dup.planAll ? items.length : 8).map(i => `<tr>
        <td><span class="badge badge-gray">${i.media_type === 'movie' ? 'movie' : 'show'}</span> ${escapeAttr(i.title)}</td>
        <td><span class="badge ${i.failed ? 'badge-red' : i.action === 'skip' ? 'badge-gray' : 'badge-green'}">${i.failed ? 'Failed' : _DUP_ACTION[i.action] || i.action}</span>
          <span style="color:var(--text3)">${escapeAttr(i.why)}</span></td></tr>`).join('')}</table>
      ${!pages.dup.planAll && items.length > 8 ? `<div style="text-align:center;padding:6px"><button class="btn btn-secondary btn-sm" onclick="showDupRulePlan('all')">Show all ${items.length}</button></div>` : ''}` : ''}`;
}

async function runDupRule(confirmCount, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/duplicates/rule/run', { method: 'POST', body: { confirm: confirmCount } });
    toast(r.state === 'held' ? r.note : `Duplicates rule: ${_dupRuleCounts(r)}`, r.state === 'held' ? 'warning' : undefined);
    pages.dup.plan = r;
    loadDuplicates();
    _updateDupBadges();
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function setPreferDownload(mediaType, tmdbId, prefer) {
  try {
    await api('/api/duplicates/prefer-download', { method: 'PUT', body: { media_type: mediaType, tmdb_id: tmdbId, prefer } });
    toast(prefer ? 'On the prefer-download list' : 'Off the prefer-download list');
    if (document.getElementById('dup-rule')) loadDupRule();
  } catch (e) {
    toast(e.message, 'error');
  }
}

// Per-title lists under the rule (Health → Duplicates, admins). They used to be
// switches in a title's details on Library; Library is everyone's, so they
// live here now: find the title, put it on a list.
function dupTitlePreferOff(mediaType, tmdbId) { setPreferDownload(mediaType, tmdbId, false); }
async function dupTitleStrmOn(mediaType, tmdbId) {
  await toggleStrmManaged(mediaType, tmdbId, true);
  loadDupRule();
}

let _dupTitleTimer = null;
let _dupTitleSeq = 0;
let _dupTitleHits = [];
function dupTitleSearch() {
  clearTimeout(_dupTitleTimer);
  _dupTitleTimer = setTimeout(_dupTitleSearchNow, 250);
}
async function _dupTitleSearchNow() {
  const box = document.getElementById('dup-title-results');
  const q = (document.getElementById('dup-title-q')?.value || '').trim();
  const seq = ++_dupTitleSeq;
  if (!box) return;
  if (q.length < 2) { box.innerHTML = ''; _dupTitleHits = []; return; }
  let d;
  try {
    d = await api(`/api/library/items?search=${encodeURIComponent(q)}&sort=title_asc&limit=8`);
  } catch (e) {
    if (seq === _dupTitleSeq) box.innerHTML = `<div class="dup-rule-last">${escapeAttr(e.message)}</div>`;
    return;
  }
  if (seq !== _dupTitleSeq) return;
  _dupTitleHits = d.items || [];
  const on = (list, x) => list.some(p => p.media_type === x.media_type && Number(p.tmdb_id) === Number(x.tmdb_id));
  box.innerHTML = _dupTitleHits.length ? _dupTitleHits.map((x, i) => {
    const prefer = on(pages.dup.prefer || [], x), off = on(pages.dup.strmOff || [], x);
    const vod = (x.source || '').startsWith('provider_');
    return `<div class="dup-title-hit">
      <span class="dup-title-name">${escapeAttr(x.title || '')}${x.year ? ` (${escapeAttr(String(x.year))})` : ''} <span class="dup-title-kind">${x.media_type === 'series' ? 'Show' : 'Film'}</span></span>
      <span class="dup-title-acts">
        ${prefer ? '<span class="dup-title-kind">prefers the download</span>' : `<button class="btn btn-secondary btn-sm" onclick="dupTitleAdd(${i}, 'prefer')">Prefer the download</button>`}
        ${off ? '<span class="dup-title-kind">no .strm files</span>' : vod ? `<button class="btn btn-secondary btn-sm" onclick="dupTitleAdd(${i}, 'strm')">No .strm files</button>` : ''}
      </span></div>`;
  }).join('') : '<div class="dup-rule-last">No title in the library by that name.</div>';
}
async function dupTitleAdd(i, what) {
  const x = _dupTitleHits[i];
  if (!x) return;
  if (what === 'prefer') await setPreferDownload(x.media_type, x.tmdb_id, true);
  else { await toggleStrmManaged(x.media_type, x.tmdb_id, false); loadDupRule(); }
  const q = document.getElementById('dup-title-q');
  if (q) q.value = '';
  _dupTitleHits = [];
}

function resolveDup(id, resolution, mediaType) {
  if (resolution === 'keep_both') {
    _executeResolveDup(id, resolution);
    return;
  }
  const titleEl = document.getElementById('resolve-dup-title');
  const msgEl = document.getElementById('resolve-dup-message');
  const warnEl = document.getElementById('resolve-dup-warning');
  const confirmBtn = document.getElementById('resolve-dup-confirm');

  if (resolution === 'keep_vod') {
    titleEl.textContent = 'Keep VOD Stream';
    msgEl.textContent = 'This will keep the streamed VOD version and remove the downloaded copy.';
    warnEl.textContent = mediaType === 'series'
      ? 'The series will be deleted from Sonarr and its downloaded episodes will be permanently removed.'
      : 'The movie will be deleted from Radarr and the downloaded file will be permanently removed.';
    confirmBtn.textContent = 'Delete Downloaded';
  } else {
    titleEl.textContent = 'Keep Downloaded';
    msgEl.textContent = 'This will keep the Radarr download and remove the VOD stream.';
    warnEl.textContent = 'The VOD stream files (.strm and .nfo) will be permanently deleted.';
    confirmBtn.textContent = 'Delete VOD';
  }
  confirmBtn.onclick = () => { closeModal('modal-resolve-dup'); _executeResolveDup(id, resolution); };
  showModal('modal-resolve-dup');
}

async function _executeResolveDup(id, resolution) {
  try {
    await api(`/api/duplicates/${id}/resolve`, { method: 'POST', body: { resolution } });
    const labels = { keep_radarr: 'Kept downloaded', keep_vod: 'Kept VOD', keep_both: 'Kept both' };
    toast(labels[resolution] || resolution);
    loadDuplicates();
    _updateDupBadges();
  } catch (e) {
    toast(e.message, 'error');
    loadDuplicates();  // a stale tab: show what was resolved meanwhile
    _updateDupBadges();
  }
}

function resolveAllKeepRadarr() {
  const titleEl = document.getElementById('resolve-dup-title');
  const msgEl = document.getElementById('resolve-dup-message');
  const warnEl = document.getElementById('resolve-dup-warning');
  const confirmBtn = document.getElementById('resolve-dup-confirm');

  // Health lists a few; say how many this acts on (#800)
  const n = (pages.dup.items || []).filter(d => d.resolution === 'pending').length;
  titleEl.textContent = 'Resolve All Duplicates';
  msgEl.textContent = `This will resolve all ${n} pending duplicate${n === 1 ? '' : 's'} by keeping the downloaded versions.`;
  warnEl.textContent = 'All VOD stream files for duplicated content will be permanently deleted. '
    + 'A show with episodes that exist only as VOD streams is left pending.';
  confirmBtn.textContent = 'Keep All Downloaded';
  confirmBtn.onclick = () => { closeModal('modal-resolve-dup'); _executeResolveAll(); };
  showModal('modal-resolve-dup');
}

async function _executeResolveAll() {
  try {
    const r = await api('/api/duplicates/resolve-all', { method: 'POST', body: { resolution: 'keep_radarr' } });
    toast(r.failed
      ? `Resolved ${r.count} duplicates; ${r.failed} left pending (resolve them one by one to see why)`
      : `Resolved ${r.count} duplicates`, r.failed ? 'warning' : undefined);
    loadDuplicates();
    _updateDupBadges();
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function _updateFollowBadge() {
  try {
    const items = await api('/api/library/following');
    const badge = document.getElementById('lib-follow-badge');
    if (badge) {
      if (items.length > 0) { badge.style.display = 'inline'; badge.textContent = items.length; }
      else badge.style.display = 'none';
    }
  } catch (e) { /* silent */ }
}

async function _updateDupBadges() {
  try {
    const data = await api('/api/duplicates');
    const pending = (data.duplicates || []).filter(d => d.resolution === 'pending').length;
    // A duplicate wants a decision, it isn't a fault: grey in the Health count.
    if (typeof setHealthAlert === 'function') setHealthAlert('duplicates', pending, false);
    // Refresh the list while Health is open
    if (state.currentPage === 'health' && document.getElementById('dup-list')) {
      pages.dup.items = data.duplicates;
      renderDupStats(data);
      renderDupList();
    }
  } catch {}
}

function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

// ── RADARR SCAN ───────────────────────────────────────────────────────────
async function scanRadarr() {
  const btn = document.getElementById('radarr-scan-btn');
  if (btn) { btn.disabled = true; btn.textContent = '⟳ Scanning...'; }
  try {
    await api('/api/radarr/scan', { method: 'POST' });
    toast('Radarr scan started — watch logs for progress', 'info');
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    setTimeout(() => { if (btn) { btn.disabled = false; btn.textContent = '⬇ Scan Radarr'; } }, 3000);
  }
}

async function scanSonarr() {
  const btn = document.getElementById('sonarr-scan-btn');
  if (btn) { btn.disabled = true; btn.textContent = '⟳ Scanning...'; }
  try {
    await api('/api/sonarr/scan', { method: 'POST' });
    toast('Sonarr scan started — watch logs for progress', 'info');
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    setTimeout(() => { if (btn) { btn.disabled = false; btn.textContent = '⬇ Scan Sonarr'; } }, 3000);
  }
}

async function writeNfos(btn) {
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = '⟳ Writing...';
  try {
    const r = await api('/api/radarr/write-nfos', { method: 'POST' });
    toast(`NFOs written: ${r.written}, skipped: ${r.skipped}`);
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

// ── PROVIDER MIGRATION ────────────────────────────────────────────────────
async function showMigrate() {
  const providers = state.providers || await api('/api/providers').catch(() => []);
  const opts = providers.map(p => `<option value="${escapeAttr(String(p.id))}">${escapeAttr(p.name)}</option>`).join('');
  document.getElementById('migrate-from').innerHTML = opts;
  document.getElementById('migrate-to').innerHTML = opts;
  document.getElementById('migrate-preview').style.display = 'none';
  showModal('modal-migrate');
}

async function previewMigration() {
  const fromId = document.getElementById('migrate-from').value;
  const toId = document.getElementById('migrate-to').value;
  if (fromId === toId) { toast('Select different providers', 'error'); return; }
  try {
    const r = await api(`/api/radarr/migration/preview?from_id=${fromId}&to_id=${toId}`);
    const el = document.getElementById('migrate-preview');
    el.style.display = 'block';
    el.innerHTML = `From: ${escapeHtml(r.from_provider)} (${r.current_movies} movies, ${r.current_series} series)<br>To: ${escapeHtml(r.to_provider)}<br>`
      + (r.error ? `<span style="color:var(--red)">Error: ${escapeHtml(r.error)}</span>`
        : `${r.movies_rewritten} movies move${migrationKept(r)}`);
  } catch (e) {
    toast(e.message, 'error');
  }
}

// What stays with the old provider (#460): films the new one doesn't list,
// films it can't safely take (namesakes, no .strm), and every series.
function migrationKept(r) {
  const films = (r.movies_not_found || 0) + (r.movies_skipped || 0);
  const series = r.series_kept || 0;
  if (!films && !series) return '';
  return `; ${films} movies and ${series} series stay with ${escapeHtml(r.from_provider || 'the old provider')}`;
}

async function runMigration(dryRun) {
  const fromId = parseInt(document.getElementById('migrate-from').value);
  const toId = parseInt(document.getElementById('migrate-to').value);
  if (fromId === toId) { toast('Select different providers', 'error'); return; }
  if (!dryRun && !confirm('This will rewrite .strm files. Continue?')) return;
  try {
    const r = await api('/api/radarr/migration/run', { method: 'POST', body: { from_provider_id: fromId, to_provider_id: toId, dry_run: dryRun } });
    toast(`Migration complete: ${r.movies_rewritten} movies moved${migrationKept(r)}`);
    closeModal('modal-migrate');
    loadProviders();
  } catch (e) {
    toast(e.message, 'error');
  }
}

// ── ACTIVITY (Downloads + Upcoming) ───────────────────────────────────────
let _activityPollTimer = null;
let _activityData = null;

function startActivityPolling() {
  stopActivityPolling();
  _pollActivity();
  // Live notes (live.js) redraw it as downloads move; this is the safety net.
  _activityPollTimer = setInterval(_pollActivity, 30000);
}

// The tab polls every 3 s, but with a slow Radarr/Sonarr one answer can take a
// minute. Polls used to pile up behind it (a dozen requests in flight, which
// also held the browser's connections every other page needs); now a poll is
// skipped while the last one is out, and one out for POLL_STALE_MS is
// cancelled and retried (see _pollStart). loadActivity() drops an answer older
// than one already shown.
const _activityPoller = _newPoller();
function _pollActivity() {
  const start = _pollStart(_activityPoller);
  if (!start) return;
  loadActivity(start.signal).finally(() => { _pollEnd(_activityPoller, start.req); });
}

function stopActivityPolling() {
  if (_activityPollTimer) {
    clearInterval(_activityPollTimer);
    _activityPollTimer = null;
  }
  _pollStop(_activityPoller);
}

// Answers can arrive out of order (a poll and a refresh after an action); an
// older one must not replace a newer one already shown.
let _activitySeq = 0;
let _activityShownSeq = 0;
async function loadActivity(signal) {
  const seq = ++_activitySeq;
  try {
    const data = await _fetchActivity(signal);
    if (seq < _activityShownSeq) return;
    _activityShownSeq = seq;
    _activityData = data;
    // Always update badge count
    const count = (data.downloads || []).length + (data.searching || []).length + (data.unreleased || []).length;
    const badge = document.getElementById('activity-tab-badge');
    if (badge) {
      badge.textContent = count;
      badge.classList.toggle('has-activity', count > 0);
    }
    // Only re-render if activity tab is visible
    const panel = document.getElementById('discover-tab-activity');
    if (panel && panel.style.display !== 'none') {
      renderActivity(data);
    }
  } catch (e) {
    // Nothing shown yet: "Loading…" would stay for as long as it fails (the
    // next poll that is answered replaces this).
    const content = document.getElementById('activity-content');
    if (!_activityData && content && e && e.name !== 'AbortError' && !e.sessionExpired) {
      content.innerHTML = _loadFailed('What is downloading could not be loaded.', 'loadActivity()');
    }
  }
}

// Activity re-renders every 3s. Replacing innerHTML re-created every poster
// <img>, which paints blank for a frame before the cached image decodes — the
// whole tab flashed on each poll. _morphInto patches the live DOM to match the
// new markup instead, so unchanged cards (and their images) are left alone.
function _morphNode(from, to) {
  if (from.nodeType !== to.nodeType || from.nodeName !== to.nodeName) {
    from.parentNode.replaceChild(to, from);
    return;
  }
  if (from.nodeType === 3 || from.nodeType === 8) {
    if (from.nodeValue !== to.nodeValue) from.nodeValue = to.nodeValue;
    return;
  }
  if (from.nodeType !== 1) return;
  for (const a of [...from.attributes]) if (!to.hasAttribute(a.name)) from.removeAttribute(a.name);
  for (const a of [...to.attributes]) if (from.getAttribute(a.name) !== a.value) from.setAttribute(a.name, a.value);
  _morphChildren(from, to);
}
// Cards carry data-morph-key: a card whose title moved (one arrived above it,
// or one above it left) is moved, not rewritten — patching by position gave
// every card below a new poster src, and each of those flashed.
function _morphKey(n) { return n.nodeType === 1 ? n.getAttribute('data-morph-key') : null; }
function _morphChildren(from, to) {
  const keyed = new Map();
  [...from.childNodes].forEach(n => { const k = _morphKey(n); if (k && !keyed.has(k)) keyed.set(k, n); });
  const tc = [...to.childNodes];
  const wanted = new Set(tc.map(_morphKey).filter(Boolean));
  tc.forEach((n, i) => {
    let cur = from.childNodes[i] || null;
    // A card that is gone: drop it here rather than moving every card after it.
    while (cur && _morphKey(cur) && !wanted.has(_morphKey(cur))) {
      from.removeChild(cur); cur = from.childNodes[i] || null;
    }
    const k = _morphKey(n);
    const match = k ? keyed.get(k) : null;
    if (match) {
      keyed.delete(k);
      if (match !== cur) from.insertBefore(match, cur);
      _morphNode(match, n);
    } else if (!k && cur && !_morphKey(cur)) {
      _morphNode(cur, n);
    } else {
      from.insertBefore(n, cur);
    }
  });
  while (from.childNodes.length > tc.length) from.removeChild(from.childNodes[tc.length]);
}
function _morphInto(el, html) {
  const tpl = document.createElement('div');
  tpl.innerHTML = html;
  _morphChildren(el, tpl);
}

// Posters that failed once render as the placeholder from then on, so a poll
// doesn't retry (and blink) a broken image every 3 seconds.
const _activityBadPosters = new Set();
function _activityPosterFailed(img) {
  _activityBadPosters.add(img.getAttribute('src'));
  img.outerHTML = '<div class="activity-poster-placeholder">◫</div>';
}
function _activityPoster(path) {
  const src = path ? _imgUrl(path, 'w185') : '';
  if (!src || _activityBadPosters.has(src)) return '<div class="activity-poster-placeholder">◫</div>';
  return `<img alt="" src="${escapeAttr(src)}" loading="lazy" onerror="_activityPosterFailed(this)">`;
}

// ── Search again / Remove on a Searching card ──────────────────────────
// State lives here, not in the DOM: the tab re-renders every 3 seconds.
const _actArmed = {};   // key -> ms until which "Remove" waits for its second click
const _actBusy = {};    // key -> 'search' | 'remove' while a request is out
function _actKey(item) { return `${item.media_type}:${item.tmdb_id || 0}:${item.tvdb_id || 0}`; }
// A show's Searching line (#260): which episode is still missing and how many have already
// arrived, so a card that looks unchanged doesn't hide an episode ready to watch. Movies: ''.
function _actSearchingLine(item) {
  if (item.media_type !== 'series' || !item.episode) return '';
  const disk = item.episodes_on_disk || 0;
  return `Missing ${item.episode}` + (disk > 0 ? ` · ${disk} downloaded` : '');
}
function _actItem(key) { return ((_activityData && _activityData.searching) || []).find(x => _actKey(x) === key); }
function _actBody(item) {
  return { media_type: item.media_type === 'series' ? 'series' : 'movie', tmdb_id: item.tmdb_id || 0, tvdb_id: item.tvdb_id || 0 };
}

async function activitySearchAgain(key) {
  const item = _actItem(key);
  if (!item || _actBusy[key]) return;
  _actBusy[key] = 'search'; renderActivity();
  try {
    const r = await api('/api/activity/arr/search', { method: 'POST', body: _actBody(item) });
    toast(r.message || `Searching again for ${item.title}`);
  } catch (e) {
    toast(e.message || 'Search failed', 'error');
  } finally {
    delete _actBusy[key]; renderActivity();
  }
}

// Shows: stop Sonarr looking for the missing episodes, keep everything on
// disk. One missing episode goes straight through; several open a checklist.
async function activityStopMissing(key) {
  const item = _actItem(key);
  if (!item || _actBusy[key]) return;
  const labels = item.missing_labels || [];
  if (labels.length > 1) { _openStopMissing(key, item); return; }
  // Always the labels shown, and the card's count: the server never widens
  // "all" to episodes the card didn't count.
  await _stopMissing(key, item, labels, item.missing_episodes || labels.length);
}

// episodes: the labels to stop; count: set when they are the whole card
// (missing_labels is capped at 50, so the card's count says how many it meant).
async function _stopMissing(key, item, episodes, count) {
  _actBusy[key] = 'stop'; renderActivity();
  try {
    const body = _actBody(item);
    if (episodes) body.episodes = episodes;
    if (count != null) body.episode_count = count;
    const r = await api('/api/activity/arr/stop-missing', { method: 'POST', body });
    toast(r.message || 'Stopped looking');
    closeModal('modal-stop-missing');
    await loadActivity();
  } catch (e) {
    toast(e.message || 'Failed', 'error');
  } finally {
    delete _actBusy[key]; renderActivity();
  }
}

let _smKey = null;
function _openStopMissing(key, item) {
  _smKey = key;
  let m = document.getElementById('modal-stop-missing');
  if (!m) {
    m = document.createElement('div');
    m.className = 'modal-overlay'; m.id = 'modal-stop-missing'; m.style.display = 'none';
    m.innerHTML = `<div class="modal" style="max-width:460px">
      <div class="modal-header"><div class="modal-title" id="sm-title"></div>
        <button class="modal-close" onclick="closeModal('modal-stop-missing')">✕</button></div>
      <div style="padding:0 20px 20px">
        <p class="sm-intro" id="sm-intro"></p>
        <div class="sm-tools"><button class="btn btn-secondary btn-sm" onclick="_smAll(true)">All</button>
          <button class="btn btn-secondary btn-sm" onclick="_smAll(false)">None</button></div>
        <div id="sm-list" class="sm-list" onchange="_smCount()"></div>
        <div class="sm-footer"><button class="btn btn-secondary btn-sm" onclick="closeModal('modal-stop-missing')">Cancel</button>
          <button class="btn btn-primary btn-sm" id="sm-go" onclick="_smGo()"></button></div>
      </div></div>`;
    document.body.appendChild(m);
  }
  document.getElementById('sm-title').textContent = `Stop looking — ${item.title}`;
  const disk = item.episodes_on_disk || 0;
  document.getElementById('sm-intro').textContent =
    `Sonarr stops searching for the ticked episodes. ${disk ? `The ${disk} downloaded episode${disk === 1 ? '' : 's'} stay, and n` : 'N'}ew episodes are still grabbed as they air. You can undo this from Manage Episodes.`;
  document.getElementById('sm-list').innerHTML = (item.missing_labels || []).map(l =>
    `<label class="sm-row"><input type="checkbox" checked value="${escapeAttr(l)}"> ${escapeAttr(l)}</label>`).join('');
  _smCount();
  showModal('modal-stop-missing');
}
function _smChosen() { return [...document.querySelectorAll('#sm-list input:checked')].map(c => c.value); }
function _smAll(on) { document.querySelectorAll('#sm-list input').forEach(c => { c.checked = on; }); _smCount(); }
function _smCount() {
  const n = _smChosen().length, b = document.getElementById('sm-go');
  b.textContent = n === 1 ? `Stop looking for ${_smChosen()[0]}` : `Stop looking for ${n} episodes`;
  b.disabled = n === 0;
}
function _smGo() {
  const item = _actItem(_smKey);
  if (!item) { closeModal('modal-stop-missing'); return; }
  const chosen = _smChosen();
  // Everything ticked = the whole card, even past the 50 listed: send the
  // labels with the card's count (the server stops what the card counted).
  const all = chosen.length === (item.missing_labels || []).length;
  _stopMissing(_smKey, item, chosen, all ? (item.missing_episodes || chosen.length) : null);
}

// "Today 9 PM" / "Tomorrow" / "Thursday" for an air time, in the viewer's zone.
function _airDay(iso) {
  if (!iso) return '';
  const d = new Date(iso), now = new Date();
  const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 86400000);
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (days <= 0) return `Today ${time}`;
  if (days === 1) return `Tomorrow ${time}`;
  return d.toLocaleDateString([], { weekday: 'long' }) + ` ${time}`;
}

function _ago(iso) {
  if (!iso) return '';
  const mins = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins} min ago`;
  const h = Math.round(mins / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}

// ── Why? / Pick a release ──────────────────────────────────────────────
// Radarr/Sonarr's interactive search, summed up: nothing found, usable
// releases, or everything rejected and why — and a list to pick from.
let _rc = null;
function openReleaseCheck(key) {
  const item = _actItem(key);
  if (!item) return;
  _rc = { key, item, data: null, busy: false };
  let m = document.getElementById('modal-release-check');
  if (!m) {
    m = document.createElement('div');
    m.className = 'modal-overlay'; m.id = 'modal-release-check'; m.style.display = 'none';
    m.innerHTML = `<div class="modal" style="max-width:720px">
      <div class="modal-header"><div class="modal-title" id="rc-title"></div>
        <button class="modal-close" onclick="closeModal('modal-release-check')">✕</button></div>
      <div style="padding:0 20px 20px">
        <p class="rc-summary" id="rc-summary"></p>
        <div class="rc-meta" id="rc-meta"></div>
        <div id="rc-list" class="rc-list"></div>
      </div></div>`;
    document.body.appendChild(m);
  }
  document.getElementById('rc-title').textContent = `Why hasn't ${item.title} downloaded?`;
  showModal('modal-release-check');
  _rcLoad(false);
}

async function _rcLoad(fresh) {
  const { item } = _rc;
  const sum = document.getElementById('rc-summary'), meta = document.getElementById('rc-meta'), list = document.getElementById('rc-list');
  sum.textContent = 'Asking your indexers… this can take up to a minute.';
  meta.innerHTML = ''; list.innerHTML = '';
  try {
    const d = await api('/api/activity/arr/check', { method: 'POST', body: { ..._actBody(item), fresh } });
    if (!_rc || _rc.item !== item) return;
    _rc.data = d;
    sum.textContent = d.summary;
    meta.innerHTML = `${d.scope ? `${escapeAttr(d.scope)} · ` : ''}Checked ${escapeAttr(_ago(d.checked_at))}
      · <a href="#" onclick="event.preventDefault();_rcLoad(true)">Check again</a>`;
    list.innerHTML = (d.releases || []).map((r, i) => `<div class="rc-row${r.rejected ? ' rejected' : ''}">
        <div class="rc-info">
          <div class="rc-title">${escapeAttr(r.title)}</div>
          <div class="rc-facts">${[r.quality, _fmtBytes(r.size_bytes), r.protocol === 'torrent' && r.seeders != null ? `${r.seeders} seeders` : r.protocol,
            r.languages, r.indexer, r.age_days != null ? `${r.age_days} d old` : ''].filter(Boolean).map(escapeAttr).join(' · ')}</div>
          ${r.rejected ? `<div class="rc-why" title="${escapeAttr((r.raw_reasons || []).join('\n'))}">${escapeAttr((r.reasons || []).join(', ') || 'rejected')}</div>` : ''}
        </div>
        <button class="btn ${r.rejected ? 'btn-secondary' : 'btn-primary'} btn-sm" onclick="_rcGrab(${i}, this)">${r.rejected ? 'Download anyway' : 'Download'}</button>
      </div>`).join('');
  } catch (e) {
    if (!_rc || _rc.item !== item) return;
    sum.textContent = e.message || 'The check failed';
    meta.innerHTML = '<a href="#" onclick="event.preventDefault();_rcLoad(true)">Try again</a>';
  }
}

async function _rcGrab(i, btn) {
  if (!_rc || !_rc.data || _rc.busy) return;
  const r = _rc.data.releases[i];
  _rc.busy = true; btn.disabled = true; btn.textContent = 'Sending…';
  try {
    const res = await api('/api/activity/arr/grab', { method: 'POST', body: { ..._actBody(_rc.item), guid: r.guid, indexer_id: r.indexer_id } });
    toast(res.message || 'Sent to your download client');
    closeModal('modal-release-check');
    await loadActivity();
  } catch (e) {
    toast(e.message || 'Download failed', 'error');
    btn.disabled = false; btn.textContent = r.rejected ? 'Download anyway' : 'Download';
  } finally { if (_rc) _rc.busy = false; }
}

async function activityRemove(key) {
  const item = _actItem(key);
  if (!item || _actBusy[key]) return;
  // First click arms it (and says what will be deleted); the second, within 5s, removes.
  if (!((_actArmed[key] || 0) > Date.now())) {
    _actArmed[key] = Date.now() + 5000;
    renderActivity();
    setTimeout(() => { if ((_actArmed[key] || 0) <= Date.now()) { delete _actArmed[key]; renderActivity(); } }, 5100);
    return;
  }
  delete _actArmed[key];
  _actBusy[key] = 'remove'; renderActivity();
  try {
    const body = _actBody(item);
    if (item.media_type === 'series' && item.episodes_on_disk > 0) body.delete_downloaded = true;
    const r = await api('/api/activity/arr/remove', { method: 'POST', body });
    toast(r.message || `Removed ${item.title}`);
    await loadActivity();
  } catch (e) {
    toast(e.message || 'Remove failed', 'error');
  } finally {
    delete _actBusy[key]; renderActivity();
  }
}

// "5m" / "3h" / "2d" since an ISO timestamp, or '' when unknown.
function _activityWaited(iso) {
  if (!iso) return '';
  const ms = Date.now() - new Date(iso).getTime();
  if (!isFinite(ms) || ms < 0) return '';
  const mins = Math.floor(ms / 60000);
  if (mins < 60) return Math.max(mins, 1) + 'm';
  const hrs = Math.floor(mins / 60);
  if (hrs < 48) return hrs + 'h';
  return Math.floor(hrs / 24) + 'd';
}

// A card opens the title's detail, the same one Discover shows. Movies need a
// TMDB id; a show without one opens by its TVDB id.
function _actOpenAttrs(item) {
  const tmdb = parseInt(item.tmdb_id) || 0, tvdb = parseInt(item.tvdb_id) || 0;
  const type = item.media_type === 'series' ? 'series' : 'movie';
  if (!tmdb && !(type === 'series' && tvdb)) return '';
  return ` data-open="${type}:${tmdb}:${tvdb}"`;
}
// The card's title. On a card that opens, it is the card's one keyboard and
// screen-reader control (a real button), so the card itself stays a plain box
// around its own buttons (#281: no control inside another control).
function _actTitle(item, text) {
  return `<div class="activity-title">${_actOpenAttrs(item)
    ? `<button type="button" class="activity-open">${text}</button>` : text}</div>`;
}
// One listener for the whole tab: it re-renders every 3 seconds. A click
// anywhere on the card opens it; the card's own buttons and links keep theirs.
// Enter/Space on the title button arrive here as its click.
function _activityCardOpen(e) {
  const card = e.target.closest('.activity-card[data-open]');
  if (!card) return;
  if (!e.target.closest('.activity-open') && e.target.closest('button, a, input, label')) return;
  e.preventDefault();
  const [type, tmdb, tvdb] = card.dataset.open.split(':');
  showDiscoverDetail(+tmdb, type, undefined, undefined, undefined, undefined, +tvdb);
}

// Whose it is, on an admin's Activity, when it's someone else's ("for Sam").
function _actFor(item) {
  return item && item.for ? `<span class="activity-requested-by">for ${escapeAttr(item.for)}</span>` : '';
}

function renderActivity(data) {
  const content = document.getElementById('activity-content');
  if (!content) return;
  if (!content._actOpen) {
    content._actOpen = true;
    content.addEventListener('click', _activityCardOpen);
  }
  if (!data) data = _activityData;
  if (!data) { content.innerHTML = '<div class="activity-empty">Loading…</div>'; return; }

  const downloads = data.downloads || [];
  const unreleased = data.unreleased || [];
  let html = '';

  // What in Radarr/Sonarr is stopping downloads is on Health (admins), not here.

  if (downloads.length > 0) {
    html += '<div class="activity-section-title">Downloading</div><div class="activity-grid">';
    html += downloads.map(dl => {
      const poster = _activityPoster(dl.poster_path);
      const statusClass = 'dl-' + (dl.status || 'downloading');
      const statusLabel = dl.status === 'importing' ? 'Importing' :
        dl.status === 'queued' ? 'Queued' :
        dl.status === 'paused' ? 'Paused' :
        dl.status === 'warning' ? 'Warning' :
        dl.status === 'stuck' ? 'Stuck' :
        dl.status === 'import_blocked' ? 'Import blocked' : 'Downloading';
      const pct = Math.min(Math.max(dl.progress || 0, 0), 100);
      const epLabel = dl.episode ? ' · ' + escapeAttr(dl.episode) : '';
      const etaLabel = dl.eta ? ' · ' + escapeAttr(dl.eta) : '';
      const speedLabel = dl.speed ? ' · ' + escapeAttr(dl.speed) : '';
      const sizeLabel = dl.size_remaining ? escapeAttr(dl.size_remaining) + ' left' : '';
      const qualityLabel = dl.quality ? escapeAttr(dl.quality) : '';
      const reqByLabel = _actFor(dl);
      const metaParts = [qualityLabel, sizeLabel].filter(Boolean).join(' · ');
      return `<div class="activity-card" data-morph-key="dl:${escapeAttr(String(dl.source || ''))}:${escapeAttr(String(dl.queue_id ?? dl.title ?? ''))}"${_actOpenAttrs(dl)}>
        <div class="activity-poster">${poster}</div>
        <div class="activity-info">
          ${_actTitle(dl, escapeAttr(dl.title) + epLabel)}
          <div class="activity-meta">${dl.year || ''}${metaParts ? ' · ' + metaParts : ''} ${reqByLabel}</div>
          <div class="activity-progress">
            <div class="activity-progress-bar"><div class="activity-progress-fill ${statusClass}" style="width:${pct}%"></div></div>
            <span class="activity-progress-label">${statusLabel} · ${pct.toFixed(1)}%${speedLabel}${etaLabel}</span>
          </div>
        </div>
      </div>`;
    }).join('');
    html += '</div>';
  }

  // Not found yet (#907): searched for days, nobody has uploaded it. The
  // server flags these inside "searching" (older clients list them there).
  const allSearching = data.searching || [];
  const searching = allSearching.filter(x => !x.not_found);
  const notFound = allSearching.filter(x => x.not_found);
  const searchingCard = item => {
      const nf = item.not_found;
      const poster = _activityPoster(item.poster_path);
      const waited = _activityWaited(item.waiting_since);
      const reqByLabel = _actFor(item);
      const key = _actKey(item);
      const busy = _actBusy[key];
      const armed = !busy && (_actArmed[key] || 0) > Date.now();
      const arr = item.media_type === 'series' ? 'Sonarr' : 'Radarr';
      const isShow = item.media_type === 'series';
      const disk = isShow ? (item.episodes_on_disk || 0) : 0;
      const removeText = busy === 'remove' ? (nf ? 'Cancelling…' : 'Removing…')
        : armed ? (disk ? `Click again: delete show + ${disk} episode${disk === 1 ? '' : 's'}` : (nf ? `Click again: cancel + remove from ${arr}` : 'Click again: delete + folder'))
        : (disk ? 'Delete show' : (nf ? 'Cancel request' : 'Remove'));
      const removeTitle = disk ? `Delete the whole show from ${arr}, including ${disk} downloaded episode${disk === 1 ? '' : 's'}`
        : `Remove from ${arr}, folder included`;
      return `<div class="activity-card" data-morph-key="${nf ? 'n' : 's'}:${escapeAttr(key)}"${_actOpenAttrs(item)}>
        <div class="activity-poster">${poster}</div>
        <div class="activity-info">
          ${_actTitle(item, escapeAttr(item.title) + (isShow && item.episode ? ' · ' + escapeAttr(_actSearchingLine(item)) : (item.episode ? ' · ' + escapeAttr(item.episode) : '')))}
          <div class="activity-meta">${escapeAttr(item.year || '')} · ${nf ? 'Nobody has it yet' : 'Looking for a release'} ${reqByLabel}</div>
          ${nf ? `<div class="activity-check none">${escapeAttr(nf.line)}</div>
          <div class="activity-countdown activity-not-found">Tentacle keeps looking and downloads it when it turns up</div>`
          : `${item.check ? `<div class="activity-check ${escapeAttr(item.check.state)}" title="${escapeAttr(item.check.summary)}">${escapeAttr(item.check.short)}</div>` : ''}
          <div class="activity-countdown activity-searching">${waited ? 'Searching for ' + escapeAttr(waited) : 'Searching'}</div>`}
          <div class="activity-actions">
            <button class="activity-act-btn" ${busy ? 'disabled' : ''} onclick="activitySearchAgain('${escapeJS(key)}')">${busy === 'search' ? 'Searching…' : 'Search again'}</button>
            <button class="activity-act-btn" ${busy ? 'disabled' : ''} title="Check what your indexers have and why nothing downloaded; pick a release yourself"
              onclick="openReleaseCheck('${escapeJS(key)}')">Why? / Pick</button>
            ${isShow ? `<button class="activity-act-btn" ${busy ? 'disabled' : ''} title="Stop Sonarr looking for the missing episodes; keep everything downloaded"
              onclick="activityStopMissing('${escapeJS(key)}')">${busy === 'stop' ? 'Stopping…' : 'Stop looking'}</button>` : ''}
            <button class="activity-act-btn activity-act-remove${armed ? ' armed' : ''}" ${busy ? 'disabled' : ''} title="${escapeAttr(removeTitle)}"
              onclick="activityRemove('${escapeJS(key)}')">${removeText}</button>
          </div>
        </div>
      </div>`;
  };
  if (searching.length > 0) {
    html += '<div class="activity-section-title">Searching</div><div class="activity-grid">';
    html += searching.map(searchingCard).join('');
    html += '</div>';
  }
  if (notFound.length > 0) {
    html += '<div class="activity-section-title">Not found yet</div>'
      + '<div class="activity-section-note">Searched for days, and nobody has uploaded these yet. Keep waiting and they download by themselves when they turn up, or cancel the request.</div>'
      + '<div class="activity-grid">';
    html += notFound.map(searchingCard).join('');
    html += '</div>';
  }

  const recent = data.recently_downloaded || [];
  if (recent.length > 0) {
    html += '<div class="activity-section-title">Recently Downloaded</div><div class="activity-grid">';
    html += recent.map(item => {
      const poster = _activityPoster(item.poster_path);
      const hrs = item.hours_remaining != null ? `${item.hours_remaining}h left` : '';
      return `<div class="activity-card" data-morph-key="r:${escapeAttr(item.media_type || '')}:${escapeAttr(String(item.tmdb_id || 0))}:${escapeAttr(item.episode || '')}"${_actOpenAttrs(item)}>
        <div class="activity-poster">${poster}</div>
        <div class="activity-info">
          ${_actTitle(item, escapeAttr(item.title) + (item.episode ? ' · ' + escapeAttr(item.episode) : ''))}
          <div class="activity-meta">${item.year || ''} · Ready to watch ${_actFor(item)}</div>
          ${hrs ? `<div class="activity-countdown" style="color:var(--green)">${hrs}</div>` : ''}
          ${_watchOk(item.jellyfin) ? `<div class="activity-actions">${watchButtons(item.jellyfin, 'btn btn-xs')}</div>` : ''}
        </div>
      </div>`;
    }).join('');
    html += '</div>';
  }

  const coming = data.coming_up || [];
  if (coming.length > 0) {
    html += '<div class="activity-section-title">Coming up this week</div><div class="activity-grid">';
    html += coming.map(item => `<div class="activity-card" data-morph-key="c:${escapeAttr(String(item.tmdb_id || item.tvdb_id || 0))}:${escapeAttr(item.episode || '')}"${_actOpenAttrs(item)}>
        <div class="activity-poster">${_activityPoster(item.poster_path)}</div>
        <div class="activity-info">
          ${_actTitle(item, escapeAttr(item.title) + ' · ' + escapeAttr(item.episode))}
          <div class="activity-meta">${escapeAttr(item.episode_title || '')} ${_actFor(item)}</div>
          <div class="coming-day">${escapeAttr(_airDay(item.air_date_utc))}</div>
        </div>
      </div>`).join('');
    html += '</div>';
  }

  if (unreleased.length > 0) {
    html += '<div class="activity-section-title">Upcoming Releases</div><div class="activity-grid">';
    html += unreleased.map(item => {
      const poster = _activityPoster(item.poster_path);
      let daysUntil = '';
      if (item.release_date) {
        const rd = new Date(item.release_date + 'T00:00:00');
        const now = new Date();
        const diff = Math.ceil((rd - now) / 86400000);
        daysUntil = diff <= 0 ? 'Releasing soon' : diff === 1 ? 'Tomorrow' : diff + ' days';
      }
      return `<div class="activity-card" data-morph-key="u:${escapeAttr(item.media_type || '')}:${escapeAttr(String(item.tmdb_id || item.tvdb_id || 0))}"${_actOpenAttrs(item)}>
        <div class="activity-poster">${poster}</div>
        <div class="activity-info">
          ${_actTitle(item, escapeAttr(item.title))}
          <div class="activity-meta">${item.year || ''} · ${escapeAttr(item.release_date || 'No date yet')} ${_actFor(item)}</div>
          ${daysUntil ? `<div class="activity-countdown">${escapeAttr(daysUntil)}</div>` : ''}
        </div>
      </div>`;
    }).join('');
    html += '</div>';
  }

  if (!html) {
    html = '<div class="activity-empty">No active downloads, searches or upcoming releases</div>';
  }

  _morphInto(content, html);
}

// ── DISCOVER PAGE ────────────────────────────────────────────────────────
let _discoverType = 'movies';
let _discoverSections = [];
let _discoverActiveSection = null;

const DISCOVER_SECTION_LABELS = {
  popular: 'Popular',
  now_playing: 'Now Playing',
  upcoming: 'Upcoming',
  on_the_air: 'On the Air',
  top_rated: 'Top Rated',
  missing: 'From My Lists',
  streaming: 'New on Streaming',
  genres: 'Genres',
};

let _streamingProviders = null;      // [{slug,name}] once loaded
let _streamingActiveProvider = null;
let _genreList = { movies: null, series: null };
let _genreActive = null;
let _genreMode = 'top_rated';  // 'top_rated' | 'new'
let _missingLists = { movies: null, series: null };
let _missingActiveList = 'all';

async function loadDiscover() {
  const view = ++_discoverView;
  if (_discoverType === 'music' && typeof musicDiscoverHome === 'function') return musicDiscoverHome();
  document.getElementById('discover-streaming-pills').classList.remove('music-pills');
  const grid = document.getElementById('discover-grid');
  const tabsEl = document.getElementById('discover-section-tabs');
  grid.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--text3)"><span class="toast-spinner"></span> Loading…</div>';
  try {
    // Fetch discover content and (if not already cached) activity in parallel, so
    // cards can show Downloading / Awaiting Release badges on first paint.
    const [data] = await Promise.all([
      api(`/api/discover?type=${_discoverType}`),
      _activityData ? Promise.resolve() : loadActivity().catch(() => {}),
    ]);
    if (view !== _discoverView) return;
    _discoverSections = data.sections || [];
    if (!_discoverSections.length) {
      tabsEl.innerHTML = '';
      const fallback = state.currentUser?.is_admin
        ? 'No content found. Check your TMDB bearer token in Settings.'
        : 'No content found. Discover needs a TMDB connection, which an admin sets up.';
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>${escHtml(data.warning || fallback)}</p></div>`;
      return;
    }
    if (data.warning) toast(data.warning, 'warning', 6000);
    // Render section tabs
    tabsEl.innerHTML = _discoverSections.map(sec => {
      const label = DISCOVER_SECTION_LABELS[sec.id] || sec.title;
      return `<button class="discover-sec-tab" data-section="${sec.id}" onclick="switchDiscoverSection('${escapeJS(sec.id)}')">${escapeAttr(label)}<span style="font-size:11px;background:var(--bg3);color:var(--text3);padding:1px 7px;border-radius:10px">${sec.items.length}</span></button>`;
    }).join('') +
      `<button class="discover-sec-tab" data-section="streaming" onclick="switchDiscoverSection('streaming')">New on Streaming</button>` +
      `<button class="discover-sec-tab" data-section="genres" onclick="switchDiscoverSection('genres')">Genres</button>`;
    // Activate first or previously active section
    const targetId = (_discoverActiveSection === 'streaming' || _discoverActiveSection === 'genres'
      || (_discoverActiveSection && _discoverSections.find(s => s.id === _discoverActiveSection)))
      ? _discoverActiveSection : _discoverSections[0].id;
    switchDiscoverSection(targetId);
  } catch (e) {
    if (view !== _discoverView) return;
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>Discover could not be loaded: ${escapeAttr(e.message)}</p></div>`;
  }
}

// Bumped whenever the Discover grid is repainted for a different section, pill,
// list or genre, a Movies/TV/Music switch or a search. A loader that answers after the user has moved on must not
// paint its (now wrong) titles under the tab that is selected.
let _discoverView = 0;

function switchDiscoverSection(sectionId) {
  _discoverActiveSection = sectionId;
  _discoverView++;
  document.querySelectorAll('.discover-sec-tab').forEach(btn => {
    const active = btn.getAttribute('data-section') === sectionId;
    btn.style.color = active ? 'var(--text)' : 'var(--text3)';
    btn.style.borderBottomColor = active ? 'var(--accent)' : 'transparent';
    // The strip scrolls sideways on phones: keep the chosen tab in view
    if (active && btn.scrollIntoView) btn.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
  const pills = document.getElementById('discover-streaming-pills');
  if (sectionId === 'streaming') {
    if (pills) pills.style.display = 'flex';
    loadStreamingSection();
    return;
  }
  if (sectionId === 'genres') {
    if (pills) { pills.style.display = 'block'; }
    loadGenreSection();
    return;
  }
  if (sectionId === 'missing') {
    // From My Lists: All plus one tab per list (the picker loadListsSection builds).
    if (pills) pills.style.display = 'flex';
    loadListsSection();
    return;
  }
  if (pills) pills.style.display = 'none';
  const section = _discoverSections.find(s => s.id === sectionId);
  if (section) renderDiscoverGrid(section.items);
}

async function loadStreamingSection() {
  const view = ++_discoverView;
  const pills = document.getElementById('discover-streaming-pills');
  const grid = document.getElementById('discover-grid');
  if (!_streamingProviders) {
    try {
      const r = await api('/api/discover/providers');
      _streamingProviders = r.providers || [];
    } catch (e) { _streamingProviders = []; }
    if (view !== _discoverView) return;
  }
  if (!_streamingProviders.length) {
    if (pills) pills.innerHTML = '';
    grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>No streaming services configured.</p></div>';
    return;
  }
  if (!_streamingActiveProvider || !_streamingProviders.find(p => p.slug === _streamingActiveProvider)) {
    _streamingActiveProvider = _streamingProviders[0].slug;
  }
  if (pills) {
    pills.innerHTML = _streamingProviders.map(p => {
      const active = p.slug === _streamingActiveProvider;
      return `<button onclick="selectStreamingProvider('${escapeJS(p.slug)}')" style="padding:6px 14px;border-radius:16px;border:1px solid ${active ? 'var(--accent)' : 'var(--border2)'};background:${active ? 'var(--accent)' : 'var(--bg2)'};color:${active ? '#fff' : 'var(--text3)'};font-size:12px;font-weight:500;cursor:pointer;font-family:'DM Sans',sans-serif">${escapeAttr(p.name)}</button>`;
    }).join('');
  }
  grid.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--text3)"><span class="toast-spinner"></span> Loading…</div>';
  try {
    if (!_activityData) await loadActivity().catch(() => {});
    const data = await api(`/api/discover/streaming?provider=${_streamingActiveProvider}&type=${_discoverType}`);
    if (view !== _discoverView) return;
    renderDiscoverGrid(data.items || []);
  } catch (e) {
    if (view !== _discoverView) return;
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>Failed to load: ${escapeAttr(e.message)}</p></div>`;
  }
}

function selectStreamingProvider(slug) {
  _streamingActiveProvider = slug;
  loadStreamingSection();
}

async function loadGenreSection() {
  const view = ++_discoverView;
  const pills = document.getElementById('discover-streaming-pills');
  const grid = document.getElementById('discover-grid');
  if (!_genreList[_discoverType]) {
    try {
      const r = await api(`/api/discover/genres?type=${_discoverType}`);
      _genreList[_discoverType] = r.genres || [];
    } catch (e) { _genreList[_discoverType] = []; }
    if (view !== _discoverView) return;
  }
  const genres = _genreList[_discoverType];
  if (!genres.length) {
    if (pills) pills.innerHTML = '';
    grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>No genres available.</p></div>';
    return;
  }
  if (!_genreActive || !genres.find(g => g.id === _genreActive)) _genreActive = genres[0].id;
  if (pills) {
    const modeBtn = (m, label) => {
      const on = _genreMode === m;
      return `<button onclick="setGenreMode('${escapeJS(m)}')" style="padding:6px 14px;border-radius:16px;border:1px solid ${on ? 'var(--accent)' : 'var(--border2)'};background:${on ? 'var(--accent)' : 'var(--bg2)'};color:${on ? '#fff' : 'var(--text3)'};font-size:12px;font-weight:600;cursor:pointer;font-family:'DM Sans',sans-serif">${label}</button>`;
    };
    const genrePills = genres.map(g => {
      const active = g.id === _genreActive;
      return `<button onclick="selectGenre(${g.id})" style="padding:6px 14px;border-radius:16px;border:1px solid ${active ? 'var(--accent)' : 'var(--border2)'};background:${active ? 'var(--accent)' : 'var(--bg2)'};color:${active ? '#fff' : 'var(--text3)'};font-size:12px;font-weight:500;cursor:pointer;font-family:'DM Sans',sans-serif">${escapeAttr(g.name)}</button>`;
    }).join('');
    pills.innerHTML =
      `<div style="display:flex;gap:8px;width:100%;margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid var(--border2)">${modeBtn('top_rated','Top Rated')}${modeBtn('new','Newly Released')}</div>` +
      `<div style="display:flex;flex-wrap:wrap;gap:8px">${genrePills}</div>`;
  }
  grid.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--text3)"><span class="toast-spinner"></span> Loading…</div>';
  try {
    if (!_activityData) await loadActivity().catch(() => {});
    const data = await api(`/api/discover/genre?genre_id=${_genreActive}&type=${_discoverType}&mode=${_genreMode}`);
    if (view !== _discoverView) return;
    renderDiscoverGrid(data.items || []);
  } catch (e) {
    if (view !== _discoverView) return;
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>Failed to load: ${escapeAttr(e.message)}</p></div>`;
  }
}

function selectGenre(id) {
  _genreActive = id;
  loadGenreSection();
}

function setGenreMode(m) {
  _genreMode = m;
  loadGenreSection();
}

async function loadListsSection() {
  const view = ++_discoverView;
  const pills = document.getElementById('discover-streaming-pills');
  const grid = document.getElementById('discover-grid');
  if (!_missingLists[_discoverType]) {
    try {
      const r = await api(`/api/discover/lists?type=${_discoverType}`);
      _missingLists[_discoverType] = r.lists || [];
    } catch (e) { _missingLists[_discoverType] = []; }
    if (view !== _discoverView) return;
  }
  const lists = _missingLists[_discoverType];
  const tabs = [{ id: 'all', name: 'All' }].concat(lists.map(l => ({ id: String(l.id), name: l.name })));
  if (!tabs.find(t => t.id === _missingActiveList)) _missingActiveList = 'all';
  if (pills) {
    pills.innerHTML = tabs.map(t => {
      const active = t.id === _missingActiveList;
      return `<button onclick="selectList('${escapeJS(t.id)}')" style="padding:6px 14px;border-radius:16px;border:1px solid ${active ? 'var(--accent)' : 'var(--border2)'};background:${active ? 'var(--accent)' : 'var(--bg2)'};color:${active ? '#fff' : 'var(--text3)'};font-size:12px;font-weight:500;cursor:pointer;font-family:'DM Sans',sans-serif">${escapeAttr(t.name)}</button>`;
    }).join('');
  }
  grid.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--text3)"><span class="toast-spinner"></span> Loading…</div>';
  try {
    if (!_activityData) await loadActivity().catch(() => {});
    const data = await api(`/api/discover/list-missing?list_id=${_missingActiveList}&type=${_discoverType}`);
    if (view !== _discoverView) return;
    renderDiscoverGrid(data.items || []);
  } catch (e) {
    if (view !== _discoverView) return;
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>Failed to load: ${escapeAttr(e.message)}</p></div>`;
  }
}

function selectList(id) {
  _missingActiveList = id;
  loadListsSection();
}

// Live download / unreleased state for a discover item, from /api/activity (_activityData).
// Mirrors the Jellyfin plugin: downloading and awaiting-release items hide the add button.
function _discoverDownloadInfo(tmdbId) {
  if (!tmdbId || !_activityData || !_activityData.downloads) return null;
  return _activityData.downloads.find(d => d.tmdb_id == tmdbId) || null;
}
function _discoverUnreleasedInfo(tmdbId) {
  if (!tmdbId || !_activityData || !_activityData.unreleased) return null;
  return _activityData.unreleased.find(u => u.tmdb_id == tmdbId) || null;
}

function renderDiscoverGrid(items) {
  const grid = document.getElementById('discover-grid');
  if (!items.length) {
    grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>No content in this section</p></div>';
    return;
  }
  grid.innerHTML = items.map(item => {
    const posterSrc = _imgUrl(item.poster_path, 'w185');
    const poster = posterSrc
      ? `<img alt="" src="${escapeAttr(posterSrc)}" loading="lazy" onerror="this.outerHTML='<div class=\\'lib-card-poster-placeholder\\'>◫</div>'">`
      : `<div class="lib-card-poster-placeholder">◫</div>`;
    const tvdbId = item.tvdb_id || 0;
    const tmdbId = item.tmdb_id || 0;
    // Precedence mirrors the plugin: downloading → in library → awaiting release → addable
    const dlInfo = _discoverDownloadInfo(tmdbId);
    const ulInfo = !dlInfo ? _discoverUnreleasedInfo(tmdbId) : null;
    let badge, addBtn = '';
    if (dlInfo) {
      const pct = (dlInfo.progress || 0).toFixed(0);
      const st = dlInfo.status === 'importing' ? 'Importing' : dlInfo.status === 'queued' ? 'Queued' :
        dlInfo.status === 'paused' ? 'Paused' :
        dlInfo.status === 'stuck' ? 'Stuck' : dlInfo.status === 'import_blocked' ? 'Import blocked' : `Downloading ${pct}%`;
      badge = `<span class="badge ${dlInfo.status === 'stuck' ? 'badge-red' : 'badge-accent'}" style="font-size:9px;padding:1px 5px">${st}</span>`;
    } else if (item.in_library) {
      badge = `<span class="badge badge-green" style="font-size:9px;padding:1px 5px">In Library</span>`;
    } else if (ulInfo) {
      badge = `<span class="badge badge-amber" style="font-size:9px;padding:1px 5px">Awaiting Release</span>`;
    } else if (item.requested) {
      badge = `<span class="badge badge-blue" style="font-size:9px;padding:1px 5px">In ${item.media_type === 'series' ? 'Sonarr' : 'Radarr'}</span>`;
    } else {
      badge = `<span class="badge" style="font-size:9px;padding:1px 5px;background:var(--bg3);color:var(--text3)">${item.media_type === 'movie' ? 'Movie' : 'Show'}</span>`;
      addBtn = `<button onclick="event.stopPropagation();showAddToArrModal(${tmdbId},'${escapeJS(item.title)}','${escapeJS(item.year||'')}','${escapeJS(item.poster_path||'')}','${escapeJS(item.media_type)}',${tvdbId})" class="lib-card-add-btn" title="${escapeAttr(_arrAddLabel(item.media_type === 'series'))}">+</button>`;
    }
    const clickHandler = `onclick="showDiscoverDetail(${tmdbId},'${escapeJS(item.media_type)}','${escapeJS(item.title)}','${escapeJS(item.year||'')}','${escapeJS(item.poster_path||'')}',${!!item.in_library},${tvdbId})"`;
    const listTag = item.list_name ? `<div style="font-size:10px;color: var(--accent-text);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeAttr(item.list_name)}</div>` : '';
    return `
      <div class="lib-card" ${clickHandler}>
        <div class="lib-card-poster">
          ${poster}
          <div class="lib-card-source">${badge}</div>
          ${addBtn}
          ${item.in_library ? watchCardButtons(item.jellyfin, item.title) : ''}
        </div>
        <div class="lib-card-info">
          <div class="lib-card-title" role="button" tabindex="0" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();this.click()}" title="${escapeAttr(item.title)}">${escapeAttr(item.title)}</div>
          <div class="lib-card-meta">${escapeAttr(item.year || '—')}</div>
          ${cardScoresLine(item)}
          ${listTag}
        </div>
      </div>`;
  }).join('');
}

async function showDiscoverDetail(tmdbId, mediaType, title, year, posterPath, inLibrary, tvdbId, refresh) {
  const seq = _detailOpening();
  _discoverDetailArgs = [tmdbId, mediaType, title, year, posterPath, inLibrary, tvdbId];
  if (!refresh) {
    showModal('modal-media-detail');
    document.getElementById('detail-title').textContent = 'Loading...';
    document.getElementById('detail-body').innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';
  }

  const isTvdbOnly = !tmdbId && tvdbId;
  try {
    const detailUrl = isTvdbOnly
      ? `/api/discover/detail-tvdb/${tvdbId}`
      : `/api/discover/detail/${mediaType}/${tmdbId}`;
    const data = await api(detailUrl);
    if (seq !== _detailSeq) return;
    const isSeries = mediaType === 'series';
    const arrLabel = isSeries ? 'Sonarr' : 'Radarr';
    const detailTvdbId = data.tvdb_id || tvdbId || 0;
    const detailTmdbId = data.tmdb_id || tmdbId || 0;
    // Use detail response in_library (authoritative) over card-level flag
    const isInLibrary = data.in_library !== undefined ? data.in_library : inLibrary;
    // Live download / unreleased state (from /api/activity) — mirrors the plugin
    const dlInfo = _discoverDownloadInfo(detailTmdbId);
    const ulInfo = !dlInfo ? _discoverUnreleasedInfo(detailTmdbId) : null;
    // "In Library" has to lead somewhere. VOD (.strm) titles used to show the
    // badge and offer only download-again actions, with no way to reach the
    // episodes the user already had.
    const watchBtn = _watchOk(data.jellyfin) ? ` ${watchButtons(data.jellyfin)}` : '';
    let actionBtn;
    if (dlInfo) {
      const pct = (dlInfo.progress || 0).toFixed(0);
      const st = dlInfo.status === 'importing' ? 'Importing…' : dlInfo.status === 'queued' ? 'Queued' :
        dlInfo.status === 'paused' ? 'Paused' :
        dlInfo.status === 'stuck' ? 'Stuck' : dlInfo.status === 'import_blocked' ? 'Import blocked' : `Downloading ${pct}%`;
      const eta = dlInfo.eta ? ` · ETA ${escapeAttr(dlInfo.eta)}` : '';
      // A copy that plays already (a VOD one, a show's earlier episodes) still plays.
      actionBtn = `<span class="badge ${dlInfo.status === 'stuck' ? 'badge-red' : 'badge-accent'}" style="font-size:12px;padding:4px 10px">${st}${eta}</span>${watchBtn}`;
    } else if (isInLibrary && isSeries && (data.library_source === 'sonarr' || data.in_sonarr)) {
      actionBtn = `<span class="badge badge-green" style="font-size:12px;padding:4px 10px">In Library</span>${watchBtn} <button class="btn btn-secondary btn-sm" style="margin-left:6px" onclick="closeModal('modal-media-detail');showManageEpisodesModal(${detailTmdbId},'${escapeJS(data.title||title||'')}','${escapeJS(data.year||year||'')}','${escapeJS(data.poster_path||posterPath||'')}')">Manage Episodes</button>`;
    } else if (isInLibrary && isSeries && data.library_source && data.library_source.startsWith('provider_')) {
      actionBtn = `<span class="badge badge-green" style="font-size:12px;padding:4px 10px">In Library</span>${watchBtn} <button class="btn btn-secondary btn-sm" style="margin-left:6px" onclick="closeModal('modal-media-detail');showDownloadMoreModal(${detailTmdbId},'${escapeJS(data.title||title||'')}','${escapeJS(data.year||year||'')}','${escapeJS(data.poster_path||posterPath||'')}')">Download Remaining Episodes</button>`;
    } else if (isInLibrary) {
      actionBtn = `<span class="badge badge-green" style="font-size:12px;padding:4px 10px">In Library</span>${watchBtn}`;
    } else if (ulInfo) {
      const ulLabel = (ulInfo.release_type && ulInfo.release_type !== 'TBA' && ulInfo.release_date) ? `${ulInfo.release_type} release: ${ulInfo.release_date}` : (ulInfo.release_date || 'No date yet');
      actionBtn = `<span class="badge badge-amber" style="font-size:12px;padding:4px 10px">⏳ Awaiting Release</span> <span style="font-size:12px;color:var(--text3);margin-left:6px">${escapeAttr(ulLabel)}</span>`;
    } else if (data.requested) {
      actionBtn = `<span class="badge badge-blue" style="font-size:12px;padding:4px 10px">In ${isSeries ? 'Sonarr' : 'Radarr'} — searching for release</span>`;
    } else if (data.request && data.request.status === 'pending') {
      const who = (state.requestMode && state.requestMode.approver) || 'your admin';
      actionBtn = `<span class="badge badge-amber" style="font-size:12px;padding:4px 10px">Asked · waiting for ${escapeAttr(who)}</span>`;
    } else {
      const addBtn = `<button class="btn btn-primary btn-sm" onclick="closeModal('modal-media-detail');showAddToArrModal(${detailTmdbId},'${escapeJS(data.title||title||'')}','${escapeJS(data.year||year||'')}','${escapeJS(data.poster_path||posterPath||'')}','${escapeJS(mediaType)}',${detailTvdbId})">${data.request_mode === 'ask' ? 'Request' : `Add to ${arrLabel}`}</button>`;
      const no = data.request && data.request.status === 'declined'
        ? `<div style="font-size:12px;color:var(--text3);margin-bottom:8px">${escapeAttr(data.request.decided_by || 'Your admin')} said no last time${data.request.note ? ': ' + escapeAttr(data.request.note) : '.'}</div>`
        : '';
      actionBtn = no + addBtn;
    }
    document.getElementById('detail-title').textContent = data.title || title || 'Unknown';
    const detailPosterSrc = _imgUrl(data.poster_path, 'w185');
    document.getElementById('detail-body').innerHTML = `
      <div class="detail-layout" style="display:flex;gap:20px">
        ${detailPosterSrc ? `<img alt="" src="${escapeAttr(detailPosterSrc)}" class="detail-poster" style="width:120px;height:180px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
        <div style="flex:1">
          <div style="font-size:13px;color:var(--text2);margin-bottom:12px">${detailMetaLine(data.year || year, data.runtime, data)}</div>
          <p style="font-size:13px;color:var(--text2);line-height:1.6;margin-bottom:16px">${escapeAttr(data.overview || 'No overview available.')}</p>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">
            ${(data.genres||[]).map(g => `<span class="badge badge-gray">${escapeAttr(g)}</span>`).join('')}
          </div>
          <div style="margin-top:8px">
            ${actionBtn}${_trailerBtn(data.trailer_url)}
          </div>
        </div>
      </div>`;
  } catch {
    if (seq !== _detailSeq) return;
    document.getElementById('detail-title').textContent = title || 'Unknown';
    document.getElementById('detail-body').innerHTML = `
      <div class="detail-layout" style="display:flex;gap:20px">
        ${_imgUrl(posterPath, 'w185') ? `<img alt="" src="${escapeAttr(_imgUrl(posterPath, 'w185'))}" class="detail-poster" style="width:120px;height:180px;object-fit:cover;border-radius:6px;flex-shrink:0">` : ''}
        <div style="flex:1">
          <div style="font-size:13px;color:var(--text2);margin-bottom:12px">${escapeAttr(year || '—')}</div>
          <p style="font-size:13px;color:var(--text2)">Could not load details.</p>
        </div>
      </div>`;
  }
}

function setDiscoverType(type, btn) {
  _discoverType = type;
  const searchInput = document.getElementById('discover-search-input');
  if (searchInput) searchInput.placeholder = type === 'music' ? 'Artist, album or song…' : 'Search TMDB…';
  // Reset server sections between Movies/TV, but keep the streaming section pinned.
  if (['streaming', 'genres', 'missing'].indexOf(_discoverActiveSection) === -1) _discoverActiveSection = null;
  document.querySelectorAll('#discover-tab-browse .filter-btn').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  if (_discoverSearchQuery) {
    doDiscoverSearch(_discoverSearchQuery);
  } else {
    loadDiscover();
  }
}

let _discoverSearchQuery = '';
let _discoverSearchTimeout = null;

function onDiscoverSearchInput(input) {
  const q = input.value.trim();
  const clearBtn = document.getElementById('discover-search-clear');
  if (clearBtn) clearBtn.style.display = q ? 'block' : 'none';
  if (_discoverSearchTimeout) clearTimeout(_discoverSearchTimeout);
  if (!q) {
    _discoverSearchQuery = '';
    loadDiscover();
    return;
  }
  // Music searches go to MusicBrainz (one request per second), so wait for a pause in typing.
  _discoverSearchTimeout = setTimeout(() => {
    _discoverSearchQuery = q;
    doDiscoverSearch(q);
  }, _discoverType === 'music' ? 800 : 400);
}

function clearDiscoverSearch() {
  const input = document.getElementById('discover-search-input');
  if (input) input.value = '';
  const clearBtn = document.getElementById('discover-search-clear');
  if (clearBtn) clearBtn.style.display = 'none';
  _discoverSearchQuery = '';
  loadDiscover();
}

async function doDiscoverSearch(query) {
  const view = ++_discoverView;
  if (_discoverType === 'music' && typeof musicSearch === 'function') return musicSearch(query);
  const grid = document.getElementById('discover-grid');
  const tabsEl = document.getElementById('discover-section-tabs');
  if (tabsEl) tabsEl.innerHTML = '';
  grid.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--text3)"><span class="toast-spinner"></span> Searching…</div>';
  try {
    const data = await api(`/api/discover/search?q=${encodeURIComponent(query)}&type=${_discoverType}`);
    if (view !== _discoverView) return;
    const items = data.items || [];
    if (!items.length) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>No results for "${escapeAttr(query)}"</p></div>`;
      return;
    }
    renderDiscoverGrid(items);
  } catch (e) {
    if (view !== _discoverView) return;
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:40px"><p>Search failed: ${escapeAttr(e.message)}</p></div>`;
  }
}

// ══════════════════════════════════════════════════════════════════════════
// ── LIVE TV PAGE ─────────────────────────────────────────────────────────
// ══════════════════════════════════════════════════════════════════════════

const liveState = {
  providerId: null,
  groups: [],
  chPage: 1,
  chPerPage: 100,
  chSearch: '',
  chGroupFilter: '',
  chEpgFilter: '',
  syncPollTimer: null,
  dirtyChannels: {},  // persists across page/search/filter changes
};

async function loadLiveTV() {
  const noProvEl = document.getElementById('live-no-provider');
  const tabsEl = document.querySelector('#page-live-tv .live-tabs');
  const panels = document.querySelectorAll('#page-live-tv .live-tab-panel');
  const pick = document.getElementById('live-provider-pick');
  const sel = document.getElementById('live-provider-select');

  try {
    // Every provider with "Use for Live TV" on; with more than one, a picker
    // says whose channels are shown.
    const providers = await api('/api/providers');
    const live = providers.filter(p => p.live_tv_enabled);
    if (live.length) {
      if (!live.some(p => p.id === liveState.providerId)) liveState.providerId = live[0].id;
      if (pick && sel) {
        pick.style.display = live.length > 1 ? 'flex' : 'none';
        sel.innerHTML = live.map(p => `<option value="${p.id}">${escapeAttr(p.name)}</option>`).join('');
        sel.value = String(liveState.providerId);
      }
      if (noProvEl) noProvEl.style.display = 'none';
      if (tabsEl) tabsEl.style.display = 'flex';
      panels.forEach(p => p.style.display = '');

      liveState.dirtyChannels = {};  // Reset pending changes on fresh page load
      const active = document.querySelector('#page-live-tv .live-tab-panel.active')?.id || '';
      if (active === 'live-panel-pool') loadLivePool();
      if (active === 'live-panel-new') loadNewGroups();
      if (active === 'live-panel-more') loadLiveMore();
      if (active === 'live-panel-channels') { await loadLiveGroups(); await loadLiveChannels(); }
    } else {
      liveState.providerId = null;
      if (pick) pick.style.display = 'none';
      if (noProvEl) noProvEl.style.display = '';
      if (tabsEl) tabsEl.style.display = 'none';
      panels.forEach(p => p.style.display = 'none');
      // No IPTV provider, but YouTube channels can still be Live TV channels:
      // show the Channels tab so they are not invisible on this page.
      if (await loadLiveYouTubeChannels()) {
        if (tabsEl) tabsEl.style.display = 'flex';
        const chPanel = document.getElementById('live-panel-channels');
        if (chPanel) chPanel.style.display = '';
        showLiveTab('channels');
      }
    }
  } catch (e) {
    if (noProvEl) {
      noProvEl.style.display = '';
      noProvEl.textContent = `Failed to load: ${e.message}`;
    }
  }
}

// ── Tab switching ─────────────────────────────────────────────────────────

function showLiveTab(name) {
  const page = document.getElementById('page-live-tv');
  page.querySelectorAll('[data-livetab]').forEach(t => t.classList.remove('active'));
  page.querySelectorAll('.live-tab-panel').forEach(p => p.classList.remove('active'));
  page.querySelector(`[data-livetab="${name}"]`)?.classList.add('active');
  document.getElementById(`live-panel-${name}`)?.classList.add('active');

  if (name === 'channels') { loadLiveGroups(); loadLiveChannels(); }
  if (name === 'pool') loadLivePool();
  if (name === 'more') loadLiveMore();
  if (name === 'new') loadNewGroups();
  // The provider's own list is opened from More: More stays the tab lit for it
  if (name === 'channels') page.querySelector('[data-livetab="more"]')?.classList.add('active');
}

// More: Jellyfin's setup, the region, space for recordings, the channel checker, pictures for recordings.
function loadLiveMore() {
  loadLiveSetup();
  _poolLoadRegion();
  if (typeof recSpaceLoad === 'function') recSpaceLoad();
  checkerLoad();
  if (typeof recArtLoad === 'function') recArtLoad();
  guideSrcLoad();
}

// Extra TV guides (#960): GET/POST /api/live/guide-sources, POST …/{id}/sync, DELETE …/{id}
let _guideSrcPoll = null;
function _guideSrcAgo(iso) {
  const min = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (min < 2) return 'just now';
  if (min < 90) return `${min} min ago`;
  const h = Math.round(min / 60);
  return h < 36 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}

function _guideSrcLine(s) {
  if (!s.last_ok_at && !s.error) return { text: 'Reading it…', bad: false };
  const parts = [];
  if (s.last_ok_at) {
    const n = s.filled || 0;
    parts.push(`${n} channel${n === 1 ? '' : 's'} take${n === 1 ? 's' : ''} listings from it`);
    parts.push(`${(s.channels || 0).toLocaleString()} in it`);
    parts.push(`read ${_guideSrcAgo(s.last_ok_at)}`);
  }
  if (s.error) parts.push(`last try failed: ${s.error}${s.last_ok_at ? ', its last listings are kept' : ''}`);
  return { text: parts.join(' · '), bad: !!s.error || s.stale };
}

async function guideSrcLoad() {
  const el = document.getElementById('guide-src-list');
  if (!el) return;
  let d;
  try { d = await api('/api/live/guide-sources'); } catch (e) { return; }
  const list = d.sources || [];
  el.innerHTML = list.map(s => {
    const line = _guideSrcLine(s);
    return `<div class="guide-src">
      <div class="guide-src-text"><div class="guide-src-name" title="${escapeAttr(s.name)}">${escapeAttr(s.name)}</div>
        <div class="guide-src-sub${line.bad ? ' bad' : ''}">${escapeAttr(line.text)}</div></div>
      <button class="btn btn-secondary btn-sm" onclick="guideSrcSync(${s.id}, this)">Update</button>
      <button class="btn btn-secondary btn-sm" onclick="guideSrcRemove(${s.id}, this)">Remove</button>
    </div>`;
  }).join('');
  clearTimeout(_guideSrcPoll);
  const reading = list.some(s => (!s.last_ok_at && !s.error) || s.reading);
  if (reading && document.getElementById('live-panel-more')?.classList.contains('active')) {
    _guideSrcPoll = setTimeout(guideSrcLoad, 3000);
  }
}

async function guideSrcAdd(btn) {
  const input = document.getElementById('guide-src-url');
  const url = (input?.value || '').trim();
  if (!url) { toast('Paste the TV guide’s address first', 'warning'); return; }
  btn.disabled = true;
  try {
    await api('/api/live/guide-sources', { method: 'POST', body: { url } });
    input.value = '';
    toast('Added. Tentacle reads it now; its listings show in the guide in a minute or two.', 'success');
  } catch (e) {
    if (!e.sessionExpired) toast(e.message, 'error');
  } finally {
    btn.disabled = false;
  }
  guideSrcLoad();
}

async function guideSrcSync(id, btn) {
  btn.disabled = true;
  try {
    await api(`/api/live/guide-sources/${id}/sync`, { method: 'POST' });
    toast('Reading it again…', 'success', 2500);
  } catch (e) {
    if (!e.sessionExpired) toast(e.message, 'error');
  } finally {
    btn.disabled = false;
  }
  setTimeout(guideSrcLoad, 1500);
}

async function guideSrcRemove(id, btn) {
  if (!confirm('Remove this TV guide? Channels that take listings from it lose them (they go back to the provider’s guide, if it has any).')) return;
  btn.disabled = true;
  try {
    await api(`/api/live/guide-sources/${id}`, { method: 'DELETE' });
    toast('Removed', 'success', 2500);
  } catch (e) {
    if (!e.sessionExpired) toast(e.message, 'error');
  }
  guideSrcLoad();
}

// Channel checker (GET /api/live/checker/status, PUT /api/live/checker/enabled)
function _checkerText(d) {
  if (d.paused_by_admin) return 'Paused by admin. No channel is opened; the last results stay.';
  const p = d.pool || {};
  const counts = p.total ? ` ${p.works || 0} of ${p.total} channels work, ${p.broken || 0} don’t.` : '';
  if (d.state === 'checking' && d.current) return `On. Checking ${d.current.name} now.` + counts;
  if (d.state === 'paused' && d.paused_reason) return `On, waiting: ${d.paused_reason}.` + counts;
  return 'On.' + counts;
}

async function checkerLoad() {
  const btn = document.getElementById('checker-toggle');
  const el = document.getElementById('checker-status');
  if (!btn || !el) return;
  try {
    const d = await api('/api/live/checker/status');
    _setLiveToggle(btn, !d.paused_by_admin);
    el.textContent = _checkerText(d);
  } catch (e) {
    el.textContent = 'Couldn’t read this: ' + (e.message || e);
  }
}

async function checkerToggle() {
  const btn = document.getElementById('checker-toggle');
  const el = document.getElementById('checker-status');
  if (!btn || btn.disabled) return;
  const on = !btn.classList.contains('on');
  btn.disabled = true;
  _setLiveToggle(btn, on);
  try {
    const d = await api('/api/live/checker/enabled', { method: 'PUT', body: JSON.stringify({ enabled: on }) });
    _setLiveToggle(btn, !d.paused_by_admin);
    el.textContent = _checkerText(d);
  } catch (e) {
    _setLiveToggle(btn, !on);
    el.textContent = 'Not saved: ' + (e.message || e);
  } finally {
    btn.disabled = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('checker-toggle')?.addEventListener('click', checkerToggle);
});

// ── Groups ────────────────────────────────────────────────────────────────

// The groups are chosen on the provider's card (sources.js); here they fill
// the Channels filter.
async function loadLiveGroups() {
  if (!liveState.providerId) return;
  try {
    const data = await api(`/api/live/groups?provider_id=${liveState.providerId}`);
    liveState.groups = data.groups || [];
    populateGroupFilter(liveState.groups);
  } catch (e) { /* the filter just lists nothing */ }
}

// A Live TV on/off switch: its look and what a screen reader announces.
function _setLiveToggle(btn, on) {
  btn.classList.toggle('on', !!on);
  btn.setAttribute('aria-pressed', on ? 'true' : 'false');
}

function populateGroupFilter(groups) {
  const sel = document.getElementById('live-ch-group-filter');
  if (!sel) return;
  const enabledGroups = groups.filter(g => g.enabled).sort((a, b) => a.name.localeCompare(b.name));
  sel.innerHTML = '<option value="">All Groups</option>' +
    enabledGroups.map(g => `<option value="${escapeAttr(g.name)}">${escapeAttr(g.name)} (${g.channel_count || 0})</option>`).join('');
}

// ── Channels ──────────────────────────────────────────────────────────────

async function loadLiveChannels() {
  loadLiveYouTubeChannels();
  if (!liveState.providerId) return;
  const params = new URLSearchParams({
    provider_id: liveState.providerId,
    page: liveState.chPage,
    per_page: liveState.chPerPage,
  });
  if (liveState.chSearch) params.set('search', liveState.chSearch);
  if (liveState.chGroupFilter) params.set('group', liveState.chGroupFilter);
  if (liveState.chEpgFilter) params.set('has_epg', liveState.chEpgFilter === 'has_epg' ? 'true' : 'false');

  try {
    const data = await api(`/api/live/channels?${params}`);
    renderLiveChannels(data.channels, data.total);
    renderChPagination(data.total, data.page, data.per_page);
    // Show EPG status
    const status = await api('/api/live/status');
    const epgEl = document.getElementById('live-epg-status');
    if (epgEl && !epgEl.innerHTML.includes('Downloading')) {
      epgEl.textContent = status.epg_programs
        ? `${status.epg_programs.toLocaleString()} programmes in the TV guide`
        : 'No TV guide yet: Update TV guide downloads it';
    }
  } catch (e) {
    document.getElementById('live-channels').innerHTML =
      `<div style="padding:20px;color:var(--text3);font-size:13px">No channels. Switch on channel groups on the provider&rsquo;s card (IPTV providers).</div>`;
  }
}

// ── YouTube channels on the Live TV page ──────────────────────────────────
// Added on the YouTube page; listed here because that is where every other
// Live TV channel is, and where one can be switched on or off later. Returns
// how many are currently on Live TV.
async function loadLiveYouTubeChannels() {
  const card = document.getElementById('live-youtube-card');
  const el = document.getElementById('live-youtube-list');
  if (!card || !el) return 0;
  let channels = [];
  try { channels = await api('/api/youtube/channels'); } catch { channels = []; }
  if (!channels.length) { card.style.display = 'none'; return 0; }

  const on = channels.filter(c => c.live_enabled);
  const off = channels.filter(c => !c.live_enabled);
  card.style.display = '';
  document.getElementById('live-youtube-count').textContent = `(${on.length} on Live TV)`;
  el.innerHTML = [...on, ...off].map(c => `
    <div class="live-ch-row">
      ${c.avatar_url ? `<img alt="" class="live-ch-logo" src="${escapeAttr(c.avatar_url)}" loading="lazy" onerror="this.style.display='none'">` : '<div class="live-ch-logo"></div>'}
      <span class="live-ch-name">${escapeAttr(c.title)}${c.live_enabled ? ytLiveState(c) : ''}</span>
      <span class="live-ch-group">${c.live_enabled ? `Channel ${escapeAttr(String(c.guide_number || ''))}` : 'not on Live TV'}</span>
      <span class="live-ch-epg-badge ${c.guide_programmes ? 'has-epg' : 'no-epg'}">${c.guide_programmes ? `${c.guide_programmes} in guide` : 'No guide entries'}</span>
      <button type="button" class="live-toggle ${c.live_enabled ? 'on' : ''}" aria-label="Show ${escapeAttr(c.title || '')} in Live TV" aria-pressed="${c.live_enabled ? 'true' : 'false'}" onclick="toggleLiveYouTube(${c.id}, ${!c.live_enabled})" style="flex-shrink:0"></button>
    </div>`).join('');
  return on.length;
}

async function toggleLiveYouTube(id, enabled) {
  try {
    await api(`/api/youtube/channels/${id}/live`, { method: 'POST', body: { enabled } });
    toast(enabled
      ? 'Added to Live TV — looking for its streams, then Jellyfin\'s guide is refreshed'
      : 'Removed from Live TV — Jellyfin\'s guide is being refreshed', 'info', 6000);
    loadLiveYouTubeChannels();
  } catch (e) {
    toast(e.message, 'error');
  }
}

function renderLiveChannels(channels, total) {
  const el = document.getElementById('live-channels');
  document.getElementById('live-ch-count').textContent = total ? `(${total})` : '';

  if (!channels || !channels.length) {
    el.innerHTML = `<div style="padding:20px;color:var(--text3);font-size:13px">No channels. Switch on channel groups on the provider&rsquo;s card (IPTV providers).</div>`;
    return;
  }

  liveState.pageChannels = channels;
  liveState.lastToggledChIdx = null;

  // Apply pending dirty overrides so toggled channels stay correct across page/search changes
  for (const ch of channels) {
    if (ch.id in liveState.dirtyChannels) {
      ch.enabled = liveState.dirtyChannels[ch.id];
    }
  }

  el.innerHTML = channels.map((ch, i) => `
    <div class="live-ch-row" data-ch-idx="${i}">
      ${ch.logo_url ? `<img alt="" class="live-ch-logo" src="${escapeAttr(logoSrc(ch.logo_url))}" loading="lazy" onerror="this.style.display='none'">` : `<div class="live-ch-logo"></div>`}
      <span class="live-ch-name">${escapeAttr(ch.name)}${ch.custom_name ? ` <span style="color:var(--text3);font-size:11px">(${escapeAttr(ch.provider_name)})</span>` : ''}</span>
      <span class="live-ch-group">${escapeAttr(ch.group_title || '')}</span>
      <button type="button" class="live-ch-epg-badge ${ch.has_epg_data ? 'has-epg' : 'no-epg'}" title="${escapeAttr(_liveGuideTitle(ch))}" onclick="setLiveChannelGuideId(${i})">${ch.has_epg_data ? (ch.epg_match === 'name' ? 'Guide (by name)' : ch.epg_match === 'override' ? 'Guide (set)' : 'In guide') : 'Not in guide'}</button>
      <button class="btn btn-secondary btn-sm live-ch-rename" title="Rename this channel in Jellyfin's guide" onclick="renameLiveChannel(${i})" style="flex-shrink:0">Rename</button>
      <button type="button" class="live-toggle ${ch.enabled ? 'on' : ''}" aria-label="Show ${escapeAttr(ch.name || '')} in Live TV" aria-pressed="${ch.enabled ? 'true' : 'false'}" onclick="toggleLiveChannel(${i}, this, event)" style="flex-shrink:0"></button>
    </div>`).join('');
}

// A custom name is kept across channel syncs (which rewrite the provider's
// name every time) and is what Jellyfin's guide shows. Blank puts it back.
// How the channel's guide was found (#141): the admin's own id, a match on
// the channel's name, or the provider's tvg-id.
function _liveGuideTitle(ch) {
  const how = { override: 'set by you', name: 'matched by channel name', 'tvg-id': "the provider's tvg-id" };
  const lines = [];
  if (ch.guide_epg_id) lines.push(`Guide id: ${ch.guide_epg_id} (${how[ch.epg_match] || 'unknown'})`);
  else lines.push(ch.epg_channel_id ? `tvg-id ${ch.epg_channel_id} is not in the guide feed` : 'No tvg-id and no match by name');
  if (!ch.has_epg_data && ch.guide_epg_id) lines.push('No programmes stored for it yet');
  lines.push('Click to set the guide id yourself');
  return lines.join('\n');
}

// The XMLTV channel id to take this channel's guide from. Kept across channel
// syncs; blank goes back to matching by tvg-id, then by name.
async function setLiveChannelGuideId(idx) {
  const ch = liveState.pageChannels[idx];
  if (!ch) return;
  const entered = prompt(`Guide id (XMLTV channel id) for "${ch.provider_name}".\nLeave blank to match automatically (tvg-id, then channel name):`, ch.epg_id_override || '');
  if (entered === null) return;
  try {
    await api(`/api/live/channels/${ch.id}`, { method: 'PUT', body: { epg_id_override: entered } });
    toast(entered.trim() ? `Guide id set — applied at the next guide sync` : 'Back to automatic matching — applied at the next guide sync', 'success');
    loadLiveChannels();
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function renameLiveChannel(idx) {
  const ch = liveState.pageChannels[idx];
  if (!ch) return;
  const entered = prompt(`Name for "${ch.provider_name}" in the guide (leave blank to use the provider's name):`, ch.custom_name || '');
  if (entered === null) return;
  try {
    await api(`/api/live/channels/${ch.id}`, { method: 'PUT', body: { custom_name: entered } });
    toast(entered.trim() ? `Renamed to "${entered.trim()}" — Jellyfin shows it after its next guide refresh` : 'Provider name restored', 'success');
    loadLiveChannels();
  } catch (e) {
    toast(e.message, 'error');
  }
}

function renderChPagination(total, page, perPage) {
  const el = document.getElementById('live-ch-pagination');
  const totalPages = Math.ceil(total / perPage);
  if (totalPages <= 1) { el.innerHTML = ''; return; }

  let html = '';
  if (page > 1) html += `<button class="btn btn-secondary btn-sm" onclick="liveChPage(${page - 1})">← Prev</button>`;
  html += `<span style="font-size:12px;color:var(--text3);align-self:center">Page ${page} of ${totalPages}</span>`;
  if (page < totalPages) html += `<button class="btn btn-secondary btn-sm" onclick="liveChPage(${page + 1})">Next →</button>`;
  el.innerHTML = html;
}

function liveChPage(page) {
  liveState.chPage = page;
  loadLiveChannels();
}

function searchLiveChannels() {
  liveState.chSearch = document.getElementById('live-ch-search')?.value || '';
  liveState.chPage = 1;
  loadLiveChannels();
}

function filterLiveChannels() {
  liveState.chGroupFilter = document.getElementById('live-ch-group-filter')?.value || '';
  liveState.chPage = 1;
  loadLiveChannels();
}

function filterLiveChannelsByEpg() {
  liveState.chEpgFilter = document.getElementById('live-ch-epg-filter')?.value || '';
  liveState.chPage = 1;
  loadLiveChannels();
}

function toggleLiveChannel(idx, btn, evt) {
  const ch = liveState.pageChannels[idx];
  if (!ch) return;
  const isOn = btn.classList.contains('on');
  const enabled = !isOn;

  // Shift-click: range toggle
  if (evt && evt.shiftKey && liveState.lastToggledChIdx != null) {
    const from = Math.min(liveState.lastToggledChIdx, idx);
    const to = Math.max(liveState.lastToggledChIdx, idx);
    for (let i = from; i <= to; i++) {
      const c = liveState.pageChannels[i];
      c.enabled = enabled;
      liveState.dirtyChannels[c.id] = enabled;
      const row = document.querySelector(`.live-ch-row[data-ch-idx="${i}"] .live-toggle`);
      if (row) _setLiveToggle(row, enabled);
    }
    liveState.lastToggledChIdx = idx;
    _updateDirtyBadge();
    return;
  }

  liveState.lastToggledChIdx = idx;
  ch.enabled = enabled;
  liveState.dirtyChannels[ch.id] = enabled;
  _setLiveToggle(btn, enabled);
  _updateDirtyBadge();
}

function toggleAllChannels(enabled) {
  if (!liveState.pageChannels || !liveState.pageChannels.length) return;
  liveState.pageChannels.forEach((ch, i) => {
    ch.enabled = enabled;
    liveState.dirtyChannels[ch.id] = enabled;
    const row = document.querySelector(`.live-ch-row[data-ch-idx="${i}"] .live-toggle`);
    if (row) _setLiveToggle(row, enabled);
  });
  _updateDirtyBadge();
}

async function saveLiveChannels() {
  const dirty = liveState.dirtyChannels || {};
  const enableIds = Object.entries(dirty).filter(([, v]) => v).map(([k]) => parseInt(k));
  const disableIds = Object.entries(dirty).filter(([, v]) => !v).map(([k]) => parseInt(k));
  if (!enableIds.length && !disableIds.length) { toast('No changes to save'); return; }
  toast('Saving channels...', 'info');
  try {
    if (enableIds.length) await api('/api/live/channels/bulk', { method: 'POST', body: { channel_ids: enableIds, enabled: true } });
    if (disableIds.length) await api('/api/live/channels/bulk', { method: 'POST', body: { channel_ids: disableIds, enabled: false } });
    liveState.dirtyChannels = {};
    _updateDirtyBadge();
    toast(`Saved ${enableIds.length + disableIds.length} channel changes`);
  } catch (e) {
    toast(`Failed: ${e.message}`, 'error');
  }
}

function _updateDirtyBadge() {
  const count = Object.keys(liveState.dirtyChannels).length;
  const btn = document.getElementById('live-save-ch-btn');
  if (btn) btn.textContent = count ? `Save Channels (${count})` : 'Save Channels';
}

// ── Sync actions ──────────────────────────────────────────────────────────

async function liveSyncChannels() {
  if (!liveState.providerId) { toast('No provider configured', 'error'); return; }
  try {
    const res = await api(`/api/live/sync-channels/${liveState.providerId}`, { method: 'POST' });
    if (!res.success) { toast(res.message, 'error'); return; }
    toast(res.message || 'Channel sync started', 'info');
    startSyncPoll();
  } catch (e) {
    toast(`Sync failed: ${e.message}`, 'error');
  }
}

async function liveSyncEpg() {
  if (!liveState.providerId) { toast('No provider configured', 'error'); return; }
  try {
    const res = await api(`/api/live/sync-epg/${liveState.providerId}`, { method: 'POST' });
    toast(plainWords(res.message || 'TV guide update started'), 'info');
    startEpgPoll();
  } catch (e) {
    toast(`TV guide update failed: ${plainWords(e.message)}`, 'error');
  }
}

function stopLivePolling() {
  if (liveState.epgPollTimer) { clearInterval(liveState.epgPollTimer); liveState.epgPollTimer = null; }
  if (liveState.syncPollTimer) { clearInterval(liveState.syncPollTimer); liveState.syncPollTimer = null; }
}

function startEpgPoll() {
  if (liveState.epgPollTimer) clearInterval(liveState.epgPollTimer);
  const statusEl = document.getElementById('live-epg-status');

  liveState.epgPollTimer = setInterval(async () => {
    try {
      const s = await api(`/api/live/sync-status?provider_id=${liveState.providerId}`);
      if (s.phase !== 'epg') return; // different sync running
      statusEl.innerHTML = `<span style="color:var(--amber)">${escapeAttr(plainWords(s.message || 'Updating…'))}</span>` +
        (s.progress != null ? ` <div class="live-progress" style="width:120px;display:inline-block;vertical-align:middle;margin-left:6px"><div class="live-progress-bar" style="width:${s.progress}%"></div></div>` : '');

      if (s.status === 'complete') {
        clearInterval(liveState.epgPollTimer);
        statusEl.innerHTML = `<span style="color:var(--green)">${escapeAttr(plainWords(s.message))}</span>`;
        toast('TV guide updated', 'success');
        // Auto-refresh Jellyfin guide if server address is configured
        try {
          const settings = await api('/api/settings/raw');
          if (settings['live_setup_host'] || settings['youtube_base_url']) {
            api('/api/live/refresh-guide', { method: 'POST' }).then(() => {
              toast('Jellyfin guide refresh triggered', 'info');
            }).catch(() => {});
          }
        } catch (e) {}
      } else if (s.status === 'error') {
        clearInterval(liveState.epgPollTimer);
        statusEl.innerHTML = `<span style="color:var(--red)">${escapeAttr(plainWords(s.message))}</span>`;
        toast('TV guide update failed', 'error');
      }
    } catch (e) {
      clearInterval(liveState.epgPollTimer);
    }
  }, 2000);
}

function startSyncPoll() {
  if (liveState.syncPollTimer) clearInterval(liveState.syncPollTimer);
  const statusEl = document.getElementById('live-sync-status');

  liveState.syncPollTimer = setInterval(async () => {
    try {
      const s = await api(`/api/live/sync-status?provider_id=${liveState.providerId}`);
      statusEl.innerHTML = `${escapeAttr(plainWords(s.message || ''))} ${s.progress != null ? `<div class="live-progress" style="width:120px;display:inline-block;vertical-align:middle;margin-left:6px"><div class="live-progress-bar" style="width:${s.progress}%"></div></div>` : ''}`;

      // Channel sync chains into EPG sync automatically — handle EPG completion here too
      if (s.phase === 'epg' && s.status === 'complete') {
        clearInterval(liveState.syncPollTimer);
        liveState.syncPollTimer = null;
        toast(plainWords(s.message), 'success');
        setTimeout(() => { statusEl.textContent = ''; }, 3000);
        loadLiveTV();
        // Auto-refresh Jellyfin guide if server address is configured
        try {
          const settings = await api('/api/settings/raw');
          if (settings['live_setup_host'] || settings['youtube_base_url']) {
            api('/api/live/refresh-guide', { method: 'POST' }).then(() => {
              toast('Jellyfin guide refresh triggered', 'info');
            }).catch(() => {});
          }
        } catch (e) {}
      } else if (s.phase === 'epg' && s.status === 'error') {
        clearInterval(liveState.syncPollTimer);
        liveState.syncPollTimer = null;
        toast('TV guide update failed: ' + plainWords(s.message), 'error');
        setTimeout(() => { statusEl.textContent = ''; }, 5000);
        loadLiveTV();
      } else if (s.phase === 'complete') {
        clearInterval(liveState.syncPollTimer);
        liveState.syncPollTimer = null;
        toast(s.message, 'success');
        setTimeout(() => { statusEl.textContent = ''; }, 3000);
        loadLiveTV();
      } else if (s.phase === 'error') {
        clearInterval(liveState.syncPollTimer);
        liveState.syncPollTimer = null;
        toast(s.message, 'error');
        setTimeout(() => { statusEl.textContent = ''; }, 5000);
      }
    } catch (e) {
      clearInterval(liveState.syncPollTimer);
      liveState.syncPollTimer = null;
      statusEl.textContent = '';
    }
  }, 1500);
}

// ── GLOBAL EXPORTS ────────────────────────────────────────────────────────
// All functions referenced via onclick="" in HTML must be on window.
// ══════════════════════════════════════════════════════════════════════════
// ── Notification toggle (Home Screen tab) ──
async function loadNotificationState() {
  const checkbox = document.getElementById('notif-enabled-checkbox');
  if (!checkbox) return;
  try {
    const data = await api('/api/notifications');
    const enabled = data.notifications_enabled !== false;
    checkbox.checked = enabled;
    updateNotifSlider(enabled);
    // Admins: other people's downloads (absent for everyone else).
    const row = document.getElementById('notif-others-row');
    if (row) row.style.display = 'show_others_downloads' in data ? 'flex' : 'none';
    if ('show_others_downloads' in data) {
      document.getElementById('notif-others-checkbox').checked = data.show_others_downloads;
      _slider('notif-others-slider', data.show_others_downloads);
    }
  } catch { /* unknown: leave the switch as it was */ }
}

function _slider(id, on) {
  const slider = document.getElementById(id);
  const track = slider?.previousElementSibling;
  if (slider) slider.style.transform = on ? 'translateX(18px)' : 'translateX(0)';
  if (track) track.style.background = on ? 'var(--accent)' : 'var(--bg3)';
}

async function toggleOthersDownloads(checked) {
  _slider('notif-others-slider', checked);
  try {
    await api('/api/notifications/others', { method: 'PUT', body: { show: checked } });
    toast(checked ? 'Your Activity shows everyone’s downloads' : 'Your Activity shows only your own downloads');
  } catch (e) {
    _slider('notif-others-slider', !checked);
    document.getElementById('notif-others-checkbox').checked = !checked;
    toast(e.message, 'error');
  }
}

function updateNotifSlider(enabled) {
  const slider = document.getElementById('notif-slider');
  const track = slider?.previousElementSibling;
  if (slider) slider.style.transform = enabled ? 'translateX(18px)' : 'translateX(0)';
  if (track) track.style.background = enabled ? 'var(--accent)' : 'var(--bg3)';
}

async function toggleNotificationsFromCheckbox(checked) {
  updateNotifSlider(checked);
  const checkbox = document.getElementById('notif-enabled-checkbox');
  try {
    // The route flips what is saved, which another tab may have changed: ask
    // again when the answer is not what this person picked.
    let r = await api('/api/notifications/toggle', { method: 'POST' });
    if (r.notifications_enabled !== checked) r = await api('/api/notifications/toggle', { method: 'POST' });
    checkbox.checked = r.notifications_enabled;
    updateNotifSlider(r.notifications_enabled);
  } catch (e) {
    checkbox.checked = !checked;
    updateNotifSlider(!checked);
    toast(e.message, 'error');
  }
}

// ── Continue Watching: "Next episodes" ──
let homeIncludeNextUp = true;

async function saveMergeContinueWatching(checked) {
  homeIncludeNextUp = checked;
  try {
    const r = await api(homeUrl('/api/smartlists/merge-continue-watching'), { method: 'POST', body: { enabled: checked } });
    homeChangedByMe();
    // Switched on, the Next Up row leaves: its episodes are in Continue Watching now
    if (r && r.removed_next_up) loadHomeScreen();
    toast(checked
      ? (r && r.removed_next_up ? 'Next episodes show in Continue Watching (the Next Up row is gone)' : 'Next episodes show in Continue Watching')
      : 'Continue Watching shows only what you started · Next Up can be added as a row', 'success');
  } catch (e) {
    homeIncludeNextUp = !checked;
    renderHomeRows();
    toast('Failed to save setting', 'error');
  }
}

// ═══════════════════════════════════════════════════════════════════════════
// Health page — housekeeping, downloads & audit trail
// ═══════════════════════════════════════════════════════════════════════════

function loadHealthPage() {
  // What needs a look first: the problem notices and the counts behind the
  // sidebar badge, then downloads, missing, streams, duplicates, folders, the log.
  if (typeof loadArrProblems === 'function') loadArrProblems();
  if (typeof loadProviderProblems === 'function') loadProviderProblems();
  if (typeof loadHealthAlerts === 'function') loadHealthAlerts();
  loadLibSyncSummary();
  loadDuplicates();
  if (typeof loadPathStatus === 'function') loadPathStatus();
  loadHealthDownloads();
  loadHealthMissing();
  loadHealthStreams();
  loadHealthLog();
  startHealthPolling();
}

// ── Stream health ───────────────────────────────────────────────────────────

function toggleHealthStreamsAll() {
  const el = document.getElementById('health-streams');
  if (!el) return;
  el.dataset.all = el.dataset.all === '1' ? '' : '1';
  loadHealthStreams();
}

async function loadHealthStreams() {
  const el = document.getElementById('health-streams');
  const summaryEl = document.getElementById('health-streams-summary');
  if (!el) return;
  try {
    const data = await api('/api/health/streams');
    const entries = data.entries || [];
    const countEl = document.getElementById('health-streams-count');
    if (countEl) countEl.textContent = entries.length ? `(${entries.length} dead)` : '';
    if (summaryEl) {
      const lr = data.last_run;
      summaryEl.textContent = lr
        ? `Last sweep: ${timeAgo(_healthDate(lr.at))} — ${lr.probed} probed, ${lr.new_bad} new dead, ${lr.cleared} recovered`
        : 'No sweep has run yet — runs nightly, or trigger one now';
    }
    if (!entries.length) {
      el.innerHTML = '<div class="empty-state"><p>No dead streams detected</p></div>';
      return;
    }
    // A long list folds: the first few, then "Show all"
    const SHOWN = 5;
    const showAll = el.dataset.all === '1';
    const listed = showAll ? entries : entries.slice(0, SHOWN);
    const rows = listed.map(e => {
      const name = escapeHtml(e.title) + (e.episode ? ` <span style="color:var(--text3)">${escapeHtml(e.episode)}</span>` : '');
      const first = _healthDate(e.first_failed_at);
      const last = _healthDate(e.last_checked_at);
      return `<tr>
        <td>${name}</td>
        <td><span class="badge badge-accent" style="font-size:10px">${e.media_type === 'movie' ? 'Movie' : 'Series'}</span></td>
        <td style="white-space:nowrap;color:var(--text3);font-size:12px">${first ? timeAgo(first) : '—'}</td>
        <td style="white-space:nowrap;color:var(--text3);font-size:12px">${last ? timeAgo(last) : '—'} · ×${e.fail_count || 1}</td>
        <td style="white-space:nowrap;text-align:right"><div style="display:flex;gap:6px;justify-content:flex-end">
          <button class="btn btn-secondary btn-sm" onclick="healthClearStream(${e.id}, this)" title="Unmark without touching files">Clear</button>
          <button class="btn btn-danger btn-sm" onclick="healthRemoveStream(${e.id}, this)" title="Delete the dead .strm/.nfo from disk">Remove</button>
        </div></td>
      </tr>`;
    }).join('');
    el.innerHTML = `<div style="overflow-x:auto"><table>
      <thead><tr><th>Title</th><th>Type</th><th>First failed</th><th>Last checked</th><th></th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>` + (entries.length > SHOWN
      ? `<div style="text-align:center;margin-top:8px"><button class="btn btn-secondary btn-sm" onclick="toggleHealthStreamsAll()">${showAll ? 'Show fewer' : `Show all ${entries.length}`}</button></div>` : '');
  } catch (e) {
    el.innerHTML = '<div class="empty-state"><p>Failed to load stream health</p></div>';
  }
}

async function healthRecheckStreams(btn) {
  if (btn) { btn.disabled = true; btn.textContent = 'Rechecking…'; }
  try {
    const r = await api('/api/health/streams/recheck', { method: 'POST' });
    const left = r.remaining ? ` — ${r.remaining} more to check, press again` : '';
    if (r.deferred && !r.rechecked) {
      toast('Something is playing or recording — recheck again when it ends (each test opens a provider stream)', 'info');
    } else if (r.provider_busy && !r.rechecked) {
      toast('The provider is over its connection limit right now — try again in a few minutes', 'info');
    } else {
      const stopped = r.deferred ? ' — stopped: someone started watching' : r.provider_busy ? ' — stopped: provider over its limit' : '';
      toast(r.cleared.length ? `${r.cleared.length} stream(s) recovered and cleared${stopped || left}` : `${r.rechecked} rechecked — still dead${stopped || left}`,
            r.cleared.length ? 'success' : 'info');
    }
    loadHealthStreams();
  } catch (e) {
    toast(e.message || 'Recheck failed', 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Recheck bad'; }
  }
}

async function healthRunStreamSweep(btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/health/streams/sweep', { method: 'POST' });
    if (r && r.started === false) {
      toast('A sweep is already running — results appear here as it progresses', 'info');
      return;
    }
    toast('Sweep started — results appear here as it progresses', 'info');
    setTimeout(loadHealthStreams, 15000);
  } catch (e) {
    toast(e.message || 'Sweep failed to start', 'error');
  } finally {
    if (btn) setTimeout(() => { btn.disabled = false; }, 5000);
  }
}

async function healthClearStream(id, btn) {
  if (btn) btn.disabled = true;
  try {
    await api('/api/health/streams/clear', { method: 'POST', body: { id } });
    loadHealthStreams();
  } catch (e) {
    toast(e.message || 'Clear failed', 'error');
    if (btn) btn.disabled = false;
  }
}

async function healthRemoveStream(id, btn) {
  if (!confirm('Delete this dead stream file from disk? Movies also lose their library record.')) return;
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/health/streams/remove', { method: 'POST', body: { id } });
    toast(`Removed: ${r.title}`);
    loadHealthStreams();
    loadHealthLog();
  } catch (e) {
    toast(e.message || 'Remove failed', 'error');
    if (btn) btn.disabled = false;
  }
}

// ── Missing content ─────────────────────────────────────────────────────────

let _healthMissingTab = 'movies';

function showHealthMissingTab(tab) {
  _healthMissingTab = tab;
  for (const t of ['movies', 'episodes']) {
    const btn = document.getElementById(`health-missing-tab-${t}`);
    if (btn) btn.className = `btn ${t === tab ? 'btn-primary' : 'btn-secondary'} btn-sm`;
  }
  loadHealthMissing();
}

function _fmtBytes(b) {
  if (!b) return '—';
  if (b >= 1073741824) return (b / 1073741824).toFixed(1) + ' GB';
  if (b >= 1048576) return Math.round(b / 1048576) + ' MB';
  return Math.round(b / 1024) + ' KB';
}

async function loadHealthMissing() {
  const el = document.getElementById('health-missing');
  if (!el) return;
  el.innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';
  const kind = _healthMissingTab === 'movies' ? 'movie' : 'episode';
  try {
    const items = await api(`/api/health/missing/${_healthMissingTab}`);
    const countEl = document.getElementById('health-missing-count');
    if (countEl) countEl.textContent = `(${items.length})`;
    if (!items.length) {
      el.innerHTML = '<div class="empty-state"><p>Nothing missing — library is complete</p></div>';
      return;
    }
    const rows = items.map(it => {
      const name = _healthMissingTab === 'movies'
        ? `${escapeHtml(it.title)} <span style="color:var(--text3)">${it.year || ''}</span>`
        : `${escapeHtml(it.series)} <span style="color:var(--text3)">S${String(it.season).padStart(2, '0')}E${String(it.episode).padStart(2, '0')}</span> ${escapeHtml(it.title || '')}`;
      const aired = _healthMissingTab === 'episodes' && it.air_date
        ? `<td style="white-space:nowrap;color:var(--text3);font-size:12px">${it.air_date.slice(0, 10)}</td>`
        : (_healthMissingTab === 'episodes' ? '<td>—</td>' : '');
      return `<tr id="health-missing-row-${it.id}">
        <td>${name}</td>
        ${aired}
        <td style="white-space:nowrap;text-align:right"><div style="display:flex;gap:6px;justify-content:flex-end">
          <button class="btn btn-secondary btn-sm" onclick="healthDiagnose('${escapeJS(kind)}', ${it.id}, this)">Diagnose</button>
          <button class="btn btn-secondary btn-sm" onclick="healthSearchMissing('${escapeJS(kind)}', ${it.id}, this)">Search</button>
        </div></td>
      </tr>`;
    }).join('');
    const airedHead = _healthMissingTab === 'episodes' ? '<th>Aired</th>' : '';
    el.innerHTML = `<div style="overflow-x:auto"><table>
      <thead><tr><th>Title</th>${airedHead}<th></th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
  } catch (e) {
    el.innerHTML = '<div class="empty-state"><p>Failed to load missing content</p></div>';
  }
}

async function healthDiagnose(kind, id, btn) {
  const row = document.getElementById(`health-missing-row-${id}`);
  if (!row) return;
  const existing = document.getElementById(`health-diag-${id}`);
  if (existing) { existing.remove(); return; }
  if (btn) btn.disabled = true;
  try {
    const d = await api(`/api/health/missing/diagnose?kind=${kind}&id=${id}`);
    const cols = row.children.length;
    let inner;
    if (!d.total_found) {
      inner = '<div style="color:var(--text3);font-size:13px;padding:8px 0">No releases found on any indexer right now.</div>';
    } else {
      const reasons = (d.top_reasons || []).map(([r, n]) =>
        `<span class="badge badge-amber" style="font-size:10px;margin:2px 4px 2px 0">${escapeHtml(r)} ×${n}</span>`).join('');
      const cands = (d.candidates || [])
        .sort((a, b) => (a.rejected === b.rejected) ? 0 : (a.rejected ? 1 : -1))
        .slice(0, 15)
        .map(c => `<tr>
          <td style="font-size:12px;max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeAttr(c.title || '')}">${escapeHtml(c.title || '')}</td>
          <td style="font-size:12px;white-space:nowrap">${escapeHtml(c.quality || '—')}</td>
          <td style="font-size:12px;white-space:nowrap">${_fmtBytes(c.size_bytes)}</td>
          <td style="font-size:12px;white-space:nowrap">${c.protocol === 'torrent' ? (c.seeders ?? '?') + ' seeds' : escapeHtml(c.protocol || '')}</td>
          <td style="font-size:11px;color:var(--text3)">${c.rejected ? escapeHtml((c.rejections || []).join('; ')) : '<span class="badge badge-green" style="font-size:10px">Grabbable</span>'}</td>
          <td style="text-align:right"><button class="btn ${c.rejected ? 'btn-secondary' : 'btn-primary'} btn-sm" onclick="healthGrabRelease('${escapeJS(kind)}', '${escapeJS(c.guid)}', ${c.indexer_id}, this)">Grab</button></td>
        </tr>`).join('');
      inner = `
        <div style="font-size:12px;color:var(--text2);margin-bottom:6px">
          ${d.total_found} release(s) found · ${d.grabbable_now} grabbable now
        </div>
        ${reasons ? `<div style="margin-bottom:8px">${reasons}</div>` : ''}
        <div style="overflow-x:auto"><table>
          <thead><tr><th>Release</th><th>Quality</th><th>Size</th><th>Source</th><th>Rejection</th><th></th></tr></thead>
          <tbody>${cands}</tbody>
        </table></div>
        ${d.candidates.length > 15 ? `<div style="font-size:11px;color:var(--text3);margin-top:4px">Showing 15 of ${d.candidates.length} releases</div>` : ''}`;
    }
    row.insertAdjacentHTML('afterend',
      `<tr id="health-diag-${id}"><td colspan="${cols}" style="background:var(--bg2)">${inner}</td></tr>`);
  } catch (e) {
    toast(e.message || 'Diagnose failed', 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function healthGrabRelease(kind, guid, indexerId, btn) {
  if (btn) { btn.disabled = true; btn.textContent = '…'; }
  try {
    await api('/api/health/missing/grab', { method: 'POST', body: { kind, guid, indexer_id: indexerId } });
    toast('Release sent to download client');
    if (btn) btn.textContent = 'Sent';
  } catch (e) {
    toast(e.message || 'Grab failed', 'error');
    if (btn) { btn.disabled = false; btn.textContent = 'Grab'; }
  }
}

async function healthSearchMissing(kind, id, btn) {
  if (btn) btn.disabled = true;
  try {
    await api('/api/health/missing/search', { method: 'POST', body: { kind, id } });
    toast('Search triggered — check the Downloads section shortly');
  } catch (e) {
    toast(e.message || 'Search failed', 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ── Downloads health ────────────────────────────────────────────────────────

let _healthPollTimer = null;

function startHealthPolling() {
  stopHealthPolling();
  _healthPollTimer = setInterval(() => {
    if (state.currentPage !== 'health') { stopHealthPolling(); return; }
    loadHealthDownloads();
  }, 5000);
}

function stopHealthPolling() {
  if (_healthPollTimer) { clearInterval(_healthPollTimer); _healthPollTimer = null; }
}

const _DL_STATUS_META = {
  stuck:          { label: 'Stuck', cls: 'badge-red' },
  import_blocked: { label: 'Import blocked', cls: 'badge-amber' },
  warning:        { label: 'Warning', cls: 'badge-amber' },
  downloading:    { label: 'Downloading', cls: 'badge-accent' },
  importing:      { label: 'Importing', cls: 'badge-green' },
  queued:         { label: 'Queued', cls: 'badge-accent' },
  paused:         { label: 'Paused', cls: 'badge-gray' },
};

async function loadHealthDownloads() {
  const el = document.getElementById('health-downloads');
  if (!el) return;
  try {
    const data = await _fetchActivity();
    const downloads = data.downloads || [];
    if (!downloads.length) {
      el.innerHTML = '<div class="empty-state"><p>No active downloads</p></div>';
      return;
    }
    const rows = downloads.map(d => {
      const meta = _DL_STATUS_META[d.status] || { label: d.status, cls: 'badge-accent' };
      const name = escapeHtml(d.title) + (d.episode ? ` <span style="color:var(--text3)">${escapeHtml(d.episode)}</span>` : '');
      const sub = [d.quality, d.protocol, d.indexer].filter(Boolean).map(escapeHtml).join(' · ');
      const prog = d.progress != null ? `${d.progress}%` : '—';
      const stallNote = d.status === 'stuck' && d.stalled_minutes > 0
        ? `<div style="font-size:11px;color:var(--text3)">no progress for ${Math.round(d.stalled_minutes)}m</div>` : '';
      const reason = d.reason
        ? `<div style="font-size:12px;color:var(--amber);margin-top:2px">${escapeHtml(d.reason)}</div>` : '';
      let actions = '';
      if (d.queue_id != null && d.status === 'stuck') {
        actions = `<button class="btn btn-primary btn-sm" onclick="healthFixDownload('${escapeJS(d.source)}', ${d.queue_id}, this)">Fix</button>
                   <button class="btn btn-secondary btn-sm" onclick="healthRemoveDownload('${escapeJS(d.source)}', ${d.queue_id}, true, this)">Remove</button>`;
      } else if (d.queue_id != null && d.status === 'import_blocked') {
        actions = `<button class="btn btn-primary btn-sm" onclick="healthImportDownload('${escapeJS(d.source)}', '${escapeJS(d.download_id || '')}', this)">Import</button>
                   <button class="btn btn-secondary btn-sm" onclick="healthRemoveDownload('${escapeJS(d.source)}', ${d.queue_id}, false, this)">Remove</button>`;
      }
      return `<tr>
        <td><span class="badge ${meta.cls}" style="font-size:10px">${escapeAttr(meta.label)}</span></td>
        <td>${name}${reason}${stallNote}</td>
        <td style="white-space:nowrap;color:var(--text3);font-size:12px">${sub || '—'}</td>
        <td style="white-space:nowrap">${prog}${d.eta ? ` <span style="color:var(--text3)">· ${escapeHtml(d.eta)}</span>` : ''}</td>
        <td style="white-space:nowrap;text-align:right"><div style="display:flex;gap:6px;justify-content:flex-end">${actions}</div></td>
      </tr>`;
    }).join('');
    el.innerHTML = `<div style="overflow-x:auto"><table>
      <thead><tr><th>Status</th><th>Title</th><th>Release</th><th>Progress</th><th></th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
  } catch (e) {
    el.innerHTML = '<div class="empty-state"><p>Failed to load downloads</p></div>';
  }
}

async function healthFixDownload(source, queueId, btn) {
  if (!confirm('Cancel this download, blocklist the release, and grab an alternative?')) return;
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/health/downloads/fix', { method: 'POST', body: { source, queue_id: queueId } });
    const arr = source === 'radarr' ? 'Radarr' : 'Sonarr';
    toast(r.replaced ? `Replaced with ${r.picked_protocol} release`
          : r.searching ? `Cancelled — ${arr} is searching for a replacement`
          : 'Cancelled — no alternative release found',
          r.replaced || r.searching ? 'success' : 'info');
    loadHealthDownloads();
    loadHealthLog();
  } catch (e) {
    toast(e.message || 'Fix failed', 'error');
    if (btn) btn.disabled = false;
  }
}

async function healthRemoveDownload(source, queueId, deleteFile, btn) {
  if (!confirm(deleteFile ? 'Remove this download and delete the file?' : 'Remove from queue? The file stays on disk.')) return;
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/health/downloads/remove', { method: 'POST', body: { source, queue_id: queueId, delete_file: deleteFile } });
    toast(`Removed: ${r.title}`);
    loadHealthDownloads();
    loadHealthLog();
  } catch (e) {
    toast(e.message || 'Remove failed', 'error');
    if (btn) btn.disabled = false;
  }
}

async function healthImportDownload(source, downloadId, btn) {
  if (btn) btn.disabled = true;
  try {
    let r = await api('/api/health/downloads/manual-import', { method: 'POST', body: { source, download_id: downloadId } });
    if (!r.ok && r.refused && r.refused.length) {
      // A manual import skips the arr's decision and replaces the file it has.
      const arr = source === 'radarr' ? 'Radarr' : 'Sonarr';
      if (!confirm(`${arr} refused this file:\n\n- ${r.refused.join('\n- ')}\n\nImport it anyway? It replaces the file in your library (the old one goes to ${arr}'s recycle bin, or is deleted if none is set).`)) {
        toast(r.reason || 'Not imported', 'info', 6000);
        return;
      }
      r = await api('/api/health/downloads/manual-import', { method: 'POST', body: { source, download_id: downloadId, allow_rejected: true } });
    }
    if (r.ok) {
      toast(`Imported: ${r.title || 'download'}`);
    } else {
      toast(r.reason || 'Could not import automatically', 'info', 6000);
    }
    loadHealthDownloads();
  } catch (e) {
    toast(e.message || 'Import failed', 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function _healthDate(iso) {
  if (!iso) return null;
  // Backend timestamps are naive UTC — append Z so they render in local time
  return new Date(/[Z+]/.test(iso.slice(10)) ? iso : iso + 'Z');
}

const _DELETION_KIND_META = {
  'download-delete':   { label: 'Download delete', cls: 'badge-red' },
  'jellyfin-delete':   { label: 'Jellyfin delete', cls: 'badge-red' },
  'provider-cascade':  { label: 'Provider delete', cls: 'badge-red' },
  'duplicate-resolve': { label: 'Duplicate', cls: 'badge-amber' },
  'orphan-sweep':      { label: 'Download gone', cls: 'badge-accent' },
  'vod-sweep':         { label: 'IPTV file gone', cls: 'badge-accent' },
  'stale-cleanup':     { label: 'Stale cleanup', cls: 'badge-amber' },
  'download-fix':      { label: 'Download fix', cls: 'badge-amber' },
  'stream-health':     { label: 'Stream health', cls: 'badge-amber' },
  'arr-remove':        { label: 'Removed from Radarr/Sonarr', cls: 'badge-red' },
  'arr-unmonitor':     { label: 'Stopped searching', cls: 'badge-amber' },
  'bad-copy':          { label: 'Bad copy', cls: 'badge-amber' },
  'wrong-match':       { label: 'Wrong match', cls: 'badge-amber' },
  'rematch':           { label: 'Rematch', cls: 'badge-amber' },
  'strm-optout':       { label: 'IPTV copy turned off', cls: 'badge-amber' },
  'music-extra-track': { label: 'Extra track', cls: 'badge-amber' },
  'radarr-scan':       { label: 'Gone from Radarr', cls: 'badge-accent' },
  'sonarr-scan':       { label: 'Gone from Sonarr', cls: 'badge-accent' },
  'sync-prune':        { label: 'Gone from provider', cls: 'badge-accent' },
  'smartlist-orphan':  { label: 'Playlist cleanup', cls: 'badge-accent' },
  'recordings-limit':  { label: 'Recordings limit', cls: 'badge-amber' },
  // Removals a safety limit refused: nothing was deleted
  'sync-prune-blocked':   { label: 'Removal refused', cls: 'badge-gray' },
  'orphan-sweep-blocked': { label: 'Removal refused', cls: 'badge-gray' },
  'vod-sweep-blocked':    { label: 'Removal refused', cls: 'badge-gray' },
};

// ── Recent activity (the Activity feed: /api/sync/activity) ────────────────

const _ACTIVITY_EVENT_META = {
  'livetv_recording_damaged': { label: 'Recording damaged', cls: 'badge-red', problem: true },
  'livetv_recording_retimed': { label: 'Recording fixed', cls: 'badge-accent' },
  'livetv_recording_not_fixed': { label: 'Recording clock', cls: 'badge-amber', problem: true },
  'livetv_recording_stopped_early': { label: 'Recording stopped', cls: 'badge-red', problem: true },
  'livetv_placeholder':       { label: 'Channel placeholder', cls: 'badge-amber', problem: true },
  'epg_sync_failed':          { label: 'Guide failed', cls: 'badge-red', problem: true },
  'rating_restore_failed':    { label: 'Rating restore', cls: 'badge-red', problem: true },
  'download_fix_skipped':     { label: 'Download fix', cls: 'badge-amber', problem: true },
  'wrong_match':              { label: 'Wrong movie?', cls: 'badge-amber', problem: true },
  'stream_health':            { label: 'Stream health', cls: 'badge-amber' },
  'download_fix':             { label: 'Download fix', cls: 'badge-accent' },
  'livetv_sync':              { label: 'Live TV', cls: 'badge-blue' },
  'livetv_config':            { label: 'Live TV', cls: 'badge-blue' },
  'epg_sync':                 { label: 'Guide', cls: 'badge-blue' },
  'new_live_groups':          { label: 'Live TV', cls: 'badge-blue' },
  'vod_sync':                 { label: 'Library sync', cls: 'badge-accent' },
  'sync':                     { label: 'Library sync', cls: 'badge-accent' },
  'new_categories':           { label: 'Provider', cls: 'badge-accent' },
  'vod_sweep':                { label: 'IPTV files', cls: 'badge-accent' },
  'orphan_sweep':             { label: 'Downloads', cls: 'badge-accent' },
  'radarr_scan':              { label: 'Radarr', cls: 'badge-gray' },
  'radarr_remove':            { label: 'Radarr', cls: 'badge-gray' },
  'sonarr_scan':              { label: 'Sonarr', cls: 'badge-gray' },
  'sonarr_remove':            { label: 'Sonarr', cls: 'badge-gray' },
  'jellyfin_push':            { label: 'Jellyfin', cls: 'badge-gray' },
  'list_fetch':               { label: 'List', cls: 'badge-gray' },
  'lists_refresh':            { label: 'List', cls: 'badge-gray' },
  'new_playlists':            { label: 'Playlist', cls: 'badge-gray' },
  'provider_address':         { label: 'Provider address', cls: 'badge-blue' },
  'provider_health':          { label: 'Provider', cls: 'badge-amber' },
};

function _activityMeta(e) {
  const meta = _ACTIVITY_EVENT_META[e.event];
  if (meta) return meta;
  // An event this map doesn't know yet still shows, named after itself
  const label = String(e.event || 'event').replace(/_/g, ' ');
  return { label: label.charAt(0).toUpperCase() + label.slice(1), cls: 'badge-gray' };
}

function _activityIsProblem(e) {
  return !!_activityMeta(e).problem || /_failed$/.test(e.event || '') || /\bfailed\b/i.test(e.message || '');
}

// ── Health → What happened ──────────────────────────────────────────────────
// Activity and removals in one card: the last 7 days by default, a page at a
// time, repeats folded into one line, who did it in plain words, and the raw
// entries (ids and all) behind "Details".
const healthLog = { kind: 'activity', entries: [], offset: 0, done: true, pageSize: 100, seq: 0, shown: 25 };

// "Show more": the next lines already loaded, else the next page from the server
function showMoreHealthLog() {
  const groups = _logGroups(healthLog.entries).length;
  if (healthLog.shown < groups) { healthLog.shown += 25; renderHealthLog(); }
  else loadHealthLog(true);
}

function setHealthLogKind(kind, btn) {
  healthLog.kind = kind === 'deletions' ? 'deletions' : 'activity';
  document.querySelectorAll('[data-healthlog]').forEach(b => b.classList.toggle('active', b === btn || b.dataset.healthlog === healthLog.kind));
  const probs = document.getElementById('health-log-problems');
  if (probs) probs.closest('label').style.display = healthLog.kind === 'activity' ? '' : 'none';
  loadHealthLog();
}

async function loadHealthLog(more = false) {
  const el = document.getElementById('health-log');
  if (!el) return;
  const days = parseInt(document.getElementById('health-log-days')?.value || '7', 10) || 0;
  if (!more) { healthLog.entries = []; healthLog.offset = 0; healthLog.shown = 25; }
  else healthLog.shown += 25;
  const seq = ++healthLog.seq;   // only the latest request's answer is shown
  const n = healthLog.pageSize;
  const url = healthLog.kind === 'activity'
    ? `/api/sync/activity?limit=${n}&offset=${healthLog.offset}&days=${days}`
    : `/api/health/deletions?limit=${n}&offset=${healthLog.offset}&days=${days}`;
  try {
    const rows = await api(url);
    if (seq !== healthLog.seq) return;
    healthLog.entries = healthLog.entries.concat(rows || []);
    healthLog.offset += (rows || []).length;
    healthLog.done = (rows || []).length < n;
    renderHealthLog();
  } catch (e) {
    el.innerHTML = `<div class="empty-state"><p>Could not load the log: ${escapeHtml(e.message)}</p></div>`;
  }
}

// Ids mean nothing to a reader: they stay in Details.
function _logClean(text) {
  return plainWords(String(text || ''))
    .replace(/\s*\(tmdb:\d+\)/g, '')
    .replace(/\bJellyfin playlist [0-9a-f]{12,}\w*/gi, 'its Jellyfin playlist')
    .replace(/\b[0-9a-f]{20,}\b/gi, '')
    .replace(/\bfor user \d+\b/g, 'for a user')
    .replace(/\bStream \d+ /g, 'A stream ')
    .replace(/\bno longer desired\b/g, 'no longer wanted')
    // A library's connection error ("HTTPConnectionPool(host=…): Max retries
    // exceeded … ConnectTimeoutError …") in plain words; Details has it whole
    .replace(/(?:HTTPS?ConnectionPool|Max retries exceeded)[^—]*?(?=\s+—|$)/g, m =>
      /timed? ?out|timeout/i.test(m) ? 'the provider did not answer'
        : /refused/i.test(m) ? 'the provider refused the connection'
        : /resolve|name or service|getaddrinfo/i.test(m) ? 'the provider\u2019s name was not found'
        : 'the provider could not be reached')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

// Who did it, in plain words
function _logActor(e) {
  switch (e.reason) {
    case 'manual': return e.user_name || 'An admin';
    case 'webhook': return e.kind === 'jellyfin-delete' ? 'Deleted in Jellyfin' : 'Radarr or Sonarr';
    case 'auto': return 'Tentacle';
    case 'removed-upstream': return 'Gone from the provider';
    case 'removed-from-radarr': return 'Gone from Radarr';
    case 'removed-from-sonarr': return 'Gone from Sonarr';
    case 'safety-limit': return 'Stopped by a safety limit';
    default: {
      const t = String(e.reason || '').replace(/[-_]+/g, ' ').trim();
      return t ? t.charAt(0).toUpperCase() + t.slice(1) : '';
    }
  }
}

function _logKey(e) {
  // Same words after the ids are taken out; numbers count (1 vs 63 removed)
  const norm = t => _logClean(t);
  return healthLog.kind === 'activity'
    ? `${e.event}|${norm(e.message)}`
    : `${e.kind}|${e.name}|${e.reason}|${e.user_name || ''}|${norm(e.detail)}`;
}

// Consecutive entries that say the same thing become one line (×N).
function _logGroups(entries) {
  const groups = [];
  for (const e of entries) {
    const key = _logKey(e);
    const last = groups[groups.length - 1];
    if (last && last.key === key) last.items.push(e);
    else groups.push({ key, items: [e] });
  }
  return groups;
}

function renderHealthLog() {
  const el = document.getElementById('health-log');
  if (!el) return;
  const activity = healthLog.kind === 'activity';
  const problemsOnly = activity && document.getElementById('health-log-problems')?.checked;
  let entries = healthLog.entries;
  if (problemsOnly) entries = entries.filter(_activityIsProblem);
  const allGroups = _logGroups(entries);
  const groups = allGroups.slice(0, healthLog.shown || allGroups.length);
  const countEl = document.getElementById('health-log-count');
  if (countEl) {
    const problems = activity ? healthLog.entries.filter(_activityIsProblem).length : 0;
    countEl.textContent = healthLog.entries.length
      ? `(${healthLog.entries.length}${healthLog.done ? '' : '+'} entr${healthLog.entries.length === 1 ? 'y' : 'ies'}${problems ? `, ${problems} to look at` : ''})` : '';
  }
  const more = document.getElementById('health-log-more');
  if (more) more.style.display = (healthLog.done && groups.length >= allGroups.length) ? 'none' : '';
  if (!groups.length) {
    const days = document.getElementById('health-log-days');
    const when = days && days.value !== '0' ? days.options[days.selectedIndex].text.toLowerCase() : 'so far';
    el.innerHTML = `<div class="empty-state"><p>${problemsOnly ? 'No problems' : activity ? 'Nothing happened' : 'Nothing was removed'} ${escapeHtml(when)}.</p></div>`;
    return;
  }
  el.innerHTML = '<div class="health-log-list">' + groups.map(g => {
    const e = g.items[0];
    const d = _healthDate(e.created_at);
    const oldest = _healthDate(g.items[g.items.length - 1].created_at);
    const when = d ? `<span title="${escapeHtml(d.toLocaleString())}">${escapeHtml(timeAgo(d))}</span>` : '—';
    const times = g.items.length > 1 ? ` <span class="health-log-times" title="${escapeHtml(oldest ? 'since ' + oldest.toLocaleString() : '')}">&times;${g.items.length}</span>` : '';
    let badge, text, who = '';
    if (activity) {
      const meta = _activityMeta(e);
      const cls = _activityIsProblem(e) && !meta.problem ? 'badge-red' : meta.cls;
      badge = `<span class="badge ${cls}">${escapeHtml(plainWords(meta.label))}</span>`;
      text = escapeHtml(_logClean(e.message));
    } else {
      const meta = _DELETION_KIND_META[e.kind] || { label: e.kind || '', cls: 'badge-accent' };
      const tip = (e.kind || '').endsWith('-blocked') ? ' title="Nothing was deleted: a safety limit stopped this removal"' : '';
      badge = `<span class="badge ${meta.cls}"${tip}>${escapeHtml(meta.label)}</span>`;
      text = `<strong>${escapeHtml(e.name || '')}</strong>${e.detail ? ' &mdash; ' + escapeHtml(_logClean(e.detail)) : ''}`;
      const actor = _logActor(e);
      // "Gone from the provider" next to a "Gone from provider" badge says it twice
      const said = /^gone from/i.test(meta.label) && /^gone from/i.test(actor);
      who = actor && !said ? `<span class="health-log-who">${escapeHtml(actor)}</span>` : '';
    }
    const raw = g.items.map(x => escapeHtml(
      activity ? `${x.created_at} #${x.id} ${x.event}: ${x.message || ''}`
               : `${x.created_at} #${x.id} ${x.kind} ${x.media_type || ''} "${x.name || ''}" reason=${x.reason || ''}${x.user_name ? ' by ' + x.user_name : ''}: ${x.detail || ''}`)).join('\n');
    return `<div class="health-log-row">
      <div class="health-log-when">${when}${times}</div>
      <div class="health-log-what">${badge}</div>
      <div class="health-log-text">${text} ${who}
        <details class="health-log-details"><summary>Details</summary><pre>${raw}</pre></details>
      </div>
    </div>`;
  }).join('') + '</div>';
}

(function exposeGlobals() {
  const fns = [
    // Activity (inline handlers)
    _activityPosterFailed, activitySearchAgain, activityRemove, activityStopMissing, _smAll, _smCount, _smGo, openReleaseCheck, _rcLoad, _rcGrab, replaceCopy,
    // Wrong movie (mislabelled provider streams)
    reportWrongMovie, dismissMatchSuspect, undoFollowedFix, unblockStream, openFixMatch, _fmLoad, _fmFrames, _fmPick, _fmRemove,
    // Lists page
    loadLists, loadListCards,
    saveQuickList, onQuickListUrlInput, onQuickListNameInput, onModalUrlInput, onModalNameInput,
    loadListCoverageInline, addAllMissingFromCard,
    fetchList, deleteList, showListCoverage, showAddList, saveList,
    // Coverage modal
    addAllMissingToRadarr, addAllMissingToArr, setCoverageFilter,
    // Jellyfin page (home screen + playlists + discover tabs)
    loadJellyfinPage, loadAutoPlaylists, toggleAutoPlaylist, dismissAutoPlaylistBanner,
    showAddTagRule, editTagRule, deleteTagRule, saveTagRule, onContentSourceChange, toggleAdvancedFilters,
    addRuleCondition, updateCondOps, onCollectionNameInput, syncSmartLists, refreshTags, syncPlaylistsToJellyfin, resyncAllPlaylists, setPlaylistSort,
    pushHomeConfig, setHomeScope, resetHomeToDefault, defaultHomeFromMine, defaultHomeSuggested, updateHeroPick, updateHeroSort, saveRowMaxItems, saveRowMaxItemsByKey, saveRowShapeByKey, toggleNotificationsFromCheckbox, toggleOthersDownloads, saveMergeContinueWatching, toggleCard, toggleGenreChip, _scheduleMatchCount, toggleToolbarButton,
    showAddHomeRow, hideAddHomeRow, confirmAddHomeRow, removeHomeRow, removeHomeRowByKey,
    reorderHomeRows, rowKey,
    // Library
    openSyncDetailModal, closeSyncDetailModal,
    loadLibListPills, setLibSort,
    showMediaDetail, showCoverageDetail, filterByTag, searchLibrary, setLibType, setLibSource,
    loadMoreLibrary, showAddToRadarrModal, showAddToArrModal, confirmAddToRadarr, confirmAddToArr,
    onMonitorPresetChange, toggleSeasonAccordion, toggleSeasonAll, updateSeasonCheckbox, epPickerSelectAll, epPickerSelectNone,
    showManageEpisodesModal, confirmManageEpisodes,
    showDownloadMoreModal, confirmDownloadMore, detailToggleSeason, toggleFollow,
    // YouTube
    loadYouTubePage, loadYouTubeChannels, ytAddChannel, ytDeleteChannel, ytSetFollower, ytRefreshNow, ytStartPolling, ytDiagnose, ytSkipNote, ytReprobe, ytRefill, loadLiveYouTubeChannels, toggleLiveYouTube, ytSaveAddress, ytShowAddress, loadTentacleAddress, ytUseAddress, ytDetectAddress, ytLoadTraffic, ytSaveTraffic,
    // Following
    loadFollowing,
    toggleStrmManaged,
    // Duplicates
    setDupFilter, resolveDup, resolveAllKeepRadarr, showAllDuplicates, showMoreHealthLog,
    setDupRuleMode, dupRuleEdit, saveDupRule, previewDupRule, runDupRule, showDupRulePlan, hideDupRulePlan, setPreferDownload,
    dupTitlePreferOff, dupTitleStrmOn, dupTitleSearch, dupTitleAdd,
    // Log viewer
    // Radarr / Sonarr
    scanRadarr, scanSonarr, writeNfos,
    // Migration
    showMigrate, previewMigration, runMigration,
    // Sources (sources.js: provider cards, their categories and channel groups)
    showSourcesTab, loadProviders, setProviderUse, toggleProviderPanel, toggleProviderMore,
    setProvCatFilter, renderProvCats, provCatToggle, provCatsSelectShown, provCatsRefresh, provCatsSave,
    renderProvGroups, provGroupToggle, provGroupsSelectShown, provGroupsRefresh, provGroupsSave,
    loadArrSources, saveTentacleAddress, onLiveProviderChange,
    addProviderAddresses, removeProviderAddress, useProviderAddress, testProviderAddresses,
    saveProviderLiveNumber,
    // Activity
    loadActivity, startActivityPolling, stopActivityPolling,
    // Health
    loadHealthPage, setHealthLogKind, loadHealthLog, renderHealthLog, loadHealthDownloads, stopHealthPolling,
    healthFixDownload, healthRemoveDownload, healthImportDownload,
    showHealthMissingTab, loadHealthMissing, healthDiagnose, healthGrabRelease, healthSearchMissing,
    loadHealthStreams, toggleHealthStreamsAll, healthRecheckStreams, healthRunStreamSweep, healthClearStream, healthRemoveStream,
    // Discover
    loadDiscoverPage, loadDiscover, setDiscoverType, switchDiscoverSection, selectStreamingProvider, selectGenre, setGenreMode, selectList, showDiscoverDetail,
    onDiscoverSearchInput, clearDiscoverSearch,
    // Live TV
    loadLiveTV, showLiveTab,
    liveSyncChannels, liveSyncEpg,
    loadLiveChannels, toggleLiveChannel, renameLiveChannel, setLiveChannelGuideId, toggleAllChannels, saveLiveChannels, searchLiveChannels, filterLiveChannels, filterLiveChannelsByEpg, liveChPage,
    guideSrcLoad, guideSrcAdd, guideSrcSync, guideSrcRemove,
  ];
  for (const fn of fns) {
    if (typeof fn === 'function') window[fn.name] = fn;
  }
})();