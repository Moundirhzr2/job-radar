/*
  Everything that moves, apart from plain CSS transitions (see DESIGN.md).
  - transform and opacity only, never longer than 700 ms, except the sweep of the home page, which
    stops after two turns.
  - Nothing here changes the content: with reduced motion, every function jumps to the end state.
*/

export const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const EASE = "cubic-bezier(0.16, 1, 0.3, 1)";
const STAGGER_ROWS = 14; // what fits on a screen; the rest is simply there

/* Cross-fade between two views, where the browser knows how. */
export function swapView(update) {
  if (!document.startViewTransition || reducedMotion.matches || document.hidden) update();
  else document.startViewTransition(update);
}

/* Where the rows and the selected tab are before the list is rebuilt. */
export function snapshotList(root) {
  const rows = new Map();
  if (reducedMotion.matches) return { rows };
  const frame = root.getBoundingClientRect();
  for (const row of root.querySelectorAll("a.row[data-id]")) {
    const box = row.getBoundingClientRect();
    if (box.bottom > frame.top && box.top < frame.bottom) rows.set(row.dataset.id, box.top);
  }
  return { rows, thumb: thumbOf(root) };
}

/* "same": the same list, maybe in a new order: each row glides from where it was.
   "enter": a new list cascades in. "forward" and "back": an offer opens or closes. */
export function playList(root, { rows, thumb }, how) {
  if (reducedMotion.matches) return;
  slideThumb(root, thumb);
  if (how === "forward" || how === "back") {
    root.animate(
      [{ opacity: 0, transform: `translateX(${how === "forward" ? 28 : -28}px)` }, { opacity: 1, transform: "none" }],
      { duration: 420, easing: EASE },
    );
    return;
  }
  const all = [...root.querySelectorAll(".rows > li")].slice(0, 40);
  const known = all.some((li) => rows.has(li.firstElementChild.dataset.id));
  if (how === "same" && !known && rows.size === 0 && root.dataset.played === "1") return;
  root.dataset.played = all.length ? "1" : "";
  const tops = all.map((li) => li.firstElementChild.getBoundingClientRect().top);
  all.forEach((li, index) => {
    const from = how === "same" ? rows.get(li.firstElementChild.dataset.id) : undefined;
    if (from !== undefined) {
      const dy = from - tops[index];
      if (Math.abs(dy) < 1) return;
      li.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }], {
        duration: 700,
        easing: EASE,
        delay: index * 18,
        fill: "backwards",
      });
    } else if (index < STAGGER_ROWS && !(how === "same" && !known && rows.size)) {
      li.animate([{ opacity: 0, transform: "translateY(18px)" }, { opacity: 1, transform: "none" }], {
        duration: 480,
        easing: EASE,
        delay: index * 32,
        fill: "backwards",
      });
    }
  });
}

function thumbOf(root) {
  const group = root.querySelector("[data-slide]");
  const box = group?.querySelector('[aria-pressed="true"]')?.getBoundingClientRect();
  return box ? { slide: group.dataset.slide, left: box.left } : null;
}

/* The white tab slides to the tab just chosen. */
function slideThumb(root, before) {
  const now = thumbOf(root);
  if (!before || !now || before.slide === now.slide) return;
  root
    .querySelector('[data-slide] [aria-pressed="true"]')
    .animate([{ transform: `translateX(${before.left - now.left}px)` }, { transform: "none" }], {
      duration: 380,
      easing: EASE,
      pseudoElement: "::before",
    });
}

/* A number that runs up to its value. The text is final at once for a reader that looks later. */
export function countTo(element, value, format) {
  if (element.dataset.value === String(value)) {
    if (!element.dataset.running) element.textContent = format(value);
    return;
  }
  element.dataset.value = String(value);
  if (reducedMotion.matches || document.hidden) {
    element.textContent = format(value);
    return;
  }
  element.dataset.running = "1";
  const started = performance.now();
  const step = (now) => {
    if (element.dataset.value !== String(value)) return;
    const part = Math.min(1, (now - started) / 1100);
    element.textContent = format(Math.round(value * (1 - (1 - part) ** 4)));
    if (part < 1) requestAnimationFrame(step);
    else delete element.dataset.running;
  };
  requestAnimationFrame(step);
}

const TURN = 4200; // ms for one turn of the sweep
const TURNS = 2;
const REACH = 92; // px around the cursor where dots swell
const mercator = (lat) => Math.log(Math.tan(Math.PI / 4 + (lat * Math.PI) / 360));

/* France as a halftone: one dot per cell of the offers grid, larger where there are more offers.
   A picture of the data, doubled for the keyboard and screen readers by the town field and chips. */
