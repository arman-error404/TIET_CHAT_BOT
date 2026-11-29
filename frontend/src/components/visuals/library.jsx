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

// defineComponent hands the renderer ONE object; parsed props are at `props`.
const components = [
  defineComponent({ ...feeCardSchema, component: ({ props }) => <FeeCard {...props} /> }),
  defineComponent({ ...dataTableSchema, component: ({ props }) => <DataTable {...props} /> }),
  defineComponent({ ...pieChartSchema, component: ({ props }) => <PieChart {...props} /> }),
  defineComponent({ ...barChartSchema, component: ({ props }) => <BarChart {...props} /> }),
];

// `root` is the component the model's `root = ...` line may call. Any of the
// four is valid as the single visual, so we pick FeeCard as the nominal root.
export const visualLibrary = createLibrary({ components, root: "FeeCard" });
export default visualLibrary;
