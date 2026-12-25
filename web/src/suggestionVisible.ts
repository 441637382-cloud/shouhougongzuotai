import { useEffect, useRef, type RefObject } from "react";


// 只记本页已尝试上报的版本；跨标签或刷新由服务端按首次统计。绝不存正文。
const reported = new Set<string>();

// 单独读取 HTTP 状态：观测失败不触发业务登录弹窗。复用完全相同的首见报文。
function reportVisible(body: string) {
  let stopped = false;
  let active: AbortController | undefined;
  let timer: number | undefined;
  const delays = [500, 1500];
  async function submit(attempt: number) {
    if (stopped) return;
    const request = new AbortController();
    active = request;
    const timeout = window.setTimeout(() => request.abort(), 3000);
    try {
      const response = await fetch("/api/suggestions/visible", {
        method: "POST", headers: { "Content-Type": "application/json" }, body,
        signal: request.signal, mode: "same-origin",
      });
      if (response.status < 500 || response.status >= 600) return;
    } catch (error) {
      if (!request.signal.aborted && !(error instanceof TypeError)) return;
    } finally {
      window.clearTimeout(timeout);
      active = undefined;
    }
    if (!stopped && attempt < delays.length)
      timer = window.setTimeout(() => void submit(attempt + 1), delays[attempt]);
  }
  void submit(0);
  return () => {
    stopped = true;
    window.clearTimeout(timer);
    active?.abort();
  };
}

export function useSuggestionVisible(
  panel: RefObject<HTMLElement>, id: string | undefined, updated: string | undefined,
  enabled: boolean, phone: boolean, compact: boolean,
) {
  const stopReport = useRef<(() => void) | undefined>(undefined);
  useEffect(() => () => {
    stopReport.current?.();
    stopReport.current = undefined;
  }, [id, updated]);
  useEffect(() => {
    if (!enabled || !id || !updated || !panel.current || typeof IntersectionObserver === "undefined") return;
    const key = id + "|" + updated;
    if (reported.has(key)) return;
    // 只看实际建议内容，不计标题、状态、@、占位或坐席的输入框。
    const selector = compact ? "button.ai-preview" : ".sug-reply .ai-text:not(.ai-at), .sug-short .ai-text";
    const nodes = [...panel.current.querySelectorAll<HTMLElement>(selector)];
    if (!nodes.length) return;
    let frame = 0;
    let retry: number | undefined;
    let closed = false;
    const intersecting = new Set<HTMLElement>();
    const inspect = () => {
      frame = 0;
      if (closed || document.hidden || !document.hasFocus() || reported.has(key) || !intersecting.size) return;
      for (const node of intersecting) {
        const value = node instanceof HTMLTextAreaElement ? node.value : node.textContent;
        if (!node.isConnected || !value?.trim() || !panel.current?.contains(node)) continue;
        const style = getComputedStyle(node);
        if (style.visibility !== "visible" || node.checkVisibility?.({ checkOpacity: true }) === false) continue;
        // 可滚动长文只需有一行进入视口。覆盖层、折叠和键盘遮住的部分不计。
        const rect = node.getBoundingClientRect();
        const vp = window.visualViewport;
        const left = Math.max(rect.left, vp?.offsetLeft ?? 0);
        const right = Math.min(rect.right, (vp?.offsetLeft ?? 0) + (vp?.width ?? innerWidth));
        const top = Math.max(rect.top, vp?.offsetTop ?? 0);
        const bottom = Math.min(rect.bottom, (vp?.offsetTop ?? 0) + (vp?.height ?? innerHeight));
        if (right - left < 12 || bottom - top < 12) continue;
        if (![top + 6, (top + bottom) / 2, bottom - 6].some(y =>
          node.contains(document.elementFromPoint((left + right) / 2, y)))) continue;
        reported.add(key);
        if (reported.size > 2000) reported.delete(reported.values().next().value!);
        observer.disconnect();
        stopReport.current = reportVisible(JSON.stringify({
          suggestion_id: id, updated_at: updated, visible_at: new Date().toISOString(),
          surface: phone ? "mobile" : "desktop",
        }));
        return;
      }
      // 弹窗消失可能没有滚动或交叉事件。
      retry = window.setTimeout(schedule, 500);
    };
    function schedule() {
      if (closed || reported.has(key) || frame) return;
      window.clearTimeout(retry);
      frame = requestAnimationFrame(() => { frame = requestAnimationFrame(inspect); });
    }
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        const node = entry.target as HTMLElement;
        if (entry.isIntersecting) intersecting.add(node);
        else intersecting.delete(node);
      }
      schedule();
    });
    nodes.forEach(node => observer.observe(node));
    document.addEventListener("visibilitychange", schedule);
    window.addEventListener("focus", schedule);
    return () => {
      closed = true;
      observer.disconnect();
      cancelAnimationFrame(frame);
      window.clearTimeout(retry);
      document.removeEventListener("visibilitychange", schedule);
      window.removeEventListener("focus", schedule);
    };
  }, [panel, id, updated, enabled, phone, compact]);
}