export class Halftone {
  constructor(canvas, { onHover, onPick }) {
    this.canvas = canvas;
    this.context = canvas.getContext("2d");
    this.cells = [];
    this.dots = [];
    this.pointer = null;
    this.hovered = null;
    this.running = false;
    this.onHover = onHover;
    canvas.addEventListener("pointermove", (event) => {
      this.pointer = { x: event.offsetX, y: event.offsetY };
      this.hover();
      this.wake();
    });
    canvas.addEventListener("pointerleave", () => {
      this.pointer = null;
      this.hover();
      this.wake();
    });
    canvas.addEventListener("click", (event) => {
      this.pointer = { x: event.offsetX, y: event.offsetY };
      this.hover();
      if (this.hovered) onPick(this.hovered.cell);
    });
    new ResizeObserver(() => this.layout()).observe(canvas);
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => this.layout());
  }

  start() {
    this.running = true;
    this.born = performance.now();
    this.layout();
  }

  stop() {
    this.running = false;
    this.pointer = null;
    this.hovered = null;
    this.onHover(null);
  }

  setCells(cells) {
    if (this.cells === cells) return;
    this.cells = cells;
    this.born = performance.now();
    this.layout();
  }

  layout() {
    const { clientWidth: width, clientHeight: height } = this.canvas;
    if (!width || !height || !this.cells.length) return;
    const ratio = Math.min(2, devicePixelRatio || 1);
    this.canvas.width = Math.round(width * ratio);
    this.canvas.height = Math.round(height * ratio);
    this.context.setTransform(ratio, 0, 0, ratio, 0, 0);
    const styles = getComputedStyle(this.canvas);
    this.ink = styles.getPropertyValue("--ink").trim();
    this.signal = styles.getPropertyValue("--signal").trim();
    const xs = this.cells.map((cell) => (cell.lon * Math.PI) / 180);
    const ys = this.cells.map((cell) => mercator(cell.lat));
    const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
    const scale = Math.min((width - 32) / (x1 - x0), (height - 32) / (y1 - y0));
    const left = (width - scale * (x1 - x0)) / 2;
    const top = (height - scale * (y1 - y0)) / 2;
    this.pitch = 0.245 * (Math.PI / 180) * scale;
    const most = Math.log1p(Math.max(...this.cells.map((cell) => cell.count)));
    this.centre = { x: width / 2, y: height / 2 };
    this.size = Math.hypot(width, height) / 2;
    this.dots = this.cells.map((cell, i) => {
      const x = left + (xs[i] - x0) * scale;
      const y = top + (y1 - ys[i]) * scale;
      const dx = x - this.centre.x;
      const dy = y - this.centre.y;
      return {
        cell,
        x,
        y,
        r: this.pitch * (0.1 + 0.42 * (Math.log1p(cell.count) / most)),
        away: Math.hypot(dx, dy) / this.size,
        turn: (Math.atan2(dy, dx) / (2 * Math.PI) + 1.25) % 1, // 0 at noon, clockwise
        swell: 0,
      };
    });
    this.wake();
  }

  hover() {
    let best = null;
    let distance = this.pitch * 1.6;
    if (this.pointer) {
      for (const dot of this.dots) {
        const d = Math.hypot(dot.x - this.pointer.x, dot.y - this.pointer.y);
        if (d < distance) [best, distance] = [dot, d];
      }
    }
    if (best === this.hovered) return;
    this.hovered = best;
    this.canvas.style.cursor = best ? "pointer" : "";
    this.onHover(best?.cell ?? null);
  }

  wake() {
    if (this.running && !this.frame) this.frame = requestAnimationFrame((now) => this.draw(now));
  }

  draw(now) {
    this.frame = 0;
    if (!this.running) return;
    const { context, pointer } = this;
    const still = reducedMotion.matches;
    const age = still ? Infinity : now - this.born;
    const swept = (age - 500) / TURN;
    const sweeping = swept >= 0 && swept < TURNS + 0.25;
    let moving = age < 1600 || sweeping;
    context.clearRect(0, 0, this.canvas.clientWidth, this.canvas.clientHeight);
    const lit = [];
    context.fillStyle = this.ink;
    context.beginPath();
    for (const dot of this.dots) {
      const grown = still ? 1 : 1 - (1 - Math.min(1, Math.max(0, (age - dot.away * 650) / 700))) ** 4;
      let glow = 0;
      if (sweeping) {
        const behind = swept - dot.turn; // turns since the beam passed here
        const last = behind - Math.floor(behind);
        if (behind >= 0 && swept - last < TURNS) glow = Math.max(0, 1 - last / 0.22);
      }
      const d = pointer ? Math.hypot(dot.x - pointer.x, dot.y - pointer.y) : Infinity;
      const target = d < REACH ? (1 - d / REACH) ** 2 : 0;
      dot.swell = still ? target : dot.swell + (target - dot.swell) * 0.18;
      if (Math.abs(target - dot.swell) > 0.004) moving = true;
      const r = (dot.r + this.pitch * (0.34 * dot.swell + 0.12 * glow)) * grown;
      if (r < 0.15) continue;
      const strength = Math.max(glow, dot.swell);
      if (strength > 0.04) lit.push([dot, r, strength]);
      context.moveTo(dot.x + r, dot.y);
      context.arc(dot.x, dot.y, r, 0, 2 * Math.PI);
    }
    context.fill();
    context.fillStyle = this.signal;
    for (const [dot, r, strength] of lit) {
      context.globalAlpha = Math.min(1, strength * 1.5);
      context.beginPath();
      context.arc(dot.x, dot.y, r + 0.3, 0, 2 * Math.PI);
      context.fill();
    }
    context.globalAlpha = 1;
    if (moving) this.wake();
  }
}
