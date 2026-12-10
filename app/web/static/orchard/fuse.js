/* The sign-in page's lit fuse: a gentle sway about where it leaves the cap, a flickering
   spark at its tip, and sparks thrown off that arc and fall under gravity. Never ends. */
(() => {
  const box = document.querySelector('.or-bomb'); if (!box) return;
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const fuse = document.getElementById('or-fuse'), spark = document.getElementById('or-spark'), glow = document.getElementById('or-glow');
  const cv = document.getElementById('or-sparks'), ctx = cv.getContext('2d');
  const PIVOT = [0.547, 0.224], TIP = [0.707, 0.234];       // fractions of the picture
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
    spark.style.transform = `scale(${flick.toFixed(3)}) rotate(${((flick - 1) * 40).toFixed(2)}deg)`;
    spark.style.filter = `brightness(${(0.95 + (flick - 0.86) * 0.9).toFixed(2)})`;
    glow.style.opacity = (0.55 + (flick - 0.86) * 1.6).toFixed(2);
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
