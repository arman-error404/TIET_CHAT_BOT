// chartMath.mjs
// Pure math helpers for the hand-written SVG charts (no React, no DOM).
// Kept separate so it can be unit tested with plain `node --test`.
// Used by: PieChart.jsx (arcs + percents) and BarChart.jsx (bar widths).

// Turn raw values into safe non-negative finite numbers.
// Anything that is not a finite number, or is negative, becomes 0 so we never
// produce NaN in SVG attributes.
export function safeValue(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

// Percentages for a list of values, rounded to whole numbers that sum to 100
// (largest remainder method). Empty or all-zero input returns all zeros.
export function percents(values) {
  const vals = values.map(safeValue);
  const total = vals.reduce((a, b) => a + b, 0);
  if (total === 0) return vals.map(() => 0);
  const raw = vals.map((v) => (v / total) * 100);
  const floors = raw.map(Math.floor);
  let left = 100 - floors.reduce((a, b) => a + b, 0);
  // Give the missing points to the slices with the biggest fractional parts.
  const order = raw
    .map((r, i) => ({ i, frac: r - Math.floor(r) }))
    .sort((a, b) => b.frac - a.frac);
  for (const { i } of order) {
    if (left <= 0) break;
    floors[i] += 1;
    left -= 1;
  }
  return floors;
}

// Point on a circle: angle 0 is 12 o'clock, angles grow clockwise.
function polar(cx, cy, r, angle) {
  return { x: cx + r * Math.sin(angle), y: cy - r * Math.cos(angle) };
}

// Build pie slices. Returns [{ index, percent, path }] for slices with value > 0.
// A single non-zero slice is drawn as a full circle (two half arcs), because one
// SVG arc cannot start and end at the same point.
export function pieSlices(values, cx = 50, cy = 50, r = 48) {
  const vals = values.map(safeValue);
  const total = vals.reduce((a, b) => a + b, 0);
  if (total === 0) return [];
  const pct = percents(vals);
  const nonZero = vals.filter((v) => v > 0).length;
  const out = [];
  let start = 0;
  vals.forEach((v, index) => {
    if (v <= 0) return;
    if (nonZero === 1) {
      const path =
        `M ${cx} ${cy - r} A ${r} ${r} 0 1 1 ${cx} ${cy + r} ` +
        `A ${r} ${r} 0 1 1 ${cx} ${cy - r} Z`;
      out.push({ index, percent: pct[index], path });
      return;
    }
    const sweep = (v / total) * Math.PI * 2;
    const a = polar(cx, cy, r, start);
    const b = polar(cx, cy, r, start + sweep);
    const large = sweep > Math.PI ? 1 : 0;
    const path = `M ${cx} ${cy} L ${a.x.toFixed(3)} ${a.y.toFixed(3)} ` +
      `A ${r} ${r} 0 ${large} 1 ${b.x.toFixed(3)} ${b.y.toFixed(3)} Z`;
    out.push({ index, percent: pct[index], path });
    start += sweep;
  });
  return out;
}

// Bar widths as percent (0..100) of the largest value; all-zero gives zeros.
export function barWidths(values) {
  const vals = values.map(safeValue);
  const max = Math.max(0, ...vals);
  return vals.map((v) => (max === 0 ? 0 : (v / max) * 100));
}
