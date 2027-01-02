// Tentacle - Frontend App

// ── State ─────────────────────────────────────────────────────────────────
const state = {
  currentPage: 'library',
  currentSettingsSection: 'services',
  sourcesTab: 'providers',
  providers: [],
  categories: [],
  catFilter: 'all',
  editingProviderId: null,
  currentUser: null,  // { id, jellyfin_user_id, display_name, is_admin, profile_image_tag, jellyfin_url }
  _loginSelectedUser: null,  // Jellyfin user selected on login page
  sessionExpired: false,     // a request came back 401: pollers stop until the page reloads after sign-in
  _arrProblemsTimer: null,
  _providerProblemsTimer: null,
};

// ── Init ──────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', async () => {
  setupNavigation();
  loadVersionLabel();
  const authed = await checkAuth();
  if (!authed) return;  // Login overlay shown, wait for login
  await postLoginInit();
});

async function checkAuth() {
  // No internet (the home-screen app in airplane mode): straight to what is
  // saved on this device (offline.js).
  const offlineOk = typeof offlineOnly === 'function' && typeof offSupported === 'function' && offSupported();
  if (!navigator.onLine && offlineOk) { offlineOnly(); return false; }
  try {
    const me = await fetch('/api/auth/me');
    if (me.ok) {
      state.currentUser = await me.json();
      applyUserRole();
      return true;
    }
  } catch (e) {
    // Tentacle can't be reached at all: the same.
    if (offlineOk) { offlineOnly(); return false; }
  }
  // Not authenticated — show login
  showLoginOverlay();
  return false;
}

async function postLoginInit() {
  if (state.currentUser && state.currentUser.is_admin) {
    await checkSetup();
    loadProviders({ quiet: true });
    checkRunningSyncs();
    loadHealthAlerts();
    loadArrProblems();
    state._arrProblemsTimer = setInterval(loadArrProblems, 120000);
    loadProviderProblems();
    state._providerProblemsTimer = setInterval(loadProviderProblems, 120000);
  }
  // Music module: show its tabs and search only when it is on.
  if (typeof loadMusicConfig === 'function') loadMusicConfig();
  // Family: how this person's requests work, the plain-words banner, and
  // the admins' count of requests waiting (family.js).
  if (typeof famInit === 'function') famInit();
  // Live updates: what changes elsewhere shows here within a second or two (live.js).
  if (typeof liveStart === 'function') liveStart();
  // The page in the address, else Library
  showRouteFromHash();
  // Someone's first sign-in: what Tentacle is, in five short steps (welcome.js).
  if (typeof welcomeCheck === 'function') welcomeCheck();
}

// ── Radarr/Sonarr problems banner (admins) ────────────────────────────────
// Indexers failing, download client unreachable, disk filling up: the usual
// reasons nothing downloads, and invisible unless you open Radarr/Sonarr.
let _arrProblemsHidden = '';
async function loadArrProblems() {
  const el = document.getElementById('arr-problems-banner');
  if (!el) return;
  let problems = [];
  try { problems = (await api('/api/health/arr-problems')).problems || []; } catch (e) { forgetHealthAlert('arr'); return; }
  const sig = problems.map(p => p.app + p.message).join('|');
  if (typeof setHealthAlert === 'function') setHealthAlert('arr', problems.length, problems.some(p => p.level === 'error'));
  if (!problems.length || sig === _arrProblemsHidden) { el.style.display = 'none'; return; }
  const esc = s => String(s || '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]);
  el.className = 'arr-problems' + (problems.some(p => p.level === 'error') ? ' error' : '');
  el.innerHTML = `<div class="arr-problems-head">⚠ ${problems.length === 1 ? 'Radarr/Sonarr has a problem' : `Radarr/Sonarr have ${problems.length} problems`} — downloads may not happen
      <button class="btn btn-secondary btn-sm" onclick="hideArrProblems()">Hide</button></div>
    <ul>${problems.slice(0, 5).map(p => `<li><strong>${esc(p.app)}:</strong> ${esc(p.message)}${p.wiki ? ` <a href="${esc(p.wiki)}" target="_blank" rel="noopener">How to fix</a>` : ''}</li>`).join('')}</ul>`;
  el.dataset.sig = sig;
  el.style.display = '';
}
function hideArrProblems() {
  const el = document.getElementById('arr-problems-banner');
  _arrProblemsHidden = el.dataset.sig || '';   // back if the problems change
  el.style.display = 'none';
}

// ── IPTV provider failing banner (admins) ─────────────────────────────────
// The hourly provider check (log in, open a test stream), and what live TV
// learns as people watch. The headline says which kind of trouble it is
// (down, refusing this home's connection, the account, some channels:
// services/provider_status.py), then the plain words and the technical
// reason. Gone by itself once it works again; Hide keeps it away until the
// failure changes. When the address in use fails and another of the
// provider's addresses works, it names both with Switch / Keep: nothing
// switches until the admin chooses (services/provider_addresses.offer_for).
let _providerProblemsHidden = '';
async function loadProviderProblems(data) {
  const el = document.getElementById('provider-problems-banner');
  if (!el) return;
  let providers = [];
  try { providers = (data || await api('/api/health/providers')).providers || []; } catch (e) { forgetHealthAlert('providers'); return; }
  const failing = providers.filter(p => p.state === 'failing');
  // A Live TV guide that keeps failing to download, or has run out (#709)
  const guides = providers.filter(p => p.guide_problem);
  // Channels that don't come through while the others play
  const channels = providers.filter(p => p.state !== 'failing' && (p.channels_down || []).length);
  if (typeof setHealthAlert === 'function') setHealthAlert('providers', failing.length + guides.length, true, channels.length > 0);
  const sig = failing.map(p => [p.id, p.step, p.kind, p.code, p.since, p.case, (p.address_offer || {}).to || ''].join(':'))
    .concat(guides.map(p => `${p.id}:guide`))
    .concat(channels.map(p => `${p.id}:ch:${p.channels_down.join(',')}`)).join('|');
  if ((!failing.length && !guides.length && !channels.length) || sig === _providerProblemsHidden) { el.style.display = 'none'; return; }
  const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]);
  const head = failing.length === 1 && failing[0].headline
    ? failing[0].headline
    : failing.length
      ? `${failing.length === 1 ? 'An IPTV provider is failing' : `${failing.length} IPTV providers are failing`}: streams may not play`
      : guides.length ? 'The Live TV guide is not updating'
        : `${channels.reduce((n, p) => n + p.channels_down.length, 0) === 1 ? 'A channel isn\'t' : 'Some channels aren\'t'} coming through`;
  const line = p => p.plain
    ? `${esc(p.plain)}${p.case !== 'other' && p.reason ? ` <span class="provider-problems-why">${esc(p.reason)}</span>` : ''}`
    : esc(p.reason);
  const names = list => list.length <= 3 ? list.join(', ') : `${list.slice(0, 3).join(', ')} and ${list.length - 3} more`;
  el.innerHTML = `<div class="arr-problems-head">⚠ ${esc(head)}
      <span class="arr-problems-actions"><button class="btn btn-secondary btn-sm" id="provider-check-btn" onclick="checkProvidersNow()">Check now</button>
      <button class="btn btn-secondary btn-sm" onclick="hideProviderProblems()">Hide</button></span></div>
    <ul>${failing.map(p => `<li>⚠ <strong>${esc(p.name)}:</strong> ${line(p)}${_providerOffer(p, esc)}</li>`).join('')}${guides.map(p => `<li>⚠ <strong>${esc(p.name)}:</strong> ${esc(p.guide_problem)}</li>`).join('')}${channels.map(p => `<li>⚠ <strong>${esc(p.name)}:</strong> ${esc(names(p.channels_down))} ${p.channels_down.length === 1 ? 'isn\'t' : 'aren\'t'} coming through right now; other channels work.</li>`).join('')}</ul>`;
  el.dataset.sig = sig;
  el.style.display = '';
}
// Switch / Keep under a failing provider: the address in use and one that works.
function _providerOffer(p, esc) {
  const host = u => String(u || '').replace(/^https?:\/\//, '');
  const o = p.address_offer;
  if (!o) {
    if (!p.other_addresses) return '';
    return `<div class="provider-offer">It has ${p.other_addresses === 1 ? 'another address' : `${p.other_addresses} other addresses`}; none is known to work right now.
      <span class="provider-offer-actions"><button class="btn btn-secondary btn-sm" onclick="testProviderOthers(${p.id}, this)">Check its other addresses</button></span></div>`;
  }
  const how = o.word === 'works' ? 'works' : 'answers and accepts the login';
  const when = o.tested_at && typeof _ago === 'function' ? ` (checked ${_ago(o.tested_at)})` : '';
  return `<div class="provider-offer">The address in use, <span class="mono">${esc(host(o.from))}</span>, fails its checks.
      <span class="mono">${esc(host(o.to))}</span> ${how}${esc(when)}. Nothing changes until you choose.
      <span class="provider-offer-actions">
        <button class="btn btn-primary btn-sm" onclick="switchProviderAddress(${p.id}, ${o.address_id}, this)">Switch to ${esc(host(o.to))}</button>
        <button class="btn btn-secondary btn-sm" onclick="keepProviderAddress(${p.id}, ${o.address_id}, this)">Keep ${esc(host(o.from))}</button>
      </span></div>`;
}
async function switchProviderAddress(providerId, addressId, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await api(`/api/providers/${providerId}/addresses/${addressId}/use`, { method: 'POST' });
    toast(r.switched ? `Switched: it now uses ${String(r.to || '').replace(/^https?:\/\//, '')}. Nothing was imported again or deleted.`
      : 'That address is already in use', 'success', 6000);
    await loadProviderProblems();
  } catch (e) {
    toast(e.message, 'error', 8000);
    if (btn) btn.disabled = false;
  }
}
async function keepProviderAddress(providerId, addressId, btn) {
  if (btn) btn.disabled = true;
  try {
    await api(`/api/providers/${providerId}/addresses/${addressId}/keep`, { method: 'POST' });
    toast('Kept the address in use. That one is not offered again until the next failure.', 'success', 6000);
    await loadProviderProblems();
  } catch (e) {
    toast(e.message, 'error', 8000);
    if (btn) btn.disabled = false;
  }
}
async function testProviderOthers(providerId, btn) {
  if (btn) { btn.disabled = true; btn.textContent = 'Checking…'; }
  try {
    await api(`/api/providers/${providerId}/addresses/test`, { method: 'POST' });
    toast('Checking its addresses one at a time; this banner updates when it is done.', 'info', 6000);
  } catch (e) {
    toast(e.message, 'error', 8000);
    if (btn) { btn.disabled = false; btn.textContent = 'Check its other addresses'; }
  }
}
function hideProviderProblems() {
  const el = document.getElementById('provider-problems-banner');
  _providerProblemsHidden = el.dataset.sig || '';
  el.style.display = 'none';
}
async function checkProvidersNow() {
  const btn = document.getElementById('provider-check-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'Checking…'; }
  try {
    const r = await api('/api/health/providers/check', { method: 'POST' });
    if (r.skipped && r.checked) toast('Live TV or a recording started during the check, so not every provider was checked.', 'warning', 6000);
    else if (r.skipped) toast('Live TV or a recording is running, so nothing was checked. Try again when it ends.', 'warning', 6000);
    else if (r.failing) toast(`Checked: ${r.failing} provider${r.failing === 1 ? '' : 's'} still failing`, 'error');
    else toast('Checked: every provider works');
    _providerProblemsHidden = '';
    await loadProviderProblems(r);
  } catch (e) {
    toast(e.message, 'error', 8000);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Check now'; }
  }
}

// ── Health alert count (admins) ───────────────────────────────────────────
// One count in the sidebar for everything the Health page lists. Red only for
// real problems (Radarr/Sonarr errors, a failing provider, Jellyfin not
// answering, a folder that isn't mounted); things that only want a decision
// (duplicates, new categories, possibly wrong movies) count in grey.
const _healthAlerts = {};
// `listed`: the page shows something about it that the menu's number doesn't count
function setHealthAlert(key, count, problem, listed) {
  _healthAlerts[key] = { count: count || 0, problem: !!problem && (count || 0) > 0, listed: !!listed };
  renderHealthBadge();
}
// It couldn't be asked: an earlier "all well" no longer holds for the all-clear.
// Something already counted or listed stays until an answer says it's over.
function forgetHealthAlert(key) {
  const a = _healthAlerts[key];
  if (a && !a.count && !a.listed) delete _healthAlerts[key];
  renderHealthBadge();
}
function renderHealthBadge() {
  const badge = document.getElementById('health-badge');
  const items = Object.values(_healthAlerts);
  const problem = items.some(a => a.problem);
  // With real problems the count is theirs alone (red); otherwise it counts
  // the things that want a decision (grey).
  const total = items.filter(a => !problem || a.problem).reduce((n, a) => n + a.count, 0);
  if (badge) {
    badge.style.display = total ? '' : 'none';
    badge.textContent = total > 99 ? '99+' : String(total);
    badge.classList.toggle('nav-badge-quiet', !problem);
    badge.title = problem ? 'Problems on the Health page' : 'Things on the Health page that want a decision';
  }
  const clear = document.getElementById('health-all-clear');
  // It says Radarr, Sonarr, Jellyfin and the providers answer: only once all
  // of them were asked, and never above a list of warnings or decisions.
  const asked = ['arr', 'providers', 'jellyfin'].every(k => k in _healthAlerts);
  if (clear) clear.style.display = asked && !total && !items.some(a => a.listed) ? '' : 'none';
}
// The counts behind it, fetched once at sign-in (and again on the Health page).
function loadHealthAlerts() {
  if (typeof loadLibStats === 'function') loadLibStats();
  if (typeof _updateDupBadges === 'function') _updateDupBadges();
  if (typeof nfpLoadCounts === 'function') nfpLoadCounts();
  if (typeof loadMatchSuspects === 'function') loadMatchSuspects();
  if (typeof checkStaleFiles === 'function') checkStaleFiles();
}

// ── Login ─────────────────────────────────────────────────────────────────
// Three steps on one overlay: the people picker (only at home: the server
// sends names to the home network only), the password form (for a picked
// person, or a typed name), and a Quick Connect code.

const LOGIN_COLORS = ['#6c63ff', '#e0607e', '#2bb6a3', '#e3913b', '#4f8fe8', '#a35ee0', '#5bb05f', '#d0574a'];

// A person's colour: the same name always gets the same one.
function loginColor(name) {
  let h = 0;
  for (const ch of String(name || '')) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  return LOGIN_COLORS[h % LOGIN_COLORS.length];
}

function loginAvatar(u) {
  const initial = escHtml((Array.from(String(u.name || '?').trim())[0] || '?').toUpperCase());
  // The initial sits under the photo, so a photo that fails to load leaves it.
  const img = u.image_tag
    ? `<img src="${escHtml(`${u.jellyfin_url}/Users/${u.id}/Images/Primary?tag=${u.image_tag}&quality=90&maxWidth=300`)}" alt="" onerror="this.remove()">`
    : '';
  return `<div class="user-avatar" style="background:${loginColor(u.name)}" aria-hidden="true">${initial}${img}</div>`;
}

// Which step shows: 'people', 'form' or 'code'.
function loginStep(step) {
  document.getElementById('login-step-people').style.display = step === 'people' ? 'flex' : 'none';
  document.getElementById('login-password-form').style.display = step === 'form' ? 'flex' : 'none';
  document.getElementById('login-code').style.display = step === 'code' ? 'flex' : 'none';
  if (step !== 'code') loginStopCode();
}

async function showLoginOverlay() {
  const overlay = document.getElementById('login-overlay');
  // Already up (every request that meets an expired session ends up here):
  // leave it alone, or the user grid and the password being typed are wiped.
  if (overlay.style.display === 'flex') return;
  overlay.style.display = 'flex';
  // The dashboard is still in the document underneath. Without this, Tab walked
  // through ~20 of its covered controls before reaching the first user card, and
  // Space/Enter acted on them unseen. (A successful sign-in reloads the page.)
  const shell = document.querySelector('.app');
  if (shell) shell.setAttribute('inert', '');
  const grid = document.getElementById('login-user-grid');
  grid.innerHTML = '<div class="login-note">Loading…</div>';
  state._loginPeople = [];
  loginStep('people');

  try {
    const resp = await fetch('/api/auth/users');
    if (!resp.ok) {
      if (resp.status === 400) {
        // Jellyfin URL not configured, or (before anyone has signed in) one
        // that doesn't answer — go to setup wizard to enter or correct it
        overlay.style.display = 'none';
        if (shell) shell.removeAttribute('inert');
        document.getElementById('setup-overlay').style.display = 'flex';
        const err = await resp.json().catch(() => ({}));
        if (err.detail && err.detail !== 'Jellyfin URL not configured') {
          document.getElementById('setup-jellyfin-result').innerHTML = `<span style="color:var(--red)">${escHtml(err.detail)}</span>`;
        }
      } else {
        // Connection error (bad API key, unreachable, etc.). Nobody is signed
        // in here, so nobody can open Settings.
        grid.innerHTML = '<div class="login-note" style="color:var(--red)">Cannot connect to Jellyfin right now. Check that Jellyfin is running, then try again.</div>';
      }
      return;
    }
    const d = await resp.json();
    const users = d.people || [];
    state._loginPeople = users;
    state._loginCodes = !!d.quick_connect;
    document.getElementById('login-code-link').style.display = d.quick_connect ? '' : 'none';
    if (!users.length) {
      // Away from home (names stay private), or nobody is shown on the
      // sign-in screen (Jellyfin hides new accounts unless an admin shows
      // them on the People page): type a name instead.
      loginShowManual();
      return;
    }
    grid.innerHTML = users.map((u, i) =>
      // Cards carry an index, never the user's name: display names are
      // attacker-settable and this page is shown before anyone signs in.
      `<button type="button" class="user-card" onclick="loginPick(${i},this)">
        ${loginAvatar(u)}
        <div class="user-card-name">${escHtml(u.name)}</div>
      </button>`).join('');
  } catch (e) {
    grid.innerHTML = `<div class="login-note" style="color:var(--red)">Failed to load: ${escHtml(e.message)}</div>`;
  }
}

function loginPick(i, el) {
  const user = (state._loginPeople || [])[i];
  if (user) selectLoginUser(user, el);
}

function selectLoginUser(user, el) {
  state._loginSelectedUser = user;
  state._loginManual = false;
  document.querySelectorAll('.user-card').forEach(c => c.classList.remove('selected'));
  if (el) el.classList.add('selected');

  if (!user.has_password) {
    // No password — login immediately
    doLogin(user.name, '');
    return;
  }
  // Show password form, with who is signing in
  loginStep('form');
  document.getElementById('login-who').innerHTML = `${loginAvatar(user)}<div class="login-who-name">${escHtml(user.name)}</div>`;
  document.getElementById('login-who').style.display = 'flex';
  document.getElementById('login-form-title').style.display = 'none';
  document.getElementById('login-form-note').style.display = 'none';
  document.getElementById('login-username').style.display = 'none';
  document.getElementById('login-back-link').style.display = '';
  document.getElementById('login-form-code-link').style.display = 'none';
  document.getElementById('login-error').textContent = '';
  const input = document.getElementById('login-password');
  input.value = '';
  setTimeout(() => input.focus(), 50);
  // Enter key submits
  input.onkeydown = (e) => { if (e.key === 'Enter') submitLogin(); };
}

async function submitLogin() {
  const pw = document.getElementById('login-password').value;
  if (state._loginManual) {
    const name = document.getElementById('login-username').value.trim();
    if (!name) {
      document.getElementById('login-error').textContent = 'Type your name first';
      return;
    }
    await doLogin(name, pw);
    return;
  }
  if (!state._loginSelectedUser) return;
  await doLogin(state._loginSelectedUser.name, pw);
}

// Type a name instead of picking a card: away from home, or for accounts not
// shown on the sign-in screen, which /Users/Public (rightly) does not list.
function loginShowManual() {
  state._loginManual = true;
  state._loginSelectedUser = null;
  document.querySelectorAll('.user-card').forEach(c => c.classList.remove('selected'));
  loginStep('form');
  const nobody = !(state._loginPeople || []).length;
  document.getElementById('login-who').style.display = 'none';
  document.getElementById('login-form-title').style.display = '';
  document.getElementById('login-form-note').style.display = '';
  document.getElementById('login-back-link').style.display = nobody ? 'none' : '';
  document.getElementById('login-form-code-link').style.display = nobody && state._loginCodes ? '' : 'none';
  document.getElementById('login-error').textContent = '';
  const name = document.getElementById('login-username');
  name.style.display = '';
  name.value = '';
  const pw = document.getElementById('login-password');
  pw.value = '';
  name.onkeydown = (e) => { if (e.key === 'Enter') pw.focus(); };
  pw.onkeydown = (e) => { if (e.key === 'Enter') submitLogin(); };
  setTimeout(() => name.focus(), 50);
}

async function doLogin(username, password) {
  const btn = document.getElementById('login-submit-btn');
  const errEl = document.getElementById('login-error');
  if (btn) btn.disabled = true;
  errEl.textContent = '';
  try {
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      errEl.textContent = r.status === 401
        ? (state._loginManual ? 'That name and password don’t match. Check both and try again.' : 'Wrong password. Try again.')
        : (err.detail || 'Signing in didn’t work. Try again.');
      const pw = document.getElementById('login-password');
      if (pw && r.status === 401) { pw.value = ''; pw.focus(); }
      return;
    }
    // Full page reload to clear all cached SPA state from previous user session
    window.location.reload();
  } catch (e) {
    errEl.textContent = 'Tentacle can’t be reached. Check your connection and try again.';
  } finally {
    if (btn) btn.disabled = false;
  }
}

