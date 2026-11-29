"use client";
// library.jsx: wires the pure schemas (schemas.mjs) to the React renderers and
// builds the OpenUI library. No side effects at import except building it.
// Task 5 loads this with next/dynamic({ ssr: false }); the export script
// (frontend/scripts/export-visual-prompt.mjs) imports it in Node to get the prompt.
import { defineComponent, createLibrary } from "@openuidev/react-lang";
import {
  feeCardSchema, dataTableSchema, pieChartSchema, barChartSchema,
} from "./schemas.mjs";
import FeeCard from "./FeeCard.jsx";
import DataTable from "./DataTable.jsx";
import PieChart from "./PieChart.jsx";
import BarChart from "./BarChart.jsx";

// The OpenUI parser records maxItems in the JSON schema but does NOT enforce it
// (verified: 9 table rows still parse). So we validate here with Zod: if the
// props break the caps, render NOTHING (the chat falls back to plain text)
// instead of silently dropping rows and showing incomplete data as complete.
// The renderers' own .slice() stays as a last-resort backstop.
function build(schema, View) {
  return defineComponent({
    ...schema,
    component: ({ props }) => (schema.props.safeParse(props).success ? <View {...props} /> : null),
  });
}

// defineComponent hands the renderer ONE object; parsed props are at `props`.
const components = [
  build(feeCardSchema, FeeCard),
  build(dataTableSchema, DataTable),
  build(pieChartSchema, PieChart),
  build(barChartSchema, BarChart),
];

// `root` is the component the model's `root = ...` line may call. Any of the
// four is valid as the single visual, so we pick FeeCard as the nominal root.
export const visualLibrary = createLibrary({ components, root: "FeeCard" });
export default visualLibrary;
