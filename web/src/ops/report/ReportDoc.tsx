// 维保报告正文：网页上看、改，打印存 PDF 也是这一份。给客户看的，颜色字体固定（见 report.css 的 .mr-doc），不跟工作台主题走。
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { CHANNEL_LABEL } from "../../api";
import { n } from "../metrics/format";
import type { Highlight, MaintenanceReport, ReportContent } from "./api";
import { effort, hoursText, isHidden, kpis, sectionKey, sectionTitles, supportHours } from "./calc";
import { HBars, MonthColumns, topRows } from "./charts";

/** 编辑时的文字框：和正文一样的字号行距，跟着内容长高 */
function Text({ value, onChange, editing, multiline = true, className = "", placeholder }: {
  value: string; onChange: (v: string) => void; editing: boolean; multiline?: boolean; className?: string; placeholder?: string;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [value, editing]);
  if (!editing) return value ? <span className={`mr-text ${className}`}>{value}</span> : null;
  return (
    <textarea ref={ref} className={`mr-edit ${className}`} value={value} rows={1} placeholder={placeholder}
      onChange={(e) => onChange(multiline ? e.target.value : e.target.value.replace(/\n/g, ""))} />
  );
}

function Eye({ hidden, onToggle, what }: { hidden: boolean; onToggle: () => void; what: string }) {
  return (
    <button type="button" className={`mr-eye ${hidden ? "off" : ""}`} onClick={onToggle} title={hidden ? `显示${what}` : `不给客户看${what}`}>
      {hidden ? "已隐藏 · 点击显示" : "隐藏"}
    </button>
  );
}

function Section({ id, title, editing, content, onHide, children }: {
  id: string; title: string | undefined; editing: boolean; content: ReportContent; onHide: (key: string) => void; children: ReactNode;
}) {
  const hidden = isHidden(content, sectionKey(id));
  if (hidden && !editing) return null;
  return (
    <section className={`mr-section ${hidden ? "mr-hidden" : ""}`} data-section={id}>
      <div className="mr-h2-row">
        <h2>{title ?? "（已隐藏的一节）"}</h2>
        {editing && <Eye hidden={hidden} onToggle={() => onHide(sectionKey(id))} what="这一节" />}
      </div>
      {children}
    </section>
  );
}

const EMPTY_HIGHLIGHT: Highlight = { title: "", date: "", background: "", action: "", result: "" };

