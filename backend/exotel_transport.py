"""Exotel Voicebot (AgentStream) audio transport for phone calls.

WHERE THIS FITS
    Phone caller <-> Exotel <-> (this WebSocket) <-> ExotelVoiceTransport
                                                         |
                                                 run_voice_session()  (STT -> agent -> TTS)

    The voice pipeline only knows the small ``VoiceTransport`` interface
    (receive / send_event / send_audio). Twilio and the browser each have their own
    transport; this file adds the Exotel one so the pipeline itself stays untouched.

HOW IT DIFFERS FROM TWILIO (see twilio_transport.py, which we reuse)
    * Audio is raw 16-bit PCM at 16 kHz (Twilio: 8 kHz mu-law). Sarvam STT/TTS both
      support this natively, and 16 kHz is more accurate than 8 kHz phone audio.
    * JSON field names are snake_case: ``stream_sid``, ``sequence_number``.
    * Outgoing audio chunks must be a multiple of 320 bytes (Exotel requirement).
    * No signed requests; the route checks credentials instead (see exotel_routes.py).

Exotel messages we SEND:    media {payload}, mark {name}, clear
Exotel messages we RECEIVE: connected, start, media {payload}, mark {name}, dtmf, stop
"""

import asyncio
import base64
import json
import logging

from fastapi import WebSocketDisconnect

from backend.twilio_transport import MAX_PENDING_SEGMENTS, TwilioVoiceTransport
from backend.voice_transport import VoiceAudioFormat, VoiceInput

logger = logging.getLogger(__name__)

# Caller audio in, Scout speech out: both raw 16-bit little-endian PCM, 16 kHz, mono.
EXOTEL_AUDIO = VoiceAudioFormat("linear16", 16000, "linear16", 16000)
BYTES_PER_MS = 32  # 16,000 samples/s * 2 bytes per sample / 1000
CHUNK_ALIGNMENT = 320  # Exotel: every outgoing chunk must be a multiple of 320 bytes (10 ms).
SEGMENT_BYTES = 3200  # 100 ms per outgoing message: meets the alignment and Exotel's "3.2 KB" advice.
MAX_AUDIO_PACKET_BYTES = 640000  # Twenty seconds of speech per provider packet, at most.
MAX_INPUT_FRAME_BYTES = 32000  # One second of caller audio per frame, at most (sanity bound).
MAX_RETAINED_INPUT_BYTES = 640000  # Twenty seconds of queued caller audio, then we fail the call.


class ExotelVoiceTransport(TwilioVoiceTransport):
    """Reuses Twilio's pause / clear / mark pacing logic, swapping the wire format."""

    audio_format = EXOTEL_AUDIO

    # ----- inbound audio retention -----------------------------------------------------
    def _enqueue(self, event):
        # Same idea as Twilio's guard, but sized for 16 kHz audio (4x the bytes per second).
        if self.input_audio_bytes + len(event.audio) > MAX_RETAINED_INPUT_BYTES:
            raise BufferError("Caller audio exceeded twenty seconds of retained input")
        try:
            self.inputs.put_nowait(event)
            self.input_audio_bytes += len(event.audio)
        except asyncio.QueueFull as error:
            raise BufferError("Phone input exceeded its retention bound") from error

    # ----- outbound messages -----------------------------------------------------------
    async def _write(self, event, **fields):
        """Send one JSON message to Exotel; any failure ends the call cleanly."""
        try:
            await asyncio.wait_for(self.websocket.send_json({
                "event": event, "stream_sid": self.admission.stream_sid, **fields,
            }), timeout=5)
        except Exception:
            self.failed = True
            self._disconnect()
            raise

    async def send_audio(self, chunk):
        """Send Scout's speech to the caller in 100 ms pieces, honouring pause/clear."""
        if chunk.encoding != "linear16" or chunk.sample_rate != 16000:
            raise ValueError("Exotel requires raw 16-bit PCM at 16 kHz")
        if len(chunk.audio) > MAX_AUDIO_PACKET_BYTES:
            raise ValueError("Phone speech packet exceeds twenty seconds of retained audio")
        rid, generation = chunk.response_id, self.generation
        for offset in range(0, len(chunk.audio), SEGMENT_BYTES):
            # Wait while the response is paused (caller is talking over Scout).
            await self.playable.wait()
            # Wait until Exotel has played enough audio that we may send more.
            await asyncio.wait_for(self.capacity.wait(), timeout=5)
            if self.closed.is_set() or rid != self.response_id or generation != self.generation:
                return  # The response was cancelled or superseded meanwhile.
            async with self.writer:
                if self.closed.is_set() or rid != self.response_id or generation != self.generation:
                    return
                if not self.playable.is_set():
                    await self.playable.wait()
                    if self.closed.is_set() or rid != self.response_id or generation != self.generation:
                        return
                segment = chunk.audio[offset:offset + SEGMENT_BYTES]
                # Pad the last piece with silence so its size is a multiple of 320 bytes.
                shortfall = -len(segment) % CHUNK_ALIGNMENT
                if shortfall:
                    segment += b"\x00" * shortfall
                payload = base64.b64encode(segment).decode("ascii")
                await self._write("media", media={"payload": payload})
                if rid == self.response_id and generation == self.generation and not self.closed.is_set():
                    await self._mark(rid)

    # ----- inbound messages ------------------------------------------------------------
    async def _read(self):
        """Read Exotel's JSON frames until the call ends, queueing caller audio."""
        try:
            while not self.closed.is_set():
                message = await self.websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                raw = message.get("text", "")
                if not raw or len(raw) > 65536:
                    raise ValueError("Invalid phone frame")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("Phone frame is not an object")
                # Every frame after `start` must belong to the stream we admitted.
                if data.get("stream_sid") not in (None, self.admission.stream_sid):
                    raise ValueError("Phone frame is not bound to this stream")
                kind = data.get("event")
                if kind == "media":
                    encoded = data["media"]["payload"]
                    if not isinstance(encoded, str) or len(encoded) > MAX_INPUT_FRAME_BYTES * 2:
                        raise ValueError("Caller audio packet is oversized")
                    audio = base64.b64decode(encoded, validate=True)
                    if not audio or len(audio) > MAX_INPUT_FRAME_BYTES:
                        raise ValueError("Invalid caller audio length")
                    self._enqueue(VoiceInput("audio", audio=audio))
                elif kind == "mark":
                    # Exotel echoes a mark's name once the audio before it has played.
                    mark = self.pending.pop(data.get("mark", {}).get("name"), None)
                    if len(self.pending) < MAX_PENDING_SEGMENTS:
                        self.capacity.set()
                    if mark and mark == (self.response_id, self.generation, True):
                        self._enqueue(VoiceInput("control", {
                            "type": "playback_done", "response_id": mark[0],
                        }))
                elif kind == "stop":
                    break  # Caller hung up, or Exotel ended the applet.
                else:
                    # connected / start / dtmf / anything new: harmless, so ignore it.
                    logger.debug("Ignoring Exotel event %r", kind)
        except WebSocketDisconnect:
            logger.debug("Exotel media disconnected")
        except Exception as error:  # noqa: BLE001 - External WebSocket boundary.
            self.failed = True
            logger.warning("Exotel media failed: %s", type(error).__name__)
        finally:
            self._disconnect()
