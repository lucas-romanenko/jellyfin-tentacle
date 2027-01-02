// The way back to watching when these pages were opened from the Tentacle
// app (web app plan, his iPhone round): the web app's Settings opens
// /settings/?back=<where the app was>. A home-screen web app has no browser
// Back, so the top bar gets a "Tentacle" button (top left, always visible)
// and, on a touch screen, a swipe in from the left edge does the same.
// Opened any other way, nothing shows.
(function () {
  var KEY = 'tentacle-app-back';

  // Only a path on this address, never the settings pages themselves.
  function safe(p) {
    if (typeof p !== 'string' || p.charAt(0) !== '/' || p.charAt(1) === '/' || p.charAt(1) === '\\') return null;
    if (p === '/settings' || p.indexOf('/settings/') === 0) return null;
    return p;
  }

  var back = null;
  try {
    var q = new URLSearchParams(location.search);
    if (q.has('back')) {
      back = safe(q.get('back'));
      if (back) sessionStorage.setItem(KEY, back);
      // Tidy the address (the hash, the page, stays).
      q.delete('back');
      var rest = q.toString();
      history.replaceState(history.state, '', location.pathname + (rest ? '?' + rest : '') + location.hash);
    } else {
      back = safe(sessionStorage.getItem(KEY));
    }
  } catch (e) { back = null; }
  if (!back) return;

  function goBack() { location.assign(back); }
  window.tentacleBackToApp = goBack;

  function addButton() {
    var bar = document.querySelector('.topbar');
    if (!bar || document.getElementById('back-to-app')) return;
    var b = document.createElement('button');
    b.id = 'back-to-app';
    b.className = 'back-to-app';
    b.type = 'button';
    b.setAttribute('aria-label', 'Back to Tentacle');
    b.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg><span>Tentacle</span>';
    b.addEventListener('click', goBack);
    bar.insertBefore(b, bar.firstChild);
    document.body.classList.add('from-app');
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', addButton);
  else addButton();

  // Swipe in from the left edge (touch only): back to the app. Not while the
  // menu drawer is open (its own swipe/tap closes it).
  var sx = 0, sy = 0, tracking = false;
  document.addEventListener('touchstart', function (e) {
    var t = e.touches[0];
    tracking = e.touches.length === 1 && t.clientX <= 24 &&
      !(document.querySelector('.sidebar.open'));
    if (tracking) { sx = t.clientX; sy = t.clientY; }
  }, { passive: true });
  document.addEventListener('touchend', function (e) {
    if (!tracking) return;
    tracking = false;
    var t = e.changedTouches[0];
    var dx = t.clientX - sx, dy = Math.abs(t.clientY - sy);
    if (dx > 80 && dy < dx * 0.6) goBack();
  }, { passive: true });
  document.addEventListener('touchcancel', function () { tracking = false; }, { passive: true });
})();
