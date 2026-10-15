# How Scout works

Scout answers college questions from saved PageIndex documents and supports chat, browser voice, and Twilio phone calls.
The frontend talks to FastAPI; the backend keeps model and speech credentials private.

## Conversation and document lookup

Normal LLM uses GPT-6 Luna through OpenRouter for both source selection and answers.
Luna chat requests explicitly use `service_tier="fast"`, OpenRouter's alias for priority processing.
The first call sees the nested catalog, including selectable source IDs at every depth.
It can select Hostel M directly without separate calls to open Hostels and Boys' Hostels first.
Only actual returned document text supports factual answers; catalog summaries are navigation hints.

For a voice question, Luna returns one structured action:

```json
{
  "action": "lookup",
  "reply": "I'll check the scholarship eligibility and amounts.",
  "source_ids": ["actual_source_id"],
  "lookup_id": null,
  "lookup_ids": []
}
```

The reply is spoken immediately, while a background job reads the selected sources and uses the same model to prepare the answer.
The first spoken lookup notice reserves a call-owned job while source selection is still streaming.
The current spoken turn subscribes to that answer stream.
The model runs when a message or result needs processing; it is not continuously thinking between turns.

| Action | Meaning |
| --- | --- |
| `reply` | Speak a direct or evidence-backed answer. |
| `lookup` | Speak a short notice and start a source batch. |
| `wait` | Answer a status question and keep the existing job. |
| `resume` | Return to a pending or completed lookup. |
| `cancel` | Explicitly stop one or several named lookups and discard their results. |

Luna writes the action first, allowing the application to distinguish streamed answer text from a short notice.
Only lookup actions contain source IDs; actions managing an existing lookup name its ID.
Cancellation can name up to four lookup IDs in one action, including every job when the caller asks to stop all searches.
The prompt requires natural phrasing in the caller's language and forbids invented facts or remaining-time estimates.

## Calls, latency, and topic changes

A greeting uses one model call.
A factual question normally uses two: choose sources and speak the notice, then generate the grounded answer.
One additional source batch makes it three calls.
Local source reads do not call another model.

A status question adds one main-model call while the existing read and answer generation continue.
It preserves source selection, reads, and answer generation without a separate pending-lookup classifier.
Background work makes conversation possible during a wait; it does not eliminate generation or speech-provider latency.

If the caller switches from scholarships to hostels, scholarship work continues silently while Scout discusses hostels.
Returning to scholarships uses one routing call to replay the completed same-language answer, without repeating the read or answer generation.
A language change adds a rephrasing call using saved evidence.
Explicit cancellation invalidates the job before cleanup, so late results cannot become speech.

Each call retains at most four bounded lookup results and answer streams.
When all job slots are busy, Scout gives a short reply in the caller's language and preserves the existing searches.
Only completed jobs may be evicted; returning to an evicted topic requires a fresh lookup.
Hangup cancels all remaining jobs and clears the call's evidence and conversation.
Accepted caller messages enter call history before speech setup, and each lookup saves the context needed to answer its original question.

## Source and request limits

A batch contains at most six source IDs across three document roots.
The backend validates IDs and rereads, derives branches, preserves whole source chunks, and reports omissions rather than inventing missing information.
Missing-source warnings persist until those sources are actually read.
A lookup permits two source batches.
Defaults are 15 seconds per operation, 45 seconds per spoken turn/background job, and 32,000 bytes of evidence per lookup.
Catalogs and complete model requests are capped at 96,000 and 160,000 bytes.
See `.env.example` for configuration names.

Chat retains the existing `reply(text)` / `read_pageindex(source_ids)` loop and thread-scoped history.
Voice has call-local job ownership and does not concurrently modify chat graph checkpoints.
Decisions and Jev remain supported retrieval options; their navigation and answer paths are separate from Luna's conversation controller.
The standalone legacy LLM tool loop remains available through `RETRIEVAL_MODE=llm`.

## Speech and interruptions

A call owns recognition, language, conversation, and document jobs.
A spoken response owns its TTS socket, text queue, playback state, and response ID.
Replacing speech detaches the old subscription without implicitly cancelling its document job.
Short notices are explicitly flushed to TTS; intermediate flush completions do not end the following answer.
Final answer text streams into speech as it arrives.
Progress and answers appear separately in the transcript.

With `VOICE_INTERRUPTION_ENABLED=true`, the existing Jev classifier handles speech overlapping an audible answer.
Listening acknowledgments preserve playback; questions, corrections, uncertainty, and classifier failure give the caller the floor.
Short utterances such as "no" and "what" are interpreted with context rather than filtered locally.
Luna handles utterances during pending lookups itself, including when playback classification is disabled.
Other providers retain their existing contextual pending-status handling.

