"""
WebSocket-based voice pipeline for Scout.
Bridges browser audio <-> Sarvam streaming STT <-> Agent <-> Sarvam streaming TTS.

The Agent instance must be passed in from the caller (e.g. main.py) so that
boot-time creation stays in one place.
"""

import asyncio
import json
import base64
import os

from fastapi import WebSocket, WebSocketDisconnect
from sarvamai import AsyncSarvamAI
from sarvamai.types.realtime_audio_input import RealtimeAudioInput
from sarvamai.types.audio_output import AudioOutput

# ── Config ──
SARVAM_API_KEY = os.getenv("SARVAM_API_KEY", "")
sarvam_client = AsyncSarvamAI(api_subscription_key=SARVAM_API_KEY)


async def voice_pipeline(websocket: WebSocket, voice_agent):
    """Handle a single voice call session over WebSocket.

    Args:
        websocket: The FastAPI WebSocket for this session.
        voice_agent: An Agent instance (must have an async ``astream`` method).
    """
    await websocket.accept()

    stt_ws = None
    tts_ws = None
    stt_task = None
    agent_task = None
    tts_send_task = None
    tts_recv_task = None
    current_language = "en-IN"   # updated dynamically from STT auto-detection

    try:
        # ── 1. Open Sarvam STT realtime streaming connection ──
        stt_ws = await sarvam_client.speech_to_text_realtime_streaming.connect(
            language_code="auto",
            model="saaras:v3-realtime",
            stream_type="fast",       # lowest latency
            mode="transcribe",
            encoding="linear16",      # PCM16 signed 16-bit
            sample_rate="16000",
            endpointing="vad",        # Sarvam handles VAD
        )
        await stt_ws.start_listening()

        # ── 2. Open Sarvam TTS streaming connection ──
        tts_ws = await sarvam_client.text_to_speech_streaming.connect(
            model="bulbul:v3",
        )
        await tts_ws.start_listening()
        await tts_ws.configure(
            target_language_code="en-IN",
            speaker="shubh",
            output_audio_codec="wav",
            speech_sample_rate=22050,
        )

        # ── Queues ──
        agent_text_queue: asyncio.Queue = asyncio.Queue()   # agent tokens → TTS sender

        # ── STT event handler ─────────────────────────────────────────────
        async def handle_stt_events():
            """Listen for Sarvam STT events and trigger agent on final transcript."""
            try:
                async for event in stt_ws:
                    event_type = type(event).__name__

                    if event_type == "RealtimeTranscriptPartial":
                        await websocket.send_json({
                            "type": "partial_transcript",
                            "text": event.data.transcript if hasattr(event, "data") else str(event),
                        })

                    elif event_type == "RealtimeTranscriptFinal":
                        transcript = (
                            event.data.transcript
                            if hasattr(event, "data")
                            else str(event)
                        )

                        # Extract detected language from STT (if auto-detected)
                        detected_lang = getattr(event, "language", None)
                        if detected_lang and detected_lang != "unknown":
                            nonlocal current_language
                            if detected_lang != current_language:
                                current_language = detected_lang
                                # Reconfigure TTS for the detected language
                                try:
                                    await tts_ws.configure(
                                        target_language_code=current_language,
                                        speaker="shubh",
                                        output_audio_codec="wav",
                                        speech_sample_rate=22050,
                                    )
                                except Exception as e:
                                    print(f"[TTS Reconfigure Error] {e}")

                        if transcript.strip():
                            await websocket.send_json({
                                "type": "transcript",
                                "text": transcript,
                                "language_code": current_language,
                            })

                            # Cancel previous agent (user barge-in)
                            nonlocal agent_task
                            if agent_task and not agent_task.done():
                                agent_task.cancel()

                            # Signal TTS handler to discard old response
                            await agent_text_queue.put("RESET")

                            agent_task = asyncio.create_task(
                                run_agent(transcript)
                            )

                    elif event_type == "RealtimeVadSpeechStart":
                        await websocket.send_json({"type": "vad_speech_start"})

                    elif event_type == "RealtimeVadSpeechEnd":
                        await websocket.send_json({"type": "vad_speech_end"})

                    elif event_type == "RealtimeSessionEnd":
                        break

            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[STT Event Error] {e}")

        # ── Agent runner ──────────────────────────────────────────────────
        async def run_agent(text: str):
            """Run the LangGraph agent and push text tokens to the TTS queue."""
            try:
                async for event in voice_agent.astream(text):
                    if event.get("type") == "token":
                        await agent_text_queue.put(event["content"])
                    elif event.get("type") == "done":
                        await agent_text_queue.put(None)  # signal end
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[Agent Error] {e}")
                await agent_text_queue.put(None)

        # ── TTS text sender (sends sentences as they form) ────────────────
        async def handle_tts_send():
            """Read tokens from agent_text_queue, form sentences, send to TTS."""
            buffer = ""
            try:
                while True:
                    token = await agent_text_queue.get()

                    # Barge-in: user interrupted — discard current buffer
                    if token == "RESET":
                        buffer = ""
                        continue

                    if token is None:
                        if buffer.strip():
                            await tts_ws.convert(buffer.strip())
                        await tts_ws.flush()
                        break

                    buffer += token
                    # Split on common sentence boundaries
                    for sep in (". ", "! ", "? ", "। "):
                        parts = buffer.split(sep)
                        if len(parts) > 1:
                            for p in parts[:-1]:
                                if p.strip():
                                    await tts_ws.convert(p.strip() + sep.strip())
                            buffer = parts[-1]
                            break  # only split on the first matched separator

            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[TTS Send Error] {e}")

        # ── TTS audio collector (listens for AudioOutput events) ──────────
        async def handle_tts_recv():
            """Listen for TTS audio responses and forward to browser."""
            try:
                while True:
                    tts_event = await tts_ws.recv()
                    if isinstance(tts_event, AudioOutput):
                        audio_bytes = base64.b64decode(tts_event.data.audio)
                        await websocket.send_bytes(audio_bytes)
                    elif type(tts_event).__name__ == "EventResponse":
                        pass  # audio generated event — continue
                    elif type(tts_event).__name__ == "ErrorResponse":
                        print(f"[TTS Error Response] {tts_event}")
                    # Non-audio events are silently ignored
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[TTS Recv Error] {e}")

        # ── Start STT event listener immediately ──
        stt_task = asyncio.create_task(handle_stt_events())

        # ── Main loop: receive audio from browser, forward to Sarvam STT ──
        while True:
            message = await websocket.receive()

            if "bytes" in message:
                # Binary PCM16 audio frames from browser → Sarvam STT
                await stt_ws.send_realtime_audio_input(
                    RealtimeAudioInput(
                        audio=base64.b64encode(message["bytes"]).decode("utf-8")
                    )
                )
            elif "text" in message:
                data = json.loads(message["text"])
                if data.get("type") == "start_call":
                    # Start TTS pipeline once the call begins
                    tts_send_task = asyncio.create_task(handle_tts_send())
                    tts_recv_task = asyncio.create_task(handle_tts_recv())
                elif data.get("type") == "tts":
                    # Direct TTS request (e.g. inactivity prompt)
                    # Route through the same serialized queue to avoid races
                    text = data.get("text", "").strip()
                    if text and tts_ws:
                        # Cancel any in-flight agent (barge-in)
                        nonlocal agent_task
                        if agent_task and not agent_task.done():
                            agent_task.cancel()
                        await agent_text_queue.put("RESET")
                        await agent_text_queue.put(text)
                        await agent_text_queue.put(None)
                elif data.get("type") == "end_call":
                    break

    except WebSocketDisconnect:
        print("[Voice Pipeline] Client disconnected")
    except Exception as e:
        print(f"[Voice Pipeline Error] {e}")
    finally:
        # Cancel all tasks
        for t in filter(None, [stt_task, agent_task, tts_send_task, tts_recv_task]):
            t.cancel()
        # Close websockets
        for ws in (stt_ws, tts_ws):
            if ws:
                try:
                    await ws.close()
                except Exception:
                    pass