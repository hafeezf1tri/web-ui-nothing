"use strict";
/* homelab-hud frontend. Samples arrive once a second over /events. The display
   runs a little over a second behind, so there are always two real samples to
   draw between: motion is smooth and never guesses ahead of the data.
   Options: ?fps=30 caps the frame rate on weak GPUs. */

const $ = (sel, root = document) => root.querySelector(sel);
const css = getComputedStyle(document.documentElement);
const C = Object.fromEntries(["cpu", "net", "disk", "line", "track", "void", "ink", "ink-3"].map(
  k => [k, css.getPropertyValue("--" + k).trim()]));
const FONT = getComputedStyle(document.body).fontFamily;
const DELAY = 1250;            // ms the display runs behind the newest sample
const GAP = 3500;              // ms without data before a line breaks
const KEEP = 305000;           // ms of history held in memory
const METRICS = ["cpu", "mem", "net_in", "net_out", "disk_r", "disk_w"];
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const fps = Number(new URLSearchParams(location.search).get("fps")) || 0;

const hosts = new Map();
let span = 120000;             // ms of history drawn
let skew = null;               // server clock minus browser clock
let serverUp = false;
let build = null;              // frontend version this page was loaded with

// -- formatting ---------------------------------------------------------------

const ok = v => v !== null && v !== undefined && !Number.isNaN(v);

function rate(v) {
  if (!ok(v)) return "–";
  if (v < 1e3) return Math.round(v) + " B/s";
  const [n, u] = v < 999.5e3 ? [v / 1e3, "KB/s"] : v < 999.5e6 ? [v / 1e6, "MB/s"] : [v / 1e9, "GB/s"];
  return (n < 10 ? n.toFixed(1) : Math.round(n)) + " " + u;
}

function ram(used, max) {
  if (!ok(used)) return "–";
  const g = 1024 ** 3, small = (max || used) < g;
  const f = v => small ? Math.round(v / 1024 ** 2) : v / g >= 100 ? Math.round(v / g) : (v / g).toFixed(1);
  const limit = max && (small ? Math.round(max / 1024 ** 2) : +(max / g).toFixed(1));
  return f(used) + (max ? " / " + limit : "") + (small ? " MB" : " GB");
}

function duration(s) {
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s / 3600) % 24, m = Math.floor(s / 60) % 60;
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
}

const two = n => String(n).padStart(2, "0");
const pct = v => !ok(v) ? "–" : v < 9.95 ? v.toFixed(1) : String(Math.round(v));
function text(el, s) { if (el.textContent !== s) el.textContent = s; }

// -- time series ------------------------------------------------------------------

/* One clock array plus one value array per metric; NaN marks "no data". */
class Series {
  constructor() { this.t = []; this.v = Object.fromEntries(METRICS.map(m => [m, []])); }

  push(t, src) {
    if (this.t.length && t <= this.t[this.t.length - 1]) return;
    this.t.push(t);
    for (const m of METRICS) this.v[m].push(src[m] ?? NaN);
    let drop = 0;
    while (this.t[drop] < t - KEEP) drop++;
    if (drop > 30) { this.t.splice(0, drop); for (const m of METRICS) this.v[m].splice(0, drop); }
  }

  /** Index of the last sample at or before t, or -1. */
  index(t) {
    let lo = 0, hi = this.t.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (this.t[mid] <= t) lo = mid + 1; else hi = mid; }
    return lo - 1;
  }

  /** Value at time t, interpolated; NaN inside a gap. */
  at(m, t) {
    const i = this.index(t), v = this.v[m];
    if (i < 0 || t - this.t[i] > GAP) return NaN;
    if (i + 1 >= this.t.length) return v[i];
    const dt = this.t[i + 1] - this.t[i];
    if (dt > GAP || Number.isNaN(v[i + 1])) return v[i];
    if (Number.isNaN(v[i])) return NaN;
    return v[i] + (v[i + 1] - v[i]) * (t - this.t[i]) / dt;
  }

  mean(m, from, to) {
    let sum = 0, n = 0;
    for (let i = this.t.length - 1; i >= 0 && this.t[i] >= from; i--)
      if (this.t[i] <= to && ok(this.v[m][i])) { sum += this.v[m][i]; n++; }
    return n ? sum / n : NaN;
  }
}

