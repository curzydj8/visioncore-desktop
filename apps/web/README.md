# Web end

The Web end is the console page itself: `modules/console/index.html`,
served by the backend at `GET /` (zero external resources, works on
LAN/offline). It uses the same action schema as
`apps/shared/visioncore-client.js`; desktop and Android shells load
this page so all ends render identically and sync via WebSocket.
