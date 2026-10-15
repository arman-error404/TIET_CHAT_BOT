// At 16kHz mono PCM16, this retains at most about two seconds of microphone audio.
export const MAX_VOICE_UPLOAD_BYTES = 64 * 1024;

export function sendVoiceInput(websocket, audio) {
  if (websocket.readyState !== 1) return false;
  if (websocket.bufferedAmount + audio.byteLength > MAX_VOICE_UPLOAD_BYTES) {
    throw new Error("Your connection is too slow for a live call. Please reconnect.");
  }
  websocket.send(audio);
  return true;
}

export function handleVoiceSpeechStart(playback, interruptionEnabled, onState) {
  // VAD can be noise or an empty transcript. Only the server can discard a response.
  if (!interruptionEnabled || !playback.playing) onState("listening");
}
