/* 本地 1 秒走字：`/api/health.uptime_s` 快照 + 本地流逝时间（baseui 0.7.0，T03）。
 *
 * 服务端仍是唯一真相：每 `refreshMs`（默认 30s）重新拉一份完整快照；两次快照之间
 * 只做本地外推，不逐秒请求。页面不可见时停表（`document.hidden`，或调用方传入的
 * `isVisible` 为假，例如设置窗口里被隐藏的分区），重新可见时立即补一帧再恢复 1s 节拍。
 *
 * 返回 `{ current(), reset(seconds), stop() }`；`stop()` 幂等，分区/视图卸载时必须调用，
 * 否则计时器泄漏。
 */

export function startUptimeTicker({
  uptimeSeconds = 0,
  render,
  refresh = null,
  refreshMs = 30000,
  isVisible = () => !document.hidden,
  now = () => Date.now(),
} = {}) {
  let baseSeconds = Math.max(0, Number(uptimeSeconds) || 0);
  let baseMs = now();
  let tickTimer = 0;
  let refreshTimer = 0;
  let stopped = false;

  const current = () => baseSeconds + Math.max(0, now() - baseMs) / 1000;
  const visible = () => {
    try {
      return Boolean(isVisible());
    } catch {
      return true;
    }
  };

  const tick = () => {
    if (stopped || !visible()) return;
    if (typeof render === "function") render(current());
  };

  const scheduleTick = () => {
    window.clearInterval(tickTimer);
    tickTimer = window.setInterval(tick, 1000);
  };

  const scheduleRefresh = () => {
    window.clearTimeout(refreshTimer);
    refreshTimer = 0;
    if (stopped || typeof refresh !== "function" || !(refreshMs > 0)) return;
    refreshTimer = window.setTimeout(runRefresh, refreshMs);
  };

  async function runRefresh() {
    refreshTimer = 0;
    if (stopped) return;
    if (!visible()) {
      scheduleRefresh();
      return;
    }
    try {
      const fresh = await refresh();
      if (!stopped && typeof fresh === "number") reset(fresh);
    } catch (error) {
      console.warn("[trellis] uptime refresh failed", error?.code || error);
    } finally {
      if (!stopped) scheduleRefresh();
    }
  }

  const onVisibility = () => {
    if (stopped) return;
    if (!visible()) {
      window.clearInterval(tickTimer);
      tickTimer = 0;
    } else {
      tick();
      scheduleTick();
    }
  };

  function reset(seconds) {
    baseSeconds = Math.max(0, Number(seconds) || 0);
    baseMs = now();
    tick();
  }

  function stop() {
    stopped = true;
    window.clearInterval(tickTimer);
    window.clearTimeout(refreshTimer);
    tickTimer = 0;
    refreshTimer = 0;
    document.removeEventListener("visibilitychange", onVisibility);
  }

  document.addEventListener("visibilitychange", onVisibility);
  tick();
  scheduleTick();
  scheduleRefresh();
  return { current, reset, stop };
}
