"""Call boundaries preserve accepted context and release only owned history."""

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessageChunk

from Agent.normal_llm import NormalLLMAgent
from Agent.voice_conversation import VoiceConversation
from backend.voice_session import run_voice_session
from backend.voice_transport import BrowserVoiceTransport
from tests.agent.test_batch_pageindex import batch_store
from tests.agent.test_graph import make_agent
from tests.agent.test_normal_llm import ScriptedModel
from tests.agent.test_retrieval import answer
from tests.agent.test_voice_conversation import turn
from tests.backend.test_voice_pipeline import (
    AutoTts, OwnedStreamingService, QueueStt, RecordingBrowser, TrackingConnection,
)


class VoiceBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.browser = RecordingBrowser()
        self.stt = QueueStt()
        self.client = SimpleNamespace(
            speech_to_text_realtime_streaming=OwnedStreamingService(lambda: self.stt),
            text_to_speech_streaming=OwnedStreamingService(AutoTts),
        )
        self.patches = [
            patch("backend.voice_session.socket.getaddrinfo", return_value=[]),
            patch.dict(os.environ, {"VOICE_INTERRUPTION_ENABLED": "false"}),
        ]
        for item in self.patches:
            item.start()
        self.task = None

    async def asyncTearDown(self):
        if self.task and not self.task.done():
            await self.browser.command("end_call")
            await asyncio.wait_for(self.task, 1)
        for item in reversed(self.patches):
            item.stop()

    async def start(self, agent, provider="llm_batch"):
        await self.browser.command("start_call", protocol_version=2, thread_id="boundary-call")
        self.task = asyncio.create_task(run_voice_session(
            BrowserVoiceTransport(self.browser), agent, self.client, provider,
        ))
        await self.browser.event("voice_ready")

    async def test_followup_during_speech_setup_keeps_both_accepted_questions(self):
        entered = asyncio.Event()

        class HeldConnection(TrackingConnection):
            async def __aenter__(self):
                entered.set()
                await asyncio.Event().wait()

        class SlowFirstSpeech:
            def __init__(self):
                self.calls = 0

            def connect(self, **kwargs):
                self.calls += 1
                return (HeldConnection(AutoTts()) if self.calls == 1
                        else TrackingConnection(AutoTts()))

        self.client.text_to_speech_streaming = SlowFirstSpeech()
        model = ScriptedModel([[turn("reply", "Which merit scholarship do you mean?")]])
        conversation = VoiceConversation(NormalLLMAgent(batch_store(), model=model))
        await self.start(SimpleNamespace(conversation_session=lambda: conversation))
        question = "Please tell me about TIET scholarships."
        await self.stt.event("RealtimeTranscriptFinal", question)
        await asyncio.wait_for(entered.wait(), 1)
        await self.stt.event("RealtimeTranscriptFinal", "The merit ones.")
        await self.browser.event("tts_done", 2)
        state = model.calls[0][0][1].content
        self.assertIn(question, state)
        self.assertIn("The merit ones.", state)
        self.assertEqual([item["text"] for item in conversation.history if item["role"] == "user"],
                         [question, "The merit ones."])
        self.assertEqual(len(model.calls), 1)

    async def test_empty_vad_keeps_remaining_luna_speech_owned(self):
        release = asyncio.Event()

        class PausedModel:
            def bind_tools(self, *args, **kwargs):
                return self

            async def astream(self, *args, **kwargs):
                yield AIMessageChunk(content="", tool_call_chunks=[{
                    "name": "voice_turn", "id": "reply", "index": 0,
                    "args": '{"action":"reply","reply":"First sentence. ',
                }])
                await release.wait()
                yield AIMessageChunk(content="", tool_call_chunks=[{
                    "name": None, "id": None, "index": 0,
                    "args": 'Second sentence.","source_ids":[],"lookup_id":null}',
                }])

        conversation = VoiceConversation(NormalLLMAgent(batch_store(), model=PausedModel()))
        await self.start(SimpleNamespace(conversation_session=lambda: conversation))
        await self.stt.event("RealtimeTranscriptFinal", "Hello")
        await self.browser.wait_for(lambda: len(self.browser.sent_audio) == 1)
        await self.stt.event("RealtimeVadSpeechStart")
        await self.stt.event("RealtimeVadSpeechEnd")
        await self.stt.event("RealtimeTranscriptFinal", "")
        await self.browser.event("vad_speech_end", 1)
        release.set()
        await self.browser.event("tts_done", 1)
        self.assertEqual(len(self.browser.sent_audio), 2)
        self.assertFalse(any(item["type"] == "response_cancelled" for item in self.browser.sent_json))

    async def test_hangup_deletes_its_graph_history_and_keeps_another_call(self):
        agent, _, _ = make_agent([answer("ready_to_answer"), answer("ready_to_answer")])
        other_config = {"configurable": {"thread_id": "another-call"}}
        async for _event in agent.astream("Another caller's question", config=other_config):
            pass
        await self.start(agent, "jev")
        await self.stt.event("RealtimeTranscriptFinal", "Hello from this browser")
        await self.browser.event("tts_done", 1)
        saver = agent.runnable.checkpointer
        own_config = {"configurable": {"thread_id": "boundary-call"}}
        self.assertIsNotNone(await saver.aget_tuple(own_config))
        await self.browser.command("end_call")
        await asyncio.wait_for(self.task, 1)
        self.assertIsNone(await saver.aget_tuple(own_config))
        self.assertIsNotNone(await saver.aget_tuple(other_config))
