"""Actual browser/Twilio adapters with mocked model, recognition, and synthesis."""

import asyncio
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from Agent.normal_llm import NormalLLMAgent
from tests.agent.test_batch_pageindex import batch_store
from tests.agent.test_graph import make_agent
from tests.agent.test_normal_llm import ScriptedModel
from tests.agent.test_voice_conversation import turn
from Agent.voice_conversation import VoiceConversation
from tests.backend.test_twilio import SETTINGS, call_params, stream_start
from tests.backend.test_voice_pipeline import AutoTts, OwnedStreamingService, QueueStt, RecordingBrowser
from tests.backend.test_voice_status import MarkReturningSocket, PhoneTts, RecordingTwilio
from backend.twilio_security import CallRegistry
from backend.voice_session import run_voice_session
from backend.voice_transport import BrowserVoiceTransport, VoiceInput


class BrowserConversationTests(unittest.IsolatedAsyncioTestCase):
    phone = False
    enabled = False

    async def asyncSetUp(self):
        self.stt = QueueStt()
        self.model = ScriptedModel([])
        self.normal = NormalLLMAgent(batch_store(), model=self.model)
        self.conversation = VoiceConversation(self.normal)
        self.agent, _, _ = make_agent([])
        self.agent.normal_agent = self.normal
        self.agent.conversation_session = lambda: self.conversation
        self.classifier = SimpleNamespace(classify=AsyncMock(), aclose=AsyncMock())
        self.started = threading.Event()
        self.release = threading.Event()
        original = self.normal.index.read

        def held_read(*args):
            self.started.set()
            if not self.release.wait(2):
                raise TimeoutError("Fixture read was not released")
            return original(*args)

        self.patches = [patch.object(self.normal.index, "read", side_effect=held_read),
                        patch("backend.voice_session.socket.getaddrinfo", return_value=[]),
                        patch.dict(os.environ, {"VOICE_INTERRUPTION_ENABLED": str(self.enabled).lower()})]
        for item in self.patches:
            item.start()
        self.client = SimpleNamespace(
            speech_to_text_realtime_streaming=OwnedStreamingService(lambda: self.stt),
            text_to_speech_streaming=OwnedStreamingService(PhoneTts if self.phone else AutoTts),
        )
        if self.phone:
            self.socket = MarkReturningSocket()
            registry = CallRegistry(SETTINGS)
            call = registry.reserve(call_params())
            self.transport = RecordingTwilio(self.socket, registry.attach(stream_start(call)))
            self.transport.start()
            self.base = 2  # Phone greeting is response 1.
        else:
            self.socket = RecordingBrowser()
            self.transport = BrowserVoiceTransport(self.socket)
            await self.socket.command("start_call", protocol_version=2)
            self.base = 1
        self.task = asyncio.create_task(run_voice_session(
            self.transport, self.agent, self.client, "llm_batch", classifier_factory=lambda **_: self.classifier,
        ))
        if self.phone:
            await self.event("tts_done", 1)
        else:
            await self.event("voice_ready")
        self.script(turn("lookup", "Let me check", list(self.normal.index.source_ids)[:2]))
        await self.ask("Scholarships?")
        await self.event("agent_progress", self.base)
        await asyncio.wait_for(asyncio.to_thread(self.started.wait, 1), 1.5)
        await self.wait(lambda: self.audio_count() > (1 if self.phone else 0))

    async def asyncTearDown(self):
        if self.phone:
            await self.transport.inputs.put(VoiceInput("disconnect"))
        else:
            await self.socket.command("end_call")
        await asyncio.wait_for(self.task, 1)
        self.release.set()
        if self.phone:
            await self.transport.aclose()
        for item in reversed(self.patches):
            item.stop()

    @property
    def events(self):
        return self.transport.events if self.phone else self.socket.sent_json

    async def wait(self, predicate):
        await (self.transport if self.phone else self.socket).wait_for(predicate)

    async def event(self, kind, response_id=None):
        await self.wait(lambda: any(item["type"] == kind and (
            response_id is None or item.get("response_id") == response_id
        ) for item in self.events))

    def audio_count(self):
        return (len([item for item in self.socket.history if item["event"] == "media"])
                if self.phone else len(self.socket.sent_audio))

    def script(self, *responses):
        self.model.script.extend([[response] for response in responses])

    async def ask(self, text):
        await self.stt.event("RealtimeVadSpeechStart")
        await self.stt.event("RealtimeVadSpeechEnd")
        await self.stt.event("RealtimeTranscriptFinal", text)

    async def test_short_notice_and_status_audio_before_results(self):
        self.assertEqual(len(self.model.calls), 1)
        self.assertFalse(any(item["type"] == "agent_done" for item in self.events))
        job = self.conversation.lookups["1"]
        self.script(turn("wait", "I'm checking the eligibility details.", lookup_id="1"),
                    turn("reply", "Verified scholarships answer."))
        count = self.audio_count()
        await self.ask("How much time?")
        await self.event("agent_progress", self.base + 1)
        await self.wait(lambda: self.audio_count() > count)
        self.assertFalse(job.task.cancelled())
        self.assertEqual(len(self.model.calls), 2)
        self.classifier.classify.assert_not_called()
        self.release.set()
        await self.event("tts_done", self.base + 1)
        self.assertEqual(len(self.model.calls), 3)
        self.assertEqual(self.normal.index.read.call_count, 1)
        self.assertEqual([item["full_content"] for item in self.events if item["type"] == "agent_done"],
                         ["Verified scholarships answer."])
        connection = self.client.text_to_speech_streaming.connections[-1]
        self.assertEqual(connection.socket.configure.await_args.kwargs["output_audio_codec"],
                         "mulaw" if self.phone else "wav")

    async def test_topic_change_saves_results_without_stale_audio_and_return_reuses(self):
        old = self.client.text_to_speech_streaming.connections[-1].socket
        self.script(turn("reply", "What hostel details would you like?"))
        await self.ask("Let's discuss hostels.")
        await self.event("tts_done", self.base + 1)
        count = self.audio_count()
        self.script(turn("reply", "Verified scholarships answer."))
        self.release.set()
        await asyncio.wait_for(self.conversation.lookups["1"].task, 1)
        await old.speak("Stale scholarship audio.")
        await asyncio.sleep(0.01)
        self.assertEqual(self.audio_count(), count)
        self.assertFalse(any(item["type"] == "agent_done" and item.get("response_id") == self.base
                             for item in self.events))
        self.script(turn("resume", "I have those scholarship details now.", lookup_id="1"))
        await self.ask("Back to scholarships.")
        await self.event("tts_done", self.base + 2)
        self.assertEqual(self.normal.index.read.call_count, 1)
        self.assertEqual(self.events[-1]["type"], "tts_done")

    async def test_explicit_cancel_drops_late_result_and_audio(self):
        old = self.client.text_to_speech_streaming.connections[-1].socket
        self.script(turn("cancel", "I've stopped checking scholarships.", lookup_id="1"))
        await self.ask("Stop checking scholarships.")
        await self.event("tts_done", self.base + 1)
        job = self.conversation.lookups["1"]
        self.assertEqual(job.status, "cancelled")
        self.assertTrue(job.task.cancelled())
        count = self.audio_count()
        self.release.set()
        await old.speak("Stale cancelled audio.")
        await asyncio.sleep(0.01)
        self.assertEqual(job.evidence, [])
        self.assertEqual(self.audio_count(), count)


class TwilioConversationTests(BrowserConversationTests):
    phone = True


class EnabledBrowserConversationTests(BrowserConversationTests):
    enabled = True

    async def test_audible_cancel_also_discards_call_owned_lookup(self):
        from backend.voice_interruption import InterruptionDecision

        self.script(turn("reply", "Verified scholarships answer."))
        self.release.set()
        await self.event("tts_done", self.base)
        self.assertEqual(self.conversation.lookups["1"].status, "ready")
        self.classifier.classify.return_value = InterruptionDecision("cancel", None, 1)
        self.script(turn("cancel", "I've stopped the scholarship question.", lookup_id="1"))
        await self.ask("Stop checking scholarships.")
        await self.event("tts_done", self.base + 1)
        self.classifier.classify.assert_awaited_once()
        self.assertEqual(self.conversation.lookups["1"].status, "cancelled")
        self.assertEqual(self.conversation.lookups["1"].evidence, [])
