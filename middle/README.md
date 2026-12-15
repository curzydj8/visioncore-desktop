# VisionCore Middle Layers (v2.1)

VisionCore is the middle layer between an AI and the real world: below it
screens, sound, files, browsers and devices; above it text/code for the AI.

```
AI (till / any agent)
  |  POST /v1/invoke {target, action, params}   Bearer token
  v
Hub :8768  Envelope + EventBus (mono+wall ts, JSONL) + Registry + permissions
  |-- desktop  -> till-core :8765 / capture :8766 (windows, screen text, elements)
  |-- meeting  -> voice-agent :8767 (health, events, say, listen)
  |-- browser  -> fetch + structured page elements (title/links/inputs/buttons/text), Chrome status
  |-- office   -> text/CSV read-write, directory listing (safe-root confined)
  |-- dev      -> allowlisted commands (git status/log, ls, pwd, python -V), file read
  |-- phone    -> adb status (design: USB/wireless debugging + accessibility UI tree + scrcpy)
  `-- data     -> read-only SQLite SELECT, file search
```

Core (Envelope/EventBus/Registry/API) written by GPT-6.3 Astra; modules
integrated by till. Stdlib only, single file `hub.py`.

## Run
```sh
VISIONCORE_HUB_TOKEN=<token> VISIONCORE_HUB_HOST=127.0.0.1 python3 hub.py
curl -H "Authorization: Bearer <token>" localhost:8768/modules
curl -H "Authorization: Bearer <token>" -d '{"target":"office","action":"list_dir","params":{}}' localhost:8768/v1/invoke
```

## Envelope
Request `{target, action, params}`; response `{id, trace_id, result}`.
Every invoke publishes `invoke.start`/`invoke.done` events with monotonic +
wall timestamps (AV-sync compatible) to the JSONL log and `GET /events`.
Modules can be toggled via `POST /modules {name, enabled}`.
