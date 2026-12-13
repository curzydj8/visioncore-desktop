# Configuration

The application reads `config/default.toml` relative to the current working
directory. Set `VISIONCORE_CONFIG` to use another TOML file. The current
application validates configuration and exits; it does not start the API or
runtime.

| Key | Default | Validation and behavior |
|---|---|---|
| `server.host` | `127.0.0.1` | Must be an IPv4 loopback address |
| `server.port` | `8765` | Must be between 1 and 65535 |
| `privacy.exclude_password_fields` | `true` | Cannot be disabled |
| `privacy.exclude_sensitive_windows` | `true` | Enables configured title matching when runtime state is supplied |
| `privacy.sensitive_window_title_patterns` | `password`, `private`, `incognito`, `confidential`, `secret` | Up to 32 non-empty patterns, each at most 128 bytes; literal case-insensitive substring matching |
| `privacy.persist_screen_frames` | `false` | Cannot be enabled |
| `privacy.external_upload_enabled` | `false` | Cannot be enabled |
| `privacy.redact_sensitive_values` | `true` | Cannot be disabled |

Unknown keys are rejected. Parsing errors use a generic message so potentially
sensitive configuration values are not echoed. API tokens are not configured
in this file; the API currently requires a token when `ApiState` is constructed
by an embedding runtime. The application does not currently construct that
state or start a listener.

The default port 8765 was already occupied during the environment audit. Do not
start a VisionCore listener on that port; integration tests use ephemeral
loopback ports.
