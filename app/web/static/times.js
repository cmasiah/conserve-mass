// Job times, in the reader's own time zone and counting down on the page.
//   data-job-left="end[,last end]"   text: "17h 7m", or "10h 52m – 14h 51m" ("Ready" once over)
//   data-job-at="end[,last end]"     text: "Tomorrow 1:03 PM", or a range
//   data-job-bar="[[start,end],...]" width: how far the jobs are, together
//   data-job-note                    what follows a countdown (" left"), dropped once it says Ready
// Times are epoch seconds. tips.js asks rows(), pct() and rest() for the hover of a [data-tip-time].
(() => {
  const now = () => Date.now() / 1000;
  const left = end => {
    const m = Math.ceil((end - now()) / 60);
    if (m <= 0) return 'Ready';
    const d = Math.floor(m / 1440), h = Math.floor(m % 1440 / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m % 60}m` : `${m}m`;
  };
  const clock = t => new Date(t * 1000).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  const midnight = t => { const d = new Date(t * 1000); d.setHours(0, 0, 0, 0); return d; };
  const day = t => {
    const n = Math.round((midnight(t) - midnight(now())) / 864e5);
    if (n === 0) return 'Today';
    if (n === 1) return 'Tomorrow';
    if (n === -1) return 'Yesterday';
    return new Date(t * 1000).toLocaleDateString(undefined, n > 1 && n < 7 ? { weekday: 'short' } : { month: 'short', day: 'numeric' });
  };
  const at = t => `${day(t)} ${clock(t)}`;
  // "Thu, Jan 7, 3:12 PM": a date to plan by, for a hover ([data-tip-at])
  const date = t => new Date(t * 1000).toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  const nums = s => String(s).split(',').map(Number);
  // "10h 52m – 14h 51m"; one of them when both read the same
  const span = (a, b, f) => { const x = f(a), y = b ? f(b) : x; return x === y ? x : `${x} – ${b && f === at && day(a) === day(b) ? clock(b) : y}`; };
  const pct = jobs => {
    const t = now();
    return jobs.length ? jobs.reduce((s, [a, b]) => s + Math.max(0, Math.min(1, (t - a) / Math.max(1, b - a))), 0) * 100 / jobs.length : 0;
  };
  const rows = jobs => {
    const ends = jobs.map(j => j[1]).sort((a, b) => a - b), first = ends[0], last = ends[ends.length - 1];
    const out = [['Progress', Math.floor(pct(jobs)) + '%', '']];
    if (at(first) !== at(last)) out.push(['First done', at(first), '']);
    out.push([at(first) !== at(last) ? 'All done' : 'Done', at(last), '']);
    return out;
  };
  const rest = jobs => left(Math.max(...jobs.map(j => j[1])));           // until the last one ends
  const put = (el, text) => { if (el.textContent !== text) el.textContent = text; };
  function apply(root) {
    root.querySelectorAll('[data-job-left]').forEach(el => {
      const [a, b] = nums(el.dataset.jobLeft), text = span(a, b, left);
      put(el, text === 'Ready' ? text : text + (el.dataset.jobNote || ''));
    });
    root.querySelectorAll('[data-job-at]').forEach(el => { const [a, b] = nums(el.dataset.jobAt); put(el, span(a, b, at)); });
    root.querySelectorAll('[data-job-bar]').forEach(el => { el.style.width = pct(JSON.parse(el.dataset.jobBar)).toFixed(1) + '%'; });
  }
  window.cmassTimes = { apply, rows, pct, rest, date };
  apply(document);
  document.addEventListener('cmass:live', () => apply(document));
  setInterval(() => apply(document), 30000);
})();
