"""Voice latency logging: one JSON record per turn, no PII, never breaks a call."""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import voice_latency
from backend import voice_pipeline as voice_pipeline_module
from backend.test_voice_pipeline import (
    AutoTts, OwnedStreamingService, QueueStt, RecordingAgent, RecordingBrowser,
)
from backend.voice_latency import TurnLatency, finish_turn


class RetrievalAgent(RecordingAgent):
    """Streams a document-read event before the answer, like the real agent does."""

    async def astream(self, text, **kwargs):
        yield {"type": "tool_call", "name": "read_source", "args": "{}"}
        async for event in super().astream(text, **kwargs):
            yield event


class VoiceLatencyRecordTests(unittest.TestCase):
    def test_derived_fields_and_no_transcript_text(self):
        turn = TurnLatency(
            session_id="abc", transport="browser", turn_index=1, language="en-IN",
            transcript_chars=21, speech_end=10.0, speech_end_source="vad_event", transcript_final=10.2,
        )
        turn.marks.update(agent_first_token=10.7, tts_first_request=10.8, first_audio_out=11.3, turn_done=12.0)
        record = turn.to_record("completed")
        self.assertEqual(record["stt_ms"], 200.0)
        self.assertEqual(record["agent_first_token_ms"], 500.0)
        self.assertEqual(record["tts_first_audio_ms"], 500.0)
        self.assertEqual(record["time_to_first_audio_ms"], 1300.0)
        self.assertEqual(record["total_turn_ms"], 2000.0)
        self.assertEqual(record["route"], "direct")
        self.assertEqual(record["transcript_chars"], 21)
        self.assertNotIn("transcript", record)

    def test_first_mark_wins_and_missing_marks_are_none(self):
        turn = TurnLatency(
            session_id="abc", transport="twilio", turn_index=1, language=None,
            transcript_chars=3, speech_end=1.0, speech_end_source="final_transcript", transcript_final=1.0,
        )
        turn.mark("first_audio_out")
        first = turn.marks["first_audio_out"]
        time.sleep(0.002)
        turn.mark("first_audio_out")
        self.assertEqual(turn.marks["first_audio_out"], first)
        self.assertIsNone(turn.to_record("error")["total_turn_ms"])

    def test_finish_turn_writes_once_and_survives_write_errors(self):
        turn = TurnLatency(
            session_id="abc", transport="browser", turn_index=1, language="en-IN",
            transcript_chars=3, speech_end=1.0, speech_end_source="vad_event", transcript_final=1.1,
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "logs" / "voice_latency.jsonl"
            with patch.object(voice_latency, "LOG_PATH", path):
                finish_turn(turn, "completed")
                finish_turn(turn, "interrupted")  # second call is ignored
            self.assertEqual(len(path.read_text().splitlines()), 1)
        # A path that cannot be created must not raise.
        broken = TurnLatency(
            session_id="x", transport="browser", turn_index=1, language=None,
            transcript_chars=0, speech_end=1.0, speech_end_source="vad_event", transcript_final=1.0,
        )
        with patch.object(voice_latency, "LOG_PATH", Path("/dev/null/nope/voice_latency.jsonl")):
            finish_turn(broken, "completed")


class VoiceLatencySessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "voice_latency.jsonl"
        self.browser, self.stt, self.agent = RecordingBrowser(), QueueStt(), RetrievalAgent()
        client = type("Client", (), {})()
        client.speech_to_text_realtime_streaming = OwnedStreamingService(lambda: self.stt)
        client.text_to_speech_streaming = OwnedStreamingService(AutoTts)
        self.patches = [
            patch.object(voice_latency, "LOG_PATH", self.path),
            patch.object(voice_pipeline_module, "sarvam_client", client),
            patch.object(voice_pipeline_module.socket, "getaddrinfo", return_value=[]),
            patch.dict(os.environ, {"VOICE_LATENCY_LOG": "true", "VOICE_INTERRUPTION_ENABLED": "false"}),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.folder.cleanup()

    async def run_turn(self, with_vad):
        await self.browser.command("start_call", protocol_version=2, thread_id="voice-test")
        task = asyncio.create_task(voice_pipeline_module.voice_pipeline(self.browser, self.agent))
        await self.browser.event("voice_ready")
        if with_vad:
            await self.stt.event("RealtimeVadSpeechStart")
            await self.stt.event("RealtimeVadSpeechEnd")
        await self.stt.event("RealtimeTranscriptFinal", "What are the hostel fees?")
        await self.browser.event("tts_done", 1)
        await self.browser.command("end_call")
        await asyncio.wait_for(task, 1)
        # The write runs on a worker thread; give it a moment.
        for _ in range(50):
            if self.path.exists() and self.path.read_text().strip():
                break
            await asyncio.sleep(0.02)
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    async def test_turn_with_vad_event_is_logged_with_all_marks(self):
        (record,) = await self.run_turn(with_vad=True)
        self.assertEqual(record["transport"], "browser")
        self.assertEqual(record["speech_end_source"], "vad_event")
        self.assertEqual(record["route"], "factual")
        self.assertEqual(record["sources_read"], 1)
        self.assertEqual(record["outcome"], "completed")
        self.assertFalse(record["interrupted"])
        self.assertEqual(record["transcript_chars"], len("What are the hostel fees?"))
        self.assertNotIn("hostel", json.dumps(record))
        for key in ("stt_ms", "agent_first_token_ms", "tts_first_audio_ms",
                    "time_to_first_audio_ms", "total_turn_ms"):
            self.assertIsNotNone(record[key], key)
        self.assertLessEqual(record["time_to_first_audio_ms"], record["total_turn_ms"])

    async def test_without_vad_event_falls_back_to_final_transcript(self):
        (record,) = await self.run_turn(with_vad=False)
        self.assertEqual(record["speech_end_source"], "final_transcript")
        self.assertEqual(record["stt_ms"], 0.0)

    async def test_disabled_flag_writes_nothing(self):
        with patch.dict(os.environ, {"VOICE_LATENCY_LOG": "false"}):
            await self.browser.command("start_call", protocol_version=2, thread_id="voice-test")
            task = asyncio.create_task(voice_pipeline_module.voice_pipeline(self.browser, self.agent))
            await self.browser.event("voice_ready")
            await self.stt.event("RealtimeTranscriptFinal", "Hello")
            await self.browser.event("tts_done", 1)
            await self.browser.command("end_call")
            await asyncio.wait_for(task, 1)
            await asyncio.sleep(0.1)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
