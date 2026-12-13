# P5 OCR and Cache Report

## 1. Stage status

**PARTIAL** — local Tesseract, word boxes/confidence, bounded in-memory cache,
semantic-text priority, sensitive-region skipping, build, and tests passed.
OCR of a live desktop region was not run because its contents could not be
classified as non-sensitive.

## 2. Environment and prerequisites

- Tesseract 5.5.0 is installed with `eng`, `chi_sim`, and `osd` data.
- OCR input is encoded as PPM in memory and sent to Tesseract through stdin.
- OCR text and raw pixels are not logged or persisted.

## 3. Changed files

- Updated `crates/visioncore-ocr/Cargo.toml` and
  `crates/visioncore-ocr/src/lib.rs`.
- Cargo lockfile unchanged by P5.
- Added `docs/stages/P5_REPORT.md`.
- No files were deleted.

## 4. Commands

- `tesseract --version`
- `tesseract --list-langs`
- `cargo build --workspace`
- `cargo test --workspace -- --nocapture`

## 5. Results

- Tesseract: 5.5.0; available language data: `chi_sim`, `eng`, `osd`.
- Workspace build: PASS.
- Workspace tests: PASS; OCR tests 5/5, application 4/4, common 5/5,
  accessibility 4/4, vision 7/7, capture 3/3 with the separate stability test
  ignored in the normal run.
- Generated synthetic `TEST` fixture was recognized; one word and confidence
  were returned; unchanged-region cache hit verified.
- No OCR text was printed.
- Live desktop OCR: NOT TESTED.
- Formatter: BLOCKED-WAIVED as recorded in P1.

## 6. Acceptance matrix

| Requirement | Status | Evidence |
|---|---|---|
| Local OCR engine tested | PASS | Real Tesseract invocation on in-memory fixture |
| Word boundaries, language, confidence, timestamp | PASS | TSV parser and result types |
| AT-SPI text takes priority | PASS | Cache API returns semantic skip |
| Unchanged region cache | PASS | Repeat request returns cache result |
| Changed region invalidates cache | PASS | Fingerprint test |
| Sensitive region content skipped | PASS | No engine invocation on sensitive input |
| OCR failure isolated from capture | PASS | Separate crate and explicit errors |
| Real screen-region accuracy | NOT TESTED | Live screen content not classified safe |
| Build and tests | PASS | Workspace commands |

## 7. Risks and open issues

- The cache fingerprint is a non-cryptographic `DefaultHasher` value. Cache
  collisions are theoretically possible; cached data is bounded and memory-only.
- OCR is synchronous; callers must keep it off the capture/API critical path.
- No OCR accuracy claim is made from the synthetic fixture.

## 8. Git state

Project-local repository on `master`, no commits. P1-P5 files are untracked.

## 9. Next stage

P6 implements multi-source object fusion while preserving source candidates,
timestamps, and confidence rather than silently overwriting conflicts.
