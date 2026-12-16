// The hauling site's sign-in page: hangar dust drifting through the light, far stars, and now
// and then a ship jumping out (a streak that stretches and is gone). One canvas, no libraries.
(() => {
  const cv = document.querySelector('.hs-sky');
  if (!cv) return;
  const ctx = cv.getContext('2d');
  const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  let W = 0, H = 0, dpr = 1, motes = [], stars = [], jumps = [], last = 0, nextJump = 2500;
  const rnd = (a, b) => a + Math.random() * (b - a);

  function size() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = cv.clientWidth; H = cv.clientHeight;
    cv.width = W * dpr; cv.height = H * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const n = Math.round(W * H / 9000);
    stars = Array.from({ length: Math.round(n * .7) }, () => ({ x: rnd(0, W), y: rnd(0, H), r: rnd(.3, 1.1), a: rnd(.15, .6), t: rnd(0, 6.28), s: rnd(.4, 1.4) }));
    motes = Array.from({ length: n }, () => mote(true));
  }
  function mote(anywhere) {                       // dust: mostly amber, some cold blue, nearer ones bigger and faster
    const z = rnd(.2, 1);
    return { x: anywhere ? rnd(0, W) : -10, y: rnd(0, H), z, r: .5 + z * 1.9, vx: 4 + z * 22, vy: rnd(-3, 3) * z,
             a: .12 + z * .5, blue: Math.random() < .18, t: rnd(0, 6.28) };
  }
  function jump() {                               // a far ship leaving: a point that stretches into a streak
    const y = rnd(H * .12, H * .88), dir = Math.random() < .5 ? 1 : -1;
    jumps.push({ x: dir > 0 ? rnd(W * .05, W * .5) : rnd(W * .5, W * .95), y, dir, age: 0, life: 1400, tilt: rnd(-.18, .18) });
  }
  function draw(now) {
    const dt = Math.min(now - last, 50) || 16; last = now;
    ctx.clearRect(0, 0, W, H);
    for (const s of stars) {
      s.t += dt * .001 * s.s;
      ctx.globalAlpha = s.a * (.6 + .4 * Math.sin(s.t));
      ctx.fillStyle = '#cbd5e1';
      ctx.fillRect(s.x, s.y, s.r, s.r);
    }
    for (let i = 0; i < motes.length; i++) {
      const m = motes[i];
      m.x += m.vx * dt * .001; m.y += (m.vy + Math.sin(m.t += dt * .0006) * 4 * m.z) * dt * .001;
      if (m.x > W + 12 || m.y < -12 || m.y > H + 12) { motes[i] = mote(false); continue; }
      const g = ctx.createRadialGradient(m.x, m.y, 0, m.x, m.y, m.r * 3.2);
      g.addColorStop(0, m.blue ? 'rgba(125,211,252,1)' : 'rgba(251,191,36,1)');
      g.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.globalAlpha = m.a;
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.arc(m.x, m.y, m.r * 3.2, 0, 6.2832); ctx.fill();
    }
    nextJump -= dt;
    if (nextJump <= 0) { jump(); nextJump = rnd(3500, 8000); }
    jumps = jumps.filter(j => (j.age += dt) < j.life);
    for (const j of jumps) {
      const p = j.age / j.life, len = Math.pow(p, 3) * W * .9, a = p < .25 ? p * 4 : 1 - (p - .25) / .75;
      const x2 = j.x + j.dir * len, y2 = j.y + j.tilt * len;
      const g = ctx.createLinearGradient(j.x, j.y, x2, y2);
      g.addColorStop(0, 'rgba(56,189,248,0)'); g.addColorStop(.85, 'rgba(125,211,252,.9)'); g.addColorStop(1, 'rgba(255,255,255,1)');
      ctx.globalAlpha = Math.max(0, a);
      ctx.strokeStyle = g; ctx.lineWidth = 1.6; ctx.lineCap = 'round';
      ctx.beginPath(); ctx.moveTo(j.x, j.y); ctx.lineTo(x2, y2); ctx.stroke();
      if (p < .3) {                                // the flash as the drive lights
        ctx.globalAlpha = (1 - p / .3) * .8;
        ctx.fillStyle = '#e0f2fe';
        ctx.beginPath(); ctx.arc(j.x, j.y, 2 + p * 14, 0, 6.2832); ctx.fill();
      }
    }
    ctx.globalAlpha = 1;
    if (!still) requestAnimationFrame(draw);
  }
  size();
  window.addEventListener('resize', size);
  requestAnimationFrame(draw);                    // reduced motion: one still frame
})();