// -- canvas ------------------------------------------------------------------------

const sizes = new ResizeObserver(entries => {
  for (const e of entries) {
    const p = e.target.painter, r = devicePixelRatio || 1;
    p.w = e.contentRect.width; p.h = e.contentRect.height;
    e.target.width = Math.round(p.w * r); e.target.height = Math.round(p.h * r);
    p.g.setTransform(r, 0, 0, r, 0, 0);
  }
});

class Painter {
  constructor(canvas) {
    this.canvas = canvas; this.g = canvas.getContext("2d"); this.w = this.h = 0;
    canvas.painter = this; sizes.observe(canvas);
  }
  destroy() { sizes.unobserve(this.canvas); }
}

const SCALES = [1e5, 1e6, 1e7, 1e8, 1e9].flatMap(v => [v, 2 * v, 5 * v]).concat(1e10);
const HEAD = 7;                // px kept free on the right for the live dot

/* A scrolling trace. `up` fills upward from the baseline; `down`, if given, is
   mirrored below it on the same scale. */
class Trace extends Painter {
  constructor(canvas, series, color, up, down, fixed) {
    super(canvas);
    Object.assign(this, { series, color, up, down, fixed, scale: fixed || SCALES[0] });
    this.name = up.startsWith("net") ? "net" : "disk";
  }

  draw(now, hover) {
    const { g, w, h, series: s } = this;
    if (w < 10 || h < 8) return;
    g.clearRect(0, 0, w, h);
    const right = w - HEAD, from = now - span;
    const x = t => right - (now - t) / span * right;
    const first = Math.max(0, s.index(from)), last = s.index(now);

    if (!this.fixed) {         // step through round scales, easing between them
      let peak = 0;
      for (const m of [this.up, this.down])
        for (let i = first; i <= last; i++) if (s.v[m][i] > peak) peak = s.v[m][i];
      const want = SCALES.find(v => v >= peak) || peak;
      this.scale = calm.matches ? want : this.scale + (want - this.scale) * .12;
      this.label = `${this.name} ±${rate(want).replace(".0", "")}`;
    }
    const base = this.down ? Math.round(h / 2) : h - 2;
    const reach = this.down ? base - 4 : base - 5;

    g.strokeStyle = C.line; g.lineWidth = 1; g.beginPath();
    const rules = this.down ? [base] : [base, base - reach / 2, base - reach];
    for (const y of rules) { g.moveTo(0, Math.round(y) + .5); g.lineTo(right, Math.round(y) + .5); }
    g.stroke();

    this.line(this.up, -1, base, reach, x, from, first, last, now);
    if (this.down) this.line(this.down, 1, base, reach, x, from, first, last, now);

    if (this.label && h > 34) {
      const size = Math.max(10, Math.min(innerHeight / 83, h * .2));
      g.font = `${size}px ${FONT}`; g.textBaseline = "top";
      g.globalAlpha = .8; g.fillStyle = C.void;       // keep it legible over a trace
      g.fillRect(0, 0, g.measureText(this.label).width + 4, size + 2);
      g.globalAlpha = 1; g.fillStyle = C["ink-3"]; g.fillText(this.label, 0, 1);
    }
    if (hover) {
      const hx = Math.round(x(hover)) + .5;
      g.strokeStyle = C["ink-3"]; g.beginPath(); g.moveTo(hx, 0); g.lineTo(hx, h); g.stroke();
    }
  }

