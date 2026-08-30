/* Preflight screen: the engine's verdict is displayed by the template; this only starts
   the job.  There is no "force" path in the UI — a blocking check disables the button. */

(() => {
  const btn = document.getElementById('btn-render');
  const split = document.getElementById('split');

  if (split) {
    split.addEventListener('change', () => {
      const u = new URL(location.href);
      u.searchParams.set('split', split.checked ? '1' : '0');
      location.href = u.toString();
    });
  }
  if (!btn || btn.disabled) return;

  async function start() {
    btn.disabled = true;
    btn.textContent = 'starting…';
    try {
      const r = await O2K.api(`/api/session/${encodeURIComponent(btn.dataset.session)}/render`, {
        method: 'POST',
        body: JSON.stringify({ split_output: !!(split && split.checked) }),
      });
      location.href = '/render/' + r.job_id;
    } catch (e) {
      btn.disabled = false;
      btn.innerHTML = 'start render';
      if (e.status === 409 && e.body && e.body.blocked) {
        O2K.toast('preflight blocked the render — reload to see the checks', 'err');
      } else {
        O2K.toast('could not start: ' + e.message, 'err');
      }
    }
  }

  btn.addEventListener('click', start);
  O2K.keys({
    Enter: start,
    Escape: () => { history.back(); },
  });
})();
