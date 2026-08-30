/* Live download progress.

   The same socket, the same `jobs.Progress` model and the same redraw-on-reload contract
   as the render screen -- `youtube.DownloadJob` normalises yt-dlp's own progress lines
   and the ffmpeg `-progress` blocks a section download emits into that one type.

   What differs is the ending.  A render's result is one file per unit; a download's is a
   file per unit *plus* what the section actually delivered, which is never exactly what
   was asked for, and which is the number the user has to see. */

(() => {
  const panel = document.getElementById('job');
  if (!panel) return;
  const jobId = panel.dataset.job;
  let snap = JSON.parse(document.getElementById('job-data').textContent);

  const $ = (id) => document.getElementById(id);
  const bar = $('job-bar'), pctEl = $('job-pct'), stateEl = $('job-state');
  const logEl = $('job-log'), wsEl = $('j-ws'), cancel = $('btn-cancel');
  let ticking = null, sock = null;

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

  function line(parent, cls, text) {
    const el = document.createElement('div');
    if (cls) el.className = cls;
    el.textContent = text;
    parent.appendChild(el);
    return el;
  }

  /* Invariant 22, made concrete for the file that was actually written.  Every figure
     here was measured from the delivered file, not predicted. */
  function paintSection(box, s) {
    const d = document.createElement('div');
    d.className = 'callout amber padbox';
    const b = document.createElement('b');
    b.textContent = 'what this section actually contains';
    d.appendChild(b);
    line(d, 'mono-line', s.describe);
    line(d, 'dim',
      'asked ' + s.requested_duration.toFixed(3) + 's; got ' + s.delivered_duration.toFixed(3)
      + 's starting ' + s.head_pad.toFixed(3) + 's early, at ' + O2K.hmsf(s.actual_start)
      + ' in the source timeline.');
    line(d, 'dim',
      'The moment you asked for sits ' + s.local_offset_of_request.toFixed(3)
      + 's into the file. The first video frame is at ' + O2K.hmsf(s.actual_video_start)
      + ' (' + s.video_first_pts.toFixed(3) + 's into the file) — audio and video seek '
      + 'independently, so those two are not the same number.');
    line(d, 'dim',
      'The head padding is the demuxer seeking back to a keyframe. The tail is accurate.');
    box.appendChild(d);
  }

  function paintTrim(box, t) {
    const d = document.createElement('div');
    d.className = 'callout ' + (t.applied ? '' : 'amber');
    const b = document.createElement('b');
    b.textContent = t.applied ? 'trimmed' : 'not trimmed';
    d.appendChild(b);
    line(d, 'dim', t.message);
    if (t.applied) {
      line(d, 'mono-line',
        'asked ' + O2K.hmsf(t.requested_start) + ' → cut at ' + O2K.hmsf(t.resolved_start)
        + '  (' + (t.overshoot >= 0 ? '+' : '') + t.overshoot.toFixed(3) + 's, limit '
        + t.max_overshoot.toFixed(3) + 's)');
    }
    box.appendChild(d);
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
    const b = document.createElement('b');
    b.textContent = r.status;
    head.appendChild(b);
    head.appendChild(document.createTextNode(' after ' + O2K.hms(r.elapsed)));
    box.appendChild(head);

    r.units.forEach((u) => {
      const wrap = document.createElement('div');
      wrap.className = 'unitbox';
      const ul = document.createElement('ul');
      ul.className = 'tree';
      if (u.outputs.length) {
        u.outputs.forEach((o, i) => {
          const li = document.createElement('li');
          const glyph = document.createElement('span');
          glyph.className = 'glyph';
          glyph.textContent = (i === u.outputs.length - 1 ? '└─ ' : '├─ ');
          li.appendChild(glyph);
          const status = document.createElement('span');
          status.className = u.published ? 'green' : (u.status === 'cancelled' ? 'amber' : 'red');
          status.textContent = u.status + ' ';
          li.appendChild(status);
          const path = document.createElement('span');
          path.className = 'path';
          path.textContent = o.path;
          li.appendChild(path);
          const meta = document.createElement('span');
          meta.className = 'dim';
          meta.textContent = '  ' + O2K.hms(u.duration) + '  ' + O2K.bytes(o.size);
          li.appendChild(meta);
          ul.appendChild(li);
        });
      } else {
        const li = document.createElement('li');
        const status = document.createElement('span');
        status.className = u.status === 'cancelled' ? 'amber' : 'red';
        status.textContent = '[' + (u.unit + 1) + '] ' + u.status + ' ';
        li.appendChild(status);
        li.appendChild(document.createTextNode(u.message || 'no file was written'));
        ul.appendChild(li);
      }
      wrap.appendChild(ul);
      if (u.message && u.outputs.length) line(wrap, 'dim', u.message);
      if (u.section) paintSection(wrap, u.section);
      if (u.trim) paintTrim(wrap, u.trim);
      (u.verification || []).forEach((v) => line(wrap, 'dim', 'verified: ' + v));
      box.appendChild(wrap);
    });

    /* A cancel here is a tree kill, not a graceful stop. What survives is yt-dlp's own
       .part resume file, and it is named rather than described. */
    if (r.partials && r.partials.length) {
      const d = document.createElement('div');
      d.className = 'callout amber';
      const b2 = document.createElement('b');
      b2.textContent = 'partial data kept — this is the resume point, not garbage';
      d.appendChild(b2);
      const l = document.createElement('ul');
      r.partials.forEach((p) => {
        const li = document.createElement('li');
        li.className = 'path';
        li.textContent = p.path + '  (' + O2K.bytes(p.size) + ')';
        l.appendChild(li);
      });
      d.appendChild(l);
      line(d, 'dim',
        'Re-running the same selection continues from here rather than starting over. '
        + 'Nothing deletes these except a later run of the same job.');
      box.appendChild(d);
    } else if (snap.state === 'cancelled') {
      const d = document.createElement('div');
      d.className = 'callout amber';
      d.textContent = 'cancelled before any .part file was written — nothing is left behind.';
      box.appendChild(d);
    }

    (r.messages || []).forEach((m) => {
      const d = document.createElement('div');
      d.className = 'callout';
      d.textContent = m;
      box.appendChild(d);
    });

    if (r.stderr_tail && r.stderr_tail.length) {
      const pre = document.createElement('pre');
      pre.className = 'log';
      pre.textContent = r.stderr_tail.join('\n');
      box.appendChild(pre);
    }
  }

  function onMessage(msg) {
    if (msg.type === 'log') {
      logEl.textContent += (logEl.textContent ? '\n' : '') + msg.line;
      logEl.scrollTop = logEl.scrollHeight;
      return;
    }
    if (msg.type === 'tick') { snap.elapsed = msg.elapsed; $('j-elapsed').textContent = O2K.hms(msg.elapsed); return; }
    if (msg.type === 'error') { wsEl.textContent = msg.message; wsEl.className = 'red'; return; }
    paint(msg);
  }

  function say(text, cls) { wsEl.textContent = text; wsEl.className = cls; }

  /* Even with a dead socket the clock keeps moving and the snapshot is re-fetched: a
     download that is still running must never look stalled. */
  ticking = setInterval(async () => {
    if (!snap.active) { clearInterval(ticking); return; }
    snap.elapsed += 1;
    $('j-elapsed').textContent = O2K.hms(snap.elapsed);
    if (!sock || !sock.isOpen()) {
      try { paint(await O2K.api('/api/job/' + encodeURIComponent(jobId))); } catch (e) {}
    }
  }, 1000);

  cancel.addEventListener('click', async () => {
    cancel.disabled = true;
    cancel.textContent = 'cancelling…';
    try {
      paint(await O2K.api('/api/job/' + encodeURIComponent(jobId) + '/cancel', { method: 'POST' }));
      O2K.toast('killing the yt-dlp process tree — about a second; the .part file is kept', 'ok');
    } catch (e) {
      O2K.toast('cancel failed: ' + e.message, 'err');
      cancel.disabled = false;
    }
  });

  O2K.keys({
    c: () => { if (!cancel.disabled) cancel.click(); },
    l: () => logEl.scrollIntoView(),
  });

  paint(snap);
  sock = O2K.jobSocket(jobId, { onMessage, onState: say });
})();
