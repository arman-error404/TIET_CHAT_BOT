"""Per-turn latency measurement for voice calls (browser WebSocket and Twilio phone).

HOW THE PIECES FIT TOGETHER
---------------------------
One "turn" = the user says something, Scout answers out loud. The voice session
(`backend/voice_session.py`) creates one `TurnLatency` object when it accepts a user
utterance and then drops "stopwatch marks" on it as the turn moves through the pipeline:

    user stops talking
        |  (1) speech_end         Sarvam VAD "speech end" event (or final transcript, see below)
        v
    Sarvam STT finishes
        |  (2) transcript_final   final transcript event arrives from Sarvam
        v
    GPT-6 Luna agent thinks / reads documents
        |  (3) agent_first_token  first text token streamed by the agent
        v
    text is cut into sentences and sent to Sarvam bulbul TTS
        |  (4) tts_first_request  first sentence handed to TTS
        v
    TTS audio comes back and we forward it to the caller
        |  (5) first_audio_out    first audio chunk handed to the transport
        v                         (browser: WebSocket send / Twilio: media frames)
        |  (6) turn_done          TTS finished and every audio chunk has been handed over
        v
    one JSON record is logged + appended to logs/voice_latency.jsonl

THE KEY METRIC is `time_to_first_audio_ms` = (5) - (1): how long the caller waits in silence.

CLOCKS: all marks use `time.perf_counter()` (monotonic: it never jumps if the system
clock changes, so differences are trustworthy). The record also carries one wall-clock
ISO timestamp (`ts`) purely so you can sort/filter records by date.

PRIVACY: records contain only ids, timings, flags and the transcript LENGTH, never the
transcript text, and never the caller's phone number (`session_id` is a random id made
for each call, it is not the Twilio call SID or thread id).

SAFETY: nothing here talks to Sarvam/OpenRouter/Twilio, and every public function is
wrapped so a logging failure can never break a call.

Environment: `VOICE_LATENCY_LOG` (default "true") turns the whole feature on/off.
"""

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# <repo>/logs/voice_latency.jsonl  (gitignored). Module-level so tests can point it elsewhere.
LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "voice_latency.jsonl"
_write_lock = threading.Lock()

# The Sarvam VAD endpointing setting used by voice_session (silence_duration_ms="500").
# Recorded for reference only: the VAD "speech end" event is expected to fire only after this
# much silence, so the caller's real "stopped talking" moment is probably up to this much EARLIER
# than speech_end (not verified against Sarvam's actual event timing).
VAD_SILENCE_MS = 500

# Marks a TurnLatency accepts. Each is stored once (the FIRST call wins).
MARKS = ("speech_end", "transcript_final", "agent_first_token", "tts_first_request",
         "first_audio_out", "turn_done")


def latency_logging_enabled():
    """True unless VOICE_LATENCY_LOG is set to false/0/no/off."""
    return os.getenv("VOICE_LATENCY_LOG", "true").strip().lower() not in {"false", "0", "no", "off"}


def _ms(start, end):
    """Milliseconds between two perf_counter marks, or None if either is missing."""
    if start is None or end is None:
        return None
    return round((end - start) * 1000, 1)


class TurnLatency:
    """Stopwatch for ONE voice turn. Create it when the user's utterance is accepted."""

    def __init__(self, *, session_id, transport, turn_index, language, transcript_chars,
                 speech_end, speech_end_source, transcript_final):
        self.session_id = session_id
        self.transport = transport                # "browser" or "twilio"
        self.turn_index = turn_index              # 1-based counter within the call
        self.language = language                  # language code Scout answers in, e.g. "hi-IN"
        self.transcript_chars = transcript_chars  # length only, never the text itself
        self.speech_end_source = speech_end_source  # "vad_event" or "final_transcript"
        self.ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self.marks = dict.fromkeys(MARKS)
        self.marks["speech_end"] = speech_end
        self.marks["transcript_final"] = transcript_final
        self.used_retrieval = False   # did the agent read PageIndex documents this turn?
        self.sources_read = 0         # how many source chunks it read
        self.finished = False         # guards against writing the same turn twice

    def mark(self, name):
        """Record `name` the first time it happens; later calls are ignored. Never raises."""
        try:
            if self.marks.get(name) is None:
                self.marks[name] = time.perf_counter()
        except Exception:  # noqa: BLE001 - instrumentation must never break a call.
            pass

    def note_tool_call(self, event):
        """Count document reads from the agent's `tool_call` stream events."""
        try:
            self.used_retrieval = True
            if event.get("name") == "read_source":
                self.sources_read += 1
        except Exception:  # noqa: BLE001
            pass

    def to_record(self, outcome):
        """Build the JSON-serialisable dict that is logged and appended to the .jsonl file."""
        m = self.marks
        return {
            "ts": self.ts,
            "transport": self.transport,
            "session_id": self.session_id,
            "turn_index": self.turn_index,
            "language": self.language,
            "transcript_chars": self.transcript_chars,
            "speech_end_source": self.speech_end_source,
            "vad_silence_ms": VAD_SILENCE_MS,
            # "factual" = the agent read documents; "direct" = it answered without retrieval.
            "route": "factual" if self.used_retrieval else "direct",
            "used_retrieval": self.used_retrieval,
            "sources_read": self.sources_read,
            # outcome: "completed" (TTS finished), "interrupted" (response cancelled) or "error".
            "outcome": outcome,
            "interrupted": outcome == "interrupted",
            # Raw perf_counter marks (seconds, arbitrary origin: only differences mean anything).
            **{f"t_{name}": None if m[name] is None else round(m[name], 4) for name in MARKS},
            # Derived durations in milliseconds (None when a mark is missing, e.g. no audio produced).
            "stt_ms": _ms(m["speech_end"], m["transcript_final"]),
            "agent_first_token_ms": _ms(m["transcript_final"], m["agent_first_token"]),
            "tts_first_audio_ms": _ms(m["tts_first_request"], m["first_audio_out"]),
            "time_to_first_audio_ms": _ms(m["speech_end"], m["first_audio_out"]),  # THE key metric
            "total_turn_ms": _ms(m["speech_end"], m["turn_done"]),
        }


def _append_line(line):
    """Append one line to the .jsonl file (tiny sync write; runs in a worker thread)."""
    try:
        with _write_lock:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except Exception as error:  # noqa: BLE001 - a full disk etc. must not affect the call.
        logger.debug("voice_latency file write failed: %s", type(error).__name__)


def finish_turn(latency, outcome):
    """Log + persist a turn's record exactly once. Safe to call from async code; never raises."""
    try:
        if latency is None or latency.finished:
            return
        latency.finished = True
        record = latency.to_record(outcome)
        line = json.dumps(record, ensure_ascii=False)
        logger.info("voice_latency %s", line)
        try:
            # Fire-and-forget on a worker thread so file I/O never delays the event loop
            # (and still completes if the call's tasks are cancelled right after).
            asyncio.get_running_loop().run_in_executor(None, _append_line, line)
        except RuntimeError:
            _append_line(line)  # no running loop (e.g. called from sync code)
    except Exception as error:  # noqa: BLE001
        logger.debug("voice_latency logging failed: %s", type(error).__name__)
