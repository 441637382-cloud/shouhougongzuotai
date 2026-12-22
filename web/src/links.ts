/** 一段文字拆成普通文字和网址（泡泡 #94 楚展航：聊天里的网址要能点开） */
export type TextPart = { text: string; href?: string };

// 只认 http(s):// 和 www. 开头的；遇到空白、引号、尖括号、中文和中文标点就停（「链接后面紧跟着一句话」很常见）
const URL_RE = /(?:https?:\/\/|www\.)[^\s<>"'`\u2018-\u201d\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+/gi;

/** 句末的标点、多出来的右括号不算网址里的 */
function trimTail(url: string): string {
  for (;;) {
    const last = url[url.length - 1];
    if (/[.,;:!?*]/.test(last)) url = url.slice(0, -1);
    else if (")]}".includes(last)) {
      const open = "([{"[")]}".indexOf(last)];
      if (url.split(last).length <= url.split(open).length) return url;
      url = url.slice(0, -1);
    } else return url;
  }
}

/** 去掉标点后只剩协议头、或主机名不像样的不算 */
function valid(href: string): boolean {
  try {
    const { protocol, host } = new URL(href);
    return /^https?:$/.test(protocol) && /[.:]|^localhost$/i.test(host);
  } catch {
    return false;
  }
}

export function splitLinks(text: string): TextPart[] {
  const out: TextPart[] = [];
  let last = 0;
  for (const hit of text.matchAll(URL_RE)) {
    const at = hit.index ?? 0;
    // 「awww.」这样夹在单词里的不算
    if (at > 0 && /^www/i.test(hit[0]) && /[\w.@/-]/.test(text[at - 1])) continue;
    const url = trimTail(hit[0]);
    const href = /^www/i.test(url) ? `http://${url}` : url;
    if (!valid(href)) continue;
    if (at > last) out.push({ text: text.slice(last, at) });
    out.push({ text: url, href });
    last = at + url.length;
  }
  if (last < text.length) out.push({ text: text.slice(last) });
  return out;
}
