"use client";
// BarChart: horizontal bars drawn as SVG <rect>. Label and value text are HTML
// above each bar (readable at 360px). Widths come from chartMath.barWidths.
import { MAX_BARS } from "./schemas.mjs";
import { barWidths } from "./chartMath.mjs";

export default function BarChart({ title, bars = [] }) {
  const items = bars.slice(0, MAX_BARS);
  const widths = barWidths(items.map((b) => b.value));
  return (
    <div className="visual-card">
      <div className="visual-title">{title}</div>
      {items.map((b, i) => (
        <div className="visual-bar-row" key={i}>
          <div className="visual-bar-label">
            <span>{b.label}</span>
            <span>{b.value}</span>
          </div>
          {/* viewBox is 100 wide so the rect width is simply a percentage. */}
          <svg className="visual-bar-svg" viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true">
            <rect x="0" y="0" width="100" height="8" rx="2" className="visual-track" />
            <rect x="0" y="0" width={widths[i]} height="8" rx="2" className={`visual-fill visual-c${i}`} />
          </svg>
        </div>
      ))}
    </div>
  );
}
