# TIET Chat Bot

Scout answers college questions from saved PageIndex documents, with text chat, browser voice, and Twilio phone calls.
See [ARCHITECTURE.md](ARCHITECTURE.md) for the conversation flow, model-call counts, ownership, and operating details.

## Run locally

Copy `.env.example` to `.env` and fill in the server-side keys.
`OPENROUTER_API_KEY` enables models; `SARVAM_API_KEY` enables voice; `TYPESAFE_API_KEY` enables Jev retrieval and optional playback classification.
Never put credentials in `NEXT_PUBLIC_` variables.

From the project root:

```bash
uv venv
uv pip sync requirements.lock.txt
uv run uvicorn backend.main:app --reload --port 8000
```

In another terminal:

```bash
cd frontend
npm ci
npm run dev
```

Open `http://localhost:3000`; the backend runs at `http://localhost:8000`.
Set `NEXT_PUBLIC_API_URL` if the frontend needs a different backend origin.

## Conversation behavior

The dropdown chooses Decisions, Jev, or Normal LLM (GPT-6 Luna) for chat and new browser calls.
Phone calls use `TWILIO_RETRIEVAL_PROVIDER` from the server configuration.
It starts at Normal LLM; requests omitting a provider still default to Decisions at the API boundary.
The provider stays fixed during a call.

Luna normally uses two calls for a factual question: speak a contextual notice and select sources together, then answer from returned evidence.
A second source batch makes it three calls.
Status questions use the same main model without restarting the lookup or answer already in progress.
Topic changes park earlier work; returning to a topic reuses its cached answer; explicit cancellation discards it.
Short notices play before the full answer, and final text streams into speech.
See [the flow and limits](ARCHITECTURE.md#conversation-and-document-lookup).

## Phone calls

Fill in `TWILIO_*` configuration and follow [phone setup](ARCHITECTURE.md#phone-calls) for streaming access, the restricted tunnel, and signed webhooks.
Only the configured mobile may call Scout or receive an outbound call.
Use one backend worker without auto-reload during phone calls.

To call your mobile explicitly:

```bash
uv run python -m backend.call_scout --request-id call-001
```

Request IDs prevent duplicate dialing.
After an ambiguous timeout, reconcile the existing request as described in the guide; do not delete the dialing ledger or blindly redial.
The optional `uv run python -m backend.phone_probe` tests live speech codecs without placing a phone call and uses Sarvam credits.

## Documents and tracing

Calls read cached JSON from `pageindex_data/`; they do not crawl the website live.
To refresh documents, put downloaded PDFs in `PDFS/`, set `PAGEINDEX_API_KEY`, and run `uv run python cloud_index.py`.
This uses PageIndex Cloud, saves results locally, and retains the mapping in `doc_ids.json`.
Restart the backend after updating documents.

Set `LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`, and optionally `LANGSMITH_PROJECT` for traces of model calls, source reads, timing, and errors.
Traces show observable activity, not internal reasoning.
Planned product ideas are in [future.md](future.md).

## Verification

All tests live under `tests/`, separated by area.
Run from the project root:

```bash
LANGSMITH_TRACING=false uv run python -m unittest discover -s tests -t .
node --test tests/frontend/*.test.mjs
```

From `frontend/`, `npm test` runs the voice playback, input, and call overlay regressions; `npm run build` verifies the production build.
Python tests mock providers and use generated documents.
Live model checks, real microphone playback, and actual phone calls are separate evidence; see [verification boundaries](ARCHITECTURE.md#verification-boundaries).
