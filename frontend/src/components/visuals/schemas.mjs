// schemas.mjs
// PURE definitions (no React, no CSS): component names, descriptions and Zod
// schemas for the four chat visuals. Both library.jsx (browser renderers) and
// the prompt export script read this, so the model-facing contract lives in
// exactly one place. Caps are VALIDATED by the Zod schemas (.max), so an
// over-long array fails to parse instead of being silently cut; the renderers
// still slice as a last-resort backstop. Caps are also stated in the descriptions.
import { z } from "zod/v4";

// Max items the model may send; renderers also slice to these as a safety net.
export const MAX_SLICES = 6;
export const MAX_BARS = 6;
export const MAX_ROWS = 8;
export const MAX_COLUMNS = 5;

// One headline number, e.g. a single fee.
export const feeCardSchema = {
  name: "FeeCard",
  description:
    "Use when the answer is ONE headline value (a single fee, amount, date, deadline, or cutoff). Copy the amount text exactly from the source, never compute it.",
  props: z.object({
    title: z.string().describe("What the amount is for, e.g. 'BTech tuition fee'"),
    amount: z.string().describe("Amount text copied from the source, e.g. 'Rs 2,26,800 per semester'"),
    note: z.string().optional().describe("Optional short caveat copied from the source"),
  }),
};

// Comparison grid.
export const dataTableSchema = {
  name: "DataTable",
  description:
    `Use for comparisons across several items (programmes, fee heads, years) and for lists of 2 or more items (programmes, documents, eligibility criteria, steps, dates). At most ${MAX_COLUMNS} columns and ${MAX_ROWS} rows; every row has one string per column. Copy cell text from the source.`,
  props: z.object({
    title: z.string().optional().describe("Optional table heading"),
    columns: z.array(z.string()).max(MAX_COLUMNS).describe(`Column headers, at most ${MAX_COLUMNS}`),
    rows: z.array(z.array(z.string())).max(MAX_ROWS).describe(`Rows of cell strings, at most ${MAX_ROWS}`),
  }),
};

// Parts of a whole.
export const pieChartSchema = {
  name: "PieChart",
  description:
    `Use to show parts of a whole (a split or share that adds up to a total). At most ${MAX_SLICES} slices; values are numbers copied from the source.`,
  props: z.object({
    title: z.string().describe("What the whole represents"),
    slices: z
      .array(z.object({ label: z.string(), value: z.number() }))
      .max(MAX_SLICES)
      .describe(`Slices as {label, value}, at most ${MAX_SLICES}`),
  }),
};

// Values across categories.
export const barChartSchema = {
  name: "BarChart",
  description:
    `Use to compare one value across categories (e.g. fee per programme). At most ${MAX_BARS} bars; values are numbers copied from the source.`,
  props: z.object({
    title: z.string().describe("What is being compared"),
    bars: z
      .array(z.object({ label: z.string(), value: z.number() }))
      .max(MAX_BARS)
      .describe(`Bars as {label, value}, at most ${MAX_BARS}`),
  }),
};
