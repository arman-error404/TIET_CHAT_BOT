import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from backend import voice_pipeline as voice_pipeline_module


class FakeConnection:
    def __init__(self, socket):
        self.socket = socket

    async def __aenter__(self):
        return self.socket

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return None


class FakeSttSocket:
    def __init__(self):
        self.start_listening = AsyncMock(
            side_effect=AssertionError("start_listening blocks until the socket closes")
        )

    async def __aiter__(self):
        await asyncio.Event().wait()
        yield


class FakeTtsSocket:
    def __init__(self):
        self.start_listening = AsyncMock(
            side_effect=AssertionError("start_listening blocks until the socket closes")
        )
        self.configure = AsyncMock()

    async def recv(self):
        await asyncio.Event().wait()


class FakeStreamingService:
    def __init__(self, socket):
        self.socket = socket

    def connect(self, **_kwargs):
        return FakeConnection(self.socket)


class FakeSarvamClient:
    def __init__(self, stt_socket, tts_socket):
        self.speech_to_text_realtime_streaming = FakeStreamingService(stt_socket)
        self.text_to_speech_streaming = FakeStreamingService(tts_socket)


class FakeBrowserWebSocket:
    def __init__(self):
        self.accepted = False
        self.sent_json = []
        self.incoming = asyncio.Queue()

    async def accept(self):
        self.accepted = True

    async def send_json(self, message):
        self.sent_json.append(message)

    async def receive(self):
        return await self.incoming.get()


class VoicePipelineConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_marks_browser_ready_without_awaiting_sdk_listener_loops(self):
        browser = FakeBrowserWebSocket()
        stt_socket = FakeSttSocket()
        tts_socket = FakeTtsSocket()
        client = FakeSarvamClient(stt_socket, tts_socket)
        await browser.incoming.put({"text": json.dumps({"type": "end_call"})})

        with patch.object(voice_pipeline_module, "sarvam_client", client), patch.object(
            voice_pipeline_module.socket,
            "getaddrinfo",
            return_value=[],
        ):
            await asyncio.wait_for(
                voice_pipeline_module.voice_pipeline(browser, object()),
                timeout=1,
            )

        self.assertTrue(browser.accepted)
        self.assertIn({"type": "voice_ready"}, browser.sent_json)
        stt_socket.start_listening.assert_not_awaited()
        tts_socket.start_listening.assert_not_awaited()
        tts_socket.configure.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
