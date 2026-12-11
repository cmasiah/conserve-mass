/* The sign-in page's lit fuse: a gentle sway about where it leaves the cap, a flickering
   spark at its tip (a glow and a flare over it: the spark picture holds the fuse's last stretch,
   so it never scales or turns on its own), and sparks thrown off that arc and fall under
   gravity. Never ends. Below it, leaves drift down the sides of the screen. */
(() => {
  const box = document.querySelector('.or-bomb'); if (!box) return;
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const fuse = document.getElementById('or-fuse'), flare = document.getElementById('or-flare'), glow = document.getElementById('or-glow');
  const cv = document.getElementById('or-sparks'), ctx = cv.getContext('2d');
  const PIVOT = [0.547, 0.224], TIP = [0.700, 0.235];       // fractions of the picture
  let W = 0, H = 0, dpr = 1;
  function size() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = box.clientWidth; H = box.clientHeight;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  size(); addEventListener('resize', size);
  const parts = [];
  let last = performance.now(), carry = 0, flick = 1, flickTo = 1;
  function tipAt(a) {                       // the spark's centre after the sway, in pixels
    const px = PIVOT[0] * W, py = PIVOT[1] * H, x = TIP[0] * W - px, y = TIP[1] * H - py;
    const c = Math.cos(a), s = Math.sin(a);
    return [px + x * c - y * s, py + x * s + y * c];
  }
  function frame(now) {
    const dt = Math.min(0.05, (now - last) / 1000); last = now;
    const t = now / 1000;
    const deg = 2.4 * Math.sin(t * 1.25) + 0.9 * Math.sin(t * 2.9 + 1.3) + 0.35 * Math.sin(t * 7.3);
    const a = deg * Math.PI / 180;
    fuse.style.transform = `rotate(${deg.toFixed(3)}deg)`;
    if (Math.random() < 0.25) flickTo = 0.86 + Math.random() * 0.28;
    flick += (flickTo - flick) * 0.35;
    flare.style.transform = `translate(-50%, -50%) scale(${(0.7 + (flick - 0.86) * 2.2).toFixed(3)})`;
    flare.style.opacity = (0.45 + (flick - 0.86) * 1.9).toFixed(2);
    glow.style.opacity = (0.55 + (flick - 0.86) * 1.6).toFixed(2);
    glow.style.transform = `translate(-50%, -50%) scale(${(0.92 + (flick - 0.86) * 0.6).toFixed(3)})`;
    const k = W / 900, [tx, ty] = tipAt(a);
    carry += dt * 90;                                       // sparks a second
    while (carry >= 1) {
      carry -= 1;
      const dir = -Math.PI / 2 + (Math.random() - 0.5) * Math.PI * 1.6;   // mostly upward and out
      const sp = (70 + Math.random() * 230) * k;
      parts.push({ x: tx + (Math.random() - 0.5) * 14 * k, y: ty + (Math.random() - 0.5) * 14 * k,
                   vx: Math.cos(dir) * sp, vy: Math.sin(dir) * sp, life: 0, max: 0.45 + Math.random() * 0.9,
                   hot: Math.random() });
    }
    ctx.clearRect(0, 0, W, H);
    ctx.globalCompositeOperation = 'lighter';
    const g = 520 * k;
    for (let i = parts.length - 1; i >= 0; i--) {
      const p = parts[i];
      p.life += dt;
      if (p.life >= p.max || p.y > H + 10) { parts.splice(i, 1); continue; }
      const ox = p.x, oy = p.y;
      p.vy += g * dt; p.vx *= 0.995;
      p.x += p.vx * dt; p.y += p.vy * dt;
      const f = 1 - p.life / p.max;
      const col = p.hot > 0.7 ? `rgba(255,250,235,${f})` : p.hot > 0.3 ? `rgba(255,196,110,${f * 0.95})` : `rgba(140,215,225,${f * 0.9})`;
      ctx.strokeStyle = col; ctx.lineWidth = Math.max(1, 1.6 * k * f + 0.4); ctx.lineCap = 'round';
      ctx.beginPath(); ctx.moveTo(ox - (p.x - ox) * 1.5, oy - (p.y - oy) * 1.5); ctx.lineTo(p.x, p.y); ctx.stroke();
    }
    ctx.globalCompositeOperation = 'source-over';
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();

/* Leaves (and the odd cherry blossom petal) drifting down the sides of the screen, never over
   the sign-in in the middle. Faint on purpose. */
(() => {
  const cv = document.getElementById('or-leaves'), gate = document.querySelector('.or-gate, .or-main, .or-officer main');    // the sign-in, or a page's content
  if (!cv || !gate || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const ctx = cv.getContext('2d');
  let W = 0, H = 0, dpr = 1, bands = [];
  function size() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = innerWidth; H = innerHeight;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const r = gate.getBoundingClientRect(), pad = gate.classList.contains('or-gate') ? 60 : 16;
    bands = [[0, r.left - pad], [r.right + pad, W]].filter(([a, b]) => b - a > 50);
  }
  size(); addEventListener('resize', size);
  const LEAF = ['143,174,138', '120,158,112', '164,180,120'], PETAL = '226,140,162';
  const leaves = [];
  function spawn(top) {
    if (!bands.length) return null;
    const total = bands.reduce((n, [a, b]) => n + b - a, 0);
    let x = Math.random() * total;
    for (const [a, b] of bands) { if (x < b - a) { x += a; break; } x -= b - a; }
    const petal = Math.random() < 0.25;
    return { x, y: top ? Math.random() * H : -30, petal, col: petal ? PETAL : LEAF[Math.floor(Math.random() * LEAF.length)],
             s: petal ? 4 + Math.random() * 3 : 7 + Math.random() * 7, vy: 14 + Math.random() * 22,
             sway: 10 + Math.random() * 26, f: 0.3 + Math.random() * 0.6, ph: Math.random() * 6.3,
             rot: Math.random() * 6.3, vr: (Math.random() - 0.5) * 1.2, a: 0.10 + Math.random() * 0.12, x0: 0 };
  }
  function count() { return Math.min(28, Math.round(bands.reduce((n, [a, b]) => n + b - a, 0) / 38)); }
  for (let i = 0; i < count(); i++) { const l = spawn(true); if (l) { l.x0 = l.x; leaves.push(l); } }
  function shape(l) {
    ctx.beginPath();
    if (l.petal) { ctx.ellipse(0, 0, l.s, l.s * 0.62, 0, 0, Math.PI * 2); return; }
    ctx.moveTo(-l.s, 0); ctx.quadraticCurveTo(0, -l.s * 0.55, l.s, 0); ctx.quadraticCurveTo(0, l.s * 0.55, -l.s, 0);
  }
  let last = performance.now();
  function frame(now) {
    const dt = Math.min(0.05, (now - last) / 1000); last = now; const t = now / 1000;
    ctx.clearRect(0, 0, W, H);
    while (leaves.length < count()) { const l = spawn(false); if (!l) break; l.x0 = l.x; leaves.push(l); }
    for (let i = leaves.length - 1; i >= 0; i--) {
      const l = leaves[i];
      l.y += l.vy * dt; l.rot += l.vr * dt;
      const x = l.x0 + Math.sin(t * l.f + l.ph) * l.sway;
      if (l.y > H + 30 || leaves.length > count()) { leaves.splice(i, 1); continue; }
      const edge = Math.min(1, l.y / 80, (H - l.y) / 80);         // fade in at the top, out at the bottom
      ctx.save(); ctx.translate(x, l.y); ctx.rotate(l.rot + Math.sin(t * l.f * 1.7 + l.ph) * 0.5);
      ctx.globalAlpha = Math.max(0, l.a * edge);
      ctx.fillStyle = `rgb(${l.col})`; shape(l); ctx.fill();
      if (!l.petal) { ctx.strokeStyle = 'rgba(11,13,15,.55)'; ctx.lineWidth = 0.8; ctx.beginPath(); ctx.moveTo(-l.s * 0.9, 0); ctx.lineTo(l.s * 0.9, 0); ctx.stroke(); }
      ctx.restore();
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();