  line(metric, sign, base, reach, x, from, first, last, now) {
    const { g, series: s, color } = this, v = s.v[metric];
    const y = val => base + sign * Math.min(1, val / this.scale) * reach;
    const path = new Path2D(), fill = new Path2D();
    let open = false, px = 0, py = base;
    const close = () => { if (open) { fill.lineTo(px, base); fill.closePath(); open = false; } };
    const point = (cx, cy) => {
      if (open) { path.lineTo(cx, cy); fill.lineTo(cx, cy); }
      else { path.moveTo(cx, cy); fill.moveTo(cx, base); fill.lineTo(cx, cy); open = true; }
      px = cx; py = cy;
    };
    for (let i = first; i <= last; i++) {
      if (!ok(v[i])) { close(); continue; }
      if (i > first && s.t[i] - s.t[i - 1] > GAP) close();
      if (s.t[i] < from) {     // clip the segment that crosses the left edge
        const edge = s.at(metric, from);
        if (ok(edge)) point(0, y(edge));
      } else point(x(s.t[i]), y(v[i]));
    }
    const live = s.at(metric, now);
    if (ok(live)) point(x(now), y(live));
    close();
    const wash = g.createLinearGradient(0, base + sign * reach, 0, base);
    wash.addColorStop(0, color + "90"); wash.addColorStop(1, color + "14");
    g.fillStyle = wash; g.fill(fill);
    g.strokeStyle = color; g.lineJoin = "round";
    g.globalAlpha = .22; g.lineWidth = 5; g.stroke(path);        // glow
    g.globalAlpha = 1; g.lineWidth = 1.75; g.stroke(path); g.fillStyle = color;
    if (ok(live)) {
      g.globalAlpha = .28; g.beginPath(); g.arc(px, py, 6.5, 0, 7); g.fill();
      g.globalAlpha = 1; g.beginPath(); g.arc(px, py, 3, 0, 7); g.fill();
    }
  }
}

/* The host instrument: falling code, one lane per CPU thread. Each lane fills
   from the bottom with that thread's load, and busier threads rain faster. */
const GLYPHS = "0123456789ABCDEF<>[]{}/\\|=+-*#$%&:;?";
const glyph = () => GLYPHS[Math.random() * GLYPHS.length | 0];

class Rain extends Painter {
  constructor(canvas) { super(canvas); this.load = []; this.columns = []; }

  /** Split the width into lanes, each a few characters wide. */
  shape(lanes) {
    const key = `${this.w}x${this.h}x${lanes}`;
    if (key === this.key) return;
    this.key = key;
    this.size = Math.max(9, Math.min(innerHeight / 72, this.h / 5));
    this.step = this.size * .62;
    this.lane = this.w / lanes;
    this.wide = Math.max(1, Math.floor((this.lane - 4) / this.step));
    this.rows = Math.max(2, Math.floor((this.h - this.size) / this.size));
    this.columns = Array.from({ length: lanes * this.wide }, () => ({
      drop: -Math.random() * this.rows * 2, pace: .6 + Math.random() * .8,
      cells: Array.from({ length: this.rows }, glyph) }));
  }

  draw(dt, target) {
    const { g, w, h } = this, lanes = target.length;
    if (w < 40 || h < 24 || !lanes) return;
    this.shape(lanes);
    const ease = calm.matches ? 1 : 1 - Math.exp(-dt / 220), { size, step, rows } = this;
    g.clearRect(0, 0, w, h);
    g.font = `${size}px ${FONT}`; g.textBaseline = "top"; g.textAlign = "center";
    for (let i = 0; i < lanes; i++) {
      const v = this.load[i] = (this.load[i] ?? 0) + (target[i] - (this.load[i] ?? 0)) * ease;
      const fill = v / 100 * rows, left = i * this.lane + (this.lane - this.wide * step) / 2;
      for (let k = 0; k < this.wide; k++) {
        const c = this.columns[i * this.wide + k], x = left + (k + .5) * step;
        if (!calm.matches) {
          c.drop += dt / 1000 * c.pace * (3 + v * .22);
          if (c.drop > rows + 7) { c.drop = -Math.random() * rows; c.pace = .6 + Math.random() * .8; }
          if (Math.random() < dt / 260) c.cells[Math.random() * rows | 0] = glyph();
        }
        for (let r = 0; r < rows; r++) {
          const behind = c.drop - r, height = rows - r;          // rows above the floor
          const solid = Math.min(1, Math.max(0, fill - height + 1));
          const tail = calm.matches || behind < 0 || behind > 7 ? 0 : 1 - behind / 7;
          const head = tail && behind < 1, alpha = Math.max(.07, solid * .95, tail * .5);
          g.globalAlpha = head ? .9 : alpha; g.fillStyle = head ? C.ink : C.cpu;
          g.fillText(c.cells[r], x, r * size);
        }
      }
      if (this.lane > size * 1.1) {
        g.globalAlpha = 1; g.fillStyle = C["ink-3"];
        g.fillText(String(i), i * this.lane + this.lane / 2, rows * size + size * .12);
      }
    }
    g.globalAlpha = 1;
  }
}

