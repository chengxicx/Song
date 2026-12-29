/**
 * Insight word galaxy.
 *
 * A vanilla ES-module port of the Word Atlas galaxy
 * (word-atlas/src/galaxy/{layout,engine,share,Galaxy.tsx}), driven by
 * the Picture vocabulary plugin's dataset and Song's own term states.
 *
 * It is one self-contained file on purpose: /static/js/never_cache/*
 * is served immutable for a year and only the entry URL built by
 * vstatic_js() carries a content hash, so relative module imports would
 * be pinned to stale cached copies.
 */

/* ------------------------------------------------------------------ */
/* deterministic hashing and random numbers (word-atlas layout.ts)     */
/* ------------------------------------------------------------------ */

const TOPIC_COLORS = [
  '#f2c46d', '#ef8f6b', '#8fd0c8', '#9fb8ff', '#9be38f', '#ff9fa8', '#f7d9a8', '#c6a7ff', '#ffd36b', '#7fc4ff',
  '#ffb38a', '#86e0b5', '#d8c3a5', '#b5e48c', '#ffe6b0', '#ff8fc3', '#a8d8ff', '#ffcf7a', '#e0b0ff',
];

const HEX_RGB = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);

function hashSeed(s) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) h = Math.imul(h ^ s.charCodeAt(i), 16777619);
  return h >>> 0;
}

