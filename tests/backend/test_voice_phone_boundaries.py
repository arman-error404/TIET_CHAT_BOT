"""Shared Luna lifecycle over actual Twilio frames, with mocked speech/model providers."""

import asyncio
import base64
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessageChunk
from sarvamai.types.audio_output import AudioOutput
from sarvamai.types.audio_output_data import AudioOutputData
from sarvamai.types.event_response import EventResponse
from sarvamai.types.event_response_data import EventResponseData

from Agent.normal_llm import NormalLLMAgent
from Agent.voice_conversation import VoiceConversation
from backend.twilio_security import CallRegistry
from backend.twilio_transport import TwilioVoiceTransport
from backend.voice_session import run_voice_session
from tests.agent.test_batch_pageindex import batch_store
from tests.agent.test_voice_conversation import turn
from tests.backend.test_twilio import SETTINGS, STREAM, Socket, call_params, stream_start
from tests.backend.test_voice_pipeline import FakeTtsSocket, OwnedStreamingService, QueueStt


class MarkedPhoneSocket(Socket):
    def __init__(self):
        super().__init__()
        self.sequence = 0

    async def send_json(self, message):
        await super().send_json(message)
        if message["event"] == "mark":
            self.sequence += 1
            self.incoming.put_nowait({"text": json.dumps({
                "event": "mark", "streamSid": STREAM, "sequenceNumber": str(self.sequence),
                "mark": message["mark"],
            })})


class PhoneTts(FakeTtsSocket):
    def __init__(self):
        super().__init__()
        self.convert.side_effect = self.speak
        self.flush.side_effect = self.finish

    async def speak(self, _text):
        await self.events.put(AudioOutput(data=AudioOutputData(
            content_type="audio/mulaw", audio=base64.b64encode(b"\xff" * 160).decode(),
        )))

    async def finish(self):
        await self.events.put(EventResponse(data=EventResponseData(event_type="final")))


class DelayedSelectionModel:
    def __init__(self, source_id):
        self.source_id = source_id
        self.release = asyncio.Event()
        self.selection_closed = asyncio.Event()
        self.calls = []

    def bind_tools(self, *args, **kwargs):
        return self

    async def astream(self, messages, **kwargs):
        question = messages[-1].content
        self.calls.append(question)
        if question == "Scholarships?":
            try:
                yield AIMessageChunk(content="", tool_call_chunks=[{
                    "name": "voice_turn", "id": "selection", "index": 0,
                    "args": '{"action":"lookup","reply":"I will check scholarships."',
                }])
                await self.release.wait()
                yield AIMessageChunk(content="", tool_call_chunks=[{
                    "name": None, "id": None, "index": 0,
                    "args": ',"source_ids":' + json.dumps([self.source_id])
                            + ',"lookup_id":null,"lookup_ids":[]}',
                }])
            finally:
                self.selection_closed.set()
        elif question in {"How much time?", "Stop searching."}:
            state = json.loads(messages[1].content.split("\n", 1)[1])
            lookup_id = state["lookups"][0]["lookup_id"]
            if question == "How much time?":
                yield turn("wait", "I am still checking.", lookup_id=lookup_id)
            else:
                yield turn("cancel", "I stopped that search.", lookup_ids=[lookup_id])
        else:
            yield turn("reply", "Verified scholarship answer.")


class PhoneLookupBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        registry = CallRegistry(SETTINGS)
        admission = registry.reserve(call_params())
        registry.attach(stream_start(admission))
        self.socket = MarkedPhoneSocket()
        self.transport = TwilioVoiceTransport(self.socket, admission)
        self.transport.start()
        self.stt = QueueStt()
        agent = NormalLLMAgent(batch_store(), model=SimpleNamespace())
        self.model = DelayedSelectionModel(agent.index.source_ids[0])
        agent.model = self.model
        self.conversation = VoiceConversation(agent)
        read_patch = patch.object(agent.index, "read", wraps=agent.index.read)
        self.read = read_patch.start()
        self.addCleanup(read_patch.stop)
        self.client = SimpleNamespace(
            speech_to_text_realtime_streaming=OwnedStreamingService(lambda: self.stt),
            text_to_speech_streaming=OwnedStreamingService(PhoneTts),
        )
        self.events = []
        self.changed = asyncio.Event()
        send_event = self.transport.send_event

        async def record(message):
            await send_event(message)
            self.events.append(message)
            self.changed.set()

        self.transport.send_event = record
        self.patches = [
            patch("backend.voice_session.socket.getaddrinfo", return_value=[]),
            patch.dict(os.environ, {"VOICE_INTERRUPTION_ENABLED": "false"}),
        ]
        for item in self.patches:
            item.start()
        self.session = asyncio.create_task(run_voice_session(
            self.transport, SimpleNamespace(conversation_session=lambda: self.conversation),
            self.client, "llm_batch",
        ))
        await self.wait_event("tts_done", 1)  # Automatic phone greeting.

    async def asyncTearDown(self):
        self.model.release.set()
        await self.transport.aclose()
        await asyncio.wait_for(self.session, 1)
        for item in reversed(self.patches):
            item.stop()

    async def wait_event(self, kind, response_id):
        async def wait():
            while True:
                self.changed.clear()
                found = next((item for item in self.events if item["type"] == kind
                              and item.get("response_id") == response_id), None)
                if found:
                    return found
                await self.changed.wait()

        return await asyncio.wait_for(wait(), 1)

    async def test_phone_status_preserves_source_selection_and_original_answer(self):
        await self.stt.event("RealtimeTranscriptFinal", "Scholarships?")
        await self.wait_event("agent_progress", 2)
        await self.stt.event("RealtimeTranscriptFinal", "How much time?")
        await self.wait_event("agent_progress", 3)
        self.model.release.set()
        answer = await self.wait_event("agent_done", 3)
        await self.wait_event("tts_done", 3)
        self.assertEqual(answer["full_content"], "Verified scholarship answer.")
        self.assertEqual(self.conversation.lookups["1"].question, "Scholarships?")
        self.read.assert_called_once()
        self.assertEqual(len(self.model.calls), 3)
        self.assertTrue(any(item["event"] == "media" for item in self.socket.history))
        self.assertFalse(self.transport.failed)

    async def test_phone_cancellation_rejects_late_selection_and_stale_audio(self):
        await self.stt.event("RealtimeTranscriptFinal", "Scholarships?")
        await self.wait_event("agent_progress", 2)
        await self.stt.event("RealtimeTranscriptFinal", "Stop searching.")
        await self.wait_event("tts_done", 3)
        self.model.release.set()
        await asyncio.wait_for(self.model.selection_closed.wait(), 1)
        self.assertEqual(self.conversation.lookups["1"].status, "cancelled")
        self.read.assert_not_called()
        self.assertEqual(len(self.model.calls), 2)
        self.assertFalse(any(item.get("content") == "Verified scholarship answer."
                             for item in self.events))
        self.assertTrue(any(item["event"] == "clear" for item in self.socket.history))
        self.assertFalse(self.transport.failed)