// -- guests and hosts ----------------------------------------------------------------

const values = root => Object.fromEntries([...root.querySelectorAll("[data-v]")].map(e => [e.dataset.v, e]));

/** Fill in a labelled bar. `judge` turns it amber above 80% and red above 92%. */
function meter(root, name, used, max, judge) {
  const el = $(`[data-m="${name}"]`, root), f = ok(used) && max ? Math.min(1, used / max) : 0;
  text($("b", el), ram(used, max) + (f ? `  ${String(Math.round(f * 100)).padStart(3)}%` : ""));
  $(".bar i", el).style.transform = `scaleX(${f})`;
  el.classList.toggle("high", judge && f > .8 && f <= .92); el.classList.toggle("full", judge && f > .92);
}

class Guest {
  constructor(host, id) {
    this.host = host; this.id = id; this.series = new Series(); this.hoverX = null;
    const el = this.el = $("#t-guest").content.firstElementChild.cloneNode(true);
    this.v = values(el);
    this.traces = [
      new Trace($(".plot.cpu canvas", el), this.series, C.cpu, "cpu", null, 100),
      new Trace($(".plot.net canvas", el), this.series, C.net, "net_out", "net_in"),
      new Trace($(".plot.disk canvas", el), this.series, C.disk, "disk_r", "disk_w")];
    el.addEventListener("pointermove", e => {
      const c = e.target.closest("canvas"); if (!c) { this.hoverX = null; return; }
      const r = c.getBoundingClientRect();
      this.hoverX = Math.min(1, Math.max(0, (e.clientX - r.left) / (r.width - HEAD)));
    });
    el.addEventListener("pointerleave", () => { this.hoverX = null; });
    el.addEventListener("keydown", e => {      // arrow keys do what the pointer does
      const d = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (d) { this.hoverX = Math.min(1, Math.max(0, (this.hoverX ?? 1) + d * 1000 / span)); e.preventDefault(); }
      else if (e.key === "Escape") this.hoverX = null;
    });
    el.addEventListener("blur", () => { this.hoverX = null; });
  }

  push(t, s) {
    const meta = this.host.meta.guests[this.id] || {};
    this.type = s.type; this.seen = t;
    const cores = meta.cores || s.cores || this.host.threads;
    this.memMax = s.mem_max || meta.mem_max || null; this.cores = s.cores;
    // The agent reports cores in use; show the share of what the guest is given.
    this.series.push(t, { ...s, cpu: ok(s.cpu) && cores ? Math.min(100, s.cpu / cores * 100) : NaN });
  }

  describe() {
    const meta = this.host.meta.guests[this.id] || {}, el = this.el;
    const kind = `${this.type === "qemu" ? "VM" : "CT"} ${this.id}`, cores = meta.cores || this.cores;
    text($(".label", el), meta.name || kind);
    const up = meta.uptime ? meta.uptime + (Date.now() - this.host.metaAt) / 1000 : 0;
    text($(".sub", el), [meta.name && meta.name !== kind && kind, up && `up ${duration(up)}`].filter(Boolean).join(", "));
    text($(".size", el), [cores && `${+cores.toFixed(1)} core${cores === 1 ? "" : "s"}`,
      meta.disk && `${Math.round(meta.disk / 1024 ** 3)} GB disk`].filter(Boolean).join(", "));
    text($(".ip", el), meta.ip || "");
  }

