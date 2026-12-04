"""WebSocket route that Exotel's Voicebot applet connects to for phone calls.

CALL FLOW
    1. Caller dials the Exotel number; the call flow runs a "Voicebot" applet.
    2. Exotel opens a WebSocket to  wss://<public-host>/api/telephony/exotel?sample-rate=16000
    3. Exotel sends `connected`, then `start` (call id, caller number, audio format).
    4. We run the normal voice pipeline (Sarvam STT -> Scout agent -> Sarvam TTS) over
       that socket until the caller hangs up or the time limit is reached.

TURN IT ON (all values come from the server's .env, never from the frontend)
    EXOTEL_ENABLED=true
    EXOTEL_API_KEY / EXOTEL_API_TOKEN   Exotel dashboard -> API Credentials. Exotel sends
                                        them as HTTP Basic auth if you put them in the
                                        applet URL:  wss://KEY:TOKEN@host/api/telephony/exotel
    EXOTEL_STREAM_SECRET                optional alternative: a random string you append as
                                        ?secret=... to the applet URL.
    EXOTEL_ALLOWED_PHONE_NUMBER         optional: only this caller may talk to Scout
                                        (digits only; the last 10 digits are compared).
"""

import asyncio
import base64
import binascii
import json
import logging
import os
import secrets
from dataclasses import dataclass, field

import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sarvamai import AsyncSarvamAI

from backend.exotel_transport import EXOTEL_AUDIO, ExotelVoiceTransport
from backend.voice_session import run_voice_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/telephony")
EXOTEL_PATH = "/api/telephony/exotel"


@dataclass(frozen=True)
class ExotelSettings:
    """Server-side configuration read once from environment variables."""

    enabled: bool = False
    api_key: str = field(default="", repr=False)
    api_token: str = field(default="", repr=False)
    stream_secret: str = field(default="", repr=False)
    allowed_phone_number: str = field(default="", repr=False)
    retrieval_provider: str = "llm_batch"
    max_concurrent_calls: int = 1
    max_call_seconds: int = 600

    @classmethod
    def from_env(cls):
        return cls(
            enabled=os.getenv("EXOTEL_ENABLED", "false").lower() in {"true", "1", "yes"},
            api_key=os.getenv("EXOTEL_API_KEY", "").strip(),
            api_token=os.getenv("EXOTEL_API_TOKEN", "").strip(),
            stream_secret=os.getenv("EXOTEL_STREAM_SECRET", "").strip(),
            allowed_phone_number=os.getenv("EXOTEL_ALLOWED_PHONE_NUMBER", "").strip(),
            retrieval_provider=os.getenv("EXOTEL_RETRIEVAL_PROVIDER", "llm_batch"),
            max_concurrent_calls=int(os.getenv("EXOTEL_MAX_CONCURRENT_CALLS", "1")),
            max_call_seconds=int(os.getenv("EXOTEL_MAX_CALL_SECONDS", "600")),
        )

    def validate(self):
        # Refuse to start with no way to authenticate Exotel: an open socket would let
        # anyone on the internet run up STT/TTS/LLM bills.
        if not ((self.api_key and self.api_token) or self.stream_secret):
            raise ValueError("Configure EXOTEL_API_KEY and EXOTEL_API_TOKEN, or EXOTEL_STREAM_SECRET")
        if self.retrieval_provider not in {"decisions", "jev", "llm_batch"}:
            raise ValueError("Invalid EXOTEL_RETRIEVAL_PROVIDER")
        if not 1 <= self.max_concurrent_calls <= 10 or not 30 <= self.max_call_seconds <= 3600:
            raise ValueError("Exotel call limits must be 1-10 calls and 30-3600 seconds")


def request_is_authorized(settings, headers, query_params):
    """True if the connection carries Exotel's Basic-auth credentials or our shared secret."""
    if settings.stream_secret:
        supplied = query_params.get("secret", "")
        if secrets.compare_digest(supplied.encode(), settings.stream_secret.encode()):
            return True
    if settings.api_key and settings.api_token:
        scheme, _, encoded = headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic":
            try:
                supplied = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                return False
            expected = f"{settings.api_key}:{settings.api_token}".encode()
            return secrets.compare_digest(supplied, expected)
    return False


def caller_is_allowed(settings, number):
    """Optional allow-list: compare the last 10 digits so +91 / 0 prefixes don't matter."""
    if not settings.allowed_phone_number:
        return True
    digits = lambda value: "".join(ch for ch in str(value) if ch.isdigit())[-10:]  # noqa: E731
    return digits(number) == digits(settings.allowed_phone_number)


@dataclass
class ExotelCall:
    """What the transport needs to know about the admitted call."""

    call_sid: str
    stream_sid: str


