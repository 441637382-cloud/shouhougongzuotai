import { Fragment, useState, type ReactNode } from "react";
import { attachmentUrl, fetchMedia, type Attachment, type ChatRecord, type ChatRecordItem, type Message } from "./api";
import CopyButton from "./CopyButton";
import { emojiGlyph, popoText } from "./emoji";
import { useImageViewer } from "./ImageViewer";
import { splitLinks } from "./links";
import { ownText, parseQuote, type ParsedQuote } from "./quoteText";

export function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

export const isImage = (a: Attachment) => a.mime.startsWith("image/");
export const isVideo = (a: Attachment) => a.mime.startsWith("video/");

type FileKind = "excel" | "word" | "ppt" | "pdf" | "zip" | "image" | "video" | "audio" | "text" | "other";

const EXT: Record<Exclude<FileKind, "other">, string[]> = {
  excel: ["xls", "xlsx", "xlsm", "xlsb", "csv", "et", "ett", "numbers"],
  word: ["doc", "docx", "docm", "dot", "dotx", "wps", "wpt", "rtf", "pages"],
  ppt: ["ppt", "pptx", "pptm", "pps", "ppsx", "dps", "dpt", "key"],
  pdf: ["pdf"],
  zip: ["zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz"],
  image: ["png", "jpg", "jpeg", "gif", "bmp", "webp", "svg", "heic", "tif", "tiff"],
  video: ["mp4", "mov", "avi", "mkv", "wmv", "flv", "m4v"],
  audio: ["mp3", "wav", "m4a", "amr", "aac", "flac", "ogg"],
  text: ["txt", "log", "md", "json", "xml", "yaml", "yml", "sql", "ini", "conf", "properties", "py", "java", "html"],
};
const KIND_OF = new Map(Object.entries(EXT).flatMap(([k, exts]) => exts.map((e) => [e, k as FileKind])));

const ext = (name: string) => (name.includes(".") ? name.split(".").pop()!.toLowerCase() : "");
const fileKind = (name: string): FileKind => KIND_OF.get(ext(name)) ?? "other";

// 压缩包、可执行文件、脚本、带宏的文档：客户发来时提醒谨慎下载
const RISKY = new Set([
  ...EXT.zip,
  ...["exe", "msi", "bat", "cmd", "com", "scr", "ps1", "vbs", "js", "jar", "apk", "dmg", "pkg", "iso", "sh", "hta", "lnk"],
  ...["xlsm", "docm", "pptm"],
]);
const isRisky = (name: string) => RISKY.has(ext(name));

// 文件类型的颜色和大家熟悉的办公软件图标一致，两种界面风格都不变
const ICON_COLOR: Record<FileKind, string> = {
  excel: "#20a05a",
  word: "#3b74f6",
  ppt: "#f0663b",
  pdf: "#e5484d",
  zip: "#f5a524",
  image: "#14a8c4",
  video: "#8b5cf6",
  audio: "#e2558e",
  text: "#6b7a90",
  other: "#9aa3b2",
};
const LETTER: Partial<Record<FileKind, string>> = { excel: "X", word: "W", ppt: "P" };

function Glyph({ kind }: { kind: FileKind }) {
  const white = { fill: "#fff" };
  if (LETTER[kind])
    return (
      <text x="20" y="35" textAnchor="middle" fontSize="19" fontWeight="700" fontFamily="Arial, Helvetica, sans-serif" {...white}>
        {LETTER[kind]}
      </text>
    );
  switch (kind) {
    case "pdf":
      return (
        <text x="20" y="34" textAnchor="middle" fontSize="11" fontWeight="700" fontFamily="Arial, Helvetica, sans-serif" {...white}>
          PDF
        </text>
      );
    case "zip":
      return (
        <g {...white}>
          {[0, 1, 2, 3, 4].map((i) => (
            <rect key={i} x={i % 2 ? 20 : 16} y={3 + i * 5} width="4" height="4" rx=".5" />
          ))}
          <rect x="15" y="28" width="10" height="11" rx="2" />
          <rect x="17.5" y="33" width="5" height="3" rx="1" fill={ICON_COLOR.zip} />
        </g>
      );
    case "image":
      return (
        <g {...white}>
          <circle cx="14" cy="24" r="3" />
          <path d="M8 38l8-9 5 5 4-4 7 8z" />
        </g>
      );
    case "video":
      return <path d="M16 24v14l11-7z" {...white} />;
    case "audio":
      return (
        <g {...white}>
          <path d="M18 22h9v4h-6v10.5a3.5 3.5 0 1 1-3-3.46z" />
        </g>
      );
    default:
      return (
        <g {...white}>
          <rect x="10" y="22" width="20" height="2.6" rx="1.3" />
          <rect x="10" y="28" width="20" height="2.6" rx="1.3" />
          <rect x="10" y="34" width="13" height="2.6" rx="1.3" />
        </g>
      );
  }
}

