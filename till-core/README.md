# VisionCore till-core (fast core MVP)

A quickly shipped desktop perception service, built in parallel with the Rust
implementation (P0-P13). It gives an AI agent a directly callable API so it no
longer needs screenshot recognition to operate the desktop. The Rust version
will converge on this API contract.

- Language: Python 3 standard library only, single file `server.py`
- Real data sources: `wmctrl`/`xdotool` windows, `scrot` capture,
  `tesseract` OCR (chi_sim+eng, word-level confidence), AT-SPI (pyatspi) tree
- Listens on `0.0.0.0:8765` in the original deployment (reachable over a
  private Tailscale network; do not expose to the public internet)
- Runs as a systemd user service

## API

| Endpoint | Description |
|---|---|
| `GET /health` | Status, uptime, DISPLAY, data-source capability versions |
| `GET /windows` | Real window list (id/desktop/geometry/title) + active window |
| `GET /screen/text` | Screenshot OCR: full text, word boxes and confidence |
| `GET /elements?max=800` | AT-SPI element tree (app/role/name/bbox) |
| `GET /snapshot` | Fused windows + OCR + elements JSON with timestamps |
| `GET /screen.png` | Current screen as PNG |

## Example

```bash
curl http://127.0.0.1:8765/health
curl http://127.0.0.1:8765/windows
curl http://127.0.0.1:8765/snapshot
```

Dependencies: `wmctrl xdotool scrot tesseract-ocr tesseract-ocr-chi-sim python3-pyatspi python3-pil`

## Known limitations

- AT-SPI only covers accessibility-enabled apps; Electron/VS Code trees may be
  shallow, in which case OCR + window data carry the snapshot.
- Full-screen OCR takes seconds; regional/incremental OCR is future Rust work.
- No authentication: rely on private-network isolation only.