  hoverTime(now) { return this.hoverX === null ? null : now - (1 - this.hoverX) * span; }

  readout(now) {
    const h = this.hoverTime(now), t = h || now, s = this.series;
    const mem = s.at("mem", t);
    text(this.v.cpu, pct(s.at("cpu", t)));
    meter(this.el, "ram", mem, this.memMax, this.type === "lxc");
    for (const m of ["net_in", "net_out", "disk_r", "disk_w"]) text(this.v[m], rate(s.at(m, t)));
    const ago = $(".ago", this.el);
    ago.hidden = !h;
    if (h) text(ago, `${Math.round((now - h) / 1000)}s ago`);
    // VM memory is the host's view and normally sits near the limit, so only
    // containers get a RAM warning.
    const flag = $(".flag", this.el);
    const why = s.mean("cpu", now - 10000, now) > 90 ? "CPU high"
      : this.type === "lxc" && this.memMax && mem / this.memMax > .95 ? "RAM nearly full" : "";
    flag.hidden = !why; text(flag, why);
  }

  destroy() { this.traces.forEach(t => t.destroy()); this.el.remove(); }
}

class Host {
  constructor(h) {
    this.id = h.id; this.label = h.label; this.link = h.link;
    this.series = new Series(); this.guests = new Map(); this.threads = 0; this.last = null;
    const el = this.el = $("#t-host").content.firstElementChild.cloneNode(true);
    this.v = values(el);
    text($(".label", el), h.label);
    this.rain = new Rain($(".rain canvas", el));
    this.traces = [
      new Trace($(".plot.net canvas", el), this.series, C.net, "net_out", "net_in"),
      new Trace($(".plot.disk canvas", el), this.series, C.disk, "disk_r", "disk_w")];
    this.setMeta(h.meta);
    for (const s of h.history) this.push(s);
  }

  setMeta(m) { this.meta = m; this.metaAt = Date.now(); }

  push(s) {
    this.last = s; this.threads = s.host.cores.length || this.threads;
    this.series.push(s.t, s.host);
    for (const [id, data] of Object.entries(s.guests)) {
      let g = this.guests.get(id);
      if (!g) { this.guests.set(id, g = new Guest(this, id)); this.changed = true; }
      g.push(s.t, data);
    }
  }

  /** Drop guests that stopped, keep cards in ID order, refresh names. */
  sync() {
    for (const [id, g] of this.guests)
      if (this.last && !(id in this.last.guests) && this.last.t - g.seen > 5000) {
        g.destroy(); this.guests.delete(id); this.changed = true;
      }
    const box = $(".guests", this.el);
    if (this.changed) {
      [...this.guests.values()].sort((a, b) => a.id - b.id).forEach(g => box.append(g.el));
      this.changed = false; layout();
    }
    for (const g of this.guests.values()) g.describe();
    const off = Object.entries(this.meta.guests).filter(([id, m]) => m.status !== "running" && !this.guests.has(id));
    text($(".stopped", this.el), off.length ? "Stopped: " + off.map(([, m]) => m.name).join(", ") : "");
    const n = this.guests.size;
    text($(".sub", this.el), `${n} guest${n === 1 ? "" : "s"} running`);
    this.describe();
    const lost = $(".lost", this.el);
    lost.hidden = this.link.ok;
    if (!this.link.ok) text($("span", lost), (this.last
      ? `Last sample ${duration((serverNow() - this.last.t) / 1000)} ago` : "Never connected") + ` (${this.link.error})`);
  }

