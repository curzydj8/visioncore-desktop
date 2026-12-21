# VisionCore multi-end apps

One shared backend (`modules/console`, HTTP + WebSocket, authoritative
state), four ends. Every end shows the same floating-window console
(chat / content / camera / voice / api panels, toggleable) and any
end's action broadcasts to all ends.

| End | Path | Form | Status (2026-12-22, ai machine off) |
|---|---|---|---|
| Web | `modules/console/index.html` served at `GET /` | browser page | existing, unit-tested |
| Windows | `apps/desktop` (Electron) | frameless always-on-top floating window + tray | shell + config tests pass; not packaged/run on Windows yet |
| Linux | `apps/desktop` (Electron, AppImage) | same shell, transparency off for WM compat | shell + config tests pass; not run on ai yet |
| Android | `apps/android` (Kotlin) | full-screen WebView + draggable overlay floating window | source complete; not compiled (no Android SDK here), not device-tested |
| Shared | `apps/shared/visioncore-client.js` | protocol client + state mirror for all ends | unit + integration tests pass vs real console server |

## Run backend first

```bash
cd modules/console
VISIONCORE_CONSOLE_TOKEN=<token> python3 server.py --host 0.0.0.0 --port 8772
```

Default bind is loopback; LAN exposure is an explicit `--host` choice.
Token required unless `--allow-no-auth` (still Origin-guarded).

## Ends

- Web: open `http://<host>:8772/`, paste token, connect.
- Windows/Linux: `cd apps/desktop && npm i && npm start`
  (`VISIONCORE_CONSOLE_URL=http://<host>:8772` to point at backend).
  Package: `npm run pack:win` / `npm run pack:linux`.
- Android: build with Android Studio / `./gradlew assembleDebug`.
  Floating window needs the user to grant **Display over other apps**
  (`SYSTEM_ALERT_WINDOW`): Settings > Apps > VisionCore > Display over
  other apps. The app checks `Settings.canDrawOverlays()` and opens that
  screen; without the grant only the full-screen Activity works.
  Default backend `http://127.0.0.1:8772/` (emulator/adb reverse);
  on a real phone pass the LAN URL via intent extra `console_url`.

## Tests

```bash
node apps/shared/test-client.js        # reducer + fake-WS wiring
node apps/shared/test-integration.js   # vs real console server, cross-end sync
node apps/desktop/test-desktop.js      # floating-window options per platform
```

## Not yet verified on hardware (pending ai machine / devices)

Electron window on real Windows & Linux desktops, tray behavior,
Android compile + overlay permission flow + drag, real phone/tablet
sync, camera/mic live wiring into console. Mock/unit/integration
results above are not hardware proof.