function rand(seed) {
  let s = seed >>> 0 || 1;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/* Level-mode colours: warm core -> cool rim, sampled by level index. */
const LEVEL_COLOR_STOPS = [
  [1.0, 0.83, 0.42],  // gold
  [1.0, 0.71, 0.42],  // amber
  [0.96, 0.56, 0.56], // coral
  [0.85, 0.61, 0.91], // orchid
  [0.62, 0.71, 1.0],  // periwinkle
  [0.5, 0.83, 1.0],   // sky
  [0.53, 0.9, 0.81],  // mint
];

function levelColor(index, count) {
  const t = count > 1 ? Math.min(1, Math.max(0, index) / (count - 1)) : 0;
  const pos = t * (LEVEL_COLOR_STOPS.length - 1);
  const lo = Math.floor(pos);
  const hi = Math.min(LEVEL_COLOR_STOPS.length - 1, lo + 1);
  const f = pos - lo;
  const a = LEVEL_COLOR_STOPS[lo];
  const b = LEVEL_COLOR_STOPS[hi];
  return [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
}

function rgbHex(rgb) {
  return `#${rgb.map((c) => Math.round(Math.min(1, Math.max(0, c)) * 255).toString(16).padStart(2, '0')).join('')}`;
}

/**
 * A spiral galaxy.
 *
 * Topic mode (the English dataset) is the Word Atlas layout verbatim:
 * each topic owns an arm and the CEFR level drives the radius, so 19
 * arms fill the circle and every arm runs from the core to the rim.
 *
 * Level mode (datasets without full topic tags) decouples the two:
 * a fixed number of hash-assigned spiral arms fills the circle, while
 * the level controls the radius band and the colour.  Using the level
 * as the arm too (the first version) squeezed each level into one
 * short arc, which is not a galaxy at all.
 */
function layoutGalaxy(payload) {
  const w = payload.words;
  const n = w.ids.length;
  const armCount = Math.max(1, (payload.arms || []).length);
  const levelCount = Math.max(1, (payload.levels || []).length);
  const isLevel = payload.arm_mode === 'level';
  const spiralArms = isLevel ? Math.max(8, Math.min(14, Math.round(Math.sqrt(Math.max(1, n)) / 5))) : armCount;
  const positions = new Float32Array(n * 3);
  const colors = new Float32Array(n * 3);
  const seeds = new Float32Array(n);
  const armOf = (id) => (isLevel ? hashSeed(id) % spiralArms : 0);
  const counts = new Array(isLevel ? spiralArms : armCount).fill(0);
  for (let i = 0; i < n; i++) {
    const id = String(w.ids[i]);
    const arm = isLevel ? armOf(id) : Math.min(armCount - 1, Math.max(0, Number(w.arms[i]) || 0));
    counts[arm]++;
  }
  const avg = n / counts.length;
  for (let i = 0; i < n; i++) {
    const id = String(w.ids[i]);
    const r = rand(hashSeed(id));
    const gauss = () => (r() + r() + r() - 1.5) / 1.5;
    const levelRaw = Math.min(levelCount - 1, Math.max(0, Number(w.levels[i]) || 0));
    const norm = levelCount > 1 ? levelRaw / (levelCount - 1) : 0.5;
    let arm;
    let radius;
    let angle;
    let thick;
    let rgb;
    if (isLevel) {
      // Thick, coloured level bands running from the easy core to the hard rim.
      radius = 0.1 + 0.72 * Math.min(1, Math.max(0, norm + (r() - 0.5) * 0.14)) + r() * 0.05;
      arm = armOf(id);
      const armAngle = (arm / spiralArms) * Math.PI * 2;
      const spread = Math.sqrt(Math.max(0.7, (counts[arm] || 0) / avg));
      angle = armAngle + radius * 4.4 + gauss() * (0.2 + 0.08 * radius) * spread;
      thick = 0.05 * (1 - radius * 0.55) * spread;
      rgb = levelColor(levelRaw, levelCount);
    } else {
      radius = 0.1 + norm * 0.72 + r() * 0.16;
      arm = Math.min(armCount - 1, Math.max(0, Number(w.arms[i]) || 0));
      const armAngle = (arm / armCount) * Math.PI * 2;
      const spread = Math.sqrt(Math.max(0.6, (counts[arm] || 0) / avg));
      angle = armAngle + radius * 3.4 + gauss() * (0.05 + 0.03 / radius) * spread;
      thick = 0.05 * (1 - radius * 0.6) * spread;
      rgb = HEX_RGB(TOPIC_COLORS[arm % TOPIC_COLORS.length]);
    }
    positions[i * 3] = Math.cos(angle) * radius;
    positions[i * 3 + 1] = gauss() * thick;
    positions[i * 3 + 2] = Math.sin(angle) * radius;
    colors[i * 3] = rgb[0];
    colors[i * 3 + 1] = rgb[1];
    colors[i * 3 + 2] = rgb[2];
    seeds[i] = r();
  }
  const armCenters = [];
  if (!isLevel) {
    const mid = 0.62;
    for (let t = 0; t < armCount; t++) {
      const a = (t / armCount) * Math.PI * 2 + mid * 3.4;
      armCenters.push([Math.cos(a) * mid, 0, Math.sin(a) * mid]);
    }
  }
  return {
    n,
    positions,
    colors,
    seeds,
    ids: w.ids.map(String),
    index: new Map(w.ids.map((id, i) => [String(id), i])),
    armCenters,
  };
}

/* ------------------------------------------------------------------ */
/* WebGL2 engine (word-atlas engine.ts)                                */
/* ------------------------------------------------------------------ */

function perspective(fovy, aspect, near, far) {
  const f = 1 / Math.tan(fovy / 2);
  const nf = 1 / (near - far);
  return new Float32Array([f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) * nf, -1, 0, 0, 2 * far * near * nf, 0]);
}

function lookAt(ex, ey, ez, cx, cy, cz) {
  let zx = ex - cx;
  let zy = ey - cy;
  let zz = ez - cz;
  let l = Math.hypot(zx, zy, zz) || 1;
  zx /= l;
  zy /= l;
  zz /= l;
  let xx = zz;
  let xy = 0;
  let xz = -zx;
  l = Math.hypot(xx, xy, xz) || 1;
  xx /= l;
  xy /= l;
  xz /= l;
  const yx = zy * xz - zz * xy;
  const yy = zz * xx - zx * xz;
  const yz = zx * xy - zy * xx;
  return new Float32Array([
    xx, yx, zx, 0,
    xy, yy, zy, 0,
    xz, yz, zz, 0,
    -(xx * ex + xy * ey + xz * ez), -(yx * ex + yy * ey + yz * ez), -(zx * ex + zy * ey + zz * ez), 1,
  ]);
}

function multiply(a, b) {
  const o = new Float32Array(16);
  for (let c = 0; c < 4; c++) {
    for (let r = 0; r < 4; r++) {
      let s = 0;
      for (let k = 0; k < 4; k++) s += a[k * 4 + r] * b[c * 4 + k];
      o[c * 4 + r] = s;
    }
  }
  return o;
}

const STAR_VS = `#version 300 es
in vec3 aPos; in vec3 aColor; in float aSeed; in float aState;
uniform mat4 uVP; uniform float uTime, uIntro, uScale, uHover, uMotion;
out vec3 vColor; out float vAlpha; out float vGold;
void main(){
  float t = clamp((uIntro - aSeed * 0.4) / 0.6, 0.0, 1.0);
  float e = 1.0 - pow(1.0 - t, 3.0);
  // Stars spiral in from a wide, loose ring into the galaxy.
  float ang = atan(aPos.z, aPos.x) + (1.0 - e) * 3.4;
  float rad = length(aPos.xz) * mix(2.4, 1.0, e);
  vec3 p = vec3(cos(ang) * rad, aPos.y * e, sin(ang) * rad);
  // Learned stars breathe very slightly above the disc.
  p.y += uMotion * step(0.5, aState) * sin(uTime * 0.6 + aSeed * 30.0) * 0.004;
  vec4 clip = uVP * vec4(p, 1.0);
  gl_Position = clip;
  float tw = mix(1.0, 0.7 + 0.3 * sin(uTime * (1.0 + aSeed * 2.5) + aSeed * 50.0), uMotion);
  // Unlearned words are coloured stardust; learning brightens them, mastery makes them blaze.
  float size = 3.4 + aSeed * 1.6; float alpha = 0.78; vec3 col = mix(aColor, vec3(0.8, 0.84, 1.0), 0.28);
  if (aState > 0.5) { size = 7.5; alpha = 1.0; col = mix(aColor, vec3(1.0, 0.85, 0.5), 0.35); }
  if (aState > 1.5) { size = 10.0; alpha = 1.0; col = mix(aColor, vec3(1.0, 0.97, 0.9), 0.6); }
  if (aState > 2.5) { size = 13.0; alpha = 1.0; col = vec3(1.0, 0.74, 0.34); }
  if (abs(float(gl_VertexID) - uHover) < 0.5) { size *= 2.4; alpha = 1.0; col = vec3(1.0); }
  gl_PointSize = max(1.2, size * uScale / clip.w) * (aState > 0.5 ? 1.0 : tw);
  vColor = col;
  vAlpha = alpha * e * (aState > 0.5 ? mix(1.0, tw, 0.35) : tw);
  vGold = step(2.5, aState);
  // Highlighted stars carry a wide halo, so they read even in a small view.
  gl_PointSize *= mix(1.0, 2.6, vGold);
}`;

const STAR_FS = `#version 300 es
precision mediump float;
in vec3 vColor; in float vAlpha; in float vGold;
out vec4 o;
void main(){
  vec2 c = gl_PointCoord * 2.0 - 1.0;
  float d = dot(c, c);
  if (d > 1.0) discard;
  float core = mix(9.0, 40.0, vGold);
  float a = (exp(-d * core) + exp(-d * mix(2.5, 3.5, vGold)) * mix(0.28, 0.55, vGold)) * vAlpha;
  o = vec4(vColor * a, a);
}`;

const NEBULA_VS = `#version 300 es
const vec2 P[3] = vec2[3](vec2(-1.0,-1.0), vec2(3.0,-1.0), vec2(-1.0,3.0));
out vec2 vUv;
void main(){ vUv = P[gl_VertexID] * 0.5 + 0.5; gl_Position = vec4(P[gl_VertexID], 0.0, 1.0); }`;

const NEBULA_FS = `#version 300 es
precision mediump float;
in vec2 vUv; out vec4 o;
uniform float uTime, uYaw, uAspect, uIntro;
uniform vec2 uCore;
uniform int uOct;
float h(vec2 p){ return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
float n(vec2 p){ vec2 i = floor(p), f = fract(p); f = f*f*(3.0-2.0*f);
  return mix(mix(h(i), h(i+vec2(1,0)), f.x), mix(h(i+vec2(0,1)), h(i+vec2(1,1)), f.x), f.y); }
float fbm(vec2 p){ float s = 0.0, a = 0.5; for (int i = 0; i < 5; i++){ if (i >= uOct) break; s += a * n(p); p = p * 2.03 + 11.7; a *= 0.5; } return s; }
void main(){
  vec2 uv = vUv; uv.x *= uAspect;
  vec2 q = uv * 2.2 + vec2(uYaw * 0.35, 0.0) + uTime * 0.008;
  float f = fbm(q + fbm(q * 1.7 + uTime * 0.01));
  vec3 base = vec3(0.035, 0.047, 0.098);
  vec3 c1 = vec3(0.23, 0.16, 0.42);   // plum
  vec3 c2 = vec3(0.08, 0.27, 0.36);   // teal
  vec3 c3 = vec3(0.55, 0.32, 0.18);   // ochre dust
  vec3 col = base + c1 * smoothstep(0.45, 0.95, f) * 0.55 + c2 * smoothstep(0.55, 1.0, fbm(q * 0.8 - 3.0)) * 0.45;
  vec2 cd = (vUv - uCore); cd.x *= uAspect;
  float core = exp(-dot(cd, cd) * 9.0);
  col += c3 * core * 0.55 + vec3(1.0, 0.85, 0.6) * exp(-dot(cd, cd) * 60.0) * 0.18;
  float vig = smoothstep(1.25, 0.25, length((vUv - 0.5) * vec2(uAspect, 1.0)));
  o = vec4(col * mix(0.55, 1.0, vig) * (0.35 + 0.65 * uIntro), 1.0);
}`;

function shader(gl, type, src) {
  const s = gl.createShader(type);
  gl.shaderSource(s, src);
  gl.compileShader(s);
  if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s) || 'shader');
  return s;
}

