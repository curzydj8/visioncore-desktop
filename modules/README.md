# VisionCore modules (minimal, independent)

Each module: own directory, interface contract in its README, own tests.
Not wired into production paths until real-machine validation on ai.

- `win-agent/` — Windows agent + UIA skeleton (Astra core, till tests).
  Contract aligned with middle layer :8770; serves :8771. Mock backend
  tested 8/8; UIA real-machine behavior NOT verified.
- `l0-score/` — L0 historical-edge validation scoring (Astra core +
  till integration fixes). Synthetic A/B only; NOT validated on real
  frames, no claim vs the real P@0.5=0.36 baseline. Tests 5/5.
- `meeting-structure/` — members/chat OCR-text structuring parser
  (AMD Qwen4 draft, till review). Synthetic samples; tests 23/23.
  Not yet wired into recognize.py.
- `review-20261220.md` — AMD-lane code review: P0 auth gaps on
  :8770/meeting-agent, P1/P2 list, minimal-modularization steps.

Open-source research that informed these: ../docs/oss-research-20261220.md
(OmniParser element table, pywinauto/FlaUI/Windows-MCP, OSWorld-G
evaluation, screenpipe design-only since its 2026 license change).
