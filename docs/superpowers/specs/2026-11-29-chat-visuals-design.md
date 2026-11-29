# Chat visuals + shorter replies (design)

## Intent
Chat replies are long and boring. Make them short, and add visuals (cards, tables, charts, icon options) where they help. Voice and phone are untouched.

## Goals
- Text answers the question alone, in 1-2 sentences. A visual supports it, never replaces it.
- At most ONE visual per reply.
- Clarifying questions always offer clickable options with icons.

## Non-goals / anti-goals
- No visual on greetings, thanks, refusals, yes/no, or a single short fact.
- No invented numbers. Visuals use only values from retrieved source text.
- A visual-only reply with no text is a failure.
- No added latency or changes on the voice/phone path.

## Approaches considered
- A: custom `[VISUAL]` JSON blocks, hand-written SVG charts. No new dependency.
- B: OpenUI (`@openuidev/react-lang`). Streams visuals as they arrive, typed components.
- Picked: **B (OpenUI)**, chosen by the user, who has used it before. 

## Design
1. **Chat-only prompt**: new `Agent/prompts/normal_llm_chat.md`. `normal_llm.py` loads it when `voice=False`; voice keeps `normal_llm.md`.
2. **Components** (Zod, in frontend): FeeCard, DataTable, PieChart, BarChart, Options (with emoji icons).
3. **Prompt generation**: a node script exports OpenUI's generated component prompt to `Agent/prompts/chat_components.md` (committed). Python appends it to the chat prompt.
4. **Wire format**: Luna's `reply.text` contains plain text plus OpenUI Lang. Backend and tool schema unchanged.
5. **Frontend**: `MessageBubble.jsx` renders text first, then the OpenUI block. The old `[OPTIONS]` parsing stays as a fallback.
6. **Fallback**: if OpenUI output fails to parse, show the text part only.

## Balance rules (in the chat prompt)
- Text first, 1-2 sentences, always self-sufficient.
- Visual only if: 3+ related numbers (chart/table), a comparison (table), or one headline fee/date (card).
- Otherwise text only.

## Constraints
- Latency: visual output adds ~50-150 tokens; shorter text should offset it. Measure before/after.
- Streaming: text must still stream first.

## Left to the builder
Exact component props, icon set, theme styling, bundle-size check, and tests for parse-failure fallback.

## Git
New branch off `main` (not `codex/`), small commits, PR. Current uncommitted changes on `luna-fast-mode` (`service_tier="fast"`, `package-lock.json`) stay out of this branch.
