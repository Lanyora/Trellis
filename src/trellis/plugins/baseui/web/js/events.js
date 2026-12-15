/* `GET /api/events` client (http-api.md §6.2).
 *
 * SSE is an optional live-update optimization: any failure here only changes
 * the connection indicator — the page keeps working. Integration plugins may
 * emit additional whitelisted events.
 */

export const WHITELIST = Object.freeze([
  "items/changed",
  "scan/started",
  "scan/finished",
  "theme/changed",
  "plugin/state",
  "service/elect",
]);

const RETRY_MS = 6000;

export function startEventStream({ onEvent = null, onStatus = null } = {}) {
  let source = null;
  let retryTimer = 0;
  let stopped = false;
  let opened = false;

  const report = (status, detail = "") => {
    if (typeof onStatus === "function") onStatus(status, detail);
  };

  const scheduleReconnect = (delay = RETRY_MS) => {
    window.clearTimeout(retryTimer);
    if (stopped) return;
    retryTimer = window.setTimeout(connect, delay);
  };

  const connect = () => {
    if (stopped) return;
    if (typeof window.EventSource !== "function") {
      report("polling", "EventSource 不可用");
      return;
    }
    try {
      source = new window.EventSource("/api/events");
    } catch (error) {
      report("polling", String(error?.message || error));
      scheduleReconnect(15000);
      return;
    }
    source.addEventListener("open", () => {
      opened = true;
      report("live");
    });
    source.addEventListener("error", () => {
      // A finite SSE response ends normally: the browser reconnects on its own
      // after the `retry:` hint, so an error between successful opens is not a
      // downgrade. Only a CLOSED stream (404 / wrong content type) falls back.
      if (!source || source.readyState === window.EventSource.CLOSED) {
        source?.close?.();
        source = null;
        report(opened ? "polling" : "offline", "事件流不可用，已退回轮询");
        scheduleReconnect();
        return;
      }
      if (!opened) report("polling", "事件流连接中…");
    });
    for (const name of WHITELIST) {
      source.addEventListener(name, (event) => {
        let payload = null;
        try {
          payload = JSON.parse(event.data);
        } catch {
          payload = event.data;
        }
        try {
          onEvent?.(name, payload);
        } catch (error) {
          console.warn("[trellis] event handler failed", name, error);
        }
      });
    }
  };

  connect();

  return function stop() {
    stopped = true;
    window.clearTimeout(retryTimer);
    source?.close?.();
    source = null;
    report("offline");
  };
}
