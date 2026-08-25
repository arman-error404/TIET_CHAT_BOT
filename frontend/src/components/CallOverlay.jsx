"use client";

import { useRef, useState, useCallback, useEffect } from "react";
import { motion, AnimatePresence } from "framer-motion";

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

/**
 * CallOverlay — Full-screen hands-free voice call with Scout.
 *
 * Features:
 * 1. Multilingual matching (STT language detection passed through to TTS and agent).
 * 2. 30-second inactivity check-in prompt if user is silent.
 * 3. Persistent, scrollable transcription history viewable throughout the call.
 */
export default function CallOverlay({ isOpen, onClose }) {
  const [callState, setCallState] = useState("connecting");
  const [connectionError, setConnectionError] = useState("");
  // "connecting" | "listening" | "processing" | "thinking" | "speaking"

  const [callMessages, setCallMessages] = useState([]);
  const [callDuration, setCallDuration] = useState(0);
  const wsRef = useRef(null);                     // WebSocket connection
  const audioCtxRef = useRef(null);               // AudioContext for mic capture
  const processorRef = useRef(null);              // ScriptProcessor for raw PCM
  const micStreamRef = useRef(null);              // Mic stream
  const activeRef = useRef(false);
  const threadIdRef = useRef(crypto.randomUUID());
  const durationTimerRef = useRef(null);
  const inactivityTimerRef = useRef(null);
  const detectedLanguageRef = useRef("en-IN");
  const messagesEndRef = useRef(null);

  // Audio playback queue (sequential decoded audio buffers, gapless playback via Web Audio API)
  const audioPlaybackQueue = useRef([]);
  const isPlayingAudioRef = useRef(false);
  const playbackSourceRef = useRef(null);         // Current AudioBufferSourceNode
  const playbackSourcesRef = useRef(new Set());  // All scheduled sources
  const playbackGenerationRef = useRef(0);        // Invalidates old finish timers
  const playbackStartTimeRef = useRef(0);          // When current playback started (context time)
  const playbackCtxRef = useRef(null);              // Shared AudioContext for playback


  // Auto-scroll transcript container to bottom
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [callMessages, callState]);

  // ── Call Duration Timer ──
  useEffect(() => {
    if (isOpen) {
      setCallDuration(0);
      setCallMessages([]);
      setConnectionError("");
      detectedLanguageRef.current = "en-IN";
      durationTimerRef.current = setInterval(() => {
        setCallDuration((d) => d + 1);
      }, 1000);
    } else {
      clearInterval(durationTimerRef.current);
      clearTimeout(inactivityTimerRef.current);
    }
    return () => {
      clearInterval(durationTimerRef.current);
      clearTimeout(inactivityTimerRef.current);
    };
  }, [isOpen]);

  const formatDuration = (s) => {
    const m = Math.floor(s / 60);
    const sec = s % 60;
    return `${m.toString().padStart(2, "0")}:${sec.toString().padStart(2, "0")}`;
  };


// ── 30-Second Inactivity Check-in Prompt ──
  const handleInactivityPrompt = useCallback(async () => {
    if (!activeRef.current || !wsRef.current) return;

    const currentLang = detectedLanguageRef.current || "en-IN";
    const checkInText = currentLang.startsWith("hi")
      ? "मैं अभी भी आपकी बात सुन रहा हूँ! थापर यूनिवर्सिटी के बारे में आपका कोई भी सवाल है, तो आप पूछ सकते हैं।"
      : "I'm still here on call! Feel free to ask any question about admissions, fees, hostel, or campus life at TIET.";

    const msgId = crypto.randomUUID();
    setCallMessages((prev) => [
      ...prev,
      { id: msgId, role: "assistant", text: checkInText },
    ]);

    setCallState("speaking");

    // Use the same TTS helper as agent responses
    sendTextToBackendTTS(checkInText, currentLang);
  }, []);  

  // ── Convert Float32 PCM to 16-bit PCM bytes ──
