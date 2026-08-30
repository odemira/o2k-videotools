/* Shared helpers and the global key map.  No framework, no build step: WSL's Node is v12
   and there is nothing here that needs one. */

const O2K = (() => {
  const toasts = document.getElementById('toasts');

  function toast(msg, kind) {
    if (!toasts) return;
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = msg;
    toasts.appendChild(el);
    setTimeout(() => el.remove(), kind === 'err' ? 9000 : 4000);
  }

  async function api(url, opts) {
    const res = await fetch(url, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts));
    let body = null;
    try { body = await res.json(); } catch (e) { body = null; }
    if (!res.ok) {
      const err = new Error((body && (body.detail || body.message)) || res.statusText);
      err.status = res.status;
      err.body = body;
      throw err;
    }
    return body;
  }

  const pad = (n, w) => String(n).padStart(w, '0');

  function hms(s) {
    if (s === null || s === undefined || !isFinite(s)) return '--:--:--';
    s = Math.max(0, s);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), q = Math.floor(s % 60);
    return `${h}:${pad(m, 2)}:${pad(q, 2)}`;
  }

  function hmsf(s) {
    if (s === null || s === undefined || !isFinite(s)) return '--:--:--.---';
    s = Math.max(0, s);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), q = s % 60;
    return `${h}:${pad(m, 2)}:${q.toFixed(3).padStart(6, '0')}`;
  }

  function bytes(n) {
    if (n === null || n === undefined) return '-';
    const u = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    n = Number(n);
    while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return i === 0 ? `${Math.round(n)} B` : `${n.toFixed(1)} ${u[i]}`;
  }

  /* The job progress socket, shared by the render screen and the YouTube download
     screen.  Both server-render their current state first, so this only has to keep the
     page true -- and to keep saying something useful for the next thirty minutes.

     It opens with a full snapshot (a page reloaded halfway through must redraw before
     the next sample arrives), reconnects with backoff, and reports its own connection
     state, because a job that is still running must never look dead. */
  function jobSocket(jobId, opts) {
    let sock = null, backoff = 500, finished = false;
    const say = opts.onState || function () {};

    function connect() {
      if (finished) return;
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      sock = new WebSocket(`${proto}://${location.host}/ws/job/${encodeURIComponent(jobId)}`);
      sock.onopen = () => { backoff = 500; say('live', 'green'); };
      sock.onmessage = (ev) => {
        let msg;
        try { msg = JSON.parse(ev.data); } catch (e) { return; }
        opts.onMessage(msg);
        if (msg.type === 'done') { finished = true; say('finished', 'dim'); }
      };
      sock.onclose = () => {
        if (finished) return;
        say('reconnecting…', 'amber');
        setTimeout(connect, backoff);
        backoff = Math.min(8000, backoff * 2);
      };
      sock.onerror = () => { try { sock.close(); } catch (e) {} };
    }

    connect();
    return {
      isOpen: () => !!sock && sock.readyState === WebSocket.OPEN,
      isFinished: () => finished,
      close: () => { finished = true; try { sock.close(); } catch (e) {} },
    };
  }

  /** True when a keystroke belongs to a text field rather than to the app. */
  function typing(e) {
    const t = e.target;
    return t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
  }

  const handlers = [];
  function keys(map) { handlers.push(map); }

  document.addEventListener('keydown', (e) => {
    if (typing(e) || e.metaKey || e.ctrlKey || e.altKey) return;
    for (let i = handlers.length - 1; i >= 0; i--) {
      const fn = handlers[i][e.key];
      if (fn) { const used = fn(e); if (used !== false) { e.preventDefault(); return; } }
    }
    if (e.key === '1') { location.href = '/'; e.preventDefault(); }
    else if (e.key === '2') { location.href = '/sessions'; e.preventDefault(); }
    else if (e.key === '4') { location.href = '/youtube'; e.preventDefault(); }
    else if (e.key === '?') { document.getElementById('keybar').scrollIntoView(); e.preventDefault(); }
  });

  return { toast, api, hms, hmsf, bytes, keys, typing, jobSocket };
})();