/** 文件类型图标：Excel 绿 X、Word 蓝 W、PPT 橙 P、PDF 红、压缩包黄色拉链等。 */
export function FileIcon({ name, size = 40 }: { name: string; size?: number }) {
  const kind = fileKind(name);
  return (
    <svg className="file-icon" width={size} height={size * 1.2} viewBox="0 0 40 48" aria-hidden>
      <path d="M5 0h21l14 14v29a5 5 0 0 1-5 5H5a5 5 0 0 1-5-5V5a5 5 0 0 1 5-5z" fill={ICON_COLOR[kind]} />
      <path d="M26 0l14 14h-9a5 5 0 0 1-5-5z" fill="#fff" fillOpacity=".4" />
      <Glyph kind={kind} />
    </svg>
  );
}

const DownloadIcon = () => (
  <svg className="dl-icon" viewBox="0 0 16 16" aria-hidden>
    <path d="M8 2.5v8M4.5 7 8 10.5 11.5 7M3 13.5h10" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

/** 文件卡片：类型图标、文件名、大小，右下角下载。没下载下来时 foot 里放原因和重试。 */
function FileCard({ name, size, href, foot }: { name: string; size?: number; href?: string; foot?: ReactNode }) {
  const body = (
    <>
      <FileIcon name={name} />
      <span className="file-info">
        <span className="file-name">{name}</span>
        <span className="file-foot">
          {foot ?? (
            <>
              <small>{size !== undefined ? formatSize(size) : ""}</small>
              <DownloadIcon />
            </>
          )}
        </span>
      </span>
    </>
  );
  return href ? (
    <a className="file-card" href={href} title="下载文件">
      {body}
    </a>
  ) : (
    <div className="file-card">{body}</div>
  );
}

export function AttachmentView({ att }: { att: Attachment }) {
  const view = useImageViewer();
  if (isImage(att))
    return (
      <button type="button" className="att-img" onClick={() => view(att)} title="点击查看大图">
        <img src={attachmentUrl(att.id)} alt={att.filename} loading="lazy" />
      </button>
    );
  if (isVideo(att))
    return (
      <div className="att-video">
        <video src={attachmentUrl(att.id)} controls preload="metadata" playsInline />
        <a className="att-video-dl" href={attachmentUrl(att.id, true)} title="下载视频">
          下载 · {formatSize(att.size)}
        </a>
      </div>
    );
  return <FileCard name={att.filename} size={att.size} href={attachmentUrl(att.id, true)} />;
}

/** 跳过识别的原因，压成一句给技术支持看的话；不需要让人知道的返回 null */
function skipReason(error: string | null | undefined): string | null {
  const e = error ?? "";
  if (e.includes("非客户渠道")) return null;
  if (e.includes("扫描件")) return "扫描件暂不识别";
  if (e.includes("老格式")) return "老格式文件暂不识别";
  if (e.includes("未配置")) return "未配置识图，没有识别";
  return "这种文件暂不识别";
}

/** 图片、文件下方的「识别内容」：默认收起成一行，点开看 AI 自动识别出的文字（生成建议时用的就是它）。 */
function ExtractNote({ att }: { att: Attachment }) {
  const [open, setOpen] = useState(false);
  const status = att.extract_status;
  if (!status) return null;
  if (status === "pending") return <div className="extract-line">识别中…</div>;
  if (status === "failed")
    return (
      <div className="extract-line" title={att.extract_error ?? undefined}>
        没识别出来，AI 建议看不到这{isImage(att) ? "张图" : isVideo(att) ? "段视频" : "个文件"}的内容
      </div>
    );
  if (status === "skipped") {
    const reason = skipReason(att.extract_error);
    return reason ? <div className="extract-line">{reason}</div> : null;
  }
  const text = att.extracted_text?.trim();
  if (!text) return null;
  return (
    <div className={`extract ${open ? "open" : ""}`}>
      <button type="button" className="extract-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        识别内容
        <svg viewBox="0 0 16 16" aria-hidden>
          <path d="M6 4l4 4-4 4" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      </button>
      {open && (
        <div className="extract-box">
          <div className="extract-text">{text}</div>
          <div className="extract-foot">
            <small>自动识别，可能有错字</small>
            <CopyButton text={text} label="复制" title="复制识别内容" />
          </div>
        </div>
      )}
    </div>
  );
}

const RiskTip = () => (
  <div className="risk-tip">
    <svg viewBox="0 0 16 16" aria-hidden>
      <circle cx="8" cy="8" r="6.25" fill="none" stroke="currentColor" strokeWidth="1.3" />
      <path d="M8 4.8v3.8" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <circle cx="8" cy="11.2" r=".85" fill="currentColor" />
    </svg>
    他人发送的文件可能存在风险，请谨慎下载
  </div>
);

/** 引用回复下面那块灰色的「谁：原话」；能找原消息时点一下跳过去。
 * 引用的是图片、文件（media）：企业微信只给「[图片]」，前面只有一张能对上时带缩略图，几张都可能时写张数 */
export function QuoteRef({ who, text, media, onClick }: { who: string | null; text: string; media?: { thumb?: Attachment; count: number; exact?: boolean }; onClick?: () => void }) {
  const body = (
    <>
      <span className="quote-ref-who">{who ? `${who}：` : "引用："}</span>
      {media?.thumb ? <img className="quote-ref-thumb" src={attachmentUrl(media.thumb.id)} alt="被引用的图片" loading="lazy" /> : null}
      <span className="quote-ref-text">
        {text}
        {media && media.count > 1 ? <small className="quote-ref-hint">（前面 {media.count} 条都可能，点一下都标出来）</small> : null}
      </span>
    </>
  );
  const title = media?.exact
    ? "点一下跳到被引用的那条；在更早的聊天记录里的图片直接看大图"
    : media?.thumb
    ? "企业微信没说引用的是哪一张，按时间对上的是这张；点一下跳过去"
    : media
      ? "企业微信没说引用的是哪一条，点一下把前面可能的几条都标出来"
      : "跳到被引用的那条消息";
  return onClick ? (
    <button type="button" className="quote-ref" onClick={onClick} title={title}>
      {body}
    </button>
  ) : (
    <div className="quote-ref">{body}</div>
  );
}

const pad2 = (n: number) => String(n).padStart(2, "0");
/** 记录里每一句的时间：今天的「14:46」，别的日子「12/4 14:46」 */
function recordTime(ms: number | null): string {
  if (!ms) return "";
  const d = new Date(ms);
  const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  return d.toDateString() === new Date().toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

const RECORD_FOLD = 6;

function RecordItem({ item }: { item: ChatRecordItem }) {
  if (item.kind === "text" || item.kind === "other") return <span className="cr-text"><ChatText text={item.text ?? ""} /></span>;
  if (item.attachment) return <AttachmentView att={item.attachment} />;
  const what = item.kind === "image" ? "图片" : item.kind === "video" ? "视频" : `文件 ${item.name ?? ""}`.trim();
  return <span className="cr-missing">[{what}] {item.error ?? "正在下载…"}</span>;
}

/** 转发的聊天记录（泡泡 #48）：标题、每一句的时间和内容，图片能点开看大图、文件能下载；条数多时先收起 */
function ChatRecordCard({ record, text, foot }: { record: ChatRecord; text: string; foot?: ReactNode }) {
  const [open, setOpen] = useState(false);
  const many = record.items.length > RECORD_FOLD + 2;
  const shown = many && !open ? record.items.slice(0, RECORD_FOLD) : record.items;
  return (
    <div className="chat-record">
      <div className="cr-head">
        <span className="cr-title" title={record.title}>{record.title}</span>
        <small>转发的聊天记录 · {record.items.length} 条</small>
        <CopyButton text={text} title="复制这段聊天记录里的文字" />
      </div>
      <ol className="cr-list">
        {shown.map((item, i) => (
          <li key={i} className={`cr-item ${item.kind}`}>
            <time>{recordTime(item.at)}</time>
            <div className="cr-body">
              <RecordItem item={item} />
            </div>
          </li>
        ))}
      </ol>
      {many && (
        <button type="button" className="link cr-more" onClick={() => setOpen(!open)}>
          {open ? "收起" : `展开全部 ${record.items.length} 条`}
        </button>
      )}
      {foot}
    </div>
  );
}

/** 文字里的「[捂脸]」这类表情名：认得的换成表情（悬停看名字），认不得的照原样 */
export function EmojiText({ text }: { text: string }) {
  const out: ReactNode[] = [];
  let last = 0;
  for (const hit of text.matchAll(/\[([^[\]\n]{1,8})\]/g)) {
    const glyph = emojiGlyph(hit[1]);
    if (!glyph || hit.index === undefined) continue;
    if (hit.index > last) out.push(text.slice(last, hit.index));
    out.push(<span key={hit.index} className="emo" title={hit[0]}>{glyph}</span>);
    last = hit.index + hit[0].length;
  }
  if (!out.length) return <>{text}</>;
  if (last < text.length) out.push(text.slice(last));
  return <>{out}</>;
}

/** 聊天文字：里面的网址能点，在新标签页打开（泡泡 #94）；泡泡的 [微笑] 这类换成表情 */
export function ChatText({ text, emoji = false }: { text: string; emoji?: boolean }) {
  return (
    <>
      {splitLinks(text).map((part, i) =>
        part.href ? (
          <a key={i} className="chat-link" href={part.href} target="_blank" rel="noopener noreferrer" title="在新标签页打开">
            {part.text}
          </a>
        ) : emoji ? (
          <EmojiText key={i} text={part.text} />
        ) : (
          <Fragment key={i}>{part.text}</Fragment>
        ),
      )}
    </>
  );
}

/** 泡泡一条消息里文字、表情、图片混排：图片放回「[图片]」原来的位置，和文字在一个气泡里。
 *  第一张是这条消息自己的附件，后面几张是后端单存的「#img1」「#img2」（parts）；还没下载下来的先显示「[图片]」 */
function MixedBubble({ text, images }: { text: string; images: (Message | undefined)[] }) {
  const segs = text.split("[图片]");
  const shown = (msg: Message | undefined) =>
    msg?.attachment && isImage(msg.attachment) ? (
      <span className="bubble-img"><AttachmentView att={msg.attachment} /></span>
    ) : (
      <span className="bubble-img-wait" title={msg?.media_error ?? "图片还在下载"}>[图片{msg?.media_error ? "没下载下来" : ""}]</span>
    );
  const rest = images.slice(segs.length - 1).filter((x): x is Message => !!x?.attachment);
  return (
    <div className="bubble mixed">
      {segs.map((seg, i) => {
        // 图片前后的换行由图片自己占一行代替，免得多空一行
        const part = seg.replace(i > 0 ? /^\n/ : /^$/, "").replace(i < segs.length - 1 ? /\n$/ : /^$/, "");
        return (
          <Fragment key={i}>
            {part && <ChatText text={part} emoji />}
            {i < segs.length - 1 && shown(images[i])}
          </Fragment>
        );
      })}
      {rest.map((x) => <Fragment key={x.id}>{shown(x)}</Fragment>)}
    </div>
  );
}

/** 聊天气泡里的内容：文字（引用回复显示成回复加下面一块引用），或群里发来的图片/文件（下载失败时可重试）。 */
export default function MessageBody({
  message: m,
  parts,
  onChanged,
  quoteWho,
  quoteMedia,
  onJumpQuote,
}: {
  message: Message;
  /** 泡泡同一条消息里的第 2 张起的图片（后端单存的「#img1」…），和这条放在一个气泡里 */
  parts?: Message[];
  onChanged: () => void;
  /** 引用里没写名字时（企业微信电脑端的引用），从别处认出的被引用的人 */
  quoteWho?: string;
  /** 引用的是图片、文件时：前面能对上的有几条，只有一张图时带它的缩略图（企业微信不说是哪一张） */
  quoteMedia?: { thumb?: Attachment; count: number; exact?: boolean };
  /** 点引用块：跳到被引用的那条 */
  onJumpQuote?: (q: ParsedQuote) => void;
}) {
  const [retrying, setRetrying] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const attachment = m.attachment ? (
    <>
      <AttachmentView att={m.attachment} />
      {m.from_customer && !isImage(m.attachment) && !isVideo(m.attachment) && isRisky(m.attachment.filename) && <RiskTip />}
      {m.from_customer && <ExtractNote att={m.attachment} />}
    </>
  ) : null;
  if (attachment && m.msg_type !== "text") return attachment;

  const retry = async () => {
    setRetrying(true);
    try {
      const fresh = await fetchMedia(m.id);
      setError(fresh.attachment ? null : fresh.media_error);
      onChanged();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setRetrying(false);
    }
  };
  const err = error ?? m.media_error;
  // 钉钉不让跨组织下载客户企业的文件：重试也没用，只提示去钉钉里看
  const retryButton = err?.includes("在钉钉里") ? null : (
    <button className="link" disabled={retrying} onClick={retry}>
      {retrying ? "下载中…" : "重新下载"}
    </button>
  );

  if (m.channel === "wecom" && m.record && "mixed" in m.record && m.record.mixed === true) {
    const mixed = m.record as ChatRecord & { on_demand?: boolean; retryable?: boolean };
    const load = mixed.on_demand || mixed.retryable;
    return (
      <div className="bubble-line">
        <div className="bubble mixed">
          {mixed.items.map((item, i) => (
            <Fragment key={i}>
              {item.kind === "image" && !item.attachment && !item.error && mixed.on_demand
                ? <span className="cr-missing">[图片]</span>
                : <RecordItem item={item} />}
            </Fragment>
          ))}
          {load && (
            <button type="button" className="link" disabled={retrying} onClick={retry}>
              {retrying ? "加载中…" : mixed.on_demand ? "加载图片" : "重新加载未显示的图片"}
            </button>
          )}
          {error && <div className="media-error">图片暂时无法加载，请在企业微信原会话查看</div>}
        </div>
        <CopyButton text={m.content} title="复制这条消息的文字" />
      </div>
    );
  }

  if (m.record)
    return (
      <ChatRecordCard
        record={m.record}
        text={m.content}
        foot={err ? <div className="media-error">{err}{retryButton}</div> : null}
      />
    );

  if (m.msg_type === "text") {
    const popo = m.channel === "popo";
    const content = popo ? popoText(m.content) : m.content;
    const q = parseQuote(content);
    const text = ownText(content);
    if (popo && text.includes("[图片]")) {
      const images = [m, ...(parts ?? [])];
      return (
        <>
          <div className="bubble-line">
            <MixedBubble text={text} images={images} />
            <CopyButton text={text} title="复制这条消息的文字" />
          </div>
          {q && <QuoteRef who={q.who ?? quoteWho ?? null} text={q.quoted} media={quoteMedia} onClick={onJumpQuote && (() => onJumpQuote(q))} />}
          {m.from_customer && images.map((x) => x.attachment && <ExtractNote key={x.id} att={x.attachment} />)}
          {!m.attachment && err && (
            <div className="media-error">
              消息里的图片{err.startsWith("下载失败") ? err : `没下载下来：${err}`}
              {retryButton}
            </div>
          )}
        </>
      );
    }
    return (
      <>
        <div className="bubble-line">
          <div className="bubble"><ChatText text={text} emoji={popo} /></div>
          <CopyButton text={text} title="复制这条消息" />
        </div>
        {q && <QuoteRef who={q.who ?? quoteWho ?? null} text={q.quoted} media={quoteMedia} onClick={onJumpQuote && (() => onJumpQuote(q))} />}
        {/* 钉钉图文混排：文字下面是里面的图片 */}
        {attachment}
        {!attachment && err && (
          <div className="media-error">
            消息里的图片{err.startsWith("下载失败") ? err : `没下载下来：${err}`}
            {retryButton}
          </div>
        )}
      </>
    );
  }

  // 文件还没下载下来（下载中或失败）：也按文件卡片显示，文件名取自消息内容「[文件] 文件名」
  const fileName = m.msg_type === "file" ? m.content.replace(/^\[文件\]\s*/, "").trim() : "";
  if (fileName)
    return (
      <FileCard
        name={fileName}
        foot={err ? <span className="file-error">{err}{retryButton}</span> : <small>正在下载…</small>}
      />
    );

  // 视频还没下载下来（刚收到正在后台下载，或以前的旧消息）：可以点「下载视频」
  if (m.msg_type === "video")
    return (
      <div className="bubble media">
        {m.content}
        <div className={err ? "media-error" : "media-pending"}>
          {err ? <>下载失败：{err}</> : "视频还没下载到工作台"}
          <button className="link" disabled={retrying} onClick={retry}>
            {retrying ? "下载中…" : err ? "重新下载" : "下载视频"}
          </button>
        </div>
      </div>
    );

  return (
    <div className="bubble media">
      <ChatText text={m.content} />
      {err && (
        <div className="media-error">
          下载失败：{err}
          {retryButton}
        </div>
      )}
    </div>
  );
}
