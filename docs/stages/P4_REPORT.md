# P4 Basic Vision Engine Report

## 1. Stage status

**PASS** — deterministic fixture tests, real X11-frame analysis, and workspace
build/tests passed.

## 2. Environment and prerequisites

- Used one fresh, real 1024x768 X11 capture frame.
- Pixel content remained in memory and was not printed or persisted.
- Visual results are candidates, not confirmed controls.

## 3. Changed files

- Updated `crates/visioncore-vision/Cargo.toml` and
  `crates/visioncore-vision/src/lib.rs`.
- Cargo updated `Cargo.lock`.
- Added `docs/stages/P4_REPORT.md`.
- No files were deleted.

## 4. Commands

- `cargo build --workspace`
- `cargo test --workspace -- --nocapture`

## 5. Results

- Workspace build: PASS.
- Workspace tests: PASS; vision tests 7/7, accessibility 4/4, app 4/4,
  common 5/5, capture 3/3 with the separate 10-minute test ignored.
- Real-frame analysis: 1024x768, 786,432 pixels, 31 visual candidates.
- Deterministic fixture smoke benchmark: 100 analyses of a synthetic 64x64
  fixture completed in 331.746 ms in this run. This is not a performance claim.
- Formatter: BLOCKED-WAIVED as recorded in P1.

## 6. Acceptance matrix

| Requirement | Status | Evidence |
|---|---|---|
| Grayscale conversion | PASS | Fixture and real-frame tests |
| Sobel/equivalent edge detection | PASS | Fixture and real-frame tests |
| HSV and color histogram | PASS | Histogram fixture and real-frame analysis |
| Binary thresholding | PASS | Fixture test |
| Connected components and contour points | PASS | Fixture test |
| Frame difference | PASS | Fixture test |
| ROI merge | PASS | Fixture test |
| Real captured frame input | PASS | X11 capture test |
| Candidate source/confidence retained | PASS | Candidate assertions |
| Benchmark evidence | PASS | 100-iteration fixture smoke benchmark |
| Build and tests | PASS | Workspace commands |

## 7. Risks and open issues

- The confidence value is a deterministic edge-area heuristic, not a calibrated
  probability that a candidate is a UI control.
- The fixture benchmark is a smoke measurement, not a controlled benchmark.
- No OpenCV dependency was introduced.

## 8. Git state

Project-local repository on `master`, no commits. P1-P4 files are untracked.

## 9. Next stage

P5 adds local OCR over changed or selected regions only, using the existing
Tesseract installation and no screen-frame persistence.
