"""Mocked Twilio sessions preserve lookup work across status speech."""

import asyncio
import base64
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sarvamai.types.audio_output import AudioOutput
from sarvamai.types.audio_output_data import AudioOutputData

from tests.backend.test_twilio import CALL, STREAM, SETTINGS, Socket, call_params, stream_start
from tests.backend.test_voice_pipeline import AutoTts, OwnedStreamingService, PendingLookupAgent, QueueStt
from backend.twilio_security import CallRegistry
from backend.twilio_transport import TwilioVoiceTransport
from backend.voice_interruption import InterruptionDecision
from backend.voice_session import run_voice_session
from backend.voice_transport import VoiceInput


class MarkReturningSocket(Socket):
    def __init__(self):
        super().__init__()
        self.sequence = 0

    async def send_json(self, message):
        await super().send_json(message)
        if message["event"] == "mark":
            self.sequence += 1
            await self.incoming.put({"text": json.dumps({
                "event": "mark", "streamSid": STREAM,
                "sequenceNumber": str(self.sequence), "mark": message["mark"],
            })})


class RecordingTwilio(TwilioVoiceTransport):
    def __init__(self, socket, admission):
        super().__init__(socket, admission)
        self.events = []
        self.changed = asyncio.Event()

    async def send_event(self, message):
        self.events.append(message)
        await super().send_event(message)
        self.changed.set()

    async def send_audio(self, chunk):
        await super().send_audio(chunk)
        self.changed.set()

    async def wait_for(self, predicate):
        async def wait():
            while True:
                self.changed.clear()
                if predicate():
                    return
                await self.changed.wait()
        await asyncio.wait_for(wait(), 1)

    async def event(self, kind, response_id=None):
        await self.wait_for(lambda: any(event["type"] == kind and (
            response_id is None or event.get("response_id") == response_id
        ) for event in self.events))


class PhoneTts(AutoTts):
    async def speak(self, text):
        await self.events.put(AudioOutput(data=AudioOutputData(
            content_type="audio/mulaw", audio=base64.b64encode(b"\xff" * 160).decode(),
        )))


class TwilioLookupStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.socket = MarkReturningSocket()
        registry = CallRegistry(SETTINGS)
        call = registry.reserve(call_params())
        self.transport = RecordingTwilio(self.socket, registry.attach(stream_start(call)))
        self.stt = QueueStt()
        self.agent = PendingLookupAgent()
        self.classifier = SimpleNamespace(classify=AsyncMock(), aclose=AsyncMock())
        self.classifier.classify.return_value = InterruptionDecision("status", None, 1)
        self.client = SimpleNamespace(
            speech_to_text_realtime_streaming=OwnedStreamingService(lambda: self.stt),
            text_to_speech_streaming=OwnedStreamingService(PhoneTts),
        )
        self.patches = [
            patch("backend.voice_session.socket.getaddrinfo", return_value=[]),
            patch.dict(os.environ, {"VOICE_INTERRUPTION_ENABLED": "false"}),
        ]
        for item in self.patches:
            item.start()
        self.transport.start()
        self.task = asyncio.create_task(run_voice_session(
            self.transport, self.agent, self.client, "llm_batch",
            classifier_factory=lambda **_: self.classifier,
        ))
        await self.transport.event("tts_done", 1)  # Initial phone greeting.
        await self.stt.event("RealtimeTranscriptFinal", "What are the hostel fees?")
        await self.transport.event("agent_progress", 2)
        await self.transport.wait_for(lambda: len([m for m in self.socket.history if m["event"] == "media"]) >= 2)

    async def asyncTearDown(self):
        await self.transport.inputs.put(VoiceInput("disconnect"))
        await asyncio.wait_for(self.task, 1)
        await self.transport.aclose()
        for item in reversed(self.patches):
            item.stop()

    async def ask(self, text):
        await self.stt.event("RealtimeVadSpeechStart")
        await self.stt.event("RealtimeVadSpeechEnd")
        await self.stt.event("RealtimeTranscriptFinal", text)

    async def test_status_audio_keeps_phone_lookup_and_original_results(self):
        history_start = len(self.socket.history)
        await self.ask("How much time?")
        await self.transport.event("status_reply", 2)
        await self.transport.wait_for(lambda: len([m for m in self.socket.history if m["event"] == "media"]) >= 3)
        self.assertEqual(len(self.agent.calls), 1)
        self.assertEqual(self.agent.results, [])
        self.assertFalse(self.agent.cancelled.is_set())
        self.assertFalse(any(m["event"] == "clear" for m in self.socket.history[history_start:]))
        self.assertFalse(any(e["type"] == "tts_done" and e["response_id"] == 2 for e in self.transport.events))
        context = self.classifier.classify.await_args.args[1]
        self.assertTrue(context["lookup_pending"])
        self.assertEqual(context["last_user_text"], "What are the hostel fees?")
        self.agent.release.set()
        await self.transport.event("tts_done", 2)
        self.assertEqual(self.agent.results, ["original-source-id"])
        self.assertEqual(self.agent.calls[0][1]["config"]["configurable"]["thread_id"], "phone:" + CALL)
        self.assertEqual([e["full_content"] for e in self.transport.events if e["type"] == "agent_done"], [self.agent.text])
        self.assertEqual(len(self.client.text_to_speech_streaming.connections), 2)  # Greeting plus original response.

    async def test_cancel_rejects_late_phone_lookup_results_and_audio(self):
        self.classifier.classify.return_value = InterruptionDecision("cancel", None, 1)
        old_socket = self.client.text_to_speech_streaming.connections[-1].socket
        await self.ask("Stop checking, never mind.")
        await self.transport.event("response_cancelled", 2)
        await asyncio.wait_for(self.agent.cancelled.wait(), 1)
        connection = self.client.text_to_speech_streaming.connections[-1]

        async def wait_closed():
            while not connection.closed:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_closed(), 1)
        before = len([m for m in self.socket.history if m["event"] == "media"])
        await old_socket.events.put(AudioOutput(data=AudioOutputData(
            content_type="audio/mulaw", audio=base64.b64encode(b"stale-audio").decode(),
        )))
        self.agent.release.set()
        await asyncio.sleep(0)
        self.assertEqual(len(self.agent.calls), 1)
        self.assertEqual(self.agent.results, [])
        self.assertEqual(len([m for m in self.socket.history if m["event"] == "media"]), before)
        self.assertTrue(any(m["event"] == "clear" for m in self.socket.history))
        self.assertFalse(any(e["type"] == "agent_done" for e in self.transport.events))
        self.assertTrue(self.client.text_to_speech_streaming.connections[-1].closed)

    async def test_replacement_cancels_phone_lookup_and_keeps_new_answer(self):
        self.classifier.classify.return_value = InterruptionDecision("take_turn", None, 1)
        await self.ask("Instead, how long is the MBA programme?")
        await self.transport.event("tts_done", 3)
        self.assertTrue(self.agent.cancelled.is_set())
        self.assertEqual(self.agent.results, [])
        self.assertEqual([text for text, _ in self.agent.calls], ["What are the hostel fees?", "Instead, how long is the MBA programme?"])
        self.assertEqual([e["full_content"] for e in self.transport.events if e["type"] == "agent_done"], ["Replacement answer."])
        self.assertFalse(any("Stale" in e.get("content", "") for e in self.transport.events))
