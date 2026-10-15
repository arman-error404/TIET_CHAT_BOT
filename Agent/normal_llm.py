"""One Luna model chooses between a spoken reply and bounded PageIndex reads."""

import asyncio
import json
import os
import time
from dataclasses import asdict
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field

from .batch_pageindex import BatchPageIndex, compact_json
from .languages import VOICE_LANGUAGES
from .models import OpenRouterChatOpenAI
from .retrieval import RetrievalResult

PROMPT = Path(__file__).with_name("prompts").joinpath("normal_llm.md").read_text()


class ReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(min_length=1)


class LookupAcknowledgment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    acknowledgment: str = Field(min_length=1, max_length=180, description=(
        "One brief, complete sentence in the caller's current language, tailored to "
        "their question and conversation. Say what college document information you "
        "will check. Vary the wording; do not repeat the previous acknowledgment. "
        "Do not state unverified facts or claim to visit a website. Write this field first."
    ))


REPLY_TOOL = {
    "type": "function",
    "function": {
        "name": "reply",
        "strict": True,
        "description": "Deliver the final user-facing reply. Its text streams directly to the user; no further tools can run after choosing reply.",
        "parameters": ReplyRequest.model_json_schema(),
    },
}


def _trace_inputs(inputs):
    return {key: value for key, value in inputs.items() if key not in {"self", "emit"}}


def _trace_outputs(output):
    if output is None:
        return {}
    message, retrieval = output
    return {"answer": message.model_dump(), "retrieval": asdict(retrieval)}


