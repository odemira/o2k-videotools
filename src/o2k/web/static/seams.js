/* The seam picker — the whole reason this is a window rather than a TUI.

   Two drag surfaces, one coordinate system: virtual-timeline seconds.  The overview
   timeline covers the whole session; each seam strip covers a window around one join at a
   scale where a chequered flag is recognisable.  Both produce the same thing — a cut
   region, posted to the server, which answers with what the engine actually resolved.

   A cut may span a seam, sit inside one clip, or swallow a clip whole.  All three are the
   same operation here; only the drag differs. */

(() => {
  const el = document.getElementById('session-data');
  if (!el) return;
  let data = JSON.parse(el.textContent);
  const sessionId = data.id;

  const tl = document.getElementById('timeline');
  const tlMembers = document.getElementById('tl-members');
  const tlCuts = document.getElementById('tl-cuts');
  const tlSeams = document.getElementById('tl-seams');
  const tlSel = document.getElementById('tl-sel');
  const tlCursor = document.getElementById('tl-cursor');
  const readout = document.getElementById('tl-readout');

  const pct = (t) => (data.duration > 0 ? (t / data.duration) * 100 : 0);

  /* ------------------------------------------------------------------ drawing */

  function drawMembers() {
    tlMembers.innerHTML = '';
    data.members.forEach((m, i) => {
      const d = document.createElement('div');
      d.className = 'tl-member' + (i % 2 ? ' alt' : '');
      d.style.left = pct(m.offset) + '%';
      d.style.width = Math.max(0.05, pct(m.duration)) + '%';
      d.title = `${m.name} — starts ${O2K.hmsf(m.offset)}, runs ${O2K.hms(m.duration)}`;
      if (pct(m.duration) > 4) {
        const l = document.createElement('span');
        l.className = 'lbl';
        l.textContent = m.clip !== null && m.clip !== undefined ? String(m.clip).padStart(4, '0') : m.name;
        d.appendChild(l);
      }
      tlMembers.appendChild(d);
    });
  }

  function drawSeams() {
    tlSeams.innerHTML = '';
    data.seams.forEach((s) => {
      const d = document.createElement('div');
      d.className = 'tl-seam ' + s.kind;
      d.style.left = pct(s.at) + '%';
      d.title = `${s.kind} seam at ${O2K.hmsf(s.at)} — ${s.before} → ${s.after}`;
      tlSeams.appendChild(d);
    });
  }

  function drawCuts() {
    tlCuts.innerHTML = '';
    data.cuts.forEach((c) => {
      const d = document.createElement('div');
      d.className = 'tl-cut';
      d.style.left = pct(c.start) + '%';
      d.style.width = Math.max(0.15, pct(c.duration)) + '%';
      d.title = `cut ${O2K.hmsf(c.start)} → ${O2K.hmsf(c.end)} (${O2K.hms(c.duration)})`;
      const x = document.createElement('span');
      x.className = 'x';
      x.textContent = '×';
      x.title = 'remove this cut';
      x.dataset.index = c.index;
      d.appendChild(x);
      tlCuts.appendChild(d);
    });
  }

  function spans(c) {
    /* Name what a cut actually does, in the engine's own terms. */
    const crossed = data.seams.filter((s) => s.at > c.start && s.at < c.end);
    const swallowed = data.members.filter((m) => m.offset >= c.start - 1e-6 && m.end <= c.end + 1e-6);
    const parts = [];
    if (swallowed.length) parts.push(`${swallowed.length} whole file${swallowed.length > 1 ? 's' : ''} dropped`);
    if (crossed.length) parts.push(`${crossed.length} seam${crossed.length > 1 ? 's' : ''}`);
    if (!parts.length) {
      const m = data.members.find((mm) => c.start >= mm.offset && c.start < mm.end);
      parts.push('inside ' + (m ? m.name : '?'));
    }
    return parts.join(' · ');
  }

  function drawCutTable() {
    const body = document.getElementById('cuts-body');
    const empty = document.getElementById('cuts-empty');
    body.innerHTML = '';
    document.getElementById('cut-count').textContent = data.cuts.length;
    empty.hidden = data.cuts.length > 0;
    document.getElementById('cuts-table').hidden = data.cuts.length === 0;
    data.cuts.forEach((c) => {
      const tr = document.createElement('tr');
      const cells = [
        String(c.index + 1),
        O2K.hmsf(c.start),
        O2K.hmsf(c.end),
        O2K.hms(c.duration),
        spans(c),
      ];
      cells.forEach((text, i) => {
        const td = document.createElement('td');
        td.textContent = text;
        if (i === 3) td.className = 'num';
        tr.appendChild(td);
      });
      const td = document.createElement('td');
      const b = document.createElement('button');
      b.className = 'btn ghost';
      b.textContent = 'remove';
      b.dataset.index = c.index;
      b.dataset.role = 'del';
      td.appendChild(b);
      tr.appendChild(td);
      body.appendChild(tr);
    });
  }

  function drawSnaps() {
    const ul = document.getElementById('snaps');
    ul.innerHTML = '';
    const snaps = data.plan.snaps || [];
    if (!snaps.length) {
      const li = document.createElement('li');
      li.className = 'exact';
      li.textContent = data.cuts.length
        ? 'no boundary needed moving.'
        : 'nothing to snap — every file is used whole.';
      ul.appendChild(li);
    }
    snaps.forEach((s) => {
      const li = document.createElement('li');
      li.className = s.moved ? 'moved' : 'exact';
      li.textContent = s.text;
      ul.appendChild(li);
    });
    (data.plan.notes || []).forEach((n) => {
      const li = document.createElement('li');
      li.className = n.severity === 'warning' ? 'moved' : 'exact';
      li.textContent = `${n.severity}: ${n.message}${n.where ? ' (' + n.where + ')' : ''}`;
      ul.appendChild(li);
    });
    document.getElementById('chip-planned').textContent = 'planned ' + O2K.hms(data.plan.planned_duration);
    document.getElementById('chip-bytes').textContent = O2K.bytes(data.plan.planned_bytes);
  }

  function redraw() { drawMembers(); drawSeams(); drawCuts(); drawCutTable(); drawSnaps(); }

  /* ------------------------------------------------------------------ server */

  async function push(url, opts) {
    try {
      data = await O2K.api(url, opts);
      redraw();
      const moved = (data.plan.snaps || []).filter((s) => s.moved);
      if (moved.length) O2K.toast(moved[moved.length - 1].text, 'ok');
    } catch (e) { O2K.toast(e.message, 'err'); }
  }

  const addCut = (start, end) =>
    push(`/api/session/${encodeURIComponent(sessionId)}/cuts`, {
      method: 'POST', body: JSON.stringify({ start, end }),
    });
  const delCut = (i) =>
    push(`/api/session/${encodeURIComponent(sessionId)}/cuts/${i}`, { method: 'DELETE' });
  const clearCuts = () =>
    push(`/api/session/${encodeURIComponent(sessionId)}/cuts/clear`, { method: 'POST' });

  /* ------------------------------------------------------------------ dragging */

  /** Turn a pointer event into virtual-timeline seconds over an element's width.

      With shift held, movement away from the anchor is scaled to a tenth, so a whole-session
      overview (where one pixel can be several seconds) can still be dragged to a frame. */
  function timeAt(ev, node, t0, t1, anchor) {
    const r = node.getBoundingClientRect();
    const inner = node.scrollWidth || r.width;
    const x = ev.clientX - r.left + (node.scrollLeft || 0);
    const f = Math.max(0, Math.min(1, x / inner));
    let t = t0 + f * (t1 - t0);
    if (ev.shiftKey && anchor !== null && anchor !== undefined) t = anchor + (t - anchor) * 0.1;
    return Math.max(t0, Math.min(t1, t));
  }

  function draggable(node, t0fn, t1fn, selNode, onCommit, onMove) {
    let anchor = null;
    node.addEventListener('pointerdown', (ev) => {
      if (ev.button !== 0 || ev.target.closest('.x, button')) return;
      anchor = timeAt(ev, node, t0fn(), t1fn(), null);
      node.setPointerCapture(ev.pointerId);
      ev.preventDefault();
    });
    node.addEventListener('pointermove', (ev) => {
      const t = timeAt(ev, node, t0fn(), t1fn(), anchor);
      if (onMove) onMove(t, anchor);
      if (anchor === null) return;
      const a = Math.min(anchor, t), b = Math.max(anchor, t);
      const t0 = t0fn(), t1 = t1fn(), span = t1 - t0;
      selNode.hidden = false;
      selNode.style.left = (((a - t0) / span) * 100) + '%';
      selNode.style.width = (((b - a) / span) * 100) + '%';
    });
    const finish = (ev) => {
      if (anchor === null) return;
      const t = timeAt(ev, node, t0fn(), t1fn(), anchor);
      const a = Math.min(anchor, t), b = Math.max(anchor, t);
      anchor = null;
      selNode.hidden = true;
      // A click is not a drag: below a quarter second it was a mis-click, not a cut.
      if (b - a >= 0.25) onCommit(a, b);
    };
    node.addEventListener('pointerup', finish);
    node.addEventListener('pointercancel', () => { anchor = null; selNode.hidden = true; });
  }

  draggable(tl, () => 0, () => data.duration, tlSel, addCut, (t) => {
    tlCursor.hidden = false;
    tlCursor.style.left = pct(t) + '%';
    const m = data.members.find((mm) => t >= mm.offset && t < mm.end);
    readout.textContent =
      `${O2K.hmsf(t)}  (${t.toFixed(3)}s)` + (m ? `   in ${m.name} at +${(t - m.offset).toFixed(3)}s` : '');
  });
  tl.addEventListener('pointerleave', () => { tlCursor.hidden = true; });

  tlCuts.addEventListener('click', (ev) => {
    const x = ev.target.closest('.x');
    if (x) delCut(Number(x.dataset.index));
  });
  document.getElementById('cuts-body').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-role=del]');
    if (b) delCut(Number(b.dataset.index));
  });
  document.getElementById('btn-clear').addEventListener('click', clearCuts);

  /* ------------------------------------------------------------------ seam strips */

  const loaded = new Set();

  async function openSeam(li) {
    const idx = Number(li.dataset.index);
    const body = li.querySelector('.seam-body');
    const head = li.querySelector('.seam-head');
    const open = body.hidden;
    body.hidden = !open;
    head.setAttribute('aria-expanded', String(open));
    head.querySelector('.expand').textContent = open ? '▾' : '▸';
    if (!open || loaded.has(idx)) return;
    loaded.add(idx);
    const strip = li.querySelector('.strip');
    strip.innerHTML = '<div class="placeholder">loading frames…</div>';
    let s;
    try {
      s = await O2K.api(`/api/session/${encodeURIComponent(sessionId)}/seam/${idx}`);
    } catch (e) {
      strip.innerHTML = '';
      const p = document.createElement('div');
      p.className = 'placeholder red';
      p.textContent = 'could not load frames: ' + e.message;
      strip.appendChild(p);
      loaded.delete(idx);
      return;
    }
    renderStrip(strip, li, s);
  }

  function renderStrip(strip, li, s) {
    strip.innerHTML = '';
    strip.dataset.start = s.start;
    strip.dataset.end = s.end;
    strip.dataset.at = s.at;

    if (s.frames.length) {
      s.frames.forEach((f) => {
        const d = document.createElement('div');
        d.className = 'frame' + (f.virtual_time >= s.at ? ' past-seam' : '');
        const img = document.createElement('img');
        img.src = f.url;
        img.alt = `${f.member_name} at +${f.member_local_time.toFixed(2)}s`;
        img.loading = 'lazy';
        img.draggable = false;
        if (f.width) img.width = f.width;
        if (f.height) img.height = f.height;
        const t = document.createElement('span');
        t.className = 't';
        t.textContent = O2K.hmsf(f.virtual_time);
        d.title = `${f.member_name}  +${f.member_local_time.toFixed(3)}s   ·   timeline ${f.virtual_time.toFixed(3)}s` +
                  (f.source === 'proxy' ? '   (from the .LRV proxy)' : '');
        d.appendChild(img);
        d.appendChild(t);
        strip.appendChild(d);
      });
    } else {
      const p = document.createElement('div');
      p.className = 'placeholder amber';
      p.textContent = (s.message || 'no frames') + ' — the ruler below is still live: drag it to cut.';
      strip.appendChild(p);
      const ruler = document.createElement('div');
      ruler.className = 'ruler';
      for (let i = 0; i <= 8; i++) {
        const sp = document.createElement('span');
        sp.style.left = (i / 8 * 100) + '%';
        sp.textContent = (s.start + (i / 8) * (s.end - s.start)).toFixed(1) + 's';
        ruler.appendChild(sp);
      }
      strip.appendChild(ruler);
    }

    const line = document.createElement('div');
    line.className = 'seamline';
    const span = s.end - s.start;
    line.style.left = span > 0 ? (((s.at - s.start) / span) * 100) + '%' : '50%';
    strip.appendChild(line);

    const sel = document.createElement('div');
    sel.className = 'strip-sel';
    sel.hidden = true;
    strip.appendChild(sel);

    // The engine's own caveats about this strip -- a clamped window, sparse keyframes,
    // a proxy it refused -- shown next to the frames they apply to.
    const notes = li.querySelector('.strip-notes');
    notes.innerHTML = '';
    (s.warnings || []).forEach((w) => {
      const d = document.createElement('div');
      d.className = 'amber';
      d.textContent = w;
      notes.appendChild(d);
    });
    if (s.frames.length) {
      const d = document.createElement('div');
      d.className = 'dim';
      d.textContent =
        `${s.frames.length} frames every ${s.cadence}s · ` +
        `${s.cached} tile(s) from cache, ${s.rendered} extracted in ${s.elapsed}s` +
        (s.clamped ? ' · window clamped to the timeline' : '');
      notes.appendChild(d);
    }

    const out = li.querySelector('.strip-readout');
    draggable(
      strip,
      () => Number(strip.dataset.start),
      () => Number(strip.dataset.end),
      sel,
      (a, b) => addCut(a, b),
      (t) => {
        const m = data.members.find((mm) => t >= mm.offset && t < mm.end);
        out.textContent =
          `${O2K.hmsf(t)}  (${t.toFixed(3)}s)` +
          (m ? `   ${m.name} +${(t - m.offset).toFixed(3)}s` : '') +
          `   ·   seam at ${Number(strip.dataset.at).toFixed(3)}s`;
      }
    );
  }

  document.getElementById('seamlist').addEventListener('click', (ev) => {
    const head = ev.target.closest('.seam-head');
    if (head) { openSeam(head.closest('.seam')); return; }
    const sw = ev.target.closest('.act-swallow, .act-swallow-after');
    if (sw) {
      const idx = Number(sw.dataset.index);
      const m = sw.classList.contains('act-swallow') ? data.members[idx - 1] : data.members[idx];
      if (m) addCut(m.offset, m.end);
    }
  });

  /* ------------------------------------------------------------------ keyboard */

  const seamNodes = Array.from(document.querySelectorAll('.seam'));
  let target = 0;
  let markIn = null;

  function gotoSeam(i) {
    if (!seamNodes.length) return;
    target = Math.max(0, Math.min(seamNodes.length - 1, i));
    seamNodes.forEach((n, k) => n.classList.toggle('target', k === target));
    seamNodes[target].scrollIntoView({ block: 'center' });
  }

  O2K.keys({
    n: () => gotoSeam(target + 1),
    p: () => gotoSeam(target - 1),
    ' ': () => { const n = seamNodes[target]; if (n) openSeam(n); },
    '[': () => {
      const n = seamNodes[target];
      if (!n) return;
      markIn = Number(n.dataset.at);
      O2K.toast(`cut in at ${markIn.toFixed(3)}s — press ] at the out point`, 'ok');
    },
    ']': () => {
      const n = seamNodes[target];
      if (!n) return;
      const out = Number(n.dataset.at);
      if (markIn === null) { O2K.toast('press [ first to set the cut in point', 'err'); return; }
      addCut(Math.min(markIn, out), Math.max(markIn, out));
      markIn = null;
    },
    x: clearCuts,
    R: () => { location.href = `/session/${encodeURIComponent(sessionId)}/render`; },
    Escape: () => { markIn = null; },
  });

  /* Warm every seam in the background the moment this session is opened: by the time the
     user expands the second seam, its frames are already extracted. */
  function prewarm() {
    const bar = document.getElementById('prewarm');
    if (!seamNodes.length || !bar) return;
    O2K.api(`/api/session/${encodeURIComponent(sessionId)}/prewarm`, { method: 'POST' })
      .then(function step(s) {
        bar.textContent = s.running
          ? `warming seam thumbnails… ${s.done}/${s.total} (${s.cached} cached, ${s.rendered} extracted)`
          : (s.error || (s.finished ? `${s.total} seam(s) ready` : s.message || ''));
        bar.hidden = !bar.textContent;
        if (!s.running) return;
        setTimeout(() => {
          O2K.api(`/api/session/${encodeURIComponent(sessionId)}/prewarm`).then(step).catch(() => {});
        }, 700);
      })
      .catch(() => {});
  }

  redraw();
  if (seamNodes.length) gotoSeam(0);
  prewarm();
})();
