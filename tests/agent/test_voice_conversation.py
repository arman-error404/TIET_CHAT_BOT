"""Deterministic main-model and background-job regressions, no live providers."""

import asyncio
import json
import threading
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessageChunk
import httpx

from Agent.normal_llm import NormalLLMAgent
from tests.agent.test_batch_pageindex import batch_store
from tests.agent.test_normal_llm import ScriptedModel
from Agent.voice_conversation import Lookup, VoiceConversation, VoiceTurn
from Agent.documents import DocumentStore


def turn(action, reply, source_ids=(), lookup_id=None, lookup_ids=()):
    return AIMessageChunk(content="", tool_call_chunks=[{
        "name": "voice_turn", "id": "voice", "index": 0,
        "args": json.dumps({"action": action, "reply": reply,
                            "source_ids": list(source_ids), "lookup_id": lookup_id,
                            **({"lookup_ids": list(lookup_ids)} if lookup_ids else {})}),
    }])


class HeldSelectionModel(ScriptedModel):
    """Delay source arguments after the caller can hear the lookup notice."""

    def __init__(self, sources, *, lookup_id=None, ignore_cancel=False, early_notice=True):
        super().__init__([])
        self.sources = sources
        self.lookup_id = lookup_id
        self.ignore_cancel = ignore_cancel
        self.early_notice = early_notice
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.closed = asyncio.Event()

    def bind_tools(self, tools, **options):
        parent = self

        class Binding:
            async def astream(self, messages, **kwargs):
                parent.calls.append((list(messages), options, tools))
                if len(parent.calls) != 1:
                    for response in parent.script.pop(0):
                        await asyncio.sleep(0)
                        yield response
                    return
                try:
                    parent.started.set()
                    prefix = '{"action":"lookup","reply":"I will check scholarships."'
                    yield (AIMessageChunk(content="", tool_call_chunks=[{
                        "name": "voice_turn", "id": "selection", "index": 0, "args": prefix,
                    }]) if parent.early_notice else AIMessageChunk(content=""))
                    try:
                        await parent.release.wait()
                    except asyncio.CancelledError:
                        parent.cancelled.set()
                        if not parent.ignore_cancel:
                            raise
                        await parent.release.wait()
                    yield AIMessageChunk(content="", tool_call_chunks=[{
                        "name": None if parent.early_notice else "voice_turn",
                        "id": None if parent.early_notice else "selection", "index": 0,
                        "args": ("" if parent.early_notice else prefix)
                                + ',"source_ids":' + json.dumps(parent.sources)
                                + ',"lookup_id":' + json.dumps(parent.lookup_id) + '}',
                    }])
                finally:
                    parent.closed.set()

        return Binding()


class VoiceConversationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.model = ScriptedModel([])
        self.agent = NormalLLMAgent(batch_store(), model=self.model)
        self.conversation = VoiceConversation(self.agent)
        self.sources = list(self.agent.index.source_ids)

    async def asyncTearDown(self):
        if isinstance(self.model, HeldSelectionModel):
            self.model.release.set()
        await self.conversation.aclose()

    async def collect(self, question):
        return [event async for event in self.conversation.astream(question, language="pa-IN")]

    def script(self, *responses):
        self.model.script.extend([[response] for response in responses])

    async def test_greeting_one_call_and_lookup_two_calls(self):
        self.script(turn("reply", "Hello."), turn("lookup", "I'll check scholarships.", self.sources[:2]),
                    turn("reply", "Verified scholarship details."))
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            greeting = await self.collect("Hello")
            self.assertEqual(len(self.model.calls), 1)
            read.assert_not_called()
            events = await self.collect("Scholarships?")
            read.assert_called_once()
        self.assertEqual(len(self.model.calls), 3)
        self.assertEqual(greeting[-1]["full_content"], "Hello.")
        self.assertEqual(events[0]["type"], "lookup_reply")
        self.assertEqual(events[-1]["full_content"], "Verified scholarship details.")
        self.assertIn("actual", self.model.calls[-1][0][1].content)
        self.assertIn("Punjabi", self.model.calls[-1][0][0].content)

    async def start_held_lookup(self, question="Scholarships?"):
        self.started = threading.Event()
        self.release = threading.Event()
        original = self.agent.index.read

        def read(*args):
            self.started.set()
            if not self.release.wait(2):
                raise TimeoutError("Fixture lookup was never released")
            return original(*args)

        self.read_patch = patch.object(self.agent.index, "read", side_effect=read)
        self.read_patch.start()
        self.addCleanup(self.read_patch.stop)
        self.addCleanup(self.release.set)
        self.script(turn("lookup", "I'll check scholarships.", self.sources[:2]))
        self.first = asyncio.create_task(self.collect(question))
        await asyncio.wait_for(asyncio.to_thread(self.started.wait, 1), 1.5)
        self.job = self.conversation.lookups["1"]
        self.assertFalse(self.job.task.done())

    async def detach(self):
        self.first.cancel()
        await asyncio.gather(self.first, return_exceptions=True)
        self.assertFalse(self.job.task.cancelled())

    async def test_status_is_main_model_reply_and_preserves_lookup(self):
        await self.start_held_lookup()
        await self.detach()
        self.script(turn("wait", "ਮੈਂ ਅਜੇ ਜਾਂਚ ਕਰ ਰਿਹਾ ਹਾਂ।", lookup_id="1"),
                    turn("reply", "Scholarship answer."))
        events = []

        async def status():
            async for event in self.conversation.astream("How much time?", language="pa-IN"):
                events.append(event)

        task = asyncio.create_task(status())
        while not events:
            await asyncio.sleep(0)
        self.assertEqual(events[0]["content"], "ਮੈਂ ਅਜੇ ਜਾਂਚ ਕਰ ਰਿਹਾ ਹਾਂ।")
        self.assertFalse(task.done())
        self.assertEqual(len(self.model.calls), 2)  # Selection and status; no classifier.
        self.release.set()
        await asyncio.wait_for(task, 1)
        self.assertEqual(len(self.model.calls), 3)
        self.assertEqual(events[-1]["full_content"], "Scholarship answer.")
        self.assertEqual(self.agent.index.read.call_count, 1)

    async def test_topic_change_parks_results_and_return_reuses_them(self):
        await self.start_held_lookup()
        await self.detach()
        self.script(turn("reply", "What would you like to know about hostels?"))
        events = await self.collect("Let's talk about hostels.")
        self.script(turn("reply", "Scholarship answer."))
        self.release.set()
        await asyncio.wait_for(self.job.task, 1)
        self.assertEqual(self.job.status, "ready")
        self.assertFalse(any("Scholarship answer" in event.get("content", "") for event in events))
        calls_before = len(self.model.calls)
        await asyncio.sleep(0)
        self.assertEqual(len(self.model.calls), calls_before)  # Ready does not trigger unsolicited speech.
        self.script(turn("resume", "I have those details now.", lookup_id="1"))
        resumed = await self.collect("Back to scholarships.")
        self.assertEqual(resumed[-1]["full_content"], "Scholarship answer.")
        self.assertEqual(self.agent.index.read.call_count, 1)
        self.assertIn("Scholarships?", self.model.calls[-2][0][1].content)

    async def test_explicit_cancel_invalidates_late_results(self):
        await self.start_held_lookup()
        await self.detach()
        self.script(turn("cancel", "I've stopped checking.", lookup_id="1"))
        await self.collect("Stop checking scholarships.")
        self.release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(self.job.status, "cancelled")
        self.assertEqual(self.job.evidence, [])
        self.assertTrue(self.job.task.cancelled())

    async def test_shutdown_cancels_jobs_and_clears_evidence(self):
        await self.start_held_lookup()
        await self.detach()
        await self.conversation.aclose()
        self.release.set()
        self.assertTrue(self.job.task.cancelled())
        self.assertEqual(self.conversation.lookups, {})

    async def test_second_batch_is_third_call_and_final_cannot_read(self):
        self.script(turn("lookup", "I'll check scholarships.", self.sources[:1]),
                    turn("lookup", "I'll check the exceptions too.", self.sources[1:2], "1"),
                    turn("reply", "Answer with exceptions."))
        events = await self.collect("Scholarships and exceptions?")
        self.assertEqual(len(self.model.calls), 3)
        schema = self.model.calls[-1][2][0]["function"]["parameters"]
        self.assertEqual(schema["properties"]["action"]["enum"], ["reply"])
        self.assertEqual(len(self.conversation.lookups["1"].evidence), 2)
        self.assertEqual(events[-1]["full_content"], "Answer with exceptions.")

    async def test_failed_read_explains_gap_without_retry_loop(self):
        self.script(turn("lookup", "I'll check scholarships.", self.sources[:1]),
                    turn("reply", "I couldn't check those details."))
        with patch.object(self.agent.index, "read", side_effect=OSError("fixture")):
            events = await self.collect("Scholarships?")
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(events[-1]["full_content"], "I couldn't check those details.")
        self.assertEqual(self.conversation.lookups["1"].status, "ready")
        self.assertIn("failed", self.conversation.lookups["1"].limitation)

    async def test_unknown_sources_never_start_read(self):
        self.script(turn("lookup", "I'll check.", ["invented"]),
                    turn("reply", "I couldn't verify those details."))
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            events = await self.collect("Scholarships?")
            read.assert_not_called()
        self.assertEqual(events[-1]["full_content"], "I couldn't verify those details.")
        job = self.conversation.lookups["1"]
        self.assertEqual(job.question, "Scholarships?")
        self.assertEqual(job.evidence, [])
        self.assertIn("source selection could not be read", job.limitation)
        schema = self.model.calls[-1][2][0]["function"]["parameters"]
        self.assertEqual(schema["properties"]["action"]["enum"], ["reply"])

    async def test_spoken_lookup_notice_precedes_complete_source_arguments(self):
        first = AIMessageChunk(content="", tool_call_chunks=[{
            "name": "voice_turn", "id": "v", "index": 0,
            "args": '{"action":"lookup","reply":"Let me check"',
        }])
        last = AIMessageChunk(content="", tool_call_chunks=[{
            "name": None, "id": None, "index": 0,
            "args": ',"source_ids":' + json.dumps(self.sources[:1]) + ',"lookup_id":null}',
        }])
        self.model.script.extend([[first, last], [turn("reply", "Answer.")]])
        stream = self.conversation.astream("Scholarships?")
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            event = await anext(stream)
            self.assertEqual(event["content"], "Let me check")
            read.assert_not_called()
            remaining = [event async for event in stream]
        self.assertEqual(remaining[-1]["full_content"], "Answer.")

    async def start_held_selection(self, **options):
        self.model = HeldSelectionModel(self.sources[:1], **options)
        self.agent.model = self.model
        self.addCleanup(self.model.release.set)
        stream = self.conversation.astream("Which scholarships can I get?", language="pa-IN")
        self.assertEqual((await anext(stream))["content"], "I will check scholarships.")
        await stream.aclose()
        return self.conversation.lookups.get("1")

    async def test_status_preserves_initial_selection_and_original_answer(self):
        self.conversation._remember("user", "My household income is 170000 rupees.")
        job = await self.start_held_selection()
        self.assertFalse(self.model.closed.is_set())
        self.assertIsNotNone(job)
        self.assertEqual(job.status, "pending")
        self.assertEqual(len(self.conversation.tasks), 1)
        self.script(turn("wait", "I am still checking scholarships.", lookup_id="1"),
                    turn("reply", "Original scholarship answer."))
        events = []

        async def status():
            async for event in self.conversation.astream("How much time?", language="pa-IN"):
                events.append(event)

        task = asyncio.create_task(status())
        while not events:
            await asyncio.sleep(0)
        state = json.loads(self.model.calls[-1][0][1].content.split("\n", 1)[1])
        self.assertEqual(state["lookups"][0]["question"], "Which scholarships can I get?")
        self.assertEqual(state["lookups"][0]["status"], "pending")
        self.assertFalse(job.task.done())
        self.model.release.set()
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            await asyncio.wait_for(task, 1)
            read.assert_called_once()
        self.assertEqual(events[-1]["full_content"], "Original scholarship answer.")
        self.assertEqual(len(self.model.calls), 3)
        state = json.loads(self.model.calls[-1][0][1].content.split("\n", 1)[1])
        self.assertEqual(state["lookup_result"]["question"], "Which scholarships can I get?")
        self.assertIn("170000", json.dumps(state["conversation"]))
        self.assertNotIn("How much time?", json.dumps(state["conversation"]))

    async def test_topic_switch_parks_initial_selection_until_return(self):
        job = await self.start_held_selection()
        self.assertIsNotNone(job)
        self.script(turn("reply", "What would you like to know about hostels?"))
        switched = await self.collect("Let's talk about hostels.")
        self.assertFalse(self.model.closed.is_set())
        self.script(turn("reply", "Original scholarship answer."))
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            self.model.release.set()
            await asyncio.wait_for(job.task, 1)
            self.assertEqual(job.status, "ready")
            self.assertFalse(any("scholarship answer" in event.get("content", "") for event in switched))
            self.script(turn("resume", "I have those scholarship details now.", lookup_id="1"))
            resumed = await self.collect("Back to scholarships.")
            read.assert_called_once()
        self.assertEqual(resumed[-1]["full_content"], "Original scholarship answer.")
        self.assertEqual(len(self.model.calls), 4)

    async def test_cancel_rejects_late_initial_selection_sources_and_speech(self):
        job = await self.start_held_selection(ignore_cancel=True)
        self.assertIsNotNone(job)
        self.script(turn("cancel", "I have stopped checking scholarships.", lookup_id="1"))
        task = asyncio.create_task(self.collect("Stop checking scholarships."))
        await asyncio.wait_for(self.model.cancelled.wait(), 1)
        self.assertEqual(job.status, "cancelled")
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            self.model.release.set()
            events = await asyncio.wait_for(task, 1)
            read.assert_not_called()
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(job.evidence, [])
        self.assertEqual(job.events, [])
        self.assertEqual(job.context, [])
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(events[0]["content"], "I have stopped checking scholarships.")
        self.assertFalse(any(event["type"] == "token" for event in events))

    async def test_old_initial_selection_cannot_extend_newer_ready_job(self):
        original = await self.start_held_selection(lookup_id="2")
        self.assertIsNotNone(original)
        self.script(turn("lookup", "I will check hostel details.", self.sources[1:2]),
                    turn("reply", "Verified hostel answer."))
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            await self.collect("Hostels?")
            newer = self.conversation.lookups["2"]
            retained = list(newer.events)
            task = newer.task
            self.model.release.set()
            await asyncio.wait_for(original.task, 1)
            read.assert_called_once()
        self.assertEqual(newer.question, "Hostels?")
        self.assertEqual(newer.status, "ready")
        self.assertEqual(newer.events, retained)
        self.assertIs(newer.task, task)
        self.assertEqual(newer.batches, 1)
        self.assertEqual(original.status, "failed")

    async def test_initial_selection_reserves_capacity_before_sources_complete(self):
        job = await self.start_held_selection()
        self.assertIsNotNone(job)
        selection = VoiceTurn(action="lookup", reply="I will check.", source_ids=self.sources[:1], lookup_id=None)

        async def hold(job, sources):
            await asyncio.Event().wait()

        with patch.object(self.conversation, "_finish_lookup", side_effect=hold):
            for index in range(3):
                self.conversation._start_lookup(f"Prior question {index}", selection, "pa-IN")
            self.script(turn("lookup", "I will check another question.", self.sources[:1]))
            events = await self.collect("Fifth question?")
        self.assertEqual(len(self.conversation.tasks), 4)
        self.assertEqual(len(self.conversation.lookups), 4)
        self.assertFalse(any(event["type"] == "lookup_reply" for event in events))
        schema = self.model.calls[-1][2][0]["function"]["parameters"]
        self.assertNotIn("lookup", schema["properties"]["action"]["enum"])
        self.assertEqual(len(self.model.calls), 2)

    async def test_obsolete_routing_before_notice_cannot_change_newer_lookup(self):
        self.model = HeldSelectionModel(self.sources[:1], lookup_id="1", early_notice=False)
        self.agent.model = self.model
        self.addCleanup(self.model.release.set)
        original = asyncio.create_task(self.collect("Scholarships?"))
        await asyncio.wait_for(self.model.started.wait(), 1)
        self.script(turn("lookup", "I will check hostels.", self.sources[1:2]),
                    turn("reply", "Verified hostel answer."))
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            await self.collect("Hostels?")
            newer = self.conversation.lookups["1"]
            retained = list(newer.events)
            self.model.release.set()
            self.assertEqual(await asyncio.wait_for(original, 1), [])
            read.assert_called_once()
        self.assertEqual(newer.question, "Hostels?")
        self.assertEqual(newer.status, "ready")
        self.assertEqual(newer.events, retained)
        self.assertEqual(newer.batches, 1)
        self.assertEqual(len(self.conversation.lookups), 1)
        self.assertEqual(len(self.model.calls), 3)

    async def test_shutdown_closes_initial_selection_and_clears_its_job(self):
        job = await self.start_held_selection()
        self.assertIsNotNone(job)
        await self.conversation.aclose()
        self.assertTrue(self.model.closed.is_set())
        self.assertTrue(job.task.done())
        self.assertEqual(self.conversation.lookups, {})
        self.assertEqual(self.conversation.tasks, set())

    async def test_final_answer_streams_before_complete_arguments(self):
        first = AIMessageChunk(content="", tool_call_chunks=[{
            "name": "voice_turn", "id": "v", "index": 0,
            "args": '{"action":"reply","reply":"Hello',
        }])
        last = AIMessageChunk(content="", tool_call_chunks=[{
            "name": None, "id": None, "index": 0,
            "args": ' there.","source_ids":[],"lookup_id":null}',
        }])
        self.model.script.append([first, last])
        stream = self.conversation.astream("Hello")
        self.assertEqual(await anext(stream), {"type": "token", "content": "Hello"})
        remaining = [event async for event in stream]
        self.assertEqual(remaining[-1]["full_content"], "Hello there.")

    async def test_native_sdk_strict_contract_and_streamed_reply(self):
        from Agent.models import OpenRouterChatOpenAI

        requests = []
        self.conversation.thread_id = "fixture-call"

        def respond(request):
            requests.append(json.loads(request.content))
            response = (turn("lookup", "I'll check.", self.sources[:1]) if len(requests) == 1
                        else turn("reply", "Verified answer."))
            args = response.tool_call_chunks[0]["args"]
            cut = args.index("reply") + 12
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                     "finish_reason": None}]}, {"choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0, "id": "voice", "type": "function",
                "function": {"name": "voice_turn", "arguments": args[:cut]},
            }]}, "finish_reason": None}]}, {"choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": args[cut:]},
            }]}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]
            return httpx.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                                  + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            from tests.agent.test_tracing import capture_traces, named

            model = OpenRouterChatOpenAI(model="openai/gpt-6-luna", api_key="fixture-only",
                                        base_url="https://openrouter.ai/api/v1", streaming=True,
                                        http_async_client=client, max_retries=0)
            self.agent.model = model
            with capture_traces() as spans:
                events = await self.collect("Scholarships?")
        self.assertEqual(len(requests), 2)
        self.assertEqual(events[-1]["full_content"], "Verified answer.")
        self.assertEqual("".join(event["content"] for event in events if event["type"] == "token"), "Verified answer.")
        schema = requests[0]["tools"][0]["function"]
        self.assertTrue(schema["strict"])
        self.assertEqual(schema["parameters"]["required"], ["action", "reply", "source_ids", "lookup_id", "lookup_ids"])
        self.assertEqual(requests[0]["tool_choice"], {"type": "function", "function": {"name": "voice_turn"}})
        self.assertIn("actual", requests[1]["messages"][1]["content"])
        root = named(spans, "voice_conversation")[0]
        self.assertEqual(root["extra"]["metadata"]["thread_id"], "fixture-call")
        self.assertEqual(len(named(spans, "voice_conversation_turn")), 2)
        self.assertEqual(len(named(spans, "read_pageindex")), 1)
        self.assertTrue(all(str(span["trace_id"]) == str(root["id"]) for span in spans.values()))
        self.assertNotIn("fixture-only", json.dumps(spans, default=str))

    async def test_new_factual_topic_has_independent_lookup(self):
        await self.start_held_lookup()
        await self.detach()
        # Complete the parked answer without speaking it before the next lookup.
        self.script(turn("reply", "Scholarship answer."))
        self.release.set()
        await self.job.task
        self.script(turn("lookup", "I'll check hostel details.", self.sources[2:4]),
                    turn("reply", "Hostel answer."))
        events = await self.collect("Hostels?")
        self.assertEqual(events[-1]["full_content"], "Hostel answer.")
        self.assertEqual(len(self.conversation.lookups), 2)
        self.assertEqual(self.conversation.lookups["1"].question, "Scholarships?")
        self.assertEqual(self.conversation.lookups["2"].question, "Hostels?")
        self.assertNotEqual(self.conversation.lookups["1"].seen, self.conversation.lookups["2"].seen)

    async def test_read_timeout_has_no_late_evidence(self):
        self.agent.timeout = 0.01
        await self.start_held_lookup()
        # The lookup may already have timed out by the time the main call resumes.
        self.script(turn("reply", "I couldn't verify that information."))
        events = await asyncio.wait_for(self.first, 1)
        self.release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(self.job.status, "ready")
        self.assertIn("failed", self.job.limitation)
        self.assertEqual(self.job.evidence, [])
        self.assertEqual(events[-1]["full_content"], "I couldn't verify that information.")

    async def test_status_finishing_after_read_does_not_say_still_checking(self):
        await self.start_held_lookup()
        await self.detach()
        self.script(turn("reply", "The scholarship details are ready."))
        self.release.set()
        await self.job.task
        self.script(turn("wait", "I'm still checking.", lookup_id="1"))
        events = await self.collect("How much time?")
        self.assertFalse(any(event.get("content") == "I'm still checking." for event in events))
        self.assertEqual(events[-1]["full_content"], "The scholarship details are ready.")

    async def test_cache_is_bounded_and_evicts_only_finished_jobs(self):
        for index in range(5):
            self.script(turn("lookup", "I'll check the documents.", self.sources[:1]),
                        turn("reply", "Verified details."))
            await self.collect(f"Question {index}?")
        self.assertEqual(len(self.conversation.lookups), 4)
        self.assertNotIn("1", self.conversation.lookups)
        self.assertIn("5", self.conversation.lookups)

    async def test_cancelled_answer_keeps_spoken_context_without_late_text(self):
        first = AIMessageChunk(content="", tool_call_chunks=[{
            "name": "voice_turn", "id": "v", "index": 0,
            "args": '{"action":"reply","reply":"Hello',
        }])
        self.model.script.append([first])
        stream = self.conversation.astream("Hello")
        self.assertEqual(await anext(stream), {"type": "token", "content": "Hello"})
        await stream.aclose()
        self.assertEqual(self.conversation.history[-1], {"role": "assistant", "text": "Hello"})
        self.script(turn("reply", "How can I help?"))
        await self.collect("What?")
        self.assertIn('"text":"Hello"', self.model.calls[-1][0][1].content)

    async def test_status_preserves_answer_model_already_generating(self):
        started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        sources = self.sources[:1]

        class HeldAnswerModel(ScriptedModel):
            def bind_tools(self, tools, **options):
                parent = self

                class Binding:
                    async def astream(self, messages, **kwargs):
                        parent.calls.append((list(messages), options, tools))
                        if len(parent.calls) == 1:
                            yield turn("lookup", "I'll check.", sources)
                        elif len(parent.calls) == 2:
                            yield AIMessageChunk(content="", tool_call_chunks=[{
                                "name": "voice_turn", "id": "answer", "index": 0,
                                "args": '{"action":"reply","reply":"Verified',
                            }])
                            started.set()
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                cancelled.set()
                                raise
                            yield AIMessageChunk(content="", tool_call_chunks=[{
                                "name": None, "id": None, "index": 0,
                                "args": ' answer.","source_ids":[],"lookup_id":null}',
                            }])
                        else:
                            yield turn("wait", "I'm finishing your scholarship answer.", lookup_id="1")

                return Binding()

        self.model = HeldAnswerModel([])
        self.agent.model = self.model
        original = asyncio.create_task(self.collect("Scholarships?"))
        await asyncio.wait_for(started.wait(), 1)
        job = self.conversation.lookups["1"]
        original.cancel()
        await asyncio.gather(original, return_exceptions=True)
        self.assertFalse(job.task.done())
        self.assertFalse(cancelled.is_set())
        status = asyncio.create_task(self.collect("How much time?"))
        while len(self.model.calls) < 3:
            await asyncio.sleep(0)
        release.set()
        events = await asyncio.wait_for(status, 1)
        self.assertEqual(events[-1]["full_content"], "Verified answer.")
        self.assertEqual(len(self.model.calls), 3)  # No restarted answer call.
        self.assertFalse(cancelled.is_set())

    async def test_cached_answer_in_new_language_reuses_sources(self):
        self.script(turn("lookup", "I'll check.", self.sources[:1]), turn("reply", "Punjabi answer."))
        with patch.object(self.agent.index, "read", wraps=self.agent.index.read) as read:
            await self.collect("Scholarships?")
            self.script(turn("resume", "I'll explain in Hindi.", lookup_id="1"), turn("reply", "हिंदी उत्तर।"))
            events = [event async for event in self.conversation.astream("Hindi please.", language="hi-IN")]
            read.assert_called_once()
        self.assertEqual(events[-1]["full_content"], "हिंदी उत्तर।")
        self.assertEqual(len(self.model.calls), 4)
        self.assertIn("Hindi", self.model.calls[-1][0][0].content)

    async def test_unicode_reply_survives_every_json_escape_boundary(self):
        for text in ('Hello ਪੰਜਾਬੀ', 'Hello 😀'):
            with self.subTest(text=text):
                raw = json.dumps({"action": "reply", "reply": text, "source_ids": [], "lookup_id": None})
                self.model.script.append([AIMessageChunk(content="", tool_call_chunks=[{
                    "name": "voice_turn" if index == 0 else None,
                    "id": "unicode" if index == 0 else None, "index": 0, "args": char,
                }]) for index, char in enumerate(raw)])
                events = await self.collect("Hello")
                self.assertEqual(events[-1]["full_content"], text)
                self.assertEqual("".join(event["content"] for event in events if event["type"] == "token"), text)

    async def test_parked_lookup_keeps_original_personal_context(self):
        self.conversation._remember("user", "I study computer science; household income is 170000 rupees.")
        self.conversation._remember("assistant", "What would you like to know about scholarships?")
        await self.start_held_lookup("Am I eligible?")
        await self.detach()
        for index in range(7):
            self.script(turn("reply", f"Hostel response {index}."))
            await self.collect(f"Hostel question {index}?")
        self.assertFalse(any("170000" in item["text"] for item in self.conversation.history))
        self.script(turn("reply", "Scholarship answer."))
        self.release.set()
        await asyncio.wait_for(self.job.task, 1)
        state = json.loads(self.model.calls[-1][0][1].content.split("\n", 1)[1])
        self.assertIn("170000", json.dumps(state["conversation"]))
        self.assertNotIn("Hostel question 6", json.dumps(state["conversation"]))
        self.assertEqual(state["lookup_result"]["question"], "Am I eligible?")

    async def test_unresolved_omissions_survive_second_source_batch(self):
        store = DocumentStore({name: {"tree": {"result": [{"title": name, "text": name + " actual text"}]}}
                               for name in ("a", "b", "c", "d", "e")})
        self.agent.index = NormalLLMAgent(store, model=self.model).index
        sources = list(self.agent.index.source_ids)
        self.script(turn("lookup", "I'll compare these policies.", sources[:4]),
                    turn("lookup", "I'll check another section.", sources[4:], "1"),
                    turn("reply", "Some comparison details are missing."))
        await self.collect("Compare all five policies.")
        state = json.loads(self.model.calls[-1][0][1].content.split("\n", 1)[1])
        self.assertEqual(state["lookup_result"]["omitted_source_ids"], [sources[3]])
        self.assertIn("incomplete", state["lookup_result"]["limitation"])

    async def test_reading_omitted_sources_clears_only_resolved_omissions(self):
        store = DocumentStore({name: {"tree": {"result": [{"title": name, "text": name + " actual text"}]}}
                               for name in ("a", "b", "c", "d", "e")})
        self.agent.index = NormalLLMAgent(store, model=self.model).index
        sources = list(self.agent.index.source_ids)
        self.script(turn("lookup", "I'll compare these policies.", sources[:4]),
                    turn("lookup", "I'll check the missing section.", sources[3:4], "1"),
                    turn("reply", "All selected details are available."))
        await self.collect("Compare policies a through d.")
        state = json.loads(self.model.calls[-1][0][1].content.split("\n", 1)[1])
        self.assertEqual(state["lookup_result"]["omitted_source_ids"], [])
        self.assertEqual(state["lookup_result"]["limitation"], "")

    async def test_full_lookup_capacity_replies_without_extra_task_or_model_call(self):
        release = asyncio.Event()

        async def hold(job, sources):
            await release.wait()

        selection = VoiceTurn(action="lookup", reply="I'll check.", source_ids=self.sources[:1], lookup_id=None)
        with patch.object(self.conversation, "_finish_lookup", side_effect=hold):
            for index in range(4):
                self.conversation._start_lookup(f"Prior question {index}", selection, "pa-IN")
            jobs, tasks = dict(self.conversation.lookups), set(self.conversation.tasks)
            self.script(turn("lookup", "I'll check another question.", self.sources[:1]))
            events = await self.collect("Fifth question?")
        self.assertEqual(self.conversation.lookups, jobs)
        self.assertEqual(self.conversation.tasks, tasks)
        self.assertEqual(len(self.model.calls), 1)
        self.assertIn("ਜਾਂਚ", events[-1]["full_content"])
        self.assertFalse(any(event["type"] == "lookup_reply" for event in events))
        self.assertTrue(all(not job.task.done() for job in jobs.values()))
        schema = self.model.calls[-1][2][0]["function"]["parameters"]
        self.assertNotIn("lookup", schema["properties"]["action"]["enum"])
        self.script(turn("reply", "You're welcome."))
        later = await self.collect("Thanks.")
        self.assertEqual(later[-1]["full_content"], "You're welcome.")
        self.assertEqual(len(self.model.calls), 2)
        self.assertTrue(all(not job.task.done() for job in jobs.values()))

    async def test_failed_launch_preserves_existing_cache_and_counter(self):
        finished = asyncio.create_task(asyncio.sleep(0))
        await finished
        self.conversation.lookups["cached"] = Lookup("cached", "Cached question", task=finished, status="ready")
        for index in range(3):
            task = asyncio.create_task(asyncio.Event().wait())
            job = Lookup(str(index), "Pending", task=task)
            self.conversation.lookups[job.lookup_id] = job
            self.conversation.tasks.add(task)
        transient = asyncio.create_task(asyncio.Event().wait())
        self.conversation.tasks.add(transient)
        before = dict(self.conversation.lookups)
        selection = VoiceTurn(action="lookup", reply="I'll check.", source_ids=self.sources[:1], lookup_id=None)
        with self.assertRaises(ValueError):
            self.conversation._start_lookup("Another question", selection, "pa-IN")
        self.assertEqual(self.conversation.lookups, before)
        self.assertEqual(self.conversation.counter, 0)

    async def test_accepted_user_turn_is_preserved_without_duplicate_history(self):
        self.conversation.accept_user_turn("I study computer science.")
        self.assertEqual(self.conversation.history[-1]["text"], "I study computer science.")
        self.script(turn("reply", "How can I help?"))
        _ = [event async for event in self.conversation.astream("I study computer science.", accepted=True)]
        self.assertEqual(sum(item["role"] == "user" for item in self.conversation.history), 1)

    async def test_multiple_lookup_cancellation_invalidates_all_before_task_cleanup(self):
        release = asyncio.Event()
        cleanup_states = []
        jobs = []

        async def hold(job, sources):
            try:
                await release.wait()
            except asyncio.CancelledError:
                cleanup_states.append([item.status for item in jobs])
                raise

        selection = VoiceTurn(action="lookup", reply="I'll check.", source_ids=self.sources[:1], lookup_id=None)
        with patch.object(self.conversation, "_finish_lookup", side_effect=hold):
            jobs = [self.conversation._start_lookup(question, selection, "pa-IN")
                    for question in ("Scholarships?", "Hostels?")]
            await asyncio.sleep(0)
            for job in jobs:
                job.events.append({"type": "token", "content": "Stale answer."})
                job.evidence.append({"source_id": "old", "text": "Stale evidence"})
            self.script(turn("cancel", "I've stopped both searches.", lookup_ids=[job.lookup_id for job in jobs]))
            events = await self.collect("Stop both scholarship and hostel searches.")
        self.assertTrue(all(job.status == "cancelled" and job.task.cancelled() for job in jobs))
        self.assertTrue(all(not job.events and not job.evidence for job in jobs))
        self.assertEqual(events[0]["content"], "I've stopped both searches.")
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(cleanup_states, [["cancelled", "cancelled"], ["cancelled", "cancelled"]])

    async def test_multi_cancel_validates_every_id_before_invalidating_any_job(self):
        await self.start_held_lookup()
        await self.detach()
        self.script(turn("cancel", "I've stopped both searches.", lookup_ids=["1", "unknown"]),
                    turn("reply", "I couldn't identify both searches."))
        events = await self.collect("Stop both searches.")
        self.assertNotEqual(self.job.status, "cancelled")
        self.assertFalse(self.job.task.done())
        self.assertFalse(any(event.get("content") == "I've stopped both searches." for event in events))
        self.assertEqual(events[-1]["full_content"], "I couldn't identify both searches.")

    async def test_capacity_replies_cover_every_supported_voice_language(self):
        from Agent.languages import VOICE_LANGUAGES
        from Agent.voice_conversation import CAPACITY_REPLIES

        self.assertEqual(set(CAPACITY_REPLIES), set(VOICE_LANGUAGES))
        self.assertTrue(all(0 < len(reply) <= 180 for reply in CAPACITY_REPLIES.values()))

    async def test_tool_rejects_multi_ids_for_other_actions_and_excess_cancel_targets(self):
        for arguments in (
            {"action": "resume", "lookup_id": "1", "lookup_ids": ["2"]},
            {"action": "cancel", "lookup_id": None, "lookup_ids": []},
            {"action": "cancel", "lookup_id": "5", "lookup_ids": ["1", "2", "3", "4"]},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                VoiceTurn(reply="Short reply.", source_ids=[], **arguments)