class ExotelRuntime:
    """Shared objects for all Exotel calls: settings, Sarvam client, live-call tracking."""

    def __init__(self, settings, voice_agent, sarvam_key):
        settings.validate()
        self.settings = settings
        self.voice_agent = voice_agent
        self.http_client = httpx.AsyncClient(timeout=60)
        self.sarvam = AsyncSarvamAI(api_subscription_key=sarvam_key, httpx_client=self.http_client)
        self.active_calls = set()
        self.sessions = set()

    async def aclose(self):
        tasks = list(self.sessions)
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await self.http_client.aclose()


async def read_start(websocket):
    """Wait for Exotel's `start` event; tolerate a leading `connected` event."""
    for _ in range(3):
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        if len(raw) > 65536:
            raise ValueError("Exotel setup frame is oversized")
        message = json.loads(raw)
        if isinstance(message, dict) and message.get("event") == "start":
            start = message.get("start")
            if not isinstance(start, dict):
                raise ValueError("Exotel start event has no body")
            return message, start
    raise ValueError("Exotel start event is required")


@router.websocket("/exotel")
async def exotel_media(websocket: WebSocket):
    runtime = getattr(websocket.app.state, "exotel", None)
    if runtime is None or not request_is_authorized(
        runtime.settings, websocket.headers, websocket.query_params,
    ):
        await websocket.close(code=1008)  # 1008 = policy violation (unauthorized)
        return
    await websocket.accept()
    handler = asyncio.current_task()
    runtime.sessions.add(handler)
    transport = None
    call = None
    tasks = []
    try:
        message, start = await read_start(websocket)
        # Validate the audio format Exotel actually negotiated (we asked for 16 kHz).
        media_format = start.get("media_format") or {}
        if int(media_format.get("sample_rate", 0)) != EXOTEL_AUDIO.sample_rate:
            raise ValueError("Add ?sample-rate=16000 to the Voicebot applet URL")
        call_sid = str(start.get("call_sid") or "")
        stream_sid = str(start.get("stream_sid") or message.get("stream_sid") or "")
        if not call_sid or not stream_sid:
            raise ValueError("Exotel start event is missing call or stream ids")
        if not caller_is_allowed(runtime.settings, start.get("from")):
            raise PermissionError("Caller is not allowed")
        if call_sid in runtime.active_calls:
            raise PermissionError("Call already connected")
        if len(runtime.active_calls) >= runtime.settings.max_concurrent_calls:
            raise OverflowError("Scout is already on a call")
        runtime.active_calls.add(call_sid)
        call = ExotelCall(call_sid, stream_sid)

        transport = ExotelVoiceTransport(websocket, call)
        transport.start()
        session = asyncio.create_task(run_voice_session(
            transport, runtime.voice_agent, runtime.sarvam, runtime.settings.retrieval_provider,
        ))
        disconnected = asyncio.create_task(transport.closed.wait())
        ready = asyncio.create_task(transport.ready.wait())
        tasks = [session, disconnected, ready]
        deadline = asyncio.get_running_loop().time() + runtime.settings.max_call_seconds
        # Phase 1: the voice session must report "ready" within 20 seconds.
        done, _pending = await asyncio.wait(tasks, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        if ready in done and not transport.closed.is_set():
            # Phase 2: run until the caller hangs up, the session ends, or the time cap hits.
            done, _pending = await asyncio.wait(
                [session, disconnected],
                timeout=max(0, deadline - asyncio.get_running_loop().time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
        if session in done:
            session.result()
    except WebSocketDisconnect:
        logger.debug("Exotel caller disconnected during setup")
    except (ValueError, PermissionError, OverflowError, KeyError, TypeError,
            json.JSONDecodeError, TimeoutError) as error:
        logger.warning("Exotel setup rejected: %s: %s", type(error).__name__, error)
    finally:
        # Stop session work first, then release per-call state.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if transport:
            await transport.aclose()
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            logger.debug("Exotel socket already closed")
        try:
            if call:
                runtime.active_calls.discard(call.call_sid)
                await runtime.voice_agent.forget_thread("phone:" + call.call_sid)
        finally:
            runtime.sessions.discard(handler)


def configure_exotel(app, voice_agent, sarvam_key):
    """Called once at startup; leaves `app.state.exotel` as None unless enabled."""
    app.state.exotel = None
    if os.getenv("EXOTEL_ENABLED", "false").lower() in {"true", "1", "yes"}:
        if not sarvam_key:
            raise ValueError("SARVAM_API_KEY is required for phone calling")
        app.state.exotel = ExotelRuntime(ExotelSettings.from_env(), voice_agent, sarvam_key)