function float32ToPcm16(float32Array) {
  const len = float32Array.length;
  const buffer = new ArrayBuffer(len * 2);
  const view = new DataView(buffer);
  for (let i = 0; i < len; i++) {
    const s = Math.max(-1, Math.min(1, float32Array[i]));
    view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Uint8Array(buffer);
}

// ── Send text to backend TTS over WebSocket ──
const sendTextToBackendTTS = useCallback((text, lang) => {
  if (!wsRef.current) return;
  wsRef.current.send(JSON.stringify({
    type: "tts",
    text: text,
    language_code: lang || "en-IN",
  }));
}, []);

// ── Start raw PCM audio capture → WebSocket ──
function startAudioCapture(stream, ws) {
  // Use default AudioContext sample rate (browser picks its native rate).
  // We'll resample to 16 kHz ourselves rather than trusting the hint.
  const audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  audioCtxRef.current = audioCtx;
  const inputSampleRate = audioCtx.sampleRate;
  const targetSampleRate = 16000;
  const resampleRatio = targetSampleRate / inputSampleRate;

  const source = audioCtx.createMediaStreamSource(stream);
  const gainNode = audioCtx.createGain();
  gainNode.gain.value = 1;
  source.connect(gainNode);

  // ScriptProcessor is deprecated but still widely supported
  // AudioWorklet is the modern alternative if you want lower latency
  const bufferSize = 4096;
  const processor = audioCtx.createScriptProcessor(bufferSize, 1, 1);
  processorRef.current = processor;

  // Accumulate samples for resampling (linear interpolation)
  let accumBuffer = [];

  processor.onaudioprocess = (e) => {
    if (ws.readyState !== WebSocket.OPEN) return;

    const inputData = e.inputBuffer.getChannelData(0);
    accumBuffer.push(...inputData);

    // Resample accumulated samples to 16 kHz using linear interpolation
    const totalSamples = accumBuffer.length;
    const outputLen = Math.floor(totalSamples * resampleRatio);
    if (outputLen < 1) return; // not enough samples yet

    const output = new Float32Array(outputLen);
    for (let i = 0; i < outputLen; i++) {
      const srcIdx = i / resampleRatio;
      const idxLow = Math.floor(srcIdx);
      const frac = srcIdx - idxLow;
      if (idxLow + 1 < totalSamples) {
        output[i] = accumBuffer[idxLow] + frac * (accumBuffer[idxLow + 1] - accumBuffer[idxLow]);
      } else {
        output[i] = accumBuffer[idxLow] || 0;
      }
    }

    // Keep any leftover samples for next callback
    const consumed = Math.floor(outputLen / resampleRatio);
    accumBuffer = accumBuffer.slice(consumed);

    const pcm16Bytes = float32ToPcm16(output);
    ws.send(pcm16Bytes);
  };

  gainNode.connect(processor);
  processor.connect(audioCtx.destination);
}

// ── Audio playback queue (gapless via Web Audio API) ──
function playAudioChunk(arrayBuffer) {
  // Push raw bytes into queue (decoding happens during playback to avoid decode contention)
  audioPlaybackQueue.current.push(arrayBuffer);
  if (!isPlayingAudioRef.current) {
    dequeueAndPlay();
  }
}

  async function dequeueAndPlay() {
  if (audioPlaybackQueue.current.length === 0) {
    isPlayingAudioRef.current = false;
    return;
  }

  isPlayingAudioRef.current = true;
  setCallState("speaking");
  const playbackGeneration = playbackGenerationRef.current;

  // Lazily create a shared AudioContext for playback output
  if (!playbackCtxRef.current) {
    playbackCtxRef.current = new (window.AudioContext || window.webkitAudioContext)();
    playbackStartTimeRef.current = playbackCtxRef.current.currentTime;
  }
  const ctx = playbackCtxRef.current;

  // Draining all queued buffers in one batch to avoid gaps
  const buffers = [];
  while (audioPlaybackQueue.current.length > 0) {
    const raw = audioPlaybackQueue.current.shift();
    try {
      const decoded = await ctx.decodeAudioData(raw.slice(0));
      buffers.push(decoded);
    } catch (e) {
      console.warn("[Playback] Failed to decode audio chunk:", e);
    }
  }

  // Schedule all decoded buffers sequentially without gaps
  let scheduleTime = ctx.currentTime;
  // If a source is currently playing, start after it finishes
  if (playbackSourceRef.current) {
    scheduleTime = Math.max(scheduleTime, playbackStartTimeRef.current);
  }

  for (const buffer of buffers) {
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(ctx.destination);
    playbackSourcesRef.current.add(source);
    source.onended = () => playbackSourcesRef.current.delete(source);
    source.start(scheduleTime);
    scheduleTime += buffer.duration;
    playbackSourceRef.current = source;
    playbackStartTimeRef.current = scheduleTime;
  }

  // Important: update state when the *last* chunk finishes
  const lastBuffer = buffers[buffers.length - 1];
  if (lastBuffer) {
    const finishTime = (scheduleTime - ctx.currentTime) * 1000;
    setTimeout(() => {
      if (playbackGeneration !== playbackGenerationRef.current) return;
      playbackSourceRef.current = null;
      // Check if more chunks arrived while we were playing
      if (audioPlaybackQueue.current.length > 0) {
        dequeueAndPlay();
      } else {
        isPlayingAudioRef.current = false;
      }
    }, finishTime + 50);
  } else {
    // No valid buffers decoded — try again
    isPlayingAudioRef.current = false;
    if (audioPlaybackQueue.current.length > 0) {
      dequeueAndPlay();
    }
  }
}

// Stop speech immediately when the user starts talking and discard buffered audio.
function stopPlaybackForBargeIn() {
  playbackGenerationRef.current += 1;
  audioPlaybackQueue.current.length = 0;
  for (const source of playbackSourcesRef.current) {
    try { source.stop(); } catch (_) {}
    try { source.disconnect(); } catch (_) {}
  }
  playbackSourcesRef.current.clear();
  playbackSourceRef.current = null;
  playbackStartTimeRef.current = 0;
  isPlayingAudioRef.current = false;
}

// ── Start WebSocket Call (replaces old startListening) ──
const startCallSession = useCallback(async () => {
  if (!activeRef.current) return;

  setCallState("connecting");

  // 1. Get mic stream for raw PCM capture
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        sampleRate: 16000,
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
      },
    });
    micStreamRef.current = stream;

    // 2. Open WebSocket
    const wsUrl = API_URL.replace(/^http/, "ws") + "/api/voice/ws";
    const ws = new WebSocket(wsUrl);
    wsRef.current = ws;
    ws.binaryType = "arraybuffer";

    // Send partial transcript updates to state
    let assistantMsgId = null;

    ws.onopen = () => {
      setCallState("connecting");
      ws.send(JSON.stringify({ type: "start_call" }));
      startAudioCapture(stream, ws);
    };

    ws.onmessage = (event) => {
      if (event.data instanceof ArrayBuffer) {
        // Binary audio chunk from TTS — play it
        playAudioChunk(event.data);
      } else {
        // JSON event
        try {
          const msg = JSON.parse(event.data);
          switch (msg.type) {
            case "voice_ready":
              setCallState("listening");
              break;

            case "voice_error":
              console.error("Voice service error:", msg.message);
              setConnectionError(msg.message || "Unable to connect to the voice service.");
              setCallState("error");
              activeRef.current = false;
              clearTimeout(inactivityTimerRef.current);
              if (micStreamRef.current) {
                micStreamRef.current.getTracks().forEach((track) => track.stop());
                micStreamRef.current = null;
              }
              break;

            case "partial_transcript":
              // Optionally show partial transcript in UI
              break;

            case "transcript":
              // Final transcript — add user message
              // Also store detected language for TTS
              if (msg.language_code) {
                detectedLanguageRef.current = msg.language_code;
              }
              const userMsgId = crypto.randomUUID();
              setCallMessages((prev) => [
                ...prev,
                { id: userMsgId, role: "user", text: msg.text },
              ]);
              // Create placeholder for assistant
              assistantMsgId = crypto.randomUUID();
              setCallMessages((prev) => [
                ...prev,
                { id: assistantMsgId, role: "assistant", text: "" },
              ]);
              setCallState("thinking");
              break;

            case "vad_speech_start":
              stopPlaybackForBargeIn();
              setCallState("listening");
              break;

            case "vad_speech_end":
            case "speech_end":
              // Sarvam detected end of speech and is preparing the final transcript
              setCallState("processing");
              break;
          }
        } catch (e) {
          // ignore parse errors
        }
      }
    };

    ws.onclose = () => {
      if (activeRef.current) {
        handleEndCall();
      }
    };

    ws.onerror = (err) => {
      console.error("WebSocket error:", err);
      handleEndCall();
    };

    // Set 60s total inactivity timeout (simpler than the old 30s prompt)
    clearTimeout(inactivityTimerRef.current);
    inactivityTimerRef.current = setTimeout(() => {
      if (activeRef.current) {
        handleInactivityPrompt();
      }
    }, 60000);

  } catch (err) {
    console.error("Mic access error:", err);
    handleEndCall();
  }
}, [handleInactivityPrompt]);
  // ── Initiate Call Session ──
  useEffect(() => {
    if (isOpen) {
      activeRef.current = true;
      threadIdRef.current = crypto.randomUUID();
      setTimeout(() => startCallSession(), 600);
    }
    return () => {
      activeRef.current = false;
      clearTimeout(inactivityTimerRef.current);
    };
  }, [isOpen, startCallSession]);

  // ── Terminate Call Session ──
  const handleEndCall = useCallback(() => {
    activeRef.current = false;
    setCallState("connecting");
    clearTimeout(inactivityTimerRef.current);

    // Close WebSocket
    if (wsRef.current) {
      wsRef.current.send(JSON.stringify({ type: "end_call" }));
      wsRef.current.close();
      wsRef.current = null;
    }

    // Stop mic
    if (micStreamRef.current) {
      micStreamRef.current.getTracks().forEach((t) => t.stop());
      micStreamRef.current = null;
    }

    // Stop audio playback & clear queue
    stopPlaybackForBargeIn();

    // Close Playback AudioContext (separate from mic capture context)
    if (playbackCtxRef.current) {
      playbackCtxRef.current.close();
      playbackCtxRef.current = null;
    }

    // Close AudioContext
    if (audioCtxRef.current) {
      audioCtxRef.current.close();
      audioCtxRef.current = null;
    }

    onClose();
  }, [onClose]);

  if (!isOpen) return null;

  return (
    <AnimatePresence>
      <motion.div
        className="call-overlay"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        transition={{ duration: 0.3 }}
      >
        <div className="call-screen">
          {/* Top Bar */}
          <div className="call-top-bar">
            <span className="call-duration">{formatDuration(callDuration)}</span>
            <span className="call-encrypted">🔒 Live Audio Call</span>
          </div>

          {/* Avatar Header */}
          <div className="call-header-center">
            <motion.div
              className="call-avatar"
              animate={
                callState === "speaking"
                  ? { scale: [1, 1.08, 1], boxShadow: ["0 0 0px #e67e22", "0 0 35px #e67e22", "0 0 0px #e67e22"] }
                  : callState === "listening"
                    ? { scale: [1, 1.04, 1], boxShadow: ["0 0 0px #27ae60", "0 0 25px #27ae60", "0 0 0px #27ae60"] }
                    : {}
              }
              transition={{ duration: 1.5, repeat: Infinity, ease: "easeInOut" }}
            >
              🎓
            </motion.div>

            <h2 className="call-name">Scout</h2>
            <p className="call-subtitle">TIET College Assistant</p>

            {/* Current Dynamic Status */}
            <div className="call-status-text">
              {callState === "connecting" && "Connecting..."}
              {callState === "error" && `❌ ${connectionError}`}
              {callState === "listening" && "🎤 Listening... speak freely"}
              {callState === "processing" && "⏳ Transcribing audio..."}
              {callState === "thinking" && "💭 Scout is thinking..."}
              {callState === "speaking" && "🔊 Speaking response..."}
            </div>
          </div>

          {/* Scrollable Conversation History (Kept visible all through call) */}
          <div className="call-conversation-list">
            {callMessages.length === 0 ? (
              <div className="call-history-empty">
                <p>Start speaking naturally. Your transcript and Scout&apos;s responses will stay here throughout the call.</p>
              </div>
            ) : (
              callMessages.map((msg) => (
                <motion.div
                  key={msg.id}
                  className={`call-msg-bubble ${msg.role}`}
                  initial={{ opacity: 0, y: 10 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ duration: 0.3 }}
                >
                  <span className="call-msg-label">
                    {msg.role === "user" ? "You" : "Scout"}
                  </span>
                  <p>{msg.text || "..."}</p>
                </motion.div>
              ))
            )}
            <div ref={messagesEndRef} />
          </div>

          {/* End Call Button */}
          <div className="call-bottom-action">
            <motion.button
              className="call-end-btn"
              onClick={handleEndCall}
              whileHover={{ scale: 1.06 }}
              whileTap={{ scale: 0.94 }}
            >
              <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                <path d="M10.68 13.31a16 16 0 0 0 3.41 2.6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7 2 2 0 0 1 1.72 2v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91" />
                <line x1="23" y1="1" x2="1" y2="23" />
              </svg>
            </motion.button>
            <span className="call-end-label">End Call</span>
          </div>
        </div>
      </motion.div>
    </AnimatePresence>
  );
}