export default function ReportDoc({ report, content, editing, onChange }: {
  report: MaintenanceReport; content: ReportContent; editing: boolean; onChange: (c: ReportContent) => void;
}) {
  const d = report.data;
  const set = <K extends keyof ReportContent>(k: K, v: ReportContent[K]) => onChange({ ...content, [k]: v });
  const toggle = (key: string) =>
    set("hidden", content.hidden.includes(key) ? content.hidden.filter((h) => h !== key) : [...content.hidden, key]);
  const e = effort(d, content);
  const cards = kpis(d, content).filter((k) => k.available && (editing || !isHidden(content, k.key)));
  const opsTasks = d.ops.by_type.reduce((s, t) => s + t.count, 0);
  const present: Record<string, boolean> = {
    overview: true,
    analysis: d.issues.total > 0,
    ops: opsTasks > 0 || d.ops.upgrades.length > 0,
    highlights: content.highlights.length > 0 || editing,
    proactive: content.proactive.length > 0 || editing,
    suggestions: content.suggestions.length > 0 || editing,
  };
  const titles = sectionTitles(content, present);
  // 各客户的旧系统服务记录起始日期不同（最早 2025-09-08）：服务期开头没有记录的月份不画，口径说明里写从哪个月起
  const firstMonth = d.issues.by_month.findIndex((m) => m.count > 0);
  const months = firstMonth > 0 ? d.issues.by_month.slice(firstMonth) : d.issues.by_month;
  const peak = months.reduce((p, m) => (m.count > p.count ? m : p), months[0] ?? { month: "", count: 0 });
  const modules = d.issues.by_module.reduce((sum, m) => sum + m.count, 0);
  const tasks = [...d.ops.tasks].sort((a, b) => b.date.localeCompare(a.date));
  // BI 运维任务没有可信起止时间的记 0 小时，工时图里不画空条
  const opsHours = d.ops.by_type.filter((t) => t.hours > 0);
  const upgrades = [...d.ops.upgrades].sort((a, b) => a.date.localeCompare(b.date));
  const support = supportHours(d, content.standards);
  const editList = <T,>(k: "highlights" | "proactive" | "suggestions", list: T[], i: number, v: T | null) =>
    set(k, (v === null ? list.filter((_, j) => j !== i) : list.map((x, j) => (j === i ? v : x))) as ReportContent[typeof k]);

  return (
    <article className={`mr-doc ${editing ? "editing" : ""}`}>
      <div className="mr-cover">
        <div className="mr-cover-band" />
        <p className="mr-kicker">售后维保服务报告</p>
        <h1><Text value={content.title} editing={editing} multiline={false} onChange={(v) => set("title", v)} /></h1>
        <p className="mr-subtitle"><Text value={content.subtitle} editing={editing} multiline={false} onChange={(v) => set("subtitle", v)} /></p>
        <dl className="mr-cover-meta">
          <div><dt>服务对象</dt><dd>{d.customer}{d.profile.purchased.length > 0 && `（${d.profile.purchased.join("、")}）`}</dd></div>
          <div><dt>服务期</dt><dd>{d.start} 至 {d.end}</dd></div>
          <div><dt>服务方</dt><dd><Text value={content.issuer} editing={editing} multiline={false} onChange={(v) => set("issuer", v)} /></dd></div>
          <div><dt>出具日期</dt><dd><Text value={content.report_date} editing={editing} multiline={false} onChange={(v) => set("report_date", v)} /></dd></div>
        </dl>
      </div>

      <Section id="overview" title={titles.overview} editing={editing} content={content} onHide={toggle}>
        <p className="mr-p"><Text value={content.overview} editing={editing} onChange={(v) => set("overview", v)} placeholder="服务期内的总体情况" /></p>
        <div className="mr-kpis">
          {cards.map((k) => {
            const hidden = isHidden(content, k.key);
            return (
              <div key={k.key} className={`mr-kpi ${hidden ? "mr-hidden" : ""}`}>
                <span className="mr-kpi-label">{k.label}</span>
                {editing ? (
                  <>
                    <input className="mr-kpi-input value" value={k.value} aria-label={`${k.label}的数字`}
                      onChange={(ev) => set("kpi_text", { ...content.kpi_text, [k.key]: { ...content.kpi_text[k.key], value: ev.target.value } })} />
                    <input className="mr-kpi-input" value={k.note} aria-label={`${k.label}的说明`}
                      onChange={(ev) => set("kpi_text", { ...content.kpi_text, [k.key]: { ...content.kpi_text[k.key], note: ev.target.value } })} />
                    <Eye hidden={hidden} onToggle={() => toggle(k.key)} what="这个指标" />
                  </>
                ) : (
                  <>
                    <b className="mr-kpi-value">{k.value}</b>
                    {k.note && <span className="mr-kpi-note">{k.note}</span>}
                  </>
                )}
              </div>
            );
          })}
        </div>
      </Section>

      {present.analysis && (
        <Section id="analysis" title={titles.analysis} editing={editing} content={content} onHide={toggle}>
          <p className="mr-p"><Text value={content.analysis} editing={editing} onChange={(v) => set("analysis", v)} placeholder="问题集中在哪些方面、什么时候多" /></p>
          {months.length > 1 && (
            <figure className="mr-figure" data-chart="monthly">
              <figcaption>每月受理问题数{peak.count > 0 && <small>　{Number(peak.month.slice(5, 7))} 月最多，{n(peak.count)} 项</small>}</figcaption>
              <MonthColumns rows={months} label="每月受理问题数" />
            </figure>
          )}
          <figure className="mr-figure" data-chart="categories">
            <figcaption>问题类型分布</figcaption>
            <HBars rows={topRows(d.issues.by_category)} unit="项" label="问题类型分布" />
          </figure>
          {/* 模块只有工作台整理过的问题才有；占比太小时和上面的类型数对不上，不如不放 */}
          {modules >= Math.max(10, d.issues.total * 0.3) && (
            <table className="mr-table">
              <thead><tr><th>产品</th><th>模块</th><th className="num">问题数</th></tr></thead>
              <tbody>
                {d.issues.by_module.slice(0, 10).map((m) => (
                  <tr key={m.product + m.module}><td>{m.product}</td><td>{m.module}</td><td className="num">{n(m.count)}</td></tr>
                ))}
              </tbody>
            </table>
          )}
        </Section>
      )}

      {present.ops && (
        <Section id="ops" title={titles.ops} editing={editing} content={content} onHide={toggle}>
          <p className="mr-p mr-lead">
            服务期内完成运维保障任务 <b>{n(opsTasks)}</b> 项，运维实际投入 <b>{hoursText(d.ops.hours)}</b> 小时
            {upgrades.length > 0 && <>，完成版本升级 <b>{n(upgrades.length)}</b> 次</>}。
          </p>
          {opsHours.length > 0 && (
            <figure className="mr-figure" data-chart="ops">
              <figcaption>运维工时分布（小时）</figcaption>
              <HBars rows={opsHours.map((t) => ({ key: t.type, count: t.hours }))} unit="小时" label="运维工时分布" format={hoursText} />
            </figure>
          )}
          {upgrades.length > 0 && (
            <>
              <h3>版本升级记录</h3>
              <table className="mr-table">
                <thead><tr><th>日期</th><th>产品</th><th>环境</th><th>升级前</th><th>升级后</th></tr></thead>
                <tbody>
                  {upgrades.map((u, i) => (
                    <tr key={i}><td>{u.date}</td><td>{u.product}</td><td>{u.environment || "—"}</td><td>{u.from_version || "—"}</td><td><b>{u.to_version}</b></td></tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
          {tasks.length > 0 && (
            <>
              <h3>运维任务明细{tasks.length > 15 && <small>　最近 15 项，共 {n(tasks.length)} 项</small>}</h3>
              <table className="mr-table">
                <thead><tr><th>日期</th><th>类型</th><th>事项</th><th>环境</th><th className="num">工时</th></tr></thead>
                <tbody>
                  {tasks.slice(0, 15).map((t, i) => (
                    <tr key={i}><td>{t.date}</td><td>{t.type}</td><td>{t.title}</td><td>{t.environment || "—"}</td><td className="num">{t.hours ? hoursText(t.hours) : "—"}</td></tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
        </Section>
      )}

      {present.highlights && (
        <Section id="highlights" title={titles.highlights} editing={editing} content={content} onHide={toggle}>
          <div className="mr-cases">
            {content.highlights.map((h, i) => (
              <div key={i} className="mr-case">
                <div className="mr-case-head">
                  <span className="mr-case-no">{i + 1}</span>
                  <b><Text value={h.title} editing={editing} multiline={false} placeholder="事项标题" onChange={(v) => editList("highlights", content.highlights, i, { ...h, title: v })} /></b>
                  <small><Text value={h.date} editing={editing} multiline={false} placeholder="时间" onChange={(v) => editList("highlights", content.highlights, i, { ...h, date: v })} /></small>
                  {editing && <button type="button" className="mr-remove" onClick={() => editList("highlights", content.highlights, i, null)}>删掉这件</button>}
                </div>
                <dl>
                  <div><dt>背景</dt><dd><Text value={h.background} editing={editing} onChange={(v) => editList("highlights", content.highlights, i, { ...h, background: v })} /></dd></div>
                  <div><dt>处理</dt><dd><Text value={h.action} editing={editing} onChange={(v) => editList("highlights", content.highlights, i, { ...h, action: v })} /></dd></div>
                  <div><dt>成效</dt><dd><Text value={h.result} editing={editing} onChange={(v) => editList("highlights", content.highlights, i, { ...h, result: v })} /></dd></div>
                </dl>
              </div>
            ))}
            {editing && <button type="button" className="mr-add" onClick={() => set("highlights", [...content.highlights, { ...EMPTY_HIGHLIGHT }])}>＋ 加一件重点事项</button>}
          </div>
        </Section>
      )}

      {present.proactive && (
        <Section id="proactive" title={titles.proactive} editing={editing} content={content} onHide={toggle}>
          <ul className="mr-list">
            {content.proactive.map((p, i) => (
              <li key={i}>
                <Text value={p} editing={editing} onChange={(v) => editList("proactive", content.proactive, i, v)} />
                {editing && <button type="button" className="mr-remove" onClick={() => editList("proactive", content.proactive, i, null)}>删掉</button>}
              </li>
            ))}
          </ul>
          {editing && <button type="button" className="mr-add" onClick={() => set("proactive", [...content.proactive, ""])}>＋ 加一条</button>}
        </Section>
      )}

      {present.suggestions && (
        <Section id="suggestions" title={titles.suggestions} editing={editing} content={content} onHide={toggle}>
          <ol className="mr-suggest">
            {content.suggestions.map((s, i) => (
              <li key={i}>
                <b><Text value={s.title} editing={editing} multiline={false} placeholder="建议标题" onChange={(v) => editList("suggestions", content.suggestions, i, { ...s, title: v })} /></b>
                <Text value={s.text} editing={editing} onChange={(v) => editList("suggestions", content.suggestions, i, { ...s, text: v })} />
                {editing && <button type="button" className="mr-remove" onClick={() => editList("suggestions", content.suggestions, i, null)}>删掉这条</button>}
              </li>
            ))}
          </ol>
          {editing && <button type="button" className="mr-add" onClick={() => set("suggestions", [...content.suggestions, { title: "", text: "" }])}>＋ 加一条建议</button>}
        </Section>
      )}

      <div className="mr-end">
        <p className="mr-p"><Text value={content.closing} editing={editing} onChange={(v) => set("closing", v)} placeholder="结束语" /></p>
        {(!isHidden(content, "section:notes") || editing) && (
          <div className={`mr-notes ${isHidden(content, "section:notes") ? "mr-hidden" : ""}`}>
            <div className="mr-h2-row">
              <h3>口径说明</h3>
              {editing && <Eye hidden={isHidden(content, "section:notes")} onToggle={() => toggle("section:notes")} what="口径说明" />}
            </div>
            <ol>
              <li>问题数据来自服务群沟通记录{d.groups.length > 0 && `（${[...new Set(d.groups.map((g) => CHANNEL_LABEL[g.channel]))].join("、")}）`}{!!d.issues.workhours && "和服务工时登记"}{firstMonth > 0 && `，服务期内的问题记录自 ${months[0].month.slice(0, 4)} 年 ${Number(months[0].month.slice(5, 7))} 月起`}，问题逐项明细见附件《问题处理清单》。</li>
              <li>
                累计投入工时 = 运维任务工时 {hoursText(e.ops)} 小时 + 技术支持按问题类型折算工时 {hoursText(support)} 小时，一个人天按 8 小时计。折算标准：
                {editing ? (
                  <span className="mr-standards">
                    {content.standards.map((s, i) => (
                      <label key={s.category}>{s.category}
                        <input type="number" min={0} step={0.5} value={s.hours} aria-label={`${s.category}每项折算小时`}
                          onChange={(ev) => set("standards", content.standards.map((x, j) => (j === i ? { ...x, hours: Math.max(0, Number(ev.target.value) || 0) } : x)))} />
                        小时
                      </label>
                    ))}
                  </span>
                ) : (
                  ` ${content.standards.map((s) => `${s.category} ${s.hours} 小时/项`).join("，")}。`
                )}
              </li>
              {d.issues.first_response_count > 0 && <li>首次响应时间统计自接入工作台后的 {n(d.issues.first_response_count)} 个问题，自客户提问至我方首次回复。</li>}
            </ol>
          </div>
        )}
      </div>
    </article>
  );
}
