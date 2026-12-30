// Tentacle - why a stream won't open, in Jellyfin Web (Dec 2026).
//
// Dec 30 2026: the IPTV subscription ended and every streamed film just spun
// and stopped, on every app. Now, when a title's playback doesn't start (the
// player errors, or nothing plays after a few seconds), this script asks
// Tentacle once why (/Tentacle/StreamProblem?itemId=, the plugin forwards
// the person's own token) and shows the plain reason on top of the player:
// "The streaming subscription ended on Dec 30", "This title isn't available
// from the streaming service right now", "A recording is using the
// connection", ... Tentacle words it for the person (an admin's words say
// what to do under Server). Nothing is shown when Tentacle knows of no
// problem (a library file, a slow start that then plays).
(function () {
  'use strict';

  var ASK_AT = [8000, 20000, 35000];   // ms after the play request: ask while it hasn't started
  var S = { item: null, at: 0, timers: [], shown: null, erred: null };

  function api() { return window.ApiClient; }

  function itemFrom(url) {
    var m = /\/Items\/([0-9a-fA-F-]{32,36})\/PlaybackInfo/.exec(url || '');
    return m ? m[1].replace(/-/g, '').toLowerCase() : null;
  }

  // The player's own video, never a backdrop or theme video
  var PLAYER = '.videoPlayerContainer video, video.htmlvideoplayer';
  function isPlayer(el) {
    return !!(el && el.tagName === 'VIDEO' &&
      ((el.classList && el.classList.contains('htmlvideoplayer')) ||
       (el.closest && el.closest('.videoPlayerContainer'))));
  }

  function playing() {
    var v = document.querySelector(PLAYER);
    return !!(v && !v.error && v.currentTime > 0.5);
  }

  function clear() {
    S.timers.forEach(clearTimeout);
    S.timers = [];
  }

  function started(item) {
    clear();
    S.item = item;
    S.erred = null;
    S.at = Date.now();
    hide();
    ASK_AT.forEach(function (ms) {
      S.timers.push(setTimeout(function () { check(item); }, ms));
    });
  }

  function check(item) {
    if (S.item !== item || playing()) {
      if (playing()) clear();
      return;
    }
    ask(item);
  }

  function ask(item) {
    var a = api();
    if (!a || !a.accessToken) return;
    fetch(a.getUrl('Tentacle/StreamProblem', { itemId: item }), {
      headers: { 'Authorization': 'MediaBrowser Token="' + a.accessToken() + '"' }
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      var p = j && j.problem;
      // After the player's error Jellyfin Web often leaves the player before
      // the answer comes: that answer still shows (S.erred)
      if (!p || (S.item !== item && S.erred !== item) || playing()) return;
      if (S.erred === item) S.erred = null;
      clear();
      show(item, p);
    }).catch(function () { });
  }

  function hide() {
    var old = document.getElementById('tentacle-why');
    if (old) old.remove();
    S.shown = null;
  }

  function show(item, p) {
    if (S.shown === item) return;
    hide();
    S.shown = item;
    var box = document.createElement('div');
    box.id = 'tentacle-why';
    box.setAttribute('role', 'alertdialog');
    box.style.cssText = 'position:fixed;inset:0;z-index:2147483000;display:flex;align-items:center;justify-content:center;' +
      'background:rgba(0,0,0,.6);font-family:inherit';
    var card = document.createElement('div');
    card.style.cssText = 'max-width:30em;margin:1em;padding:1.4em 1.6em;border-radius:12px;background:#1c1c1e;color:#fff;' +
      'box-shadow:0 10px 40px rgba(0,0,0,.6);text-align:left';
    var title = document.createElement('div');
    title.style.cssText = 'font-size:1.25em;font-weight:600;margin-bottom:.5em';
    title.textContent = p.title || "Can't play this right now";
    var text = document.createElement('div');
    text.style.cssText = 'opacity:.85;line-height:1.45';
    text.textContent = p.text || '';
    var ok = document.createElement('button');
    ok.type = 'button';
    ok.textContent = 'OK';
    ok.style.cssText = 'margin-top:1.2em;padding:.5em 1.6em;border:0;border-radius:8px;background:#00a4dc;color:#fff;font:inherit;cursor:pointer';
    ok.addEventListener('click', hide);
    card.appendChild(title);
    card.appendChild(text);
    card.appendChild(ok);
    box.appendChild(card);
    box.addEventListener('click', function (e) { if (e.target === box) hide(); });
    document.body.appendChild(box);
    try { ok.focus(); } catch (e) { }
  }

  // A play: Jellyfin Web asks for the item's PlaybackInfo first (fetch or XHR).
  var realFetch = window.fetch;
  if (realFetch) {
    window.fetch = function (input, init) {
      try {
        var item = itemFrom(typeof input === 'string' ? input : (input && input.url));
        if (item) started(item);
      } catch (e) { }
      return realFetch.apply(this, arguments);
    };
  }
  var realOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    try {
      var item = itemFrom(url);
      if (item) started(item);
    } catch (e) { }
    return realOpen.apply(this, arguments);
  };

  // The player's own error: ask at once rather than at the next mark.
  document.addEventListener('error', function (e) {
    if (isPlayer(e.target) && S.item && Date.now() - S.at < 60000) {
      S.erred = S.item;
      ask(S.item);
    }
  }, true);
  // It plays: nothing to say, and a reason shown a moment ago goes away.
  document.addEventListener('playing', function (e) {
    if (!isPlayer(e.target)) return;
    clear();
    if (S.shown && S.shown === S.item) hide();
  }, true);
  // Leaving the player: no more asking (a reason shown stays until OK).
  window.addEventListener('hashchange', function () {
    if (S.item && !/video|nowplaying/i.test(location.hash)) {
      clear();
      S.item = null;
    }
  });
})();