function program(gl, vs, fs) {
  const p = gl.createProgram();
  gl.attachShader(p, shader(gl, gl.VERTEX_SHADER, vs));
  gl.attachShader(p, shader(gl, gl.FRAGMENT_SHADER, fs));
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p) || 'link');
  return p;
}

/** Choose a quality tier before the first frame. */
function detectQuality() {
  const nav = navigator;
  const small = Math.min(screen.width, screen.height) < 600;
  if ((nav.hardwareConcurrency == null ? 8 : nav.hardwareConcurrency) <= 4 || (nav.deviceMemory == null ? 8 : nav.deviceMemory) <= 4 || small) return 'low';
  return 'high';
}

class GalaxyEngine {
  constructor(canvas, layout, opts) {
    this.canvas = canvas;
    this.layout = layout;
    this.opts = opts;
    this.cam = { yaw: 0.6, pitch: 1.12, dist: 1.8, tx: 0, ty: 0, tz: 0 };
    this.goal = null;
    this.gl = null;
    this.ctx2d = null;
    this.star = undefined;
    this.neb = undefined;
    this.vao = undefined;
    this.stateBuf = undefined;
    this.states = new Float32Array(layout.n);
    this.vp = new Float32Array(16);
    this.screen = new Float32Array(layout.n * 3);
    this.raf = 0;
    this.t0 = performance.now();
    this.last = performance.now();
    this.introStart = performance.now();
    this.running = false;
    this.w = 1;
    this.h = 1;
    this.dpr = 1;
    this.hover = -1;
    this.autoRotate = opts.autoRotate == null ? 0.035 : opts.autoRotate;
    this.onFrame = undefined;
    const gl = canvas.getContext('webgl2', {
      antialias: false,
      alpha: false,
      premultipliedAlpha: true,
      preserveDrawingBuffer: !!opts.preserve,
      powerPreference: 'high-performance',
    });
    if (gl) {
      try {
        this.initGL(gl);
        this.gl = gl;
      } catch (e) {
        this.gl = null;
      }
    }
    if (!this.gl) this.ctx2d = canvas.getContext('2d');
    if (opts.reducedMotion) this.introStart = -1e9;
  }

