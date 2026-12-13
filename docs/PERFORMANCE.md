# Performance Evidence

Performance figures below are observations from named tests, not claims that
the product meets the specification's targets. Full end-to-end API/runtime
performance has not been measured.

## Ten-minute real X11 capture

- Environment: audited Ubuntu X11/XFCE session; one 1024x768 display.
- Pixel format and stride: RGBA8, 4096 bytes.
- Test duration: 600.326 seconds.
- Captured frames: 1,634; observed rate: 2.722 frames/second.
- Latest-frame buffer replacement counter: 1,633.
- The test publishes into a one-slot buffer and reads it only at the end.
  Therefore the replacement count is expected buffer coalescing, not a
  capture-backend loss rate or system-wide dropped-frame measurement.
- Frames remained in memory; no raw frame was saved.
- CPU, RSS, end-to-end latency percentiles, event loss, and OCR backlog were
  not measured in this run.

The observed capture rate is below the specification's 10-30 FPS target range;
that target is not met by this observation. The application does not currently
run continuous capture as a service.

## Synthetic runtime metrics fixture

The workspace test `latency_percentiles_and_process_resources_are_measured`
ran on a 64x64 synthetic fixture for 200 samples in 745 ms in the P13
verification run. It reported:

| Metric | Observation |
|---|---:|
| P50 / P95 / P99 | 3,381 / 5,967 / 6,033 microseconds |
| Mean / maximum | 3,728 / 6,070 microseconds |
| Sampled process CPU average / peak | 100.53% / 196.46% |
| Sampled RSS average / peak | 5,185,314 / 5,193,728 bytes |
| RSS before / after | 5,062,656 / 5,193,728 bytes |
| CPU ticks before / after | 0 / 75 |
| Hardware acceleration | false |

These are synthetic fixture and process-sampling measurements, not capture,
OCR, API, or full-service latency benchmarks. They do not establish any
specification performance target.

## Other observations and unmeasured targets

- The P8 live compatibility-route test took about 25 seconds for its three
  route requests. It verifies response shape and redaction behavior, not API
  throughput or latency targets.
- The P4 fixture smoke benchmark is a 64x64 synthetic workload and is not
  representative of desktop performance.
- The 30-minute full-service stability, real high-CPU behavior, end-to-end P50/P95/P99,
  queue depth under sustained service load, event-loss rate, OCR backlog, and
  API throughput targets are NOT TESTED.
- The P12 report contains the complete test evidence and the limitations of
  the 10-minute capture run.