  /** What the machine is: changes rarely, refreshed with the API. */
  describe() {
    const m = this.meta.specs || {}, h = this.last && this.last.host, gb = v => (v / 1024 ** 3).toFixed(1) + " GB";
    const cpu = m.cpu && m.cpu.replace(/\((R|TM)\)/gi, "").replace(/ (with|CPU|@|\d+-Core).*$/i, "");
    const rows = [["Address", m.ip, "ip"], ["CPU", cpu], ["Threads", m.threads && `${m.threads}, ${m.sockets} socket${m.sockets === 1 ? "" : "s"}`],
      ["Proxmox", m.pve && m.pve[0]], ["Kernel", m.kernel], ["Boot", m.boot && m.boot.toUpperCase()],
      ["IO delay", ok(m.iowait) && (m.iowait * 100).toFixed(2) + "%"], ["KSM shared", ok(m.ksm) && gb(m.ksm)],
      ["Uptime", h && duration(h.uptime)]].filter(r => r[1]);
    const box = $(".specs", this.el), key = JSON.stringify(rows);
    if (key !== this.specKey) {
      this.specKey = key;
      box.replaceChildren(...rows.flatMap(([k, v, cls]) => [["dt", k], ["dd", v]].map(([tag, value]) => {
        const e = document.createElement(tag); e.textContent = value; if (cls) e.className = cls; return e; })));
    }
    for (const [name, pair] of [["swap", m.swap], ["root", m.rootfs]]) {
      $(`[data-m="${name}"]`, this.el).hidden = !pair;
      if (pair) meter(this.el, name, pair[0], pair[1], true);
    }
  }

  readout(now) {
    const s = this.series, h = this.last && this.last.host;
    text(this.v.cpu, pct(s.at("cpu", now)));
    for (const m of ["net_in", "net_out", "disk_r", "disk_w"]) text(this.v[m], rate(s.at(m, now)));
    if (!h) return;
    meter(this.el, "ram", s.at("mem", now), h.mem_max, true);
    text(this.v.load, h.load.length ? h.load.map(x => x.toFixed(x < 10 ? 1 : 0)).join(" ") : "–");
    text(this.v.temp, ok(h.temp) ? Math.round(h.temp) + " °C" : "no sensor");
    $(".temp", this.el).classList.toggle("hot", h.temp >= 85);
  }

  draw(now, dt) {
    const s = this.series, h = this.last && this.last.host, live = ok(s.at("cpu", now));
    this.rain.draw(dt, h ? (live ? h.cores : h.cores.map(() => 0)) : []);
    for (const t of this.traces) t.draw(now);
    for (const g of this.guests.values()) {
      const hover = g.hoverTime(now);
      for (const t of g.traces) t.draw(now, hover);
    }
  }

  destroy() {
    this.rain.destroy(); this.traces.forEach(t => t.destroy());
    for (const g of this.guests.values()) g.destroy();
    this.el.remove();
  }
}

/** Pick each host's share of the height, then the column count whose cards come
    closest to a comfortable shape. */
function layout() {
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  const list = [...hosts.values()], weight = h => Math.sqrt(Math.max(3, h.guests.size));
  const total = list.reduce((n, h) => n + weight(h), 0);
  const H = $("#hosts").clientHeight;
  for (const h of list) {
    h.el.style.flexGrow = weight(h);
    const box = $(".guests", h.el), w = box.clientWidth, n = h.guests.size || 1;
    const height = Math.max(19 * rem, H * weight(h) / total);
    let best = 1, score = Infinity;
    for (let c = 1; c <= 8; c++) {
      const rows = Math.ceil(n / c), cw = w / c, ch = height / rows;
      if (c > 1 && cw < 22 * rem) break;
      const miss = Math.abs(Math.log(cw / ch / 1.7)) + (rows * c - n) * .12 + (ch < 13 * rem ? 2 : 0);
      if (miss < score) { score = miss; best = c; }
    }
    if (innerWidth > 1100) box.style.setProperty("--cols", best);
    const spare = Math.ceil(n / best) * best - n, top = [...h.guests.values()].sort((a, b) => (b.memMax || 0) - (a.memMax || 0))[0];
    for (const g of h.guests.values()) {
      const big = g === top && spare > 0 && n > 2;
      g.el.style.gridColumn = big ? `span ${spare + 1}` : ""; g.el.style.order = big ? -1 : "";
    }
  }
}

// -- activity log ------------------------------------------------------------------------

