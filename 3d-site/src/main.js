import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { DRACOLoader } from 'three/addons/loaders/DRACOLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { machines } from './machines.js';

const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
const ease = (v, a, b) => { const k = clamp((v - a) / (b - a)); return k * k * (3 - 2 * k); };
const RAD = Math.PI / 180, calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
let phone = innerWidth < 820;

// ---------- one renderer, one light set, one small scene per machine ----------
const canvas = document.querySelector('#stage');
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'high-performance' });
renderer.setClearColor(0xffffff, 0); renderer.toneMapping = THREE.NeutralToneMapping; renderer.toneMappingExposure = 0.88;
renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFShadowMap; renderer.autoClear = false; renderer.setScissorTest(true);
const environment = new THREE.PMREMGenerator(renderer).fromScene(new RoomEnvironment(), 0.03).texture;
const loader = new GLTFLoader().setDRACOLoader(new DRACOLoader().setDecoderPath('/draco/'));

// a model without a motion file: `moves` in machines.js says which part turns (degrees) or slides (in the model's own units)
const plain = spec => ({ driver: { range: [0, 360], start: 0, period: 360 }, joints: Object.fromEntries(Object.entries(spec.moves).map(([part, m]) => [part, { type: m.slide === undefined ? 'revolute' : 'prismatic', axis: m.axis ?? [0, 1, 0], ratio: m.slide === undefined ? m.turn ?? 1 : m.slide / 360 }])) });

