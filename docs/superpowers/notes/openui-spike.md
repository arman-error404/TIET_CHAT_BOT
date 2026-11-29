# OpenUI spike notes (Task 1)

Package: `@openuidev/react-lang@1.2.0` (deps: `@openuidev/lang-core`, `devtools`, `observability`).
Everything below was verified by running code in plain Node (tsx), not guessed.

## 1. Exact API (all imported from `@openuidev/react-lang`)

```ts
import { defineComponent, createLibrary, Renderer, createParser } from "@openuidev/react-lang";
import { z } from "zod/v4";

// One component: name + description + Zod props + React renderer.
// The renderer receives ONE object; the parsed props are at `props`.
const Card = defineComponent({
  name: "Card",
  description: "A titled card with a short body",
  props: z.object({ title: z.string().describe("Heading"), body: z.string().describe("Text") }),
  component: ({ props }) => <div>{props.title} {props.body}</div>,
});

// Library: `root` is the component the program's `root = ...` statement must call.
const library = createLibrary({ components: [Card], root: "Card" });

// Prompt generation: a METHOD on the library (there is also a standalone generatePrompt).
const systemPrompt = library.prompt({
  preamble: "You are Scout.",           // string
  additionalRules: ["..."],             // string[]
  examples: [`root = Card("Fees", "x")`], // string[] of OpenUI Lang
  // also: inlineMode (text + fenced openui-lang block), editMode, tools, toolExamples, toolCalls, bindings, builtinFunctions
});

// React renderer. `response` is the raw (possibly partial) model text; streaming = just
// pass the growing string and isStreaming={true}. It re-parses on every change.
<Renderer response={text} library={library} isStreaming={bool}
          onError={(errors) => {}} onAction={(e) => {}} onParseResult={(r) => {}} />
```

RendererProps: `response: string|null` (required), `library` (required), `isStreaming?`, `onAction?`, `onStateUpdate?`,
`initialState?`, `onParseResult?`, `toolProvider?`, `queryLoader?`, `children?` (slots), `onError?: (errors: OpenUIError[]) => void`.

Prompt generation runs in plain Node, no React rendering, no DOM. Working command (from `frontend/`):

```bash
cp spike.mts spike.tmp.mts && npx tsx spike.tmp.mts   # spike imports createLibrary/defineComponent and calls library.prompt()
```
Importing the package in Node works (`tsx` is installed as a devDependency). Output is a ~40 line system prompt with
syntax rules, `Card(title: string, body: string) - description` signatures, streaming guidance, examples.

Non-React parser (server-side use):
```ts
const parser = createParser(library.toJSONSchema(), library.root);
const result = parser.parse(text);   // result.root (element tree or null), result.meta.errors
// streaming: createStreamingParser(schema, root).push(chunk)
```

## 2. Zod

Needs Zod 4 and the import path `import { z } from "zod/v4"` (README states this). Peer range is
`zod ^3.25.0 || ^4.0.0`. Installed `zod@4.6.7` satisfies it; `zod/v4` resolves fine in Node and in Next.

## 3. OpenUI Lang for a Card (proven: parsed AND rendered with react-dom/server)

String Luna must write (positional args, double-quoted strings, one statement per line, `root` first):
```
root = Card("Fees", "BTech is 2L")
```
Parsed root: `{type:"element", typeName:"Card", props:{title:"Fees", body:"BTech is 2L"}}`.
Rendered HTML: `<div class="card"><b>Fees</b> BTech is 2L</div>` (wrapped in two Renderer-owned divs, `position:relative` and an opacity div).
Args are positional, NOT named (`title: "x"` silently breaks per the prompt rules).

## 4. Bad input behaviour (nothing throws)

| Input | Parser result | Renderer output |
|---|---|---|
| `root = Foo("a")` (unknown component) | `root:null`, error `unknown-component` ("Available components: Card") | renders empty string |
| `root = Card("a"` (malformed/unclosed) | `root:null`, `missing-required` `/body`, `incomplete:true` | empty |
| `root = Card("a")` (missing arg) | `root:null`, `missing-required` `/body` | empty |
| `hello there` (plain text, no root) | `root:null`, no errors | empty |
| `root = Card("Fe` (mid-stream) | `root:null`, `incomplete:true` | empty until required props complete |

Consequences: no exceptions to catch; the Renderer shows NOTHING for invalid or still-incomplete cards, so the app must
keep its own plain-text fallback. `onError` is a prop callback (it did not fire under server rendering because it is
called from an effect; expect it in the browser). Note a card needing all required props appears only once they are all present, so make
props optional where progressive reveal is wanted.

## 5. Bundle cost (`npm run build` in `frontend/`, First Load JS of `/`)

- Before: `/` = 154 kB (page 51.7 kB)
- After static-importing `Renderer` + `defineComponent` + `createLibrary` + `zod/v4` into the `/` page: `/` = 216 kB (page 113 kB)
- Delta: +62 kB (First Load JS, as printed by Next; Next reports gzip sizes)
- Extra data point: same code loaded with `next/dynamic(..., { ssr:false })`: `/` = 156 kB, delta +2 kB on first load
  (the ~60 kB loads as a separate chunk only when the component mounts).

The throwaway component and the page.js edit were reverted/deleted; only package.json and package-lock.json changed.

## 6. Gate verdict

FAIL (marginal) against the literal rule: static-import delta is +62 kB gzip, over the 60 KB limit, even though
the prompt CAN be generated outside React (that half passes). Mitigation proven by measurement: lazy-load the
renderer with `next/dynamic` and the first-load delta is +2 kB. Recommend the human accepts the dynamic-import approach
(or waives the 2 kB overage) before Task 2.
