# VisionCore Voice — realtime meeting voice pipeline

Goal (Zhang, 2026-12-15): like ChatGPT voice — detect an utterance, 1s pause = turn end, start speaking within 1s of turn-end decision; if the other side speaks >1s during the answer, stop immediately and listen (barge-in). Audio stays on the ai machine; only text crosses machines.

## How ChatGPT Realtime does it (public architecture)
- One bidirectional session: WebRTC (browser, Opus/SRTP, ~300ms RTT) or WebSocket `wss://api.openai.com/v1/realtime` (server).
- End-to-end speech-to-speech model: audio frames stream in (`input_audio_buffer.append`), no full-utterance handoff; transcription + reasoning in parallel; audio deltas stream out.
- Server VAD turn detection (`server_vad`, silence_duration_ms default 500, or semantic_vad): emits speech_started/speech_stopped, auto-commits and responds.
- Interruption: speech_started during response → server cancels response, client stops playback + truncates item to heard duration.
- Native echo cancellation / jitter buffer via WebRTC.

## Our gap
- NextRouter gateway lists realtime models (gpt-4o-realtime-preview, qwen3-omni-flash-realtime) but WebSocket connects then drops with no close frame (tested 2026-12-15, both nodes) — no usable speech-to-speech session.
- Gateway pipeline latencies measured: whisper-1 ASR 3.26s (10s audio), deepseek-v4-flash first token 2.18s, qwen3-tts-flash full sentence 5.32s. Sequential gateway pipeline cannot reach 1s.
- Therefore local-first pipeline on ai machine (28-core Xeon): PipeWire monitor → energy VAD (1s silence = turn end) → pre-synthesized ack played immediately (<1s to first sound after decision) → local whisper.cpp tiny ASR (text only) → local Ollama gemma3:4b streaming, sentence-chunked → local Piper TTS queued playback to virtual-mic. Barge-in: >1s sustained input during generation/playback cancels LLM + TTS queue + playback, back to listening.
- State machine: 监听 → 说完判定 → 生成播放 → 打断回监听, transitions logged with monotonic+wall timestamps (AV-sync event log, HTTP :8767 /health /events /say /listen).
- Core code written by GPT-6.3 Astra (see docs), integrated/tested by till.

## Honest latency accounting
- "1s to first sound" = after the 1s silence decision, ack starts <1s (pre-synthesized). From last spoken word: ~1s silence + ack. Full answer first sentence follows after ASR+LLM+TTS; measured numbers in test log, not promised.
- Echo: monitor may contain own voice via meeting; playback uses higher interrupt threshold + cooldown. True AEC (PipeWire echo-cancel module) is future work.

## Measured (2026-12-15, ai machine, injected question audio)
- Turn-end decision (1s silence) -> ack first sound: <0.01s
- Local ASR whisper tiny: 0.84s for 3s audio; accuracy poor on terms (辛普森悖论 misheard). Gateway whisper-1: 3.26s, accurate.
- LLM gemma3:4b warm first token: 0.73-0.93s; first sentence generation is the bottleneck.
- Piper CLI per sentence: 0.8-3.9s -> in-process PiperVoice: 0.05-0.30s.
- Decision -> first answer sentence: 5.24s before optimization, 4.11s after (in-process TTS + short chunks + conclusion-first prompt).
- Consulted Gemini + GPT (gateway) + Astra: adopted in-process TTS, short chunks, conclusion-first; SenseVoice-Small ASR and remote/bot track separation recorded as next step (model transfer over slow WiFi deferred); adaptive VAD <1s not adopted (Zhang spec is 1s pause); gateway realtime WS unusable (drops).
- Service: systemd user voice-agent on ai, HTTP :8767, listen default on; disable via POST /listen {"enabled":false} when not in meeting.

## Optimization 2026-12-16 (Astra main-wrote, till integrated/tested)
- ASR: whisper ggml-base (142MB) + initial prompt hotwords + greedy (beam/best-of=1, 16 threads) + correction dictionary. Measured 3 Ethan-TTS sentences: tiny misheard 辛普森悖论/伯克利/IdeaForge (~1.0s); base+prompt near-perfect (~1.2-1.3s); small-q5_1 perfect but ~3s (kept as env option, not default for latency). SenseVoice not adopted: base+prompt already fixes terms, extra runtime not worth it before Workshop.
- Latency decision->first answer sentence: 4.11s -> 2.61-3.48s across injected runs (best 2.61s, typical ~3.0s; variance from local LLM). Ack (Ethan pre-synthesized) still <0.01s after decision. Breakdown: ASR ~1.3s, LLM first token 0.33-1.1s, first-chunk generation, Piper medium TTS 0.08-0.25s/chunk (preloaded at startup).
- Voice: Piper zh_CN huayan medium (61MB) replaces x-low; 6 common phrases pre-synthesized with Ethan (qwen3-tts) in cache dir, cache-first playback.
- Barge-in verified by injected speech during answer: playback interrupted, turn_summary interrupted=true, spoken/in-progress text logged. Fixes: interrupt counter no longer reset per chunk, decay instead of reset, adaptive threshold factor 0.5 (reference must not include current frame), INTERRUPT_RMS=450 for meeting levels. Spec kept: 1s pause turn-end, ~1s sustained speech interrupts.
- Log: seq + utterance_id on events, turn_summary with stage timings (AV-sync).
- listen defaults false (VOICE_LISTEN_DEFAULT=false) to avoid false triggers.

## Workshop runbook (2026-12-16 19:30)
1. ai machine: Tencent Meeting joined by Zhang, mic = VirtualMic, unmute only when speaking.
2. Enable listening: POST http://100.110.104.8:8767/listen {"enabled":true} (or GET /listen).
3. Check GET /health listen=true before Q&A; disable after: POST /listen {"enabled":false}.
4. Manual speak: POST /say {"text":"..."}.
5. If false triggers: raise VOICE_VAD_RMS / VOICE_INTERRUPT_RMS in systemd unit, restart voice-agent.
