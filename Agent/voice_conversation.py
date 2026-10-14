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


class VoiceTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["reply", "lookup", "wait", "resume", "cancel"]
    reply: str = Field(min_length=1, max_length=6000)
    source_ids: list[str] = Field(max_length=6)
    lookup_id: str | None

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "lookup":
            if not self.source_ids:
                raise ValueError("A lookup requires sources")
        elif self.source_ids:
            raise ValueError("Only a lookup may select sources")
        if self.action in {"wait", "resume", "cancel"} and not self.lookup_id:
            raise ValueError("This action requires a lookup ID")
        if self.action == "reply" and self.lookup_id is not None:
            raise ValueError("A direct reply has no lookup ID")
        self.reply.encode("utf-8")
        return self


@dataclass
class Lookup:
    lookup_id: str
    question: str
    task: asyncio.Task | None = None
    status: str = "pending"
    evidence: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    batches: int = 0
    limitation: str = ""
    language: str | None = None
    events: list = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    error: str = ""


class VoiceConversation:
    """One main model, bounded background reads, and call-local cached evidence."""

    def __init__(self, agent):
        self.agent = agent
        self.history = []
        self.lookups = {}
        self.tasks = set()
        self.counter = 0
        self.turn = 0
        self.closed = False
        self.thread_id = None

    def _remember(self, role, text):
        self.history.append({"role": role, "text": text[-800:]})
        del self.history[:-12]

    def _tool(self, focus=None, final=False):
        schema = VoiceTurn.model_json_schema()
        available = [
            key for key in self.agent.index.source_ids if focus is None or key not in focus.seen
        ]
        if available:
            schema["properties"]["source_ids"]["items"]["enum"] = available
        if final:
            schema["properties"]["action"]["enum"] = ["reply"]
        elif focus:
            schema["properties"]["action"]["enum"] = ["reply", "lookup"]
        return {"type": "function", "function": {
            "name": "voice_turn", "description": "Speak and optionally start or manage a document lookup.",
            "strict": True, "parameters": schema,
        }}

    async def _request(self, question, language, focus=None, final=False):
        state = {
            "conversation": self.history,
            "lookups": [{"lookup_id": job.lookup_id, "question": job.question[:500],
                         "status": job.status, "limitation": job.limitation}
                        for job in self.lookups.values()],
        }
        if focus:
            state["lookup_result"] = {"lookup_id": focus.lookup_id, "question": focus.question,
                                      "sources": focus.evidence, "limitation": focus.limitation}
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
                        text = chunks.tool_calls[0]["args"].get("reply", "")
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
                    elif action in {"lookup", "resume"} and not notice:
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
            if result.action != "cancel" and (result.action != "wait" or job and job.status in {"pending", "answering"}):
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
            job.limitation = "Some selected sources were omitted; evidence is incomplete." if batch.omitted else ""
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
        if sum(not task.done() for task in self.tasks) >= 4:
            raise ValueError("Too many active document jobs")
        job.language = language
        job.events.clear()
        job.error = ""
        job.status = "pending" if source_ids else "answering"
        job.task = asyncio.create_task(self._finish_lookup(job, source_ids))
        self.tasks.add(job.task)
        job.task.add_done_callback(self.tasks.discard)
        job.task.add_done_callback(lambda _: job.changed.set())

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

    def _start_lookup(self, question, selection, language):
        job = self.lookups.get(selection.lookup_id) if selection.lookup_id else Lookup("", question)
        if job is None or selection.lookup_id and (job.status != "ready" or job.batches >= 2):
            raise ValueError("Only a ready lookup may request a second source batch")
        self._validate_sources(job, selection.source_ids)
        if not selection.lookup_id:
            if len(self.lookups) >= 4:
                finished = next((key for key, item in self.lookups.items()
                                 if item.task is None or item.task.done()), None)
                if finished is None:
                    raise ValueError("Too many pending document lookups")
                del self.lookups[finished]
            self.counter += 1
            job.lookup_id = str(self.counter)
            self.lookups[job.lookup_id] = job
        job.batches += 1
        self._launch_lookup(job, language, selection.source_ids)
        return job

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

    async def astream(self, question, *, language=None):
        if self.closed:
            return
        self.turn += 1
        turn = self.turn
        self._remember("user", question)
        with trace("voice_conversation", inputs={"question": question, "language": language},
                   metadata={"thread_id": self.thread_id}, tags=["voice", "llm_batch"]):
            async with asyncio.timeout(self.agent.max_seconds):
                text, selection = "", None
                try:
                    async with aclosing(self._request(question, language)) as stream:
                        async for event in stream:
                            if turn != self.turn or self.closed:
                                return
                            if event["type"] == "_turn":
                                selection = event["turn"]
                            else:
                                text += event.get("content", "")
                                yield event
                finally:
                    if text and not self.closed:
                        self._remember("assistant", text)
                if selection.action == "reply":
                    yield {"type": "done", "full_content": text}
                    return
                if selection.action == "lookup":
                    try:
                        job = self._start_lookup(question, selection, language)
                    except ValueError:
                        job = Lookup("unavailable", question,
                                     limitation="The source selection could not be read; do not infer missing facts.")
                        self._launch_lookup(job, language)
                else:
                    job = self.lookups.get(selection.lookup_id)
                    if job is None or job.status == "cancelled":
                        job = Lookup("unavailable", question,
                                     limitation="That lookup is unavailable; do not claim it was checked or cancelled.")
                        self._launch_lookup(job, language)
                    elif selection.action == "cancel":
                        job.status = "cancelled"
                        job.task.cancel()
                        await asyncio.gather(job.task, return_exceptions=True)
                        job.evidence.clear()
                        job.seen.clear()
                        job.events.clear()
                        self._remember("assistant", selection.reply)
                        yield {"type": "lookup_reply", "content": selection.reply, "action": "cancel"}
                        yield {"type": "done", "full_content": ""}
                        return
                    elif job.language != language:
                        # Preserve an in-flight answer call, but never synthesize
                        # its old language using a newly selected TTS language.
                        await asyncio.shield(job.task)
                        if turn != self.turn or self.closed:
                            return
                        self._launch_lookup(job, language)
                    elif job.task.done() and job.error:
                        self._launch_lookup(job, language)
                yield {"type": "lookup_pending", "lookup_id": job.lookup_id}
                async with aclosing(self._subscribe(job, turn)) as stream:
                    async for event in stream:
                        yield event

    async def aclose(self):
        self.closed = True
        self.turn += 1
        tasks = list(self.tasks)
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
        self.tasks.clear()
        self.lookups.clear()
        self.history.clear()
