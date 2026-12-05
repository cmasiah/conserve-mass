/* The orange round number on Contracts in the sidebar: courier contracts waiting to be accepted.
   Checks quietly every 30 s, when the tab comes back, and after Sync Now, so it shows a new
   contract without touching the page. */
(() => {
  if (window.__navBadge) return; window.__navBadge = true;
  const show = (n) => document.querySelectorAll('[data-waiting]').forEach((el) => {
    el.textContent = n > 99 ? '99+' : String(n);
    el.hidden = !(n > 0);
  });
  const check = async () => {
    try {
      const r = await fetch('/contracts/waiting.json', { credentials: 'same-origin', cache: 'no-store' });
      if (r.ok) show((await r.json()).count || 0);
    } catch (e) { /* offline or restarting: keep what's shown */ }
  };
  setInterval(() => { if (!document.hidden) check(); }, 30000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
  document.addEventListener('cmass:refreshed', check);
  document.addEventListener('cmass:synced', check);
  check();
})();
