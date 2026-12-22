"""客户版 Word。指标、章节显示条件和文案与 report/calc.ts、ReportDoc.tsx 同步。"""
import base64
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from math import floor

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH as Align
from docx.image.image import Image as DocxImage
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from PIL import Image

from app.models import Channel
from .common import channel_name
from .report import support_hours

BLUE, DARK, GREY, INK = "2380C4", "14527D", "597389", "243C50"
FONT = "微软雅黑"
PNG = "data:image/png;base64,"
MAX_PNG = 3 * 1024 * 1024


def png(value):
    if not value.startswith(PNG) or len(value) > len(PNG) + MAX_PNG * 4 // 3:
        raise ValueError("图表格式或大小错误")
    raw = base64.b64decode(value[len(PNG):], validate=True)
    if len(raw) > MAX_PNG:
        raise ValueError("图片过大")
    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as image:
            image.verify()
        DocxImage.from_blob(raw)  # python-docx 也必须能识别 PNG 的尺寸和分辨率
    except Exception as exc:
        raise ValueError("无法解析 PNG") from exc
    return raw


def _round(v):
    return floor(v + .5)


def hours_text(v):
    value = _round(v) if v >= 100 else _round(v * 10) / 10
    return f"{value:,}".removesuffix(".0")


def _pct(v):
    rounded = _round(v * 100)
    if rounded == 100 and v < 1:
        return f"{floor(v * 1000) / 10:g}%"
    if rounded == 0 and v > 0:
        return "不到 1%"
    return f"{rounded}%"


def _duration(s):
    if s is None:
        return "—"
    if s < 60:
        return f"{_round(s)} 秒"
    if s < 3600:
        return f"{_round(s / 60)} 分钟"
    value, unit = (s / 3600, "小时") if s < 86400 else (s / 86400, "天")
    digits = "1" if 36000 <= s < 86400 else "0.1"
    return f"{Decimal(value).quantize(Decimal(digits), rounding=ROUND_HALF_UP)} {unit}"


def kpis(data, content):
    i, ops = data["issues"], data["ops"]
    hours = support_hours(data, content["standards"]) + ops["hours"]
    tasks = sum(t["count"] for t in ops["by_type"])
    latest = max(ops["upgrades"], key=lambda u: u["date"], default=None)
    groups, total, done = len(data["groups"]), i["total"], i["resolved"] + i["partial"]
    known = total - i.get("unknown", 0)
    count = i["first_response_count"]
    cards = [
        ("issues", "受理并处理问题", f"{total:,} 项", f"通过 {groups} 个服务群受理" if groups else "", total > 0),
        ("hours", "累计投入工时", f"约 {hours_text(hours)} 小时", f"约 {_round(hours / 8):,} 人天", hours > 0),
        ("first_response", "首次响应（中位数）", _duration(i["first_response_median"]),
         f"{_pct(i['first_response_within_10min'] / count)} 的问题 10 分钟内响应" if count else "",
         i["first_response_median"] is not None),
        ("ops_tasks", "运维保障任务", f"{tasks:,} 项",
         f"运维实际投入 {hours_text(ops['hours'])} 小时" if ops["hours"] else "", tasks > 0),
        ("upgrades", "版本升级", f"{len(ops['upgrades']):,} 次",
         f"最近升级至 {latest['to_version']}" if latest else "", bool(latest)),
        ("proactive", "主动服务与隐患排查", f"{len(ops['proactive']):,} 项",
         "客户未提出、我方主动发起", bool(ops["proactive"])),
        ("resolve", "已解决或已给出方案", _pct(done / known) if known else "—", f"共 {done:,} 项", known > 0),
        ("positive", "客户认可", f"{i['positive_feedback']:,} 次",
         "沟通中客户明确表示认可、感谢", i["positive_feedback"] > 0),
        ("team", "服务团队", f"{i['handlers']:,} 人", "技术支持、运维、研发协同", i["handlers"] > 0),
    ]
    for key, label, value, note, available in cards:
        if available and key not in content["hidden"]:
            override = content["kpi_text"].get(key, {})
            yield label, override.get("value") or value, override.get("note", note)


def _font(style, size, color, bold=False):
    style.font.name = FONT
    style.font.size = Pt(size)
    style.font.bold = bold
    style.font.color.rgb = RGBColor.from_string(color)
    style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), FONT)


def _shade(cell, color):
    shade = OxmlElement("w:shd")
    shade.set(qn("w:fill"), color)
    cell._tc.get_or_add_tcPr().append(shade)
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER


