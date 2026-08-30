/* Sessions screen: split and join, each one action.

   Nothing here guesses.  A split needs a boundary the user picked; a join needs two
   sessions the user picked.  When the engine refuses a join it hands back its own
   Compatibility resolutions, and those are what the dialog shows -- the UI invents none. */

(() => {
  const list = document.getElementById('sessions');
  if (!list) return;
  const rows = Array.from(list.querySelectorAll('.session'));
  let cursor = 0;

  function focus(i) {
    if (!rows.length) return;
    cursor = Math.max(0, Math.min(rows.length - 1, i));
    rows.forEach((r, n) => r.classList.toggle('cursor', n === cursor));
    rows[cursor].scrollIntoView({ block: 'nearest' });
    rows[cursor].focus({ preventScroll: true });
  }

  async function split(id, at) {
    try {
      await O2K.api(`/api/sessions/${encodeURIComponent(id)}/split`, {
        method: 'POST', body: JSON.stringify({ at: at }),
      });
      location.reload();
    } catch (e) { O2K.toast('split refused: ' + e.message, 'err'); }
  }

  async function join(first, second, force) {
    try {
      await O2K.api('/api/sessions/join', {
        method: 'POST',
        body: JSON.stringify({ first, second, allow_incompatible: !!force }),
      });
      location.reload();
    } catch (e) {
      if (e.status === 409 && e.body && e.body.incompatible) { showJoinBox(e.body, first, second); }
      else { O2K.toast('join refused: ' + e.message, 'err'); }
    }
  }

  function showJoinBox(body, first, second) {
    const box = document.getElementById('joinbox');
    const el = document.getElementById('joinbox-body');
    el.innerHTML = '';
    const p = document.createElement('p');
    p.textContent = body.message;
    el.appendChild(p);
    if (body.reasons && body.reasons.length) {
      const ul = document.createElement('ul');
      body.reasons.forEach((r) => { const li = document.createElement('li'); li.textContent = r; ul.appendChild(li); });
      el.appendChild(ul);
    }
    if (body.resolutions && body.resolutions.length) {
      const h = document.createElement('p');
      h.className = 'dim';
      h.textContent = 'the engine suggests:';
      el.appendChild(h);
      const ul = document.createElement('ul');
      body.resolutions.forEach((r) => {
        const li = document.createElement('li');
        li.className = r.lossy ? 'amber' : '';
        li.textContent = `${r.label} — ${r.detail} (${r.cost})`;
        ul.appendChild(li);
      });
      el.appendChild(ul);
    }
    document.getElementById('joinbox-force').onclick = () => { box.close(); join(first, second, true); };
    box.showModal();
  }

  document.getElementById('joinbox-cancel')?.addEventListener('click', () => {
    document.getElementById('joinbox').close();
  });

  list.addEventListener('click', (e) => {
    const sp = e.target.closest('.splitpoint');
    if (sp) { split(sp.dataset.session, Number(sp.dataset.at)); return; }
    const j = e.target.closest('.act-join');
    if (j && !j.disabled) { join(j.dataset.first, j.dataset.second, false); return; }
    const s = e.target.closest('.act-split');
    if (s && !s.disabled) { armSplit(s.dataset.session); return; }
    const row = e.target.closest('.session');
    if (row) focus(rows.indexOf(row));
  });

  /* "split…" arms the boundary markers rather than picking one: the tool must never
     choose a session boundary on the user's behalf. */
  function armSplit(id) {
    const row = document.getElementById('s-' + id);
    if (!row) return;
    const points = Array.from(row.querySelectorAll('.splitpoint'));
    points.forEach((p) => p.classList.add('armed'));
    O2K.toast('pick a boundary (┊) — or press esc', 'ok');
    const off = (ev) => {
      if (ev.key === 'Escape') { points.forEach((p) => p.classList.remove('armed')); document.removeEventListener('keydown', off); }
    };
    document.addEventListener('keydown', off);
    if (points.length) points[0].focus();
  }

  O2K.keys({
    j: () => focus(cursor + 1),
    k: () => focus(cursor - 1),
    Enter: () => { const r = rows[cursor]; if (r) location.href = '/session/' + encodeURIComponent(r.dataset.id); },
    s: () => { const r = rows[cursor]; if (r) armSplit(r.dataset.id); },
    J: () => { const b = rows[cursor] && rows[cursor].querySelector('.act-join'); if (b && !b.disabled) b.click(); },
  });

  if (rows.length) focus(0);
})();
