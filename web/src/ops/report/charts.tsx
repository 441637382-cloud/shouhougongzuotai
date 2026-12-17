// 维保报告里的图：按月柱状图、横条图。画成 SVG，下载 Word 时原样转成图片带过去，所以颜色、字体都写在图里，不跟工作台主题走。
import { n } from "../metrics/format";

export const BAR = "#2380C4";
const GRID = "#E6EAF0";
const INK = "#1F2A37";
const INK_2 = "#5B6573";
const FONT = "'PingFang SC','Microsoft YaHei','Noto Sans SC',sans-serif";

/** 圆头朝外、贴着基线一端是方的柱子 */
function column(x: number, y: number, w: number, h: number) {
  const r = Math.min(4, w / 2, h);
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}
function bar(x: number, y: number, w: number, h: number) {
  const r = Math.min(4, h / 2, w);
  return `M${x},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h - r}Q${x + w},${y + h} ${x + w - r},${y + h}H${x}Z`;
}

function niceMax(v: number) {
  if (v <= 5) return 5;
  const step = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * step >= v) return m * step;
  return 10 * step;
}

const monthLabel = (m: string, years: boolean) => (years ? `${m.slice(2, 4)}/${Number(m.slice(5, 7))}` : `${Number(m.slice(5, 7))}月`);

/** 每月问题数。只标最高的那个月，其余看纵轴和悬停提示 */
export function MonthColumns({ rows, unit = "项", label }: { rows: { month: string; count: number }[]; unit?: string; label: string }) {
  const W = 680, H = 230, L = 40, R = 8, T = 22, B = 28;
  const max = niceMax(Math.max(1, ...rows.map((r) => r.count)));
  const band = (W - L - R) / Math.max(1, rows.length);
  const w = Math.min(24, band * 0.62);
  const y = (v: number) => T + (H - T - B) * (1 - v / max);
  const ticks = [0, max / 2, max];
  const peak = rows.reduce((p, r, i) => (r.count > rows[p].count ? i : p), 0);
  const years = new Set(rows.map((r) => r.month.slice(0, 4))).size > 1;
  return (
    <svg className="mr-chart" viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-label={label} fontFamily={FONT} xmlns="http://www.w3.org/2000/svg">
      <rect width={W} height={H} fill="#fff" />
      {ticks.map((t) => (
        <g key={t}>
          <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} stroke={GRID} strokeWidth={1} />
          <text x={L - 8} y={y(t) + 4} fontSize={11} fill={INK_2} textAnchor="end">{n(t)}</text>
        </g>
      ))}
      {rows.map((r, i) => {
        const x = L + band * i + (band - w) / 2;
        const h = (H - T - B) * (r.count / max);
        return (
          <g key={r.month}>
            <title>{`${r.month}：${n(r.count)} ${unit}`}</title>
            <rect x={L + band * i} y={T} width={band} height={H - T - B} fill="transparent" />
            {r.count > 0 && <path d={column(x, y(r.count), w, h)} fill={BAR} />}
            {i === peak && r.count > 0 && (
              <text x={x + w / 2} y={y(r.count) - 6} fontSize={11.5} fontWeight={600} fill={INK} textAnchor="middle">{n(r.count)}</text>
            )}
            {(rows.length <= 13 || i % 2 === 0) && (
              <text x={x + w / 2} y={H - 9} fontSize={11} fill={INK_2} textAnchor="middle">{monthLabel(r.month, years)}</text>
            )}
          </g>
        );
      })}
    </svg>
  );
}

/** 超过 limit 行的并进「其他」，原来就有「其他」的加在一起 */
export function topRows(rows: { key: string; count: number }[], limit = 8) {
  const sorted = [...rows].sort((a, b) => b.count - a.count);
  if (sorted.length <= limit) return sorted;
  const keep = sorted.filter((r) => r.key !== "其他").slice(0, limit - 1);
  const rest = sorted.filter((r) => !keep.includes(r)).reduce((s, r) => s + r.count, 0);
  return [...keep, { key: "其他", count: rest }];
}

/** 横条：一行一个类别，条尾一个数 */
export function HBars({ rows, unit, label, format = n }: { rows: { key: string; count: number }[]; unit: string; label: string; format?: (v: number) => string }) {
  const W = 680, rowH = 26, T = 6, L = 120, R = 70;
  const H = T * 2 + rows.length * rowH;
  const max = Math.max(1, ...rows.map((r) => r.count));
  const h = 14;
  return (
    <svg className="mr-chart" viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-label={label} fontFamily={FONT} xmlns="http://www.w3.org/2000/svg">
      <rect width={W} height={H} fill="#fff" />
      <line x1={L} x2={L} y1={T} y2={H - T} stroke={GRID} strokeWidth={1} />
      {rows.map((r, i) => {
        const cy = T + rowH * i + rowH / 2;
        const w = Math.max(2, (W - L - R) * (r.count / max));
        return (
          <g key={r.key}>
            <title>{`${r.key}：${format(r.count)} ${unit}`}</title>
            <text x={L - 10} y={cy + 4} fontSize={12} fill={INK_2} textAnchor="end">{r.key.length > 9 ? r.key.slice(0, 8) + "…" : r.key}</text>
            <path d={bar(L, cy - h / 2, w, h)} fill={BAR} />
            <text x={L + w + 8} y={cy + 4} fontSize={12} fontWeight={600} fill={INK}>{format(r.count)}</text>
          </g>
        );
      })}
    </svg>
  );
}

/** 把页面上的一张 SVG 图转成 PNG（两倍清晰度），给 Word 用 */
export async function svgToPng(svg: SVGSVGElement): Promise<string> {
  const w = Number(svg.getAttribute("width"));
  const h = Number(svg.getAttribute("height"));
  const text = new XMLSerializer().serializeToString(svg);
  const img = new Image();
  img.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(text)}`;
  await img.decode();
  const canvas = document.createElement("canvas");
  canvas.width = w * 2;
  canvas.height = h * 2;
  const ctx = canvas.getContext("2d")!;
  ctx.scale(2, 2);
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, w, h);
  ctx.drawImage(img, 0, 0, w, h);
  return canvas.toDataURL("image/png");
}
