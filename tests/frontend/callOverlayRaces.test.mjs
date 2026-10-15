import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import { createVoicePlayback, VOICE_PROTOCOL_VERSION } from "../../frontend/src/lib/voicePlayback.mjs";
import { handleVoiceSpeechStart, sendVoiceInput } from "../../frontend/src/lib/voiceInput.mjs";

const sourcePath = process.env.CALL_OVERLAY_SOURCE || new URL("../../frontend/src/components/CallOverlay.jsx", import.meta.url);
const source = fs.readFileSync(sourcePath, "utf8");
const component = source.slice(source.indexOf("export default function CallOverlay"), source.indexOf("  if (!isOpen) return null;"))
  .replace("export default ", "") + "\n return { startCallSession, releaseCallResources, activate() { activeRef.current = true; sessionVersionRef.current += 1; } };\n}";
const pcmFunction = source.slice(source.indexOf("function float32ToPcm16"), source.indexOf("/**"));

function fixture() {
  const states = [], refs = [], sockets = [], contexts = [], sent = [];
  const values = [];
  let uuid = 0;
  class FakeSocket {
    static OPEN = 1;
    constructor() { this.readyState = 0; this.bufferedAmount = 0; sockets.push(this); }
    send(value) { sent.push(value); }
    close() { this.readyState = 3; }
  }
  class FakeContext {
    constructor() { this.sampleRate = 48000; this.currentTime = 0; this.state = "running"; this.destination = {}; contexts.push(this); }
    createMediaStreamSource() { return { connect() {} }; }
    createGain() { return { gain: {}, connect() {} }; }
    createScriptProcessor() { this.processor = { connect() {}, disconnect() {} }; return this.processor; }
    createAnalyser() { return { connect() {} }; }
    createBufferSource() { return { connect() {}, disconnect() {}, start() {}, stop() {} }; }
    decodeAudioData() { return Promise.resolve({ duration: 1 }); }
    resume() { this.state = "running"; return Promise.resolve(); }
    suspend() { this.state = "suspended"; return Promise.resolve(); }
    close() { this.state = "closed"; return Promise.resolve(); }
  }
  const sandbox = {
    useRef(value) { const ref = { current: value }; refs.push(ref); return ref; },
    useState(value) { const i = values.push(value) - 1; return [value, (next) => { values[i] = typeof next === "function" ? next(values[i]) : next; if (i === 0) states.push(values[i]); }]; },
    useEffect() {}, useCallback(fn) { return fn; },
    createVoicePlayback, VOICE_PROTOCOL_VERSION, handleVoiceSpeechStart, sendVoiceInput,
    navigator: { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } },
    crypto: { randomUUID: () => String(++uuid) },
    window: { AudioContext: FakeContext }, WebSocket: FakeSocket,
    API_URL: "http://localhost:8000",
    setInterval, clearInterval, setTimeout, clearTimeout, ArrayBuffer, DataView, Uint8Array, Float32Array,
  };
  vm.createContext(sandbox);
  vm.runInContext(pcmFunction + component + "\n globalThis.overlay = CallOverlay({ isOpen: true, onClose() {} });", sandbox);
  sandbox.overlay.activate();
  return { sandbox, values, states, sockets, contexts, sent };
}

async function connected() {
  const result = fixture();
  await result.sandbox.overlay.startCallSession();
  result.ws = result.sockets[0];
  result.ws.readyState = 1;
  result.ws.onopen();
  result.event = (message) => result.ws.onmessage({ data: JSON.stringify(message) });
  result.event({ type: "voice_ready", protocol_version: 2, interruption_enabled: true });
  return result;
}

test("empty idle VAD resolution returns the overlay to listening", async () => {
  const result = await connected();
  result.event({ type: "vad_speech_start", utterance_id: 1 });
  result.event({ type: "vad_speech_end", utterance_id: 1 });
  assert.equal(result.values[0], "processing");
  result.event({ type: "utterance_resolved", utterance_id: 1, response_id: null, state: "listening" });
  assert.equal(result.values[0], "listening");
  result.sandbox.overlay.releaseCallResources();
});

function messages(result) {
  return JSON.parse(JSON.stringify(result.values[2].map(({ role, text }) => [role, text])));
}

test("response cancellation clears interruption state before playback reports idle", async () => {
  const result = await connected();
  result.event({ type: "response_started", response_id: 1 });
  result.event({ type: "transcript", response_id: 1, text: "Hostel fees?" });
  result.event({ type: "interruption_pending", response_id: 1, utterance_id: 1 });
  result.event({ type: "response_cancelled", response_id: 1, text: "Stop checking." });
  assert.equal(result.values[0], "listening");
  assert.deepEqual(messages(result), [["user", "Hostel fees?"], ["user", "Stop checking."]]);
  result.sandbox.overlay.releaseCallResources();
});

