"""Exotel Voicebot transport and route regressions (no network, no real Sarvam)."""

import asyncio
import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.exotel_routes import (
    ExotelRuntime, ExotelSettings, caller_is_allowed, request_is_authorized, router,
)
from backend.exotel_transport import ExotelVoiceTransport
from backend.voice_transport import VoiceAudioChunk

SETTINGS = ExotelSettings(enabled=True, api_key="key", api_token="token")
CALL = SimpleNamespace(call_sid="call-1", stream_sid="stream-1")


def basic(user, password):
    return {"authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


class FakeSocket:
    """Stands in for a WebSocket: we feed it inbound frames and record what is sent."""

    def __init__(self, frames=()):
        self.inbound = asyncio.Queue()
        for frame in frames:
            self.inbound.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})
        self.sent = []

    async def receive(self):
        return await self.inbound.get()

    async def send_json(self, message):
        self.sent.append(message)


class AuthTests(unittest.TestCase):
    def test_basic_auth_and_secret_are_checked_in_constant_time_helpers(self):
        self.assertTrue(request_is_authorized(SETTINGS, basic("key", "token"), {}))
        self.assertFalse(request_is_authorized(SETTINGS, basic("key", "wrong"), {}))
        self.assertFalse(request_is_authorized(SETTINGS, {}, {}))
        self.assertFalse(request_is_authorized(SETTINGS, {"authorization": "Basic !!!"}, {}))
        secret = ExotelSettings(stream_secret="s3cret")
        self.assertTrue(request_is_authorized(secret, {}, {"secret": "s3cret"}))
        self.assertFalse(request_is_authorized(secret, {}, {"secret": "nope"}))

    def test_settings_need_some_credential_and_sane_limits(self):
        with self.assertRaises(ValueError):
            ExotelSettings(enabled=True).validate()
        with self.assertRaises(ValueError):
            ExotelSettings(api_key="k", api_token="t", max_call_seconds=1).validate()
        SETTINGS.validate()

    def test_allowed_caller_compares_last_ten_digits(self):
        allowed = ExotelSettings(api_key="k", api_token="t", allowed_phone_number="+91 98765 43210")
        self.assertTrue(caller_is_allowed(allowed, "09876543210"))
        self.assertFalse(caller_is_allowed(allowed, "09876543211"))
        self.assertTrue(caller_is_allowed(SETTINGS, "anything"))


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_speech_is_sent_in_320_byte_aligned_chunks_with_marks(self):
        socket = FakeSocket()
        transport = ExotelVoiceTransport(socket, CALL)
        transport.response_id = 1
        # 3,300 bytes = one full 3,200-byte segment + a 100-byte tail that must be padded.
        await transport.send_audio(VoiceAudioChunk(1, b"\x01" * 3300, "linear16", 16000))
        media = [m for m in socket.sent if m["event"] == "media"]
        sizes = [len(base64.b64decode(m["media"]["payload"])) for m in media]
        self.assertEqual(sizes, [3200, 320])
        self.assertTrue(all(m["stream_sid"] == "stream-1" for m in socket.sent))
        self.assertEqual([m["event"] for m in socket.sent].count("mark"), 2)

    async def test_wrong_audio_format_is_rejected(self):
        transport = ExotelVoiceTransport(FakeSocket(), CALL)
        transport.response_id = 1
        with self.assertRaises(ValueError):
            await transport.send_audio(VoiceAudioChunk(1, b"\x00" * 320, "mulaw", 8000))

    async def test_cancel_sends_clear(self):
        socket = FakeSocket()
        transport = ExotelVoiceTransport(socket, CALL)
        transport.response_id = 1
        await transport.send_event({"type": "response_cancelled", "response_id": 1})
        self.assertEqual(socket.sent, [{"event": "clear", "stream_sid": "stream-1"}])

    async def test_inbound_media_is_queued_and_unknown_events_ignored(self):
        audio = b"\x02" * 640
        socket = FakeSocket([
            {"event": "dtmf", "stream_sid": "stream-1", "dtmf": {"digit": "1"}},
            {"event": "media", "stream_sid": "stream-1",
             "media": {"payload": base64.b64encode(audio).decode()}},
        ])
        transport = ExotelVoiceTransport(socket, CALL)
        transport.start()
        setup = await asyncio.wait_for(transport.receive(), timeout=2)
        heard = await asyncio.wait_for(transport.receive(), timeout=2)
        self.assertEqual((setup.kind, heard.kind, heard.audio), ("setup", "audio", audio))
        await transport.aclose()

    async def test_stop_event_ends_the_call_with_a_disconnect(self):
        socket = FakeSocket([{"event": "stop", "stream_sid": "stream-1", "stop": {"reason": "callended"}}])
        transport = ExotelVoiceTransport(socket, CALL)
        transport.start()
        await asyncio.wait_for(transport.closed.wait(), timeout=2)
        # Unread input is dropped on disconnect, so the next thing the session sees is the end.
        self.assertEqual((await transport.receive()).kind, "disconnect")
        self.assertFalse(transport.failed)
        await transport.aclose()

    async def test_frame_for_another_stream_fails_the_call(self):
        socket = FakeSocket([{"event": "media", "stream_sid": "other",
                              "media": {"payload": base64.b64encode(b"\x00" * 320).decode()}}])
        transport = ExotelVoiceTransport(socket, CALL)
        transport.start()
        await asyncio.wait_for(transport.closed.wait(), timeout=2)
        self.assertTrue(transport.failed)
        await transport.aclose()


