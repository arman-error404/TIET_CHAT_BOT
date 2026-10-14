import test from "node:test";
import assert from "node:assert/strict";
import { createVoicePlayback } from "../../frontend/src/lib/voicePlayback.mjs";
import { handleVoiceSpeechStart, MAX_VOICE_UPLOAD_BYTES, sendVoiceInput } from "../../frontend/src/lib/voiceInput.mjs";

function packet(id) {
  const data = new ArrayBuffer(9);
  const header = new DataView(data);
  header.setUint8(0, 2);
  header.setUint32(1, id, false);
  return data;
}

function fixture() {
  const sources = [], events = [], states = [];
  const context = {
    currentTime: 0,
    state: "running",
    destination: {},
    createAnalyser: () => ({ connect() {} }),
    async decodeAudioData() { return { duration: 1 }; },
    async resume() { this.state = "running"; },
    async suspend() { this.state = "suspended"; },
    async close() { this.state = "closed"; },
    createBufferSource() {
      const source = { connect() {}, disconnect() {}, start() {}, stop() { this.stopped = true; } };
      sources.push(source);
      return source;
    },
  };
  const playback = createVoicePlayback({
    createContext: () => context,
    notify: (...event) => events.push(event),
    onState: (state) => states.push(state),
    onAnalyser() {},
    onError(error) { throw error; },
  });
  return { playback, sources, events, states };
}

test("VAD followed by an empty transcript preserves the still-owned answer", async () => {
  const { playback, sources, events, states } = fixture();
  playback.begin(1);
  await playback.enqueue(packet(1));
  handleVoiceSpeechStart(playback, false, (state) => states.push(state));
  assert.equal(states.at(-1), "listening");
  assert.equal(playback.accepts(1), true);
  assert.equal(sources[0].stopped, undefined);
  // Recognition returns empty: the server keeps response 1 and sends its remainder.
  await playback.enqueue(packet(1));
  playback.done(1);
  assert.equal(sources.length, 2);
  assert.equal(events.some(([type]) => type === "playback_done"), false);
  sources.forEach((source) => source.onended());
  assert.deepEqual(events.at(-1), ["playback_done", 1]);
});

test("server cancellation still stops the answer and rejects stale audio after VAD", async () => {
  const { playback, sources } = fixture();
  playback.begin(1);
  await playback.enqueue(packet(1));
  handleVoiceSpeechStart(playback, false, () => {});
  // The response_cancelled message remains the permanent discard authority.
  playback.cancel(1);
  await playback.enqueue(packet(1));
  assert.equal(sources[0].stopped, true);
  assert.equal(sources.length, 1);
  assert.equal(playback.accepts(1), false);
});

test("bounded microphone upload fails explicitly before adding obsolete audio", () => {
  const sent = [];
  const websocket = {
    readyState: 1,
    bufferedAmount: 0,
    send(audio) {
      sent.push(audio);
      this.bufferedAmount += audio.byteLength;
    },
  };
  const frame = new Uint8Array(4096);
  while (websocket.bufferedAmount + frame.byteLength <= MAX_VOICE_UPLOAD_BYTES) {
    assert.equal(sendVoiceInput(websocket, frame), true);
  }
  const accepted = sent.length;
  assert.throws(() => sendVoiceInput(websocket, frame), /too slow for a live call/);
  assert.equal(sent.length, accepted);
  assert.equal(websocket.bufferedAmount, MAX_VOICE_UPLOAD_BYTES);
});

test("microphone upload respects queued bytes and does not send after disconnection", () => {
  const sent = [];
  const websocket = { readyState: 1, bufferedAmount: MAX_VOICE_UPLOAD_BYTES - 2, send: (audio) => sent.push(audio) };
  assert.equal(sendVoiceInput(websocket, new Uint8Array(2)), true);
  assert.throws(() => sendVoiceInput(websocket, new Uint8Array(3)), /reconnect/);
  websocket.readyState = 3;
  assert.equal(sendVoiceInput(websocket, new Uint8Array(3)), false);
  assert.equal(sent.length, 1);
});
