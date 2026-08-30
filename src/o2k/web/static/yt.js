/* The YouTube landing screen: open a video, set the destination.

   Opening goes through /api/yt/meta rather than navigating straight to the video page, so
   a cold fetch (measured 6.27 s, against 0.000 s warm) shows that it is working and a bad
   URL comes back as the engine's own message instead of a broken page. */

(() => {
  const url = document.getElementById('yt-url');
  if (!url) return;
  const open = document.getElementById('btn-open');
  const refresh = document.getElementById('btn-refresh');
  const dest = document.getElementById('yt-dest');
  const destBtn = document.getElementById('btn-dest');
  const errBox = document.getElementById('yt-open-error');

  function fail(message) {
    errBox.innerHTML = '';
    const box = document.createElement('div');
    box.className = 'callout red';
    const head = document.createElement('b');
    head.textContent = 'could not open that video';
    const pre = document.createElement('pre');
    pre.textContent = message;
    box.appendChild(head);
    box.appendChild(pre);
    errBox.appendChild(box);
  }

  async function go(force) {
    const value = url.value.trim();
    if (!value) { url.focus(); return; }
    errBox.innerHTML = '';
    open.disabled = refresh.disabled = true;
    open.textContent = force ? 'refetching…' : 'reading…';
    try {
      const r = await O2K.api('/api/yt/meta', {
        method: 'POST',
        body: JSON.stringify({ url: value, refresh: !!force }),
      });
      location.href = '/youtube/' + encodeURIComponent(r.video.video_id);
    } catch (e) {
      fail(e.message);
      open.disabled = refresh.disabled = false;
      open.innerHTML = '<kbd>enter</kbd> open';
    }
  }

  async function saveDest() {
    try {
      const r = await O2K.api('/api/yt/dest', {
        method: 'POST',
        body: JSON.stringify({ dest: dest.value.trim() }),
      });
      dest.value = r.dest;
      O2K.toast('downloads will land in ' + r.dest, 'ok');
    } catch (e) {
      O2K.toast(e.message, 'err');
    }
  }

  open.addEventListener('click', () => go(false));
  refresh.addEventListener('click', () => go(true));
  destBtn.addEventListener('click', saveDest);
  url.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); go(false); }
  });
  dest.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); saveDest(); }
  });

  O2K.keys({
    Enter: () => go(false),
    R: () => go(true),
    d: () => saveDest(),
    '/': () => { url.focus(); url.select(); },
  });
})();
