"use client";
// DataTable: comparison grid. Caps columns (5) and rows (8) as a safety net.
// The wrapper scrolls horizontally so a wide table still fits a 360px phone.
import { MAX_COLUMNS, MAX_ROWS } from "./schemas.mjs";

export default function DataTable({ title, columns = [], rows = [] }) {
  const cols = columns.slice(0, MAX_COLUMNS);
  const body = rows.slice(0, MAX_ROWS);
  return (
    <div className="visual-card">
      {title ? <div className="visual-title">{title}</div> : null}
      <div className="visual-table-wrap">
        <table className="visual-table">
          <thead>
            <tr>{cols.map((c, i) => <th key={i}>{c}</th>)}</tr>
          </thead>
          <tbody>
            {body.map((row, r) => (
              <tr key={r}>
                {/* Render exactly one cell per column; missing cells stay empty. */}
                {cols.map((_, c) => <td key={c}>{row?.[c] ?? ""}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
