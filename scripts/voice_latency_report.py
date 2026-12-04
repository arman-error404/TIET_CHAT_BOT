"""Summarise logs/voice_latency.jsonl (written by backend/voice_latency.py).

Usage:
    uv run python scripts/voice_latency_report.py
    uv run python scripts/voice_latency_report.py --since 2026-12-04
    uv run python scripts/voice_latency_report.py --file path/to/other.jsonl

For every latency metric it prints n, min, median, p90, p95 and max (milliseconds),
first for all turns, then split by transport (browser / twilio) and by route
(factual = the agent read documents, direct = it answered without retrieval).
Only COMPLETED, non-interrupted turns are included, because interrupted or failed turns
are missing the later timestamps. Uses only the standard library.
"""

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_FILE = Path(__file__).resolve().parent.parent / "logs" / "voice_latency.jsonl"

# (record field, label). time_to_first_audio_ms is the headline number for the poster.
METRICS = [
    ("time_to_first_audio_ms", "time to first audio (speech end -> first audio)"),
    ("stt_ms", "stt (speech end -> final transcript)"),
    ("agent_first_token_ms", "agent first token (transcript -> first token)"),
    ("tts_first_audio_ms", "tts first audio (first TTS request -> first audio)"),
    ("total_turn_ms", "total turn (speech end -> turn done)"),
]


def percentile(sorted_values, pct):
    """Nearest-rank percentile of an already sorted, non-empty list."""
    rank = max(1, math.ceil(pct / 100 * len(sorted_values)))
    return sorted_values[rank - 1]


def median(sorted_values):
    middle = len(sorted_values) // 2
    if len(sorted_values) % 2:
        return sorted_values[middle]
    return (sorted_values[middle - 1] + sorted_values[middle]) / 2


def load(path, since):
    """Read records, skipping blank/corrupt lines; keep those at or after `since`."""
    records, skipped = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if since and datetime.fromisoformat(record["ts"]) < since:
                continue
            records.append(record)
        except (ValueError, KeyError, TypeError):
            skipped += 1
    return records, skipped


def print_table(title, records):
    print(f"\n=== {title}  (turns: {len(records)}) ===")
    if not records:
        return
    print(f"{'metric':<52}{'n':>4}{'min':>9}{'median':>9}{'p90':>9}{'p95':>9}{'max':>9}")
    for field, label in METRICS:
        values = sorted(r[field] for r in records if r.get(field) is not None)
        if not values:
            print(f"{label:<52}{0:>4}   (no data)")
            continue
        print(f"{label:<52}{len(values):>4}{values[0]:>9.0f}{median(values):>9.0f}"
              f"{percentile(values, 90):>9.0f}{percentile(values, 95):>9.0f}{values[-1]:>9.0f}")


def main():
    parser = argparse.ArgumentParser(description="Summarise voice turn latency (ms).")
    parser.add_argument("--file", type=Path, default=DEFAULT_FILE, help="JSONL file to read")
    parser.add_argument("--since", help="only records on/after this ISO date or datetime (UTC)")
    args = parser.parse_args()

    since = None
    if args.since:
        since = datetime.fromisoformat(args.since)
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
    if not args.file.exists():
        raise SystemExit(f"No latency file at {args.file}. Talk to Scout first (VOICE_LATENCY_LOG must be true).")

    records, skipped = load(args.file, since)
    completed = [r for r in records if r.get("outcome") == "completed"]
    print(f"File: {args.file}")
    print(f"Records: {len(records)}  completed: {len(completed)}  "
          f"interrupted: {sum(1 for r in records if r.get('interrupted'))}  "
          f"error: {sum(1 for r in records if r.get('outcome') == 'error')}  skipped lines: {skipped}")
    sources = {}
    for r in completed:
        sources[r.get("speech_end_source")] = sources.get(r.get("speech_end_source"), 0) + 1
    print(f"speech_end source (completed turns): {sources}")
    print("Note: the VAD speech-end event is expected to fire only after the 500 ms silence window "
          "(silence_duration_ms), so 'since the caller actually stopped talking' is likely ~500 ms more.")

    print_table("ALL TRANSPORTS, ALL ROUTES", completed)
    for transport in sorted({r.get("transport") for r in completed}):
        print_table(f"transport = {transport}", [r for r in completed if r.get("transport") == transport])
    for route in ("factual", "direct"):
        print_table(f"route = {route}", [r for r in completed if r.get("route") == route])
    for transport in sorted({r.get("transport") for r in completed}):
        for route in ("factual", "direct"):
            subset = [r for r in completed if r.get("transport") == transport and r.get("route") == route]
            if subset:
                print_table(f"transport = {transport}, route = {route}", subset)


if __name__ == "__main__":
    main()
