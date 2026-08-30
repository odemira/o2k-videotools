/* Sources screen: kick a scan and poll its phase-level progress. */

(() => {
  const btn = document.getElementById('btn-scan');
  const root = document.getElementById('root');
  const wrap = document.getElementById('scan-progress');
  const bar = document.getElementById('scan-bar');
  const msg = document.getElementById('scan-msg');
  let polling = null;

  async function poll() {
    try {
      const s = await O2K.api('/api/scan');
      if (bar) bar.style.width = s.percent + '%';
      if (msg) msg.textContent = `${s.phase} · ${s.message} · ${s.elapsed.toFixed(1)}s`;
      if (s.status !== 'running') {
        clearInterval(polling); polling = null;
        if (s.status === 'error') { O2K.toast('scan failed: ' + s.error, 'err'); }
        // Reload so every panel (skips, folders, counts) redraws from the server.
        location.reload();
      }
    } catch (e) {
      clearInterval(polling); polling = null;
      O2K.toast('lost the server: ' + e.message, 'err');
    }
  }

  function start() {
    if (polling) return;
    if (btn) btn.disabled = true;
    if (wrap) wrap.hidden = false;
    O2K.api('/api/scan', { method: 'POST', body: JSON.stringify({ root: root ? root.value : null }) })
      .then(() => { polling = setInterval(poll, 400); })
      .catch((e) => { O2K.toast('could not start scan: ' + e.message, 'err'); if (btn) btn.disabled = false; });
  }

  if (btn) btn.addEventListener('click', start);
  if (document.getElementById('scan-panel').dataset.status === 'running') {
    polling = setInterval(poll, 400);
  }

  const cards = document.getElementById('btn-cards');
  if (cards) cards.addEventListener('click', () => {
    O2K.api('/api/cards/refresh', { method: 'POST' })
      .then((r) => { r.cards.length ? location.reload() : O2K.toast('no card found', 'err'); })
      .catch((e) => O2K.toast(e.message, 'err'));
  });

  O2K.keys({
    r: start,
    c: () => cards && cards.click(),
    Enter: () => { location.href = '/sessions'; },
  });
})();