class _Writer:
    def __init__(self, customer, clean):
        self.clean = clean
        self.doc = Document()
        sec = self.doc.sections[0]
        sec.page_width, sec.page_height = Cm(21), Cm(29.7)
        sec.top_margin = sec.bottom_margin = sec.left_margin = sec.right_margin = Cm(2)
        sec.header_distance = sec.footer_distance = Cm(1)
        normal = self.doc.styles["Normal"]
        _font(normal, 10.5, INK)
        normal.paragraph_format.line_spacing = 1.2
        normal.paragraph_format.space_after = Pt(4)
        header = sec.header.paragraphs[0]
        header.alignment = Align.RIGHT
        self.run(header, customer + "售后维保服务报告", 9, GREY)
        footer = sec.footer.paragraphs[0]
        footer.alignment = Align.CENTER
        self.run(footer, "第", 9, GREY)
        footer.add_run(" ")
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), "PAGE")
        footer._p.append(field)
        footer.add_run(" ")
        self.run(footer, "页", 9, GREY)

    def run(self, p, text, size=10.5, color=INK, bold=False):
        _font(p.add_run(self.clean(str(text))), size, color, bold)

    def paragraph(self, text, size=10.5, color=INK, bold=False, *, style=None, before=0, keep=False):
        p = self.doc.add_paragraph(style=style)
        p.paragraph_format.space_before = Pt(before)
        p.paragraph_format.keep_with_next = keep
        self.run(p, text, size, color, bold)
        return p

    def table(self, widths):
        table = self.doc.add_table(rows=0, cols=len(widths))
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = False
        for col, width in zip(table.columns, widths):
            col.width = Cm(width)
        return table

    def grid(self, cards, columns):
        if not cards:
            return
        table = self.table([17 / columns] * columns)
        for offset in range(0, len(cards), columns):
            row = table.add_row()
            row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
            for cell, (label, value, note) in zip(row.cells, cards[offset:offset + columns]):
                _shade(cell, "EDF7FE" if columns == 3 else "F3F8FC")
                p = cell.paragraphs[0]
                p.paragraph_format.space_before = Pt(5)
                p.paragraph_format.space_after = Pt(1)
                self.run(p, label, 9, GREY)
                p = cell.add_paragraph()
                self.run(p, value, 14 if columns == 3 else 10.5, DARK, True)
                if note:
                    p.paragraph_format.space_after = Pt(1)
                    self.run(cell.add_paragraph(), note, 9, GREY)

    def rows(self, headers, widths, rows, *, numeric=False):
        table = self.table(widths)
        for idx, values in enumerate([headers, *rows]):
            row = table.add_row()
            props = row._tr.get_or_add_trPr()
            props.append(OxmlElement("w:cantSplit"))
            if not idx:
                props.append(OxmlElement("w:tblHeader"))
            for j, (cell, value) in enumerate(zip(row.cells, values)):
                _shade(cell, BLUE if not idx else ("F0F7FC" if idx % 2 else "FAFCFE"))
                p = cell.paragraphs[0]
                p.paragraph_format.space_before = p.paragraph_format.space_after = Pt(3)
                p.paragraph_format.keep_with_next = not idx
                if numeric and j == len(headers) - 1:
                    p.alignment = Align.RIGHT
                self.run(p, value, 9, "FFFFFF" if not idx else INK,
                         not idx or (headers[j] == "升级后"))

    def chart(self, title, raw):
        if raw:
            self.paragraph(title, 11, DARK, True, before=7, keep=True)
            p = self.doc.add_paragraph()
            p.alignment = Align.CENTER
            p.add_run().add_picture(BytesIO(raw), width=Cm(16))


def _months(issues):
    """服务期开头没有记录的月份不画（各客户的旧系统服务记录起始日期不同，最早 2025-09-08），和 ReportDoc.tsx 一样。"""
    months = issues["by_month"]
    first = next((j for j, m in enumerate(months) if m["count"] > 0), -1)
    return months[first:] if first > 0 else months, first > 0


def _analysis(w, issues, text, charts):
    if text:
        w.paragraph(text)
    months, _ = _months(issues)
    if len(months) > 1:
        peak = max(months, key=lambda m: m["count"])
        label = "每月受理问题数" + (f"　{int(peak['month'][5:7])} 月最多，{peak['count']:,} 项" if peak["count"] else "")
        w.chart(label, charts.get("monthly"))
    w.chart("问题类型分布", charts.get("categories"))
    # 模块只有工作台整理过的问题才有；占比太小时和类型数对不上，不放
    if sum(r["count"] for r in issues["by_module"]) >= max(10, issues["total"] * 0.3):
        w.rows(["产品", "模块", "问题数"], [5, 9, 3],
               [(r["product"], r["module"], f"{r['count']:,}") for r in issues["by_module"][:10]], numeric=True)