const VERBS = {
  qmstart: "Start", vzstart: "Start", qmshutdown: "Shut down", vzshutdown: "Shut down",
  qmstop: "Stop", vzstop: "Stop", qmreboot: "Reboot", vzreboot: "Reboot", qmreset: "Reset",
  qmsuspend: "Suspend", vzsuspend: "Suspend", qmresume: "Resume", vzresume: "Resume",
  vzdump: "Back up", qmrestore: "Restore", vzrestore: "Restore", qmcreate: "Create", vzcreate: "Create",
  qmdestroy: "Destroy", vzdestroy: "Destroy", qmclone: "Clone", vzclone: "Clone",
  qmsnapshot: "Snapshot", vzsnapshot: "Snapshot", qmdelsnapshot: "Delete snapshot of", vzdelsnapshot: "Delete snapshot of",
  qmrollback: "Roll back", vzrollback: "Roll back", qmconfig: "Reconfigure", vzconfig: "Reconfigure",
  qmmove: "Move disk of", move_volume: "Move disk of", resize: "Resize disk of", vncproxy: "Open console on", vzconsole: "Open console on",
};
const WHOLE = {
  vncshell: "Open node shell", termproxy: "Open terminal", aptupdate: "Refresh package lists", startall: "Start all guests",
  stopall: "Stop all guests", suspendall: "Suspend all guests", download: "Download file", imgcopy: "Copy image", imgdel: "Delete image",
  spiceshell: "Open node shell", push_file: "Copy a file into a container", pull_file: "Copy a file out of a container", zfscreate: "Create ZFS pool", acmerenew: "Renew certificate",
};

function sentence(task, host) {
  const guest = host.meta.guests[task.target], name = guest ? guest.name : task.target;
  if (task.type === "vzdump" && !name) return "Back up guests";
  if (VERBS[task.type]) return `${VERBS[task.type]} ${name}`.trim();
  if (task.type.startsWith("srv")) return `${{ srvstart: "Start", srvstop: "Stop", srvrestart: "Restart", srvreload: "Reload" }[task.type] || task.type} service${name && !guest ? " " + name : ""}`;
  return WHOLE[task.type] || `${task.type} ${name}`.trim();
}

const rows = new Map();
function renderLog() {
  const list = [], box = $("#log"), today = new Date().toDateString(), fresh = rows.size > 0;
  for (const h of hosts.values()) for (const t of h.meta.tasks) list.push([h, t]);
  list.sort((a, b) => b[1].start - a[1].start);
  list.length = Math.min(list.length, 40);
  const keep = new Set();
  list.forEach(([h, t], i) => {
    const key = h.id + t.id; keep.add(key);
    let li = rows.get(key);
    if (!li) {
      li = document.createElement("li");
      li.append(document.createElement("time"), document.createElement("p"), document.createElement("small"));
      if (fresh) li.classList.add("new");
      rows.set(key, li);
    }
    if (box.children[i] !== li) box.insertBefore(li, box.children[i] || null);
    const d = new Date(t.start * 1000), [time, p, small] = li.children;
    text(time, d.toDateString() === today ? `${two(d.getHours())}:${two(d.getMinutes())}`
      : d.toLocaleDateString(undefined, { month: "short", day: "numeric" }));
    time.title = d.toLocaleString();
    text(p, sentence(t, h));
    const running = !t.end, good = t.status === "OK", warn = /^WARNINGS/.test(t.status || "");
    for (const [c, on] of [["run", running], ["ok", !running && good], ["warn", !running && warn], ["err", !running && !good && !warn]])
      li.classList.toggle(c, on);
    const took = duration((t.end || serverNow() / 1000) - t.start);
    text(small, running ? `${h.label}, running ${took}`
      : `${h.label}, ${good ? took : warn ? t.status.toLowerCase() : "failed: " + (t.status || "unknown")}`);
  });
  for (const [key, li] of rows) if (!keep.has(key)) { li.remove(); rows.delete(key); }
}

// -- status bar -------------------------------------------------------------------------------