test("empty-final resolution restores pending lookup or active answer state", async () => {
  const pending = await connected();
  pending.event({ type: "response_started", response_id: 1 });
  pending.event({ type: "transcript", response_id: 1, text: "Hostel fees?" });
  pending.event({ type: "vad_speech_start", utterance_id: 1 });
  pending.event({ type: "vad_speech_end", utterance_id: 1 });
  pending.event({ type: "utterance_resolved", utterance_id: 1, response_id: 1, state: "thinking" });
  assert.equal(pending.values[0], "thinking");
  pending.event({ type: "agent_token", response_id: 1, content: "The hostel fee is 100." });
  pending.event({ type: "agent_done", response_id: 1, full_content: "The hostel fee is 100." });
  assert.deepEqual(messages(pending), [["user", "Hostel fees?"], ["assistant", "The hostel fee is 100."]]);
  pending.sandbox.overlay.releaseCallResources();

  const answer = await connected();
  answer.event({ type: "response_started", response_id: 1 });
  answer.event({ type: "transcript", response_id: 1, text: "Hostel fees?" });
  const audio = new ArrayBuffer(9);
  const header = new DataView(audio);
  header.setUint8(0, 2);
  header.setUint32(1, 1, false);
  answer.ws.onmessage({ data: audio });
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(answer.values[0], "speaking");
  answer.event({ type: "vad_speech_start", utterance_id: 1 });
  answer.event({ type: "vad_speech_end", utterance_id: 1 });
  answer.event({ type: "utterance_resolved", utterance_id: 1, response_id: 1, state: "speaking" });
  assert.equal(answer.values[0], "speaking");
  answer.sandbox.overlay.releaseCallResources();
});

test("stale utterance and response resolutions cannot replace newer state", async () => {
  const result = await connected();
  result.event({ type: "vad_speech_start", utterance_id: 2 });
  result.event({ type: "vad_speech_end", utterance_id: 2 });
  result.event({ type: "utterance_resolved", utterance_id: 1, response_id: null, state: "listening" });
  assert.equal(result.values[0], "processing");
  result.event({ type: "response_started", response_id: 3 });
  result.event({ type: "utterance_resolved", utterance_id: 2, response_id: 2, state: "listening" });
  assert.equal(result.values[0], "processing");
  result.sandbox.overlay.releaseCallResources();
});

test("a late answer placeholder moves after a status reply while spoken progress stays in place", async () => {
  const result = await connected();
  result.event({ type: "response_started", response_id: 1 });
  result.event({ type: "transcript", response_id: 1, text: "Hostel fees?" });
  result.event({ type: "agent_progress", response_id: 1, content: "I'll check." });
  result.event({ type: "status_reply", response_id: 1, utterance_id: 1, text: "How much time?", reply: "I'm still checking." });
  result.event({ type: "agent_token", response_id: 1, content: "The hostel fee is 100." });
  result.event({ type: "agent_done", response_id: 1, full_content: "The hostel fee is 100." });
  assert.deepEqual(messages(result), [
    ["user", "Hostel fees?"],
    ["assistant", "I'll check."],
    ["user", "How much time?"],
    ["assistant", "I'm still checking."],
    ["assistant", "The hostel fee is 100."],
  ]);
  result.sandbox.overlay.releaseCallResources();
});

test("a status reply before agent progress leaves the later answer in chronological order", async () => {
  const result = await connected();
  result.event({ type: "response_started", response_id: 1 });
  result.event({ type: "transcript", response_id: 1, text: "Hostel fees?" });
  result.event({ type: "status_reply", response_id: 1, utterance_id: 1, text: "How much time?", reply: "I'm still checking." });
  result.event({ type: "agent_token", response_id: 1, content: "The hostel fee is 100." });
  result.event({ type: "agent_done", response_id: 1, full_content: "The hostel fee is 100." });
  assert.deepEqual(messages(result), [
    ["user", "Hostel fees?"],
    ["user", "How much time?"],
    ["assistant", "I'm still checking."],
    ["assistant", "The hostel fee is 100."],
  ]);
  result.sandbox.overlay.releaseCallResources();
});

test("an acknowledgment moves the empty answer placeholder after the acknowledged utterance", async () => {
  const result = await connected();
  result.event({ type: "response_started", response_id: 1 });
  result.event({ type: "transcript", response_id: 1, text: "Hostel fees?" });
  result.event({ type: "acknowledgment", response_id: 1, utterance_id: 1, text: "Okay." });
  result.event({ type: "agent_token", response_id: 1, content: "The hostel fee is 100." });
  result.event({ type: "agent_done", response_id: 1, full_content: "The hostel fee is 100." });
  assert.deepEqual(messages(result), [
    ["user", "Hostel fees?"],
    ["user", "Okay."],
    ["assistant", "The hostel fee is 100."],
  ]);
  result.sandbox.overlay.releaseCallResources();
});
