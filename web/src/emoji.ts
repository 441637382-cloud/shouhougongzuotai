// 聊天里按名字给的表情：钉钉的表情回应（12-14 实测 👌 在数据里是 "OK"）、泡泡和企业微信正文里的「[捂脸]」。
// 常见的换成表情显示，对不上的照名字显示
export const EMOJI_GLYPH: Record<string, string> = {
  ok: "👌", 赞: "👍", 点赞: "👍", 强: "👍", like: "👍", thumbsup: "👍", 弱: "👎", 鼓掌: "👏", 加油: "💪", 奋斗: "💪",
  抱拳: "🙏", 谢谢: "🙏", 感谢: "🙏", 合十: "🙏", 握手: "🤝", 胜利: "✌️", 耶: "✌️", 拳头: "👊", 再见: "👋",
  玫瑰: "🌹", 凋谢: "🥀", 爱心: "❤️", 比心: "❤️", 心碎: "💔", 庆祝: "🎉", 撒花: "🎉", 鲜花: "💐", 送花花: "💐",
  礼物: "🎁", 蛋糕: "🎂", 咖啡: "☕", 太阳: "☀️", 月亮: "🌙", 炸弹: "💣", 便便: "💩", 猪头: "🐷", 吃瓜: "🍉",
  笑哭: "😂", 大笑: "😄", 哈哈: "😄", 微笑: "🙂", 呲牙: "😁", 憨笑: "😊", 可爱: "😊", 偷笑: "🤭", 坏笑: "😏",
  奸笑: "😏", 得意: "😎", 酷: "😎", 色: "😍", 亲亲: "😘", 害羞: "😳", 尴尬: "😅", 擦汗: "😅", 冷汗: "😓", 汗: "😓",
  捂脸: "🤦", 疑问: "❓", 思考: "🤔", 惊讶: "😮", 惊恐: "😱", 流泪: "😢", 难过: "😞", 大哭: "😭", 委屈: "🥺",
  发怒: "😠", 生气: "😠", 抓狂: "😫", 衰: "😩", 白眼: "🙄", 无语: "😑", 晕: "😵", 睡: "😴", 哈欠: "🥱", 吐: "🤮",
};

export function emojiGlyph(name: string): string | null {
  const key = name.replace(/^\[|\]$/g, "").trim();
  if (/\p{Extended_Pictographic}/u.test(key)) return key; // 本来就是表情
  return EMOJI_GLYPH[key.toLowerCase()] ?? EMOJI_GLYPH[key] ?? null;
}

/** 上线前收到的泡泡消息里还留着表情代码「[emts]…[捂脸][/emts]」：显示时只留名字（新消息入库时已经换好） */
export function popoText(text: string): string {
  return text.replace(/\[emts\]([\s\S]*?)\[\/emts\]/g, (_, body: string) => {
    const names = [...body.matchAll(/\[([^[\]\n]{1,16})\]/g)].map((x) => x[1].trim());
    if (names.length) return `[${names[names.length - 1]}]`;
    const words = body.split("\n").map((w) => w.trim()).filter((w) => w && !w.startsWith("_"));
    return words.length ? `[${words[words.length - 1]}]` : "[表情]";
  });
}
