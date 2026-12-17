/**
 * 切群时聊天记录先取：同一个群的 @ 名单、发送号、工单、升级、客户档案等聊天记录回来再发。
 *
 * 12-17 线上：切一次群同时发 6 个请求，后端一个进程里抢 CPU，浏览器对同一个站点也只开 6 个连接，
 * 聊天记录单独取 0.1–0.15 秒，挤在一起要 0.3–0.5 秒才回来。这几项不影响先看聊天记录，晚 0.1–0.2 秒到。
 * 聊天记录取失败也放行，最多等 WAIT_MAX；这个群没有在取的聊天记录就照常立刻发。
 */
const WAIT_MAX = 1_000;
const loading = new Map<string, Promise<void>>();
const keyOf = (channel: string, groupId: string) => `${channel}|${groupId}`;

/** 打开群时把取聊天记录的请求登记上 */
export function chatLoading(channel: string, groupId: string, request: Promise<unknown>) {
  const key = keyOf(channel, groupId);
  const done = request.then(
    () => undefined,
    () => undefined,
  );
  loading.set(key, done);
  void done.then(() => loading.get(key) === done && loading.delete(key));
}

/** 这个群的聊天记录在取的话等它回来（最多 WAIT_MAX）再往下走 */
export async function afterChat(channel: string, groupId: string): Promise<void> {
  // 同一次切群里，子组件（输入框）的副作用比打开群的先跑：等这一轮都跑完再看有没有登记
  await Promise.resolve();
  const pending = loading.get(keyOf(channel, groupId));
  if (!pending) return;
  let timer: ReturnType<typeof setTimeout> | undefined;
  await Promise.race([pending, new Promise<void>((resolve) => (timer = setTimeout(resolve, WAIT_MAX)))]);
  clearTimeout(timer);
}