function loginBackToUsers() {
  state._loginSelectedUser = null;
  state._loginManual = false;
  document.getElementById('login-username').style.display = 'none';
  document.querySelectorAll('.user-card').forEach(c => c.classList.remove('selected'));
  if (!(state._loginPeople || []).length) { loginShowManual(); return; }
  loginStep('people');
}

// ── Sign in with a code (Jellyfin's Quick Connect, through Tentacle) ──
function loginStopCode() {
  if (state._loginCodeTimer) clearTimeout(state._loginCodeTimer);
  state._loginCodeTimer = null;
  state._loginCodeHandle = null;
}

async function loginShowCode() {
  loginStep('code');
  const val = document.getElementById('login-code-value');
  const err = document.getElementById('login-code-error');
  const wait = document.getElementById('login-code-wait');
  const again = document.getElementById('login-code-new');
  val.textContent = '······';
  err.textContent = '';
  wait.style.display = '';
  again.style.display = 'none';
  try {
    const r = await fetch('/api/auth/quick-connect', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || 'No code right now. Try again.');
    val.textContent = String(d.code).replace(/^(\d{3})(\d{3})$/, '$1 $2');
    state._loginCodeHandle = d.handle;
    loginPollCode(d.handle);
  } catch (e) {
    val.textContent = '—';
    wait.style.display = 'none';
    err.textContent = e.message;
    again.style.display = '';
  }
}

async function loginPollCode(handle) {
  if (state._loginCodeHandle !== handle) return;   // left, or a newer code
  let r;
  try {
    r = await fetch(`/api/auth/quick-connect/${encodeURIComponent(handle)}`);
  } catch (e) {
    r = null;  // a dropped request: keep waiting
  }
  if (state._loginCodeHandle !== handle) return;
  if (r && r.ok) {
    const d = await r.json().catch(() => ({}));
    if (d.approved) { window.location.reload(); return; }
  } else if (r) {
    const d = await r.json().catch(() => ({}));
    document.getElementById('login-code-wait').style.display = 'none';
    document.getElementById('login-code-error').textContent = d.detail || 'This code didn’t work. Get a new one.';
    document.getElementById('login-code-new').style.display = '';
    state._loginCodeHandle = null;
    return;
  }
  state._loginCodeTimer = setTimeout(() => loginPollCode(handle), 2500);
}

function applyUserRole() {
  if (!state.currentUser) return;
  const isAdmin = state.currentUser.is_admin;
  // Hide admin-only nav items for non-admin users
  document.querySelectorAll('[data-admin-only]').forEach(el => {
    el.style.display = isAdmin ? '' : 'none';
  });
  // My Channels in the sidebar once the household has Live TV
  if (typeof mychCheckNav === 'function') mychCheckNav();
  // Show user name in sidebar
  const userEl = document.getElementById('sidebar-user');
  if (userEl) {
    userEl.textContent = state.currentUser.display_name;
    userEl.style.display = '';
  }
}

async function doLogout() {
  try {
    const r = await fetch('/api/auth/logout', { method: 'POST' });
    if (!r.ok) throw new Error();
  } catch (e) {
    toast('You are still signed in: Tentacle didn’t answer. Try again.', 'error');
    return;
  }
  stopAllPolling();
  state.currentUser = null;
  showLoginOverlay();
}

// Everything that polls the backend on a timer. Called when the session has
// ended (a 401, or sign out); signing in again reloads the page, which starts
// whatever the page needs afresh.
function stopAllPolling() {
  if (state._arrProblemsTimer) { clearInterval(state._arrProblemsTimer); state._arrProblemsTimer = null; }
  if (state._providerProblemsTimer) { clearInterval(state._providerProblemsTimer); state._providerProblemsTimer = null; }
  if (state._syncPollInterval) { clearInterval(state._syncPollInterval); state._syncPollInterval = null; }
  if (state._runNowTimer) { clearInterval(state._runNowTimer); state._runNowTimer = null; }
  for (const fn of ['stopActivityPolling', 'stopDownloadPolling', 'stopHealthPolling',
                    'stopYouTubePolling', 'stopLivePolling', 'stopFamilyPolling',
                    'liveStop']) {
    if (typeof window[fn] === 'function') { try { window[fn](); } catch (_) {} }
  }
}


function setupNavigation() {
  // Sidebar nav
  document.querySelectorAll('.nav-item[data-page]').forEach(btn => {
    btn.addEventListener('click', () => showPage(btn.dataset.page));
  });

  // Settings nav
  document.querySelectorAll('.settings-nav-item[data-section]').forEach(btn => {
    btn.addEventListener('click', () => showSettingsSection(btn.dataset.section));
  });
}

async function checkSetup() {
  try {
    const s = await api('/api/settings/raw');
    if (s.setup_complete !== 'true') {
      document.getElementById('setup-overlay').style.display = 'flex';
      // Pre-fill with existing values if any
      if (s.jellyfin_url) document.getElementById('setup-jellyfin-url').value = s.jellyfin_url;
      if (s.radarr_url) document.getElementById('setup-radarr-url').value = s.radarr_url;
      if (s.sonarr_url) document.getElementById('setup-sonarr-url').value = s.sonarr_url;
      // Signed in already (the page was reloaded after step 2): go on at step 3.
      if (s.jellyfin_url && s.jellyfin_api_key) setupGoTo(3);
    }
  } catch (e) {}
}

// ── Navigation ────────────────────────────────────────────────────────────
// Every page and tab has an address (#health, #sources/live, #settings/users),
// so a link, a reload or the browser's Back button lands on the same place.
// Server pages are the admins'; anyone else asking for one is sent to Library
// (the API refuses them anyway; an empty page explained nothing).
const ADMIN_PAGES = new Set(['people', 'requests', 'sources', 'health', 'settings']);
// Pages that moved: old links and buttons still land where the thing now is.
const PAGE_ALIASES = {
  vod: ['sources', 'providers'], 'live-tv': ['sources', 'live'], youtube: ['sources', 'youtube'],
  home: ['jellyfin', null],
};
const PAGE_TITLES = {
  library: ['Library', 'Everything you can watch'],
  discover: ['Discover', 'Find something new and add it'],
  jellyfin: ['My Home Screen', 'Your Jellyfin home rows and playlists'],
  mychannels: ['My Channels', 'Your favourite Live TV channels'],
  watching: ['Subtitles & skipping', 'Your subtitles, film language and Skip intro, on every device'],
  myyoutube: ['My YouTube', 'Your YouTube channels'],
  recordings: ['Recordings', 'Your teams and what will record'],
  offline: ['Offline', 'Saved on this device to watch with no internet'],
  people: ['People', 'Your household: accounts, age limits and TVs'],
  requests: ['Requests', 'What your household asked for'],
  sources: ['Sources', 'Where the library comes from'],
  health: ['Health', 'Problems, downloads and what happened'],
  settings: ['Settings', 'Services, schedule and more'],
};
const PAGE_HASH = { jellyfin: 'home' };