def make_client(settings=SETTINGS):
    """A tiny app with the Exotel route and a fake runtime that never touches Sarvam."""
    app = FastAPI()
    app.include_router(router)
    runtime = ExotelRuntime.__new__(ExotelRuntime)  # skip __init__: no real Sarvam client
    runtime.settings, runtime.voice_agent = settings, SimpleNamespace(forget_thread=AsyncMock())
    runtime.sarvam, runtime.active_calls, runtime.sessions = object(), set(), set()
    app.state.exotel = runtime
    return TestClient(app), runtime


START = {"event": "start", "stream_sid": "s1", "start": {
    "call_sid": "c1", "stream_sid": "s1", "from": "09876543210",
    "media_format": {"encoding": "raw", "sample_rate": "16000", "bit_rate": "256kbps"}}}


class RouteTests(unittest.TestCase):
    def test_unauthenticated_connection_is_refused(self):
        client, _ = make_client()
        with self.assertRaises(WebSocketDisconnect):
            with client.websocket_connect("/api/telephony/exotel"):
                pass

    def test_authenticated_call_runs_voice_session_and_cleans_up(self):
        client, runtime = make_client()
        started = {}

        async def fake_session(transport, *args):
            # The real pipeline would read audio; we just prove the transport is wired up.
            started["setup"] = (await transport.receive()).data
            await transport.send_event({"type": "voice_ready"})  # marks the call ready
            await transport.closed.wait()

        with patch("backend.exotel_routes.run_voice_session", fake_session):
            with client.websocket_connect("/api/telephony/exotel?sample-rate=16000",
                                          headers=basic("key", "token")) as ws:
                ws.send_text(json.dumps({"event": "connected"}))
                ws.send_text(json.dumps(START))
                ws.send_text(json.dumps({"event": "stop", "stream_sid": "s1", "stop": {}}))
        self.assertEqual(started["setup"], {"thread_id": "phone:c1"})
        self.assertEqual(runtime.active_calls, set())
        runtime.voice_agent.forget_thread.assert_awaited_with("phone:c1")

    def test_wrong_sample_rate_is_rejected_before_any_session_starts(self):
        client, runtime = make_client()
        bad = json.loads(json.dumps(START))
        bad["start"]["media_format"]["sample_rate"] = "8000"
        session = AsyncMock()
        with patch("backend.exotel_routes.run_voice_session", session):
            with client.websocket_connect("/api/telephony/exotel", headers=basic("key", "token")) as ws:
                ws.send_text(json.dumps(bad))
        session.assert_not_called()
        self.assertEqual(runtime.active_calls, set())


if __name__ == "__main__":
    unittest.main()
