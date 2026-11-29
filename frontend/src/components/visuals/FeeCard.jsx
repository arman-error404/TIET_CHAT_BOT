"use client";
// FeeCard: renders one headline amount. Strings are shown exactly as given
// (we never parse or reformat money). Styles live in globals.css (.visual-*).
export default function FeeCard({ title, amount, note }) {
  return (
    <div className="visual-card visual-fee">
      <div className="visual-fee-title">{title}</div>
      <div className="visual-fee-amount">{amount}</div>
      {note ? <div className="visual-fee-note">{note}</div> : null}
    </div>
  );
}