  get webgl() {
    return !!this.gl;
  }

  initGL(gl) {
    const L = this.layout;
    this.star = program(gl, STAR_VS, STAR_FS);
    this.neb = program(gl, NEBULA_VS, NEBULA_FS);
    this.vao = gl.createVertexArray();
    gl.bindVertexArray(this.vao);
    const attr = (name, data, size, usage) => {
      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, data, usage || gl.STATIC_DRAW);
      const loc = gl.getAttribLocation(this.star, name);
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, size, gl.FLOAT, false, 0, 0);
      return buf;
    };
    attr('aPos', L.positions, 3);
    attr('aColor', L.colors, 3);
    attr('aSeed', L.seeds, 1);
    this.stateBuf = attr('aState', this.states, 1, gl.DYNAMIC_DRAW);
    gl.bindVertexArray(null);
  }

  setStates(states) {
    this.states.set(states);
    const gl = this.gl;
    if (gl && this.stateBuf) {
      gl.bindBuffer(gl.ARRAY_BUFFER, this.stateBuf);
      gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.states);
    }
  }

  setState(i, s) {
    this.states[i] = s;
    const gl = this.gl;
    if (gl && this.stateBuf) {
      gl.bindBuffer(gl.ARRAY_BUFFER, this.stateBuf);
      gl.bufferSubData(gl.ARRAY_BUFFER, i * 4, this.states.subarray(i, i + 1));
    }
  }

  baseDist() {
    const aspect = this.w / this.h;
    return aspect < 1 ? (1.8 / Math.max(0.55, aspect)) * 0.82 : 1.8;
  }

  resize() {
    const rect = this.canvas.getBoundingClientRect();
    const first = this.w === 1;
    this.dpr = Math.min(window.devicePixelRatio || 1, this.opts.quality === 'low' ? 1.25 : 2);
    this.w = Math.max(1, rect.width);
    this.h = Math.max(1, rect.height);
    this.canvas.width = Math.round(this.w * this.dpr);
    this.canvas.height = Math.round(this.h * this.dpr);
    if (first) this.cam.dist = this.baseDist();
  }

  flyTo(i, dist) {
    const p = this.layout.positions;
    const d = dist == null ? 0.75 : dist;
    this.goal = { tx: p[i * 3], ty: p[i * 3 + 1], tz: p[i * 3 + 2], dist: d };
  }

  reset() {
    this.goal = { tx: 0, ty: 0, tz: 0, dist: this.baseDist(), pitch: 1.12 };
  }

  replayIntro() {
    if (!this.opts.reducedMotion) this.introStart = performance.now();
  }

  start() {
    if (this.running) return;
    this.running = true;
    this.last = performance.now();
    const loop = (now) => {
      if (!this.running) return;
      this.frame(now);
      this.raf = requestAnimationFrame(loop);
    };
    this.raf = requestAnimationFrame(loop);
  }

  stop() {
    this.running = false;
    cancelAnimationFrame(this.raf);
  }

  destroy() {
    this.stop();
    this.onFrame = undefined;
  }

  matrices() {
    const c = this.cam;
    const ex = c.tx + c.dist * Math.cos(c.pitch) * Math.sin(c.yaw);
    const ey = c.ty + c.dist * Math.sin(c.pitch);
    const ez = c.tz + c.dist * Math.cos(c.pitch) * Math.cos(c.yaw);
    const proj = perspective(0.75, this.w / this.h, 0.02, 20);
    this.vp = multiply(proj, lookAt(ex, ey, ez, c.tx, c.ty, c.tz));
  }

  project() {
    const m = this.vp;
    const p = this.layout.positions;
    const s = this.screen;
    for (let i = 0; i < this.layout.n; i++) {
      const x = p[i * 3];
      const y = p[i * 3 + 1];
      const z = p[i * 3 + 2];
      const cw = m[3] * x + m[7] * y + m[11] * z + m[15];
      if (cw <= 0.01) {
        s[i * 3 + 2] = -1;
        continue;
      }
      const cx = (m[0] * x + m[4] * y + m[8] * z + m[12]) / cw;
      const cy = (m[1] * x + m[5] * y + m[9] * z + m[13]) / cw;
      s[i * 3] = (cx * 0.5 + 0.5) * this.w;
      s[i * 3 + 1] = (1 - (cy * 0.5 + 0.5)) * this.h;
      s[i * 3 + 2] = cw;
    }
  }

  toScreen(x, y, z) {
    const m = this.vp;
    const cw = m[3] * x + m[7] * y + m[11] * z + m[15];
    if (cw <= 0.01) return null;
    const cx = (m[0] * x + m[4] * y + m[8] * z + m[12]) / cw;
    const cy = (m[1] * x + m[5] * y + m[9] * z + m[13]) / cw;
    return { x: (cx * 0.5 + 0.5) * this.w, y: (1 - (cy * 0.5 + 0.5)) * this.h, depth: cw };
  }

  pick(px, py, radius) {
    const r = radius == null ? 16 : radius;
    this.project();
    let best = -1;
    let bestScore = Infinity;
    for (let i = 0; i < this.layout.n; i++) {
      const d = this.screen[i * 3 + 2];
      if (d <= 0) continue;
      const dx = this.screen[i * 3] - px;
      const dy = this.screen[i * 3 + 1] - py;
      const dist = Math.hypot(dx, dy);
      if (dist > r) continue;
      const score = dist - this.states[i] * 4;
      if (score < bestScore) {
        bestScore = score;
        best = i;
      }
    }
    return best;
  }

  frame(now) {
    const dt = Math.min(0.05, (now - this.last) / 1000);
    this.last = now;
    const t = (now - this.t0) / 1000;
    const intro = Math.min(1, (now - this.introStart) / 2600);
    if (!this.opts.reducedMotion) this.cam.yaw += this.autoRotate * dt;
    if (this.goal) {
      const g = this.goal;
      const c = this.cam;
      let done = true;
      for (const k of Object.keys(g)) {
        c[k] += (g[k] - c[k]) * Math.min(1, dt * 3.2);
        if (Math.abs(g[k] - c[k]) > 1e-3) done = false;
      }
      if (done) this.goal = null;
    }
    this.matrices();
    if (this.gl) this.drawGL(t, intro);
    else this.draw2D(t, intro);
    if (this.onFrame) this.onFrame();
  }

  drawGL(t, intro) {
    const gl = this.gl;
    gl.viewport(0, 0, this.canvas.width, this.canvas.height);
    gl.disable(gl.BLEND);
    gl.useProgram(this.neb);
    const core = this.toScreen(0, 0, 0);
    gl.uniform1f(gl.getUniformLocation(this.neb, 'uTime'), this.opts.reducedMotion ? 0 : t);
    gl.uniform1f(gl.getUniformLocation(this.neb, 'uYaw'), this.cam.yaw);
    gl.uniform1f(gl.getUniformLocation(this.neb, 'uAspect'), this.w / this.h);
    gl.uniform1f(gl.getUniformLocation(this.neb, 'uIntro'), intro);
    gl.uniform2f(gl.getUniformLocation(this.neb, 'uCore'), core ? core.x / this.w : 0.5, core ? 1 - core.y / this.h : 0.5);
    gl.uniform1i(gl.getUniformLocation(this.neb, 'uOct'), this.opts.quality === 'low' ? 3 : 5);
    gl.drawArrays(gl.TRIANGLES, 0, 3);

    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE);
    gl.useProgram(this.star);
    gl.uniformMatrix4fv(gl.getUniformLocation(this.star, 'uVP'), false, this.vp);
    gl.uniform1f(gl.getUniformLocation(this.star, 'uTime'), t);
    gl.uniform1f(gl.getUniformLocation(this.star, 'uIntro'), intro);
    gl.uniform1f(gl.getUniformLocation(this.star, 'uScale'), (this.dpr * Math.min(this.w, this.h)) / 520);
    gl.uniform1f(gl.getUniformLocation(this.star, 'uHover'), this.hover);
    gl.uniform1f(gl.getUniformLocation(this.star, 'uMotion'), this.opts.reducedMotion ? 0 : 1);
    gl.bindVertexArray(this.vao);
    gl.drawArrays(gl.POINTS, 0, this.layout.n);
    gl.bindVertexArray(null);
  }

  draw2D(t, intro) {
    const g = this.ctx2d;
    if (!g) return;
    g.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    const bg = g.createRadialGradient(this.w / 2, this.h / 2, 0, this.w / 2, this.h / 2, Math.max(this.w, this.h) * 0.7);
    bg.addColorStop(0, '#1b1d38');
    bg.addColorStop(1, '#090c18');
    g.fillStyle = bg;
    g.fillRect(0, 0, this.w, this.h);
    this.project();
    g.globalCompositeOperation = 'lighter';
    const c = this.layout.colors;
    for (let i = 0; i < this.layout.n; i++) {
      const d = this.screen[i * 3 + 2];
      if (d <= 0) continue;
      const st = this.states[i];
      const size = (st > 2.5 ? 7 : st > 1.5 ? 5 : st > 0.5 ? 3.5 : 1.3) * (i === this.hover ? 2 : 1) * Math.min(this.w, this.h) / 520 / d;
      const a = (st > 0.5 ? 0.9 : 0.3 * (0.7 + 0.3 * Math.sin(t + i))) * intro;
      g.fillStyle = `rgba(${(c[i * 3] * 255) | 0},${(c[i * 3 + 1] * 255) | 0},${(c[i * 3 + 2] * 255) | 0},${a})`;
      g.fillRect(this.screen[i * 3] - size / 2, this.screen[i * 3 + 1] - size / 2, Math.max(1, size), Math.max(1, size));
    }
    g.globalCompositeOperation = 'source-over';
  }
}

