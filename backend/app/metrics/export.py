"""客户问题清单下载。明确列出给客户看的字段，避免把内部信息带出去。"""
import re
from collections import Counter
from io import BytesIO
from math import ceil
from unicodedata import east_asian_width

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .common import CHANNELS
from .issues import summarize

BLUE = "269EE5"


def _text(value):
    return ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value


def _row(sheet, values, *, header=False, index=None):
    index = index or sheet.max_row + 1
    for col, value in enumerate(values, 1):
        cell = sheet.cell(index, col, _text(value))
        if isinstance(cell.value, str):
            cell.data_type = "s"  # 客户原话以等号开头时也只显示为文字
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        if header:
            cell.fill = PatternFill("solid", fgColor=BLUE)
            cell.font = Font(bold=True, color="FFFFFF")
    if header:
        sheet.row_dimensions[index].height = 24


_ADDRESS = re.compile(r"(?:(?<![\d.A-Za-z])(?:\d{1,3}\.){3}\d{1,3}|\[IP\])(?::\d{1,5})?(?![\d.])")
_HIDDEN = re.compile(r"\[(?:账号|密码|手机号|邮箱)\](?:/\[密码\])?")  # 总表入库时已经打码的
_INTERNAL_LINK = re.compile(r"https?://[\w.-]*\bnetease\.com[^\s，。；）)]*", re.ASCII)  # 泡泡文档等，客户打不开


def _public_text(text, ep):
    # 有些人工填写的标题和处理结果里也提到了关联的 EP 编号。
    for number in (ep or "").split("、"):
        if number:
            text = text.replace(number, "相关事项")
    text = _INTERNAL_LINK.sub("", text).strip()
    # 客户原话、旧系统记录里常带内网 IP 和端口，清单可能被转给客户的其他部门。
    return _HIDDEN.sub("（略）", _ADDRESS.sub("（地址略）", text))


def _duration(value):
    if value is None:
        return "—"
    minutes, sec = divmod(value, 60)
    return (f"{int(minutes)} 分 " if minutes else "") + f"{sec:g} 秒"


def _lines(value, width):
    return sum(max(1, ceil(sum(2 if east_asian_width(c) in "WFA" else 1 for c in line) / (width - 2)))
               for line in (value or "").split("\n"))


def _detail(sheet, data, rows, totals, handler):
    columns = [("序号", 8), ("日期", 15), ("渠道", 16), ("产品", 15), ("模块", 18),
               ("问题类别", 16), ("问题描述", 42), ("处理结果", 46), ("状态", 14)]
    if handler:
        columns.append(("处理人", 14))
    columns.append(("工单编号", 21))
    for i, (_, width) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    title = f"{data['customer']} 售后问题处理清单（{data['start']} 至 {data['end']}）"
    unknown = f"，另有 {totals['unknown']} 个只登记了服务工时" if totals.get("unknown") else ""
    summary = (f"共 {totals['total']} 个问题，已解决 {totals['resolved']} 个，部分解决 {totals['partial']} 个，"
               f"待跟进 {totals['pending']} 个{unknown}；首次响应中位数 {_duration(totals['first_response_median'])}")
    for i, text in enumerate((title, summary), 1):
        _row(sheet, [text], index=i)
        sheet.merge_cells(start_row=i, start_column=1, end_row=i, end_column=len(columns))
        sheet.row_dimensions[i].height = 30 if i == 1 else 24
    sheet["A1"].font = Font(size=15, bold=True, color="14669C")
    _row(sheet, [name for name, _ in columns], header=True)
    sheet.freeze_panes = "A4"
    for i, r in enumerate(rows, 1):
        channel = CHANNELS.get(r["channel"], "—")  # 旧系统记录也是企业微信群里的，客户不需要知道来源
        values = [i, r["date"], channel, r["product"], r["module"], r["category"],
                  _public_text(r["summary"], r["ep"]), _public_text(r["resolution"], r["ep"]),
                  "—" if r["status"] == "未登记" else r["status"]]
        if handler:
            values.append(r["handler"])
        values.append(r["ticket"])
        _row(sheet, values, index=i + 3)
        lines = max(_lines(v, width) for v, (_, width) in zip(values[1:], columns[1:]))
        sheet.row_dimensions[i + 3].height = min(400, 17 * lines + 10)


def workbook(data, exclude, handler):
    rows = sorted((r for r in data["items"] if r["id"] not in exclude), key=lambda r: (r["at"], r["id"]))
    totals = summarize(rows)
    book = Workbook()
    book.active.title = "问题清单"
    _detail(book.active, data, rows, totals, handler)
    sheet = book.create_sheet("汇总")
    for col, width in zip("ABC", (32, 14, 14)):
        sheet.column_dimensions[col].width = width
    for name, groups in (("问题类别", totals["by_category"]), ("产品", totals["by_product"])):
        _row(sheet, [name, "数量", "占比"], header=True, index=1 if name == "问题类别" else sheet.max_row + 2)
        for group in groups:
            _row(sheet, [group["key"], group["count"], group["count"] / len(rows)])
            sheet.cell(sheet.max_row, 3).number_format = "0.0%"
    _row(sheet, ["月份", "数量"], header=True, index=sheet.max_row + 2)
    for month, count in sorted(Counter(r["date"][:7] for r in rows).items()):
        _row(sheet, [month, count])
    output = BytesIO()
    book.save(output)
    return output.getvalue()