// ---------- a machine: its joints, its burst, its floor ----------
class Machine {
  constructor(spec, el) {
    Object.assign(this, { spec, el, panel: el.querySelector('.panel'), text: el.querySelector('.text'), beats: [...el.querySelectorAll('.beat')], dots: [...el.querySelectorAll('.dots i')], slider: el.querySelector('input'), button: el.querySelector('button[aria-pressed]:not(.modes button)') });
    this.drive = 0; this.total = 0; this.way = 1; this.apart = 0; this.turn = 0; this.spin = 0; this.p = 0; this.held = 0; this.fit = 1; this.shift = new THREE.Vector2(); this.aim = new THREE.Vector2(); this.forced = null; this.ready = false;
    this.scene = new THREE.Scene(); this.scene.environment = environment; this.scene.environmentIntensity = 0.5;
    this.camera = new THREE.PerspectiveCamera(26, 1, 0.01, 100);
    this.pivot = new THREE.Group(); this.scene.add(this.pivot);
    this.slider.addEventListener('input', () => { this.held = 4; const to = this.slider.value / 1000 * this.span; this.total += to - this.drive; this.drive = to; });
    this.button.addEventListener('click', () => { this.forced = this.wantApart() > 0.5 ? 0 : 1; });
    let last = null;
    this.panel.addEventListener('pointerdown', e => { if (!e.target.closest('.hands, a')) { last = e.clientX; this.panel.setPointerCapture(e.pointerId); } });
    this.panel.addEventListener('pointermove', e => { if (last !== null) { this.turn += (e.clientX - last) * 0.45; last = e.clientX; } });
    for (const end of ['pointerup', 'pointercancel']) this.panel.addEventListener(end, () => { last = null; });
  }
  async load() {
    if (this.loading) return; this.loading = true;
    const [gltf, data] = await Promise.all([loader.loadAsync(`/models/${this.spec.id}.glb`), this.spec.moves ? plain(this.spec) : fetch(`/models/${this.spec.id}.json`).then(r => r.json())]);
    const model = gltf.scene; this.data = data; this.span = data.driver.range[1] - data.driver.range[0]; this.total = this.drive = data.driver.start - data.driver.range[0];
    model.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(model), size = box.getSize(new THREE.Vector3()), centre = box.getCenter(new THREE.Vector3());
    const unit = 1 / size.length(); this.size = size.clone().multiplyScalar(unit); this.unit = unit;
    // every part: where it rests, and which way it leaves
    this.nodes = []; const byNode = new Map(), k = new THREE.Vector3(...this.spec.burst);
    model.traverse(o => {
      if (o.isMesh) {
        o.castShadow = o.receiveShadow = true;
        const m = o.material; m.envMapIntensity = 1; if (m.transparent) { m.depthWrite = false; o.castShadow = false; }
      }
      if (!o.name || o === model) return;
      const joint = data.joints[o.name], own = new THREE.Box3();
      for (const q of [o, ...o.children]) if (q.isMesh && (q === o || !data.joints[q.name])) { q.geometry.computeBoundingBox(); own.union(q.geometry.boundingBox.clone().applyMatrix4(q.matrixWorld)); }
      const n = { o, joint, name: o.name, at: o.position.clone(), rot: o.quaternion.clone(), scale: o.scale.clone(), axis: new THREE.Vector3(...(joint?.axis ?? [0, 0, 1])), mid: own.isEmpty() ? null : own.getCenter(new THREE.Vector3()), move: new THREE.Vector3(), out: new THREE.Vector3() };
      this.nodes.push(n); byNode.set(o, n);
    });
    const turn = new THREE.Quaternion(), grow = new THREE.Vector3(), seen = new Map(), most = size.length() * 0.42;
    const leave = mid => { const v = mid.clone().sub(centre).multiply(k), far = v.length(); return far ? v.multiplyScalar(most * Math.tanh(far / most) / far) : v; };   // nothing flies out of the picture
    for (const n of this.nodes) {   // parents come before children
      const up = byNode.get(n.o.parent);
      const by = n.mid && this.nodes.find(q => q.name === this.spec.near?.[n.name]);   // a grip stays by its handle
      if (by) n.out.copy(leave(by.mid)).add(n.mid.clone().sub(by.mid).multiplyScalar(0.18)); else n.out.copy(n.mid ? leave(n.mid) : up?.out ?? n.out);
      if (n.mid) {   // parts that share one centre line would leave as one lump: give each the next place along it
        const key = n.out.toArray().map(v => Math.round(v / size.length() * 40)).join(); const c = seen.get(key) ?? 0; seen.set(key, c + 1);
        const axis = n.axis.clone().transformDirection(n.o.matrixWorld); if (c) n.out.addScaledVector(axis, (c % 2 ? 1 : -1) * Math.ceil(c / 2) * size.length() * 0.035);
      }
      n.move.copy(n.out).sub(up?.out ?? new THREE.Vector3());
      n.o.parent.matrixWorld.decompose(new THREE.Vector3(), turn, grow); n.move.applyQuaternion(turn.invert()).divideScalar(grow.x || 1);
    }
    this.pins = this.spec.parts.map(([name]) => this.nodes.find(n => n.name === name));
    if (this.pins.some(m => !m)) console.error(this.spec.id, 'part not found', this.spec.parts.filter((_, i) => !this.pins[i]).map(p => p[0]));
    this.pins.forEach((m, i) => {   // a ring has nothing in its middle: its number goes on the rim
      if (!m) return; let at = m.mid;
      if (this.spec.parts[i][3] === 'rim') { const g = m.o.isMesh ? m.o : m.o.children.find(c => c.isMesh), p = g.geometry.attributes.position, v = new THREE.Vector3(); at = null; for (let q = 0; q < p.count; q++) { v.fromBufferAttribute(p, q).applyMatrix4(g.matrixWorld); if (!at || v.y > at.y) at = v.clone(); } }
      m.dot = m.o.worldToLocal(at.clone());
    });
    const holder = new THREE.Group(); holder.scale.setScalar(unit); holder.position.copy(centre).multiplyScalar(-unit); holder.add(model); this.pivot.add(holder);
    // how much room it needs whole and apart
    const wide = new THREE.Box3(); for (const n of this.nodes) if (n.mid) wide.expandByPoint(n.mid.clone().add(n.out).sub(centre).multiplyScalar(unit));
    const w = wide.getSize(new THREE.Vector3()); this.wide = w.max(this.size);
    // light and floor
    const key = new THREE.DirectionalLight('#fff6ea', 2.7); key.position.set(-0.8, 2.3, 1.2); key.castShadow = true; key.shadow.mapSize.setScalar(phone ? 1024 : 2048);
    Object.assign(key.shadow.camera, { left: -0.9, right: 0.9, top: 0.9, bottom: -0.9, near: 0.3, far: 4.5 }); key.shadow.bias = -0.0004; key.shadow.normalBias = 0.002; key.shadow.radius = 5;
    const fill = new THREE.DirectionalLight('#dfeaff', 0.7); fill.position.set(1.6, 0.7, 0.8);
    this.floor = new THREE.Mesh(new THREE.PlaneGeometry(8, 8), new THREE.ShadowMaterial({ opacity: 0.2 })); this.floor.rotation.x = -Math.PI / 2; this.floor.position.y = -this.size.y / 2 - 0.001; this.floor.receiveShadow = true;
    this.scene.add(key, fill, this.floor);
    if (this.spec.ground) {   // lines on the floor, 10 cm apart, that pass under whatever walks or rolls
      const gap = 0.1 * unit, n = Math.ceil(1 / gap), geo = new THREE.PlaneGeometry(0.0022, 1), lay = new THREE.Group(); this.gap = gap; this.lines = new THREE.Group();
      for (let i = -n; i <= n; i++) { const l = new THREE.Mesh(geo, new THREE.MeshBasicMaterial({ color: '#7d8f9c', transparent: true, depthWrite: false })); l.rotation.x = -Math.PI / 2; l.position.x = i * gap; this.lines.add(l); }
      lay.add(this.lines); lay.position.y = this.floor.position.y + 0.0005; if (this.spec.ground[0] === 'z') lay.rotation.y = -Math.PI / 2; this.pivot.add(lay);
    }
    if (data.modes) this.modes(data);
    this.pose(); await renderer.compileAsync(this.scene, this.camera);
    renderer.setViewport(0, 0, 8, 8); renderer.setScissor(0, 0, 1, 1); renderer.render(this.scene, this.camera); this.ready = true;   // sends it to the graphics card now, not in the middle of a scroll
  }
  modes(data) {
    const box = this.el.querySelector('.modes'); this.mode = data.modes.find(m => m.key === data.default_mode);
    box.innerHTML = data.modes.map(m => `<button type="button" data-key="${m.key}">${m.title.replaceAll('うで', '赤いうで').replaceAll('太陽歯車', '黄色').replaceAll('外の歯車', '緑')}</button>`).join('');
    const mark = () => box.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', b.dataset.key === this.mode.key));
    box.addEventListener('click', e => { const b = e.target.closest('button'); if (b) { this.mode = data.modes.find(m => m.key === b.dataset.key); this.forced = 0; mark(); } }); mark();
  }
  // how far a joint has moved from rest, for a driver that has moved by d
  moved(j, d) {
    if (this.mode && j.name in this.mode.set) return this.mode.set[j.name] - (j.rest ?? 0);
    if (j.control) return 0;
    if (j.ratio_by_mode) return j.ratio_by_mode[this.mode.key] * d;
    if (!j.table) return (j.ratio ?? 0) * d;
    const P = j.period ?? this.data.driver.period, turns = Math.floor(d / P), x = (d / P - turns) * (j.table.length - 1), i = Math.min(Math.floor(x), j.table.length - 2), f = x - i;
    if (j.type === 'path') return { at: j.table[i].map((v, q) => v + (j.table[i + 1][q] - v) * f), shown: j.shown[Math.round(x)] };
    return j.table[i] + (j.table[i + 1] - j.table[i]) * f + turns * (j.per_cycle ?? 0);
  }
  pose() {
    const zero = this.data.driver.range[0] - this.data.driver.start, up = this.spec.up, q = new THREE.Quaternion(), v = new THREE.Vector3();
    for (const n of this.nodes) {
      const { o, joint: j } = n; o.position.copy(n.at);
      if (j) {
        const d = zero + (up && !up.includes(n.name) ? this.total : this.drive), m = this.moved(j, d);   // winding up lifts the weight and leaves the legs alone
        if (j.type === 'revolute') o.quaternion.copy(n.rot).multiply(q.setFromAxisAngle(n.axis, m * RAD));
        else if (j.type === 'prismatic') o.position.add(v.copy(n.axis).multiplyScalar(m).applyQuaternion(n.rot));
        else if (j.type === 'stretch') o.scale.z = n.scale.z * (j.at_start + j.per_unit * d);
        else if (j.type === 'path') { o.position.fromArray(m.at); o.visible = !!m.shown && this.apart < 0.02; }
      }
      if (this.apart > 0) o.position.addScaledVector(n.move, this.apart);
    }
  }
  wantApart() { return this.forced ?? ease(this.p, 0.2, 0.34) * (1 - ease(this.p, 0.52, 0.61)); }
  // stage: the free part of the panel, in px
  stage(W, H) { return phone ? { x: W / 2, y: H * 0.33, w: W * 1.06, h: H * 0.5 } : { x: this.el.classList.contains('flip') ? W * 0.32 : W * 0.68, y: H * (this.mode ? 0.445 : 0.5), w: W * 0.6, h: H * (this.mode ? 0.7 : 0.84) }; }
  frame(dt, mouse, rolled) {
    const r = this.el.getBoundingClientRect(), H = innerHeight, W = document.documentElement.clientWidth;
    const near = r.top < H * 2.2 && r.bottom > -H; if (near) this.load();
    const own = this.panel.getBoundingClientRect().top, top = this.spec === machines[0] ? Math.min(own, 0) : own; this.top = top;   // the first machine is there from the top of the page
    this.seen = top < H && top > -H;
    if (!this.seen) { if (r.top > H || r.bottom < 0) { this.forced = null; } return; }
    const goal = clamp(-r.top / Math.max(1, r.height - H)); this.p += (goal - this.p) * (calm ? 1 : 1 - Math.exp(-dt * 7));
    if (this.forced !== null && Math.abs(goal - (this.at ??= goal)) > 0.12) { this.forced = null; } if (this.forced === null) this.at = goal;
    const beat = this.p < 0.27 ? 0 : this.p < 0.6 ? 1 : this.p < 0.8 ? 2 : 3; if (beat !== this.beat) { this.beat = beat; this.el.dataset.at = beat; this.beats.forEach((b, i) => { b.classList.toggle('on', i === beat); b.toggleAttribute('data-web3d-text', i === beat); }); }
    if (!this.ready) return;
    // keep moving
    this.apart += (this.wantApart() - this.apart) * (1 - Math.exp(-dt * 6)); if (this.apart < 0.001) this.apart = 0;
    const { run, speed } = this.spec; this.held -= dt;
    if (this.held <= 0 && !calm) {
      const step = dt * speed * (1 - 0.75 * this.apart);
      const from = this.drive;
      if (run === 'there' && this.apart > 0.2) this.drive *= Math.exp(-dt * 3);
      else if (run === 'on') this.drive += step + rolled * speed * 0.004;
      else { this.drive += this.way * step * (run === 'wind' && this.way < 0 ? 7 : 1); if (this.drive >= this.span) { this.drive = this.span; this.rest = (this.rest ?? 0) + dt; } else if (this.drive <= 0) { this.drive = 0; this.rest = (this.rest ?? 0) + dt; } if (this.rest > 0.9) { this.rest = 0; this.way *= -1; } }
      if (this.way > 0 || run !== 'wind') this.total += this.drive - from;
      if (document.activeElement !== this.slider) this.slider.value = (this.drive % (this.span + 0.001)) / this.span * 1000;
    }
    this.pose();
    const on = this.apart > 0.5; if (on !== this.on) { this.on = on; this.button.textContent = on ? '組み立てる' : 'ばらす'; this.button.setAttribute('aria-pressed', on); this.el.classList.toggle('apart', on); }
    // it leans to the pointer, breathes, and the scroll walks round it
    this.clock = (this.clock ?? 0) + dt; const sway = calm ? 0 : Math.sin(this.clock * 0.55) * 5;
    this.spin += (this.turn - this.spin) * (1 - Math.exp(-dt * 9));
    this.lean ??= new THREE.Vector2(); this.lean.lerp(mouse, 1 - Math.exp(-dt * 5));
    this.pivot.rotation.set(this.lean.y * 0.14, (-this.spec.yaw + (this.p - 0.15) * (this.spec.yaw < 0 ? -62 : 62) + sway + this.spin + (this.spec.look ?? 0) * this.apart) * RAD + this.lean.x * 0.42, 0);
    this.floor.material.opacity = 0.2 * (1 - this.apart);
    if (this.lines) {
      const gone = this.total / 360 * this.spec.ground[1] / 1000 * this.unit; this.lines.position.x = -(((gone % this.gap) + this.gap) % this.gap);
      for (const l of this.lines.children) l.material.opacity = 0.38 * (1 - this.apart) * Math.max(0, 1 - Math.abs(l.position.x + this.lines.position.x) / 0.8);
    }
    // camera: fit what has to be seen into the stage
    const s = this.stage(W, H), t = Math.tan(this.camera.fov * RAD / 2), mix = (a, b) => a + (b - a) * this.apart;
    const across = mix(Math.hypot(this.size.x, this.size.z), Math.hypot(this.wide.x, this.wide.z) * 0.86), high = mix(this.size.y + (phone ? 0.16 : 0.3) * Math.hypot(this.size.x, this.size.z), this.wide.y + 0.25 * this.wide.z);
    const dist = this.fit * Math.max(high / (2 * t * s.h / H), across / (2 * t * s.w / H)) * 1.04 + this.fit * across * 0.3, e = (this.spec.tilt + 5 * this.apart) * RAD;
    this.camera.aspect = W / H; this.camera.position.set(0, Math.sin(e) * dist, Math.cos(e) * dist); this.camera.lookAt(0, 0, 0);
    this.camera.setViewOffset(W, H, W / 2 - s.x + this.shift.x, H / 2 - s.y + this.shift.y, W, H);
    // measured now and then on the screen itself: everything stays inside the stage and fills most of it
    if ((this.tick = (this.tick ?? 0) + 1) % 5 === 0) {
      this.camera.updateMatrixWorld(true); const b = this.box(), full = Math.max(b.width / (s.w * (phone ? 0.84 : 0.9)), b.height / (s.h * 0.95)); this.aim.set(b.left + b.width / 2 - s.x, b.top - this.top + b.height / 2 - s.y);
      this.want = full > 1 || full < 0.88 ? clamp(this.fit * full * 1.04, 0.55, 2.2) : this.want ?? this.fit; if (this.aim.length() < s.w * 0.02) this.aim.set(0, 0); this.aim.add(this.shift);
    }
    if (this.want) { const k = 1 - Math.exp(-dt * 3.5); this.fit += (this.want - this.fit) * k; this.shift.lerp(this.aim, k); }
    // numbers on the parts
    if (this.apart > 0.4) {
      this.scene.updateMatrixWorld(true); this.camera.updateMatrixWorld(true); const v = new THREE.Vector3();
      const at = this.pins.map(m => { v.copy(m.dot).applyMatrix4(m.o.matrixWorld).project(this.camera); return [(v.x + 1) / 2 * W, (1 - v.y) / 2 * H]; }), gap = phone ? 25 : 32;
      for (let n = 0; n < 6; n++) for (let a = 0; a < at.length; a++) for (let b = 0; b < a; b++) {   // numbers make room for each other
        const x = at[a][0] - at[b][0] || 0.1, y = at[a][1] - at[b][1], d = Math.hypot(x, y); if (d < gap) { const k = (gap - d) / 2 / d; at[a][0] += x * k; at[a][1] += y * k; at[b][0] -= x * k; at[b][1] -= y * k; }
      }
      at.forEach(([x, y], i) => { this.dots[i].style.transform = 'translate(' + x.toFixed(1) + 'px, ' + y.toFixed(1) + 'px)'; });
    }
    renderer.setViewport(0, -top, W, H); renderer.setScissor(0, clamp(-top, 0, H), W, clamp(top < 0 ? H + top : H - top, 0, H)); renderer.clearDepth(); renderer.render(this.scene, this.camera);
  }
  box() {   // its box on the screen, whole or apart
    const v = new THREE.Vector3(), W = document.documentElement.clientWidth, H = innerHeight; let l = 1e9, t = 1e9, r = -1e9, b = -1e9; this.scene.updateMatrixWorld(true);
    for (const n of this.nodes) if (n.mid) for (const c of (n.corners ??= this.corners(n))) { v.copy(c).applyMatrix4(n.o.matrixWorld).project(this.camera); const x = (v.x + 1) / 2 * W, y = (1 - v.y) / 2 * H + this.top; l = Math.min(l, x); r = Math.max(r, x); t = Math.min(t, y); b = Math.max(b, y); }
    return { left: l, top: t, width: r - l, height: b - t };
  }
  corners(n) { const g = (n.o.isMesh ? n.o : n.o.children.find(c => c.isMesh))?.geometry; if (!g) return []; g.computeBoundingBox(); const { min, max } = g.boundingBox; return [0, 1, 2, 3, 4, 5, 6, 7].map(i => new THREE.Vector3(i & 1 ? max.x : min.x, i & 2 ? max.y : min.y, i & 4 ? max.z : min.z)); }
}

