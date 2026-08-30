/* Cookie state, shared by both YouTube screens.

   This is deliberately not an error path.  `--cookies-from-browser edge` fails whenever
   Edge is running -- and this app is what launched Edge -- so "unavailable, downloading
   anonymously" is the ordinary state and is reported in a calm voice.  The probe is
   offline: it runs yt-dlp's cookie extractor with no URL and touches no network.

   The only route that works with Edge open is an exported cookies.txt, so that field is
   always visible rather than hidden behind the failure. */

const O2K_COOKIES = (() => {
  const note = document.getElementById('cookie-note');
  if (!note) return { refresh: () => {} };

  const fileInput = document.getElementById('cookie-file');
  const button = document.getElementById('btn-cookies');
  const radios = Array.prototype.slice.call(
    document.querySelectorAll('input[name="cookie-mode"]')
  );

  function mode() {
    const on = radios.filter((r) => r.checked)[0];
    return on ? on.value : 'browser';
  }

  function paint(c) {
    note.dataset.usable = c.usable ? 'yes' : 'no';
    note.innerHTML = '';
    const head = document.createElement('span');
    head.className = c.usable ? 'green' : 'amber';
    head.textContent = c.usable ? '✔ cookies usable' : '· anonymous';
    const detail = document.createElement('span');
    detail.className = 'dim';
    // The engine's own sentence, verbatim: it already names the cause and the two ways
    // out (export a cookies.txt; background msedgewebview2.exe keeps the DB locked even
    // with Edge closed -- measured).
    detail.textContent = ' ' + (c.message || c.effective);
    note.appendChild(head);
    note.appendChild(detail);
    if (!c.usable) {
      const hint = document.createElement('div');
      hint.className = 'dim';
      hint.textContent =
        'This is normal and not a failure: a public video needs no cookies at all. '
        + 'It only blocks a private or unlisted upload, and preflight says so when it does.';
      note.appendChild(hint);
    }
  }

  async function probe(force) {
    note.dataset.usable = 'unknown';
    if (!force) {
      try { paint(await O2K.api('/api/yt/cookies')); } catch (e) {
        note.textContent = 'cookie probe failed: ' + e.message;
      }
      return;
    }
    if (button) { button.disabled = true; button.textContent = 'probing…'; }
    try {
      paint(await O2K.api('/api/yt/cookies', {
        method: 'POST',
        body: JSON.stringify({ mode: mode(), file: fileInput ? fileInput.value.trim() : '' }),
      }));
    } catch (e) {
      O2K.toast('cookie probe failed: ' + e.message, 'err');
    } finally {
      if (button) { button.disabled = false; button.innerHTML = '<kbd>K</kbd> probe'; }
    }
  }

  if (button) button.addEventListener('click', () => probe(true));
  radios.forEach((r) => r.addEventListener('change', () => probe(true)));

  /* Shift-K, not k: the video screen binds k to the chapter cursor and its handler is
     registered later, so a lower-case binding here would be shadowed on that page. */
  O2K.keys({ K: () => probe(true) });

  /* Probed after first paint, never before it: the page must not wait on a yt-dlp spawn. */
  if (note.dataset.usable === 'unknown') setTimeout(() => probe(false), 30);

  return { refresh: probe, mode, file: () => (fileInput ? fileInput.value.trim() : '') };
})();
