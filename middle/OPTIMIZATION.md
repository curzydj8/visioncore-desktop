# Optimization round 1 (2026-12-16)
Consulted GPT-6.3 Astra, Gemini (gateway gemini-3.8-flash), GPT (gateway gpt-6.2-sol).
Note: web ChatGPT/Gemini not operable by subagent; gateway same-family models used.

Adopted:
- TTL cache (5s) for desktop windows/screen_text, browser fetch, office list_dir (Astra#1/GPT#1/Gemini#1)
- Bounded thread pool (8) + per-invoke timeout 30s (Astra#2/GPT#4)
- Read-only mode switch denying write actions (Astra#4/GPT#3, simplified)
Deferred:
- Event-bus cursor/idempotent replay (Astra#3/GPT#2): JSONL already has ids; replay next round
- DAG workflow orchestrator (Astra#5): after modules stabilize
- Phone ADB install (GPT#5): needs Zhang phone USB/wireless pairing
- ROI dirty-rect desktop diff (Gemini#1): capture layer is Rust 8766, separate work
