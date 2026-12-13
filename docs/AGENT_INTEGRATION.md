# Local Agent Integration

This example shows a read-only Muse, Copilot, or local Agent workflow. It uses
structured state and object identifiers; it does not upload screenshots or
perform mouse or keyboard actions.

## Initial state

Use the configured loopback base URL and a locally provisioned token. Do not
put a real token in source code or shell history. The examples below use an
environment variable placeholder:

```sh
BASE_URL="http://127.0.0.1:8765"
curl --fail-with-body \
  -H "Authorization: Bearer ${VISIONCORE_API_TOKEN}" \
  "${BASE_URL}/api/v1/health"
curl --fail-with-body \
  -H "Authorization: Bearer ${VISIONCORE_API_TOKEN}" \
  "${BASE_URL}/api/v1/desktop/snapshot"
```

Check `health.status` and component status before relying on snapshot data. A
snapshot contains displays, windows, objects, `snapshot_version`, and the
latest `event_sequence`. It may be empty until a runtime producer has supplied
state.

## Query one object

Select an `object_id` from the snapshot, then request only that object:

```sh
OBJECT_ID="obj_000012"
curl --fail-with-body \
  -H "Authorization: Bearer ${VISIONCORE_API_TOKEN}" \
  "${BASE_URL}/api/v1/objects/${OBJECT_ID}"
```

Use the object's role, name, visibility, confidence, sources, and bounds to
answer the Agent's question. Do not request `/screen.png` or `/screen/text`
unless the task specifically requires pixel evidence.

## Subscribe and resume

Connect to `/api/v1/events` with the bearer header and the last sequence stored
by the client:

```text
ws://127.0.0.1:8765/api/v1/events?after=<last_sequence>
Authorization: Bearer <local-token>
```

The server first sends a `snapshot` control message. The client then sends
`{"last_sequence": <last_sequence>}`. Process replayed and live events in
sequence order. For an object event, fetch only
`GET /api/v1/objects/{object_id}` when the Agent needs the latest details. Save
the largest sequence successfully consumed so the next connection can resume.

The event loop must handle `resync_required`: discard assumptions about missed
changes, fetch a fresh `/api/v1/desktop/snapshot`, set the resume sequence to
the snapshot's `event_sequence`, and reconnect. If the event history has
expired, the API returns `409 RESYNC_REQUIRED` to the REST history query and
the same full-snapshot recovery applies.

Example client logic:

```text
health = GET /api/v1/health
snapshot = GET /api/v1/desktop/snapshot
last_sequence = snapshot.event_sequence

while connected:
    event = receive_websocket_event()
    if event.type == "resync_required":
        snapshot = GET /api/v1/desktop/snapshot
        last_sequence = snapshot.event_sequence
        reconnect(after=last_sequence)
    else if event.sequence > last_sequence:
        if event has an object_id and details are needed:
            object = GET /api/v1/objects/{event.object_id}
        last_sequence = event.sequence
```

The local API requires authentication, is loopback-only, and never requires
the Agent to upload a full-screen image. It exposes no desktop input controls.
The current application lifecycle does not start the service or populate
runtime state automatically; these examples describe the API contract and are
not evidence of an always-running service.
