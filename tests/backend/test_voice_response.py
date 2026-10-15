import asyncio
import base64
import unittest
from unittest.mock import AsyncMock, patch

from sarvamai.types.audio_output import AudioOutput
from sarvamai.types.audio_output_data import AudioOutputData
from sarvamai.types.event_response import EventResponse
from sarvamai.types.event_response_data import EventResponseData

from backend.voice_response import VoiceResponse, synthesize_response
from backend.voice_transport import BROWSER_AUDIO, PHONE_AUDIO


class FakeTtsSocket:
    def __init__(self):
        self.configure = AsyncMock()
        self.convert = AsyncMock()
        self.flush = AsyncMock()
        self.events = asyncio.Queue()
        self.events.put_nowait(EventResponse(data=EventResponseData(event_type="final")))

    async def recv(self):
        return await self.events.get()


class FakeConnection:
    def __init__(self, socket):
        self.socket = socket

    async def __aenter__(self):
        return self.socket

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return None


class FakeStreamingService:
    def __init__(self, socket):
        self.socket = socket

    def connect(self, **_kwargs):
        return FakeConnection(self.socket)


class FakeSarvamClient:
    def __init__(self, socket):
        self.text_to_speech_streaming = FakeStreamingService(socket)


class BufferedTtsSocket(FakeTtsSocket):
    """Retain short text until a flush, like the provider's minimum buffer."""

    def __init__(self):
        super().__init__()
        self.events = asyncio.Queue()
        self.buffer = ""
        self.progress_final = asyncio.Event()
        self.convert.side_effect = self.append_text
        self.flush.side_effect = self.process_buffer

    async def append_text(self, text):
        self.buffer += text

    async def process_buffer(self):
        if self.buffer:
            await self.events.put(AudioOutput(data=AudioOutputData(
                content_type="audio/mulaw", audio=base64.b64encode(b"\x01\x02").decode(),
            )))
            self.buffer = ""
        await self.events.put(EventResponse(data=EventResponseData(event_type="final")))

    async def recv(self):
        event = await super().recv()
        if isinstance(event, EventResponse):
            self.progress_final.set()
        return event


