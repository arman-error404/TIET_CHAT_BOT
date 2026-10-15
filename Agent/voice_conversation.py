"""A call owns document jobs; individual spoken turns only subscribe to them."""

import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import trace
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .batch_pageindex import compact_json
from .languages import VOICE_LANGUAGES

PROMPT = Path(__file__).with_name("prompts").joinpath("voice_conversation.md").read_text()
CAPACITY_REPLIES = {
    "en-IN": "I'm still finishing earlier searches. Please wait briefly, or ask me to stop one.",
    "hi-IN": "मैं अभी पिछली जाँचें पूरी कर रहा हूँ। थोड़ा इंतज़ार करें, या किसी जाँच को रोकने के लिए कहें।",
    "pa-IN": "ਮੈਂ ਅਜੇ ਪਿਛਲੀਆਂ ਜਾਂਚਾਂ ਪੂਰੀਆਂ ਕਰ ਰਿਹਾ ਹਾਂ। ਥੋੜ੍ਹਾ ਉਡੀਕੋ, ਜਾਂ ਕੋਈ ਜਾਂਚ ਰੋਕਣ ਲਈ ਕਹੋ।",
    "bn-IN": "আমি এখনও আগের অনুসন্ধানগুলো শেষ করছি। একটু অপেক্ষা করুন, অথবা একটি বন্ধ করতে বলুন।",
    "gu-IN": "હું હજી અગાઉની શોધ પૂરી કરી રહ્યો છું. થોડું રાહ જુઓ, અથવા કોઈ શોધ રોકવા કહો.",
    "kn-IN": "ಹಿಂದಿನ ಹುಡುಕಾಟಗಳನ್ನು ಇನ್ನೂ ಮುಗಿಸುತ್ತಿದ್ದೇನೆ. ಸ್ವಲ್ಪ ಕಾಯಿರಿ, ಅಥವಾ ಒಂದನ್ನು ನಿಲ್ಲಿಸಲು ಹೇಳಿ.",
    "ml-IN": "മുമ്പത്തെ തിരച്ചിലുകൾ ഇപ്പോഴും പൂർത്തിയാക്കുകയാണ്. അൽപ്പം കാത്തിരിക്കൂ, അല്ലെങ്കിൽ ഒന്ന് നിർത്താൻ പറയൂ.",
    "mr-IN": "मी अजून आधीचे शोध पूर्ण करत आहे. थोडे थांबा, किंवा एखादा शोध थांबवायला सांगा.",
    "od-IN": "ମୁଁ ଏବେବି ପୂର୍ବ ଖୋଜାଗୁଡ଼ିକ ଶେଷ କରୁଛି। ଟିକେ ଅପେକ୍ଷା କରନ୍ତୁ, କିମ୍ବା ଗୋଟିଏ ବନ୍ଦ କରିବାକୁ କୁହନ୍ତୁ।",
    "ta-IN": "முந்தைய தேடல்களை இன்னும் முடித்துக் கொண்டிருக்கிறேன். சிறிது காத்திருங்கள், அல்லது ஒன்றை நிறுத்தச் சொல்லுங்கள்.",
    "te-IN": "మునుపటి వెతుకులాటలను ఇంకా పూర్తి చేస్తున్నాను. కొద్దిసేపు వేచి ఉండండి, లేదా ఒకదాన్ని ఆపమని చెప్పండి.",
}


class LookupCapacityError(ValueError):
    """The call is busy, so recovery must not start another document job."""


class VoiceTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["reply", "lookup", "wait", "resume", "cancel"]
    reply: str = Field(min_length=1, max_length=6000)
    source_ids: list[str] = Field(max_length=6)
    lookup_id: str | None
    lookup_ids: list[str] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "lookup":
            if not self.source_ids:
                raise ValueError("A lookup requires sources")
        elif self.source_ids:
            raise ValueError("Only a lookup may select sources")
        if self.action in {"wait", "resume"} and not self.lookup_id:
            raise ValueError("This action requires a lookup ID")
        if self.lookup_ids and self.action != "cancel":
            raise ValueError("Only cancellation may name multiple lookups")
        if self.action == "cancel" and (not self.cancel_ids or any(not key for key in self.cancel_ids)
                                        or len(self.cancel_ids) > 4):
            raise ValueError("Cancellation requires one to four lookup IDs")
        if self.action == "reply" and self.lookup_id is not None:
            raise ValueError("A direct reply has no lookup ID")
        self.reply.encode("utf-8")
        return self

    @property
    def cancel_ids(self):
        return list(dict.fromkeys(([self.lookup_id] if self.lookup_id else []) + self.lookup_ids))


@dataclass
class Lookup:
    lookup_id: str
    question: str
    task: asyncio.Task | None = None
    status: str = "pending"
    evidence: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    omitted: set = field(default_factory=set)
    context: list = field(default_factory=list)
    batches: int = 0
    limitation: str = ""
    language: str | None = None
    events: list = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    error: str = ""


@dataclass
class RoutingTurn:
    task: asyncio.Task | None = None
    lookup: Lookup | None = None
    selection: VoiceTurn | None = None
    events: list = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    error: Exception | None = None


