/* Pick what to pull out of one video, then plan, preflight and start it.

   Two rules shape this file:

   * **No second implementation of anything the engine owns.**  Chapter ranges come from
     the metadata the server rendered; timestamps typed into the range boxes are NOT
     parsed here, they are sent as text and resolved by `youtube.parse_timestamp`, and the
     plan reports back what they resolved to.  A convenience parser that disagreed with
     the engine by one frame would be worse than no parser.
   * **Nothing is estimated in the UI's own voice.**  The size shown before you commit is
     the engine's `planned_bytes` from the last plan; between plans it is extrapolated
     from that measured rate and labelled as such.  Anything else would be a number the
     app invented.

   The plan goes stale on every change to the selection, and says so, because a preflight
   verdict about a different selection is worse than no verdict. */

(() => {
  const root = document.getElementById('yt-video');
  if (!root) return;

  const meta = JSON.parse(document.getElementById('yt-data').textContent);
  const videoId = root.dataset.video;
  const videoDuration = parseFloat(root.dataset.duration) || 0;

  const $ = (id) => document.getElementById(id);
  const rows = Array.prototype.slice.call(document.querySelectorAll('.chapline'));
  const modeRadios = Array.prototype.slice.call(document.querySelectorAll('input[name="mode"]'));
  const containerRadios = Array.prototype.slice.call(document.querySelectorAll('input[name="container"]'));
  const trimRadios = Array.prototype.slice.call(document.querySelectorAll('input[name="trim"]'));

  const selsum = $('selsum'), planOut = $('plan-out'), planState = $('plan-state');
  const btnPlan = $('btn-plan'), btnGo = $('btn-go');
  const rangeRow = $('range-row'), lastRow = $('last-row'), padPanel = $('pad-panel');

  let cursor = 0;
  let lastPlan = null;      // the engine's last plan, or null
  let rate = 0;             // bytes per second of media, from that plan
  let planned = false;      // is the current selection the planned one?

  // ---------------------------------------------------------------- selection

  function mode() {
    const on = modeRadios.filter((r) => r.checked)[0];
    return on ? on.value : 'whole';
  }

  function pick(name) {
    const on = Array.prototype.slice
      .call(document.querySelectorAll('input[name="' + name + '"]'))
      .filter((r) => r.checked)[0];
    return on ? on.value : '';
  }

  function chosenChapters() {
    return rows
      .filter((r) => r.querySelector('.chapsel').checked)
      .map((r) => parseInt(r.dataset.number, 10));
  }

  function chosenSeconds() {
    return rows
      .filter((r) => r.querySelector('.chapsel').checked)
      .reduce((sum, r) => sum + (parseFloat(r.dataset.end) - parseFloat(r.dataset.start)), 0);
  }

  function payload() {
    return {
      video_id: videoId,
      mode: mode(),
      chapters: chosenChapters(),
      ranges: [{ start: $('range-start').value.trim(), end: $('range-end').value.trim() }],
      last: $('last-amount').value.trim(),
      container: pick('container'),
      trim: pick('trim'),
      audio_only: $('audio-only').checked,
      overwrite: $('overwrite').checked,
      dest: $('yt-dest').value.trim(),
      cookies_mode: O2K_COOKIES.mode(),
      cookies_file: O2K_COOKIES.file(),
    };
  }

  // ---------------------------------------------------------------- readout

  function estimate(seconds) {
    if (!rate || !seconds) return '';
    return '  ·  ~' + O2K.bytes(rate * seconds)
      + (planned ? '' : ' (extrapolated from the last plan)');
  }

  function summarise() {
    const m = mode();
    const chapters = chosenChapters();
    let text;
    if (m === 'whole') {
      text = 'whole video · ' + O2K.hms(videoDuration) + estimate(videoDuration);
    } else if (m === 'split') {
      text = 'whole video · ' + O2K.hms(videoDuration) + ' · written as '
        + meta.chapters.length + ' chapter files, plus the unsplit original'
        + estimate(videoDuration);
    } else if (m === 'chapters') {
      const secs = chosenSeconds();
      text = chapters.length
        ? chapters.length + ' chapter' + (chapters.length === 1 ? '' : 's')
          + ' (' + chapters.join(', ') + ') · ' + O2K.hms(secs)
          + ' · ' + (100 * secs / videoDuration).toFixed(1) + '% of the video'
          + estimate(secs)
        : 'no chapters ticked yet';
    } else if (m === 'range') {
      const a = $('range-start').value.trim(), b = $('range-end').value.trim();
      text = a
        ? 'range ' + a + ' → ' + (b || 'end') + ' · resolved by the engine when you plan'
        : 'type a start time';
    } else {
      const n = $('last-amount').value.trim();
      text = n ? 'last ' + n + ' · resolved by the engine when you plan' : 'type a duration';
    }
    selsum.textContent = text;

    const sectioned = (m === 'chapters' || m === 'range' || m === 'last');
    padPanel.hidden = !sectioned;
    rangeRow.hidden = m !== 'range';
    lastRow.hidden = m !== 'last';
    rows.forEach((r) => r.classList.toggle('inactive', m !== 'chapters'));
    $('mp4-note').hidden = pick('container') !== 'mp4';
    $('container-note').hidden = pick('container') === 'mp4';
  }

  function stale(why) {
    planned = false;
    btnGo.disabled = true;
    planState.textContent = why;
    planState.className = 'amber';
    summarise();
  }

  // ---------------------------------------------------------------- plan

  function checkList(checks) {
    const ul = document.createElement('ul');
    ul.className = 'checks';
    checks.forEach((c) => {
      const li = document.createElement('li');
      const kind = c.blocking ? 'blocking' : c.severity;
      li.className = 'check-row ' + kind + ' ' + (c.ok ? 'ok' : 'not-ok');
      const mark = document.createElement('span');
      mark.className = 'mark';
      mark.textContent = c.ok ? '✔' : (c.blocking ? '✘' : '!');
      const text = document.createElement('div');
      text.className = 'check-text';
      const title = document.createElement('div');
      title.className = 'check-title';
      const b = document.createElement('b');
      b.textContent = c.title;
      const code = document.createElement('span');
      code.className = 'code dim';
      code.textContent = c.code;
      title.appendChild(b);
      title.appendChild(document.createTextNode(' '));
      title.appendChild(code);
      if (!c.ok) {
        const sev = document.createElement('span');
        sev.className = 'sev ' + c.severity;
        sev.textContent = c.severity;
        title.appendChild(document.createTextNode(' '));
        title.appendChild(sev);
      }
      const detail = document.createElement('pre');
      detail.className = 'check-detail';
      // Verbatim.  The engine's numbers are the whole value of this panel.
      detail.textContent = c.detail;
      text.appendChild(title);
      text.appendChild(detail);
      li.appendChild(mark);
      li.appendChild(text);
      ul.appendChild(li);
    });
    return ul;
  }

  function planSummary(plan) {
    const dl = document.createElement('dl');
    dl.className = 'stats';
    const bits = [
      ['files', String(plan.units.length)],
      ['duration', O2K.hms(plan.planned_duration)],
      ['estimate', O2K.bytes(plan.planned_bytes)],
      ['whole video', plan.full_bytes ? O2K.bytes(plan.full_bytes) : '—'],
      ['share', plan.full_bytes
        ? (100 * plan.planned_bytes / plan.full_bytes).toFixed(2) + '%' : '—'],
      ['format', plan.format_id],
      ['container', plan.container],
      ['trim', plan.trim],
      ['auth', plan.cookies.effective],
    ];
    bits.forEach((pair) => {
      const d = document.createElement('div');
      const dt = document.createElement('dt');
      dt.textContent = pair[0];
      const dd = document.createElement('dd');
      dd.textContent = pair[1];
      d.appendChild(dt);
      d.appendChild(dd);
      dl.appendChild(d);
    });

    const box = document.createElement('div');
    box.appendChild(dl);

    const dest = document.createElement('p');
    dest.className = 'dim note';
    dest.textContent = 'into ' + plan.dest;
    box.appendChild(dest);

    const ul = document.createElement('ul');
    ul.className = 'tree';
    plan.units.forEach((u, i) => {
      const li = document.createElement('li');
      const glyph = document.createElement('span');
      glyph.className = 'glyph';
      glyph.textContent = (i === plan.units.length - 1) ? '└─ ' : '├─ ';
      li.appendChild(glyph);
      const head = document.createElement('span');
      head.className = 'accent';
      head.textContent = '[' + (u.index + 1) + '] ' + u.kind + ' ';
      li.appendChild(head);
      const label = document.createElement('span');
      label.textContent = u.label;
      li.appendChild(label);
      const tail = document.createElement('span');
      tail.className = 'dim';
      tail.textContent = u.section
        ? '  ' + O2K.hmsf(u.section.start) + ' → ' + O2K.hmsf(u.section.end)
          + '  (' + O2K.hms(u.section.duration) + ', ~' + O2K.bytes(u.planned_bytes) + ')'
          + '  spec ' + u.section.spec
        : '  ' + O2K.hms(u.planned_duration) + ', ~' + O2K.bytes(u.planned_bytes);
      li.appendChild(tail);
      ul.appendChild(li);
    });
    box.appendChild(ul);
    return box;
  }

  function paintPlan(body) {
    lastPlan = body.plan;
    if (body.plan.planned_duration > 0) rate = body.plan.planned_bytes / body.plan.planned_duration;
    planOut.innerHTML = '';

    const head = document.createElement('div');
    head.className = 'row wrap';
    const badge = document.createElement('span');
    if (body.blocked) {
      badge.className = 'badge red';
      badge.textContent = body.counts.block + ' blocking';
    } else if (body.counts.warning) {
      badge.className = 'badge amber';
      badge.textContent = body.counts.warning + ' warning' + (body.counts.warning === 1 ? '' : 's');
    } else {
      badge.className = 'badge green';
      badge.textContent = 'clear';
    }
    head.appendChild(badge);
    planOut.appendChild(head);

    planOut.appendChild(planSummary(body.plan));
    planOut.appendChild(checkList(body.checks));

    planned = true;
    btnGo.disabled = !!body.blocked;
    if (body.blocked) {
      btnGo.textContent = 'blocked — ' + body.counts.block + ' check'
        + (body.counts.block === 1 ? '' : 's') + ' must pass';
      btnGo.title = 'preflight is blocking';
      planState.textContent = 'blocked';
      planState.className = 'red';
    } else {
      btnGo.innerHTML = '<kbd>enter</kbd> start download';
      btnGo.className = 'btn accent';
      btnGo.title = '';
      planState.textContent = 'planned · ' + O2K.bytes(body.plan.planned_bytes)
        + ' over ' + body.plan.units.length + ' file' + (body.plan.units.length === 1 ? '' : 's');
      planState.className = 'green';
    }
    summarise();
  }

  function paintError(message) {
    planOut.innerHTML = '';
    const box = document.createElement('div');
    box.className = 'callout red';
    const b = document.createElement('b');
    b.textContent = 'this selection cannot be planned';
    const pre = document.createElement('pre');
    // The engine's refusal, in full.  Several of these explain exactly what to change.
    pre.textContent = message;
    box.appendChild(b);
    box.appendChild(pre);
    planOut.appendChild(box);
    planState.textContent = 'not planned';
    planState.className = 'red';
    btnGo.disabled = true;
  }

  async function plan() {
    btnPlan.disabled = true;
    btnPlan.textContent = 'planning…';
    planState.textContent = 'resolving format, running preflight…';
    planState.className = 'dim';
    try {
      paintPlan(await O2K.api('/api/yt/plan', {
        method: 'POST',
        body: JSON.stringify(payload()),
      }));
    } catch (e) {
      paintError(e.message);
    } finally {
      btnPlan.disabled = false;
      btnPlan.innerHTML = '<kbd>p</kbd> plan + preflight';
    }
  }

  async function start() {
    if (btnGo.disabled) return;
    btnGo.disabled = true;
    btnGo.textContent = 'starting…';
    try {
      const r = await O2K.api('/api/yt/download', {
        method: 'POST',
        body: JSON.stringify(payload()),
      });
      location.href = '/download/' + r.job_id;
    } catch (e) {
      if (e.status === 409 && e.body && e.body.checks) {
        paintPlan(e.body);
        O2K.toast('preflight blocked this download — the checks are below', 'err');
      } else {
        paintError(e.message);
        O2K.toast('could not start: ' + e.message, 'err');
      }
    }
  }

  // ---------------------------------------------------------------- wiring

  function setMode(value) {
    const radio = modeRadios.filter((r) => r.value === value)[0];
    if (!radio || radio.disabled) {
      if (radio && radio.disabled) O2K.toast('this video has no chapters', 'err');
      return;
    }
    radio.checked = true;
    stale('selection changed — press p to re-plan');
    if (value === 'range') $('range-start').focus();
    if (value === 'last') $('last-amount').focus();
  }

  function moveCursor(delta) {
    if (!rows.length) return;
    cursor = Math.max(0, Math.min(rows.length - 1, cursor + delta));
    rows.forEach((r, i) => r.classList.toggle('cursor', i === cursor));
    rows[cursor].scrollIntoView({ block: 'nearest' });
  }

  function toggle(index) {
    if (!rows.length) return;
    const box = rows[index].querySelector('.chapsel');
    box.checked = !box.checked;
    rows[index].classList.toggle('on', box.checked);
    if (mode() !== 'chapters') setMode('chapters');
    else stale('selection changed — press p to re-plan');
  }

  function setAll(on) {
    rows.forEach((r) => {
      r.querySelector('.chapsel').checked = on;
      r.classList.toggle('on', on);
    });
    if (on && mode() !== 'chapters') setMode('chapters');
    else stale('selection changed — press p to re-plan');
  }

  rows.forEach((row, i) => {
    row.addEventListener('click', (e) => {
      cursor = i;
      moveCursor(0);
      if (e.target.classList.contains('chapsel')) {
        row.classList.toggle('on', e.target.checked);
        if (mode() !== 'chapters') setMode('chapters');
        else stale('selection changed — press p to re-plan');
        return;
      }
      toggle(i);
    });
  });

  modeRadios.forEach((r) => r.addEventListener('change', () => stale('selection changed — press p to re-plan')));
  containerRadios.forEach((r) => r.addEventListener('change', () => stale('container changed — press p to re-plan')));
  trimRadios.forEach((r) => r.addEventListener('change', () => stale('trim changed — press p to re-plan')));
  ['audio-only', 'overwrite'].forEach((id) => {
    $(id).addEventListener('change', () => stale('options changed — press p to re-plan'));
  });
  ['range-start', 'range-end', 'last-amount', 'yt-dest'].forEach((id) => {
    $(id).addEventListener('input', () => stale('selection changed — press p to re-plan'));
    $(id).addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); plan(); }
    });
  });

  btnPlan.addEventListener('click', plan);
  btnGo.addEventListener('click', start);

  O2K.keys({
    w: () => setMode('whole'),
    c: () => setMode('chapters'),
    s: () => setMode('split'),
    r: () => setMode('range'),
    l: () => setMode('last'),
    j: () => moveCursor(1),
    k: () => moveCursor(-1),
    ' ': () => toggle(cursor),
    a: () => setAll(true),
    x: () => setAll(false),
    m: () => {
      const mp4 = pick('container') === 'mp4';
      containerRadios.filter((b) => b.value === (mp4 ? 'mkv' : 'mp4'))[0].checked = true;
      stale('container changed — press p to re-plan');
    },
    t: () => {
      const on = pick('trim') !== 'none';
      trimRadios[on ? 0 : 1].checked = true;
      stale('trim changed — press p to re-plan');
    },
    p: () => plan(),
    Enter: () => (planned ? start() : plan()),
    Escape: () => { location.href = '/youtube'; },
  });

  moveCursor(0);
  summarise();
  planState.textContent = 'not planned yet';
})();
