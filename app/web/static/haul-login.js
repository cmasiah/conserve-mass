// The hauling site's sign-in page, and the live banner on Home. Behind everything: drifting dust, far stars and now and then
// a ship jumping out. The emblem: a wormhole that turns slowly and pulses (see the second part).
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

// The wormhole of the emblem: smoke filaments wound in a slow spiral, wisps thrown outward, a
// dark throat with a pale lip that breathes. Drawn from nothing but arcs and gradients; the freighter is an
// image laid over it and does not move.
(() => {
  const cv = document.querySelector('.hs-hole');
  if (!cv) return;
  const ctx = cv.getContext('2d');
  const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const CX = .655, CY = .456;                       // the throat, as a share of the canvas (where the ship's stern is)
  let W = 0, H = 0, R = 0, arms = [], wisps = [], t0 = performance.now();
  let seed = 7;
  const rnd = (a, b) => { seed = (seed * 16807) % 2147483647; return a + (seed / 2147483647) * (b - a); };   // the same hole every visit

  function size() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = cv.clientWidth; H = cv.clientHeight; R = H * .4216;     // the canvas is tall enough that the whole swirl fits inside it
    cv.width = W * dpr; cv.height = H * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  arms = Array.from({ length: 90 }, () => ({ a: rnd(0, 6.2832), r0: rnd(.2, .5), r1: rnd(.55, 1.05), tw: rnd(1.6, 3.4), w: rnd(1, 9),
                                             al: rnd(.03, .11), sp: rnd(.6, 1.3), cold: rnd(0, 1) < .75 }));
  wisps = Array.from({ length: 34 }, () => ({ a: rnd(0, 6.2832), r0: rnd(.24, .3), len: rnd(.18, .6), bend: rnd(-.7, .7), w: rnd(.6, 2.2),
                                              al: rnd(.12, .5), ph: rnd(0, 6.2832), sp: rnd(.5, 1.5) }));

  function draw(now) {
    const t = (now - t0) / 1000, cx = W * CX, cy = H * CY;
    const pulse = .5 + .5 * Math.sin(t * .9), beat = .5 + .5 * Math.sin(t * .37 + 1.3);
    ctx.globalCompositeOperation = 'source-over';
    ctx.clearRect(0, 0, W, H);
    // the smoke body
    let g = ctx.createRadialGradient(cx, cy, R * .12, cx, cy, R);
    g.addColorStop(0, 'rgba(70,84,100,.55)'); g.addColorStop(.45, 'rgba(40,52,66,.32)'); g.addColorStop(1, 'rgba(10,14,20,0)');
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
    ctx.globalCompositeOperation = 'lighter';
    ctx.lineCap = 'round';
    for (const a of arms) {                          // spiral filaments, turning slowly
      const rot = a.a + t * .07 * a.sp;
      ctx.beginPath();
      for (let i = 0; i <= 14; i++) {
        const k = i / 14, r = (a.r0 + (a.r1 - a.r0) * k) * R, th = rot + a.tw * Math.log(1 + k * 2.2);
        const x = cx + Math.cos(th) * r, y = cy + Math.sin(th) * r * .92;
        i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
      }
      ctx.strokeStyle = a.cold ? `rgba(150,172,196,${a.al})` : `rgba(214,222,232,${a.al * .8})`;
      ctx.lineWidth = a.w; ctx.stroke();
    }
    for (const w of wisps) {                         // bright wisps flung out of the throat, flickering
      const rot = w.a + t * .05 * w.sp, fl = .55 + .45 * Math.sin(t * 1.1 * w.sp + w.ph);
      const r0 = w.r0 * R * (1 + pulse * .05), r1 = r0 + w.len * R * (.8 + .2 * fl);
      const x0 = cx + Math.cos(rot) * r0, y0 = cy + Math.sin(rot) * r0;
      const x1 = cx + Math.cos(rot + w.bend * .5) * r1, y1 = cy + Math.sin(rot + w.bend * .5) * r1;
      const mx = cx + Math.cos(rot + w.bend) * (r0 + r1) * .5, my = cy + Math.sin(rot + w.bend) * (r0 + r1) * .5;
      const lg = ctx.createLinearGradient(x0, y0, x1, y1);
      lg.addColorStop(0, `rgba(255,255,255,${w.al * fl})`); lg.addColorStop(1, 'rgba(200,215,230,0)');
      ctx.strokeStyle = lg; ctx.lineWidth = w.w;
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.quadraticCurveTo(mx, my, x1, y1); ctx.stroke();
    }
    // the lip of the throat: a cold pale rim that breathes (no colour of its own, only light)
    const rr = R * (.25 + pulse * .012);
    g = ctx.createRadialGradient(cx, cy, rr * .7, cx, cy, rr * 1.7);
    g.addColorStop(0, 'rgba(0,0,0,0)'); g.addColorStop(.28, `rgba(226,236,248,${.3 + pulse * .22})`);
    g.addColorStop(.5, `rgba(148,170,196,${.2 + beat * .1})`); g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, rr * 1.7, 0, 6.2832); ctx.fill();
    g = ctx.createRadialGradient(cx, cy, rr * .9, cx, cy, rr * 1.32);   // a faint amber glow on the edge of the dark
    g.addColorStop(0, 'rgba(245,158,11,0)'); g.addColorStop(.3, `rgba(245,158,11,${.2 + pulse * .12})`);
    g.addColorStop(.6, `rgba(251,191,36,${.08 + beat * .05})`); g.addColorStop(1, 'rgba(245,158,11,0)');
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, rr * 1.32, 0, 6.2832); ctx.fill();
    for (let i = 0; i < 26; i++) {                   // motes circling the lip
      const th = i * 2.399 + t * (.25 + (i % 5) * .05), r = rr * (.95 + ((i * 37) % 23) / 23 * .45);
      ctx.fillStyle = `rgba(${200 + (i * 13) % 55},230,255,${.2 + .25 * Math.sin(t * 2 + i)})`;
      ctx.beginPath(); ctx.arc(cx + Math.cos(th) * r, cy + Math.sin(th) * r, .8 + (i % 3) * .6, 0, 6.2832); ctx.fill();
    }
    ctx.globalCompositeOperation = 'source-over';
    g = ctx.createRadialGradient(cx, cy, 0, cx, cy, rr);         // the dark beyond, which the ship comes out of
    g.addColorStop(0, 'rgba(1,2,4,1)'); g.addColorStop(.82, 'rgba(3,4,8,.98)'); g.addColorStop(1, 'rgba(6,8,12,0)');
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, rr, 0, 6.2832); ctx.fill();
    ctx.globalCompositeOperation = 'destination-in';             // fade the whole thing out at the edge: no square
    g = ctx.createRadialGradient(cx, cy, R * .5, cx, cy, R * 1.02);
    g.addColorStop(0, 'rgba(0,0,0,1)'); g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
    if (!still) requestAnimationFrame(draw);
  }
  size();
  window.addEventListener('resize', size);
  requestAnimationFrame(draw);
})();