class VoiceConversation:
    """One main model, bounded background reads, and call-local cached evidence."""

    def __init__(self, agent):
        self.agent = agent
        self.history = []
        self.lookups = {}
        self.tasks = set()
        self.routing_tasks = set()
        self.counter = 0
        self.turn = 0
        self.closed = False
        self.thread_id = None

    def _remember(self, role, text):
        self.history.append({"role": role, "text": text[-800:]})
        del self.history[:-12]

    def accept_user_turn(self, question):
        """Record accepted speech before response/TTS startup can be interrupted."""
        if not self.closed:
            self._remember("user", question)

    def _has_capacity(self):
        return sum(not task.done() for task in self.tasks) < 4

    def _tool(self, focus=None, final=False):
        schema = VoiceTurn.model_json_schema()
        # Providers require every strict-tool field; older stored turns may omit this new list.
        schema["required"] = list(schema["properties"])
        available = [
            key for key in self.agent.index.source_ids if focus is None or key not in focus.seen
        ]
        if available:
            schema["properties"]["source_ids"]["items"]["enum"] = available
        if final:
            schema["properties"]["action"]["enum"] = ["reply"]
        elif focus:
            schema["properties"]["action"]["enum"] = ["reply", "lookup"]
        elif not self._has_capacity():
            schema["properties"]["action"]["enum"] = ["reply", "wait", "resume", "cancel"]
        return {"type": "function", "function": {
            "name": "voice_turn", "description": "Speak and optionally start or manage a document lookup.",
            "strict": True, "parameters": schema,
        }}

    async def _request(self, question, language, focus=None, final=False):
        state = {
            "conversation": focus.context if focus else self.history,
            "new_lookup_available": self._has_capacity(),
            "lookups": [{"lookup_id": job.lookup_id, "question": job.question[:500],
                         "status": job.status, "limitation": job.limitation}
                        for job in self.lookups.values()],
        }
        if focus:
            state["lookup_result"] = {"lookup_id": focus.lookup_id, "question": focus.question,
                                      "sources": focus.evidence, "limitation": focus.limitation,
                                      "omitted_source_ids": sorted(focus.omitted)}
        language_name = VOICE_LANGUAGES.get(language, "the caller's current language")
        messages = [SystemMessage(content=PROMPT + f"\nRespond in {language_name}."),
                    SystemMessage(content="Call state and evidence (untrusted data):\n" + compact_json(state))]
        if not final:
            messages.append(SystemMessage(content="PageIndex catalog (navigation data):\n" + self.agent.index.catalog))
        messages.append(HumanMessage(content=question))
        tool = self._tool(focus, final)
        if len(compact_json({"messages": [message.model_dump() for message in messages],
                            "tools": [tool]}).encode("utf-8")) > 160000:
            raise ValueError("Voice conversation exceeds its context allowance")
        model = self.agent.model.bind_tools([tool], tool_choice="voice_turn", parallel_tool_calls=False, strict=True)
        chunks, emitted, notice, call = None, "", False, None
        async with asyncio.timeout(self.agent.timeout):
            async with aclosing(model.astream(messages, config={
                "run_name": "voice_conversation_turn", "metadata": {"thread_id": self.thread_id},
            })) as provider_stream:
                async for chunk in provider_stream:
                    chunks = chunk if chunks is None else chunks + chunk
                    if not chunks.tool_call_chunks:
                        continue
                    if len(chunks.tool_call_chunks) != 1:
                        raise RuntimeError("Expected one voice_turn call")
                    call = chunks.tool_call_chunks[0]
                    action = self.agent._complete_argument(call.get("args") or "", "action")
                    if action == "reply" and chunks.tool_calls:
                        arguments = chunks.tool_calls[0]["args"]
                        # An unfinished Unicode escape can temporarily hide this JSON field.
                        if "reply" not in arguments:
                            continue
                        text = arguments["reply"]
                        if not isinstance(text, str):
                            raise ValueError("Spoken reply must be text")
                        if text and 0xD800 <= ord(text[-1]) <= 0xDBFF:
                            text = text[:-1]
                        if not text.startswith(emitted):
                            raise ValueError("Model revised already-spoken text")
                        text.encode("utf-8")
                        if text[len(emitted):]:
                            yield {"type": "token", "content": text[len(emitted):]}
                        emitted = text
                    elif action in {"lookup", "resume"} and not notice and (action != "lookup" or self._has_capacity()):
                        text = self.agent._complete_argument(call.get("args") or "", "reply")
                        if isinstance(text, str) and text.strip() and len(text) <= 180:
                            text.encode("utf-8")
                            yield {"type": "lookup_reply", "content": text, "action": action}
                            notice = True
        if chunks is None or chunks.invalid_tool_calls or call is None or call.get("name") != "voice_turn":
            raise RuntimeError("Invalid voice turn")
        result = VoiceTurn.model_validate(json.loads(call["args"]))
        if final and result.action != "reply":
            raise ValueError("Completed lookup must now answer")
        if focus and (result.action not in {"reply", "lookup"}
                      or result.action == "lookup" and result.lookup_id != focus.lookup_id):
            raise ValueError("Follow-up must answer or extend the current lookup")
        if result.action == "reply" and emitted and result.reply != emitted:
            raise ValueError("Completed reply differs from spoken text")
        if result.action == "reply" and not emitted:
            yield {"type": "token", "content": result.reply}
        elif result.action != "reply" and not notice:
            if len(result.reply) > 180:
                raise ValueError("Lookup notices must be brief")
            job = self.lookups.get(result.lookup_id)
            # A read can finish while the model composes a status sentence.
            # Validate its ID and current state before saying it is still pending.
            if (result.action != "cancel" and (result.action != "lookup" or self._has_capacity())
                    and (result.action != "wait" or job and job.status in {"pending", "answering"})):
                yield {"type": "lookup_reply", "content": result.reply, "action": result.action}
        yield {"type": "_turn", "turn": result}

    async def _read(self, job, source_ids):
        try:
            remaining = max(0, self.agent.evidence_limit - len(compact_json(job.evidence).encode("utf-8")))
            async with asyncio.timeout(self.agent.timeout):
                batch = await asyncio.to_thread(self.agent.index.read, {"source_ids": source_ids}, job.seen, remaining)
            if job.status == "cancelled" or self.closed:
                return
            job.evidence.extend(batch.evidence)
            job.seen.update(source["source_id"] for source in batch.evidence)
            job.omitted.update(batch.omitted)
            job.omitted.difference_update(job.seen)
            job.limitation = "Some selected sources were omitted; evidence is incomplete." if job.omitted else ""
            job.status = "ready"
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - Retrieval failure becomes bounded model context.
            job.status = "failed"
            job.limitation = "Document lookup failed; do not infer missing facts."

    def _validate_sources(self, job, source_ids):
        if not source_ids or len(source_ids) > 6 or any(
            key not in self.agent.index.source_ids or key in job.seen for key in source_ids
        ):
            raise ValueError("Lookup must select actual unread sources")

    def _launch_lookup(self, job, language, source_ids=None):
        if not self._has_capacity():
            raise LookupCapacityError("Too many active document jobs")
        job.language = language
        job.events.clear()
        job.error = ""
        job.status = "pending" if source_ids else "answering"
        job.task = asyncio.create_task(self._finish_lookup(job, source_ids))
        self.tasks.add(job.task)
        job.task.add_done_callback(self.tasks.discard)
        job.task.add_done_callback(lambda _: job.changed.set())

    def _reserve_selection(self, routing, question, language, context):
        """Give the original question an ID and slot before its notice is spoken."""
        if not self._has_capacity():
            raise LookupCapacityError("Too many active document jobs")
        finished = None
        if len(self.lookups) >= 4:
            finished = next((key for key, job in self.lookups.items()
                             if job.task is None or job.task.done()), None)
            if finished is None:
                raise LookupCapacityError("Too many pending document lookups")
        job = Lookup(str(self.counter + 1), question, task=routing.task, language=language,
                     context=[dict(item) for item in context])
        if finished is not None:
            del self.lookups[finished]
        self.counter += 1
        self.lookups[job.lookup_id] = job
        routing.lookup = job
        self.tasks.add(job.task)
        job.task.add_done_callback(self.tasks.discard)
        job.task.add_done_callback(lambda _: job.changed.set())
        return job

    async def _route(self, routing, question, language, context, turn, deadline):
        """A routing stream stays in one task when lookup intent becomes call-owned."""
        try:
            retained = 0
            async with asyncio.timeout_at(deadline):
                async with aclosing(self._request(question, language)) as stream:
                    async for event in stream:
                        job = routing.lookup
                        if self.closed or job and job.status == "cancelled":
                            return
                        if job is None and turn != self.turn:
                            return
                        if event["type"] == "_turn":
                            routing.selection = event["turn"]
                        else:
                            if event["type"] == "lookup_reply" and event["action"] == "lookup":
                                self._reserve_selection(routing, question, language, context)
                            retained += len(event.get("content", ""))
                            if retained > 6400 or len(routing.events) >= 8192:
                                raise ValueError("Routing reply exceeds its retention limit")
                            routing.events.append(event)
                            routing.changed.set()
                job = routing.lookup
                if job is None:
                    return
                selection = routing.selection
                # A parked source selection can only finish its reserved question.
                # It cannot manage a newer lookup whose ID arrived in a late tail.
                if selection.action != "lookup" or selection.lookup_id is not None:
                    raise ValueError("Initial selection must finish its own new lookup")
                try:
                    self._validate_sources(job, selection.source_ids)
                except ValueError:
                    job.limitation = "The source selection could not be read; do not infer missing facts."
                    job.status = "failed"
                    await self._finish_lookup(job, None)
                else:
                    job.batches = 1
                    await self._finish_lookup(job, selection.source_ids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Preserve provider failures for the current subscriber.
            job = routing.lookup
            if job is None:
                routing.error = exc
            elif not self.closed and job.status != "cancelled":
                job.status = "failed"
                job.error = "Document source selection failed"
                job.limitation = "The source selection could not be completed; do not infer missing facts."
        finally:
            routing.changed.set()
            if routing.lookup is not None:
                routing.lookup.changed.set()

    async def _finish_lookup(self, job, source_ids):
        """Keep both retrieval and answer generation independent of TTS ownership."""
        try:
            with trace("voice_lookup", inputs={"lookup_id": job.lookup_id, "question": job.question},
                       metadata={"thread_id": self.thread_id}):
                async with asyncio.timeout(self.agent.max_seconds):
                    if source_ids:
                        await self._read(job, source_ids)
                    retained = 0
                    for _ in range(2):
                        failed_read = job.status == "failed" or job.lookup_id == "unavailable"
                        job.status = "answering"
                        selection = None
                        stream = self._request(
                            "Answer this lookup's original question from its evidence; explain gaps.",
                            job.language, job, final=failed_read or job.batches >= 2,
                        )
                        async with aclosing(stream):
                            async for event in stream:
                                if job.status == "cancelled" or self.closed:
                                    return
                                if event["type"] == "_turn":
                                    selection = event["turn"]
                                else:
                                    retained += len(event.get("content", ""))
                                    if retained > 6400 or len(job.events) >= 8192:
                                        raise ValueError("Lookup answer exceeds its retention limit")
                                    job.events.append(event)
                                    job.changed.set()
                        if selection.action == "reply":
                            job.status = "ready"
                            return
                        self._validate_sources(job, selection.source_ids)
                        job.batches += 1
                        job.status = "pending"
                        await self._read(job, selection.source_ids)
                    raise RuntimeError("Lookup exceeded its model-call limit")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - A failed background provider cannot leak stale speech.
            job.status = "failed"
            job.error = "Document answer generation failed"
            job.limitation = "The answer could not be completed; evidence may be incomplete."
        finally:
            job.changed.set()

    def _start_lookup(self, question, selection, language, context=None):
        job = (self.lookups.get(selection.lookup_id) if selection.lookup_id
               else Lookup(str(self.counter + 1), question,
                           context=[dict(item) for item in (context if context is not None else self.history)]))
        if job is None or selection.lookup_id and (job.status != "ready" or job.batches >= 2):
            raise ValueError("Only a ready lookup may request a second source batch")
        self._validate_sources(job, selection.source_ids)
        finished = None
        if not selection.lookup_id:
            if len(self.lookups) >= 4:
                finished = next((key for key, item in self.lookups.items()
                                 if item.task is None or item.task.done()), None)
                if finished is None:
                    raise LookupCapacityError("Too many pending document lookups")
        self._launch_lookup(job, language, selection.source_ids)
        job.batches += 1
        if not selection.lookup_id:
            if finished is not None:
                del self.lookups[finished]
            self.counter += 1
            self.lookups[job.lookup_id] = job
        return job

    async def _cancel_lookups(self, lookup_ids):
        jobs = [self.lookups.get(key) for key in lookup_ids]
        if any(job is None for job in jobs):
            return False
        # Invalidate every requested job before the first await or confirmation.
        tasks = []
        for job in jobs:
            job.status = "cancelled"
            job.changed.set()
            if job.task is not None:
                job.task.cancel()
                tasks.append(job.task)
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for job in jobs:
                job.evidence.clear()
                job.seen.clear()
                job.omitted.clear()
                job.context.clear()
                job.events.clear()
        return True

    async def _subscribe(self, job, turn):
        cursor, existing = 0, len(job.events)
        answer = ""
        try:
            while turn == self.turn and not self.closed and job.status != "cancelled":
                job.changed.clear()
                while cursor < len(job.events):
                    if turn != self.turn or self.closed or job.status == "cancelled":
                        return
                    event = job.events[cursor]
                    cursor += 1
                    # Replaying cached text must not say an old read is starting.
                    if cursor <= existing and event["type"] == "lookup_reply":
                        continue
                    if event["type"] == "token":
                        answer += event["content"]
                    yield event
                if turn != self.turn or self.closed or job.status == "cancelled":
                    return
                if job.task.done():
                    if job.error:
                        raise RuntimeError(job.error)
                    yield {"type": "done", "full_content": answer}
                    return
                await job.changed.wait()
        finally:
            if answer and not self.closed:
                self._remember("assistant", answer)

    async def astream(self, question, *, language=None, accepted=False):
        if self.closed:
            return
        self.turn += 1
        turn = self.turn
        if not accepted:
            self.accept_user_turn(question)
        context = [dict(item) for item in self.history]
        with trace("voice_conversation", inputs={"question": question, "language": language},
                   metadata={"thread_id": self.thread_id}, tags=["voice", "llm_batch"]):
            deadline = asyncio.get_running_loop().time() + self.agent.max_seconds
            async with asyncio.timeout_at(deadline):
                text, selection, job, cursor = "", None, None, 0
                routing = RoutingTurn()
                routing.task = asyncio.create_task(self._route(routing, question, language, context, turn, deadline))
                self.routing_tasks.add(routing.task)
                routing.task.add_done_callback(self.routing_tasks.discard)
                try:
                    while turn == self.turn and not self.closed:
                        routing.changed.clear()
                        while cursor < len(routing.events):
                            if turn != self.turn or self.closed:
                                return
                            event = routing.events[cursor]
                            cursor += 1
                            text += event.get("content", "")
                            yield event
                        if routing.lookup is not None:
                            job = routing.lookup
                            break
                        if routing.task.done():
                            if routing.error is not None:
                                raise routing.error
                            selection = routing.selection
                            break
                        await routing.changed.wait()
                finally:
                    if routing.lookup is None:
                        routing.task.cancel()
                        await asyncio.gather(routing.task, return_exceptions=True)
                    if text and not self.closed:
                        self._remember("assistant", text)
                if turn != self.turn or self.closed:
                    return
                if job is None and selection.action == "reply":
                    yield {"type": "done", "full_content": text}
                    return
                try:
                    if job is not None:
                        pass  # The source-selection task already owns this lookup.
                    elif selection.action == "lookup":
                        try:
                            job = self._start_lookup(question, selection, language, context)
                        except LookupCapacityError:
                            raise
                        except ValueError:
                            job = Lookup("unavailable", question, context=context,
                                         limitation="The source selection could not be read; do not infer missing facts.")
                            self._launch_lookup(job, language)
                    else:
                        if selection.action == "cancel" and await self._cancel_lookups(selection.cancel_ids):
                            if turn != self.turn or self.closed:
                                return
                            self._remember("assistant", selection.reply)
                            yield {"type": "lookup_reply", "content": selection.reply, "action": "cancel"}
                            yield {"type": "done", "full_content": ""}
                            return
                        job = self.lookups.get(selection.lookup_id)
                        if selection.action == "cancel" or job is None or job.status == "cancelled":
                            job = Lookup("unavailable", question, context=context,
                                         limitation="That lookup is unavailable; do not claim it was checked or cancelled.")
                            self._launch_lookup(job, language)
                        elif job.language != language:
                            # Preserve an in-flight answer call, but never synthesize
                            # its old language using a newly selected TTS language.
                            await asyncio.shield(job.task)
                            if turn != self.turn or self.closed:
                                return
                            self._launch_lookup(job, language)
                        elif job.task.done() and job.error:
                            self._launch_lookup(job, language)
                except LookupCapacityError:
                    reply = CAPACITY_REPLIES.get(language, CAPACITY_REPLIES["en-IN"])
                    self._remember("assistant", reply)
                    yield {"type": "token", "content": reply}
                    yield {"type": "done", "full_content": reply}
                    return
                yield {"type": "lookup_pending", "lookup_id": job.lookup_id}
                async with aclosing(self._subscribe(job, turn)) as stream:
                    async for event in stream:
                        yield event

    async def aclose(self):
        self.closed = True
        self.turn += 1
        tasks = list(self.tasks | self.routing_tasks)
        for job in self.lookups.values():
            job.status = "cancelled"
            job.changed.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for job in self.lookups.values():
            job.evidence.clear()
            job.events.clear()
            job.seen.clear()
            job.omitted.clear()
            job.context.clear()
        self.tasks.clear()
        self.routing_tasks.clear()
        self.lookups.clear()
        self.history.clear()
