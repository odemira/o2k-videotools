/* Live render progress.

   The page is already correct when it loads -- the server rendered the current state --
   so this only has to keep it that way, and to keep saying something useful for the next
   thirty minutes.  The socket opens with a full snapshot for exactly that reason: a
   reload halfway through must redraw everything before the next sample arrives.

   If the socket drops, it reconnects with backoff and falls back to polling, because a
   render that is still running must never look dead. */

(() => {
  const panel = document.getElementById('job');
  if (!panel) return;
  const jobId = panel.dataset.job;
  let snap = JSON.parse(document.getElementById('job-data').textContent);

  const $ = (id) => document.getElementById(id);
  const bar = $('job-bar'), pctEl = $('job-pct'), stateEl = $('job-state');
  const logEl = $('job-log'), wsEl = $('j-ws'), cancel = $('btn-cancel');
  let ticking = null, sock = null, backoff = 500, closed = false;

  function paint(s) {
    snap = Object.assign(snap, s);
    const p = snap.progress || {};
    bar.style.width = (p.percent || 0) + '%';
    pctEl.textContent = (p.percent || 0).toFixed(1) + '%';
    stateEl.textContent = snap.state;
    stateEl.dataset.state = snap.state;
    $('j-elapsed').textContent = O2K.hms(snap.elapsed);
    $('j-eta').textContent = p.eta === null || p.eta === undefined ? '—' : O2K.hms(p.eta);
    $('j-speed').textContent = p.speed ? p.speed.toFixed(2) + '×' : '—';
    $('j-fps').textContent = p.fps ? p.fps.toFixed(0) : '—';
    $('j-size').textContent = p.done_bytes || p.total_size ? O2K.bytes((p.done_bytes || 0) + (p.total_size || 0)) : '—';
    $('j-pos').textContent = p.out_time ? O2K.hms(p.out_time) : '—';
    $('j-unit').textContent = p.unit_count ? `${p.unit + 1} / ${p.unit_count}` : '—';
    cancel.disabled = !snap.active;
    if (snap.log) {
      logEl.textContent = snap.log.join('\n');
      logEl.scrollTop = logEl.scrollHeight;
    }
    if (snap.result || snap.error) paintResult();
  }

  function paintResult() {
    const box = $('job-result');
    box.innerHTML = '';
    if (snap.error) {
      const d = document.createElement('div');
      d.className = 'callout red';
      d.textContent = snap.error;
      box.appendChild(d);
    }
    const r = snap.result;
    if (!r) return;
    const head = document.createElement('div');
    head.className = 'callout ' + (r.ok ? '' : (snap.state === 'cancelled' ? 'amber' : 'red'));
    head.innerHTML = '<b>' + r.status + '</b> after ' + O2K.hms(r.elapsed);
    box.appendChild(head);

    const ul = document.createElement('ul');
    ul.className = 'tree';
    r.units.forEach((u) => {
      const li = document.createElement('li');
      const cls = u.published ? 'green' : (u.status === 'cancelled' ? 'amber' : 'red');
      li.innerHTML =
        '<span class="glyph">├─</span> <span class="' + cls + '">' + u.status + '</span> ';
      const path = document.createElement('span');
      path.className = 'path';
      // A cancel leaves a valid, shorter file under its .partial name.  Say which file,
      // where it is, and how big -- never "cancelled" on its own.
      path.textContent = u.published ? u.output : u.partial;
      li.appendChild(path);
      const meta = document.createElement('span');
      meta.className = 'dim';
      meta.textContent = `  ${O2K.hms(u.duration)}  ${O2K.bytes(u.size)}` + (u.message ? '  — ' + u.message : '');
      li.appendChild(meta);
      ul.appendChild(li);
    });
    box.appendChild(ul);

    if (r.kept_partials && r.kept_partials.length) {
      const d = document.createElement('div');
      d.className = 'callout amber';
      d.innerHTML = '<b>partial files kept</b> — they are evidence, not garbage:';
      const l = document.createElement('ul');
      r.kept_partials.forEach((p) => { const li = document.createElement('li'); li.className = 'path'; li.textContent = p; l.appendChild(li); });
      d.appendChild(l);
      box.appendChild(d);
    }
    if (r.stderr_tail && r.stderr_tail.length) {
      const pre = document.createElement('pre');
      pre.className = 'log';
      pre.textContent = r.stderr_tail.join('\n');
      box.appendChild(pre);
    }
  }

  function connect() {
    if (closed) return;
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    sock = new WebSocket(`${proto}://${location.host}/ws/job/${encodeURIComponent(jobId)}`);
    sock.onopen = () => { backoff = 500; wsEl.textContent = 'live'; wsEl.className = 'green'; };
    sock.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'log') {
        logEl.textContent += (logEl.textContent ? '\n' : '') + msg.line;
        logEl.scrollTop = logEl.scrollHeight;
        return;
      }
      if (msg.type === 'tick') { snap.elapsed = msg.elapsed; $('j-elapsed').textContent = O2K.hms(msg.elapsed); return; }
      if (msg.type === 'error') { wsEl.textContent = msg.message; wsEl.className = 'red'; return; }
      paint(msg);
      if (msg.type === 'done') { closed = true; wsEl.textContent = 'finished'; wsEl.className = 'dim'; }
    };
    sock.onclose = () => {
      if (closed) return;
      wsEl.textContent = 'reconnecting…';
      wsEl.className = 'amber';
      setTimeout(connect, backoff);
      backoff = Math.min(8000, backoff * 2);
    };
    sock.onerror = () => { try { sock.close(); } catch (e) {} };
  }

  /* Belt and braces: even with a dead socket the elapsed clock keeps moving and the
     snapshot is re-fetched, so a long render never looks stalled when it is not. */
  ticking = setInterval(async () => {
    if (!snap.active) { clearInterval(ticking); return; }
    snap.elapsed += 1;
    $('j-elapsed').textContent = O2K.hms(snap.elapsed);
    if (!sock || sock.readyState !== WebSocket.OPEN) {
      try { paint(await O2K.api('/api/job/' + encodeURIComponent(jobId))); } catch (e) {}
    }
  }, 1000);

  cancel.addEventListener('click', async () => {
    cancel.disabled = true;
    cancel.textContent = 'cancelling…';
    try {
      paint(await O2K.api('/api/job/' + encodeURIComponent(jobId) + '/cancel', { method: 'POST' }));
      O2K.toast('asked ffmpeg to finalise — the partial file stays valid', 'ok');
    } catch (e) { O2K.toast('cancel failed: ' + e.message, 'err'); cancel.disabled = false; }
  });

  O2K.keys({
    c: () => { if (!cancel.disabled) cancel.click(); },
    l: () => logEl.scrollIntoView(),
  });

  paint(snap);
  connect();
})();
