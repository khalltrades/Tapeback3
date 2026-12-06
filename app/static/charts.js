/* Small dependency-free SVG charts: line (with crosshair tooltip) and bars. */
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const money = (v) => (v < 0 ? "-$" : "$") + Math.abs(Math.round(v)).toLocaleString();
  const moneyShort = (v) => {
    const a = Math.abs(v), s = v < 0 ? "-" : "";
    if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(1) + "M";
    if (a >= 1e3) return s + "$" + (a / 1e3).toFixed(a >= 1e4 ? 0 : 1) + "k";
    return s + "$" + Math.round(a);
  };
  const fmtDate = (t) => new Date(t).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });

  function el(tag, attrs, parent) {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }

  function niceTicks(min, max, count) {
    if (min === max) { min -= 1; max += 1; }
    const span = max - min, step0 = span / count;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= step0) || 10 * mag;
    const out = [];
    for (let v = Math.ceil(min / step) * step; v <= max + 1e-9; v += step) out.push(+v.toFixed(10));
    return out;
  }

  function setupTip(wrap) {
    let tip = wrap.querySelector(".tip");
    if (!tip) { tip = document.createElement("div"); tip.className = "tip"; wrap.appendChild(tip); }
    return tip;
  }

  /**
   * series: [{name, color, points: [[ms, value], ...]}]
   * opts: {height, area: bool, zeroLine: bool, fmt}
   */
  function line(wrap, series, opts = {}) {
    wrap.innerHTML = "";
    const W = wrap.clientWidth || 800, H = opts.height || 280;
    const m = { t: 10, r: 14, b: 26, l: 60 };
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": opts.label || "chart" }, wrap);
    const all = series.flatMap((s) => s.points);
    if (!all.length) { el("text", { x: W / 2, y: H / 2, fill: css("--muted"), "text-anchor": "middle", "font-size": 13 }, svg).textContent = "No trades"; return; }
    let x0 = Math.min(...all.map((p) => p[0])), x1 = Math.max(...all.map((p) => p[0]));
    if (x0 === x1) { x0 -= 864e5; x1 += 864e5; }
    let y0 = Math.min(0, ...all.map((p) => p[1])), y1 = Math.max(0, ...all.map((p) => p[1]));
    const ticks = niceTicks(y0, y1, H < 180 ? 2 : 4); y0 = Math.min(y0, ticks[0]); y1 = Math.max(y1, ticks[ticks.length - 1]);
    const X = (t) => m.l + ((t - x0) / (x1 - x0)) * (W - m.l - m.r);
    const Y = (v) => m.t + (1 - (v - y0) / (y1 - y0 || 1)) * (H - m.t - m.b);
    const fmt = opts.fmt || moneyShort;

    ticks.forEach((v) => {
      el("line", { x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v), stroke: v === 0 ? css("--axis") : css("--grid"), "stroke-width": 1 }, svg);
      const t = el("text", { x: m.l - 8, y: Y(v) + 4, fill: css("--muted"), "font-size": 11, "text-anchor": "end", "font-family": css("--mono") }, svg);
      t.textContent = fmt(v);
    });
    const years = [];
    for (let y = new Date(x0).getFullYear() + 1; y <= new Date(x1).getFullYear(); y++) years.push(y);
    const stepY = Math.ceil(years.length / 8) || 1;
    years.filter((_, i) => i % stepY === 0).forEach((y) => {
      const t = Date.UTC(y, 0, 1), x = X(t);
      el("line", { x1: x, x2: x, y1: H - m.b, y2: H - m.b + 4, stroke: css("--axis") }, svg);
      const tx = el("text", { x, y: H - 6, fill: css("--muted"), "font-size": 11, "text-anchor": "middle" }, svg);
      tx.textContent = y;
    });

    series.forEach((s) => {
      const pts = s.points;
      if (!pts.length) return;
      // step line: equity only changes when a trade closes
      let d = `M${X(pts[0][0])},${Y(0)} L${X(pts[0][0])},${Y(pts[0][1])}`;
      for (let i = 1; i < pts.length; i++) d += ` L${X(pts[i][0])},${Y(pts[i - 1][1])} L${X(pts[i][0])},${Y(pts[i][1])}`;
      if (opts.area) {
        el("path", { d: d + ` L${X(pts[pts.length - 1][0])},${Y(0)} Z`, fill: s.color, "fill-opacity": 0.22, stroke: "none" }, svg);
      }
      el("path", { d, fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round" }, svg);
    });

    // hover layer
    const tip = setupTip(wrap);
    const cross = el("line", { y1: m.t, y2: H - m.b, stroke: css("--axis"), "stroke-dasharray": "3 3", opacity: 0 }, svg);
    const dots = series.map((s) => el("circle", { r: 4, fill: s.color, stroke: css("--panel"), "stroke-width": 2, opacity: 0 }, svg));
    const hit = el("rect", { x: m.l, y: 0, width: W - m.l - m.r, height: H, fill: "transparent" }, svg);
    const valueAt = (pts, t) => {
      let lo = 0, hi = pts.length - 1, best = -1;
      while (lo <= hi) { const mid = (lo + hi) >> 1; if (pts[mid][0] <= t) { best = mid; lo = mid + 1; } else hi = mid - 1; }
      return best < 0 ? null : pts[best];
    };
    hit.addEventListener("mousemove", (ev) => {
      const r = svg.getBoundingClientRect();
      const px = ((ev.clientX - r.left) / r.width) * W;
      const t = x0 + ((px - m.l) / (W - m.l - m.r)) * (x1 - x0);
      cross.setAttribute("x1", px); cross.setAttribute("x2", px); cross.setAttribute("opacity", 1);
      let html = `<div class="muted">${fmtDate(t)}</div>`;
      series.forEach((s, i) => {
        const p = valueAt(s.points, t);
        if (!p) { dots[i].setAttribute("opacity", 0); return; }
        dots[i].setAttribute("cx", X(p[0])); dots[i].setAttribute("cy", Y(p[1])); dots[i].setAttribute("opacity", 1);
        html += `<div>${series.length > 1 ? `<span style="color:${s.color}">●</span> ${s.name}: ` : ""}<b>${money(p[1])}</b></div>`;
      });
      tip.innerHTML = html; tip.style.opacity = 1;
      const left = (px / W) * r.width;
      tip.style.left = Math.min(left + 14, r.width - tip.offsetWidth - 4) + "px";
      tip.style.top = "8px";
    });
    hit.addEventListener("mouseleave", () => { tip.style.opacity = 0; cross.setAttribute("opacity", 0); dots.forEach((d) => d.setAttribute("opacity", 0)); });
  }

  function drawdown(points) {
    let peak = 0;
    return points.map(([t, v]) => { peak = Math.max(peak, v); return [t, v - peak]; });
  }

  /** data: [{label, value, detail}] -> vertical bars, positive blue / negative red */
  function bars(wrap, data, opts = {}) {
    wrap.innerHTML = "";
    const W = wrap.clientWidth || 600, H = opts.height || 220;
    const m = { t: 10, r: 10, b: 26, l: 60 };
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": opts.label || "bar chart" }, wrap);
    if (!data.length) return;
    let y0 = Math.min(0, ...data.map((d) => d.value)), y1 = Math.max(0, ...data.map((d) => d.value));
    const ticks = niceTicks(y0, y1, 4); y0 = Math.min(y0, ticks[0]); y1 = Math.max(y1, ticks[ticks.length - 1]);
    const Y = (v) => m.t + (1 - (v - y0) / (y1 - y0 || 1)) * (H - m.t - m.b);
    const band = (W - m.l - m.r) / data.length;
    const bw = Math.max(4, Math.min(44, band * 0.62));
    ticks.forEach((v) => {
      el("line", { x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v), stroke: v === 0 ? css("--axis") : css("--grid") }, svg);
      const t = el("text", { x: m.l - 8, y: Y(v) + 4, fill: css("--muted"), "font-size": 11, "text-anchor": "end", "font-family": css("--mono") }, svg);
      t.textContent = moneyShort(v);
    });
    const tip = setupTip(wrap);
    const every = Math.ceil(data.length / 14);
    data.forEach((d, i) => {
      const cx = m.l + band * i + band / 2, x = cx - bw / 2;
      const top = Y(Math.max(0, d.value)), bot = Y(Math.min(0, d.value));
      const h = Math.max(1, bot - top), r = Math.min(4, h / 2, bw / 2);
      const up = d.value >= 0;
      // rounded only at the data end, square at the baseline
      const p = up
        ? `M${x},${bot} L${x},${top + r} Q${x},${top} ${x + r},${top} L${x + bw - r},${top} Q${x + bw},${top} ${x + bw},${top + r} L${x + bw},${bot} Z`
        : `M${x},${top} L${x + bw},${top} L${x + bw},${bot - r} Q${x + bw},${bot} ${x + bw - r},${bot} L${x + r},${bot} Q${x},${bot} ${x},${bot - r} Z`;
      el("path", { d: p, fill: up ? css("--s1") : css("--neg") }, svg);
      if (i % every === 0) {
        const t = el("text", { x: cx, y: H - 7, fill: css("--muted"), "font-size": 11, "text-anchor": "middle" }, svg);
        t.textContent = d.label;
      }
      const hit = el("rect", { x: m.l + band * i, y: 0, width: band, height: H, fill: "transparent" }, svg);
      hit.addEventListener("mousemove", (ev) => {
        const r = svg.getBoundingClientRect();
        tip.innerHTML = `<div class="muted">${d.label}</div><b>${money(d.value)}</b>${d.detail ? `<div class="muted">${d.detail}</div>` : ""}`;
        tip.style.opacity = 1;
        tip.style.left = Math.min((cx / W) * r.width + 12, r.width - tip.offsetWidth - 4) + "px";
        tip.style.top = "6px";
      });
      hit.addEventListener("mouseleave", () => (tip.style.opacity = 0));
    });
  }

  window.BP = { line, bars, drawdown, money };
})();
