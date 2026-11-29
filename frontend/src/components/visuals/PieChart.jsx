"use client";
// PieChart: hand-written SVG pie. Geometry comes from chartMath.mjs.
// Legend is HTML text under the SVG so it wraps nicely on narrow screens.
import { MAX_SLICES } from "./schemas.mjs";
import { pieSlices } from "./chartMath.mjs";

// Colors cycle through CSS variables defined in globals.css (.visual-c0 .. c5).
export default function PieChart({ title, slices = [] }) {
  const items = slices.slice(0, MAX_SLICES);
  const shapes = pieSlices(items.map((s) => s.value));
  const percentOf = Object.fromEntries(shapes.map((s) => [s.index, s.percent]));
  return (
    <div className="visual-card">
      <div className="visual-title">{title}</div>
      <svg className="visual-pie" viewBox="0 0 100 100" role="img" aria-label={title}>
        {shapes.map((s) => (
          <path key={s.index} d={s.path} className={`visual-fill visual-c${s.index}`} />
        ))}
      </svg>
      <ul className="visual-legend">
        {items.map((s, i) => (
          <li key={i}>
            <span className={`visual-swatch visual-fill visual-c${i}`} />
            {s.label}: {s.value} ({percentOf[i] ?? 0}%)
          </li>
        ))}
      </ul>
    </div>
  );
}
