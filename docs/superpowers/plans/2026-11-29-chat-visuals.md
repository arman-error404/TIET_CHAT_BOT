# Chat Visuals + Shorter Replies Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Chat replies become 1-2 sentences plus at most one OpenUI visual (card, table, pie, bar) and icon option buttons; voice and phone stay unchanged.

**Architecture:** Chat gets its own system prompt (`normal_llm_chat.md`) chosen when `voice=False`. Luna's `reply.text` holds plain text, then a `---visual---` line, then OpenUI Lang. The frontend splits at that line, renders text as before, and draws the rest with OpenUI's `Renderer`. The component prompt is generated from the frontend library into a committed file the Python backend appends.

**Tech Stack:** Python (Agent/normal_llm.py, unittest), Next.js 15 + React 19, `@openuidev/react-lang`, Zod, framer-motion (existing), `node --test` for pure JS.

**Spec:** `docs/superpowers/specs/2026-11-29-chat-visuals-design.md`

## Global Constraints

- Voice and phone path unchanged: `voice=True` must still load `Agent/prompts/normal_llm.md` and the existing voice style line. No new latency there.
- At most ONE visual per reply. Text must answer the question without the visual.
- Visual values come only from retrieved source text. Never invented.
- Delimiter line is exactly `---visual---`; a visual-less reply contains no delimiter.
- Options stay in the existing `[OPTIONS]...[/OPTIONS]` format (my call: already parsed and styled), now with a leading emoji per label.
- Never use the em dash character in prompts (matches existing prompts).
- Code comments: precise beginner-friendly comments on everything written (user's CLAUDE.md).
- Git: branch off current `main`, name not starting with `codex/`, small commits, NO Co-Authored-By line, PR at the end. Leave the uncommitted `Agent/normal_llm.py` `service_tier="fast"` change and `frontend/package-lock.json` churn on `luna-fast-mode` out of these commits (use `git stash` or `git worktree`).
- Do not edit AGENTS.md. Tell the human if a fact in it became stale.
- Run only relevant tests: `python -m unittest Agent.test_normal_llm`, `node --test frontend/src/lib`.

## Review Focus

- Partial stream: delimiter or OpenUI block cut mid-way must show text only, never crash or flash raw Lang.
- Malformed or unknown-component OpenUI output: text shown, visual silently dropped.
- Hindi/Hinglish reply with a visual: labels follow the user's language.
- Clarifying question: options present, no visual.
- Wide table on a phone (360px): scrolls inside the bubble, does not widen the page.
- Text containing `<script>` or HTML: still escaped by `formatMarkdown`.

---

### Task 1: Branch, install OpenUI, verify API (go/no-go gate)

**Files:**
- Modify: `frontend/package.json` (deps)
- Create: `docs/superpowers/notes/openui-spike.md` (findings: exports used, gzip size delta, Zod import path)

**Interfaces:**
- Produces: confirmed names for `defineComponent`, `createLibrary`, `Renderer` and the prompt-generation call (`library.prompt(...)` or `generatePrompt`), and the Zod import path. Later tasks use exactly these.

- [ ] **Step 1:** From `main`: `git switch main && git switch -c chat-visuals`. Keep unrelated changes out (see Global Constraints).
- [ ] **Step 2:** `cd frontend && npm i @openuidev/react-lang zod && npm i -D tsx`. Read the installed package's README/types in `node_modules/@openuidev/react-lang` and record the real signatures in the notes file.
- [ ] **Step 3:** Run `npm run build` before and after adding a throwaway page that imports `Renderer`; record the First Load JS delta of `/`. Delete the throwaway page.
- [ ] **Step 4:** Gate: if the delta exceeds 60 KB gzip or `prompt()` cannot run outside React, stop and report to the human before Task 2.
- [ ] **Step 5:** Commit `chore: add openui dependency`.

### Task 2: Chat-only prompt on the backend

**Files:**
- Create: `Agent/prompts/normal_llm_chat.md`
- Modify: `Agent/normal_llm.py:19` (load chat prompt + optional components file) and `Agent/normal_llm.py:71-82` (`_messages` picks prompt by `voice`)
- Test: `Agent/test_normal_llm.py`

**Interfaces:**
- Produces: `CHAT_PROMPT: str` in `normal_llm.py` = `normal_llm_chat.md` + (if present) `"\n\n" + chat_components.md`. `NormalLLMAgent._messages(question, conversation, language, voice)` unchanged signature.

- [ ] **Step 1: Write failing tests**

```python
def test_chat_uses_chat_prompt_with_visual_rules(self):
    ...  # run agent with voice=False; first SystemMessage contains "---visual---"
def test_voice_keeps_original_prompt_without_visual_rules(self):
    ...  # voice=True; first SystemMessage contains "voice call" and NOT "---visual---"
```

- [ ] **Step 2:** `python -m unittest Agent.test_normal_llm -k prompt` expect FAIL.
- [ ] **Step 3:** Create `normal_llm_chat.md`: copy `normal_llm.md` sections `Speak or read sources` and `Evidence and conversation` verbatim, replace `Style` with the balance rules below. In `_messages`, when `voice` is false use `CHAT_PROMPT` and drop the old "2-4 sentences" chat style line (keep the language suffix).
  Balance rules to write into the prompt:
  1. Answer in 1-2 sentences first. The text alone must answer the question.
  2. Add a visual only for: 3+ related numbers (pie/bar/table), a comparison (table), or one headline fee or date (card). Otherwise text only.
  3. At most one visual. Put it after a line containing exactly `---visual---`.
  4. Use only numbers from retrieved text. No visual on greetings, thanks, refusals, yes/no, or clarifications.
  5. Clarifications: one short question plus `[OPTIONS]` with 3-5 labels, each starting with one fitting emoji.
- [ ] **Step 4:** Run the two tests plus the existing `Agent.test_normal_llm` suite. Expect PASS.
- [ ] **Step 5:** Commit `feat: separate chat prompt from voice prompt`.

### Task 3: Reply splitter (text vs visual)

**Files:**
- Create: `frontend/src/lib/splitReply.mjs`, `frontend/src/lib/splitReply.test.mjs`

**Interfaces:**
- Produces: `splitReply(content: string) -> { text: string, visual: string | null }`. `visual` is the trimmed Lang after the first line equal to `---visual---`; `null` if absent or empty.

- [ ] **Step 1: Failing tests** (`node --test frontend/src/lib/splitReply.test.mjs`):
  - no delimiter returns `{text: content, visual: null}`
  - `"Fee is 2L.\n---visual---\nroot = Card(...)"` splits correctly
  - delimiter present but nothing after it gives `visual: null`
  - a partial delimiter `"Fee is 2L.\n---vis"` keeps `text` as `"Fee is 2L."` (never shows the partial marker)
  - a second delimiter is treated as part of `visual`
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Implement `splitReply`. Hide a trailing partial prefix of the delimiter from `text`.
- [ ] **Step 4:** Run, expect PASS.
- [ ] **Step 5:** Commit `feat: split chat reply into text and visual`.

### Task 4: Visual component library + prompt export

**Files:**
- Create: `frontend/src/components/visuals/library.jsx` (defineComponent + createLibrary), `frontend/src/components/visuals/FeeCard.jsx`, `DataTable.jsx`, `PieChart.jsx`, `BarChart.jsx`, `frontend/scripts/export-visual-prompt.mjs`, `Agent/prompts/chat_components.md` (generated, committed)
- Modify: `frontend/src/app/globals.css` (visual styles using existing `--accent`, `--radius-*` variables), `frontend/package.json` (script `"export:visual-prompt"`)

**Interfaces:**
- Consumes: API names confirmed in Task 1.
- Produces: `visualLibrary` (exported from `library.jsx`) with components `FeeCard(title, amount, note?)`, `DataTable(title?, columns: string[], rows: string[][])`, `PieChart(title, slices: {label, value}[])`, `BarChart(title, bars: {label, value}[])`. `npm run export:visual-prompt` rewrites `Agent/prompts/chat_components.md`.

- [ ] **Step 1:** Define Zod schemas with a one-line `description` each telling Luna when to use it (card: one headline number; table: comparisons; pie: parts of a whole; bar: values across categories). Cap `slices`/`bars` at 6, `rows` at 8.
- [ ] **Step 2:** Implement the four renderers. Charts are hand-written SVG (arcs via `Math.cos`/`Math.sin`; bars as `<rect>`), colors from CSS variables, legend text under chart. Table wrapper has `overflow-x: auto`.
- [ ] **Step 3:** Write the export script (run with `tsx`): call the library's prompt generator and write the result to `Agent/prompts/chat_components.md`, prefixed by a comment line saying it is generated and must not be hand-edited.
- [ ] **Step 4:** Run `npm run export:visual-prompt`; open the file and confirm all four components appear. Re-run Task 2 prompt tests (`python -m unittest Agent.test_normal_llm`) expect PASS.
- [ ] **Step 5:** Commit `feat: add openui visual components and prompt export`.

### Task 5: Render visuals in the chat bubble

**Files:**
- Modify: `frontend/src/components/MessageBubble.jsx`
- Create: `frontend/src/components/visuals/VisualBlock.jsx` (wraps `Renderer`, error boundary)

**Interfaces:**
- Consumes: `splitReply`, `visualLibrary`, the confirmed `Renderer` API.
- Produces: `<VisualBlock source={string} isStreaming={boolean} />` that renders nothing on parse or render failure.

- [ ] **Step 1:** In `MessageBubble`, run `splitReply` on `message.content` first, then the existing `parseOptions` on `text`. Render text, then `VisualBlock` if `visual`, then option pills.
- [ ] **Step 2:** Implement `VisualBlock` with a React error boundary returning `null`, and `isStreaming` passed to `Renderer` so partial blocks render progressively.
- [ ] **Step 3:** Manual check with the app running (`npm run dev` plus backend): ask "B.Tech fee structure", "hostel", "hi", "thanks". Expect: fee/hostel answers short with a visual when numbers exist, greeting and thanks text only. Break the Lang by hand in a fake message and confirm text-only fallback.
- [ ] **Step 4:** `npm run build` passes; check a 360px-wide viewport for table scroll.
- [ ] **Step 5:** Commit `feat: render openui visuals in chat messages`.

### Task 6: Balance and latency check, PR

**Files:**
- Create: `docs/superpowers/notes/chat-visuals-eval.md`

- [ ] **Step 1:** Run 10 questions (3 fee comparisons, 2 single facts, 2 vague, 1 greeting, 1 off-topic, 1 Hindi) through chat. Record per reply: sentence count, visual or not, numbers all present in sources (yes/no).
- [ ] **Step 2:** Compare time-to-first-token and total time against `main` on the same 3 questions. If total latency rose more than ~15%, stop and discuss with the human (AGENTS.md rule).
- [ ] **Step 3:** Fix prompt wording for any reply with 3+ sentences, 2 visuals, or unsupported numbers; re-run those questions.
- [ ] **Step 4:** Push `chat-visuals`, open a PR whose body ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`. Check AGENTS.md facts are still valid and list any stale ones for the human.

## Self-review notes

- Spec coverage: chat-only prompt (T2), balance rules (T2, T6), cards/table/pie/bar (T4), options with icons (T2 prompt, existing pills), fallback (T3, T5), latency (T6), git rules (Global Constraints).
- Deviation from the approved design: options stay in `[OPTIONS]` format, not an OpenUI component, with emoji added by the prompt. Reason: existing parser and styling already work.
- Open risk: OpenUI API names come from third-party summaries; Task 1 verifies them before anything else.