// ---------- page ----------
const all = machines.map(m => new Machine(m, document.getElementById(m.id)));
const mouse = new THREE.Vector2(), links = [...document.querySelectorAll('nav a')], intro = document.querySelector('.intro');
addEventListener('pointermove', e => { if (e.pointerType === 'mouse') mouse.set(e.clientX / innerWidth * 2 - 1, e.clientY / innerHeight * 2 - 1); }, { passive: true });
function resize() { phone = innerWidth < 820; renderer.setPixelRatio(Math.min(devicePixelRatio, phone ? 1.75 : 2)); renderer.setSize(document.documentElement.clientWidth, innerHeight, false); }
addEventListener('resize', resize); resize();
let before = performance.now(), was = scrollY, fps = 60, here = null;
function loop(now) {
  const ms = now - before, dt = Math.min(ms / 1000, 0.05); before = now; if (ms > 0) fps += (1000 / ms - fps) * 0.05;
  const rolled = clamp(scrollY - was, -60, 60); was = scrollY;
  renderer.setScissor(0, 0, innerWidth, innerHeight); renderer.clear();
  for (const m of all) m.frame(dt, mouse, rolled);
  if (intro) intro.style.opacity = phone ? clamp(1 - scrollY / (innerHeight * 0.1), 0, 1) : 1;   // on a phone the opening text is gone before it reaches the machine
  const main = all.filter(m => m.seen).sort((a, b) => Math.abs(a.top) - Math.abs(b.top))[0] ?? null;
  if (main !== here) { here = main; links.forEach(a => { const on = main && a.hash === `#${main.spec.id}`; a.toggleAttribute('aria-current', !!on); if (on) a.parentElement.scrollTo({ left: a.offsetLeft - a.parentElement.clientWidth / 2 + a.offsetWidth / 2, behavior: 'smooth' }); }); }
}
renderer.setAnimationLoop(loop);
window.__web3d = { all, state: () => ({ ready: !!here?.ready || !here, fps, opacity: here ? 1 : 0, section: here?.spec.id ?? null, object: here?.spec.id ?? null, screenBox: here?.ready ? here.box() : null }) };

// the rest of the machines come in one at a time while nobody is waiting for them
const first = all.find(m => m.spec.id === location.hash.slice(1)) ?? all[0];
first.load().then(async () => { for (const m of [...all].sort((a, b) => Math.abs(all.indexOf(a) - all.indexOf(first)) - Math.abs(all.indexOf(b) - all.indexOf(first)))) { await new Promise(r => (window.requestIdleCallback ?? setTimeout)(r, { timeout: 900 })); await m.load(); } });
