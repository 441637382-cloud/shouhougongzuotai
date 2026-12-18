// 我方的一句回复是哪一类，照着后台 app/ai/reply_kind.py 的 kind_of 写（后台为准；这里只用来决定提示语和要不要问「没用的原因」）
import type { ReplyKind } from "./api";

// 「好的，收到」「收到，谢谢」「嗯嗯好的」这类几个词连着说的也只是接住（和后台同一写法，避免一长串对不上时回溯很久）
const ACK = /^(?:(?:好嘞|好滴|好|嗯|收到|ok|k|行|可以|谢谢|感谢|不客气|客气了|没事|哈|呵)(?:您|你)?[的啦呀啊呢哦哒了]*)+$/i;
// 只认「我方接下来去做」的说法；「您刷新后再看下」「我看了下，是已知问题」都不算先稳住
const HOLD = new RegExp(
  "稍等|等一下|等下|马上|在看|在查|处理中|稍后|晚点|尽快|转给|拉.*(?:同事|研发)|" +
    "(?:我|我们|这边|咱们)(?:这边)?(?:先|再|马上|去|帮您)?(?:看|查|确认|核实|排查|问|跟进|反馈|同步|处理|联系|远程)(?![了过])|" +
    "帮您(?:看|查|问|确认|反馈|跟进|处理)(?![了过])",
);
const ASK = /[?？]|请提供|提供一下|发一下|发下|截图|截个图|日志|版本号|哪个|哪里|什么版本|是否|是不是|有没有|能不能|方便|麻烦.*(?:发|提供|看)|具体/;

const plainText = (text: string) => text.replace(/@[^\s，。！？、；：,!?;:]+\s*/g, "").trim();
const charCount = (text: string) => [...text].length;

export function replyKindOf(text: string): ReplyKind {
  const t = plainText(text);
  const words = t.replace(/\[[^\]\n]*\]/g, "").replace(/[^\p{L}\p{N}]+/gu, "");
  if (!words || ACK.test(words)) return "ack";
  if (charCount(t) <= 40 && HOLD.test(t)) return "hold";
  if (charCount(t) <= 60 && ASK.test(t)) return "ask";
  return "answer";
}

/** 客户在等、AI 还没写完时，先回一句接住（填进输入框，自己按发送） */
export const ACK_TEXT = "收到，我看下";