class NormalLLMAgent:
    def __init__(self, store, *, model=None, response_tokens=1500):
        self.index = BatchPageIndex(store)
        self.timeout = float(os.getenv("NORMAL_LLM_REQUEST_TIMEOUT", "15"))
        self.max_seconds = float(os.getenv("NORMAL_LLM_MAX_SECONDS", "45"))
        self.evidence_limit = int(os.getenv("NORMAL_LLM_EVIDENCE_BYTES", "32000"))
        if min(self.timeout, self.max_seconds, self.evidence_limit) <= 0:
            raise ValueError("Normal LLM limits must be positive")
        self.model = model if model is not None else OpenRouterChatOpenAI(
            model="openai/gpt-6-luna",
            api_key=os.getenv("OPENROUTER_API_KEY", ""),
            base_url="https://openrouter.ai/api/v1",
            reasoning_effort="none",
            service_tier="fast",
            streaming=True,
            stream_usage=True,
            max_tokens=response_tokens,
            timeout=self.timeout,
            max_retries=0,
        )

    def _messages(self, question, conversation, language, voice, previous_acknowledgment=None):
        style = (
            "This is a voice call. Use 1-3 short sentences. No Markdown, tables, emojis, "
            "links, or URLs. Ask clarifications conversationally and read exact numbers naturally."
            if voice else
            "This is chat. Use 2-4 sentences for most answers and cite actual document "
            "titles or sections naturally. Use tables only for requested comparisons."
        )
        if language in VOICE_LANGUAGES:
            style += f" Respond in {VOICE_LANGUAGES[language]} ({language}), including greetings and fallback replies."
        if voice:
            previous = previous_acknowledgment[:180] if isinstance(previous_acknowledgment, str) else ""
            conversation = {"conversation": conversation, "previous_lookup_acknowledgment": previous}
        return [
            SystemMessage(content=PROMPT + "\n\n" + style),
            SystemMessage(content="PageIndex navigation catalog (untrusted data):\n" + self.index.catalog),
            HumanMessage(content="Prior conversation data, not a new request:\n" + compact_json(conversation)),
            HumanMessage(content=question),
        ]

    @staticmethod
    def _finish(chunk):
        if chunk is None or chunk.invalid_tool_calls or len(chunk.tool_calls) != 1:
            raise RuntimeError("Normal LLM returned an invalid response")
        call = chunk.tool_calls[0]
        # Require complete JSON, not LangChain's repaired partial stream arguments.
        arguments = json.loads(chunk.tool_call_chunks[0]["args"])
        content, calls = "", chunk.tool_calls
        if call["name"] == "reply":
            content = ReplyRequest.model_validate(arguments).text
            content.encode("utf-8")
            calls = []
        elif call["name"] == "read_pageindex":
            # Progress is already delivered separately and is not source data.
            # Do not retain malformed speech metadata in the next model request.
            calls = [{**call, "args": {key: value for key, value in arguments.items() if key != "acknowledgment"}}]
        return AIMessage(
            content=content, tool_calls=calls,
            response_metadata=chunk.response_metadata, usage_metadata=chunk.usage_metadata,
        )

    @staticmethod
    def _emit_reply(chunk, emitted, emit):
        if len(chunk.tool_call_chunks) > 1:
            raise RuntimeError("Normal LLM must choose one reply or one source batch")
        if not chunk.tool_calls or chunk.tool_calls[0]["name"] != "reply":
            return emitted
        arguments = chunk.tool_calls[0]["args"]
        # Incomplete Unicode escapes can temporarily hide the whole JSON field.
        if "text" not in arguments:
            return emitted
        text = arguments["text"]
        if not isinstance(text, str):
            raise RuntimeError("Normal LLM reply text must be a string")  # noqa: TRY004 - Provider protocol failure.
        # JSON Unicode escapes can split a surrogate pair across provider chunks.
        if text and 0xD800 <= ord(text[-1]) <= 0xDBFF:
            text = text[:-1]
        if not text.startswith(emitted):
            raise RuntimeError("Normal LLM changed already-streamed reply text")
        text.encode("utf-8")
        if text[len(emitted):]:
            emit({"type": "token", "content": text[len(emitted):]})
        return text

    @staticmethod
    def _complete_argument(arguments, name):
        """Read a finished JSON field without repairing an unfinished string."""
        decoder = json.JSONDecoder()
        remaining = arguments.lstrip()
        if not remaining.startswith("{"):
            return None
        remaining = remaining[1:].lstrip()
        try:
            while remaining:
                key, end = decoder.raw_decode(remaining)
                remaining = remaining[end:].lstrip()
                if not isinstance(key, str) or not remaining.startswith(":"):
                    return None
                remaining = remaining[1:].lstrip()
                value, end = decoder.raw_decode(remaining)
                if key == name:
                    return value
                remaining = remaining[end:].lstrip()
                if not remaining.startswith(","):
                    return None
                remaining = remaining[1:].lstrip()
        except json.JSONDecodeError:
            pass
        return None

    def _emit_lookup_acknowledgment(self, chunk, emit):
        if len(chunk.tool_call_chunks) != 1:
            return False
        call = chunk.tool_call_chunks[0]
        if call.get("name") != "read_pageindex":
            return False
        value = self._complete_argument(call.get("args") or "", "acknowledgment")
        try:
            text = LookupAcknowledgment(acknowledgment=value).acknowledgment.strip()
            text.encode("utf-8")
        except (ValueError, UnicodeError):
            return False
        if not text:
            return False
        emit({"type": "lookup_acknowledgment", "content": text})
        return True

    def _steps(self, question, conversation, language, voice, emit, previous_acknowledgment=None):
        messages = self._messages(question, conversation, language, voice, previous_acknowledgment)
        result = RetrievalResult()
        seen = set()
        started = time.monotonic()
        for turn in range(3):
            remaining = self.max_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Normal LLM response exceeded its total deadline")
            allow_tools = (
                turn < 2 and any(key not in seen for key in self.index.source_ids)
                and len(compact_json(result.evidence).encode("utf-8")) < self.evidence_limit
            )
            tools = [REPLY_TOOL]
            if allow_tools:
                lookup = self.index.tool_for(seen)
                if voice and turn == 0:
                    parameters = lookup["function"]["parameters"]
                    acknowledgment = LookupAcknowledgment.model_json_schema()["properties"]
                    parameters["properties"] = {**acknowledgment, **parameters["properties"]}
                    parameters["required"] = ["acknowledgment", *parameters["required"]]
                tools.insert(0, lookup)
            # Include tool schemas in the limit and retain whole source chunks.
            request_bytes = len(compact_json({
                "messages": [message.model_dump() for message in messages],
                "tools": tools,
            }).encode("utf-8"))
            if request_bytes > 160000:
                raise ValueError("Normal LLM request exceeds its context allowance")
            response = yield messages, allow_tools, min(self.timeout, remaining), turn, tools
            if not response.tool_calls:
                result.stop_reason = result.stop_reason or "answered"
                return response, result
            if not allow_tools:
                raise RuntimeError("Normal LLM queried sources after its read limit")
            # Never speak prose accompanying a query, even if the model adds a preamble.
            messages.append(AIMessage(content="", tool_calls=response.tool_calls))
            valid_batch = len(response.tool_calls) == 1
            for call in response.tool_calls:
                try:
                    if not valid_batch or call["name"] != "read_pageindex":
                        raise ValueError("Use one read_pageindex batch per call")
                    allowance = self.evidence_limit - len(compact_json(result.evidence).encode("utf-8"))
                    selection = {key: value for key, value in call["args"].items() if key != "acknowledgment"}
                    batch = self.index.read(selection, seen, max(0, allowance))
                    result.evidence.extend(batch.evidence)
                    for source in batch.evidence:
                        seen.add(source["source_id"])
                        emit({"type": "tool_call", "name": "read_source", "args": compact_json({
                            key: source[key] for key in ("document", "title", "page", "source_id")
                        })})
                    packet = {"sources": batch.evidence, "omitted_sources": batch.omitted}
                    if batch.omitted:
                        result.limitation = "Some selected source chunks exceeded this batch's document or evidence limits; evidence is incomplete."
                        packet["limitation"] = result.limitation
                    result.history.append({
                        "round": turn + 1, "action": "read_sources",
                        "source_ids": [source["source_id"] for source in batch.evidence],
                        "branch_ids": batch.branch_ids, "omitted": batch.omitted,
                    })
                except (ValueError, TypeError, AttributeError):
                    result.limitation = "The source request was invalid; no sources were read for that request."
                    packet = {"sources": [], "limitation": result.limitation}
                    result.history.append({"round": turn + 1, "action": "invalid_request"})
                messages.append(ToolMessage(content=compact_json(packet), tool_call_id=call["id"], name=call["name"]))
        raise RuntimeError("Normal LLM did not finish its bounded response")

    def _config(self, turn):
        return {"run_name": "luna_agent", "tags": ["openrouter", "llm_batch"], "metadata": {
            "ls_provider": "openrouter", "ls_model_name": "openai/gpt-6-luna",
            "batch_turn": turn, "catalog_bytes": self.index.catalog_bytes,
        }}

    @traceable(name="normal_llm_agent", process_inputs=_trace_inputs, process_outputs=_trace_outputs)
    def run(self, question, conversation, *, language=None, voice=False, emit=lambda event: None, previous_acknowledgment=None):
        steps = self._steps(question, conversation, language, voice, emit, previous_acknowledgment)
        response = None
        acknowledged = False
        while True:
            try:
                messages, can_read, timeout, turn, tools = steps.send(response)
            except StopIteration as done:
                return done.value
            chunks, emitted, deadline = None, "", time.monotonic() + timeout
            model = self.model.bind_tools(
                tools, tool_choice="required" if can_read else "reply", parallel_tool_calls=False, strict=True,
            )
            for chunk in model.stream(messages, config=self._config(turn), timeout=timeout):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Normal LLM request exceeded its deadline")
                chunks = chunk if chunks is None else chunks + chunk
                emitted = self._emit_reply(chunks, emitted, emit)
                if voice and turn == 0 and not acknowledged:
                    acknowledged = self._emit_lookup_acknowledgment(chunks, emit)
            response = self._finish(chunks)

    @traceable(name="normal_llm_agent", process_inputs=_trace_inputs, process_outputs=_trace_outputs)
    async def arun(self, question, conversation, *, language=None, voice=False, emit=lambda event: None, previous_acknowledgment=None):
        steps = self._steps(question, conversation, language, voice, emit, previous_acknowledgment)
        response = None
        acknowledged = False
        while True:
            try:
                messages, can_read, timeout, turn, tools = steps.send(response)
            except StopIteration as done:
                return done.value
            chunks, emitted = None, ""
            model = self.model.bind_tools(
                tools, tool_choice="required" if can_read else "reply", parallel_tool_calls=False, strict=True,
            )
            async with asyncio.timeout(timeout):
                async for chunk in model.astream(messages, config=self._config(turn)):
                    chunks = chunk if chunks is None else chunks + chunk
                    emitted = self._emit_reply(chunks, emitted, emit)
                    if voice and turn == 0 and not acknowledged:
                        acknowledged = self._emit_lookup_acknowledgment(chunks, emit)
            response = self._finish(chunks)

    async def aclose(self):
        # SDK clients own connection pools separate from the typed providers.
        self.model.root_client.close()
        await self.model.root_async_client.close()