def _operations(w, ops, count, charts):
    upgrades = sorted(ops["upgrades"], key=lambda u: u["date"])
    tasks = sorted(ops["tasks"], key=lambda t: t["date"], reverse=True)
    lead = f"服务期内完成运维保障任务 {count:,} 项，运维实际投入 {hours_text(ops['hours'])} 小时"
    if upgrades:
        lead += f"，完成版本升级 {len(upgrades):,} 次"
    w.paragraph(lead + "。")
    if ops["by_type"]:
        w.chart("运维工时分布（小时）", charts.get("ops"))
    if upgrades:
        w.paragraph("版本升级记录", 11, DARK, True, before=8, keep=True)
        w.rows(["日期", "产品", "环境", "升级前", "升级后"], [3, 3, 3, 4, 4],
               [(u["date"], u["product"], u["environment"] or "—", u["from_version"] or "—", u["to_version"])
                for u in upgrades])
    if tasks:
        more = f"　最近 15 项，共 {len(tasks):,} 项" if len(tasks) > 15 else ""
        w.paragraph("运维任务明细" + more, 11, DARK, True, before=8, keep=True)
        w.rows(["日期", "类型", "事项", "环境", "工时"], [3, 3.2, 6.6, 2.6, 1.6],
               [(t["date"], t["type"], t["title"], t["environment"] or "—", hours_text(t["hours"]) if t["hours"] else "—")
                for t in tasks[:15]], numeric=True)


def _notes(w, data, content):
    labels = dict.fromkeys(channel_name(Channel(g["channel"])) for g in data["groups"])
    channels = f"（{'、'.join(labels)}）" if labels else ""
    ops = hours_text(data["ops"]["hours"])
    support = hours_text(support_hours(data, content["standards"]))
    standards = "，".join(f"{s['category']} {str(s['hours']).removesuffix('.0')} 小时/项"
                          for s in content["standards"])
    count = data["issues"]["first_response_count"]
    w.paragraph("口径说明", 11, DARK, True, before=10, keep=True)
    months, trimmed = _months(data["issues"])
    since = f"，服务期内的问题记录自 {months[0]['month'][:4]} 年 {int(months[0]['month'][5:7])} 月起" if trimmed else ""
    sources = "、".join(label for key, label in (("workbench", "工作台会话"), ("records", "旧系统服务记录"),
                                                ("workhours", "工时填报"), ("tickets", "工作台工单"))
                       if data["issues"].get(key)) or "服务群沟通记录"
    w.paragraph(f"1. 问题数据来自{sources}{channels}{since}，问题逐项明细见附件《问题处理清单》。", 9, GREY, keep=True)
    w.paragraph(f"2. 累计投入工时 = 运维任务工时 {ops} 小时 + 技术支持按问题类型折算工时 {support} 小时，"
                "一个人天按 8 小时计。" + (f"折算标准： {standards}。" if standards else ""), 9, GREY, keep=bool(count))
    if count:
        w.paragraph(f"3. 首次响应时间统计自接入工作台后的 {count:,} 个问题，自客户提问至我方首次回复。", 9, GREY)


def document(data, content, charts, clean):
    w = _Writer(data["customer"], clean)
    w.paragraph("售后维保服务报告", 10.5, BLUE, True, keep=True)
    w.paragraph(content["title"], 22, DARK, True, keep=True)
    w.paragraph(content["subtitle"], 12, GREY, keep=True)
    products = "、".join(data["profile"]["purchased"])
    w.grid([("服务对象", data["customer"] + (f"（{products}）" if products else ""), ""),
            ("服务期", f"{data['start']} 至 {data['end']}", ""),
            ("服务方", content["issuer"], ""), ("出具日期", content["report_date"], "")], 2)

    number = iter("一二三四五六")

    def section(key, title, present=True):
        if not present or "section:" + key in content["hidden"]:
            return False
        w.paragraph(next(number) + "、" + title, 15, DARK, True, style="Heading 1", before=13, keep=True)
        return True

    if section("overview", "服务概览"):
        if content["overview"]:
            w.paragraph(content["overview"])
        w.grid(list(kpis(data, content)), 3)
    if section("analysis", "服务内容分析", data["issues"]["total"]):
        _analysis(w, data["issues"], content["analysis"], charts)
    ops = data["ops"]
    count = sum(t["count"] for t in ops["by_type"])
    if section("ops", "运维保障工作", count or ops["upgrades"]):
        _operations(w, ops, count, charts)
    if section("highlights", "重点服务事项", content["highlights"]):
        for j, item in enumerate(content["highlights"], 1):
            w.paragraph(f"{j}. {item['title']}　{item['date']}", 11, BLUE, True, before=6, keep=True)
            for key, label in (("background", "背景"), ("action", "处理"), ("result", "成效")):
                p = w.paragraph(label, 10.5, DARK, True, keep=key != "result")
                p.paragraph_format.space_after = Pt(2)
                p.add_run("　")
                w.run(p, item[key])
    if section("proactive", "主动服务与隐患排查", content["proactive"]):
        for text in content["proactive"]:
            w.paragraph(text, style="List Bullet")
    if section("suggestions", "下一年度服务建议", content["suggestions"]):
        for j, item in enumerate(content["suggestions"], 1):
            w.paragraph(f"{j}. {item['title']}", 11, BLUE, True, before=5, keep=True)
            w.paragraph(item["text"])
    if content["closing"]:
        w.paragraph(content["closing"], before=12)
    if "section:notes" not in content["hidden"]:
        _notes(w, data, content)
    out = BytesIO()
    w.doc.save(out)
    return out.getvalue()
