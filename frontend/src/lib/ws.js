// Native WebSocket wrapper with auto-reconnect (Group D: no socket.io).
//
// The backend publishes one AgentEvent per message; we hand the parsed payload
// to a single onEvent callback. Reconnect uses bounded exponential backoff so
// the dashboard recovers gracefully when the backend restarts in dev.

export function connectEventStream({ onEvent, onStatus }) {
  let ws = null;
  let attempt = 0;
  let stopped = false;
  let reconnectTimer = null;

  const wsUrl = () => {
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    return `${proto}://${window.location.host}/ws`;
  };

  const setStatus = (status) => {
    if (typeof onStatus === "function") onStatus(status);
  };

  const open = () => {
    if (stopped) return;
    setStatus("connecting");
    try {
      ws = new WebSocket(wsUrl());
    } catch (err) {
      scheduleReconnect();
      return;
    }

    ws.onopen = () => {
      attempt = 0;
      setStatus("connected");
    };

    ws.onmessage = (msg) => {
      try {
        const event = JSON.parse(msg.data);
        onEvent(event);
      } catch (err) {
        // Malformed payload: surface to console but don't kill the stream.
        // eslint-disable-next-line no-console
        console.warn("ws_parse_failed", err, msg.data);
      }
    };

    ws.onerror = () => {
      setStatus("error");
    };

    ws.onclose = () => {
      setStatus("disconnected");
      scheduleReconnect();
    };
  };

  const scheduleReconnect = () => {
    if (stopped) return;
    attempt += 1;
    const delay = Math.min(15000, 500 * 2 ** Math.min(attempt, 5));
    if (reconnectTimer) clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(open, delay);
  };

  open();

  return () => {
    stopped = true;
    if (reconnectTimer) clearTimeout(reconnectTimer);
    if (ws && ws.readyState <= 1) {
      try {
        ws.close();
      } catch (_) {}
    }
  };
}