Optional speculative pause retains audio for a possible resume.
Response and utterance IDs reject stale audio, decoding callbacks, and playback feedback after cancellation.
Recognition also tracks the provider's utterance IDs, retaining delayed transcripts until the current speaker has finished.
Accepted response handoffs and speech cleanup survive later speech detection; a newer accepted question can replace them.
Browser voice uses protocol 2, PCM16 input at 16 kHz, and mono WAV output at 22,050 Hz.
Speech detection alone does not discard browser playback; permanent cancellation follows the server's response cancellation event.
Empty recognition restores the current listening, thinking, or speaking state, and status exchanges preserve transcript order.
Microphone uploads are capped at 64 KiB of pending data; a stalled connection ends with a reconnect message instead of replaying old speech.
TTS connection and configuration each have a 15-second deadline.
Twilio uses raw mono mu-law at 8 kHz and preserves its marked-segment pacing and clear-on-cancel behavior.
Phone speculative pause stops new sends immediately and confirms the pause after submitted audio has drained.
Deploy frontend and backend together.

## Phone calls

Twilio bidirectional Media Streams connects to the shared voice session through signed HTTPS/WSS routes.
Only the configured mobile is allowed, and outbound dialing is an explicit local command.
Webhook bodies are read incrementally with a size limit and deadline before form signature validation.
Caller ID limits routing; it is not authentication for sensitive actions.
Account streaming access, recipient verification, and India geographic permissions must be checked on the actual account.
Current trial restrictions and India requirements are documented by [Twilio](https://www.twilio.com/docs/usage/trials/try-out-voice#blocked-verbs) and its [India calling guidelines](https://www.twilio.com/en-us/guidelines/in/voice).

Run one backend worker without auto-reload and keep the laptop and network available:

```bash
uv run uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

In another terminal, start the tunnel:

```bash
ngrok http 8000 --traffic-policy-file ngrok-telephony.yml --inspect=false
```

Use ngrok's HTTPS origin as `TWILIO_PUBLIC_BASE_URL`, then restart the backend.
Configure the number's incoming webhook as `https://<domain>/api/telephony/voice`, method POST.
The tunnel exposes only signed telephony routes; a browser login or challenge must not block them.
The default is one concurrent call with a 600-second maximum.

Outbound request IDs prevent duplicate dialing.
If a creation attempt times out, check Twilio Console and reconcile it using `uv run python -m backend.call_scout --resolve-request <id> --call-sid CA...`.
Use `--no-call-created` instead of `--call-sid` only when Console confirms no call was created.
Do not delete `.state/phone-calls.sqlite3` or blindly redial after an ambiguous failure.
No recording or automatic call-creation retry is enabled.

## Code and prompts

| Location | Responsibility |
| --- | --- |
| `Agent/voice_conversation.py` | Main voice turns, background jobs, cached answers, and cancellation. |
| `Agent/normal_llm.py`, `batch_pageindex.py` | Chat retrieval loop and shared validated source reads. |
| `Agent/graph.py`, `retrieval.py` | Provider routing, chat history, and Decisions/Jev retrieval. |
| `Agent/prompts/voice_conversation.md` | Voice actions, topic changes, and evidence rules. |
| `Agent/prompts/normal_llm.md` | Ordinary source-selection loop. |
| `backend/voice_session.py`, `voice_response.py` | Shared recognition, speech, and response lifecycle. |
| `backend/voice_interruption.py`, `voice_language.py` | Audible interruption decisions and accepted language. |
| `backend/voice_transport.py`, `twilio_*` | Browser/phone adapters, signed admission, and phone playback. |
| `tests/agent`, `tests/backend`, `tests/frontend` | Model, session, transport, and playback regressions. |

The remaining prompts support active Decisions/Jev or standalone legacy paths.
API endpoints and command-line tools are entry points even when they are not imported by the frontend.
`cloud_index.py` is the supported ingestion script; the saved corpus is retained under `pageindex_data/`.

## Verification boundaries

Run the commands in [README](README.md#verification).
Tests use generated documents and mocked providers, including actual browser/Twilio adapters and native SDK HTTP fixtures.
Live Luna checks with generated documents cover English/Hindi conversation, status, topic changes, cached reuse, and cancellation.
These checks do not establish real microphone playback, Twilio/carrier behavior, or improved audible latency.
Earlier standalone Sarvam codec and short-phrase probes succeeded; a later retest returned exhausted-credit error 402.
Fresh integrated voice and phone tests remain separate acceptance checks.