function _routeFromHash() {
  const raw = decodeURIComponent((location.hash || '').replace(/^#\/?/, ''));
  const [page, tab] = raw.split('/');
  return { page: page || '', tab: tab || null };
}

let _routing = false;
function setRoute(page, tab) {
  if (_routing) return;
  const hash = '#' + (PAGE_HASH[page] || page) + (tab ? '/' + tab : '');
  if (location.hash === hash) return;
  try { history.replaceState(null, '', hash); } catch (e) { /* file:// or sandboxed */ }
}

function showRouteFromHash() {
  const { page, tab } = _routeFromHash();
  showPage(page || 'library', tab);
}

function showPage(name, tab) {
  if (PAGE_ALIASES[name]) { const [n, t] = PAGE_ALIASES[name]; name = n; tab = tab || t; }
  // Not in Radarr/Sonarr was a Library tab (#871); it is on Server → Sources now
  if (name === 'library' && tab === 'untracked') { name = 'sources'; tab = 'arr'; }
  if (!document.getElementById(`page-${name}`)) { name = 'library'; tab = null; }
  if (ADMIN_PAGES.has(name) && !(state.currentUser && state.currentUser.is_admin)) { name = 'library'; tab = null; }
  if (name === 'discover' && state.kidsProfile) { name = 'library'; tab = null; }

  // Stop the library page's download polling when leaving it
  if (state.currentPage === 'library' && name !== 'library') {
    if (typeof stopDownloadPolling === 'function') stopDownloadPolling();
  }
  // Stop health downloads polling when leaving health page
  if (state.currentPage === 'health' && name !== 'health') {
    if (typeof stopHealthPolling === 'function') stopHealthPolling();
  }
  if (state.currentPage === 'sources' && name !== 'sources') {
    if (typeof stopYouTubePolling === 'function') stopYouTubePolling();
  }

  state.currentPage = name;

  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item[data-page]').forEach(n => n.classList.remove('active'));

  document.getElementById(`page-${name}`)?.classList.add('active');
  document.querySelector(`.nav-item[data-page="${name}"]`)?.classList.add('active');

  const [title, sub] = PAGE_TITLES[name] || [name, ''];
  document.getElementById('topbar-title').textContent = title;
  document.getElementById('topbar-sub').textContent = sub;

  _routing = true;
  try {
    // Load page data (a tab given in the address opens that tab)
    if (name === 'settings') { loadSettings(); showSettingsSection(tab || state.currentSettingsSection || 'services'); }
    if (name === 'library') { loadLibrary(); if (tab) showLibTab(tab); }
    if (name === 'discover') { loadDiscoverPage(); if (tab) showDiscoverTab(tab); }
    if (name === 'jellyfin') { loadJellyfinPage(); if (tab) showJellyfinTab(tab); }
    if (name === 'mychannels' && typeof loadMyChannels === 'function') loadMyChannels();
    if (name === 'watching' && typeof loadWatching === 'function') loadWatching();
    if (name === 'myyoutube' && typeof loadMyYouTube === 'function') loadMyYouTube();
    if (name === 'recordings' && typeof loadRecordings === 'function') loadRecordings();
    if (name === 'offline' && typeof loadOffline === 'function') loadOffline(tab);
    if (name === 'people') loadPeople();
    if (name === 'requests') { fam.focus = /^\d+$/.test(tab || '') ? +tab : null; loadRequests(); famReqTab(tab === 'decided' || tab === 'downloads' ? tab : 'pending'); }
    if (name === 'sources') showSourcesTab(tab || state.sourcesTab || 'providers');
    if (name === 'health') loadHealthPage();
  } finally {
    _routing = false;
  }
  setRoute(name, name === 'settings' ? state.currentSettingsSection
    : name === 'sources' ? state.sourcesTab : name === 'offline' ? null : tab);
}

window.addEventListener('popstate', () => {
  if (!state.currentUser) return;
  closeModalsLeftBehind();
  showRouteFromHash();
});
window.addEventListener('hashchange', () => {
  if (!state.currentUser) return;
  const { page, tab } = _routeFromHash();
  const want = (PAGE_ALIASES[page] || [page])[0] || 'library';
  if (want !== state.currentPage || tab) showRouteFromHash();
});

// The sidebar shows the release that is running ("v1.23.0", or "v1.23.0 + 3
// changes" for a build of main after it); the commit is in the tooltip.
function versionLabel(v) {
  const commit = (v.commit && v.commit !== 'unknown') ? v.commit.slice(0, 7) : '';
  const m = /^(v[^+]+)(?:\+(\d+))?$/.exec(v.version || '');
  if (!m) return commit ? `build ${commit}` : 'development build';
  const n = Number(m[2] || 0);
  return n ? `${m[1]} + ${n} change${n === 1 ? '' : 's'}` : m[1];
}

async function loadVersionLabel() {
  const el = document.getElementById('logo-version');
  if (!el) return;
  try {
    const v = await (await fetch('/api/version')).json();
    let built = '';
    if (v.built && v.built !== 'unknown') {
      const d = new Date(v.built);
      if (!isNaN(d)) built = d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
    }
    const commit = v.commit && v.commit !== 'unknown' ? v.commit : '';
    el.textContent = versionLabel(v);
    el.title = [commit && `Commit ${commit.slice(0, 7)}`, built && `built ${built}`].filter(Boolean).join(', ');
  } catch (e) { el.textContent = ''; }
}

// ── Tab switching helpers ──────────────────────────────────────────────────

function showLibTab(tab) {
  // Music is a type inside Browse (beside Movies and Shows); old #library/music links still land there
  const wantMusic = tab === 'music';
  if (!document.querySelector(`[data-libtab="${tab}"]`)) tab = 'browse';
  document.querySelectorAll('[data-libtab]').forEach(t => t.classList.remove('active'));
  document.querySelector(`[data-libtab="${tab}"]`)?.classList.add('active');
  document.getElementById('lib-tab-browse').style.display = tab === 'browse' ? '' : 'none';
  document.getElementById('lib-tab-following').style.display = tab === 'following' ? '' : 'none';
  if (tab === 'following') loadFollowing();
  if (wantMusic) {
    const btn = document.querySelector('[data-libtype="music"]');
    if (btn) { setLibType('music', btn); return; }
  }
  setRoute('library', tab === 'browse' ? null : tab);
}

function showJellyfinTab(tab) {
  if (tab !== 'playlists') tab = 'home';
  document.querySelectorAll('[data-jftab]').forEach(t => t.classList.remove('active'));
  document.querySelector(`[data-jftab="${tab}"]`)?.classList.add('active');
  document.getElementById('jf-tab-home').style.display = tab === 'home' ? '' : 'none';
  document.getElementById('jf-tab-playlists').style.display = tab === 'playlists' ? '' : 'none';
  // Show/hide action buttons (only relevant on playlists tab)
  const actions = document.getElementById('jf-tab-actions');
  if (actions) actions.style.display = tab === 'playlists' ? 'flex' : 'none';
  // Load tab content on switch
  if (tab === 'playlists') { loadAutoPlaylists(); loadTagRules(); }
  if (tab === 'home') loadHomeScreen();
  setRoute('jellyfin', tab === 'home' ? null : tab);
}

function showDiscoverTab(tab) {
  if (!['browse', 'lists', 'activity'].includes(tab)) tab = 'browse';
  document.querySelectorAll('[data-discovertab]').forEach(t => t.classList.remove('active'));
  document.querySelector(`[data-discovertab="${tab}"]`)?.classList.add('active');
  document.getElementById('discover-tab-browse').style.display = tab === 'browse' ? '' : 'none';
  document.getElementById('discover-tab-lists').style.display = tab === 'lists' ? '' : 'none';
  document.getElementById('discover-tab-activity').style.display = tab === 'activity' ? '' : 'none';
  if (tab === 'browse') loadDiscover();
  if (tab === 'lists') loadLists();
  if (tab === 'activity') { startActivityPolling(); renderActivity(); if (typeof famLoadMyRequests === 'function') famLoadMyRequests(); }
  else stopActivityPolling();
  setRoute('discover', tab === 'browse' ? null : tab);
}

// Settings sections that moved, by their old names (old links still work).
const SETTINGS_ALIASES = {
  connections: 'services', integrations: 'services', paths: 'advanced',
  'playlists-info': 'services', providers: null, music: null, users: null,
};
function showSettingsSection(name) {
  if (name in SETTINGS_ALIASES) {
    // Providers and Music are Sources now
    // Users is People now
    if (name === 'users') { showPage('people'); return; }
    if (SETTINGS_ALIASES[name] === null) { showPage('sources', name === 'music' ? 'music' : 'providers'); return; }
    name = SETTINGS_ALIASES[name];
  }
  if (!document.getElementById(`section-${name}`)) name = 'services';
  state.currentSettingsSection = name;
  document.querySelectorAll('.settings-section').forEach(s => s.classList.remove('active'));
  document.querySelectorAll('.settings-nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById(`section-${name}`)?.classList.add('active');
  document.querySelector(`.settings-nav-item[data-section="${name}"]`)?.classList.add('active');
  if (state.currentPage === 'settings') setRoute('settings', name);
  if (name === 'signin' && typeof famLoadServer === 'function') famLoadServer();
  if (name === 'about') loadAbout();
  if (name === 'advanced') loadArtworkLanguage();
  if (name === 'backup' && typeof bkLoad === 'function') bkLoad();
}

// ── Settings → About: which versions run (GET /api/about) ──────────────────

async function loadAbout() {
  const el = document.getElementById('about-versions');
  if (!el) return;
  let d;
  try {
    d = await api('/api/about');
  } catch (e) {
    el.innerHTML = `<div class="fam-error">Couldn’t read the versions: ${escHtml(e.message)}</div>`;
    return;
  }
  el.innerHTML = _aboutRender(d);
}

function _aboutRow(label, value, extra = '') {
  return `<div class="about-row"><div class="about-label">${label}</div><div><div class="about-value">${value}</div>${extra}</div></div>`;
}

function _aboutRender(d) {
  const ok = '<span class="about-ok">&#10003; up to date</span>';
  const s = d.server || {};
  const built = s.built ? new Date(s.built) : null;
  const sub = [s.commit && `commit ${escHtml(s.commit.slice(0, 7))}`,
               built && !isNaN(built) && `built ${built.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })}`]
    .filter(Boolean).join(', ');
  let serverNote = '';
  if (s.update) {
    serverNote = `<div class="fam-note warn"><span>New version available: <strong>${escHtml(s.latest.version)}</strong>. Pull the new image to update.</span>
      <a class="fam-link" href="${escHtml(s.latest.page)}" target="_blank" rel="noopener">Release notes</a></div>`;
  } else if (!s.latest) {
    serverNote = `<div class="fam-hint">GitHub couldn’t be asked for the newest release just now. <a class="fam-link" href="${escHtml(s.releases)}" target="_blank" rel="noopener">Releases</a></div>`;
  }
  let html = _aboutRow('Tentacle server',
    `${escHtml(versionLabel(s))}${s.update || !s.latest || !s.version ? '' : ok}${sub ? `<span class="about-sub">${sub}</span>` : ''}`,
    serverNote);

  if (d.problem) {
    return html + `<div class="fam-error" style="padding:12px 0">${escHtml(d.problem)}</div>`;
  }
  const p = d.plugin || {};
  let pluginNote = '';
  if (!p.version) {
    pluginNote = `<div class="fam-note warn"><span>The Tentacle plugin isn’t installed in Jellyfin: Jellyfin’s home screen, Discover and live updates need it. Install it from Jellyfin’s catalogue (Dashboard → Plugins).</span></div>`;
  } else if (p.too_old) {
    const fix = p.restart_for
      ? `${escHtml(p.restart_for)} is installed already: restart Jellyfin to run it.`
      : 'Update it in Jellyfin (Dashboard → Plugins → Catalog → Tentacle), then restart Jellyfin.';
    pluginNote = `<div class="fam-note warn"><span><strong>This plugin is older than this server needs</strong> (${escHtml(p.minimum)} or newer): parts of Jellyfin’s home screen and Live TV may not work. ${fix}</span></div>`;
  } else if (p.restart_for) {
    pluginNote += `<div class="fam-hint">${escHtml(p.restart_for)} is installed and runs after Jellyfin restarts.</div>`;
  }
  if (p.version && p.catalog === false) {
    pluginNote += `<div class="fam-hint">Jellyfin updates the plugin itself only from Tentacle’s catalogue, which isn’t in its list: add <span class="mono">${escHtml(p.catalog_url)}</span> under Dashboard → Plugins → Repositories.</div>`;
  } else if (p.version) {
    pluginNote += `<div class="fam-hint">Jellyfin updates it from Tentacle’s catalogue by itself (Scheduled tasks → Update Plugins, daily); a new version runs after Jellyfin restarts.</div>`;
  }
  html += _aboutRow('Jellyfin plugin',
    p.version ? `${escHtml(p.version)}${p.too_old ? '' : `<span class="about-sub">needs ${escHtml(p.minimum)} or newer</span>`}` : 'Not installed',
    pluginNote);

  const j = d.jellyfin || {};
  html += _aboutRow('Jellyfin', escHtml(j.version || 'unknown'));

  const newest = d.tv_latest && d.tv_latest.version;
  const tvs = (d.tv_apps || []).map(t => {
    const state = t.up_to_date || !newest ? '<span class="about-ok">&#10003;</span>'
      : `<span class="fam-warn-text" title="The TV offers the new version the next time Tentacle opens">${escHtml(newest)} waiting</span>`;
    const waiting = (t.waiting || []).length
      ? `<div class="fam-hint fam-warn-text">Needs a newer Tentacle server or plugin for: ${t.waiting.map(escHtml).join('; ')}</div>` : '';
    return `<div class="about-tv"><span>${escHtml(t.name)}</span><span style="color:var(--text3)">${escHtml(t.version)}</span>${state}</div>${waiting}`;
  }).join('');
  html += _aboutRow('TV app',
    newest ? `Newest ${escHtml(newest)}` : 'Tentacle Android TV',
    tvs ? `<div style="margin-top:6px">${tvs}</div>` : '<div class="fam-hint">Nobody has signed in on the Tentacle TV app yet.</div>');
  return html;
}

// Escape text before it is interpolated into an innerHTML string. Jellyfin
// display names are attacker-settable and reach the *unauthenticated* login
// picker, so this must run on every such value.
function escHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// A channel logo for an <img>: Tentacle's own framed copy (#1043) is given
// at the address Jellyfin reaches Tentacle by, which this page may not:
// load it from this page's own address instead.
function logoSrc(url) {
  return String(url || '').replace(/^https?:\/\/[^/]+(\/api\/live\/logo\/[0-9a-f]{20}\.(?:png|jpg|gif|webp|svg))$/, '$1');
}

// ── API Helper ────────────────────────────────────────────────────────────
async function api(url, options = {}) {
  const defaults = { headers: { 'Content-Type': 'application/json' } };
  const merged = { ...defaults, ...options };
  if (merged.body && typeof merged.body === 'object') {
    merged.body = JSON.stringify(merged.body);
  }
  if (merged.method && merged.method !== 'GET' && typeof live !== 'undefined') live.lastWrite = Date.now();
  let r;
  try {
    r = await fetch(url, merged);
  } catch (e) {
    // The browser's own words ("Failed to fetch", "Load failed") say nothing to a person
    if (e.name === 'TypeError') e.message = 'Tentacle didn’t answer. Check your connection and try again.';
    throw e;
  }
  if (r.status === 401) {
    if (!state.sessionExpired) {
      state.sessionExpired = true;
      stopAllPolling();
    }
    showLoginOverlay();
    const err = new Error('Session expired');
    err.sessionExpired = true;
    throw err;
  }
  if (!r.ok) {
    const err = await r.json().catch(() => ({ detail: r.statusText }));
    // A refused form answers with a list, one entry per field
    const why = Array.isArray(err.detail) ? err.detail.map(d => d.msg || String(d)).join('; ') : err.detail;
    throw new Error(why || 'Request failed');
  }
  return r.json();
}

// ── Toast ─────────────────────────────────────────────────────────────────
function toast(msg, type = 'success', duration = 3500) {
  const icons = { success: '✓', error: '✕', info: 'ℹ', warning: '⚠', loading: '' };
  const colors = { success: 'green', error: 'red', warning: 'amber' };
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  const icon = type === 'loading'
    ? '<span class="toast-spinner"></span>'
    : `<span style="color:var(--${colors[type] || 'blue'})">${icons[type] ?? ''}</span>`;
  // The message is text: messages carry titles and other services' error
  // text, so they are never read as markup (callers pass plain text).
  el.innerHTML = `${icon} `;
  el.appendChild(document.createTextNode(msg == null ? '' : String(msg)));
  document.getElementById('toasts').appendChild(el);
  if (duration > 0) setTimeout(() => el.remove(), duration);
  return el;
}

// ── Setup Wizard ──────────────────────────────────────────────────────────
let _setupStep = 1;
// Track whether user skipped from step 3 to 5 (no Radarr/Sonarr)
let _setupSkippedArr = false;

function setupGoTo(step) {
  _setupStep = step;
  document.querySelectorAll('.setup-step').forEach(el => el.style.display = 'none');
  document.getElementById(`setup-step-${step}`).style.display = 'block';
  // Update progress pips
  document.querySelectorAll('.setup-pip').forEach(pip => {
    const s = parseInt(pip.dataset.step);
    pip.className = 'setup-pip' + (s < step ? ' done' : s === step ? ' active' : '');
  });
}

// Back button on step 5 — go to 4 if they came from arr, or 2 if they skipped
function setupGoBack() {
  setupGoTo(_setupSkippedArr ? 2 : 4);
}

async function testSetupJellyfin() {
  const url = document.getElementById('setup-jellyfin-url').value.trim();
  const key = document.getElementById('setup-jellyfin-key').value.trim();
  const el = document.getElementById('setup-jellyfin-result');
  if (!url || !key) { el.innerHTML = '<span style="color:var(--red)">Enter URL and API key first</span>'; return; }
  el.innerHTML = 'Testing...';
  try {
    const r = await api('/api/settings/test', { method: 'POST', body: { type: 'jellyfin', url, api_key: key } });
    el.innerHTML = `<span style="color:var(--green)">${escHtml(r.message)}</span>`;
  } catch (e) {
    el.innerHTML = `<span style="color:var(--red)">${escHtml(e.message)}</span>`;
  }
}

async function setupStep1Next() {
  const jfUrl = document.getElementById('setup-jellyfin-url').value.trim();
  const jfKey = document.getElementById('setup-jellyfin-key').value.trim();
  if (!jfUrl || !jfKey) {
    toast('Jellyfin URL and API key are required', 'error');
    return;
  }
  // Save Jellyfin settings immediately so login endpoint can use them
  try {
    await api('/api/settings', { method: 'POST', body: { settings: { jellyfin_url: jfUrl, jellyfin_api_key: jfKey } } });
  } catch (e) {
    toast(e.message, 'error');
    return;
  }
  setupGoTo(2);
}

async function setupStep2Next() {
  const username = document.getElementById('setup-jf-username').value.trim();
  const password = document.getElementById('setup-jf-password').value;
  const errorEl = document.getElementById('setup-jf-login-error');
  const successEl = document.getElementById('setup-jf-login-success');
  const btn = document.getElementById('setup-login-btn');

  if (!username) {
    errorEl.textContent = 'Username is required';
    errorEl.style.display = 'block';
    successEl.style.display = 'none';
    return;
  }

  btn.disabled = true;
  btn.textContent = 'Logging in...';
  errorEl.style.display = 'none';
  successEl.style.display = 'none';

  try {
    // Use the real login endpoint — creates TentacleUser + sets session cookie
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || 'Login failed');
    }
    const user = await r.json();
    state.currentUser = user;
    // Also save jellyfin_user_id/name in settings for backwards compat
    await api('/api/settings', { method: 'POST', body: { settings: {
      jellyfin_user_id: user.jellyfin_user_id,
      jellyfin_user_name: user.display_name,
    }}});
    successEl.textContent = `Logged in as ${user.display_name}`;
    successEl.style.display = 'block';
    // Brief pause so user sees success, then advance
    setTimeout(() => setupGoTo(3), 600);
  } catch (e) {
    errorEl.textContent = e.message || 'Login failed';
    errorEl.style.display = 'block';
  } finally {
    btn.disabled = false;
    btn.textContent = 'Login & Continue →';
  }
}

async function testSetupArr(type) {
  const url = document.getElementById(`setup-${type}-url`).value.trim();
  const key = document.getElementById(`setup-${type}-key`).value.trim();
  const el = document.getElementById(`setup-${type}-result`);
  if (!url || !key) { el.innerHTML = '<span style="color:var(--red)">Enter URL and API key</span>'; return; }
  el.innerHTML = 'Testing...';
  try {
    const r = await api('/api/settings/test', { method: 'POST', body: { type, url, api_key: key } });
    el.innerHTML = `<span style="color:var(--green)">${escHtml(r.message)}</span>`;
  } catch (e) {
    el.innerHTML = `<span style="color:var(--red)">${escHtml(e.message)}</span>`;
    return;
  }
  // Connected: offer the default quality profile right here.
  const wrap = document.getElementById(`setup-${type}-profile-wrap`);
  const select = document.getElementById(`setup-${type}-profile`);
  if (!wrap || !select) return;
  try {
    const opts = await api('/api/settings/service-options', { method: 'POST', body: { type, url, api_key: key } });
    select.innerHTML = '<option value="">— Pick a default —</option>' +
      (opts.quality_profiles || []).map(p => `<option value="${escHtml(String(p.id))}">${escHtml(p.name)}</option>`).join('');
    wrap.style.display = '';
  } catch (_) { /* pick it later in Settings → Services */ }
}

async function setupStep3Next() {
  // Save Radarr/Sonarr settings
  const settings = {};
  const radarrUrl = document.getElementById('setup-radarr-url').value.trim();
  const radarrKey = document.getElementById('setup-radarr-key').value.trim();
  const sonarrUrl = document.getElementById('setup-sonarr-url').value.trim();
  const sonarrKey = document.getElementById('setup-sonarr-key').value.trim();
  if (radarrUrl) settings.radarr_url = radarrUrl;
  if (radarrKey) settings.radarr_api_key = radarrKey;
  if (sonarrUrl) settings.sonarr_url = sonarrUrl;
  if (sonarrKey) settings.sonarr_api_key = sonarrKey;
  for (const svc of ['radarr', 'sonarr']) {
    const profile = document.getElementById(`setup-${svc}-profile`)?.value;
    if (profile) settings[`${svc}_quality_profile_id`] = profile;
  }

  if (Object.keys(settings).length) {
    try {
      await api('/api/settings', { method: 'POST', body: { settings } });
      // Start scanning Radarr/Sonarr in background immediately
      api('/api/settings/initial-scan', { method: 'POST' }).catch(() => {});
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  _setupSkippedArr = false;

  // Show webhook step only if at least one arr was configured
  if (radarrUrl || sonarrUrl) {
    // Pre-populate webhook host from Tentacle's own URL if possible
    const webhookHost = document.getElementById('setup-webhook-host');
    if (!webhookHost.value) {
      webhookHost.value = `${window.location.protocol}//${window.location.host}`;
    }
    updateSetupWebhookUrls();
    // Show relevant webhook sections
    document.getElementById('setup-webhook-radarr-section').style.display = radarrUrl ? 'block' : 'none';
    document.getElementById('setup-webhook-sonarr-section').style.display = sonarrUrl ? 'block' : 'none';
    setupGoTo(4);
  } else {
    setupGoTo(5);
  }
}

function updateSetupWebhookUrls() {
  let base = document.getElementById('setup-webhook-host').value.trim();
  if (!base) {
    document.getElementById('setup-webhook-urls').style.display = 'none';
    return;
  }
  // Ensure it has a protocol
  if (!/^https?:\/\//i.test(base)) base = `http://${base}`;
  base = base.replace(/\/+$/, '');
  document.getElementById('setup-radarr-webhook-url').value = `${base}/api/radarr/webhook`;
  document.getElementById('setup-sonarr-webhook-url').value = `${base}/api/sonarr/webhook`;
  document.getElementById('setup-webhook-urls').style.display = 'block';
}

async function copySetupWebhook(type) {
  const url = document.getElementById(`setup-${type}-webhook-url`).value;
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    toast('Copied!');
  } catch (_) {
    toast('Copy failed — use HTTPS or copy manually', 'error');
  }
}

async function completeSetup() {
  const settings = {};
  const tmdb = document.getElementById('setup-tmdb').value.trim();
  const trakt = document.getElementById('setup-trakt').value.trim();
  const logodev = document.getElementById('setup-logodev').value.trim();
  if (tmdb) settings.tmdb_bearer_token = tmdb;
  if (trakt) settings.trakt_client_id = trakt;
  if (logodev) settings.logodev_api_key = logodev;

  // Tentacle's one address (Settings → Services shows it): webhooks, the
  // Live TV tuner, YouTube and IPTV files all hand it out
  const address = document.getElementById('setup-webhook-host').value.trim();
  if (address) {
    settings.youtube_base_url = (/^https?:\/\//i.test(address) ? address : `http://${address}`).replace(/\/+$/, '');
  }

  settings.setup_complete = 'true';

  try {
    await api('/api/settings', { method: 'POST', body: { settings } });
    // Go to plugin install step instead of finishing
    setupGoTo(6);
    if (typeof untrSetupNote === 'function') untrSetupNote();
  } catch (e) {
    toast(e.message, 'error');
  }
}

function finishSetup() {
  // Full reload so checkAuth() runs with the session cookie set during setup
  window.location.reload();
}

async function copyPluginUrl() {
  const url = document.getElementById('setup-plugin-url').value;
  try {
    await navigator.clipboard.writeText(url);
    toast('Copied!');
  } catch (_) {
    toast('Copy failed — use HTTPS or copy manually', 'error');
  }
}

function skipSetup() {
  document.getElementById('setup-overlay').style.display = 'none';
  api('/api/settings', { method: 'POST', body: { settings: { setup_complete: 'true' } } });
}

// ── Dashboard removed — stats moved to Library, sync to VOD ──────────────

// ── Stale VOD Files ──────────────────────────────────────────────────────
let _staleData = null;

// checkStaleFiles() is defined in pages.js (with one-time guard)

function confirmDeleteStaleFiles() {
  if (!_staleData) return;
  document.getElementById('stale-confirm-strm').textContent = _staleData.strm_count;
  document.getElementById('stale-confirm-nfo').textContent = _staleData.nfo_count;
  showModal('stale-confirm-modal');
}

async function executeDeleteStaleFiles() {
  closeModal('stale-confirm-modal');
  try {
    const res = await api('/api/settings/stale-files/delete', { method: 'POST', body: JSON.stringify({ confirm: true }) });
    document.getElementById('stale-files-banner').style.display = 'none';
    toast(`Deleted ${res.deleted_strm} .strm and ${res.deleted_nfo} .nfo files`);
  } catch (e) {
    toast('Failed to delete files', 'error');
  }
}

async function dismissStaleFiles() {
  try { await api('/api/settings/stale-files/dismiss', { method: 'POST' }); } catch (e) { /* ignore */ }
  document.getElementById('stale-files-banner').style.display = 'none';
}

function dashTimeAgo(isoStr) {
  if (!isoStr) return null;
  const d = new Date(isoStr.endsWith('Z') ? isoStr : isoStr + 'Z');
  const now = new Date();
  const diffMs = now - d;
  if (diffMs < 0) return 'just now';
  const mins = Math.floor(diffMs / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  if (days === 1) return 'yesterday';
  if (days < 7) return `${days}d ago`;
  return d.toLocaleDateString();
}

function dashNextSync(cron) {
  if (!cron) return 'Next sync: 3:00 AM';
  const parts = cron.trim().split(/\s+/);
  if (parts.length >= 2) {
    const h = parseInt(parts[1]) || 0;
    const m = parseInt(parts[0]) || 0;
    const ampm = h >= 12 ? 'PM' : 'AM';
    const h12 = h % 12 || 12;
    return `Next sync: ${h12}:${String(m).padStart(2, '0')} ${ampm}`;
  }
  return 'Next sync: 3:00 AM';
}

// Sync schedule stored as a 5-field cron; the UI shows a friendly daily time.
function cronToTime(cron) {
  const p = (cron || '').trim().split(/\s+/);
  if (p.length >= 2) {
    const m = parseInt(p[0], 10), h = parseInt(p[1], 10);
    if (!isNaN(m) && !isNaN(h) && h >= 0 && h < 24 && m >= 0 && m < 60) {
      return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
    }
  }
  return '03:00';
}

function timeToCron(t) {
  const [h, m] = (t || '03:00').split(':').map(x => parseInt(x, 10) || 0);
  return `${m} ${h} * * *`; // daily at H:M
}

// Fetch + show the effective timezone and next run under the time picker.
async function loadScheduleInfo() {
  try {
    const info = await api('/api/settings/schedule-info');
    const hint = document.getElementById('sync_schedule_hint');
    if (!hint) return;
    // A cron that isn't "M H * * *" (set before this page showed a time, or
    // through the API) is kept by Save until the time is changed (#385).
    const daily = /^\d{1,2}\s+\d{1,2}\s+\*\s+\*\s+\*$/.test((info.cron || '').trim());
    // One the scheduler can't use runs at the default 03:00 instead (#458).
    let txt = info.usable === false
      ? `Stored schedule "${info.cron}" is not a valid cron, so the sync runs every day at 03:00; a time set here replaces it`
      : daily || !info.cron ? 'Runs every day at this time'
      : `Custom schedule "${info.cron}", kept as it is; a time set here replaces it with a daily sync`;
    if (info.timezone) {
      txt += ` · timezone ${info.timezone}`;
      if (info.timezone_abbr) txt += ` (${info.timezone_abbr})`;
    }
    if (info.next_run_human) txt += ` · next run: ${info.next_run_human}`;
    hint.textContent = txt + '.';
  } catch (e) { /* keep default hint */ }
}

// ── Providers ─────────────────────────────────────────────────────────────
// The cards (loadProviders, renderProviderCard) are in sources.js.

function showAddProvider() {
  state.editingProviderId = null;
  document.getElementById('provider-modal-title').textContent = 'Add Provider';
  document.getElementById('edit-provider-id').value = '';
  document.getElementById('p-name').value = '';
  document.getElementById('p-url').value = '';
  document.getElementById('p-user').value = '';
  document.getElementById('p-pass').value = '';
  document.getElementById('p-priority').value = '1';
  document.getElementById('p-require-tmdb').checked = true;
  document.getElementById('p-type').value = 'xtream';
  document.getElementById('p-m3u-url').value = '';
  document.getElementById('p-epg-url').value = '';
  onProviderTypeChange();
  showModal('modal-add-provider');
}

// Show/hide Xtream vs M3U fields based on the selected provider type.
function onProviderTypeChange() {
  const type = document.getElementById('p-type').value;
  const isM3u = type === 'm3u_url' || type === 'm3u_file';
  document.getElementById('p-xtream-fields').style.display = isM3u ? 'none' : '';
  document.getElementById('p-m3u-fields').style.display = isM3u ? '' : 'none';
  if (isM3u) {
    const isFile = type === 'm3u_file';
    document.getElementById('p-m3u-label').textContent = isFile ? 'Playlist file' : 'Playlist link';
    document.getElementById('p-m3u-hint').textContent = isFile
      ? 'The file\'s path inside Tentacle\'s container: put it in Tentacle\'s data folder and enter /data/<file name>. It is read again at every sync.'
      : 'Its channels go to Live TV, its films and series to the library (matched to TMDB), and its guide is read from it.';
    document.getElementById('p-m3u-url').placeholder = isFile
      ? '/data/playlist.m3u'
      : 'http://provider.com/get.php?username=…&password=…&type=m3u_plus';
  }
  _providerLinkHints();
}

// An Xtream panel's playlist link: get.php?username=…&password=… on its server.
function _xtreamFromLink(text) {
  let u;
  try { u = new URL((text || '').trim()); } catch (e) { return null; }
  if (!/^https?:$/.test(u.protocol) || !/\/(get|player_api)\.php$/i.test(u.pathname)) return null;
  const user = u.searchParams.get('username'), pass = u.searchParams.get('password');
  if (!user || !pass) return null;
  const prefix = u.pathname.replace(/\/(get|player_api)\.php$/i, '');
  return { server: `${u.protocol}//${u.host}${prefix}`, user, pass };
}

// A pasted address that belongs in another box: a get.php link in the Xtream
// server box is split into server, username and password; a playlist link
// there or in the file box moves to the link box; a path in the link box to
// the file box.
function onProviderAddressInput(el) {
  const v = (el.value || '').trim();
  const type = document.getElementById('p-type');
  if (el.id === 'p-url') {
    const x = _xtreamFromLink(v);
    if (x) {
      el.value = x.server;
      document.getElementById('p-user').value = x.user;
      document.getElementById('p-pass').value = x.pass;
      _providerHint('p-url-hint', 'Filled in from the Xtream link you pasted.');
      return;
    }
    if (/^https?:\/\/\S+\.m3u8?(\?|$)/i.test(v) || /[?&]type=m3u/i.test(v)) {
      type.value = 'm3u_url';
      document.getElementById('p-m3u-url').value = v;
      el.value = '';
      onProviderTypeChange();
      _providerHint('p-m3u-hint', 'That is a playlist link, so it is added as one.');
      return;
    }
    _providerHint('p-url-hint', '');
    return;
  }
  if (type.value === 'm3u_file' && /^https?:\/\//i.test(v)) {
    type.value = 'm3u_url';
    onProviderTypeChange();
  } else if (type.value === 'm3u_url' && v.startsWith('/')) {
    type.value = 'm3u_file';
    onProviderTypeChange();
  }
  _providerLinkHints();
}

function _providerHint(id, text) {
  const el = document.getElementById(id);
  if (!el) return;
  if (text) { el.textContent = text; el.style.display = ''; }
  else if (id === 'p-url-hint') el.style.display = 'none';
}

function _providerLinkHints() {
  const isLink = document.getElementById('p-type').value === 'm3u_url';
  const x = isLink ? _xtreamFromLink(document.getElementById('p-m3u-url').value) : null;
  document.getElementById('p-m3u-xtream').style.display = x ? '' : 'none';
}

function useLinkAsXtream() {
  const x = _xtreamFromLink(document.getElementById('p-m3u-url').value);
  if (!x) return;
  document.getElementById('p-type').value = 'xtream';
  document.getElementById('p-url').value = x.server;
  document.getElementById('p-user').value = x.user;
  document.getElementById('p-pass').value = x.pass;
  document.getElementById('p-m3u-url').value = '';
  onProviderTypeChange();
  _providerHint('p-url-hint', 'Filled in from the playlist link.');
}

function editProvider(id) {
  const p = state.providers.find(p => p.id === id);
  if (!p) return;
  state.editingProviderId = id;
  document.getElementById('provider-modal-title').textContent = 'Edit Provider';
  document.getElementById('edit-provider-id').value = id;
  document.getElementById('p-name').value = p.name;
  document.getElementById('p-url').value = p.server_url;
  document.getElementById('p-user').value = p.username;
  document.getElementById('p-pass').value = '';
  document.getElementById('p-priority').value = p.priority;
  document.getElementById('p-require-tmdb').checked = p.require_tmdb_match !== false;
  document.getElementById('p-type').value = p.provider_type || 'xtream';
  document.getElementById('p-m3u-url').value = p.m3u_url || '';
  document.getElementById('p-epg-url').value = p.epg_url || '';
  onProviderTypeChange();
  showModal('modal-add-provider');
}

// One save at a time per form: a second click while the first is on its way
// would add the same thing twice. Returns null for that second click.
const _savesRunning = new Set();
async function saveOnce(key, send) {
  if (_savesRunning.has(key)) return null;
  _savesRunning.add(key);
  try {
    return (await send()) || {};
  } finally {
    _savesRunning.delete(key);
  }
}

// A page whose first load failed: what, and Try again, in place of an empty
// page. Without text the note goes away.
function pageLoadNote(pageId, text, retry) {
  const page = document.getElementById(pageId);
  if (!page) return;
  page.querySelector('.load-failed')?.remove();
  // A spinner under the note would say it is still being tried
  page.querySelectorAll('.loading-state').forEach(e => { e.style.display = text ? 'none' : ''; });
  if (!text) return;
  const box = document.createElement('div');
  box.className = 'empty-state load-failed';
  box.setAttribute('role', 'alert');
  const p = document.createElement('p');
  p.textContent = text;
  const b = document.createElement('button');
  b.className = 'btn btn-secondary btn-sm';
  b.textContent = 'Try again';
  b.onclick = () => { pageLoadNote(pageId); retry(); };
  box.append(p, b);
  const head = page.querySelector('.mych-head');
  if (head) head.after(box); else page.prepend(box);
}

async function saveProvider() {
  const id = state.editingProviderId;
  const type = document.getElementById('p-type').value;
  const isM3u = type === 'm3u_url' || type === 'm3u_file';
  const body = {
    name: document.getElementById('p-name').value.trim(),
    provider_type: type,
    priority: parseInt(document.getElementById('p-priority').value) || 1,
    require_tmdb_match: document.getElementById('p-require-tmdb').checked,
  };

  if (!body.name) { toast('Provider name is required', 'error'); return; }

  if (isM3u) {
    body.m3u_url = document.getElementById('p-m3u-url').value.trim();
    if (!body.m3u_url) { toast(type === 'm3u_file' ? 'Enter the playlist file\'s path' : 'Enter the playlist link', 'error'); return; }
    body.epg_url = document.getElementById('p-epg-url').value.trim();
  } else {
    body.server_url = document.getElementById('p-url').value.trim();
    body.username = document.getElementById('p-user').value.trim();
    body.password = document.getElementById('p-pass').value.trim();
    if (!body.server_url || !body.username) {
      toast('Server URL and username are required', 'error');
      return;
    }
  }

  // For edits, don't require password if empty
  if (id && !isM3u && !body.password) delete body.password;

  try {
    let providerId = id;
    if (id) {
      if (!await saveOnce('provider', () => api(`/api/providers/${id}`, { method: 'PUT', body }))) return;
      toast('Provider updated');
    } else {
      if (!isM3u && !body.password) { toast('Password required', 'error'); return; }
      const result = await saveOnce('provider', () => api('/api/providers', { method: 'POST', body }));
      if (!result) return;
      providerId = result.id;
      toast('Provider added — connecting...', 'info');
    }
    closeModal('modal-add-provider');
    // Auto-test, fetch categories, and sync live groups
    try {
      const r = await api(`/api/providers/${providerId}/test`, { method: 'POST' });
      toast('Provider connected successfully');
      // Auto-fetch VOD categories if applicable
      if (r.has_vod || r.has_series) {
        api(`/api/providers/${providerId}/fetch-categories`, { method: 'POST' }).catch(() => {});
      }
      // Auto-sync live groups if applicable
      if (r.has_live) {
        api(`/api/live/sync/${providerId}`, { method: 'POST' }).catch(() => {});
      }
    } catch (e) {
      toast('Provider saved but connection failed — check credentials', 'error');
    }
    loadProviders();
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function testProvider(id) {
  toast('Testing connection...', 'info');
  try {
    const r = await api(`/api/providers/${id}/test`, { method: 'POST' });
    const parts = [];
    if (r.expiry) parts.push(`expires ${new Date(r.expiry).toLocaleDateString()}`);
    if (r.max_connections) parts.push(`${r.max_connections} connection${r.max_connections === 1 ? '' : 's'} at once`);
    const offers = [r.has_live && 'live channels', r.has_vod && 'films', r.has_series && 'series'].filter(Boolean);
    if (!parts.length && offers.length) parts.push(offers.join(', '));
    toast(parts.length ? `Connected — ${parts.join(', ')}` : 'Connected');
    loadProviders();
  } catch (e) {
    toast(e.message, 'error');
    loadProviders();
  }
}

async function refreshProvider(id) {
  toast('Testing provider connection...', 'info');
  try {
    await api(`/api/providers/${id}/test`, { method: 'POST' });
    toast('Provider connection OK');
    loadProviders();
  } catch (e) {
    toast(e.message, 'error');
    loadProviders();
  }
}

function confirmDeleteProvider(id, name) {
  state.pendingDeleteProviderId = id;
  document.getElementById('delete-provider-name').textContent = name;
  showModal('modal-delete-provider');
}

async function executeDeleteProvider() {
  const id = state.pendingDeleteProviderId;
  if (!id) return;
  closeModal('modal-delete-provider');
  toast('Deleting provider and all content...', 'info');
  try {
    await api(`/api/providers/${id}`, { method: 'DELETE' });
    toast('Provider and all associated content deleted');
    loadProviders();
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function fetchCategoriesForProvider(id) {
  try {
    await api(`/api/providers/${id}/fetch-categories`, { method: 'POST' });
  } catch (e) {}
}

// ── Categories Modal ───────────────────────────────────────────────────────
async function manageCategories(providerId, providerName) {
  document.getElementById('cat-modal-title').textContent = `Categories — ${providerName}`;
  document.getElementById('cat-list').innerHTML = '<div class="loading-state"><div class="spinner"></div></div>';
  showModal('modal-categories');
  state.currentProviderId = providerId;

  // Fetch categories (also refresh from provider)
  try {
    await api(`/api/providers/${providerId}/fetch-categories`, { method: 'POST' });
  } catch (e) {}

  try {
    const cats = await api(`/api/providers/${providerId}/categories`);
    state.categories = cats;
    renderCatList();
  } catch (e) {
    document.getElementById('cat-list').innerHTML = '<div class="empty-state"><p>Failed to load categories</p></div>';
  }
}

function renderCatList() {
  const search = document.getElementById('cat-search').value.toLowerCase();
  const filter = state.catFilter;

  let cats = state.categories.filter(c => {
    if (search && !c.name.toLowerCase().includes(search)) return false;
    if (filter === 'movie') return c.type === 'movie';
    if (filter === 'series') return c.type === 'series';
    if (filter === 'active') return c.whitelisted;
    if (filter === 'english') return c.is_likely_english && !c.is_foreign;
    return true;
  });

  document.getElementById('cat-count').textContent =
    `Showing ${cats.length} of ${state.categories.length} categories — ${state.categories.filter(c=>c.whitelisted).length} active`;

  if (!cats.length) {
    document.getElementById('cat-list').innerHTML = '<div class="empty-state"><p>No categories match filter</p></div>';
    return;
  }

  document.getElementById('cat-list').innerHTML = cats.map(c => `
    <div class="cat-row ${c.whitelisted ? 'whitelisted' : ''}" data-id="${c.id}">
      <input type="checkbox" class="cat-checkbox" id="cat-${c.id}"
        ${c.whitelisted ? 'checked' : ''}
        onchange="toggleCatLocal(${c.id}, this.checked)">
      <label for="cat-${c.id}" class="cat-name" title="${escHtml(c.name)}">${escHtml(c.name)}</label>
      <span class="badge ${c.type === 'movie' ? 'badge-accent' : 'badge-pink'}">${escHtml(c.type)}</span>
      ${c.source_tag ? `<span class="badge badge-gray">${escHtml(c.source_tag)}</span>` : ''}
      ${c.title_count ? `<span style="font-size:11px;color:var(--text3);font-family:'DM Mono',monospace">${c.title_count}</span>` : ''}
    </div>
  `).join('');
}

function toggleCatLocal(id, checked) {
  const cat = state.categories.find(c => c.id === id);
  if (cat) cat.whitelisted = checked;
  const row = document.querySelector(`.cat-row[data-id="${id}"]`);
  if (row) row.classList.toggle('whitelisted', checked);
}

function filterCats() { renderCatList(); }

function setCatFilter(filter, btn) {
  state.catFilter = filter;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  renderCatList();
}

function selectAllVisible(checked) {
  document.querySelectorAll('.cat-checkbox').forEach(cb => {
    cb.checked = checked;
    const id = parseInt(cb.id.replace('cat-', ''));
    toggleCatLocal(id, checked);
  });
}

async function saveSelectedCategories() {
  const toEnable = state.categories.filter(c => c.whitelisted).map(c => String(c.id));
  const toDisable = state.categories.filter(c => !c.whitelisted).map(c => String(c.id));

  try {
    if (toEnable.length) {
      await api(`/api/providers/${state.currentProviderId}/categories/update`, {
        method: 'POST',
        body: { category_ids: toEnable, whitelisted: true }
      });
    }
    if (toDisable.length) {
      await api(`/api/providers/${state.currentProviderId}/categories/update`, {
        method: 'POST',
        body: { category_ids: toDisable, whitelisted: false }
      });
    }
    toast(`Saved — ${toEnable.length} categories active`);
    closeModal('modal-categories');
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function previewSync(providerId) {
  toast('Fetching preview...', 'info');
  try {
    const r = await api(`/api/providers/${providerId}/preview`);
    toast(`Preview: ~${r.estimated_movies.toLocaleString()} movies from ${r.movie_categories} categories`, 'info', 6000);
  } catch (e) {
    toast(e.message, 'error');
  }
}

// ── Settings ───────────────────────────────────────────────────────────────
// Text inputs saved as typed.
const SETTINGS_TEXT_FIELDS = [
  'tmdb_bearer_token', 'mdblist_api_key', 'radarr_url', 'radarr_api_key',
  'sonarr_url', 'sonarr_api_key',
  'jellyfin_url', 'jellyfin_api_key', 'jellyfin_public_url', 'tentacle_public_url',
  'recently_added_days', 'tmdb_match_threshold',
  'trakt_client_id', 'logodev_api_key', 'opensubtitles_username', 'opensubtitles_password',
  'pushover_app_token', 'pushover_user_key',
  'hybrid_series_layout',
  // Music
  'lidarr_url', 'lidarr_api_key', 'navidrome_url', 'navidrome_public_url', 'navidrome_username', 'navidrome_password',
  'musicbrainz_contact', 'music_library_path',
  'music_preferred_countries', 'music_preferred_formats', 'music_edition_words', 'music_reconcile_time',
  'music_chart_country',
];
// Checkboxes, saved as "true" / "false".
// (Switches that are defaults now, such as Deezer pictures or the music
// re-pin automation, have no field: they keep whatever is stored.)
const SETTINGS_CHECKBOX_FIELDS = [
  'music_enabled', 'navidrome_enabled', 'jellyfin_music_enabled',
];
// Pickers filled from the service itself (see loadServicePickers).
const SERVICE_PICKERS = {
  radarr: { quality_profiles: 'radarr_quality_profile_id', root_folders: 'radarr_root_folder' },
  sonarr: { quality_profiles: 'sonarr_quality_profile_id', root_folders: 'sonarr_root_folder' },
  lidarr: { root_folders: 'lidarr_root_folder', quality_profiles: 'lidarr_quality_profile_id',
            metadata_profiles: 'lidarr_metadata_profile_id' },
};
const SETTINGS_PICKER_FIELDS = [
  ...Object.values(SERVICE_PICKERS).flatMap(p => Object.values(p)), 'jellyfin_music_library_id',
];

// Artwork language (#888): one choice for the household, saved on pick.
function _artworkLanguageShow(r) {
  const el = document.getElementById('artwork_language');
  if (!el) return;
  const jf = (r.choices.find(c => c.code === r.jellyfin_language) || {}).name || r.jellyfin_language;
  el.innerHTML = `<option value="">Same as Jellyfin (${escHtml(jf)})</option>` +
    r.choices.map(c => `<option value="${escHtml(c.code)}">${escHtml(c.name)}${c.own !== c.name ? ' · ' + escHtml(c.own) : ''}</option>`).join('');
  el.value = r.language || '';
  const p = r.progress || {};
  const prog = document.getElementById('artwork-language-progress');
  if (prog) prog.textContent = p.titles
    ? `Logos checked: ${Math.min(p.checked, p.titles).toLocaleString()} of ${p.titles.toLocaleString()} titles` +
      (p.set ? ` · ${p.set.toLocaleString()} changed to a better one` : '') +
      (p.removed ? ` · ${p.removed.toLocaleString()} in another language taken off` : '')
    : '';
}

async function loadArtworkLanguage() {
  try { _artworkLanguageShow(await api('/api/settings/artwork-language')); } catch (e) { /* the hint stays */ }
}

async function saveArtworkLanguage() {
  const el = document.getElementById('artwork_language');
  try {
    _artworkLanguageShow(await api('/api/settings/artwork-language', { method: 'POST', body: JSON.stringify({ language: el.value }) }));
    toast('Artwork language saved. Logos change over the next hours.', 'success');
  } catch (e) { toast(e.message, 'error'); loadArtworkLanguage(); }
}

async function loadSettings() {
  // What each field holds before the read answers: a field typed into (or
  // saved) while the read was on its way keeps what the admin put there.
  const before = {};
  [...SETTINGS_TEXT_FIELDS, ...SETTINGS_PICKER_FIELDS].forEach(key => {
    const el = document.getElementById(key);
    if (el) before[key] = SETTINGS_PICKER_FIELDS.includes(key) ? el.dataset.saved : el.value;
  });
  SETTINGS_CHECKBOX_FIELDS.forEach(key => {
    const el = document.getElementById(key);
    if (el) before[key] = el.checked;
  });
  let settings;
  try {
    settings = await api('/api/settings/raw');
  } catch (e) {
    // Fields the read never filled are not sent by Save (saveSettings sends
    // only what differs from what was read), so nothing gets cleared (#761).
    toast(`Couldn't load the settings: ${e.message}. Only what you type is saved.`, 'error', 8000);
    return;
  }
  try {
    // Tentacle's address shows at once; its check (loadTentacleAddress) follows
    const ta = document.getElementById('settings-tentacle-address');
    if (ta && !ta.value && settings.youtube_base_url) ta.value = settings.youtube_base_url;
    if (typeof loadTentacleAddress === 'function') loadTentacleAddress();
    // dataset.saved is what the read showed: Save sends only what differs
    // from it, so a field the read never filled is never sent as empty (#761).
    SETTINGS_TEXT_FIELDS.forEach(key => {
      const el = document.getElementById(key);
      if (!el || el.value !== before[key]) return;
      if (settings[key]) el.value = settings[key];
      el.dataset.saved = el.value.trim();
    });
    SETTINGS_CHECKBOX_FIELDS.forEach(key => {
      const el = document.getElementById(key);
      if (!el || el.checked !== before[key]) return;
      el.checked = settings[key] === 'true';
      el.dataset.saved = el.checked ? 'true' : 'false';
    });
    SETTINGS_PICKER_FIELDS.forEach(key => {
      const el = document.getElementById(key);
      if (!el || el.dataset.saved !== before[key]) return;
      el.dataset.saved = settings[key] || '';
      el.dataset.read = el.dataset.saved;
      el.dataset.loaded = '';
      // Remember a choice the moment it is made, so reloading the list (Test)
      // keeps it instead of snapping back to the saved one.
      el.onchange = () => { el.dataset.saved = el.value; };
    });
    loadServicePickers('radarr');
    loadServicePickers('sonarr');
    applyMusicVisibility();
    // Sync schedule is stored as cron but shown as a friendly daily time.
    // What was shown is remembered: Save sends a schedule only when the time
    // was changed, so it never rewrites a custom cron (#385).
    const _st = document.getElementById('sync_schedule_time');
    if (_st) { _st.value = cronToTime(settings.sync_schedule); _st.dataset.shown = _st.value; }
    loadScheduleInfo();
    // Show current auth user in Jellyfin integration section
    const jfLabel = document.getElementById('jellyfin-logged-in-label');
    if (jfLabel && state.currentUser) {
      jfLabel.textContent = `Logged in as: ${state.currentUser.display_name}`;
    }
    loadConnectionStatus();
  } catch (e) {}
}

// ── Service pickers and Test results ──────────────────────────────────────
function _fillPicker(el, options, emptyLabel) {
  // Keeps the saved choice selected; a saved value the service no longer has
  // stays visible (marked) instead of silently turning into another one.
  const saved = el.dataset.saved || '';
  let html = emptyLabel !== null ? `<option value="">${escHtml(emptyLabel)}</option>` : '';
  html += options.map(o => `<option value="${escHtml(String(o.value))}">${escHtml(o.label)}</option>`).join('');
  if (saved && !options.some(o => String(o.value) === saved)) {
    html += `<option value="${escHtml(saved)}">${escHtml(saved)} (no longer there — pick another)</option>`;
  }
  el.innerHTML = html;
  el.value = saved;
  el.dataset.loaded = '1';
}

function _pickerUnavailable(el, message) {
  const saved = el.dataset.saved || '';
  el.innerHTML = saved
    ? `<option value="${escHtml(saved)}">Saved: ${escHtml(saved)} (${escHtml(message)})</option>`
    : `<option value="">${escHtml(message)}</option>`;
  el.value = saved;
  el.dataset.loaded = '';
}

function _freeSpace(bytes) {
  if (!bytes && bytes !== 0) return '';
  const tb = bytes / 1e12;
  return tb >= 1 ? ` (${tb.toFixed(1)} TB free)` : ` (${Math.round(bytes / 1e9)} GB free)`;
}

async function loadServicePickers(svc) {
  const pickers = SERVICE_PICKERS[svc];
  const els = Object.fromEntries(Object.entries(pickers).map(([k, id]) => [k, document.getElementById(id)]));
  if (Object.values(els).some(el => !el)) return;
  const url = document.getElementById(`${svc}_url`)?.value.trim();
  const key = document.getElementById(`${svc}_api_key`)?.value.trim();
  if (!url || !key) {
    Object.values(els).forEach(el => _pickerUnavailable(el, 'Enter the URL and key, then Test'));
    return;
  }
  try {
    const opts = await api('/api/settings/service-options', { method: 'POST', body: { type: svc, url, api_key: key } });
    const profiles = (opts.quality_profiles || []).map(p => ({ value: p.id, label: p.name }));
    const roots = (opts.root_folders || []).map(f => ({ value: f.path, label: f.path + _freeSpace(f.free_space) }));
    if (svc === 'lidarr') {
      _fillPicker(els.quality_profiles, profiles, '— Pick one —');
      _fillPicker(els.root_folders, roots, '— Pick one —');
      _fillPicker(els.metadata_profiles, (opts.metadata_profiles || []).map(p => ({ value: p.id, label: p.name })), '— Pick one —');
    } else {
      _fillPicker(els.quality_profiles, profiles, '— Pick a default (requests are refused until you do) —');
      _fillPicker(els.root_folders, roots, 'Automatic (first folder that isn\'t a VOD folder)');
    }
  } catch (e) {
    Object.values(els).forEach(el => _pickerUnavailable(el, 'couldn\'t load the list'));
  }
}

function _pickerValues(svc) {
  // On-screen picks that loaded from the service, so Test checks what you see.
  const out = {};
  for (const id of Object.values(SERVICE_PICKERS[svc] || {})) {
    const el = document.getElementById(id);
    if (el && el.dataset.loaded === '1') out[id] = el.value;
  }
  return out;
}

function renderChecks(box, checks) {
  if (!box) return;
  const icon = { ok: '✓', fail: '✕', warn: '!' };
  box.innerHTML = (checks || []).map(c => `<div class="svc-check ${escHtml(c.status)}">
      <span class="svc-check-icon">${icon[c.status] || '•'}</span>
      <span class="svc-check-label">${escHtml(c.label)}</span>
      <span class="svc-check-detail">${escHtml(c.detail || '')}</span>
    </div>`).join('');
}

async function testService(svc) {
  const val = id => document.getElementById(id)?.value.trim() || '';
  const body = { type: svc };
  if (SERVICE_PICKERS[svc]) {
    body.url = val(`${svc}_url`);
    body.api_key = val(`${svc}_api_key`);
    body.picks = _pickerValues(svc);
  } else if (svc === 'navidrome') {
    body.url = val('navidrome_url');
    body.username = val('navidrome_username');
    body.password = val('navidrome_password');
  } else if (svc === 'jellyfin_music') {
    body.library_id = val('jellyfin_music_library_id');
    body.picks = _pickerValues('lidarr');
  } else if (svc === 'musicbrainz') {
    body.contact = val('musicbrainz_contact');
  }
  const box = document.getElementById(`checks-${svc}`);
  if (box) box.innerHTML = '<div class="svc-check"><span class="svc-check-icon"><span class="toast-spinner"></span></span><span class="svc-check-detail">Testing…</span></div>';
  if (SERVICE_PICKERS[svc]) loadServicePickers(svc);
  try {
    const r = await api('/api/settings/check', { method: 'POST', body });
    renderChecks(box, r.checks);
    toast(r.message, r.success ? 'success' : 'error', r.success ? 3500 : 7000);
  } catch (e) {
    if (box) box.innerHTML = '';
    toast(e.message, 'error');
  }
}

// ── Music module settings ─────────────────────────────────────────────────
function applyMusicVisibility() {
  const on = !!document.getElementById('music_enabled')?.checked;
  const conn = document.getElementById('music-connections');
  const body = document.getElementById('music-settings-body');
  if (conn) conn.style.display = on ? '' : 'none';
  if (body) body.style.display = on ? '' : 'none';
  const status = document.getElementById('music-status-line');
  if (status) {
    const lidarr = document.getElementById('lidarr_url')?.value.trim();
    status.innerHTML = !on ? ''
      : lidarr ? 'Lidarr and your player are set in <a href="#" onclick="showSettingsSection(\'connections\');return false" style="color: var(--accent-text)">Connections</a>.'
      : 'Next: connect Lidarr in <a href="#" onclick="showSettingsSection(\'connections\');return false" style="color: var(--accent-text)">Connections</a>.';
  }
  if (on) {
    loadServicePickers('lidarr');
    loadJellyfinMusicLibraries();
    loadMusicWebhookInfo();
  }
}

function onMusicEnabledChange() {
  applyMusicVisibility();
}

async function loadJellyfinMusicLibraries() {
  const el = document.getElementById('jellyfin_music_library_id');
  if (!el) return;
  try {
    const libs = (await api('/api/settings/jellyfin-music/libraries'))
      .filter(l => (l.collection_type || '').toLowerCase() === 'music');
    _fillPicker(el, libs.map(l => ({ value: l.id, label: `${l.name} — ${(l.locations || []).join(', ') || 'no folder'}` })),
      libs.length ? '— Pick the library that holds your music —' : 'No music library in Jellyfin yet — create one');
  } catch (e) {
    _pickerUnavailable(el, 'Jellyfin unreachable');
  }
}

function toggleCreateMusicLibrary() {
  const box = document.getElementById('jf-music-create');
  if (!box) return;
  const show = box.style.display === 'none';
  box.style.display = show ? '' : 'none';
  const path = document.getElementById('jf-music-create-path');
  const root = document.getElementById('lidarr_root_folder')?.value;
  if (show && path && !path.value && root) path.value = root;
}

async function createMusicLibrary() {
  const name = document.getElementById('jf-music-create-name')?.value.trim() || 'Music';
  const path = document.getElementById('jf-music-create-path')?.value.trim() || '';
  if (!path) { toast('Enter the folder as Jellyfin sees it', 'error'); return; }
  try {
    const lib = await api('/api/settings/jellyfin-music/create-library', { method: 'POST', body: { name, path } });
    const el = document.getElementById('jellyfin_music_library_id');
    if (el) el.dataset.saved = lib.id || '';
    await loadJellyfinMusicLibraries();
    document.getElementById('jf-music-create').style.display = 'none';
    toast(`Created the Jellyfin library "${lib.name}"`);
  } catch (e) {
    toast(e.message, 'error', 8000);
  }
}

let _musicWebhookUrl = '';

async function loadMusicWebhookInfo() {
  const input = document.getElementById('music-webhook-url');
  if (!input) return;
  try {
    const info = await api('/api/music/webhook-info');
    const base = info.base_url || window.location.origin;
    _musicWebhookUrl = `${base}${info.path}?secret=${info.secret}`;
    input.value = _musicWebhookUrl;
    const hint = document.getElementById('music-webhook-hint');
    if (hint) hint.textContent = info.base_url
      ? 'The part after ?secret= proves the call comes from your Lidarr.'
      : 'Built from this page\'s address. If Lidarr can\'t reach that, set Tentacle\'s own address in Connections. The part after ?secret= proves the call comes from your Lidarr.';
    const trig = document.getElementById('music-webhook-triggers');
    if (trig && info.triggers) trig.textContent = info.triggers.join(', ');
    const statusUrl = document.getElementById('music-status-url');
    if (statusUrl) statusUrl.value = `${base}/api/music/status?secret=${info.secret}`;
    const last = document.getElementById('music-webhook-last');
    if (last) last.textContent = info.last_test_at ? `Last test received ${new Date(info.last_test_at).toLocaleString()}` : '';
  } catch (e) {
    input.value = '';
  }
}

async function copyMusicWebhookUrl() {
  if (!_musicWebhookUrl) return;
  try {
    await navigator.clipboard.writeText(_musicWebhookUrl);
    toast('Copied!');
  } catch (_) {
    toast('Copy failed — select the address and copy it by hand', 'error');
  }
}

async function regenerateMusicWebhookSecret() {
  if (!confirm('Make a new secret? Lidarr\'s webhook stops working until you paste the new URL into it.')) return;
  try {
    await api('/api/music/webhook/regenerate', { method: 'POST' });
    await loadMusicWebhookInfo();
    toast('New secret made — paste the new URL into Lidarr', 'info', 6000);
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function testMusicWebhook() {
  const box = document.getElementById('checks-music-webhook');
  if (box) box.innerHTML = '<div class="svc-check"><span class="svc-check-icon"><span class="toast-spinner"></span></span><span class="svc-check-detail">Asking Lidarr to send its test…</span></div>';
  try {
    const r = await api('/api/music/webhook/test', { method: 'POST' });
    renderChecks(box, r.checks);
    toast(r.message, r.success ? 'success' : 'error', r.success ? 3500 : 7000);
    loadMusicWebhookInfo();
  } catch (e) {
    if (box) box.innerHTML = '';
    toast(e.message, 'error');
  }
}

async function loadConnectionStatus() {
  try {
    const status = await api('/api/settings/connection-status');
    for (const [service, info] of Object.entries(status)) {
      const badge = document.getElementById(`conn-status-${service}`);
      if (!badge) continue;
      if (!info.configured) { badge.style.display = 'none'; continue; }
      badge.style.display = 'inline';
      if (info.ok) {
        if (info.vod_root_missing) {
          // Connected, but hybrid series would duplicate — surface the fix
          badge.textContent = 'Connected — no VOD root folder (needed for hybrid series)';
          badge.title = 'Add your VOD shows folder as a Root Folder in Sonarr → Settings → Media Management. Without it, "Download More Episodes" on a VOD series would create a duplicate series in Jellyfin.';
          badge.style.background = 'rgba(245,158,11,0.15)';
          badge.style.color = 'var(--amber)';
          continue;
        }
        badge.textContent = 'Connected';
        badge.style.background = 'rgba(34,197,94,0.15)';
        badge.style.color = 'var(--green)';
      } else {
        badge.textContent = info.error || 'Failed';
        badge.style.background = 'rgba(239,68,68,0.15)';
        badge.style.color = 'var(--red)';
      }
    }
  } catch (e) { /* don't block settings page */ }
}

async function loadPathStatus() {
  const container = document.getElementById('paths-status');
  if (!container) return;
  try {
    const paths = await api('/api/settings/paths');
    let html = '';
    let missingRequired = 0;
    for (const [key, info] of Object.entries(paths)) {
      const ok = info.mounted && info.writable;
      const icon = ok
        ? '<span style="color:var(--green);font-size:16px">&#10003;</span>'
        : '<span style="color:var(--red);font-size:16px">&#10007;</span>';
      let status;
      if (ok) {
        status = '<span style="color:var(--green);font-size:12px">Mounted</span>';
      } else if (info.required) {
        status = '<span style="color:var(--red);font-size:12px">Not mounted — this is required</span>';
      } else {
        status = '<span style="color:var(--text3);font-size:12px">Not mounted — add a volume mount to your docker-compose.yml and restart</span>';
      }
      if (!ok && info.required) missingRequired++;
      html += `<div style="display:flex;align-items:center;gap:10px;padding:8px 0;${key !== 'tv' ? 'border-bottom:1px solid var(--border);' : ''}">
        <span style="width:20px;text-align:center">${icon}</span>
        <div style="flex:1">
          <div style="font-size:13px;font-weight:500;color:var(--text1)">${escHtml(info.label)}</div>
          <code style="font-size:11px;color:var(--text3)">${escHtml(info.path)}</code>
        </div>
        <div>${status}</div>
      </div>`;
    }
    container.innerHTML = html;
    // A required folder that isn't mounted is a real problem (Health count)
    if (typeof setHealthAlert === 'function') setHealthAlert('paths', missingRequired, true);
  } catch (e) {
    container.innerHTML = '<div style="color:var(--red);font-size:12px">Failed to check paths</div>';
  }
}

async function saveSettings() {
  const settings = {};
  // Only what differs from what the read showed (#761): when the read failed
  // or hasn't answered yet, the empty fields are not sent as empty, so one
  // Save can't wipe Jellyfin's address and every key. A field cleared on
  // purpose still differs, and is cleared.
  SETTINGS_TEXT_FIELDS.forEach(key => {
    const el = document.getElementById(key);
    if (el && el.value.trim() !== (el.dataset.saved ?? '')) settings[key] = el.value.trim();
  });
  SETTINGS_CHECKBOX_FIELDS.forEach(key => {
    const el = document.getElementById(key);
    // A switch the read never set isn't known: not sent.
    if (el && el.dataset.saved !== undefined && (el.checked ? 'true' : 'false') !== el.dataset.saved) {
      settings[key] = el.checked ? 'true' : 'false';
    }
  });
  SETTINGS_PICKER_FIELDS.forEach(key => {
    const el = document.getElementById(key);
    // A picker whose list didn't load still holds the saved value; never let
    // an unreachable service clear a choice. One the read never set: not sent.
    if (!el || el.dataset.read === undefined) return;
    const v = el.dataset.loaded === '1' ? el.value : (el.dataset.saved || '');
    if (v !== el.dataset.read) settings[key] = v;
  });
  // Sync schedule: a changed time is stored as a daily cron. An unchanged one
  // is not sent, so the stored schedule stays exactly as it is (#385: a
  // "0 */6 * * *" or weekdays-only cron became "daily at H:M" on any Save).
  const _st = document.getElementById('sync_schedule_time');
  if (_st && _st.value !== (_st.dataset.shown ?? _st.defaultValue)) settings.sync_schedule = timeToCron(_st.value);
  // Tentacle's address (Services) is saved with the rest, through its own
  // check (it must answer as Tentacle; the files that carry it follow)
  const addr = document.getElementById('settings-tentacle-address');
  if (addr && state.currentSettingsSection === 'services' && addr.value.trim()
      && addr.value.trim().replace(/\/+$/, '') !== (addr.dataset.saved || '').replace(/\/+$/, '')) {
    if (!(await saveTentacleAddress('settings-tentacle-address'))) return;
  }
  try {
    await api('/api/settings', { method: 'POST', body: { settings } });
    if (_st) _st.dataset.shown = _st.value;
    [...SETTINGS_TEXT_FIELDS, ...SETTINGS_CHECKBOX_FIELDS].forEach(key => {
      const el = document.getElementById(key);
      if (el && key in settings) el.dataset.saved = settings[key];
    });
    SETTINGS_PICKER_FIELDS.forEach(key => {
      const el = document.getElementById(key);
      if (el && key in settings) { el.dataset.saved = settings[key]; el.dataset.read = settings[key]; }
    });
    toast('Settings saved');
    loadScheduleInfo();
    if (typeof loadMusicConfig === 'function') loadMusicConfig();
  } catch (e) {
    toast(e.message, 'error');
  }
}

// jellyfinLogin removed — auth handled by login page

async function testConnection(type) {
  const configs = {
    tmdb: { bearer_token: document.getElementById('tmdb_bearer_token')?.value.trim() },
    mdblist: { api_key: document.getElementById('mdblist_api_key')?.value.trim() },
    opensubtitles: {
      username: document.getElementById('opensubtitles_username')?.value.trim(),
      password: document.getElementById('opensubtitles_password')?.value
    },
    radarr: {
      url: document.getElementById('radarr_url')?.value.trim(),
      api_key: document.getElementById('radarr_api_key')?.value.trim()
    },
    sonarr: {
      url: document.getElementById('sonarr_url')?.value.trim(),
      api_key: document.getElementById('sonarr_api_key')?.value.trim()
    },
    jellyfin: {
      url: document.getElementById('jellyfin_url')?.value.trim(),
      api_key: document.getElementById('jellyfin_api_key')?.value.trim()
    }
  };

  toast(`Testing ${type}...`, 'info');
  try {
    const r = await api('/api/settings/test', {
      method: 'POST',
      body: { type, ...configs[type] }
    });
    toast(r.message);
  } catch (e) {
    toast(e.message, 'error');
  }
}

function getWebhookUrl() {
  return (document.getElementById('radarr-webhook-url')?.value || '').trim() || null;
}

async function _copyText(url) {
  try {
    await navigator.clipboard.writeText(url);
    toast('Copied!');
  } catch (_) {
    toast('Copy failed — use HTTPS or copy manually', 'error');
  }
}

async function copyWebhookUrl() {
  const url = getWebhookUrl();
  if (!url) { toast('Set Tentacle\'s address in Settings → Services first', 'error'); return; }
  await _copyText(url);
}

async function _testWebhook(url) {
  if (!url) { toast('Set Tentacle\'s address in Settings → Services first', 'error'); return; }
  try {
    const r = await api('/api/settings/test-webhook', { method: 'POST', body: JSON.stringify({ url }) });
    toast(r.message);
  } catch (e) {
    toast('Webhook test failed: ' + e.message, 'error');
  }
}

async function testWebhookUrl() { await _testWebhook(getWebhookUrl()); }

async function testPushover() {
  const body = {
    app_token: document.getElementById('pushover_app_token')?.value.trim(),
    user_key: document.getElementById('pushover_user_key')?.value.trim(),
  };
  try {
    const r = await api('/api/settings/test-pushover', { method: 'POST', body });
    toast(r.message);
  } catch (e) {
    toast(e.message, 'error', 8000);
  }
}

// ── Sonarr Webhook ────────────────────────────────────────────────────────
function getSonarrWebhookUrl() {
  return (document.getElementById('sonarr-webhook-url')?.value || '').trim() || null;
}

async function copySonarrWebhookUrl() {
  const url = getSonarrWebhookUrl();
  if (!url) { toast('Set Tentacle\'s address in Settings → Services first', 'error'); return; }
  await _copyText(url);
}

async function testSonarrWebhookUrl() { await _testWebhook(getSonarrWebhookUrl()); }

// ── Radarr Root Folders ───────────────────────────────────────────────────
// ── Modals ─────────────────────────────────────────────────────────────────
// Dialogs open and close only through showModal()/closeModal(): they take the
// keyboard focus, keep Tab inside and give the focus back to the opener (#552)
let _modalTitleSeq = 0;

// Dialogs filled in and then saved with a button: closing one by accident would
// lose what was typed, so Escape, Back and a click beside it ask first.
const MODAL_FORMS = new Set(['modal-add-provider', 'modal-add-list', 'modal-tag-rule', 'modal-rec-rule',
  'modal-rec-space', 'modal-invite', 'modal-kidschannels', 'modal-categories', 'modal-add-to-radarr']);

function _modalShown(o) {
  return getComputedStyle(o).display !== 'none';
}

function _openModals() {
  return [...document.querySelectorAll('.modal-overlay')].filter(m => m.id !== 'setup-overlay' && _modalShown(m));
}

function _modalTabbables(root) {
  return [...root.querySelectorAll('button, [href], input, select, textarea, [tabindex]')]
    .filter(el => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length);
}

function showModal(id) {
  const m = document.getElementById(id);
  const wasOpen = _modalShown(m);
  m.style.display = 'flex';
  // Lock the page behind the sheet on phones (the modal scrolls on its own)
  document.body.classList.add('modal-open');
  const box = m.querySelector('.modal');
  if (box) {
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    const title = box.querySelector('.modal-title');
    if (title) {
      if (!title.id) title.id = 'modal-title-' + (++_modalTitleSeq);
      box.setAttribute('aria-labelledby', title.id);
    }
  }
  watchForBack();
  if (wasOpen) return;
  m._opener = document.activeElement;
  // First control, not ✕ (in a confirmation that is Cancel); ✕ only when there's nothing else yet
  const tabbables = _modalTabbables(m);
  const first = tabbables.find(el => !el.classList.contains('modal-close')) || tabbables[0];
  if (first) first.focus();
}

function closeModal(id) {
  _hideModal(document.getElementById(id));
  _syncModalLock();
}

function _hideModal(m) {
  const active = document.activeElement;
  const hadFocus = !active || active === document.body || m.contains(active);
  m.style.display = 'none';
  const opener = m._opener;
  m._opener = null;
  m._leaveAsk = null;
  if (hadFocus && opener && opener !== document.body && opener.isConnected) opener.focus();
}

// Release the page scroll lock once no modal is showing (whatever closed it)
function _syncModalLock() {
  const anyOpen = [...document.querySelectorAll('.modal-overlay')].some(_modalShown);
  document.body.classList.toggle('modal-open', anyOpen);
  watchForBack();
}

// Closed by the person, not by its own buttons: ask when that would lose something
function _dismissModal(m) {
  if (m._leaveAsk && !confirm(m._leaveAsk)) return;
  _hideModal(m);
  _syncModalLock();
}

// Escape and Back close one thing: the trailer, else the dialog on top. False when nothing was open.
function _dismissTop() {
  const trailer = document.getElementById('trailer-overlay');
  const top = _openModals().pop();
  if (trailer) trailer.remove();
  else if (top) _dismissModal(top);
  return !!(trailer || top);
}

// Android's Back (button or swipe) closes what is open instead of leaving the
// page, in browsers that hand it over (CloseWatcher).
let _backWatcher = null;
function watchForBack() {
  if (typeof CloseWatcher === 'undefined') return;
  const open = !!document.getElementById('trailer-overlay') || _openModals().length > 0;
  if (open && !_backWatcher) {
    _backWatcher = new CloseWatcher();
    _backWatcher.onclose = () => { _backWatcher = null; _dismissTop(); watchForBack(); };
  } else if (!open && _backWatcher) {
    _backWatcher.destroy();
    _backWatcher = null;
  }
}

// Back went to another page all the same: a dialog about the old one goes with
// it. One with something filled in stays, so it can still be saved.
function closeModalsLeftBehind() {
  document.getElementById('trailer-overlay')?.remove();
  _openModals().reverse().forEach(m => { if (!m._leaveAsk) _hideModal(m); });
  _syncModalLock();
}

// While capturing: a form that redraws itself on a change drops the control it came from
function _markModalChanged(e) {
  if (e.type === 'click' && !e.target.matches?.('.genre-chip, .rec-ha')) return;
  const m = e.target.closest?.('.modal-overlay');
  if (m && MODAL_FORMS.has(m.id) && !/search/.test(e.target.id || '')) m._leaveAsk = 'Close this without saving? What you filled in is lost.';
}
for (const type of ['input', 'change', 'click']) document.addEventListener(type, _markModalChanged, true);

// Close modal on overlay click. Selecting text and letting go beside the box is
// a click on the overlay too, so the press has to have started there.
let _pressedOn = null;
document.addEventListener('mousedown', e => { _pressedOn = e.target; });
document.addEventListener('click', e => {
  const pressed = _pressedOn;
  _pressedOn = null;
  if (e.target.classList.contains('modal-overlay') && (!pressed || pressed === e.target)) _dismissModal(e.target);
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    // Handled here: the browser would hand the same Escape to the CloseWatcher as well
    if (_dismissTop()) { e.preventDefault(); watchForBack(); }
    return;
  }
  if (e.key !== 'Tab') return;
  // The sign-in and setup screens cover everything and keep their own Tab order
  for (const id of ['login-overlay', 'setup-overlay']) {
    const o = document.getElementById(id);
    if (o && _modalShown(o)) return;
  }
  const open = [...document.querySelectorAll('.modal-overlay')].filter(_modalShown);
  const m = open[open.length - 1];
  if (!m) return;
  const tabbables = _modalTabbables(m);
  if (!tabbables.length) { e.preventDefault(); return; }
  const first = tabbables[0], last = tabbables[tabbables.length - 1];
  const active = document.activeElement;
  if (!m.contains(active)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  } else if (!e.shiftKey && active === last) {
    e.preventDefault();
    first.focus();
  } else if (e.shiftKey && active === first) {
    e.preventDefault();
    last.focus();
  }
});

// ── Sync ──────────────────────────────────────────────────────────────────
async function checkRunningSyncs() {
  try {
    const dash = await api('/api/sync/dashboard');
    try { const r = await api('/api/sync/run-now'); if (r.running) pollRunNow(); } catch (e) { /* older server */ }
    if (dash.running.vod_sync && !state._syncProviderId) {
      const providers = await api('/api/providers');
      const active = providers.filter(p => p.active);
      if (active.length) {
        state._syncProviderId = active[0].id;
        setSyncRunning(true);
        pollSyncProgress();
      }
    }
  } catch (e) { /* ignore */ }
}

// Settings → Schedule: "Sync now" runs the nightly sync now, for every
// provider used for Movies & Series, then Radarr, Sonarr, lists, the TV guide
// and Jellyfin (POST /api/sync/run-now).
async function syncEverythingNow() {
  const status = document.getElementById('sync-now-status');
  try {
    const r = await api('/api/sync/run-now', { method: 'POST' });
    toast(r.started ? 'Sync started: providers, Radarr, Sonarr, lists, TV guide, then Jellyfin' : (r.message || 'A sync is already running'), r.started ? 'info' : 'warning', 6000);
    if (status) status.textContent = '';
    pollRunNow();
  } catch (e) {
    toast(e.message, 'error', 8000);
  }
}

// While the whole sync runs: which provider is syncing (its own progress),
// then "updating Jellyfin" until the run is over.
function pollRunNow() {
  if (state._runNowTimer) clearInterval(state._runNowTimer);
  const tick = async () => {
    let r;
    try { r = await api('/api/sync/run-now'); } catch (e) { return; }
    const btn = document.getElementById('sync-now-btn');
    const status = document.getElementById('sync-now-status');
    if (!r.running) {
      clearInterval(state._runNowTimer); state._runNowTimer = null;
      if (btn) { btn.disabled = false; btn.textContent = 'Sync now'; }
      if (status) status.textContent = r.finished_at ? `Last run finished ${dashTimeAgo(r.finished_at)}` : '';
      if (!state._syncProviderId) setSyncRunning(false);
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = 'Syncing…'; }
    if (r.provider_id && r.provider_id !== state._syncProviderId) {
      state._syncProviderId = r.provider_id;
      setSyncRunning(true);
      pollSyncProgress();
    }
    if (status) status.textContent = r.step || 'Syncing…';
  };
  tick();
  state._runNowTimer = setInterval(tick, 3000);
}

async function cancelSync() {
  const pid = state._syncProviderId;
  if (!pid) { toast('No sync running', 'error'); return; }
  const cancelBtn = document.getElementById('sync-cancel-btn');
  if (cancelBtn) { cancelBtn.disabled = true; cancelBtn.textContent = 'Cancelling...'; }
  try {
    await api('/api/sync/cancel', {
      method: 'POST',
      body: { provider_id: pid }
    });
    toast('Cancel signal sent — finishing current item...', 'info');
  } catch (e) {
    toast(e.message, 'error');
    if (cancelBtn) { cancelBtn.disabled = false; cancelBtn.textContent = 'Cancel'; }
  }
}

function setSyncRunning(running) {
  const syncBtn = document.getElementById('sync-now-btn');
  const cancelBtn = document.getElementById('sync-cancel-btn');
  const progressEl = document.getElementById('vod-sync-progress');
  if (running) {
    if (syncBtn) { syncBtn.disabled = true; syncBtn.textContent = 'Syncing…'; }
    if (cancelBtn) { cancelBtn.style.display = ''; cancelBtn.disabled = false; cancelBtn.textContent = 'Cancel'; }
    if (progressEl) progressEl.style.display = '';
  } else {
    if (syncBtn && !state._runNowTimer) { syncBtn.disabled = false; syncBtn.textContent = 'Sync now'; }
    if (cancelBtn) { cancelBtn.style.display = 'none'; }
    if (progressEl) progressEl.style.display = 'none';
    state._syncProviderId = null;
    if (state._syncPollInterval) { clearInterval(state._syncPollInterval); state._syncPollInterval = null; }
  }
}

function pollSyncProgress() {
  if (state._syncPollInterval) clearInterval(state._syncPollInterval);
  state._syncPollInterval = setInterval(async () => {
    const pid = state._syncProviderId;
    if (!pid) { clearInterval(state._syncPollInterval); return; }
    try {
      const p = await api(`/api/sync/progress/${pid}/poll`);
      const label = document.getElementById('vod-progress-label');
      const detail = document.getElementById('vod-progress-detail');

      if (p.phase === 'movies' || p.phase === 'series') {
        if (label) label.textContent = `Syncing VOD ${p.phase}...`;
        if (detail) {
          const s = p.stats || {};
          let line = p.category || '';
          if (s.item_pos > 0 && s.item_total > 0) {
            line += ` — ${s.item_pos}/${s.item_total}`;
            if (s.item_title) line += `: ${s.item_title}`;
            line += ` (${(s.movies_new||0)+(s.series_new||0)} new)`;
          } else if (s.item_title) {
            line += line ? ` — ${s.item_title}` : s.item_title;
          }
          detail.textContent = line;
        }
      } else if (p.phase === 'jellyfin_scan') {
        if (label) label.textContent = 'Syncing to Jellyfin...';
        if (detail) detail.textContent = 'Scanning library, pushing tags, updating playlists';
      } else if (p.phase === 'complete') {
        const n = ((p.stats||{}).movies_new||0) + ((p.stats||{}).series_new||0);
        toast(n > 0 ? `Sync complete — ${n} new items` : 'Sync complete', 'success');
        setSyncRunning(false);
      } else if (p.phase === 'cancelled') {
        toast('Sync was cancelled', 'info');
        setSyncRunning(false);
      } else if (p.phase === 'error') {
        toast('Sync failed', 'error');
        setSyncRunning(false);
      } else if (!p.running) {
        setSyncRunning(false);
      }
    } catch (e) {
      // Don't kill polling on transient errors
    }
  }, 500);
}

async function refreshLists(btn) {
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Refreshing...';
  try {
    const r = await api('/api/lists/refresh-all', { method: 'POST' });
    const warned = (r.warnings || []).length;
    toast(`Refreshed ${r.refreshed} lists${r.errors.length ? ` (${r.errors.length} errors)` : ''}${warned ? ` — ${warned} only partly read, see the Lists page` : ''}`, r.errors.length ? 'error' : warned ? 'info' : 'success');
    if (typeof loadListCards === 'function') loadListCards();
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

async function dashRefreshTags(btn) {
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Pushing...';
  try {
    const r = await api('/api/sync/refresh-tags', { method: 'POST' });
    toast(`Jellyfin updated: ${r.jellyfin_tagged || 0} items`, 'success');
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}