/* ------------------------------------------------------------------ */
/* share poster (word-atlas share.ts)                                  */
/* ------------------------------------------------------------------ */

const SERIF = '"Fraunces Variable", "Songti SC", "Noto Serif SC", Georgia, serif';
const SANS = '-apple-system, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif';

function t(key, vars) {
  let text = window.I18N && window.I18N.t ? window.I18N.t(key) : key;
  if (vars) {
    Object.keys(vars).forEach((k) => {
      text = text.split(`{${k}}`).join(String(vars[k]));
    });
  }
  return text;
}

async function shareGalaxy(source, lit, total) {
  try {
    const W = 1080;
    const H = 1350;
    const c = document.createElement('canvas');
    c.width = W;
    c.height = H;
    const g = c.getContext('2d');
    await document.fonts.load(`600 72px ${SERIF}`).catch(() => null);
    g.fillStyle = '#090c18';
    g.fillRect(0, 0, W, H);
    const box = { x: 0, y: 0, w: W, h: 1020 };
    const s = Math.max(box.w / source.width, box.h / source.height);
    const sw = Math.min(source.width, box.w / s);
    const sh = Math.min(source.height, box.h / s);
    g.drawImage(source, (source.width - sw) / 2, (source.height - sh) / 2, sw, sh, box.x, box.y, box.w, box.h);
    const fade = g.createLinearGradient(0, 760, 0, 1080);
    fade.addColorStop(0, 'rgba(9,12,24,0)');
    fade.addColorStop(1, 'rgba(9,12,24,1)');
    g.fillStyle = fade;
    g.fillRect(0, 760, W, 330);
    const pad = 72;
    g.fillStyle = 'rgba(243,236,223,.62)';
    g.font = `500 28px ${SANS}`;
    g.fillText(t('My word galaxy'), pad, 1110);
    g.fillStyle = '#f3ecdf';
    g.font = `600 76px ${SERIF}`;
    g.fillText(t('Stars lit: {lit}', { lit: lit.toLocaleString() }), pad, 1196);
    g.font = `400 28px ${SANS}`;
    g.fillStyle = 'rgba(243,236,223,.6)';
    g.fillText(t('of {total} words · every word you learn lights a star', { total: total.toLocaleString() }), pad, 1248);
    g.fillStyle = 'rgba(243,236,223,.16)';
    g.fillRect(pad, H - 66, W - pad * 2, 1);
    g.fillStyle = '#f3ecdf';
    g.font = `600 30px ${SERIF}`;
    g.fillText(t('Song · Word galaxy'), pad, H - 26);
    g.font = `400 24px ${SANS}`;
    g.fillStyle = 'rgba(243,236,223,.55)';
    const tag = t('Word Atlas — CC BY 4.0');
    g.fillText(tag, W - pad - g.measureText(tag).width, H - 28);
    const blob = await new Promise((r) => c.toBlob(r, 'image/png'));
    if (!blob) throw new Error('no blob');
    const file = new File([blob], 'song-word-galaxy.png', { type: 'image/png' });
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      await navigator.share({ files: [file] }).catch(() => null);
      return;
    }
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = file.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  } catch (e) {
    // Sharing is a convenience; failing to make the poster must not break the page.
  }
}

