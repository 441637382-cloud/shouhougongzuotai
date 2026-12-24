import { useSyncExternalStore } from "react";

/**
 * 手机版：和电脑是同一个网页，屏幕窄（或手机横过来）时换成手机上的排法。
 * <html data-phone> 给样式用，usePhone() 给组件用，两边看的是同一个条件。
 */
const QUERY = "(max-width: 720px), (max-height: 500px) and (pointer: coarse)";
const mq = typeof window.matchMedia === "function" ? window.matchMedia(QUERY) : null;
const root = document.documentElement;

export const isPhone = () => mq?.matches ?? false;

function subscribe(cb: () => void) {
  mq?.addEventListener("change", cb);
  return () => mq?.removeEventListener("change", cb);
}

export const usePhone = () => useSyncExternalStore(subscribe, isPhone);

/**
 * 键盘弹出时手机浏览器只缩小「看得见的那块」，页面高度不变，输入框会被键盘盖住。
 * 把看得见的高度（--vh）、它离页面顶上多远（--vtop）、键盘占了多高（--kb）写成变量，样式按它们排。
 */
function measure() {
  const vv = window.visualViewport;
  // 双指放大时看得见的那块也会变小，那不是键盘，不跟着缩
  if (!vv || vv.scale > 1.05) return;
  root.style.setProperty("--vh", `${vv.height}px`);
  root.style.setProperty("--vtop", `${vv.offsetTop}px`);
  // 键盘开着（或手机横着）时只剩小半屏：样式里把群顶上的几行收起来，地方留给聊天和输入框
  root.toggleAttribute("data-short", vv.height < window.screen.height * 0.62);
  root.style.setProperty("--kb", `${Math.max(0, window.innerHeight - vv.height - vv.offsetTop)}px`);
}

/** 打开网页时调一次（渲染之前，免得先按电脑版闪一下） */
export function setupPhone() {
  const apply = () => root.toggleAttribute("data-phone", isPhone());
  apply();
  mq?.addEventListener("change", apply);
  measure();
  window.visualViewport?.addEventListener("resize", measure);
  window.visualViewport?.addEventListener("scroll", measure);
}
