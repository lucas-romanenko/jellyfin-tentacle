// Tentacle Recordings — Jellyfin Web's Live TV Recordings page: Recorded | Scheduled
//
// The Tentacle guide's Recordings (#/livetv?tab=3) and Schedule (#/livetv?tab=4)
// buttons open it instead of Jellyfin's own tabs, styled like the guide, with
// the TV app's names and order (#1149):
//   - Scheduled: what will record, soonest first, by day: Tentacle's teams and
//     rules (why, which channel, what waits and why) and what people set with
//     Record in Jellyfin; what teams and rules in preview would record, folded.
//   - Recorded: the TV app's rows (#203): Recording now, Recently recorded,
//     Shows (one card per show, opening its recordings), Movies, Sports, Other,
//     Needs attention; a card shows a tick when watched, a bar when started.
//   - A click plays (Resume where it was left). A recording still recording
//     asks first (as the TV, #239): Watch live, Resume from … (when a
//     position is saved), Play from start. Right-click / a long press (as the
//     TV's long press): Resume, Play from start, Mark watched / unwatched,
//     Delete recording… (when Jellyfin allows it, confirmed), Details;
//     recording now: the same three, Mark watched / unwatched, Details.
//   - All three play the recording itself in Jellyfin's player, only the start
//     differs (cable-box style, Lucas 30 Oct): Watch live at its live end, from
//     where ⏪ / the bar go back to 0:00; Play from start at 0:00. Seeking stays
//     inside what's written, the bar grows, the end lands just behind it and
//     keeps playing, and Jump to live in the player bar goes back to the end.
//     Leaving saves the position and doesn't mark it watched (see "A recording
//     still recording" below).
//   - Jellyfin's "Recordings" library (its drawer, home tile, Tentacle's bar)
//     opens this page too, as in the TV app; "Folders" at the top opens the
//     library's folders (see "The Recordings library" below).
// Read-only: teams and rules are picked in Tentacle (Recordings page). Data:
// TentacleDiscover/Recordings/* (the plugin passes the caller's own token on to
// Tentacle) and Jellyfin's LiveTv/Recordings and LiveTv/Timers.
// Live: Jellyfin's TimerCreated/TimerCancelled/SeriesTimer* messages and
// Tentacle's "recordings" push re-read the page; else every 30 s while open.
(function () {
  'use strict';

  var POLL_MS = 30000;
  var PAGE = 300;                 // recordings per request (read to the end)
  var R = { active: false, tab: 0, container: null, poll: null, socket: null, seq: 0, items: {}, show: null, last: null,
    key: '', y: {}, fromRows: false };

  function esc(str) {
    if (str === null || str === undefined) return '';
    var d = document.createElement('div');
    d.textContent = String(str);
    return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function api() { return window.ApiClient; }
  function apiGet(path, params) { return api().getJSON(api().getUrl(path, params)); }

  function routeTab() {
    var h = (location.hash || '').replace('#', '').replace(/^\//, '');
    var path = h.split('?')[0];
    if (path !== 'livetv' && path !== 'livetv.html') return 0;
    var m = h.match(/[?&]tab=(\d+)/);
    var t = m ? parseInt(m[1], 10) : 0;
    return t === 3 || t === 4 ? t : 0;
  }

  // The show whose recordings are open is in the address (…?tab=3&show=Evening%20Show), so Back
  // closes it, and a reload or the way back from the player finds it again.
  function routeShow() {
    var m = (location.hash || '').match(/[?&]show=([^&]+)/);
    if (!m) return null;
    try { return decodeURIComponent(m[1]) || null; } catch (e) { return null; }
  }

  function fmtTime(t) { return new Date(t).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }); }
  function dayOf(t) {
    var today = new Date(); today.setHours(0, 0, 0, 0);
    var d = new Date(t); d.setHours(0, 0, 0, 0);
    var n = Math.round((d - today) / 86400000);
    if (n === 0) return 'Today';
    if (n === 1) return 'Tomorrow';
    if (n === -1) return 'Yesterday';
    return new Date(t).toLocaleDateString([], { weekday: 'long', month: 'short', day: 'numeric' });
  }

  // ── Activate ─────────────────────────────────────────────────────────

  function onRoute() {
    readLibraries();
    var t = routeTab();
    if (!t) { deactivate(); return; }
    activate(t, t === 3 ? routeShow() : null);
  }

  // Where each view was scrolled to, kept while people go to a show, the player or a details page and back.
  function keepScroll() {
    var body = R.container && R.container.querySelector('.tr-body');
    if (body) R.y[R.key] = body.scrollTop;
  }

  function activate(tab, show) {
    if (window.TentacleStandAside && window.TentacleStandAside()) return; // TV layout: Jellyfin's pages
    ensureContainer();
    var first = !R.active, key = tab + '|' + (show || ''), changed = first || key !== R.key;
    if (changed && !first) keepScroll();
    var y = R.y[key];
    R.active = true;
    R.tab = tab;
    R.show = show;
    R.key = key;
    if (!show) R.fromRows = false;
    document.body.classList.add('tentacle-recordings-active');
    R.container.style.display = 'flex';
    if (first || !R.container.firstChild) renderShell();
    else markTab();
    if (changed) {
      var body = R.container.querySelector('.tr-body');
      // the list is here already (a show and back, the player and back): shown at once, then read again
      if (tab === 3 && R.last && (!first || y !== undefined)) body.innerHTML = renderRecordings(R.last);
      else if (!first) body.innerHTML = LOADING;
      body.scrollTop = y || 0;
    }
    load();
    if (!R.poll) R.poll = setInterval(function () { watchSocket(); if (!document.hidden) load(); }, POLL_MS);
    watchSocket();
  }

  function deactivate() {
    if (!/^#\/?(video|details)\b/.test(location.hash)) { R.y = {}; R.fromRows = false; }
    else if (R.active) keepScroll(); // they come back from there
    if (!R.active) return;
    R.active = false;
    document.body.classList.remove('tentacle-recordings-active');
    if (R.container) R.container.style.display = 'none';
    R.show = null;
    if (R.poll) { clearInterval(R.poll); R.poll = null; }
  }

  function ensureContainer() {
    if (R.container) return;
    var el = document.createElement('div');
    el.id = 'tentacleRecordingsContainer';
    document.body.appendChild(el);
    el.addEventListener('click', function (e) {
      var sh = e.target.closest('[data-show],[data-shows-back]');
      if (sh && R.tab === 3) {
        e.preventDefault();
        if (!sh.hasAttribute('data-shows-back')) {
          R.fromRows = true;
          location.hash = '#/livetv?tab=3&show=' + encodeURIComponent(sh.getAttribute('data-show'));
        } else if (R.fromRows) history.back();
        else location.hash = '#/livetv?tab=3';
        return;
      }
      var a = e.target.closest('[data-item]');
      if (!a) return;
      var item = R.items[a.getAttribute('data-item')];
      if (item && R.tab === 3) {
        e.preventDefault();
        if (recording(item)) recordingMenu(item, { el: a, short: true });
        else play(item, false);
        return;
      }
      location.hash = '#/details?id=' + encodeURIComponent(a.getAttribute('data-item'));
    });
    if (window.TentacleMenu) {
      window.TentacleMenu.onGesture(el, '.tr-card[data-item]', function (card, x, y) {
        var item = R.items[card.getAttribute('data-item')];
        if (item) canDelete(item).then(function () { recordingMenu(item, { x: x, y: y, el: card }); });
      });
    }
    R.container = el;
  }

  var ICON_BACK = '<svg viewBox="0 0 24 24"><path d="M15.4 7.4L14 6l-6 6 6 6 1.4-1.4L10.8 12z"/></svg>';
  var ICON_TICK = '<svg viewBox="0 0 24 24"><path d="M9 16.2L4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/></svg>';

  var LOADING = '<div class="tr-none">Loading…</div>';

  function renderShell() {
    R.container.innerHTML =
      '<div class="tr-top">' +
        '<a class="tr-back" href="#/livetv" title="Guide">' + ICON_BACK + '<span>Guide</span></a>' +
        '<div class="tr-title"></div>' +
        '<span class="tr-libs"></span>' +
        '<div class="tr-toggle">' +
          '<a class="tr-seg" data-tab="3" href="#/livetv?tab=3">Recorded</a>' +
          '<a class="tr-seg" data-tab="4" href="#/livetv?tab=4">Scheduled</a>' +
        '</div>' +
      '</div>' +
      '<div class="tr-body">' + LOADING + '</div>';
    markTab();
  }

  function markTab() {
    R.container.querySelector('.tr-title').textContent = 'Recordings';
    Array.prototype.forEach.call(R.container.querySelectorAll('.tr-seg'), function (s) {
      s.classList.toggle('active', s.getAttribute('data-tab') === String(R.tab));
    });
    R.container.querySelector('.tr-libs').innerHTML = R.tab === 3 ? folderLinks() : '';
  }

  // ── The Recordings library ───────────────────────────────────────────
  // Jellyfin makes a library for its recordings, a plain folder list to it. Its
  // links open this page instead (as the TV app does). Only a library without a
  // type: a Movies library Jellyfin also records films into keeps its own page.

  var LIB_MS = 300000;
  var LIB = { user: null, at: 0, list: [] };

  function readLibraries() {
    var uid = api() && api().getCurrentUserId && api().getCurrentUserId();
    if (!uid || (LIB.user === uid && Date.now() - LIB.at < LIB_MS)) return;
    if (LIB.user !== uid) LIB.list = [];
    LIB.user = uid;
    LIB.at = Date.now();
    // no Live TV, or not for this user: every library opens as before
    apiGet('LiveTv/Recordings/Folders', { userId: uid }).then(function (r) {
      if (LIB.user !== uid) return;
      LIB.list = ((r && r.Items) || []).filter(function (i) { return !i.CollectionType; });
      if (R.active) markTab();
    }, function () { });
  }

  function plainId(id) { return String(id || '').replace(/-/g, '').toLowerCase(); }

  function isLibrary(id) {
    return !!id && LIB.user === (api() && api().getCurrentUserId()) && !(window.TentacleStandAside && window.TentacleStandAside()) &&
      LIB.list.some(function (l) { return plainId(l.Id) === plainId(id); });
  }

  function folderLinks() {
    return LIB.list.map(function (l) {
      return '<a class="tr-folders" href="#/list?parentId=' + encodeURIComponent(l.Id) + '&amp;serverId=' + encodeURIComponent(l.ServerId || '') + '">' +
        esc(LIB.list.length > 1 ? 'Folders: ' + l.Name : 'Folders') + '</a>';
    }).join('');
  }

  // The library a click opens, or '': a link to its list, or a card's own "open".
  function clickedLibrary(target) {
    var el = target && target.closest && target.closest('[data-action], a[href]');
    if (!el || el.classList.contains('tr-folders')) return '';
    var action = el.getAttribute('data-action');
    if (action && action !== 'link') return '';     // play, menu, Tentacle's bar
    var m = (el.getAttribute('href') || '').match(/#\/list(?:\.html)?\?(.*)$/);
    if (m) {
      var q = new URLSearchParams(m[1]), only = true;
      q.forEach(function (v, k) { if (k !== 'parentId' && k !== 'serverId') only = false; });
      return only ? q.get('parentId') : '';
    }
    if (action !== 'link' || el.getAttribute('href')) return '';
    var card = el.closest('[data-id]');
    return card ? card.getAttribute('data-id') : '';
  }

  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    if (!isLibrary(clickedLibrary(e.target))) return;
    e.preventDefault();
    e.stopPropagation();
    // the drawer closes on its own link's click, which this one no longer is
    var drawer = e.target.closest('.mainDrawer');
    location.hash = '#/livetv?tab=3';
    if (drawer) { var back = document.querySelector('.tmla-mask'); if (back) back.click(); }
  }, true);

  // ── Data ─────────────────────────────────────────────────────────────

  function load() {
    var seq = ++R.seq, tab = R.tab;
    var uid = api() && api().getCurrentUserId();
    if (!uid) return;
    var p = tab === 4
      ? Promise.all([
        apiGet('TentacleDiscover/Recordings/upcoming', { userId: uid }).catch(function () { return null; }),
        apiGet('TentacleDiscover/Recordings/rules', { userId: uid }).catch(function () { return null; }),
        apiGet('LiveTv/Timers', { IsActive: false }).catch(function () { return null; }),
      ]).then(function (r) {
        // neither list came back: that is not "Nothing set to record"
        if (!r[0] && !r[2]) return '<div class="tr-none">The schedule couldn’t be read from Jellyfin.</div>';
        return renderSchedule(r[0], r[1], r[2]);
      })
      : allRecordings(uid)
        .then(function (items) {
          R.items = {};
          items.forEach(function (i) { R.items[i.Id] = i; });
          R.last = { Items: items };
          return renderRecordings(R.last);
        }, function () { return '<div class="tr-none">Recordings couldn’t be read from Jellyfin.</div>'; });
    p.then(function (html) {
      if (seq !== R.seq || !R.active || R.tab !== tab) return;
      var body = R.container.querySelector('.tr-body');
      var y = body.scrollTop;
      // the page is read again every 30 s: what is open and where the keyboard is stay
      var open = body.querySelector('.tr-preview[open]'), at = focusIn(body);
      body.innerHTML = html;
      if (open && (open = body.querySelector('.tr-preview'))) open.open = true;
      if (at) refocus(body, at);
      body.scrollTop = y;
    });
  }

  // Every recording, newest first, PAGE a time as the TV app reads them. The end is Jellyfin's own
  // total, or a page with nothing new in it. A recording that begins between two pages moves the
  // rest down one, so one can come twice: kept once. When a later page fails, what came is shown.
  function allRecordings(uid) {
    var all = [], seen = {}, start = 0;
    function next() {
      return apiGet('LiveTv/Recordings', { UserId: uid, Fields: 'Overview,Path,DateCreated,PremiereDate,CanDelete,Genres', EnableUserData: true,
        EnableImageTypes: 'Primary,Thumb', ImageTypeLimit: 1, StartIndex: start, Limit: PAGE }).then(function (r) {
        var page = (r && r.Items) || [], had = all.length, total = r && r.TotalRecordCount;
        page.forEach(function (i) { if (!seen[i.Id]) { seen[i.Id] = 1; all.push(i); } });
        start += page.length;
        return all.length > had && (typeof total === 'number' ? start < total : page.length >= PAGE) ? next() : all;
      }).catch(function (e) { if (all.length) return all; throw e; });
    }
    return next();
  }

  // The card, Shows button or folded list with the keyboard on it: [attribute, value, which of them].
  function focusIn(body) {
    var el = document.activeElement;
    if (!el || !body.contains(el)) return null;
    if (el.tagName === 'SUMMARY') return ['summary'];
    var attr = ['data-item', 'data-show', 'data-shows-back'].filter(function (a) { return el.hasAttribute(a); })[0];
    return attr ? [attr, el.getAttribute(attr), sameCards(body, attr, el.getAttribute(attr)).indexOf(el)] : null;
  }
  // a recording has a card in Recently recorded and one in its own row
  function sameCards(body, attr, value) {
    return Array.prototype.filter.call(body.querySelectorAll('[' + attr + ']'), function (e) { return e.getAttribute(attr) === value; });
  }
  function refocus(body, at) {
    var same = at[0] === 'summary' ? body.querySelectorAll('summary') : sameCards(body, at[0], at[1]);
    var el = same[at[2] || 0] || same[0];
    if (el) el.focus({ preventScroll: true });
  }

  // Tentacle's list (its rules and Jellyfin's own timers); Jellyfin's timers alone
  // when Tentacle can't be asked (an older server).
  function renderSchedule(up, rules, timers) {
    var items = [];
    if (up) {
      (up.rules || []).forEach(function (b) { items.push(b); });
      (up.jellyfin || []).forEach(function (t) { items.push(Object.assign({ jf: true }, t)); });
    } else {
      ((timers && timers.Items) || []).forEach(function (t) {
        if (t.Status !== 'New' && t.Status !== 'InProgress') return;
        items.push({ jf: true, title: t.Name, channel: t.ChannelName, start: t.StartDate, stop: t.EndDate,
          state: t.Status === 'InProgress' ? 'recording' : 'booked', series: !!t.SeriesTimerId });
      });
    }
    items.sort(function (a, b) { return Date.parse(a.start) - Date.parse(b.start); });
    var real = items.filter(function (i) { return i.state !== 'preview'; });
    var preview = items.filter(function (i) { return i.state === 'preview'; });
    var html = '';
    html += real.length ? '<div class="tr-list">' + byDay(real) + '</div>'
      : '<div class="tr-none">Nothing set to record.' + (preview.length ? ' Teams and rules below are in preview.' : '') + '</div>';
    if (preview.length) {
      html += '<details class="tr-list tr-preview"><summary>In preview: would record ' + preview.length +
        ' <span>nothing is booked for these</span></summary>' + byDay(preview) + '</details>';
    }
    var rl = (rules && rules.rules) || [];
    if (rl.length) {
      html += '<div class="tr-rules"><div class="tr-h">Teams and rules</div><div class="tr-chips">' + rl.map(function (r) {
        return '<span class="tr-chip' + (r.mode === 'record' ? ' on' : '') + '">' + esc(r.team_name || r.name) +
          '<small>' + (r.mode === 'record' ? 'records' : 'preview') + '</small></span>';
      }).join('') + '</div></div>';
    }
    html += '<p class="tr-foot">Follow teams and set rules in Tentacle, on its Recordings page.</p>';
    return html;
  }

  var PILL = {
    booked: ['Will record', 'ok'], recording: ['Recording', 'rec'], waiting: ['Waiting', 'warn'],
    covered: ['Set in Jellyfin', ''], failed: ['Not booked', 'warn'], lost: ['Booking again', 'warn'], preview: ['', ''],
  };

  function byDay(items) {
    var day = '', out = '';
    items.forEach(function (it) {
      var d = dayOf(Date.parse(it.start));
      if (d !== day) { day = d; out += '<div class="tr-day">' + esc(d) + '</div>'; }
      var meta = [];
      meta.push(it.from_event ? 'Event channel' : (it.channel || ''));
      if (it.jf) meta.push(it.series ? 'Series, set in Jellyfin' : 'Set in Jellyfin');
      else if (it.rule) meta.push(it.rule);
      if (it.state === 'waiting' || it.state === 'failed') meta.push('<em>' + esc(it.reason || '') + '</em>');
      var pill = it.jf ? (it.state === 'recording' ? PILL.recording : ['', '']) : (PILL[it.state] || ['', '']);
      out += '<div class="tr-row">' +
        '<span class="tr-time">' + esc(fmtTime(Date.parse(it.start)) + ' – ' + fmtTime(Date.parse(it.stop))) + '</span>' +
        '<span class="tr-what"><b>' + esc(it.title || '') + '</b><span class="tr-meta">' +
          meta.map(function (m) { return m.indexOf('<em>') === 0 ? m : '<span>' + esc(m) + '</span>'; }).join('') + '</span></span>' +
        (pill[0] ? '<span class="tr-pill ' + pill[1] + '">' + esc(pill[0]) + '</span>' : '') +
      '</div>';
    });
    return out;
  }

  // When it aired. A finished recording has no StartDate, and Jellyfin's DateCreated
  // is when the file was last written: the end, padding included, the next day for
  // an evening game. Jellyfin puts the start in the file name, in its own time zone
  // ("Title 2026_10_29_20_00_00.ts"); the TV app reads it there too.
  function fileStart(path) {
    var name = String(path || '').split(/[\\/]/).pop();
    var all = name.match(/\d{4}_\d\d_\d\d_\d\d_\d\d_\d\d/g);
    if (!all) return 0;
    var m = all[all.length - 1].split('_').map(Number);
    var d = new Date(m[0], m[1] - 1, m[2], m[3], m[4], m[5]);
    return d.getMonth() === m[1] - 1 && d.getDate() === m[2] && d.getHours() === m[3] ? d.getTime() : 0;   // 2026_13_40: none
  }

  function whenOf(i) {
    return fileStart(i.Path) || Date.parse(i.StartDate || i.DateCreated || i.PremiereDate) || 0;    // no date: no time shown
  }

  // ── The rows, as the TV app's RecordingsLayout.kt (#203, #1149) ─────────
  //
  // Recording now, Recently recorded (the last RECENT_DAYS days, unwatched),
  // then every recording in exactly one of Shows (one card per title), Movies,
  // Sports, Other and Needs attention (under a minute: it failed or stopped at
  // once), so a wrong guess never hides one. A show is an episode, or any title
  // that isn't sport recorded more than once: IPTV guides rarely carry episode
  // numbers, so Jellyfin files most recordings as films. The same cases are
  // checked on both clients (tests/fixtures/recordings_layout_cases.json).
  var RECENT_DAYS = 7, MINUTE_TICKS = 600000000;

  function tooShort(i) { return typeof i.RunTimeTicks === 'number' && i.RunTimeTicks < MINUTE_TICKS; }
  function isSports(i) {
    return i.IsSports === true || (i.Genres || []).some(function (g) { return /^sports?$/i.test(String(g)); });
  }
  function isEpisode(i) { return i.Type === 'Episode' || i.IsSeries === true || !!String(i.SeriesName || '').trim(); }
  // a film: Jellyfin says so, or names the file "Title (Year)" without the air time (it does that for films)
  function isMovie(i) { return i.IsMovie === true || (i.Type === 'Movie' && !!i.Path && !fileStart(i.Path)); }
  function showTitle(i) { return String(i.SeriesName || '').trim() || String(i.Name || '').trim(); }

  function groupRecordings(items, nowMs) {
    var seen = {}, list = [];
    items.forEach(function (i) { if (!seen[i.Id]) { seen[i.Id] = true; list.push(i); } });
    list.sort(function (a, b) {
      return (whenOf(b) - whenOf(a)) || (String(a.Name || '') < String(b.Name || '') ? -1 : String(a.Name || '') > String(b.Name || '') ? 1 : 0);
    });
    var live = function (i) { return i.Status === 'InProgress'; };
    var from = nowMs - RECENT_DAYS * 86400000;
    var g = { recordingNow: list.filter(live), shows: [], movies: [], sports: [], other: [], needsAttention: [] };
    g.recentlyRecorded = list.filter(function (i) {
      return !live(i) && !(i.UserData && i.UserData.Played) && !tooShort(i) && whenOf(i) > from;
    });
    var titles = [], byTitle = {};
    list.forEach(function (i) {
      if (!live(i) && tooShort(i)) g.needsAttention.push(i);
      else if (!isEpisode(i) && isSports(i)) g.sports.push(i);
      else if (!isEpisode(i) && isMovie(i)) g.movies.push(i);
      else {
        var k = showTitle(i).toLowerCase();
        if (!byTitle[k]) { byTitle[k] = []; titles.push(k); }
        byTitle[k].push(i);
      }
    });
    titles.forEach(function (k) {
      var group = byTitle[k];
      if (group.length > 1 || group.some(isEpisode)) g.shows.push({ title: showTitle(group[0]), items: group });
      else g.other.push(group[0]);
    });
    g.shows.sort(function (a, b) {
      return (whenOf(b.items[0]) - whenOf(a.items[0])) || (a.title < b.title ? -1 : a.title > b.title ? 1 : 0);
    });
    return g;
  }

  // Watched: a tick; started: how far, a bar along the picture's foot (as the TV).
  function watchedMark(i) {
    var u = i.UserData || {};
    if (u.Played) return '<span class="tr-watched" title="Watched">' + ICON_TICK + '</span>';
    var pos = u.PlaybackPositionTicks || 0, run = i.RunTimeTicks || 0;
    if (pos > 0 && run > 0) {
      var pct = Math.max(2, Math.min(100, Math.round(pos / run * 100)));
      return '<span class="tr-progress"><span style="width:' + pct + '%"></span></span>';
    }
    return '';
  }

  function imageOf(i) {
    var tag = i.ImageTags && (i.ImageTags.Thumb || i.ImageTags.Primary);
    return tag ? api().getUrl('Items/' + i.Id + '/Images/' + (i.ImageTags.Thumb ? 'Thumb' : 'Primary'), { tag: tag, maxWidth: 360 }) : '';
  }

  function card(i) {
    var img = imageOf(i);
    var when = whenOf(i);
    var name = i.EpisodeTitle && i.Name ? i.Name + ': ' + i.EpisodeTitle : (i.Name || '');
    return '<button class="tr-card" data-item="' + esc(i.Id) + '" title="' + esc(name) + '">' +
      '<span class="tr-img"' + (img ? ' style="background-image:url(\'' + esc(img) + '\')"' : '') + '>' +
        (i.Status === 'InProgress' ? '<span class="tr-pill rec">Recording</span>' : '') + watchedMark(i) + '</span>' +
      '<span class="tr-cname">' + esc(name) + '</span>' +
      '<span class="tr-cmeta">' + esc((when ? dayOf(when) + ' ' + fmtTime(when) : '') + (i.ChannelName ? ' · ' + i.ChannelName : '')) + '</span>' +
    '</button>';
  }

  // One card per show: its newest recording's picture, the count, and when the newest aired.
  function showCard(s) {
    var img = imageOf(s.items[0]);
    var when = whenOf(s.items[0]);
    var n = s.items.length + (s.items.length === 1 ? ' recording' : ' recordings');
    return '<button class="tr-card tr-show" data-show="' + esc(s.title) + '" title="' + esc(s.title) + '">' +
      '<span class="tr-img"' + (img ? ' style="background-image:url(\'' + esc(img) + '\')"' : '') + '>' +
        '<span class="tr-count">' + s.items.length + '</span></span>' +
      '<span class="tr-cname">' + esc(s.title) + '</span>' +
      '<span class="tr-cmeta">' + esc(n + (when ? ' · newest ' + dayOf(when) : '')) + '</span>' +
    '</button>';
  }

  function renderRecordings(r) {
    var items = (r && r.Items) || [];
    if (!items.length) return '<div class="tr-none">No recordings yet. Record from the guide, or follow a team in Tentacle.</div>';
    var g = groupRecordings(items, Date.now());
    var show = R.show && g.shows.filter(function (s) { return s.title.toLowerCase() === R.show.toLowerCase(); })[0];
    if (!show) R.show = null;
    if (show) {
      return '<div class="tr-showtop"><button class="tr-back tr-showback" data-shows-back title="Shows">' + ICON_BACK + '<span>Shows</span></button>' +
        '<div class="tr-h">' + esc(show.title + ' · ' + show.items.length + (show.items.length === 1 ? ' recording' : ' recordings')) + '</div></div>' +
        '<div class="tr-grid">' + show.items.map(card).join('') + '</div>';
    }
    var row = function (title, html) { return html ? '<div class="tr-h">' + esc(title) + '</div><div class="tr-grid">' + html + '</div>' : ''; };
    return row('Recording now', g.recordingNow.map(card).join('')) +
      row('Recently recorded', g.recentlyRecorded.map(card).join('')) +
      row('Shows', g.shows.map(showCard).join('')) +
      row('Movies', g.movies.map(card).join('')) +
      row('Sports', g.sports.map(card).join('')) +
      row('Other', g.other.map(card).join('')) +
      row('Needs attention', g.needsAttention.map(card).join(''));
  }

  // ── Play, and the menu ───────────────────────────────────────────────

  function recording(item) { return item.Status === 'InProgress'; }

  function position(item) { return (item.UserData && item.UserData.PlaybackPositionTicks) || 0; }

  // A finished recording plays where it was left (`fromStart`: from 0:00).
  function play(item, fromStart) {
    var pm = window.playbackManager;
    if (!pm || typeof pm.play !== 'function') { location.hash = '#/details?id=' + encodeURIComponent(item.Id); return; }
    var opts = { ids: [item.Id] };
    if (!fromStart && position(item)) opts.startPositionTicks = position(item);
    pm.play(opts);
  }

  // "1:28", "1:02:05"
  function clock(ticks) {
    var t = Math.floor(ticks / 1e7), h = Math.floor(t / 3600), m = Math.floor(t / 60) % 60, sec = t % 60;
    var two = function (n) { return (n < 10 ? '0' : '') + n; };
    return h ? h + ':' + two(m) + ':' + two(sec) : m + ':' + two(sec);
  }

  // What a recording still recording offers: Watch live, Resume from …
  // (a saved position), Play from start, as the TV.
  function recordingChoices(item) {
    var pos = position(item);
    return [
      { key: 'live', label: 'Watch live' },
      pos ? { key: 'resume', label: 'Resume from ' + clock(pos) } : null,
      { key: 'start', label: 'Play from start' },
    ].filter(Boolean);
  }

  function setWatched(item, watched) {
    var a = api();
    Promise.resolve(a.ajax({ type: watched ? 'POST' : 'DELETE', url: a.getUrl('UserPlayedItems/' + item.Id, { userId: a.getCurrentUserId() }) }))
      .then(function () { setTimeout(load, 300); }, function () { window.TentacleMenu.toast('That didn’t work. Try again in a moment.'); });
  }

  function remove(item) {
    var a = api();
    Promise.resolve(a.ajax({ type: 'DELETE', url: a.getUrl('Items/' + item.Id) }))
      .then(function () { window.TentacleMenu.toast('Recording deleted'); setTimeout(load, 300); },
        function () { window.TentacleMenu.toast('The recording couldn’t be deleted.'); });
  }

  // Jellyfin leaves CanDelete out of LiveTv/Recordings, whatever Fields asks (10.11), so
  // Delete was never offered: the one recording is asked when its menu opens. No answer
  // within 1.5 s: the menu opens without Delete.
  function canDelete(item) {
    if (recording(item) || item.CanDelete !== undefined) return Promise.resolve();
    var asked = apiGet('Items/' + item.Id, { userId: api().getCurrentUserId() })
      .then(function (i) { item.CanDelete = !!(i && i.CanDelete); }, function () { });
    return Promise.race([asked, new Promise(function (done) { setTimeout(done, 1500); })]);
  }

  function recordingMenu(item, at) {
    var M = window.TentacleMenu;
    var name = item.EpisodeTitle && item.Name ? item.Name + ': ' + item.EpisodeTitle : (item.Name || '');
    var details = { label: 'Details', run: function () { location.hash = '#/details?id=' + encodeURIComponent(item.Id); } };
    var items;
    if (recording(item)) {
      items = recordingChoices(item).map(function (c) {
        return { label: c.label, run: function () {
          Growing.play(item, c.key === 'live' ? LIVE : c.key === 'resume' ? position(item) : 0);
        } };
      });
      // a click asks only how to play; right-click / a long press has the rest
      if (!at.short) {
        var watched = !!(item.UserData && item.UserData.Played);
        items.push({ label: watched ? 'Mark unwatched' : 'Mark watched', run: function () { setWatched(item, !watched); } }, details);
      }
    } else {
      var played = !!(item.UserData && item.UserData.Played);
      items = [
        position(item) ? { label: 'Resume', run: function () { play(item, false); } } : null,
        { label: position(item) ? 'Play from start' : 'Play', run: function () { play(item, true); } },
        { label: played ? 'Mark unwatched' : 'Mark watched', run: function () { setWatched(item, !played); } },
        item.CanDelete ? { label: 'Delete recording…', run: function () {
          M.confirm({ message: name + ' is deleted for everyone in the household. This can’t be undone.',
            confirm: 'Delete recording', cancel: 'Keep it', danger: true, anchor: at.el, run: function () { remove(item); } });
        } } : null,
        details,
      ];
    }
    M.open({ title: name, items: items, x: at.x, y: at.y, anchor: at.el });
  }

  // ── A recording still recording, from its start (#239) ──────────────
  //
  // While it records, Jellyfin swaps the item's own media source for one of
  // its own (another id, infinite, no runtime) offered only as HLS: an EVENT
  // playlist that ffmpeg remuxes from 0:00 of the growing file and keeps
  // appending to. Jellyfin Web plays it once asked without a media source id
  // (it never names one); a second reader of the file, no new provider
  // connection. Since #929 the plugin hands Jellyfin Web its own list of
  // the file's bytes instead when a browser plays the file as it is (H.264 +
  // AAC LC; GrowingRecordingWebFilter): the whole recorded part is in its
  // first list, so the waits below end at once (playingList); the rest still holds.
  // What differs from a finished recording:
  // - Start at 1 ms: hls.js takes no start for "play at the live edge".
  // - The first playlist holds only what the remux did in its first second
  //   (2:25 of a 35 min recording on 30 Oct), the next one all of it: the bar
  //   and its times stay hidden until what's written is as long as the
  //   recording should be by now, or grows at about real time (or 45 s), so
  //   they show the whole recorded part from the first moment (no start that
  //   isn't one, then a jump, Lucas 30 Oct).
  // - Watch live: the same, with the picture hidden, muted and a spinner, then
  //   the live end. Jump to live goes there too (no channel switch: one
  //   player, the recording's one provider connection).
  // - Resume: from 1 ms too, then a seek once the remux has reached the
  //   position (a start position would make ffmpeg skip the part before it).
  // - Seeks land at most EDGE_MS before the end of what's written, so the end
  //   plays the latest part instead of running dry.
  // - Jellyfin treats a position on an item without a runtime as "watched to
  //   the end": the first progress report marked it watched at 0:00 (10.11.8).
  //   Its reports leave the position out, the stop is reported failed (Jellyfin
  //   then leaves the user data alone) and the position is saved on its own.
  //   A recording that finished while watched and played to its end stops as
  //   any other (watched).
  var EDGE_MS = 10000, RESUME_WAIT_MS = 45000, START_TICKS = 10000, NOT_STARTED_MS = 60000, LIVE = -1;
  var GR = { id: null, item: null, resume: 0, since: 0, ended: false, video: null, written: 0, grewAt: 0, asked: 0,
    whole: false, live: false, muted: null, seen: 0, seenAt: 0, grew: -1, over: -1, list: false };

  function normId(id) { return String(id || '').replace(/-/g, '').toLowerCase(); }

  // Where a seek lands: never past what's written less EDGE_MS (0 or less written: as asked).
  function growingSeekTarget(ms, writtenMs) {
    if (ms <= 0) return 0;
    if (writtenMs <= 0) return ms;
    return Math.min(ms, Math.max(0, writtenMs - EDGE_MS));
  }

  // Whether a resume can seek now: the remux has reached it, or it waited long enough.
  function growingResumeReady(targetMs, writtenMs, waitedMs) {
    return writtenMs >= targetMs + EDGE_MS || waitedMs >= RESUME_WAIT_MS;
  }

  // How long the recording should be by now, from its start (the programme's
  // start: a rule's pre-padding only makes it longer), or 0 when unknown.
  function growingExpectedMs(startDate, nowMs) {
    var ms = nowMs - Date.parse(startDate || '');
    return ms > 0 && ms <= 86400000 ? ms : 0;
  }

  // Whether the remux has caught up with the recording: what's written is as
  // long as it should be (less a minute), or its last growth (`grewMs` over
  // `overMs`, between two playlists; negative before the second) was about
  // real time, or it has waited RESUME_WAIT_MS.
  function growingCaughtUp(writtenMs, expectedMs, grewMs, overMs, waitedMs) {
    return waitedMs >= RESUME_WAIT_MS ||
      (writtenMs > 0 && expectedMs > 0 && writtenMs >= expectedMs - 60000) ||
      (grewMs >= 0 && overMs > 0 && grewMs * 2 < overMs * 5);
  }

  // The position to save on stop: under a minute in is "not started", as Jellyfin's own threshold.
  function growingStopTicks(ticks) { return ticks >= NOT_STARTED_MS * 1e4 ? ticks : 0; }

  // A playback report about the recording, as it goes to Jellyfin; `stop` is
  // filled in for a stop whose position must be saved on its own.
  function growingReport(method, info) {
    if (!GR.id || !info || normId(info.ItemId) !== GR.id) return info;
    var out = Object.assign({}, info);
    var ticks = out.PositionTicks;
    delete out.PositionTicks;
    if (method === 'reportPlaybackStopped') {
      if (GR.ended) return info;
      out.Failed = true;
      out.__save = growingStopTicks(ticks || 0);
    }
    return out;
  }

  function patchReports() {
    var a = api();
    if (!a || a.__tgGrowing) return;
    a.__tgGrowing = true;
    ['reportPlaybackStart', 'reportPlaybackProgress', 'reportPlaybackStopped'].forEach(function (m) {
      var orig = a[m];
      if (typeof orig !== 'function') return;
      a[m] = function (info) {
        var mine = !!(GR.id && info && normId(info.ItemId) === GR.id);
        if (GR.id && !mine && m === 'reportPlaybackStart') stopGrowing();
        if (!mine) return orig.call(this, info);
        var out = growingReport(m, info), id = GR.id, ended = GR.ended;
        if (m === 'reportPlaybackStopped') stopGrowing();
        if (out === info) {
          var done = orig.call(this, info);
          // finished while watched, to its end: watched (Jellyfin may not know its runtime yet)
          if (m === 'reportPlaybackStopped' && ended) {
            Promise.resolve(done).catch(function () { }).then(function () {
              return a.ajax({ type: 'POST', url: a.getUrl('UserPlayedItems/' + id, { userId: a.getCurrentUserId() }) });
            }).then(function () { if (R.active) setTimeout(load, 300); }, function () { });
          }
          return done;
        }
        var save = out.__save;
        delete out.__save;
        var sent = orig.call(this, out);
        if (m === 'reportPlaybackStopped') {
          Promise.resolve(sent).catch(function () { }).then(function () {
            return a.ajax({ type: 'POST', url: a.getUrl('UserItems/' + id + '/UserData', { userId: a.getCurrentUserId() }),
              data: JSON.stringify({ PlaybackPositionTicks: save }), contentType: 'application/json' });
          }).then(function () { if (R.active) setTimeout(load, 300); }, function () { });
        }
        return sent;
      };
    });
  }

  function stopGrowing() {
    waiting(false);
    GR.id = null; GR.item = null; GR.resume = 0; GR.ended = false; GR.written = 0; GR.asked = 0;
    GR.whole = false; GR.live = false; GR.list = false; GR.seen = 0; GR.seenAt = 0; GR.grew = -1; GR.over = -1;
    if (GR.video) { GR.video.removeEventListener('seeking', onSeeking); GR.video.removeEventListener('ended', onEnded); }
    GR.video = null;
    var b = document.querySelector('.tr-live-btn');
    if (b) b.remove();
  }

  function writtenMs(v) { return v && isFinite(v.duration) ? v.duration * 1000 : 0; }

  // While the remux catches up: the bar and its times hidden, and for Watch
  // live the picture too, muted, a spinner over it.
  function waiting(on) {
    var b = document.body;
    if (!b) return;
    b.classList.toggle('tr-growing-wait', !!on);
    b.classList.toggle('tr-growing-golive', !!on && GR.live);
    var sp = document.querySelector('.tr-growing-spinner');
    if (on && GR.live && !sp) {
      sp = document.createElement('div');
      sp.className = 'tr-growing-spinner';
      b.appendChild(sp);
    } else if (!(on && GR.live) && sp) sp.remove();
    var v = GR.video;
    if (on && GR.live && v && GR.muted === null) { GR.muted = v.muted; v.muted = true; }
    if (!(on && GR.live) && GR.muted !== null) { if (v) v.muted = GR.muted; GR.muted = null; }
  }

  // To the live end: just behind what's written (as far as a seek goes).
  function goLive(v) {
    GR.live = false;
    v.currentTime = growingSeekTarget(Number.MAX_SAFE_INTEGER, writtenMs(v)) / 1000;
  }

  // Each tick until the bar holds the whole recorded part: how it grows.
  // Whether the player plays that list and it holds the whole recorded part (the plugin says so
  // with #EXT-X-TENTACLE-CAUGHT-UP: it hadn't when it started mid-recording and is still reading).
  // Jellyfin Web's player isn't reachable from here (window.playbackManager is a play-only
  // shim), so the list is read as the player (hls.js, XMLHttpRequest) loads it.
  function playingList() { return GR.list; }

  function growingListWhole(text) { return /^#EXT-X-TENTACLE-CAUGHT-UP$/m.test(String(text || '')); }

  // Whether a request is the plugin's byte-range list of recording `id` (#929).
  function growingListOf(url, id) {
    var m = String(url || '').match(/\/Tentacle\/Recordings\/([0-9a-f-]+)\/growing\.m3u8/i);
    return !!m && !!id && normId(m[1]) === id;
  }

  function watchLists() {
    var X = window.XMLHttpRequest && window.XMLHttpRequest.prototype;
    if (!X || X.__tgList) return;
    X.__tgList = true;
    var open = X.open;
    X.open = function (method, url) {
      var id = GR.id;
      if (id && growingListOf(url, id)) {
        this.addEventListener('load', function () {
          var text = '';
          try { text = this.responseText; } catch (e) { }
          if (GR.id === id && growingListWhole(text)) GR.list = true;
        });
      }
      return open.apply(this, arguments);
    };
  }

  function catchUp(v) {
    var w = writtenMs(v), now = Date.now();
    if (w !== GR.seen) {
      if (GR.seen > 0) { GR.grew = w - GR.seen; GR.over = now - GR.seenAt; }
      GR.seen = w; GR.seenAt = now;
    }
    if (!(w > 0 && playingList()) &&
        !growingCaughtUp(w, growingExpectedMs(GR.item && GR.item.StartDate, now), GR.grew, GR.over, now - GR.since)) return;
    GR.whole = true;
    if (GR.live) goLive(v);
    waiting(false);
  }

  function onSeeking(e) {
    var v = e.target, to = growingSeekTarget(v.currentTime * 1000, writtenMs(v));
    if (to < v.currentTime * 1000 - 1) v.currentTime = to / 1000;
  }
  function onEnded() { GR.ended = true; }

  // Playing at the end of what's written and it stopped growing: when the
  // recording has finished, it ends as any recording watched to its end (the
  // player is stopped: the cut-off last frame of a finished recording made
  // hls.js recover and replay the last seconds over and over).
  function checkFinished(v) {
    var w = writtenMs(v), now = Date.now();
    if (w > GR.written) { GR.written = w; GR.grewAt = now; return; }
    if (GR.ended || v.currentTime * 1000 < w - EDGE_MS - 2000 || now - GR.grewAt < 8000 || now - GR.asked < 10000) return;
    GR.asked = now;
    var id = GR.id;
    apiGet('Users/' + api().getCurrentUserId() + '/Items/' + GR.item.Id).then(function (i) {
      if (GR.id !== id || !i || recording(i)) return;
      GR.ended = true;
      var a = api(), ev = window.Events;
      try { if (ev && a) ev.trigger(a, 'message', [{ MessageType: 'Playstate', Data: { Command: 'Stop' } }]); } catch (e) { }
    }, function () { });
  }

  // Every 300 ms while it plays: the player's video, the catch-up, a pending resume, the button.
  function growingTick() {
    if (!GR.id) return;
    if (!/^#\/video\b/.test(location.hash)) {
      if (Date.now() - GR.since > 60000) stopGrowing(); // never got to the player
      return;
    }
    var v = document.querySelector('video.htmlvideoplayer') || document.querySelector('.videoPlayerContainer video');
    if (v && v !== GR.video) {
      if (GR.video) { GR.video.removeEventListener('seeking', onSeeking); GR.video.removeEventListener('ended', onEnded); }
      GR.video = v;
      v.addEventListener('seeking', onSeeking);
      v.addEventListener('ended', onEnded);
    }
    if (v && !GR.whole) {
      waiting(true);
      if (v.readyState >= 1) catchUp(v);
    }
    if (v && GR.resume && v.readyState >= 2) {
      var target = GR.resume / 1e4;
      if (growingResumeReady(target, writtenMs(v), Date.now() - GR.since)) {
        GR.resume = 0;
        v.currentTime = growingSeekTarget(target, writtenMs(v)) / 1000;
      }
    }
    if (v) checkFinished(v);
    liveButton();
  }

  var ICON_LIVE = '<svg viewBox="0 0 24 24"><path d="M21 3H3c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h5v2h8v-2h5c1.1 0 1.99-.9 1.99-2L23 5c0-1.1-.9-2-2-2zm0 14H3V5h18v12zm-5-6l-7 4V7z"/></svg>';

  // Jump to live, in Jellyfin's player bar right after ⏩ (as the TV).
  function liveButton() {
    if (document.querySelector('.tr-live-btn')) return;
    var bar = document.querySelector('.videoOsdBottom .buttons');
    if (!bar) return;
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'paper-icon-button-light tr-live-btn';
    b.title = 'Jump to live';
    b.setAttribute('aria-label', 'Jump to live');
    b.innerHTML = ICON_LIVE + '<span>Jump to live</span>';
    var ff = bar.querySelector('.btnFastForward');
    if (ff && ff.parentNode) ff.parentNode.insertBefore(b, ff.nextSibling); else bar.insertBefore(b, bar.firstChild);
    b.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopPropagation();
      var v = GR.video;
      if (!v) return;
      if (GR.whole) goLive(v);
      else { GR.live = true; waiting(true); }
    });
  }

  var Growing = {
    play: function (item, resumeTicks) {
      var pm = window.playbackManager;
      if (!pm || typeof pm.play !== 'function') { location.hash = '#/details?id=' + encodeURIComponent(item.Id); return; }
      patchReports();
      watchLists();
      stopGrowing();
      GR.id = normId(item.Id); GR.item = item; GR.since = Date.now();
      GR.live = resumeTicks === LIVE; GR.resume = GR.live ? 0 : resumeTicks || 0;
      waiting(true);
      pm.play({ ids: [item.Id], startPositionTicks: START_TICKS });
    },
  };
  setInterval(growingTick, 300);
  // and at once when the player starts or the length changes (no moment of a bar at 0:00, no sound before live)
  ['loadstart', 'play', 'durationchange'].forEach(function (ev) {
    document.addEventListener(ev, function (e) { if (GR.id && e.target && e.target.tagName === 'VIDEO') growingTick(); }, true);
  });

  // ── Live ─────────────────────────────────────────────────────────────

  function watchSocket() {
    var ws = api() && api()._webSocket;
    if (!ws || ws === R.socket || typeof ws.addEventListener !== 'function') return;
    R.socket = ws;
    ws.addEventListener('message', function (e) {
      if (e.target !== R.socket) return;
      var msg;
      try { msg = JSON.parse(e.data); } catch (x) { return; }
      var t = msg && msg.MessageType;
      var tentacle = t === 'RefreshProgress' && msg.Data && msg.Data.ItemId === 'tentacle' &&
        String(msg.Data.Tentacle || '').split(',').indexOf('recordings') >= 0;
      if (tentacle || /^(Series)?Timer(Created|Cancelled)$/.test(t || '')) {
        if (R.active) setTimeout(load, 500);
        // Jellyfin tells only the browser's newest tab: the guide in another tab hears it here
        if (relay) { try { relay.postMessage({ MessageType: 'TentacleRecordings' }); } catch (x) { } }
      }
    });
  }

  // The guide's channel between tabs (tentacle-livetv.js): its recordings news reaches this page too.
  var relay = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('tentacle-livetv') : null;
  if (relay) {
    relay.onmessage = function (e) { if (R.active && e.data && e.data.MessageType === 'TentacleRecordings') setTimeout(load, 500); };
    if (relay.unref) relay.unref();
  }

  // Listen in every tab, whatever page it shows: Jellyfin sends to the newest tab only, and
  // this passes recordings news on to a guide or Schedule open in another tab.
  setInterval(watchSocket, 5000);

  ['hashchange', 'popstate'].forEach(function (ev) { window.addEventListener(ev, function () { setTimeout(onRoute, 30); }); });
  document.addEventListener('viewshow', function () { setTimeout(onRoute, 30); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', onRoute);
  else onRoute();

  window.TentacleRecordings = { isActive: function () { return R.active; }, isLibrary: isLibrary, internals: { clickedLibrary: clickedLibrary, readLibraries: readLibraries, folderLinks: folderLinks, renderSchedule: renderSchedule, renderRecordings: renderRecordings, groupRecordings: groupRecordings, routeTab: routeTab, recordingChoices: recordingChoices,
    growingSeekTarget: growingSeekTarget, growingResumeReady: growingResumeReady, growingStopTicks: growingStopTicks, growingReport: growingReport, growingExpectedMs: growingExpectedMs, growingCaughtUp: growingCaughtUp, GR: GR } };
})();