/* ------------------------------------------------------------------ */
/* page controller                                                     */
/* ------------------------------------------------------------------ */

const clampDist = (d) => Math.max(0.35, Math.min(4.2, d));

function prefersReducedMotion() {
  return typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function boot() {
  const root = document.getElementById('insightGalaxy');
  if (!root) return;

  const canvas = document.getElementById('igCanvas');
  const labelsBox = document.getElementById('igLabels');
  const tip = document.getElementById('igTip');
  const tipImg = document.getElementById('igTipImg');
  const tipWord = document.getElementById('igTipWord');
  const tipMeaning = document.getElementById('igTipMeaning');
  const statusEl = document.getElementById('igStatus');
  const emptyBox = document.getElementById('igEmpty');
  const stage = document.getElementById('igStage');
  const hud = document.getElementById('igHud');
  const litEl = document.getElementById('igLit');
  const totalEl = document.getElementById('igTotal');
  const levelsEl = document.getElementById('igLevels');
  const hint = document.getElementById('igHint');
  const controls = document.getElementById('igControls');
  const select = document.getElementById('insightGalaxy_language');
  const apiUrl = root.dataset.apiUrl || '/insight/data/galaxy';

  if (select) {
    select.addEventListener('change', () => {
      const url = new URL(window.location.href.split('#')[0].split('?')[0] + '?language_id=' + encodeURIComponent(select.value));
      window.location.href = url.toString();
    });
  }

  let data = null;
  let layout = null;
  let engine = null;
  let words = null;
  let hoverIndex = -1;
  let destroyed = false;
  const dwell = { timer: 0 };

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text || '';
  }

  function showEmpty(reason) {
    if (statusEl) statusEl.textContent = '';
    if (stage) stage.hidden = true;
    if (hint) hint.hidden = true;
    if (controls) controls.hidden = true;
    if (hud) hud.hidden = true;
    if (labelsBox) labelsBox.innerHTML = '';
    if (levelsEl) {
      levelsEl.innerHTML = '';
      levelsEl.hidden = true;
    }
    if (emptyBox) {
      let key = 'No words to show.';
      if (reason === 'no_picwords') key = 'The picture vocabulary plugin is not installed, so there is no word data to draw.';
      else if (reason === 'no_dataset' || reason === 'empty_dataset') key = 'This language has no picture-vocabulary word list yet. The galaxy supports the languages included in Picture vocabulary.';
      emptyBox.textContent = t(key);
      emptyBox.hidden = false;
      if (data && data.picwords_url) {
        const a = document.createElement('a');
        a.href = data.picwords_url;
        a.textContent = t('Open Picture vocabulary');
        a.className = 'ig-empty-link';
        emptyBox.appendChild(a);
      }
    }
  }

  function localPos(e) {
    const r = canvas.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  }

  function wordAt(i) {
    if (!words || i < 0 || i >= words.ids.length) return null;
    return {
      index: i,
      id: words.ids[i],
      text: words.texts[i],
      meaning: words.meanings[i],
      reading: words.readings[i],
      image: words.images[i],
      termId: words.term_ids[i],
    };
  }

  function showTip(i, x, y) {
    const w = wordAt(i);
    if (!w) return;
    hoverIndex = i;
    tip.dataset.index = String(i);
    tipWord.textContent = w.text;
    tipMeaning.textContent = w.meaning || w.reading || '';
    if (tipImg) {
      const hasImage = data.image_base && w.image;
      tipImg.hidden = !hasImage;
      if (hasImage) {
        tipImg.src = `${data.image_base}${encodeURIComponent(w.image)}.webp`;
        tipImg.alt = '';
        tipImg.onerror = () => { tipImg.hidden = true; };
      } else {
        tipImg.removeAttribute('src');
      }
    }
    const maxX = Math.max(8, (canvas.clientWidth || 0) - 280);
    const left = Math.min(x + 18, maxX);
    const top = Math.max(8, y - 46);
    tip.style.transform = `translate(${left}px, ${top}px)`;
    tip.hidden = false;
  }

  function hideTip() {
    hoverIndex = -1;
    if (tip) tip.hidden = true;
  }

  function openWord(i) {
    const w = wordAt(i);
    if (!w) return;
    if (engine) {
      engine.flyTo(i);
      engine.hover = i;
    }
    const target = w.termId > 0 ? `/term/edit/${w.termId}` : (data && data.picwords_url) || '/picwords/';
    window.setTimeout(() => { window.location.href = target; }, 300);
  }

  function setupLabels() {
    if (labelsBox) labelsBox.innerHTML = '';
    if (levelsEl) {
      levelsEl.innerHTML = '';
      levelsEl.hidden = true;
    }
    if (data.arm_mode === 'level') {
      // Spiral arms have no names here; show a coloured level key instead.
      if (!levelsEl) return;
      const arms = data.arms || [];
      arms.forEach((arm, index) => {
        const li = document.createElement('li');
        const dot = document.createElement('i');
        dot.style.background = rgbHex(levelColor(index, arms.length));
        dot.style.boxShadow = `0 0 7px ${rgbHex(levelColor(index, arms.length))}`;
        const label = document.createElement('span');
        label.textContent = arm.label;
        li.appendChild(dot);
        li.appendChild(label);
        levelsEl.appendChild(li);
      });
      levelsEl.hidden = arms.length === 0;
      return;
    }
    if (!labelsBox) return;
    data.arms.forEach((arm, index) => {
      const span = document.createElement('span');
      span.textContent = arm.label;
      span.style.setProperty('--c', TOPIC_COLORS[index % TOPIC_COLORS.length]);
      labelsBox.appendChild(span);
    });
  }

  function updateLabels() {
    if (!labelsBox || !engine || !layout) return;
    const centers = layout.armCenters || [];
    if (!centers.length) return;
    const kids = labelsBox.children;
    centers.forEach((c, t) => {
      const el = kids[t];
      if (!el) return;
      const p = engine.toScreen(c[0], c[1], c[2]);
      if (!p) {
        el.style.opacity = '0';
        return;
      }
      el.style.transform = `translate(${p.x}px, ${p.y}px) translate(-50%, -50%)`;
      el.style.opacity = String(Math.max(0, Math.min(0.9, 3.4 - p.depth)));
    });
  }

  function bindInteraction() {
    const drag = { current: null };
    const pointers = new Map();
    let lastTwinkle = 0;

    canvas.addEventListener('pointermove', (e) => {
      if (!engine) return;
      const p = localPos(e);
      if (pointers.has(e.pointerId)) {
        const prev = pointers.get(e.pointerId);
        pointers.set(e.pointerId, p);
        if (pointers.size === 2) {
          const [a, b] = [...pointers.values()];
          const dist = Math.hypot(a.x - b.x, a.y - b.y);
          if (drag.current && drag.current.pinch) engine.cam.dist = clampDist(engine.cam.dist * (drag.current.pinch / dist));
          if (drag.current) drag.current.pinch = dist;
          return;
        }
        if (drag.current) {
          const dx = p.x - prev.x;
          const dy = p.y - prev.y;
          drag.current.moved += Math.abs(dx) + Math.abs(dy);
          engine.cam.yaw -= dx * 0.006;
          engine.cam.pitch = Math.max(0.12, Math.min(1.45, engine.cam.pitch + dy * 0.005));
        }
        return;
      }
      if (e.pointerType !== 'mouse') return;
      const i = engine.pick(p.x, p.y);
      engine.hover = i;
      window.clearTimeout(dwell.timer);
      if (i < 0) {
        dwell.timer = window.setTimeout(hideTip, 260);
        return;
      }
      if (hoverIndex === i && !tip.hidden) return;
      dwell.timer = window.setTimeout(() => {
        showTip(i, p.x, p.y);
        const now = performance.now();
        if (now - lastTwinkle > 400) lastTwinkle = now;
      }, 120);
    });

    canvas.addEventListener('pointerdown', (e) => {
      try { canvas.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      const p = localPos(e);
      pointers.set(e.pointerId, p);
      drag.current = { x: p.x, y: p.y, moved: 0 };
    });

    const onUp = (e) => {
      if (!engine) return;
      const d = drag.current;
      pointers.delete(e.pointerId);
      if (pointers.size) return;
      drag.current = null;
      if (!d || d.moved > 8) return;
      const p = localPos(e);
      const i = engine.pick(p.x, p.y, e.pointerType === 'mouse' ? 16 : 26);
      if (i < 0) return;
      const w = wordAt(i);
      if (!w) return;
      if (e.pointerType !== 'mouse' && hoverIndex !== i) {
        // First tap previews, second tap opens.
        engine.hover = i;
        showTip(i, p.x, p.y);
        return;
      }
      openWord(i);
    };
    canvas.addEventListener('pointerup', onUp);
    canvas.addEventListener('pointercancel', onUp);
    canvas.addEventListener('pointerleave', () => {
      if (engine) engine.hover = -1;
      hideTip();
    });
    canvas.addEventListener('wheel', (e) => {
      if (!engine) return;
      e.preventDefault();
      engine.cam.dist = clampDist(engine.cam.dist * Math.exp(e.deltaY * 0.0012));
    }, { passive: false });

    canvas.addEventListener('keydown', (e) => {
      if (!engine) return;
      if (e.key === 'ArrowLeft') { engine.cam.yaw -= 0.12; e.preventDefault(); }
      if (e.key === 'ArrowRight') { engine.cam.yaw += 0.12; e.preventDefault(); }
      if (e.key === 'ArrowUp') { engine.cam.pitch = Math.min(1.45, engine.cam.pitch + 0.08); e.preventDefault(); }
      if (e.key === 'ArrowDown') { engine.cam.pitch = Math.max(0.12, engine.cam.pitch - 0.08); e.preventDefault(); }
      if (e.key === '+' || e.key === '=') { engine.cam.dist = clampDist(engine.cam.dist * 0.85); e.preventDefault(); }
      if (e.key === '-') { engine.cam.dist = clampDist(engine.cam.dist * 1.18); e.preventDefault(); }
    });

    if (tip) {
      tip.addEventListener('click', () => {
        const i = Number(tip.dataset.index);
        if (Number.isFinite(i)) openWord(i);
      });
    }
  }

  function bindControls() {
    const zoomIn = document.getElementById('igZoomIn');
    const zoomOut = document.getElementById('igZoomOut');
    const reset = document.getElementById('igReset');
    const fly = document.getElementById('igFly');
    const share = document.getElementById('igShare');
    if (zoomIn) zoomIn.addEventListener('click', () => { if (engine) engine.cam.dist = clampDist(engine.cam.dist * 0.8); });
    if (zoomOut) zoomOut.addEventListener('click', () => { if (engine) engine.cam.dist = clampDist(engine.cam.dist * 1.25); });
    if (reset) reset.addEventListener('click', () => { if (engine) { engine.reset(); engine.replayIntro(); } });
    if (fly) fly.addEventListener('click', () => {
      if (!engine || !words) return;
      const lit = [];
      for (let i = 0; i < words.states.length; i++) if (words.states[i] > 0) lit.push(i);
      if (!lit.length) return;
      const i = lit[Math.floor(Math.random() * lit.length)];
      engine.flyTo(i);
    });
    if (share) share.addEventListener('click', () => {
      if (canvas && data) void shareGalaxy(canvas, data.lit, data.total);
    });
  }

  function startGalaxy() {
    if (!data || !data.supported || data.empty || !data.total) {
      showEmpty(data ? data.reason || 'empty' : 'no_language');
      return;
    }
    words = data.words;
    layout = layoutGalaxy(data);
    setupLabels();
    if (litEl) litEl.textContent = data.lit.toLocaleString();
    if (totalEl) totalEl.textContent = data.total.toLocaleString();
    bindInteraction();
    bindControls();

    if (!canvas) return;
    engine = new GalaxyEngine(canvas, layout, {
      quality: detectQuality(),
      reducedMotion: prefersReducedMotion(),
      preserve: true,
      autoRotate: 0.025,
    });
    if (!engine.webgl && !engine.ctx2d) {
      showEmpty('no_canvas');
      return;
    }
    engine.setStates(Float32Array.from(words.states));
    engine.resize();
    engine.onFrame = updateLabels;
    const RO = window.ResizeObserver;
    if (RO) {
      const ro = new RO(() => engine.resize());
      ro.observe(canvas);
    }
    if (window.IntersectionObserver) {
      const io = new IntersectionObserver((entries) => {
        const e = entries[0];
        if (e && e.isIntersecting && !document.hidden) engine.start();
        else engine.stop();
      });
      io.observe(canvas);
    }
    const vis = () => {
      if (!engine) return;
      if (document.hidden) engine.stop();
      else engine.start();
    };
    document.addEventListener('visibilitychange', vis);
    engine.start();
    setStatus('');
    // visibilitychange listener is harmless after navigation; nothing to tear down.
  }

  if (root.dataset.supported === '0') {
    showEmpty(root.dataset.reason || '');
    return;
  }
  const langId = root.dataset.languageId || '';
  setStatus(t('Loading…'));
  const qs = langId ? `?language_id=${encodeURIComponent(langId)}` : '';
  fetch(apiUrl + qs, { headers: { Accept: 'application/json' } })
    .then((res) => res.json())
    .then((payload) => {
      if (destroyed) return;
      data = payload;
      startGalaxy();
    })
    .catch(() => {
      if (destroyed) return;
      setStatus('');
      if (emptyBox) {
        emptyBox.textContent = t('The word galaxy could not be loaded.');
        emptyBox.hidden = false;
      }
    });

  window.addEventListener('pagehide', () => {
    destroyed = true;
    if (engine) engine.destroy();
    window.clearTimeout(dwell.timer);
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot);
} else {
  boot();
}