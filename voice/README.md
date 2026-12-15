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