function renderLinks() {
  const items = [];
  if (!serverUp) items.push(["bad", "hud-server: reconnecting"]);
  for (const h of hosts.values()) {
    if (!h.link.ok) items.push(["bad", `${h.label} agent: ${h.link.error}`]);
    if (h.meta.ok === false) items.push(["bad", `${h.label} API: ${h.meta.error}`]);
    if (h.link.ok && h.meta.ok !== false) items.push(["ok", `${h.label} live`]);
  }
  const box = $("#links");
  while (box.children.length > items.length) box.lastChild.remove();
  items.forEach(([cls, msg], i) => {
    const el = box.children[i] || box.appendChild(document.createElement("span"));
    el.className = cls; text(el, msg);
  });
}

// -- event stream --------------------------------------------------------------------------------

const serverNow = () => Date.now() + (skew || 0);

function trackClock(t) {       // the fastest delivery seen is the best clock estimate
  const d = t - Date.now();
  skew = skew === null || Math.abs(d - skew) > 5000 ? d : Math.max(skew - .05, d);
}

function connect() {
  const es = new EventSource("/events");
  const on = (name, f) => es.addEventListener(name, e => f(JSON.parse(e.data)));
  on("hello", m => {
    if (build !== null && build !== m.build) return location.reload();
    build = m.build;
    for (const h of hosts.values()) h.destroy();
    hosts.clear(); $("#hosts").replaceChildren();
    skew = m.now - Date.now(); serverUp = true;
    $("#demo").hidden = !m.demo;
    for (const h of m.hosts) { const host = new Host(h); hosts.set(h.id, host); $("#hosts").append(host.el); }
    slow(); layout();
  });
  on("sample", s => { trackClock(s.t); hosts.get(s.h)?.push(s); });
  on("meta", m => { hosts.get(m.h)?.setMeta(m); slow(); });
  on("link", m => { const h = hosts.get(m.h); if (h) { h.link = m; slow(); } });
  es.onerror = () => {
    serverUp = false; renderLinks();
    if (es.readyState === EventSource.CLOSED) setTimeout(connect, 3000);
  };
}

// -- loops -----------------------------------------------------------------------------------------

/** Once a second: everything that does not need to be smooth. */
function slow() {
  const d = new Date();
  text($("#clock"), `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`);
  for (const h of hosts.values()) h.sync();
  renderLinks(); renderLog();
}

let lastFrame = 0, lastText = 0;
function frame(ts) {
  requestAnimationFrame(frame);
  const dt = ts - lastFrame;
  if (fps && dt < 1000 / fps - 4) return;
  lastFrame = ts;
  const now = serverNow() - DELAY, words = ts - lastText > 120;
  if (words) lastText = ts;    // digits at 8 Hz stay readable
  for (const h of hosts.values()) {
    h.draw(now, dt);
    if (words) { h.readout(now); for (const g of h.guests.values()) g.readout(now); }
  }
}

// -- controls -----------------------------------------------------------------------------------------

function setSpan(min) {
  span = min * 60000;
  for (const b of document.querySelectorAll("#window button")) b.setAttribute("aria-pressed", String(b.dataset.min === String(min)));
  try { localStorage.setItem("hud-minutes", min); } catch { /* private mode */ }
}
function fullscreen() {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch(() => {});
}
let idle;
function wake() {              // hide the pointer on an unattended screen
  document.body.classList.remove("idle"); clearTimeout(idle);
  idle = setTimeout(() => document.body.classList.add("idle"), 4000);
}

$("#window").addEventListener("click", e => { if (e.target.dataset.min) setSpan(Number(e.target.dataset.min)); });
$("#full").addEventListener("click", fullscreen);
document.addEventListener("fullscreenchange", () => text($("#full"), document.fullscreenElement ? "Exit full screen" : "Full screen"));
addEventListener("pointermove", wake);
addEventListener("resize", layout);

let saved = 2;
try { saved = Number(localStorage.getItem("hud-minutes")); } catch { /* private mode */ }
setSpan([1, 2, 5].includes(saved) ? saved : 2);
wake(); slow(); setInterval(slow, 1000); connect(); requestAnimationFrame(frame);
