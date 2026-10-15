"""Shared call-scoped STT and response-scoped voice orchestration."""

import asyncio
import base64
import logging
import os
import socket
import uuid
from contextlib import aclosing

from fastapi import WebSocketDisconnect
from sarvamai.types.realtime_audio_input import RealtimeAudioInput
from sarvamai.types.realtime_end import RealtimeEnd

from backend.voice_activity import CHECK_INS, VoiceActivity
from backend.voice_interruption import VoiceInterruptionClassifier
from backend.voice_language import VoiceLanguage
from backend.voice_response import PROTOCOL_VERSION, VoiceResponse, synthesize_response
from backend.voice_transport import VoiceTransport

logger = logging.getLogger(__name__)

STATUS_REPLIES = {
    "en-IN": "I'm still checking.",
    "hi-IN": "मैं अभी जाँच कर रहा हूँ।",
    "pa-IN": "ਮੈਂ ਅਜੇ ਜਾਂਚ ਕਰ ਰਿਹਾ ਹਾਂ।",
    "bn-IN": "আমি এখনও যাচাই করছি।",
    "gu-IN": "હું હજી તપાસ કરી રહ્યો છું.",
    "kn-IN": "ನಾನು ಇನ್ನೂ ಪರಿಶೀಲಿಸುತ್ತಿದ್ದೇನೆ.",
    "ml-IN": "ഞാൻ ഇപ്പോഴും പരിശോധിക്കുകയാണ്.",
    "mr-IN": "मी अजून तपासत आहे.",
    "od-IN": "ମୁଁ ଏବେ ବି ଯାଞ୍ଚ କରୁଛି।",
    "ta-IN": "நான் இன்னும் சரிபார்த்துக் கொண்டிருக்கிறேன்.",
    "te-IN": "నేను ఇంకా పరిశీలిస్తున్నాను.",
}

def configured_ms(name, default, minimum=1, maximum=10000):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value)) / 1000


