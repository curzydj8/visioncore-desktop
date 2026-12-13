# Security and Privacy

## Network and credentials

- The API accepts loopback listener addresses only. The default configuration
  is `127.0.0.1:8765`; do not bind to a non-loopback interface.
- Every route requires a bearer token of 32–4096 bytes. Tokens are compared
  without ordinary string equality and are not included in response bodies or
  application logs.
- The application does not start a listener in the current delivery state.
  Integration tests use ephemeral loopback ports; the existing port 8765
  listener must remain untouched.

## Screen and accessibility data

- X11 frames are captured on demand and are not written to disk.
- Screen text and PNG responses use a bounded AT-SPI scan before output.
  Password-role names are omitted by the accessibility provider; password
  bounds and configured sensitive-window bounds are blacked out in screen
  responses.
- Screen output fails closed if accessibility is unavailable, the bounded scan
  is truncated or reports traversal errors, or a sensitive element has no
  usable bounds. The `/elements` route reports availability and truncation
  explicitly.
- Configured sensitive-window title patterns are literal, case-insensitive
  substrings. Matching windows and their associated objects are excluded from
  API state; their bounds are retained only in memory to mask screen responses.
- OCR and accessibility errors expose stable error codes, not OCR text or
  accessibility object details.

## Configuration enforcement

`config/default.toml` keeps password filtering, sensitive-value redaction, and
sensitive-window exclusion enabled; frame persistence and external uploads are
disabled. The configuration parser rejects attempts to enable frame persistence
or uploads, disable password filtering/redaction, exceed pattern limits, or
provide empty patterns. Unknown fields are rejected.

## Known limitations

- Sensitive-window filtering applies when the runtime supplies window state to
  `ApiState`; the application lifecycle is not yet wired to do so.
- A sensitive window discovered only after its events have already been
  broadcast cannot be recalled from connected clients. Runtime startup must
  populate privacy-filtered state before publishing object events.
- Capture disconnect retry/recovery has not been validated. The current X11
  capture worker returns an explicit error on disconnection.
- No external upload or continuous-frame persistence path is implemented.
