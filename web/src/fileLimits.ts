// 要发到群里的文件有多大的上限。和后台 backend/app/attachments.py 的 SEND_LIMIT_MB、UPLOAD_MAX_MB 一致，改了两边一起改
import type { Channel } from "./api";
import { formatSize } from "./MessageBody";

const MB = 1024 * 1024;

/** 工作台一次上传的单个文件上限（后台 UPLOAD_MAX_MB） */
export const UPLOAD_MAX_MB = 100;

/** 各渠道能发出的单个文件上限：飞书开放平台上传文件不超过 30MB、图片不超过 10MB；泡泡公用账号的接口只能发文字和图片，图片不超过 5MB。企业微信、钉钉按工作台上限 */
const SEND_LIMIT_MB: Partial<Record<Channel, { file: number; image: number }>> = {
  feishu: { file: 30, image: 10 },
  popo: { file: 0, image: 5 },
};

const NAME: Record<Channel, string> = { wecom: "企业微信", dingtalk: "钉钉", feishu: "飞书", popo: "泡泡" };

/**
 * 加文件前先看大小：发不出去时返回 short（文件旁边显示）和 full（提示条里说清楚怎么办），能发返回 null。
 * channel 不传（建工单附的文件）只看工作台上限。
 */
export function sizeProblem(name: string, file: Blob, channel?: Channel): { short: string; full: string } | null {
  const size = formatSize(file.size).replace(" ", "");
  const tip = "请压缩或拆开后再发，或改发网盘链接";
  const own = channel && SEND_LIMIT_MB[channel];
  const image = file.type.startsWith("image/");
  const limit = own ? own[image ? "image" : "file"] : UPLOAD_MAX_MB;
  if (!limit) return { short: "泡泡发不了文件", full: `「${name}」发不了：泡泡这边只能发文字和图片。请截图发，或改发网盘链接` };
  if (file.size <= limit * MB) return null;
  if (own && limit < UPLOAD_MAX_MB) {
    const what = image ? "图片" : "文件";
    return {
      short: `${NAME[channel!]}最多 ${limit}MB`,
      full: `「${name}」有 ${size}，${NAME[channel!]}里最多只能发 ${limit}MB 的${what}。${tip}`,
    };
  }
  return {
    short: `最多 ${UPLOAD_MAX_MB}MB`,
    full: `「${name}」有 ${size}，工作台最多上传 ${UPLOAD_MAX_MB}MB 的文件。${tip}`,
  };
}
