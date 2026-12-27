// Tentacle - ▶ Play links from Tentacle's dashboard (Oct 2026).
//
// Tentacle's Play buttons open this title's page in Jellyfin Web with
// "&tentaclePlay=1" (#/details?id=<item>&serverId=<server>&tentaclePlay=1,
// services/watch_links.py). Jellyfin Web has no play link of its own, so
// this script starts it: a movie or an episode from where this person
// stopped, a show at the episode they were watching or its next-up episode
// (the first one when they haven't started it). The flag is taken out of
// the address first, so Back and a reload show the page and don't play again.
// Not signed in yet: the request waits (a few minutes) and plays after the
// sign-in. Playback goes through window.playbackManager, which
// tentacle-livetv.js provides (plays in this tab).
(function () {
  'use strict';

  var KEY = 'tentacle-play';
  var WAIT_MS = 5 * 60 * 1000;     // a sign-in in between
  var TRY_MS = 400;
  var timer = null;
  var starting = false;            // from play() until the player has opened (or not)

  function parse(hash) {
    var m = /^#!?\/details\?(.*)$/.exec(hash || '');
    if (!m) return null;
    var params = {};
    m[1].split('&').forEach(function (kv) {
      var i = kv.indexOf('=');
      if (i > 0) {
        try { params[decodeURIComponent(kv.slice(0, i))] = decodeURIComponent(kv.slice(i + 1)); } catch (e) { }
      }
    });
    if (params.tentaclePlay !== '1' || !/^[0-9a-fA-F-]{32,36}$/.test(params.id || '')) return null;
    return { id: params.id.replace(/-/g, ''), serverId: params.serverId || '' };
  }

  function withoutFlag(hash) {
    return hash.replace(/&tentaclePlay=1\b/, '').replace(/\?tentaclePlay=1&/, '?').replace(/\?tentaclePlay=1$/, '');
  }

  function save(req) {
    try { sessionStorage.setItem(KEY, JSON.stringify({ id: req.id, serverId: req.serverId, at: Date.now() })); } catch (e) { }
  }

  function pending() {
    try {
      var p = JSON.parse(sessionStorage.getItem(KEY) || 'null');
      if (p && p.id && Date.now() - (p.at || 0) < WAIT_MS) return p;
    } catch (e) { }
    forget();
    return null;
  }

  function forget() {
    try { sessionStorage.removeItem(KEY); } catch (e) { }
  }

  // A Play link was opened: remember it, show the page without the flag.
  function take() {
    var req = parse(location.hash);
    if (!req) return;
    save(req);
    try {
      history.replaceState(history.state, '', location.pathname + location.search + withoutFlag(location.hash));
    } catch (e) { }
  }

  function api() { return window.ApiClient; }

  function signedIn() {
    var a = api();
    try { return !!(a && a.getCurrentUserId && a.getCurrentUserId() && a.accessToken && a.accessToken()); } catch (e) { return false; }
  }

  function ready() {
    // tentacle-livetv.js gives playbackManager; it plays once Jellyfin Web's
    // message handler is bound to the signed-in ApiClient.
    var a = api();
    return signedIn() && window.playbackManager && typeof window.playbackManager.play === 'function'
      && a._callbacks && a._callbacks.message && a._callbacks.message.length;
  }

  function get(path) {
    var a = api();
    return a.getJSON(a.getUrl(path));
  }

  function ticks(item) {
    var d = item && item.UserData;
    return d && !d.Played && d.PlaybackPositionTicks ? d.PlaybackPositionTicks : 0;
  }

  // What to play for an item: [itemId, startTicks], or null.
  function choose(item) {
    var uid = api().getCurrentUserId();
    if (!item || !item.Id) return Promise.resolve(null);
    if (item.Type !== 'Series') {
      if (item.IsFolder) return Promise.resolve(null);
      return Promise.resolve([item.Id, ticks(item)]);
    }
    // A show: the episode in progress when nothing was finished after it, else
    // next up, else that episode after all, else the first one.
    var fields = '&Fields=UserData&EnableImages=false';
    function last(filter) {   // the show's episode played last among these
      return get('Users/' + uid + '/Items?ParentId=' + item.Id + '&Recursive=true&IncludeItemTypes=Episode'
        + '&Filters=' + filter + '&SortBy=DatePlayed&SortOrder=Descending&Limit=1' + fields)
        .then(function (r) { return (r && r.Items && r.Items[0]) || null; });
    }
    function playedAt(ep) { return (ep && ep.UserData && Date.parse(ep.UserData.LastPlayedDate)) || 0; }
    return last('IsResumable').then(function (half) {
      if (!half) return null;
      // Left at two minutes weeks ago, the next season watched since: not that one
      return last('IsPlayed').catch(function () { return null; })
        .then(function (finished) { return { ep: half, newest: playedAt(half) >= playedAt(finished) }; });
    }).then(function (half) {
      if (half && half.newest) return [half.ep.Id, ticks(half.ep)];
      return get('Shows/NextUp?SeriesId=' + item.Id + '&UserId=' + uid + '&Limit=1&EnableRewatching=false' + fields)
        .then(function (n) {
          var next = n && n.Items && n.Items[0];
          if (next) return [next.Id, ticks(next)];
          if (half) return [half.ep.Id, ticks(half.ep)];
          return get('Shows/' + item.Id + '/Episodes?UserId=' + uid + fields).then(function (all) {
            var eps = (all && all.Items) || [];
            var first = eps.filter(function (e) { return (e.ParentIndexNumber || 0) > 0 && e.LocationType !== 'Virtual'; })[0]
              || eps.filter(function (e) { return e.LocationType !== 'Virtual'; })[0];
            return first ? [first.Id, ticks(first)] : null;
          });
        });
    });
  }

  // Tells tentacle-details.js, which keeps its page closed meanwhile.
  function done(started) {
    starting = false;
    try { window.dispatchEvent(new CustomEvent('tentacle-play-done', { detail: { started: started } })); } catch (e) { }
  }

  function play(req) {
    forget();
    starting = true;
    var a = api();
    get('Users/' + a.getCurrentUserId() + '/Items/' + req.id)
      .then(choose)
      .then(function (what) {
        if (!what) { done(false); return; }   // nothing playable: the page is shown
        return window.playbackManager.play({
          ids: [what[0]],
          startPositionTicks: what[1] || 0,
          serverId: (a.serverId && a.serverId()) || req.serverId
        }).then(function () { done(true); });
      })
      .catch(function (e) { console.warn('[Tentacle] Play from Tentacle failed; the page is shown', e); done(false); });
  }

  function attempt() {
    timer = null;
    var req = pending();
    if (!req) return;
    if (ready()) { play(req); return; }
    timer = setTimeout(attempt, TRY_MS);
  }

  function check() {
    take();
    if (!timer && pending()) attempt();
  }

  window.addEventListener('hashchange', check);
  document.addEventListener('viewshow', check);
  check();

  // For tentacle-details.js and the unit tests (tests/test_watch_links.py)
  // pending(): a Play link waits to play (tentacle-details.js keeps its page closed).
  window.TentaclePlay = { pending: function () { return starting || !!pending(); },
    internals: { parse: parse, withoutFlag: withoutFlag, choose: choose } };
})();