async def run_voice_session(
    transport: VoiceTransport, voice_agent, sarvam_client, retrieval_provider="decisions",
    *, classifier_factory=VoiceInterruptionClassifier, activity_factory=VoiceActivity,
):
    """Retain the current response until an overlapping utterance takes a turn."""
    enabled = os.getenv("VOICE_INTERRUPTION_ENABLED", "false").lower() in {"true", "1", "yes"}
    speculative_pause = os.getenv("VOICE_INTERRUPTION_SPECULATIVE_PAUSE", "false").lower() in {"true", "1", "yes"}
    grace = configured_ms("VOICE_INTERRUPTION_GRACE_MS", 350, minimum=0, maximum=2000)
    timeout = configured_ms("VOICE_INTERRUPTION_TIMEOUT_MS", 4000, maximum=5000)
    transcript_timeout = configured_ms("VOICE_INTERRUPTION_TRANSCRIPT_TIMEOUT_MS", 1500, maximum=5000)
    classifier = None
    stt_connection = None
    stt_ws = None
    stt_task = None
    inactivity_task = None
    decision_task = None
    grace_task = None
    watchdog_task = None
    response = None
    response_counter = 0
    accepted_turn_id = 0
    accepted_utterance_id = 0
    utterance_id = 0
    utterance_open = False
    overlap_response_id = None
    overlap_lookup_pending = False
    fragments = []
    fragment_revision = 0
    provider_utterances = {}
    provider_high_water = -1
    detected_language = None
    detected_confidence = None
    last_user_text = ""
    previous_lookup_acknowledgment = ""
    recent_history = []
    response_lock = asyncio.Lock()
    event_lock = asyncio.Lock()
    background_tasks = set()
    response_cleanups = {}
    language = VoiceLanguage()
    activity = activity_factory()
    thread_id = str(uuid.uuid4())
    factory = getattr(voice_agent, "conversation_session", None)
    conversation = factory() if retrieval_provider == "llm_batch" and callable(factory) else None

    def owns(owner):
        return response is owner and not owner.cancelled

    def launch(coroutine):
        task = asyncio.create_task(coroutine)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return task

    async def emit(kind, owner=None, **fields):
        message = {"type": kind, **fields}
        if owner is not None:
            message["response_id"] = owner.response_id
        async with event_lock:
            await transport.send_event(message)

    def stop_task(task):
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def stop_timers():
        stop_task(grace_task)
        stop_task(watchdog_task)

    async def clean_response(owner):
        cleanup = response_cleanups.get(owner.response_id)
        if cleanup is None:
            for old_id, old_cleanup in list(response_cleanups.items()):
                if old_cleanup.done():
                    del response_cleanups[old_id]
            # Cancel before yielding so a superseded response cannot begin producing.
            if owner.task and not owner.task.done() and not owner.task.cancelling():
                owner.task.cancel()
            cleanup = asyncio.create_task(owner.cancel())
            response_cleanups[owner.response_id] = cleanup
        # Cleanup owns its provider task even if VAD cancels the caller.
        await asyncio.shield(cleanup)

    async def cancel_response(*, text=None):
        if response is None:
            return
        owner = response
        if not owner.cancelled:
            owner.cancelled = True
            # Announce discard before waiting for provider cleanup.
            await emit("response_cancelled", owner, **({"text": text} if text else {}))
        try:
            await clean_response(owner)
        finally:
            if response is owner:
                activity.answering = False
                activity.response_pending = False
                activity.playback_active = False
                activity.playback_paused = False
                activity.touch()

    async def resume(uid):
        if uid != utterance_id or activity.user_speaking:
            return
        activity.interruption_pending = False
        activity.awaiting_transcript = False
        if response and owns(response):
            response.playable.set()
            if activity.playback_paused:
                activity.playback_paused = False
                await emit("playback_resume", response, utterance_id=uid)
        activity.touch()

    async def resolve_utterance(uid):
        if uid != utterance_id or activity.user_speaking:
            return
        current = response if response and owns(response) else None
        if activity.answering or activity.response_pending or activity.interruption_pending or activity.awaiting_transcript:
            state = "thinking"
        elif activity.playback_active and not activity.playback_paused:
            state = "speaking"
        else:
            state = "listening"
        await emit("utterance_resolved", utterance_id=uid,
                   response_id=current.response_id if current else None, state=state)

    async def pause_after_grace(uid, owner):
        await asyncio.sleep(grace)
        if uid != utterance_id or not owns(owner):
            return
        # A completed acknowledgment keeps playing while classification finishes.
        if activity.user_speaking:
            owner.playable.clear()
            activity.playback_paused = True
            activity.touch()
            await emit("playback_pause", owner, utterance_id=uid)

    def schedule_grace(uid):
        nonlocal grace_task
        stop_task(grace_task)
        if response and owns(response):
            grace_task = launch(pause_after_grace(uid, response))

    async def start_response(text, response_language, *, accepted=False, check_in=False, accepted_uid=None):
        nonlocal response, response_counter
        async with response_lock:
            if not accepted and not activity.idle:
                return
            if accepted_uid is not None and accepted_uid != accepted_turn_id:
                return
            await cancel_response()
            if not accepted and not activity.idle:
                return
            if accepted_uid is not None and accepted_uid != accepted_turn_id:
                return
            response_counter += 1
            owner = VoiceResponse(response_counter, response_language)
            if activity.user_speaking or activity.awaiting_transcript or activity.interruption_pending:
                owner.playable.clear()
            response = owner
            activity.response_pending = True
            activity.touch()
            await emit("response_started", owner)
            if accepted:
                await emit("transcript", owner, text=text, language_code=response_language)
            elif check_in:
                await emit("check_in", owner, text=text, language_code=response_language)

        async def scoped_json(message):
            if owns(owner):
                if message["type"] == "tts_done":
                    activity.response_pending = False
                    if not owner.audio_sent:
                        activity.playback_active = False
                    activity.touch()
                await transport.send_event(message)

        async def scoped_bytes(packet):
            if owns(owner):
                await transport.send_audio(packet)

        def on_audio(_owner):
            if owns(owner):
                activity.playback_active = True
                activity.touch()

        async def producer():
            nonlocal previous_lookup_acknowledgment
            if not accepted:
                owner.generated_text = text[-6000:]
                await owner.put_text(text)
                await owner.text_queue.put(None)
                return
            activity.answering = True
            activity.touch()
            completed = False
            acknowledged = False
            answer_text = ""
            turn_config = {
                "thread_id": thread_id, "response_language": response_language,
                "retrieval_provider": retrieval_provider,
            }
            if previous_lookup_acknowledgment:
                turn_config["previous_lookup_acknowledgment"] = previous_lookup_acknowledgment
            try:
                stream = (conversation.astream(text, language=response_language, accepted=True) if conversation
                          else voice_agent.astream(text, config={"configurable": turn_config}))
                async with aclosing(stream):
                    async for event in stream:
                        if not owns(owner):
                            return
                        activity.touch()
                        if event.get("type") == "lookup_reply":
                            content = event.get("content", "").strip()
                            owner.lookup_pending = event.get("action") in {"lookup", "wait", "resume"}
                            owner.generated_text = (owner.generated_text + content + " ")[-6000:]
                            await emit("agent_progress", owner, content=content)
                            await owner.put_text(content + " ", flush=True)
                        elif event.get("type") == "lookup_pending":
                            owner.lookup_pending = True
                        elif event.get("type") == "lookup_ready":
                            # Evidence is ready, but the answer model may still be
                            # running. Keep conversational routing until speech starts.
                            pass
                        elif event.get("type") == "lookup_acknowledgment" and not acknowledged:
                            content = event.get("content", "")
                            if not isinstance(content, str) or not content.strip() or len(content) > 180:
                                continue
                            content = content.strip()
                            acknowledged = True
                            owner.lookup_pending = True
                            previous_lookup_acknowledgment = content
                            await emit("agent_progress", owner, content=content)
                            # Complete the sentence boundary so TTS can send it while
                            # source selection and retrieval are still in progress.
                            speech = content + ("" if content.endswith((".", "!", "?", "।")) else ".") + " "
                            owner.generated_text = (owner.generated_text + speech)[-6000:]
                            await owner.put_text(speech, flush=True)
                        elif event.get("type") == "token":
                            owner.lookup_pending = False
                            content = event.get("content", "")
                            answer_text = (answer_text + content)[-6000:]
                            owner.generated_text = (owner.generated_text + content)[-6000:]
                            await emit("agent_token", owner, content=content)
                            await owner.put_text(content)
                        elif event.get("type") == "done":
                            owner.lookup_pending = False
                            completed = True
                            await emit("agent_done", owner, full_content=event.get("full_content", ""))
                            recent_history.append({"role": "assistant", "text": owner.generated_text[-800:]})
                            del recent_history[:-6]
                        elif event.get("type") == "tool_call":
                            owner.lookup_pending = True
                if not completed and owns(owner):
                    await emit("agent_done", owner, full_content=answer_text)
                await owner.text_queue.put(None)
            finally:
                if owns(owner):
                    owner.lookup_pending = False
                    activity.answering = False
                    activity.touch()

        async def run():
            try:
                await synthesize_response(
                    owner, sarvam_client, scoped_json, scoped_bytes, on_audio, producer,
                    audio_format=transport.audio_format,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
                logger.debug("Voice boundary failure: %s", type(error).__name__)
                if owns(owner):
                    owner.cancelled = True
                    await emit("response_cancelled", owner)
                    activity.answering = False
                    activity.response_pending = False
                    activity.playback_active = False
                    activity.playback_paused = False
                    activity.touch()
                    await emit("voice_error", owner, message="Speech failed. Please try again.")

        if owns(owner) and (accepted_uid is None or accepted_uid == accepted_turn_id):
            owner.task = asyncio.create_task(run())

    async def accept_turn(text, detected, confidence):
        nonlocal last_user_text, fragments, overlap_response_id, overlap_lookup_pending, utterance_open
        nonlocal accepted_turn_id, accepted_utterance_id
        stop_timers()
        stop_task(decision_task)
        accepted_utterance_id = max((item[0] for item in fragments), default=utterance_id)
        accepted_turn_id += 1
        fragments = []
        overlap_response_id = None
        overlap_lookup_pending = False
        utterance_open = False
        activity.user_speaking = False
        activity.awaiting_transcript = False
        activity.interruption_pending = False
        activity.response_pending = True
        response_language = language.observe(text, detected, confidence)
        last_user_text = text
        recent_history.append({"role": "user", "text": text[-800:]})
        del recent_history[:-6]
        if conversation:
            # Accepted caller context belongs to the call, even if the speech
            # provider is still connecting when the next utterance arrives.
            conversation.accept_user_turn(text)
        # Acceptance commits the caller's turn. Later VAD may cancel its classifier,
        # but only another accepted turn may supersede this response handoff.
        handoff = start_response(text, response_language, accepted=True, accepted_uid=accepted_turn_id)
        if asyncio.current_task() is decision_task:
            await asyncio.shield(launch(handoff))
        else:
            await handoff

    async def classify_utterance(uid, owner, text, detected, confidence, generation_uid, revision):
        nonlocal classifier, fragments, overlap_response_id, overlap_lookup_pending, utterance_open
        context = {
            "assistant_text": owner.generated_text,
            "recent_history": list(recent_history),
            "last_user_text": last_user_text,
            "overlap": True,
            "lookup_pending": owner.lookup_pending or overlap_lookup_pending,
            "thread_id": thread_id,
        }
        try:
            if classifier is None:
                classifier = classifier_factory(timeout=timeout)
            # Defend the call lifecycle even if an injected classifier misses its deadline.
            result = await asyncio.wait_for(classifier.classify(
                text, context, language=detected,
                response_id=owner.response_id, utterance_id=uid,
            ), timeout=timeout)
            takes_turn = result.takes_turn
            choice = result.choice
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
            logger.debug("Voice boundary failure: %s", type(error).__name__)
            takes_turn = True
            choice = "take_turn"
        if generation_uid != utterance_id or revision != fragment_revision or not owns(owner) or activity.user_speaking:
            return
        stop_timers()
        if choice == "cancel" and conversation:
            # Playback classification must not leave the independently owned
            # Luna lookup alive when the caller explicitly cancels its question.
            await accept_turn(text, detected, confidence)
            return
        if choice == "cancel":
            fragments = []
            overlap_response_id = None
            overlap_lookup_pending = False
            utterance_open = False
            activity.interruption_pending = False
            recent_history.append({"role": "user", "text": text[-800:]})
            del recent_history[:-6]
            await cancel_response(text=text)
        elif choice == "status":
            fragments = []
            overlap_response_id = None
            overlap_lookup_pending = False
            utterance_open = False
            await resume(generation_uid)
            # The original lookup may finish while classification is in flight.
            # Never claim it is still pending after its answer has started.
            if owner.lookup_pending and owns(owner):
                reply = STATUS_REPLIES.get(owner.language, STATUS_REPLIES["en-IN"])
                owner.generated_text = (owner.generated_text + reply + " ")[-6000:]
                await owner.put_text(reply + " ", flush=True)
                if owns(owner):
                    await emit("status_reply", owner, text=text, reply=reply, utterance_id=generation_uid)
                    recent_history.extend([
                        {"role": "user", "text": text[-800:]},
                        {"role": "assistant", "text": reply},
                    ])
                    del recent_history[:-6]
            else:
                await emit("acknowledgment", owner, text=text, utterance_id=generation_uid)
        elif takes_turn:
            await accept_turn(text, detected, confidence)
        else:
            fragments = []
            overlap_response_id = None
            overlap_lookup_pending = False
            utterance_open = False
            await emit("acknowledgment", owner, text=text, utterance_id=generation_uid)
            await resume(generation_uid)

    async def decide_pending():
        nonlocal decision_task
        if decision_task and not decision_task.done() and not decision_task.cancelling():
            return
        if activity.user_speaking:
            return
        ordered = sorted(fragments, key=lambda item: item[0])
        owner = response
        text = " ".join(item[1] for item in ordered)
        if not text:
            return
        uid, _, detected, confidence = ordered[-1]
        if any(accepted_utterance_id < item["uid"] < uid and not item["final"] and not item.get("expired")
               for item in provider_utterances.values()):
            activity.awaiting_transcript = True
            schedule_watchdog(utterance_id)
            return
        if conversation and (not enabled or not owner or not owns(owner)
                             or owner.lookup_pending or overlap_lookup_pending):
            # Luna interprets the new utterance with job state in one main-model
            # call. Replacing speech detaches its lookup subscriber, not its job.
            await accept_turn(text, detected, confidence)
            return
        if owner and owns(owner) and (enabled or owner.lookup_pending or overlap_lookup_pending) and overlap_response_id == owner.response_id:
            activity.interruption_pending = True
            activity.touch()
            await emit("interruption_pending", owner, utterance_id=utterance_id)
            decision_task = launch(classify_utterance(
                uid, owner, text, detected, confidence, utterance_id, fragment_revision,
            ))
        else:
            await accept_turn(text, detected, confidence)

    async def transcript_watchdog(uid):
        await asyncio.sleep(transcript_timeout)
        if uid != utterance_id or activity.user_speaking:
            return
        activity.awaiting_transcript = False
        for item in provider_utterances.values():
            if item["uid"] <= uid and not item["final"]:
                item["expired"] = True
        if fragments:
            # A newer empty utterance cannot erase an earlier pending question.
            await decide_pending()
        else:
            # Keep the VAD overlap so a delayed final remains owned by its utterance.
            stop_task(grace_task)
            await resume(uid)
            await resolve_utterance(uid)

    def schedule_watchdog(uid):
        nonlocal watchdog_task
        stop_task(watchdog_task)
        watchdog_task = launch(transcript_watchdog(uid))

    async def handle_stt_events():
        nonlocal utterance_id, utterance_open, overlap_response_id, overlap_lookup_pending
        nonlocal detected_language, detected_confidence
        nonlocal decision_task, provider_high_water, fragment_revision
        try:
            async for event in stt_ws:
                event_type = type(event).__name__
                provider_idx = getattr(event, "utterance_idx", None)
                indexed = isinstance(provider_idx, int)
                provider_turn = provider_utterances.get(provider_idx) if indexed else None
                if indexed and event_type == "RealtimeVadSpeechStart":
                    # Sarvam can replay VAD boundaries. Their IDs identify speech,
                    # whereas our monotonic IDs also cover legacy transcript-only turns.
                    if provider_idx <= provider_high_water:
                        continue
                elif indexed and event_type in {"RealtimeVadSpeechEnd", "RealtimeTranscriptPartial"}:
                    if not provider_turn or provider_turn["uid"] != utterance_id or provider_turn["final"]:
                        continue
                elif indexed and event_type == "RealtimeTranscriptFinal":
                    if provider_turn and (provider_turn["final"] or provider_turn["uid"] <= accepted_utterance_id):
                        continue
                    if provider_turn is None and provider_idx <= provider_high_water:
                        continue
                if event_type.startswith(("RealtimeTranscript", "RealtimeVad")):
                    activity.touch()
                if event_type == "RealtimeTranscriptPartial":
                    await emit("partial_transcript", text=getattr(event, "text", ""), utterance_id=utterance_id)
                elif event_type == "RealtimeVadSpeechStart":
                    utterance_id += 1
                    if indexed:
                        provider_high_water = provider_idx
                        provider_turn = {"uid": utterance_id, "final": False}
                        provider_utterances[provider_idx] = provider_turn
                        # Keep late-event identities bounded over long calls.
                        for old_idx in sorted(provider_utterances)[:-64]:
                            del provider_utterances[old_idx]
                    utterance_open = True
                    stop_task(decision_task)
                    decision_task = None
                    stop_timers()
                    activity.user_speaking = True
                    activity.awaiting_transcript = False
                    audible = activity.playback_active or activity.playback_paused
                    pending_lookup = bool(response and owns(response) and response.lookup_pending)
                    if not fragments:
                        overlap_response_id = None
                        overlap_lookup_pending = False
                    if response and owns(response) and (audible or pending_lookup):
                        overlap_response_id = response.response_id
                        overlap_lookup_pending = overlap_lookup_pending or pending_lookup
                    if indexed:
                        provider_turn["overlap_response_id"] = overlap_response_id
                        provider_turn["overlap_lookup_pending"] = overlap_lookup_pending
                    if (enabled or pending_lookup) and overlap_response_id is not None:
                        activity.interruption_pending = True
                        # Preserve playback until Jev decides unless explicitly opted in.
                        if speculative_pause:
                            schedule_grace(utterance_id)
                    await emit("vad_speech_start", response, utterance_id=utterance_id, lookup_pending=pending_lookup)
                    if not enabled and not pending_lookup and conversation is None:
                        await cancel_response()
                elif event_type == "RealtimeVadSpeechEnd":
                    activity.user_speaking = False
                    activity.awaiting_transcript = True
                    await emit("vad_speech_end", response, utterance_id=utterance_id)
                    schedule_watchdog(utterance_id)
                elif event_type == "RealtimeTranscriptFinal":
                    transcript = getattr(event, "text", "").strip()
                    if indexed:
                        if provider_turn is None:
                            utterance_id += 1
                            provider_high_water = provider_idx
                            provider_turn = {"uid": utterance_id, "final": False}
                            provider_utterances[provider_idx] = provider_turn
                            if response and owns(response) and (
                                activity.playback_active or activity.playback_paused or response.lookup_pending
                            ):
                                overlap_response_id = response.response_id
                                overlap_lookup_pending = response.lookup_pending
                            utterance_open = True
                        provider_turn["final"] = True
                        final_uid = provider_turn["uid"]
                    else:
                        final_uid = utterance_id
                    current_final = final_uid == utterance_id
                    if current_final:
                        activity.user_speaking = False
                        activity.awaiting_transcript = False
                        stop_task(watchdog_task)
                    if not transcript:
                        if fragments:
                            await decide_pending()
                        elif current_final:
                            stop_task(grace_task)
                            utterance_open = False
                            overlap_response_id = None
                            overlap_lookup_pending = False
                            await resume(utterance_id)
                        if current_final:
                            await resolve_utterance(utterance_id)
                        continue
                    if not indexed and (not utterance_open or (decision_task and not decision_task.done())):
                        utterance_id += 1
                        final_uid = utterance_id
                        stop_task(decision_task)
                        stop_task(grace_task)
                        if not utterance_open and response and owns(response) and (
                            activity.playback_active or activity.playback_paused or response.lookup_pending
                        ):
                            overlap_response_id = response.response_id
                            overlap_lookup_pending = response.lookup_pending
                        utterance_open = True
                    if indexed and not fragments and provider_turn.get("overlap_response_id") is not None:
                        overlap_response_id = provider_turn["overlap_response_id"]
                        overlap_lookup_pending = provider_turn["overlap_lookup_pending"]
                    if indexed and decision_task and not decision_task.done():
                        stop_task(decision_task)
                        decision_task = None
                    detected_language = getattr(event, "language", None)
                    detected_confidence = getattr(event, "language_confidence", None)
                    fragments.append((final_uid, transcript, detected_language, detected_confidence))
                    fragment_revision += 1
                    await decide_pending()
                elif event_type == "RealtimeSessionEnd":
                    await emit("voice_error", message="Speech recognition ended. Please reconnect.")
                    return
                elif event_type == "RealtimeError" and getattr(event, "is_fatal", False):
                    await emit("voice_error", message="Speech recognition failed. Please reconnect.")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
            logger.debug("Voice boundary failure: %s", type(error).__name__)
            await emit("voice_error", message="Speech recognition failed. Please reconnect.")

    async def handle_inactivity():
        while True:
            await activity.wait_for_idle()
            # The wait can finish immediately before an STT event changes activity.
            if not activity.idle:
                continue
            text = CHECK_INS.get(language.current)
            if text is None:
                activity.touch()
                continue
            await start_response(text, language.current, check_in=True)

    try:
        initial = await asyncio.wait_for(transport.receive(), timeout=15)
        if initial.kind != "setup":
            await emit("voice_error", message="Voice setup is required. Please reconnect.")
            return
        setup = initial.data
        requested_thread = setup.get("thread_id")
        if isinstance(requested_thread, str) and requested_thread.strip():
            thread_id = requested_thread
        if conversation:
            conversation.thread_id = thread_id
        await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            "api.sarvam.ai", 443, type=socket.SOCK_STREAM,
        ), timeout=5)
        for attempt in range(3):
            try:
                stt_connection = sarvam_client.speech_to_text_realtime_streaming.connect(
                    language_code="auto", model="saaras:v3-realtime", stream_type="fast",
                    mode="transcribe", encoding=transport.audio_format.encoding,
                    sample_rate=str(transport.audio_format.sample_rate), endpointing="vad",
                    silence_duration_ms="500",
                )
                stt_ws = await asyncio.wait_for(stt_connection.__aenter__(), timeout=15)
                break
            except Exception as error:
                logger.debug("Voice boundary failure: %s", type(error).__name__)
                if stt_connection:
                    try:
                        await asyncio.wait_for(stt_connection.__aexit__(None, None, None), timeout=2)
                    except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
                        logger.debug("Voice boundary failure: %s", type(error).__name__)
                    stt_connection = None
                if attempt == 2:
                    raise
                await asyncio.sleep(2 ** attempt)
        classifier = classifier_factory(timeout=timeout) if enabled else None
        activity.started = True
        activity.touch()
        await emit("voice_ready", protocol_version=PROTOCOL_VERSION,
                   interruption_enabled=enabled, grace_ms=round(grace * 1000))
        stt_task = asyncio.create_task(handle_stt_events())
        inactivity_task = asyncio.create_task(handle_inactivity())
        while True:
            message = await transport.receive()
            if message.kind == "disconnect":
                break
            if message.kind == "audio":
                await asyncio.wait_for(stt_ws.send_realtime_audio_input(RealtimeAudioInput(
                    audio=base64.b64encode(message.audio).decode("utf-8"),
                )), timeout=5)
            elif message.kind == "control":
                data = message.data
                kind = data.get("type")
                if kind in {"playback_started", "playback_done", "playback_paused", "playback_resumed"}:
                    if not response or not owns(response) or data.get("response_id") != response.response_id:
                        continue
                    if kind in {"playback_paused", "playback_resumed"} and data.get("utterance_id") != utterance_id:
                        continue
                    if kind == "playback_done":
                        response.playback_complete = True
                        activity.playback_active = False
                        # An in-flight decision retains its pause state until resolution.
                        if not activity.interruption_pending:
                            activity.playback_paused = False
                    elif kind == "playback_started":
                        response.playback_complete = False
                        activity.playback_active = True
                    elif kind == "playback_paused":
                        if activity.interruption_pending:
                            activity.playback_paused = True
                            response.playable.clear()
                    elif not activity.interruption_pending and not activity.user_speaking:
                        activity.playback_paused = False
                        response.playable.set()
                    activity.touch()
                elif kind == "tts":
                    text = data.get("text", "").strip()
                    if text and activity.idle:
                        await start_response(text, language.current)
                elif kind == "end_call":
                    break
    except WebSocketDisconnect:
        pass
    except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
        logger.debug("Voice boundary failure: %s", type(error).__name__)
        try:
            await emit("voice_error", message="Could not connect to the voice service. Please try again.")
        except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
            logger.debug("Voice boundary failure: %s", type(error).__name__)
    finally:
        tasks = list(background_tasks | {
            task for task in (stt_task, inactivity_task, decision_task, grace_task, watchdog_task) if task
        })
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if response:
            await clean_response(response)
        await asyncio.gather(*response_cleanups.values(), return_exceptions=True)
        if conversation:
            await conversation.aclose()
        else:
            forget = getattr(voice_agent, "forget_thread", None)
            if callable(forget):
                try:
                    await asyncio.wait_for(forget(thread_id), timeout=2)
                except Exception as error:  # noqa: BLE001 - History cleanup must not block socket teardown.
                    logger.debug("Voice history cleanup failed: %s", type(error).__name__)
        if classifier:
            try:
                await asyncio.wait_for(classifier.aclose(), timeout=2)
            except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
                logger.debug("Voice boundary failure: %s", type(error).__name__)
        if stt_ws:
            send_end = getattr(stt_ws, "send_realtime_end", None)
            transport = getattr(stt_ws, "_websocket", stt_ws)
            state = getattr(transport, "state", None)
            closed = getattr(transport, "closed", None)
            socket_open = (
                getattr(state, "name", None) == "OPEN" if state is not None
                else closed is not True
            )
            if callable(send_end) and socket_open:
                try:
                    await asyncio.wait_for(send_end(RealtimeEnd()), timeout=1)
                except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
                    logger.debug("Voice boundary failure: %s", type(error).__name__)
        if stt_connection:
            try:
                await asyncio.wait_for(stt_connection.__aexit__(None, None, None), timeout=2)
            except Exception as error:  # noqa: BLE001 - External provider/socket boundary.
                logger.debug("Voice boundary failure: %s", type(error).__name__)