class VoiceResponseSynthesisTests(unittest.IsolatedAsyncioTestCase):
    async def test_configuration_timeout_closes_socket_before_generation_starts(self):
        for audio_format in (BROWSER_AUDIO, PHONE_AUDIO):
            with self.subTest(format=audio_format.output_encoding):
                tts = FakeTtsSocket()
                cancelled = asyncio.Event()

                async def configure(**_kwargs):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()

                tts.configure.side_effect = configure
                tts.recv = AsyncMock(wraps=tts.recv)
                connection = FakeConnection(tts)
                connection.__aexit__ = AsyncMock()
                client = FakeSarvamClient(tts)
                client.text_to_speech_streaming.connect = lambda **_: connection
                producer, send_audio, send_json = AsyncMock(), AsyncMock(), AsyncMock()

                with patch("backend.voice_response.TTS_CONFIGURATION_TIMEOUT_SECONDS", 0.01):
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(synthesize_response(
                            VoiceResponse(7, "en-IN"), client, send_json, send_audio,
                            lambda _: None, producer, audio_format=audio_format,
                        ), 1)

                self.assertTrue(cancelled.is_set())
                connection.__aexit__.assert_awaited_once()
                producer.assert_not_awaited()
                tts.recv.assert_not_awaited()
                send_audio.assert_not_awaited()
                send_json.assert_not_awaited()

    async def test_one_slot_queue_accepts_a_complete_progress_utterance(self):
        response = VoiceResponse(7, "en-IN", text_queue=asyncio.Queue(maxsize=1))
        # A reply writer must not wait for a second slot just to enqueue its flush.
        await asyncio.wait_for(response.put_text("Let me check. ", flush=True), 1)
        tts = BufferedTtsSocket()
        events = []

        async def producer():
            await response.text_queue.put(None)

        await asyncio.wait_for(synthesize_response(
            response, FakeSarvamClient(tts), lambda event: self._append(events, event),
            AsyncMock(), lambda _: None, producer,
        ), 1)
        tts.convert.assert_awaited_once_with("Let me check.")
        self.assertEqual(events, [{"type": "tts_done", "response_id": 7}])

    async def test_short_progress_flushes_in_both_formats_and_keeps_answer_open(self):
        for audio_format in (BROWSER_AUDIO, PHONE_AUDIO):
            for text in ("Let me check.", "देखता हूँ।", "ਵੇਖਦਾ ਹਾਂ।"):
                with self.subTest(format=audio_format.output_encoding, text=text):
                    response = VoiceResponse(7, "en-IN")
                    tts = BufferedTtsSocket()
                    audio_seen, release = asyncio.Event(), asyncio.Event()
                    output, events = [], []

                    async def producer():
                        await response.put_text(text + " ", flush=True)
                        await release.wait()
                        await response.put_text("Verified answer.")
                        await response.text_queue.put(None)

                    async def send_audio(chunk):
                        output.append(chunk)
                        audio_seen.set()

                    task = asyncio.create_task(synthesize_response(
                        response, FakeSarvamClient(tts),
                        lambda event: self._append(events, event), send_audio,
                        lambda _: None, producer, audio_format=audio_format,
                    ))
                    try:
                        await asyncio.wait_for(audio_seen.wait(), 1)
                        await asyncio.wait_for(tts.progress_final.wait(), 1)
                        self.assertFalse(task.done())
                        self.assertEqual(events, [])
                        tts.convert.assert_awaited_once_with(text)
                        tts.flush.assert_awaited_once()
                        release.set()
                        await asyncio.wait_for(task, 1)
                        self.assertEqual(events, [{"type": "tts_done", "response_id": 7}])
                        self.assertEqual(len(output), 2)
                        self.assertTrue(all(chunk.response_id == 7 for chunk in output))
                        self.assertEqual(tts.flush.await_count, 2)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_progress_final_cannot_close_an_already_generated_answer(self):
        response = VoiceResponse(7, "en-IN")
        tts = BufferedTtsSocket()
        output, events = [], []

        async def producer():
            # Both flushes can be sent before the receiver reads either final.
            await response.put_text("Let me check. ", flush=True)
            await response.put_text("Verified answer.")
            await response.text_queue.put(None)

        await asyncio.wait_for(synthesize_response(
            response, FakeSarvamClient(tts), lambda event: self._append(events, event),
            lambda chunk: self._append(output, chunk), lambda _: None, producer,
        ), 1)
        self.assertEqual(len(output), 2)
        self.assertEqual(events, [{"type": "tts_done", "response_id": 7}])
        self.assertEqual(tts.flush.await_count, 2)

    async def test_progress_flush_waits_for_resume_and_cancel_discards_it(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                response = VoiceResponse(7, "en-IN")
                tts = BufferedTtsSocket()
                converted = asyncio.Event()
                output, events = [], []

                async def convert(text):
                    await tts.append_text(text)
                    response.playable.clear()
                    converted.set()

                tts.convert.side_effect = convert

                async def producer():
                    await response.put_text("Let me check. ", flush=True)
                    await response.text_queue.put(None)

                response.task = asyncio.create_task(synthesize_response(
                    response, FakeSarvamClient(tts), lambda event: self._append(events, event),
                    lambda chunk: self._append(output, chunk), lambda _: None, producer,
                ))
                try:
                    await asyncio.wait_for(converted.wait(), 1)
                    tts.flush.assert_not_awaited()
                    if cancel:
                        await response.cancel()
                        self.assertEqual(output, [])
                        self.assertEqual(events, [])
                        tts.flush.assert_not_awaited()
                        self.assertTrue(response.text_queue.empty())
                    else:
                        response.playable.set()
                        await asyncio.wait_for(response.task, 1)
                        self.assertEqual(len(output), 1)
                        self.assertEqual(events, [{"type": "tts_done", "response_id": 7}])
                finally:
                    response.task.cancel()
                    await asyncio.gather(response.task, return_exceptions=True)

    async def synthesize(self, content):
        response = VoiceResponse(response_id=7, language="en-IN")
        tts = FakeTtsSocket()
        sent_json = []

        async def producer():
            for chunk in content:
                await response.put_text(chunk)
            await response.text_queue.put(None)

        await asyncio.wait_for(
            synthesize_response(
                response,
                FakeSarvamClient(tts),
                lambda message: self._append(sent_json, message),
                AsyncMock(),
                lambda _response: None,
                producer,
            ),
            timeout=1,
        )
        return tts, sent_json

    @staticmethod
    async def _append(target, value):
        target.append(value)

    async def test_punctuation_only_tail_is_not_converted_and_response_completes(self):
        tts, sent_json = await self.synthesize(["The answer is 42. ", "...?!  "])

        self.assertEqual([call.args[0] for call in tts.convert.await_args_list], ["The answer is 42."])
        tts.flush.assert_awaited_once()
        self.assertIn({"type": "tts_done", "response_id": 7}, sent_json)

    async def test_unicode_and_numeric_utterances_are_preserved(self):
        tts, _sent_json = await self.synthesize(["ਸਤ ਸ੍ਰੀ ਅਕਾਲ। ", "12345"])

        self.assertEqual(
            [call.args[0] for call in tts.convert.await_args_list],
            ["ਸਤ ਸ੍ਰੀ ਅਕਾਲ।", "12345"],
        )
        tts.flush.assert_awaited_once()

    async def test_phone_synthesis_preserves_raw_mulaw_without_browser_framing(self):
        tts = FakeTtsSocket()
        tts.events = asyncio.Queue()
        audio = b"\xff\x7f\x00\x80" * 40
        tts.events.put_nowait(AudioOutput(data=AudioOutputData(
            content_type="audio/mulaw", audio=base64.b64encode(audio).decode(),
        )))
        tts.events.put_nowait(EventResponse(data=EventResponseData(event_type="final")))
        response = VoiceResponse(7, "hi-IN")

        async def producer():
            await response.put_text("नमस्ते")
            await response.text_queue.put(None)

        output = AsyncMock()
        await synthesize_response(
            response, FakeSarvamClient(tts), AsyncMock(), output, lambda _: None,
            producer, audio_format=PHONE_AUDIO,
        )
        tts.configure.assert_awaited_once_with(
            target_language_code="hi-IN", speaker="shubh",
            output_audio_codec="mulaw", speech_sample_rate=8000,
        )
        chunk = output.await_args.args[0]
        self.assertEqual((chunk.response_id, chunk.audio, chunk.encoding, chunk.sample_rate),
                         (7, audio, "mulaw", 8000))


if __name__ == "__main__":
    unittest.main()
