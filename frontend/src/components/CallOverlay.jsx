"use client";

import { useRef, useState, useCallback, useEffect } from "react";
import { motion, AnimatePresence } from "framer-motion";
import VoiceOrb from "./VoiceOrb";
import { createVoicePlayback, VOICE_PROTOCOL_VERSION } from "../lib/voicePlayback.mjs";
import { handleVoiceSpeechStart, sendVoiceInput } from "../lib/voiceInput.mjs";

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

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


/**
 * CallOverlay - Full-screen hands-free voice call with Scout.
 *
 * Features:
 * 1. Multilingual matching (STT language detection passed through to TTS and agent).
 * 2. Backend check-ins after 60 seconds of actual call inactivity.
 * 3. Persistent, scrollable transcription history viewable throughout the call.
 */
export default function CallOverlay({ isOpen, onClose, retrievalProvider = "decisions" }) {
  const onCloseRef = useRef(onClose);
  useEffect(() => { onCloseRef.current = onClose; }, [onClose]);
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
  const messagesContainerRef = useRef(null);
  const endButtonRef = useRef(null);
  const callOverlayRef = useRef(null);

  const playbackRef = useRef(null);
  const playbackAnalyserRef = useRef(null);
  const sessionVersionRef = useRef(0);

  // Auto-scroll transcript container to bottom
  useEffect(() => {
    const container = messagesContainerRef.current;
    container?.scrollTo({ top: container.scrollHeight, behavior: "smooth" });
  }, [callMessages, callState]);

  // ── Call Duration Timer ──
  useEffect(() => {
    if (isOpen) {
      setCallDuration(0);
      setCallMessages([]);
      setConnectionError("");
      durationTimerRef.current = setInterval(() => {
        setCallDuration((d) => d + 1);
      }, 1000);
    } else {
      clearInterval(durationTimerRef.current);
    }
    return () => {
      clearInterval(durationTimerRef.current);
    };
  }, [isOpen]);

  const formatDuration = (s) => {
    const m = Math.floor(s / 60);
    const sec = s % 60;
    return `${m.toString().padStart(2, "0")}:${sec.toString().padStart(2, "0")}`;
  };


// ── Start raw PCM audio capture → WebSocket ──
const startAudioCapture = useCallback((stream, ws, onError) => {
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
    try { sendVoiceInput(ws, pcm16Bytes); } catch (error) { onError(error); }
  };

  gainNode.connect(processor);
  processor.connect(audioCtx.destination);
}, []);

  // Tear down every resource on end, errors, external close, or unmount.
  const releaseCallResources = useCallback(() => {
    activeRef.current = false;
    sessionVersionRef.current += 1;
    clearInterval(durationTimerRef.current);
    const ws = wsRef.current;
    wsRef.current = null;
    if (ws) {
      ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "end_call" }));
      }
      ws.close();
    }
    processorRef.current?.disconnect();
    if (processorRef.current) processorRef.current.onaudioprocess = null;
    processorRef.current = null;
    micStreamRef.current?.getTracks().forEach((track) => track.stop());
    micStreamRef.current = null;
    playbackRef.current?.dispose();
    playbackRef.current = null;
    if (audioCtxRef.current) audioCtxRef.current.close().catch(() => {});
    audioCtxRef.current = null;
  }, []);

  const handleEndCall = useCallback(() => {
    releaseCallResources();
    setCallState("connecting");
    onCloseRef.current();
  }, [releaseCallResources]);

  const startCallSession = useCallback(async () => {
    if (!activeRef.current) return;
    const sessionVersion = sessionVersionRef.current;
    const isCurrentSession = () => activeRef.current && sessionVersionRef.current === sessionVersion;
    const failCall = (message) => {
      if (!isCurrentSession()) return;
      releaseCallResources();
      setConnectionError(message || "Unable to connect to the voice service.");
      setCallState("error");
    };
    setCallState("connecting");

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { sampleRate: 16000, channelCount: 1, echoCancellation: true, noiseSuppression: true },
      });
      if (!isCurrentSession()) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      micStreamRef.current = stream;
      const ws = new WebSocket(API_URL.replace(/^http/, "ws") +
        `/api/voice/ws?retrieval_provider=${encodeURIComponent(retrievalProvider)}`);
      wsRef.current = ws;
      ws.binaryType = "arraybuffer";
      let ready = false;
      let interruptionEnabled = false;
      let userSpeaking = false;
      let decisionPending = false;
      let utteranceId = 0;
      let assistantMsgId = null;
      const playback = createVoicePlayback({
        createContext: () => new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 22050 }),
        notify: (type, responseId, currentUtteranceId) => {
          if (isCurrentSession() && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type, response_id: responseId, utterance_id: currentUtteranceId }));
          }
        },
        onState: (state) => {
          if (!isCurrentSession()) return;
          if (state === "speaking" && (userSpeaking || decisionPending)) return;
          setCallState(decisionPending ? "processing" : state);
        },
        onAnalyser: (analyser) => {
          if (isCurrentSession() || analyser === null) playbackAnalyserRef.current = analyser;
        },
        onError: (error) => failCall(error.message),
      });
      playbackRef.current = playback;
      const appendUser = (text) => {
        setCallMessages((messages) => [...messages, { id: crypto.randomUUID(), role: "user", text }]);
      };
      const clearEmptyAssistant = () => {
        const ownedMessageId = assistantMsgId;
        if (ownedMessageId) {
          setCallMessages((messages) => messages.filter((message) => message.id !== ownedMessageId || message.text));
        }
        assistantMsgId = null;
      };
      const moveEmptyAssistantToEnd = () => {
        const ownedMessageId = assistantMsgId;
        if (!ownedMessageId) return;
        setCallMessages((messages) => {
          const index = messages.findIndex((message) => message.id === ownedMessageId);
          if (index < 0 || messages[index].text) return messages;
          const next = messages.slice();
          const [placeholder] = next.splice(index, 1);
          next.push(placeholder);
          return next;
        });
      };
      const acceptsUtterance = (msg) => {
        if (!playback.accepts(msg.response_id)) return false;
        if (Number.isInteger(msg.utterance_id) && msg.utterance_id < utteranceId) return false;
        if (Number.isInteger(msg.utterance_id)) utteranceId = msg.utterance_id;
        return true;
      };

      ws.onopen = () => {
        if (!isCurrentSession()) return;
        ws.send(JSON.stringify({ type: "start_call", protocol_version: VOICE_PROTOCOL_VERSION, thread_id: threadIdRef.current }));
        try { startAudioCapture(stream, ws, (error) => failCall(error.message)); } catch (error) { failCall(error.message); }
      };
      ws.onmessage = (event) => {
        if (!isCurrentSession()) return;
        if (event.data instanceof ArrayBuffer) {
          if (!ready) {
            failCall("The voice service sent audio before connecting. Please reload and try again.");
            return;
          }
          playback.enqueue(event.data);
          return;
        }
        let msg;
        try { msg = JSON.parse(event.data); } catch { return; }
        switch (msg.type) {
          case "voice_ready":
            if (msg.protocol_version !== VOICE_PROTOCOL_VERSION) {
              failCall("The voice service needs an update. Please reload and try again.");
              break;
            }
            ready = true;
            interruptionEnabled = msg.interruption_enabled === true;
            setCallState("listening");
            break;
          case "voice_error":
            failCall(msg.message);
            break;
          case "response_started":
            if (!playback.begin(msg.response_id)) break;
            assistantMsgId = null;
            decisionPending = false;
            break;
          case "response_cancelled":
            if (!playback.accepts(msg.response_id)) break;
            // cancel() emits a playback state synchronously, so clear the pending
            // decision first or its onState callback will leave the UI processing.
            decisionPending = false;
            userSpeaking = false;
            if (!playback.cancel(msg.response_id)) break;
            clearEmptyAssistant();
            if (msg.text) appendUser(msg.text);
            break;
          case "transcript":
            if (!playback.accepts(msg.response_id)) break;
            userSpeaking = false;
            decisionPending = false;
            appendUser(msg.text);
            assistantMsgId = crypto.randomUUID();
            {
              const ownedMessageId = assistantMsgId;
              setCallMessages((messages) => [...messages, { id: ownedMessageId, role: "assistant", text: "" }]);
            }
            setCallState("thinking");
            break;
          case "acknowledgment":
            if (!acceptsUtterance(msg)) break;
            userSpeaking = false;
            decisionPending = false;
            appendUser(msg.text);
            moveEmptyAssistantToEnd();
            setCallState(playback.playing ? "speaking" : "listening");
            break;
          case "status_reply":
            if (!acceptsUtterance(msg)) break;
            userSpeaking = false;
            decisionPending = false;
            appendUser(msg.text);
            if (msg.reply) setCallMessages((messages) => [...messages, {
              id: crypto.randomUUID(), role: "assistant", text: msg.reply,
            }]);
            moveEmptyAssistantToEnd();
            setCallState(playback.playing ? "speaking" : "thinking");
            break;
          case "interruption_pending":
            if (!acceptsUtterance(msg)) break;
            decisionPending = true;
            if (!playback.playing) setCallState("processing");
            break;
          case "playback_pause":
            if (!acceptsUtterance(msg)) break;
            playback.pause(msg.response_id, msg.utterance_id);
            break;
          case "playback_resume":
            if (!acceptsUtterance(msg)) break;
            userSpeaking = false;
            decisionPending = false;
            playback.resume(msg.response_id, msg.utterance_id);
            break;
          case "agent_progress":
            if (!playback.accepts(msg.response_id)) break;
            clearEmptyAssistant();
            assistantMsgId = crypto.randomUUID();
            {
              const ownedMessageId = assistantMsgId;
              setCallMessages((messages) => [...messages, {
                id: crypto.randomUUID(), role: "assistant", text: msg.content,
              }, { id: ownedMessageId, role: "assistant", text: "" }]);
            }
            break;
          case "agent_token":
            if (!playback.accepts(msg.response_id) || !assistantMsgId) break;
            {
              const ownedMessageId = assistantMsgId;
              setCallMessages((messages) => messages.map((message) => message.id === ownedMessageId
                ? { ...message, text: message.text + (msg.content || "") } : message));
            }
            break;
          case "agent_done":
            if (!playback.accepts(msg.response_id) || !assistantMsgId) break;
            if (!msg.full_content) {
              clearEmptyAssistant();
              break;
            }
            {
              const ownedMessageId = assistantMsgId;
              setCallMessages((messages) => messages.map((message) => message.id === ownedMessageId && !message.text
                ? { ...message, text: msg.full_content } : message));
            }
            break;
          case "check_in":
            if (!playback.accepts(msg.response_id)) break;
            setCallMessages((messages) => [...messages, { id: crypto.randomUUID(), role: "assistant", text: msg.text }]);
            break;
          case "tts_done":
            playback.done(msg.response_id);
            break;
          case "vad_speech_start":
            userSpeaking = true;
            if (Number.isInteger(msg.utterance_id)) utteranceId = Math.max(utteranceId, msg.utterance_id);
            handleVoiceSpeechStart(playback, interruptionEnabled, setCallState);
            break;
          case "vad_speech_end":
          case "speech_end":
            userSpeaking = false;
            if (!interruptionEnabled || !playback.playing) setCallState("processing");
            break;
          case "utterance_resolved":
            if (!Number.isInteger(msg.utterance_id) || msg.utterance_id < utteranceId) break;
            if (msg.response_id != null && !playback.accepts(msg.response_id)) break;
            utteranceId = msg.utterance_id;
            userSpeaking = false;
            decisionPending = false;
            if (["listening", "thinking", "speaking"].includes(msg.state)) setCallState(msg.state);
            break;
        }
      };
      ws.onclose = () => failCall("The call disconnected. Please start a new call.");
      ws.onerror = () => failCall("Unable to connect to the voice service.");
    } catch (error) {
      failCall(error.name === "NotAllowedError" ? "Microphone access is required to start a call." : error.message);
    }
  }, [releaseCallResources, startAudioCapture, retrievalProvider]);

  useEffect(() => {
    if (!isOpen) return;
    activeRef.current = true;
    sessionVersionRef.current += 1;
    threadIdRef.current = crypto.randomUUID();
    const startupTimer = setTimeout(startCallSession, 600);
    return () => {
      clearTimeout(startupTimer);
      releaseCallResources();
    };
  }, [isOpen, startCallSession, releaseCallResources]);

  useEffect(() => {
    if (!isOpen) return;
    const previousFocus = document.activeElement;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    endButtonRef.current?.focus({ preventScroll: true });
    const handleKey = (event) => {
      if (event.key === "Escape") handleEndCall();
      if (event.key === "Tab") {
        event.preventDefault();
        const target = document.activeElement === endButtonRef.current
          ? messagesContainerRef.current : endButtonRef.current;
        target?.focus({ preventScroll: true });
      }
    };
    document.addEventListener("keydown", handleKey);
    return () => {
      document.body.style.overflow = previousOverflow;
      document.removeEventListener("keydown", handleKey);
      previousFocus?.focus?.({ preventScroll: true });
    };
  }, [isOpen, handleEndCall]);

  if (!isOpen) return null;

  return (
    <AnimatePresence>
      <motion.div
        className="call-overlay"
        ref={callOverlayRef}
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        transition={{ duration: 0.3 }}
      >
        <div className="call-edge-light" aria-hidden="true" />
        <div className="call-screen" role="dialog" aria-modal="true" aria-labelledby="call-title" data-state={callState}>
          <div className="call-top-bar">
            <div className="call-brand"><span className="call-brand-mark">S</span><span>SCOUT <span className="call-brand-secondary">/ VOICE</span></span></div>
            <div className="call-session"><span className="call-live-dot" /><span>{callState === "error" ? "Disconnected" : callState === "connecting" ? "Connecting" : "Live session"}</span><span className="call-duration">{formatDuration(callDuration)}</span></div>
          </div>

          <div className="call-main">
            <div className="call-header-center">
              <span className="call-eyebrow">A LITTLE CLOSER TO CAMPUS</span>
              <div className="call-orb-stage"><VoiceOrb state={callState} analyserRef={playbackAnalyserRef} surfaceRef={callOverlayRef} /></div>
              <h2 className="call-name" id="call-title">{callState === "speaking" ? "Scout is speaking" : callState === "thinking" ? "Connecting the dots" : callState === "processing" ? "Got it. One moment." : callState === "error" ? "Connection interrupted" : callState === "connecting" ? "Meet your campus companion" : "I'm all ears."}</h2>
              <p className="call-subtitle">Your world at Thapar. One conversation away.</p>
              <div className="call-status-text" role="status">
                <span className="call-state-indicator" />
                {callState === "connecting" && "Setting up your call"}
                {callState === "error" && connectionError}
                {callState === "listening" && "Listening - speak freely"}
                {callState === "processing" && "Transcribing your words"}
                {callState === "thinking" && "Finding your answer"}
                {callState === "speaking" && "Speaking - you can interrupt anytime"}
              </div>
            </div>

            <section className="call-transcript" aria-label="Call transcript">
              <div className="call-transcript-heading"><span>Conversation</span><span className="call-transcript-tag">LIVE TRANSCRIPT</span></div>
          {/* Scrollable Conversation History (Kept visible all through call) */}
          <div className="call-conversation-list" ref={messagesContainerRef} tabIndex={0} aria-label="Conversation history">
            {callMessages.length === 0 ? (
              <div className="call-history-empty">
                <span className="call-empty-symbol" aria-hidden="true">✳</span>
                <h3>Good conversations start here.</h3>
                <p>Ask about admissions, campus life, or what comes next. Your conversation will appear here as you talk.</p>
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
          </div>

            </section>
          </div>

          {/* End Call Button */}
          <div className="call-bottom-action">
            <span className="call-footer-note">TIET College Assistant</span>
            <div className="call-end-control">
            <motion.button
              className="call-end-btn"
              ref={endButtonRef}
              onClick={handleEndCall}
              aria-label="End call"
              whileHover={{ scale: 1.06 }}
              whileTap={{ scale: 0.94 }}
            >
              <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                <path d="M10.68 13.31a16 16 0 0 0 3.41 2.6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7 2 2 0 0 1 1.72 2v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91" />
                <line x1="23" y1="1" x2="1" y2="23" />
              </svg>
            </motion.button>
            <span className="call-end-label">End call</span>
            </div>
            <span className="call-footer-note call-footer-hint">Just talk. Scout is here.</span>
          </div>
        </div>
      </motion.div>
    </AnimatePresence>
  );
}
