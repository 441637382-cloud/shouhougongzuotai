"""用假的鼠标键盘、剪贴板和识字结果，检查 WeComDriver 的发送步骤和各项核对（真机测试见使用说明）。"""

import re
import sys
import types
from pathlib import Path

import pytest

from wecom_agent import ui
from wecom_agent import __main__ as agent_cli
from wecom_agent.config import UIConfig
from wecom_agent.runner import SendResult
from wecom_agent.ui import OcrLine, Rect, WeComDriver

RECT = Rect(0, 0, 1000, 800)
CFG = UIConfig(search_x=0.15, search_y=0.05, input_x=0.6, input_y=0.9,
               header_left=0.3, header_top=0.0, header_right=0.8, header_bottom=0.1,
               results_left=0, results_top=0.07, results_right=0.3, results_bottom=1,
               require_member_count=True, calibrated=True, search_wait=0, open_wait=0)


HEADER = RECT.box(CFG.header_left, CFG.header_top, CFG.header_right, CFG.header_bottom)


class Frame(tuple):
    """假截图：比较起来就是个元组，但也能像 PIL 的图那样裁一块（找图片时只认正中一竖条要裁图）。"""

    size = (700, 592)

    def crop(self, area):
        return self


class FakeChat:
    """模拟企业微信：搜索框、当前打开的群、各群输入框、已发出的消息。"""

    def __init__(self, groups):
        self.groups = groups  # 群名 -> 人数
        self.current = "别的群"
        self.focus = None
        self.search = ""
        self.inputs: dict[str, object] = {}  # 文字，或 ("图片"/"文件", 文件名)
        self.sent: list[tuple[str, object]] = []
        self.clipboard: tuple[str, object] = ("text", "")
        self.paste_media_broken = False
        self.selected = False
        self.input_broken = False
        self.send_broken = False
        self.switch_before_send = None
        self.truncate_at = None  # 搜索结果里群名超过这么多字就显示成「开头一截 + 省略号」
        self.ellipsis = "…"
        # 这个号给群设的备注：群名 -> 备注。搜真群名搜得到，但搜索结果、聊天标题都只显示备注（真机 12-07）
        self.remarks: dict[str, str] = {}
        self.extra_results: list[str] = []  # 搜索结果里多出来的几行（如按群成员搜到的群下面的「包含：某人」）
        # 搜索结果右边显示的时间（群名 -> 「41分钟前」）；time_joined：识字把它和群名拼成了一段（真机 12-09）
        self.result_times: dict[str, str] = {}
        self.time_joined = False
        self.count_apart = False  # 识字把人数和「外部」认成单独一段（真机 12-22）
        self.seq = 0  # 剪贴板修改次数
        self.popup = None  # 搜索下拉面板在屏幕上的位置；None = 这个版本没有单独的面板
        self.list_rows: list[OcrLine] = []  # 左侧会话列表里、没被搜索面板盖住的行
        self.header_reads = 0  # 标题识字了几次
        # @ 群成员
        self.members: list[str] = []  # @ 成员列表里显示的各行（外部联系人后面带来源标签，如「张三@微信」）
        self.at_query: str | None = None  # 成员列表开着时：@ 后面已经输入的筛选文字
        self.at_keys = {"unicode", "shift2"}  # 哪种按键打出的 @ 能弹出成员列表
        self.at_space = "\u2005"  # 选中成员后企业微信加在名字后面的空格
        self.at_insert = None  # 选中成员后插进输入框的名字（None = 和列表里的名字一样）
        self.at_closes_when_empty = False  # 筛选字筛不出人时成员列表自己收起（真机 12-17 #71）
        self.at_box = (500, 500, 700, 700)
        # 真机 12-07：打 @ 时弹出的列表窗口在输入名字后就看不见了，筛好的列表换了一个新窗口显示
        self.at_list_moves = False
        self.at_moved = False
        self.at_ignores_esc = False  # 成员列表按 Esc 也收不起来
        # 接下来几次粘贴被企业微信右边的网页侧边栏拿走（真机 12-07 单聊：侧边栏加载完把键盘拿走了）
        self.sidebar_steals = 0
        self.sidebar_text: list[str] = []
        # 真机 12-07：引用别人的消息后输入框开头有自动加的「@名字」，点一下输入框光标跑到它前面
        self.click_caret_home = False
        self.caret_home = False
        self.picked: list[str] = []  # 在成员列表里点中过谁
        self.messages = {group: [] for group in groups}
        self.recall_menu = None
        self.recall_clicks = []
        self.recall_order = []
        self.cover = None  # 盖在企业微信上面的别的程序（如 "POPO"）；None = 没有被挡住
        self.stray: dict = {}  # 企业微信多弹出来的窗口（如全局搜索）
        self.stray_on_click = 0  # 接下来几次点搜索结果会弹出全局搜索窗口
        self.stray_ignores_esc = False
        self.thief = None  # 键盘现在在哪个别的程序（如 "POPO"）；None = 在企业微信
        self.steal_on_at = 0  # 接下来打出的几个 @ 一打完键盘就被抢走（真机 12-03：发送电脑上有人在用 POPO）
        self.thief_sticky = False  # 键盘被抢走后切不回来（一直有人在用）
        self.leaked: list[object] = []  # 键盘不在企业微信时按出去的键：应当一个都没有
        self.search_dead = False  # 搜索框点了没反应（如弹了提示框、卡住）
        # 引用：各群输入框上引用着的消息；点「引用」没反应；去掉引用要按的键；发出的引用回复
        self.quoted: dict[str, dict] = {}
        self.quote_broken = False
        self.drop_by = "delete"  # 真机：全选、删除会把引用条一起删掉
        self.quote_sent: list[tuple[str, str, str]] = []
        self.menu_quote = True  # 右键菜单里有没有「引用」
        self.menu_misses = 0  # 接下来几次识字认不出菜单里的「引用」（真机 12-03 虚拟机：菜单里明明有）
        self.results_hidden = False  # 搜索结果没显示出来（慢的电脑上搜索还没出结果），左边还是会话列表
        self.on_list_read = None  # 整列识字时调用（模拟识字期间来了新消息、会话列表重新排序）
        self.quote_delay = 0  # 点「引用」后输入框要看几次才出现引用条（真机要一秒多）
        # 真机 12-22：单聊里、引用自己发的，没有自动加的「@名字」，引用条是一条空灰条，放了字也不显示原话
        self.auto_at = True
        self.input_drops = ""  # 输入框会丢掉的字符
        self.max_chars = None  # 超过这么多字按发送键就弹「字数超出限制」的框（真机 12-23）
        self.too_long = False  # 框开着：点别处、按键都没反应
        self.too_long_clicks = []
        self.readable = None  # 识字的字表；None = 不知道
        self.sheet_prompts = 0  # 接下来几次粘贴文件会弹出劝人转在线表格的说明（真机 12-23 客服电脑3）
        self.sheet_prompt = False  # 说明开着：点别处、按别的键都没反应
        self.sheet_clicks = []
        self.sheet_sends = True  # 点「使用原文件」直接发出去（真机 12-23）；False = 只放进输入框
        self.bar_blank = False
        self.mouse = (0, 0)
        self.hover_card = None  # 鼠标停在聊天里的引用块上弹出的浮框里的字：盖住输入框，挪开鼠标就没了（真机 12-23）
        self.moves_after_quote = 0  # 点了「引用」后聊天又挪动了多少像素（右键时正在滚动、来了新消息）
        self.wrong_neighbor = False  # 右键点中的是上面那一条（真机 12-03：滚动没停稳）
        # 翻屏：消息带 dist（气泡下沿离聊天最底部多少像素）时才看位置，其余的一直看得见
        self.offset = 0  # 现在往上翻了几格
        self.top = None  # 最多能往上翻几格（再往上就是群里最早的消息，滚轮滚了也不动）；None = 翻不到头
        self.notch_px = 200  # 滚轮一格滚多少像素（真机 12-03 约 200）
        self.chat_height = 832  # 聊天区多高（真机 12-03）
        # 右键过的那条聊天消息一直选中着：输入框空的时候按 ctrl+c 复制的是它（真机 12-03）
        self.chat_selected = None
        self.copies_chat_selection = True
        # 真机 12-04：右键点在消息里蓝色的「@名字」上不弹菜单；这时按 Esc 企业微信缩进托盘，前台只剩桌面
        self.at_names_dead = False
        self.esc_hides = False
        self.decor = 0  # 聊天区里和消息无关的东西变了几次（真机：滚动条淡出）
        # 右键前复查发现画面变了时，要点的那条消息本身是不是也挪了（来了新消息、还在滚动 = 挪了）
        self.spot_moves = True

    def scroll(self, amount):
        if amount > 0:
            self.offset = self.offset + 1 if self.top is None else min(self.offset + 1, self.top)
        else:
            self.offset = max(0, self.offset - 1)

    def visible(self, message):
        if "dist" not in message:
            return True
        top = self.offset * self.notch_px
        return top <= message["dist"] and message["dist"] + 60 <= top + self.chat_height

    # 鼠标键盘
    def refocus(self):
        """把企业微信切回前台 / 点企业微信：键盘回到企业微信（一直有人在用时切不回来）。"""
        if not self.thief_sticky:
            self.thief = None
        return self.thief is None

    # 真机 12-23 客服电脑1 认出来的样子
    TOO_LONG_BOX = (460, 287, 820, 465)
    TOO_LONG = [OcrLine("提示", 626, 299, 654, 314), OcrLine("字数超出限制无法发出，是否需将消息转为智能", 504, 357, 775, 369),
                OcrLine("文档发出？", 504, 376, 561, 389), OcrLine("确认发送", 633, 430, 683, 443), OcrLine("取消", 737, 430, 763, 444)]

    # 真机 12-23 客服电脑3 认出来的样子
    SHEET_BOX = (0, 0, 1280, 752)
    SHEET = [OcrLine("某客户-有数项目群", 326, 29, 475, 47), OcrLine("发送到聊天", 502, 244, 579, 260),
             OcrLine("你可能需要多人填写，转为在线表格一起编辑，", 503, 280, 767, 294),
             OcrLine("20.2KB", 514, 389, 552, 401), OcrLine("转为在线表格", 599, 450, 679, 466),
             OcrLine("使用原文件", 613, 489, 668, 502)]

    def popups(self):
        if self.sheet_prompt:
            return {68: ("WDialog", self.SHEET_BOX)}
        if self.too_long:
            return {66: ("PerryShadowWnd", (448, 275, 832, 477)), 67: ("WeWorkMessageBoxFrame", self.TOO_LONG_BOX)}
        if self.at_query is not None:
            return self.at_windows()
        return {88: ("Menu", (590, 290, 680, 440))} if self.recall_menu is not None else dict(self.stray)

    def send_sheet(self):
        self.sent.append((self.current, self.sheet_file))
        self.messages[self.current].append({"kind": "文件", "value": self.sheet_file[1], "own": True})

    def move(self, x, y):
        self.mouse = (x, y)

    def hovering(self):
        return self.hover_card and self.current in self.quoted and self.mouse[1] < RECT.point(CFG.input_x, CFG.input_y)[1]

    def click(self, x, y):
        self.mouse = (x, y)
        self.refocus()
        if self.sheet_prompt:
            hit = [ln.text for ln in self.SHEET if ln.center == (x, y)]
            self.sheet_clicks += hit
            if hit == ["使用原文件"]:
                self.sheet_prompt = False
                if self.sheet_sends:
                    self.send_sheet()
                else:
                    self.inputs[self.current] = self.sheet_file
            return
        if self.too_long:
            self.too_long_clicks += [ln.text for ln in self.TOO_LONG if ln.center == (x, y)]
            self.too_long = "取消" not in self.too_long_clicks[-1:]
            return
        if self.recall_menu is not None:
            for line in self.menu_lines():
                if line.center == (x, y):
                    self.recall_clicks.append(line.text)
                    if line.text == "撤回":
                        message = self.recall_menu
                        self.recall_order.append(message["value"])
                        message.update(kind="系统", value="你撤回了一条消息")
                    if line.text == "引用" and not self.quote_broken:
                        message = self.recall_menu
                        self.quoted[self.current] = message
                        self.focus = "input"
                        if self.auto_at and not message.get("own", True):  # 引用别人的消息：企业微信自动在输入框里 @ 他
                            self.inputs[self.current] = "@" + message.get("sender", "") + self.at_space
                    self.recall_menu = None
                    return
        if self.at_query is not None:
            for line in self.at_lines():
                if line.x0 <= x <= line.x1 and line.y0 <= y <= line.y1:  # 点在这一行上（不一定是正中）
                    # 成员列表一行：名字后面可能带来源（「张三@微信」「@ @微信」——群昵称就叫「@」的人）
                    name = re.sub(r"\s*@[^@]*$", "", line.text) or line.text
                    text = self.inputs.get(self.current, "")
                    typed = "@" + self.at_query
                    if text.endswith(typed):
                        text = text[: -len(typed)]
                    self.inputs[self.current] = text + "@" + (self.at_insert or name) + self.at_space
                    self.picked.append(name)
                    self.at_query = None
                    return
            self.at_query = None
        if (x, y) == RECT.point(CFG.search_x, CFG.search_y):
            self.focus = None if self.search_dead else "search"
        elif (x, y) == RECT.point(CFG.input_x, CFG.input_y):
            self.focus = "input"
            self.caret_home = self.click_caret_home and bool(self.inputs.get(self.current))
        else:
            for line in self.list_rows:
                if line.center == (x, y):  # 点中会话列表里的一行：打开那个群
                    self.current = line.text.split("(")[0]
                    self.focus = None
                    self.chat_selected = None
                    self.search = ""
                    self.selected = False
                    return
            for line in self.result_lines():
                if line.center == (x, y):
                    if self.stray_on_click:
                        # 真机 12-03：点了搜索结果，弹出的是「全局搜索」大窗口，盖住了聊天标题
                        self.stray_on_click -= 1
                        self.stray = {77: ("SearchWnd", (300, 0, 1000, 800))}
                        return
                    shown = line.text.split("(")[0]
                    self.current = next((g for g in self.groups if self._shown(self._display(g)) == shown), shown)
                    self.focus = None
                    self.chat_selected = None
        self.selected = False

    def press(self, key):
        if self.thief:
            self.leaked.append(key)
            return
        if self.sheet_prompt:
            self.sheet_prompt = key != "esc"
            return
        if self.too_long:
            assert key != "enter", "提示框开着时按回车会点到「确认发送」"
            return
        if key == "enter" and self.max_chars and len(self.inputs.get(self.current, "") or "") > self.max_chars:
            self.too_long = True
            return
        if key == "esc" and self.stray and not self.stray_ignores_esc:
            self.stray = {}
            return
        if key == "esc" and self.recall_menu is not None:
            self.recall_menu = None
            return
        if key == "esc" and self.at_query is not None:
            if self.at_ignores_esc:
                return
            self.at_query = None
            self.selected = False
            return
        if key == "esc" and self.esc_hides and self.focus != "search":
            self.cover = "explorer"  # 什么都没弹着时按 Esc：企业微信缩进托盘（真机 12-04）
            return
        if key == "enter" and self.at_query is not None:
            # 成员列表弹着时按回车：选中列表里第一个人，消息没发出去（真机 12-04）
            rows = self.at_lines()
            if rows:
                self.click(*rows[0].center)
            self.at_query = None
            return
        if key == "backspace" and self.focus == "input":
            text = self.inputs.get(self.current, "")
            if not text and not self.selected and self.drop_by == "backspace":
                self.quoted.pop(self.current, None)
            self.inputs[self.current] = "" if self.selected else text[:-1]
        if key == "delete" and self.selected:
            self._set("")
            if self.focus == "input" and self.drop_by == "delete":
                self.quoted.pop(self.current, None)
        if key == "enter" and self.focus == "input" and not self.send_broken:
            if self.switch_before_send:
                self.current = self.switch_before_send
            text = self.inputs.get(self.current, "")
            if text:
                self.sent.append((self.current, text))
                self.inputs[self.current] = ""
                if self.current in self.quoted:
                    self.quote_sent.append((self.current, text, self.quoted.pop(self.current)["value"]))
        if key == "esc":
            self.search = ""
            if self.drop_by == "esc":
                self.quoted.pop(self.current, None)
        self.selected = False

    def type(self, text, way="unicode"):
        """逐字输入（Unicode 键盘消息，或 Shift+2 打出的 @）。"""
        if self.thief:
            self.leaked.append(text)
            return
        if self.focus != "input":
            return
        text_now = self.inputs.get(self.current, "")
        if self.selected or not isinstance(text_now, str):
            text_now = ""
        self.selected = False
        for ch in text:
            if self.at_query is not None:
                self.at_query = None if ch.isspace() else self.at_query + ch
                self.at_moved = self.at_list_moves and bool(self.at_query)
                if self.at_closes_when_empty and self.at_query and not any(self.at_query in m for m in self.members):
                    self.at_query = None
            text_now += ch
            if ch == "@" and way in self.at_keys:
                self.at_query = ""
                self.at_moved = False
        self.inputs[self.current] = text_now
        if "@" in text and self.steal_on_at:
            # 打完 @ 键盘就被别的程序抢走：成员列表一闪就关了
            self.steal_on_at -= 1
            self.thief, self.at_query = "POPO", None

    def at_windows(self):
        """成员列表开着时企业微信多出来的窗口：列表外面套着画阴影的窗口（合起来的范围是成员列表）。"""
        if self.at_moved:
            return {198: ("DuiMenuWnd", self.at_box)}
        shadow = (self.at_box[0] - 10, self.at_box[3], self.at_box[2] + 10, self.at_box[3] + 10)
        return {98: ("PerryShadowWnd", shadow), 99: ("DuiMenuWnd", self.at_box)}

    def at_lines(self):
        rows = [m for m in self.members if (self.at_query or "") in m]
        return [OcrLine(m, 510, 510 + 30 * i, 650, 530 + 30 * i) for i, m in enumerate(rows)]

    def hotkey(self, *keys):
        if self.thief:
            self.leaked.append(keys)
            return
        if self.sheet_prompt:
            return
        if self.too_long:
            return
        if keys == ("shift", "2"):
            self.type("@", way="shift2")
        elif keys == ("ctrl", "a"):
            self.selected = True
        elif keys == ("ctrl", "end"):
            self.selected = self.caret_home = False
        elif keys == ("ctrl", "v"):
            kind, value = self.clipboard
            if kind == "文件" and self.focus == "input" and self.sheet_prompts:
                self.sheet_prompts -= 1
                self.sheet_prompt, self.sheet_file = True, (kind, value)
                return
            if self.sidebar_steals and self.focus == "input":
                self.sidebar_steals -= 1
                self.focus = "sidebar"
                self.sidebar_text.append(value)
                return
            if kind == "text" and not (self.focus == "input" and self.input_broken):
                if self.focus == "input":
                    value = "".join(ch for ch in value if ch not in self.input_drops)
                text_now = self.inputs.get(self.current, "")
                # 粘贴插在光标处（光标总在末尾）；全选时替换掉选中的内容
                if self.focus == "input" and not self.selected and isinstance(text_now, str):
                    value = value + text_now if self.caret_home else text_now + value
                self._set(value)
                if self.focus == "input" and value.endswith("@") and self.at_keys:
                    self.at_query = ""  # 粘贴完光标停在 @ 后面：企业微信也会弹出成员列表（真机 12-04）
            elif kind != "text" and self.focus == "input" and not self.paste_media_broken:
                self._set((kind, value))
        elif keys == ("ctrl", "c") and self.selected and self.focus == "input":
            value = self.inputs.get(self.current, "")
            if not value and self.chat_selected and self.copies_chat_selection:
                value = self.chat_selected
            if isinstance(value, tuple):
                self.clipboard = value
            elif value:
                self.clipboard = ("text", value)
            if value:
                self.seq += 1
        else:
            self.selected = False

    def _set(self, text):
        if self.focus == "search":
            self.search = text
        elif self.focus == "input":
            self.inputs[self.current] = text

    def _display(self, group):
        return self.remarks.get(group, group)

    def _shown(self, group):
        if self.truncate_at and len(group) > self.truncate_at:
            return group[:self.truncate_at] + self.ellipsis
        return group

    def result_lines(self):
        if self.results_hidden:
            return []
        hits = [g for g in self.groups if self.search and (self.search in g or self.search in self._display(g))]
        label = {g: self._shown(self._display(g)) + (f"({self.groups[g]})" if self.groups[g] else "") for g in hits}
        rows = [label[g] for g in hits] + (self.extra_results if hits else [])
        lines = []
        for i, text in enumerate(rows):
            y0, y1 = 100 + 40 * i, 120 + 40 * i
            when = self.result_times.get(hits[i]) if i < len(hits) else None
            if when and self.time_joined:
                lines.append(OcrLine(f"{text} {when}", 20, y0, 300, y1))
                continue
            if self.count_apart and "(" in text:
                text, count = text.split("(")
                lines.append(OcrLine(f"({count}外部", 205, y0 + 1, 235, y1))
            lines.append(OcrLine(text, 20, y0, 200, y1))
            if when:
                lines.append(OcrLine(when, 240, y0 + 1, 300, y1 - 1))
        return lines

    def frame(self, box):
        """这块区域现在的样子（代替截图）。"""
        if box == self.at_box:
            return Frame(("成员列表", self.at_query, tuple(line.text for line in self.at_lines())))
        if box == HEADER:
            return Frame(("标题", self.current))
        if box[1] > 500 and box[3] == 800 and box[0] == 300:  # 输入框那块：只看输入框里的字和引用条
            return Frame(("输入框", self.current, repr(self.inputs.get(self.current) or ""),
                          repr(self.quoted.get(self.current)), self.hovering() and self.hover_card))
        # decor：和消息无关的变化（真机：翻屏后滚动条过一会儿淡出）
        return Frame((box, self.search, self.current, repr(self.inputs), len(self.sent),
                      repr(self.messages.get(self.current)), repr(self.quoted.get(self.current)), self.offset,
                      repr(self.list_rows), self.decor))

    def message_lines(self, box):
        rows = []
        for index, message in enumerate(self.messages.get(self.current, [])):
            x0, x1 = self.span(message)
            y = 150 + index * 70 + (self.moves_after_quote if self.current in self.quoted else 0)
            if message["kind"] == "图片" or not self.visible(message):
                continue
            if message["kind"] == "时间":  # 时间分隔线：在聊天区正中
                line = OcrLine(message["value"], 620, y, 680, y + 18)
                if box[0] <= line.center[0] <= box[2] and box[1] <= line.center[1] <= box[3]:
                    rows.append(line)
                continue
            # shown：企业微信里显示的样子和存档原话不一样时（如「@名字(名字)」），按显示的识字
            for i, text in enumerate(message.get("shown", message["value"]).split("\n")):
                line = OcrLine(text, x0, y + i * 22, x1, y + i * 22 + 18)
                if box[0] <= line.center[0] <= box[2] and box[1] <= line.center[1] <= box[3]:
                    rows.append(line)
        return rows

    def menu_lines(self):
        labels = (["复制", "转发"] + (["引用"] if self.menu_quote else []) + ["多选"]
                  + ([] if self.recall_menu.get("expired") or not self.recall_menu.get("own", True) else ["撤回"]))
        return [OcrLine(label, 600, 300 + i * 30, 660, 320 + i * 30) for i, label in enumerate(labels)]

    @staticmethod
    def span(message):
        """消息气泡里文字的左右边缘。长消息（wide）占满整行：自己发的伸到最右，别人发的从最左开始。"""
        own = message.get("own", True)
        if message.get("left"):  # 从消息区左边多少像素写起
            return (300 + message["left"], 300 + message["left"] + 220)
        if message.get("wide"):
            return (393, 965) if own else (350, 780)
        return (770, 890) if own else (350, 470)

    @staticmethod
    def on_at_name(message, x):
        """x 落在消息第一行开头那个「@名字」上（按字宽估：汉字算两个）。"""
        import unicodedata

        line = message["value"].split("\n")[0]
        found = re.match(r"[@＠]\S+", line)
        if not found:
            return False
        width = lambda t: sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in t)  # noqa: E731
        x0, x1 = FakeChat.span(message)
        return x <= x0 + (x1 - x0) * width(found.group()) / width(line)

    def right_click(self, x, y):
        messages = self.messages.get(self.current, [])
        for index, message in enumerate(messages):
            x0, x1 = self.span(message)
            if x0 <= x <= x1 and 150 + index * 70 <= y <= 200 + index * 70 and self.visible(message):
                if self.at_names_dead and self.on_at_name(message, x):
                    return  # 点在 @ 名字上：不弹菜单
                self.recall_menu = messages[index - 1] if self.wrong_neighbor and index else message
                self.chat_selected = self.recall_menu["value"]
                self.focus = "chat"  # 右键过聊天里的消息：键盘在聊天记录上，不在输入框里（真机 12-03）
                return

    def locate_image(self, box, frame, path):
        for index, message in reversed(list(enumerate(self.messages.get(self.current, [])))):
            y = 150 + index * 70
            if (message["kind"] == "图片" and message["value"] == path.name and message.get("own", True)
                    and box[1] <= y + 10 <= box[3]):
                return (770, y, 890, y + 20)
        return None

    def copy(self, kind, value):
        self.clipboard = (kind, value)
        self.seq += 1

    def ocr(self, box, image=None, like=None):
        if box == self.TOO_LONG_BOX and self.too_long:
            return list(self.TOO_LONG)
        if box == (420, 176, 860, 576) and self.sheet_prompt:  # 正中那张卡片
            return list(self.SHEET)
        if box == self.at_box:
            return self.at_lines() if self.at_query is not None else []
        if box == HEADER:
            self.header_reads += 1
            if self.stray:
                return []  # 被全局搜索窗口顶上的空白条盖住，认不出字
            count = self.groups.get(self.current)
            return [OcrLine(self._display(self.current) + (f"({count})" if count else ""), HEADER[0] + 30, 20, 600, 40)]
        if box[1] > 500 and box[3] == 800 and box[0] == 300:  # 输入框那块：引用条（只有原话）和自动加的「@名字」
            q = self.quoted.get(self.current)
            if self.hovering():
                return [OcrLine(self.hover_card, 420, 620, 720, 640)]
            if not q:
                return []
            if self.quote_delay:
                self.quote_delay -= 1
                return []
            # bar：引用条上实际显示的字（真机：长消息只显示一段）；图片的引用条是缩略图，上面没字
            bar = q.get("bar", "" if q["kind"] == "图片" else q.get("shown", q["value"]))
            if self.bar_blank:
                bar = ""
            lines = [OcrLine(bar.replace("\n", ""), 320, 640, 600, 660)] if bar else []
            text = self.inputs.get(self.current, "")
            if isinstance(text, str) and text.startswith("@"):
                lines.append(OcrLine(text.split(self.at_space)[0], 320, 680, 400, 700))
            return lines
        if self.recall_menu is not None and box[0] >= 100 and box[1] != 80:
            if self.menu_misses:
                self.menu_misses -= 1
                return [ln for ln in self.menu_lines() if ln.text != "引用"]
            return self.menu_lines()
        # 聊天区：整块，或找图片时只认的正中那一竖条
        if 300 <= box[0] and box[2] <= 1000 and box[1] >= 80 and box[3] > 600:
            return self.message_lines(box)
        if box == self.popup:
            return self.result_lines()
        lines = self.result_lines() + self.list_rows  # 整列：搜索结果 + 露出来的会话列表
        if self.on_list_read:
            self.on_list_read()
        return lines


@pytest.fixture(params=["快办法核对输入框", "慢办法核对输入框"])
def chat(monkeypatch, request):
    fake = FakeChat({"某客户-有数项目群": 23, "某客户-有数项目群二期": 8, "张三": None})
    gui = types.SimpleNamespace(click=fake.click, press=fake.press, hotkey=fake.hotkey,
                                rightClick=fake.right_click, moveTo=fake.move, scroll=fake.scroll,
                                FailSafeException=type("FailSafe", (Exception,), {}))
    clip = types.SimpleNamespace(
        set_text=lambda t: fake.copy("text", t),
        get_text=lambda: fake.clipboard[1] if fake.clipboard[0] == "text" else None,
        set_image=lambda p: fake.copy("图片", p.name),
        set_files=lambda ps: fake.copy("文件", ps[0].name),
        sequence=lambda: fake.seq,
    )
    clock = [0.0]
    monkeypatch.setattr(ui, "desktop_locked", lambda: False)
    monkeypatch.setattr(ui, "find_main_window", lambda cfg: (types.SimpleNamespace(pid=1, hwnd=1), "ok"))
    monkeypatch.setattr(ui, "cover_at", lambda win, points, topmost_only=False: fake.cover)
    monkeypatch.setattr(ui, "focus_owner", lambda win: fake.thief)
    monkeypatch.setattr(ui, "_foreground", lambda hwnd: fake.refocus())
    monkeypatch.setattr(ui, "type_unicode", fake.type)
    # 真机上成员列表外面套着画阴影的窗口：打 @ 后多出来两个窗口，合起来的范围是成员列表
    monkeypatch.setattr(ui, "list_popups", lambda pid, main: fake.popups())
    monkeypatch.setattr(ui, "close_window", lambda hwnd: fake.stray.pop(hwnd, None))
    monkeypatch.setattr(ui, "popup_box", lambda hwnds: fake.at_box if fake.at_query is not None
                        and set(hwnds) & set(fake.at_windows()) else None)
    monkeypatch.setattr(ui, "changed_box", lambda a, b: fake.changed)
    fake.changed = None  # 打 @ 前后聊天区画面变了的范围（相对聊天区）
    monkeypatch.setattr(ui, "find_search_popup", lambda pid: fake.popup if fake.search else None)
    monkeypatch.setattr(ui, "describe_windows", lambda pid: "MainWnd@0,0,1280x752")
    monkeypatch.setattr(ui, "window_alive", lambda win: True)
    monkeypatch.setattr(ui, "prepare_window", lambda win, cfg: RECT)
    monkeypatch.setattr(ui, "save_screen", lambda tag, **kw: None)
    monkeypatch.setattr(ui, "save_screen_later", lambda tag, *args: None)
    monkeypatch.setattr(ui, "differs", lambda a, b: a != b)
    monkeypatch.setattr(ui, "same_pixels", lambda a, b: a == b)
    # 右键前复查：画面变了时，要点的那条消息和它上下一圈有没有变（假画面裁不出一块来比，按开关走）
    monkeypatch.setattr(ui, "spot_still", lambda box, a, b, location: not fake.spot_moves)
    # 引用条是空的时：输入框里有没有空条、右键选中的是不是要引用的那条（选中的那条变了底色）
    monkeypatch.setattr(ui, "blank_bar", lambda now, base: now != base and fake.bar_blank and not fake.quote_delay
                        and fake.current in fake.quoted)
    monkeypatch.setattr(ui, "spot_marked", lambda box, a, b, location: any(
        m["value"] == fake.chat_selected and location[1] == 150 + i * 70 + (fake.moves_after_quote if fake.quoted else 0)
        for i, m in enumerate(fake.messages[fake.current])))
    # 假时钟：等待不真的花时间，但“最多等多久”的逻辑照常走
    monkeypatch.setattr(ui.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(ui.time, "monotonic", lambda: clock[0])
    driver = WeComDriver.__new__(WeComDriver)
    driver.gui, driver.cfg = gui, CFG
    driver.ocr = types.SimpleNamespace(read=fake.ocr, spent=0.0, readable=lambda: fake.readable)
    driver.clip = clip
    driver._reset()
    driver._grab = lambda *boxes: [fake.frame(b) for b in boxes]
    # 快办法：认得出剪贴板是企业微信写的；慢办法：认不出，退回用占位文字读输入框
    driver._copied_by_wecom = lambda: request.param.startswith("快")
    fake.driver = driver
    fake.fast = request.param.startswith("快")
    return fake


def test_sends_to_exact_group_only(chat):
    # 搜「某客户-有数项目群」会同时搜出「…二期」，只能点完全同名的那个
    r = chat.driver.send("某客户-有数项目群", "您好，\n请清理缓存")
    assert r.ok, r.error
    assert chat.sent == [("某客户-有数项目群", "您好，\n请清理缓存")]


def recall_messages(chat, messages, content, files=None):
    chat.messages["某客户-有数项目群"] = messages
    chat.driver._locate_image = chat.locate_image
    return chat.driver.recall("某客户-有数项目群", content, files)


@pytest.mark.parametrize("content", ["请清理缓存", "@张三 您好", "第一行内容\n第二行内容"])
def test_recall_text(chat, content):
    result = recall_messages(chat, [{"kind": "文字", "value": content}], content)
    assert result.ok and result.recalled == ["文字"]
    assert chat.recall_clicks == ["撤回"]


def test_recall_only_own_and_latest(chat):
    messages = [{"kind": "文字", "value": "相同内容", "own": False},
                {"kind": "文字", "value": "相同内容"},
                {"kind": "文字", "value": "相同内容"}]
    result = recall_messages(chat, messages, "相同内容")
    assert result.ok and [m["kind"] for m in messages] == ["文字", "文字", "系统"]


def test_recall_quoted_reply_with_auto_at(chat):
    # 真机 12-23：引用别人的回复，企业微信在前面自动加了「@名字」；两个字的「好的」也只撤 @ 对了人的那条
    messages = [{"kind": "文字", "value": "@样本甲 好的"}, {"kind": "文字", "value": "@样本乙丙 好的"}, {"kind": "文字", "value": "好的"}]
    chat.at_names_dead = True
    chat.messages["某客户-有数项目群"] = messages
    result = chat.driver.recall("某客户-有数项目群", "好的", auto_at=["样本甲"])
    assert result.ok, result.error
    assert chat.recall_order == ["@样本甲 好的"] and [m["kind"] for m in messages] == ["系统", "文字", "文字"]
    # 没找到带「@名字」的那条：不拿别的「好的」顶
    result = chat.driver.recall("某客户-有数项目群", "好的", auto_at=["样本甲"])
    assert not result.ok and result.reason == "not_found" and chat.recall_order == ["@样本甲 好的"]


@pytest.mark.parametrize("left,own,at,ok", [(80, True, ["样本甲"], True), (45, False, ["样本甲"], False),
                                            (80, False, None, False)])
def test_recall_reply_in_wide_quote_bubble(chat, left, own, at, ok):
    # 真机 12-23：被引用的话很长，回复从气泡最左边写起，被当成别人发的；别人发的更靠左，仍然不认
    messages = [{"kind": "文字", "value": "@样本甲 已经处理好了", "left": left, "own": own}]
    chat.messages["某客户-有数项目群"] = messages
    result = chat.driver.recall("某客户-有数项目群", "已经处理好了" if at else "@样本甲 已经处理好了", auto_at=at)
    assert result.ok is ok and (ok or result.reason == "not_found"), result.error


def test_recall_attachments_in_send_order(chat):
    messages = [{"kind": "图片", "value": "a.png"}, {"kind": "文件", "value": "b.xlsx"},
                {"kind": "文字", "value": "附件请查收"}]
    result = recall_messages(chat, messages, "附件请查收", [Path("a.png"), Path("b.xlsx")])
    assert result.ok and result.recalled == ["图片「a.png」", "文件「b.xlsx」", "文字"]
    assert chat.recall_order == ["a.png", "b.xlsx", "附件请查收"]


def test_recall_file_with_same_name_sent_again(chat):
    # 真机 12-23：1.96M 那份发出后又发了一份同名的 1.73M，要撤的是前一份
    messages = [{"kind": "文件", "value": "手册.pdf", "shown": "手册.pdf\n1.96M"},
                {"kind": "文件", "value": "手册.pdf", "shown": "手册.pdf\n1.73M"}]
    chat.messages["某客户-有数项目群"] = messages
    result = chat.driver.recall("某客户-有数项目群", "", [Path("手册.pdf")], sizes=[2056461])
    assert result.ok, result.error
    assert [m["kind"] for m in messages] == ["系统", "文件"]


def test_recall_second_item_still_checks_cover_points(chat, monkeypatch):
    # 真机 12-18、12-22：图片加文字一起撤，撤完第一样，找第二样时拿来看有没有被挡住的几个点变成了一个框，报错没撤
    seen, original = [], chat.driver._ensure_front
    monkeypatch.setattr(chat.driver, "_ensure_front",
                        lambda rect, points=None: (seen.extend(points or []), original(rect, points)))
    result = recall_messages(chat, [{"kind": "图片", "value": "一.png"}, {"kind": "文字", "value": "说明"}],
                             "说明", [Path("一.png")])
    assert result.ok and all(len(point) == 2 for point in seen)


def test_recall_expired_closes_menu_without_click(chat):
    result = recall_messages(chat, [{"kind": "文字", "value": "已经过期", "expired": True}], "已经过期")
    assert not result.ok and result.reason == "expired" and not chat.recall_clicks and chat.recall_menu is None


def test_recall_not_found_and_partial(chat):
    result = recall_messages(chat, [], "找不到这条")
    assert not result.ok and result.reason == "not_found" and not result.recalled
    result = recall_messages(chat, [{"kind": "文件", "value": "b.xlsx"}], "找不到文字", [Path("b.xlsx")])
    assert not result.ok and result.reason == "not_found" and result.recalled == ["文件「b.xlsx」"]
    assert "已撤回" in result.error and "文字" in result.error and "没找到" in result.error


def test_recall_group_changed_before_menu_click(chat, monkeypatch):
    real = chat.driver.gui.rightClick
    def switched(x, y):
        real(x, y)
        chat.current = "某客户-有数项目群二期"
    monkeypatch.setattr(chat.driver.gui, "rightClick", switched)
    result = recall_messages(chat, [{"kind": "文字", "value": "不能撤错"}], "不能撤错")
    assert not result.ok and "当前打开的聊天不是" in result.error and not chat.recall_clicks
    assert chat.recall_menu is None


def test_recall_group_not_found(chat):
    result = chat.driver.recall("不存在的群", "内容")
    assert not result.ok and result.reason == "group_not_found" and not result.recalled


def test_recall_click_without_change_is_not_success(chat, monkeypatch):
    original = chat.driver.gui.click
    def click(x, y):
        if chat.recall_menu and any(line.center == (x, y) and line.text == "撤回" for line in chat.menu_lines()):
            chat.recall_menu = None  # 点击没有实际生效
        else:
            original(x, y)
    monkeypatch.setattr(chat.driver.gui, "click", click)
    result = recall_messages(chat, [{"kind": "文字", "value": "点后没变"}], "点后没变")
    assert not result.ok and not result.recalled and "没确认撤回成功" in result.error


def test_recall_does_not_click_unidentified_text(chat, monkeypatch):
    # OCR 范围也包含聊天画面；只有单独的「撤回」时不能当菜单项点。
    monkeypatch.setattr(chat, "menu_lines", lambda: [OcrLine("撤回", 600, 300, 660, 320)])
    result = recall_messages(chat, [{"kind": "文字", "value": "不要误点"}], "不要误点")
    assert not result.ok and "没认出菜单" in result.error
    assert not chat.recall_clicks and chat.recall_menu is None
    # 旁边有别的菜单项、但离得远的「撤回」（聊天里的文字）也不点
    monkeypatch.setattr(chat, "menu_lines", lambda: [OcrLine("复制", 600, 300, 660, 320),
                                                     OcrLine("撤回", 100, 900, 160, 920)])
    result = recall_messages(chat, [{"kind": "文字", "value": "不要误点"}], "不要误点")
    assert not result.ok and "无法确认右键菜单" in result.error and not chat.recall_clicks


def test_recall_menu_drawn_inside_main_window(chat, monkeypatch):
    # 右键菜单不是单独的小窗口时，按点击点周围识字照样能认出来
    monkeypatch.setattr(ui, "list_popups", lambda pid, main: {})
    result = recall_messages(chat, [{"kind": "文字", "value": "菜单在主窗口里"}], "菜单在主窗口里")
    assert result.ok and chat.recall_clicks == ["撤回"]


def test_long_own_message_last_short_line_counts(chat):
    # 多行消息最后一行很短，左边缘和上面几行对齐，也算自己这边的
    content = "这是一段比较长的回复第一行\n短"
    result = recall_messages(chat, [{"kind": "文字", "value": content}], content)
    assert result.ok


def test_recall_search_scrolls_overlapping_pages(chat, monkeypatch):
    scrolls = []
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (scrolls.append(amount), chat.scroll(amount)))
    result = recall_messages(chat, [], "找不到这条")
    assert not result.ok and result.reason == "not_found"
    # 先回到最新消息（往下滚得比最多往上翻的还多），再往上翻 19 次、每次 3 格（比一屏矮）；一格一格地滚（Windows 上一格 = 120）
    assert chat.driver.cfg.page_notches == 3 and chat.driver.cfg.find_pages == ui.FIND_PAGES == 20
    assert scrolls == [-ui.WHEEL_NOTCH] * (3 * 19 + 5) + [ui.WHEEL_NOTCH] * 3 * 19


@pytest.mark.parametrize("dist", range(0, 3200, 40))
def test_every_message_within_reach_shows_on_some_page(chat, dist):
    # 真机 12-03：一次翻 5 格（约 1000 像素）比聊天区（832）还高，正好夹在两屏之间的消息永远看不到。
    # 现在相邻两屏有重叠：往上 3000 像素以内的消息，不管在哪都至少在一屏里完整露出来
    chat.messages[G2] = [{"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三", "dist": dist}]
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)


@pytest.mark.parametrize("dist", [3200, 4500, 6000, 7500, 9000, 10500, 12000])
def test_quote_finds_previous_workday_message(chat, dist):
    # 12-07 用户要能引用上一个工作日的消息：原来最多看 6 屏（往上约 3000 像素），现在 20 屏（往上约 1.2 万像素）
    chat.messages[G2] = [{"kind": "文字", "value": "上周五那个报表导不出来", "own": False, "sender": "张三", "dist": dist}]
    r = chat.driver.send(G2, "已经修好了，请再试一下", quote=quote_of("上周五那个报表导不出来"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)


def test_find_pages_from_config(chat, monkeypatch):
    # config.ini [ui] find_pages 改回 6 屏：6000 像素以上的消息就找不到了，退回写明引用
    monkeypatch.setattr(chat.driver.cfg, "find_pages", 6)
    chat.messages[G2] = [{"kind": "文字", "value": "上周五那个报表导不出来", "own": False, "sender": "张三", "dist": 6000}]
    r = chat.driver.send(G2, "已经修好了，请再试一下", quote=quote_of("上周五那个报表导不出来"))
    assert r.ok and r.quote_mode == "text" and "没找到" in r.warning
    monkeypatch.setattr(chat.driver.cfg, "find_pages", "不是数字")
    assert chat.driver._find_pages() == ui.FIND_PAGES


def test_stops_at_top_of_chat(chat, monkeypatch, caplog):
    # 群里消息不多、翻 2 格就到了最早的消息：再往上翻画面不动，连着 3 次不动就不再翻，不白翻满 20 屏、也不再识字
    import logging
    chat.top = 2
    reads, original = [], chat.driver.ocr.read
    def read(box, image=None, like=None):
        reads.append(box)
        return original(box, image, like)
    monkeypatch.setattr(chat.driver.ocr, "read", read)
    up = []
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (up.append(amount) if amount > 0 else None,
                                                                   chat.scroll(amount)))
    chat.messages[G2] = [{"kind": "文字", "value": "别的话", "own": False, "sender": "李四"}]
    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.ok and r.quote_mode == "text" and "没找到" in r.warning
    # 第 1 屏（最新）+ 往上翻 1 次（2 格就到顶，画面变了）+ 3 次不动 = 往上滚 4 次、每次 3 格；消息区只认了 2 屏
    assert len(up) == 4 * 3
    messages_box = RECT.box(CFG.header_left, CFG.header_bottom, 1, CFG.input_y - ui.RECALL_TOOLBAR_HEIGHT)
    chat_reads = [b for b in reads if b == messages_box]
    assert len(chat_reads) == 2, chat_reads
    log = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "已经到最早的消息" in log and "第3屏 没动" in log and "第5屏 没动" in log


def test_far_message_found_logs_page(chat, caplog):
    import logging
    chat.messages[G2] = [{"kind": "文字", "value": "上周五那个报表导不出来", "own": False, "sender": "张三", "dist": 9000}]
    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        r = chat.driver.send(G2, "已经修好了，请再试一下", quote=quote_of("上周五那个报表导不出来"))
    assert r.quote_mode == "native"
    assert any("屏才找到" in rec.getMessage() for rec in caplog.records)


def test_scrolls_down_only_as_far_as_last_time(chat, monkeypatch):
    # 每次找之前先往下滚回最新消息。记着上次在这个群往上翻了几格：发送程序刚启动没记着时按最远（19 次 × 3 格）滚；
    # 上次翻得很远、停在上面没回来，下次往下滚够那么多，最新的消息照样找得到；上次第一屏就找到了，下次只滚 20 格，
    # 近处的消息不因为最多看 20 屏而每次多滚几十格
    downs = []
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (downs.append(1) if amount < 0 else None,
                                                                   chat.scroll(amount)))

    def down_for(*args, **kw):
        downs.clear()
        result = chat.driver.send(*args, **kw)
        assert result.quote_mode == "native", (result.error, result.warning)
        return len(downs)

    far = {"kind": "文字", "value": "上周五那个报表导不出来", "own": False, "sender": "张三", "dist": 9000}
    new = {"kind": "文字", "value": "今天又打不开了", "own": False, "sender": "李四"}
    chat.messages[G2] = [far, new]
    assert down_for(G2, "已经修好了", quote=quote_of("上周五那个报表导不出来")) == 3 * 19 + 5
    assert chat.offset > 20  # 假的企业微信发完不会自己滚回最新消息：停在上面
    up = chat.offset
    assert down_for(G2, "马上看", quote=quote_of("今天又打不开了", sender="李四")) == up + 5
    assert chat.offset == 0
    assert down_for(G2, "好的", quote=quote_of("今天又打不开了", sender="李四")) == ui.RECALL_BOTTOM_NOTCHES
    # 没在这个聊天里找过（比如发送程序刚重启）就按最远滚
    chat.driver._left_up.clear()
    downs.clear()
    assert recall_messages(chat, [{"kind": "文字", "value": "要撤回的这条"}], "要撤回的这条").ok
    assert len(downs) == 3 * 19 + 5


ZHONGLIANG = "@BI-小易-紧急热线0571-22930369 @网易-唐伊杰 老师，帮忙看一下，这个用户后台给她设置了权限，但是登录还是显示无权限，项目列表也点不动，麻烦帮忙看一下怎么回事"
ZHONGLIANG_SHOWN = ("@BI-小易-紧急热线0571-22930369(BI-小易-紧急热线0571-22930369) @网易-唐伊杰 老师，帮忙看一\n"
                    "下，这个用户后台给她设置了权限，但是登录还是显示无权限，项目列表也点不动，麻烦帮忙看一下怎么回\n事")


def test_quote_message_shown_with_at_alias(chat):
    # 真机 12-07 中粮信托：企业微信把 @群主 显示成「@名字(名字)」，存档原话里没有括号；第 1 屏就有这条却没认出、翻满 20 屏
    chat.messages[G2] = [{"kind": "文字", "value": ZHONGLIANG, "shown": ZHONGLIANG_SHOWN, "own": False, "sender": "董沁",
                          "wide": True}]
    r = chat.driver.send(G2, "给个远程吧", quote=quote_of(ZHONGLIANG, sender="董沁"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)


def far_quote(chat, monkeypatch, messages, sent_at="2026-12-07T14:32:10", quote=None):
    """引用一条聊天里认不出来的消息（只看翻到哪一屏停下）。返回 (结果, 往上滚了几格, 日志)。"""
    import logging
    from datetime import datetime
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 7, 14, 34))
    up = []
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (up.append(amount) if amount > 0 else None,
                                                                   chat.scroll(amount)))
    chat.messages[G2] = messages
    handler = logging.getLogger("wecom_agent")
    records = []
    catcher = logging.Handler()
    catcher.emit = lambda record: records.append(record.getMessage())
    handler.addHandler(catcher)
    old_level = handler.level
    handler.setLevel(logging.INFO)
    try:
        r = chat.driver.send(G2, "给个远程吧",
                             quote=quote or quote_of("这条在聊天里认不出来", sender="董沁", sent_at=sent_at))
    finally:
        handler.removeHandler(catcher)
        handler.setLevel(old_level)
    return r, len(up), "\n".join(records)


def test_stops_at_older_time_separator(chat, monkeypatch):
    # 要找的消息 14:32:10 发的：往上翻到第 3 屏看到「14:20」分隔线，再往上都是更早的消息，不再翻满 20 屏
    messages = [{"kind": "时间", "value": "14:32", "dist": 300},  # 和要找的同一分钟：不算
                {"kind": "时间", "value": "14:20", "dist": 1500}]
    r, up, log = far_quote(chat, monkeypatch, messages)
    assert r.ok and r.quote_mode == "text" and "没找到" in r.warning
    assert up == 2 * 3 and "第 3 屏有时间分隔线「14:20」" in log


@pytest.mark.parametrize("label", ["昨天 18:05", "星期五 09:05", "11月20日 15:00"])
def test_stops_at_earlier_day_separator(chat, monkeypatch, label):
    r, up, log = far_quote(chat, monkeypatch, [{"kind": "时间", "value": label, "dist": 300}])
    assert r.quote_mode == "text" and up == 0 and f"「{label}」" in log


def test_time_in_customer_bubble_is_not_a_separator(chat, monkeypatch):
    # 客户在消息里只说了个「14:00」（气泡在左边）：不是分隔线，照常往上翻
    r, up, log = far_quote(chat, monkeypatch, [{"kind": "文字", "value": "14:00", "own": False, "sender": "李四",
                                                 "dist": 300}])
    assert r.quote_mode == "text" and up == 3 * 19 and "时间分隔线" not in log


def test_no_sent_at_keeps_paging(chat, monkeypatch):
    # 旧工作台没给原消息时间：照常翻满
    r, up, _ = far_quote(chat, monkeypatch, [{"kind": "时间", "value": "14:20", "dist": 300}], sent_at=None)
    assert r.quote_mode == "text" and up == 3 * 19


def test_image_quote_stops_at_separator(chat, monkeypatch, tmp_path):
    # 真机 12-07 东北证券：引用图片是以图找图、不识字，所以 0.9.9 的「看到更早的分隔线就停」管不到，
    # 图就在第 1 屏却没对上、又白翻了 19 屏（42 秒）。现在没对上的那屏只认正中一竖条的字，照样能停
    image = tmp_path / "图片_14711184.png"
    image.write_bytes(b"x")
    chat.messages[G2] = [{"kind": "时间", "value": "14:20", "dist": 300}]
    tried = []

    def miss(box, frame, path, own=True):  # 以图找图：没对上（返回 None），最像的那块只有 0.62
        tried.append(path)
        chat.driver._image_best = 0.62  # 真机东北证券那张就是 0.62

    chat.driver._locate_image = miss
    r, up, log = far_quote(chat, monkeypatch, chat.messages[G2],
                           quote=quote_of("[图片]", sender="董沁", kind="image", image=image,
                                          sent_at="2026-12-07T14:32:10"))
    assert r.ok and r.quote_mode == "text" and "没找到" in r.warning
    assert up == 0 and tried == [image] and "第 1 屏有时间分隔线「14:20」" in log
    assert "图片没对上（最像 0.62）" in log and "没认出字" not in log


def test_image_widths_fine_search_covers_narrow_peak(chat):
    # 真机 12-07 东北证券：624×114 的截图显示成 482 像素宽，只有 479~485 分数过得了 0.85；
    # 粗找挨着的两步是 467 和 504，正好跨过去。细找要把中间这几个宽度都试到
    coarse = ui.image_widths(754)
    assert [w for w in coarse if 470 <= w <= 500] == []
    fine = ui.image_widths(754, 467)
    assert set(range(479, 486)) <= set(fine) and min(fine) >= 40 and max(fine) <= 754


def test_recall_stops_at_older_separator(chat, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 7, 14, 34))
    up = []
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (up.append(amount) if amount > 0 else None,
                                                                   chat.scroll(amount)))
    chat.messages["某客户-有数项目群"] = [{"kind": "时间", "value": "14:20", "dist": 300}]
    chat.driver._locate_image = chat.locate_image
    result = chat.driver.recall("某客户-有数项目群", "找不到这条", None, None, "2026-12-07T14:33:00")
    assert not result.ok and result.reason == "not_found" and not up


def test_recall_far_message(chat):
    # 撤回和引用用的是同一套往上翻屏，翻得一样远
    message = {"kind": "文字", "value": "要撤回的这条", "dist": 9000}
    assert recall_messages(chat, [message], "要撤回的这条").ok


def test_old_five_notch_paging_missed_the_gap(chat, monkeypatch):
    # 对照：按原来一次 5 格翻，正好在第一屏底边下面的消息（真机 12-03「条形图怎么做」）找不到
    monkeypatch.setattr(chat.driver.cfg, "page_notches", 5)
    chat.messages[G2] = [{"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三", "dist": 840}]
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.quote_mode == "text" and "没找到" in r.warning


def test_recall_finds_message_between_old_pages(chat):
    message = {"kind": "文字", "value": "要撤回的这条", "dist": 840}
    assert recall_messages(chat, [message], "要撤回的这条").ok


def test_recall_confirmation_only_clicks_new_window(chat, monkeypatch):
    confirm_box = (450, 200, 600, 300)
    confirmation = {"open": False, "message": None}
    original_click, original_ocr, original_popups = chat.driver.gui.click, chat.driver.ocr.read, chat.driver._popups
    def click(x, y):
        if chat.recall_menu and any(line.center == (x, y) and line.text == "撤回" for line in chat.menu_lines()):
            confirmation.update(open=True, message=chat.recall_menu)
            chat.recall_menu = None
        elif confirmation["open"] and (x, y) == (500, 250):
            confirmation["message"].update(kind="系统", value="你撤回了一条消息")
            confirmation["open"] = False
            chat.recall_clicks.append("确定")
        else:
            original_click(x, y)
    def ocr(box, image=None, like=None):
        if box == confirm_box and confirmation["open"]:
            return [OcrLine("确定", 480, 240, 520, 260)]
        return original_ocr(box, image, like)
    monkeypatch.setattr(chat.driver.gui, "click", click)
    monkeypatch.setattr(chat.driver.ocr, "read", ocr)
    monkeypatch.setattr(chat.driver, "_popups", lambda: {77: ("Confirm", confirm_box)}
                        if confirmation["open"] else original_popups())
    result = recall_messages(chat, [{"kind": "文字", "value": "需要确认"}], "需要确认")
    assert result.ok and chat.recall_clicks == ["确定"]


def test_recall_first_time_tip_is_acknowledged(chat, monkeypatch):
    """第一次撤回时企业微信弹出只出一次的说明，点「我知道了」之后才真正撤回。"""
    tip_box = (450, 200, 700, 300)
    tip = {"open": False, "message": None}
    original_click, original_ocr, original_popups = chat.driver.gui.click, chat.driver.ocr.read, chat.driver._popups
    def click(x, y):
        if chat.recall_menu and any(line.center == (x, y) and line.text == "撤回" for line in chat.menu_lines()):
            tip.update(open=True, message=chat.recall_menu)
            chat.recall_menu = None
        elif tip["open"] and (x, y) == (580, 270):
            tip["message"].update(kind="系统", value="你撤回了一条消息")
            tip["open"] = False
            chat.recall_clicks.append("我知道了")
        else:
            original_click(x, y)
    def ocr(box, image=None, like=None):
        if box == tip_box and tip["open"]:
            return [OcrLine("你可以撤回24小时内发送的消息（旧版本不支持此功能）", 460, 220, 690, 240),
                    OcrLine("我知道了", 550, 260, 610, 280)]
        return original_ocr(box, image, like)
    monkeypatch.setattr(chat.driver.gui, "click", click)
    monkeypatch.setattr(chat.driver.ocr, "read", ocr)
    monkeypatch.setattr(chat.driver, "_popups", lambda: {78: ("Tip", tip_box)} if tip["open"] else original_popups())
    result = recall_messages(chat, [{"kind": "文字", "value": "123 测试"}], "123 测试")
    assert result.ok and chat.recall_clicks == ["我知道了"]


def test_recall_waits_for_server(chat, monkeypatch):
    """点了撤回后过一两秒消息才消失，也算撤回成功。"""
    original_click = chat.driver.gui.click
    pending = {}
    def click(x, y):
        if chat.recall_menu and any(line.center == (x, y) and line.text == "撤回" for line in chat.menu_lines()):
            pending.update(message=chat.recall_menu, at=ui.time.monotonic())
            chat.recall_menu = None
            chat.recall_clicks.append("撤回")
        else:
            original_click(x, y)
    real_grab = chat.driver._grab
    def grab(box):
        if pending and ui.time.monotonic() - pending["at"] > 1.5:
            pending.pop("message").update(kind="系统", value="你撤回了一条消息")
            pending.clear()
        return real_grab(box)
    monkeypatch.setattr(chat.driver.gui, "click", click)
    monkeypatch.setattr(chat.driver, "_grab", grab)
    result = recall_messages(chat, [{"kind": "文字", "value": "慢一点"}], "慢一点")
    assert result.ok and result.recalled == ["文字"]


def test_recall_debug_and_timing(chat, monkeypatch, caplog):
    import logging
    tags = []
    monkeypatch.setattr(ui, "save_screen", tags.append)
    monkeypatch.setattr(chat.driver.cfg, "recall_debug", True)
    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        assert recall_messages(chat, [{"kind": "文字", "value": "记录步骤"}], "记录步骤").ok
    assert tags == ["recall-open", "recall-menu", "recall-after"]
    assert any("撤回用时" in record.getMessage() and "确认撤回" in record.getMessage() for record in caplog.records)


def test_not_found_logs_each_page(chat, monkeypatch, caplog):
    import logging
    tags = []
    monkeypatch.setattr(ui, "save_screen_later", lambda tag, *args: tags.append(tag))
    monkeypatch.setattr(chat.driver.cfg, "quote_debug", True)
    chat.messages[G2] = [{"kind": "文字", "value": "别的话", "own": False, "sender": "李四"}]
    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.quote_mode == "text"
    assert [t for t in tags if t.startswith("quote-page")] == [f"quote-page{n}" for n in range(1, ui.FIND_PAGES + 1)]
    log = next(rec.getMessage() for rec in caplog.records if "没找到要引用的消息" in rec.getMessage())
    assert "第1屏 「别的话」…「别的话」1行" in log and f"第{ui.FIND_PAGES}屏" in log


def test_clears_old_draft(chat):
    chat.inputs["某客户-有数项目群"] = "别人没发的草稿"
    assert chat.driver.send("某客户-有数项目群", "回复").ok
    assert chat.sent == [("某客户-有数项目群", "回复")]


def test_group_not_found(chat):
    r = chat.driver.send("不存在的群", "回复")
    assert not r.ok and "搜不到" in r.error and chat.sent == []
    # 工作台据此记下这个号不在这个群里，并放心改派给群里的别的号
    assert r.reason == "group_not_found" and r.nothing_sent


def test_window_covered_by_other_program_types_nothing(chat):
    # 真机上出现过：POPO 盖在企业微信上面，群名被打进了 POPO 的输入框，又被报成「搜不到群」
    chat.cover = "POPO"
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "POPO" in r.error and "挡住" in r.error
    assert chat.focus is None and chat.search == "" and chat.sent == []  # 一个字都没打
    # 不是「不在群里」：工作台先把这台当作不可用、换同组别的号，不记成不在群里
    assert r.reason == "wecom_unavailable" and r.nothing_sent


def test_window_covered_just_before_paste(chat, monkeypatch):
    calls = []

    def cover_at(win, points, topmost_only=False):
        calls.append(points)
        return "POPO" if len(calls) > 1 else None  # 打开群以后才被盖住

    monkeypatch.setattr(ui, "cover_at", cover_at)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "POPO" in r.error and r.reason == "wecom_unavailable" and r.nothing_sent
    assert chat.inputs.get("某客户-有数项目群", "") == "" and chat.sent == []
    assert calls[-1] == [RECT.point(CFG.input_x, CFG.input_y)]  # 粘贴前看的是输入框那个位置


def test_cover_that_goes_away_is_ignored(chat, monkeypatch):
    seen = []
    monkeypatch.setattr(ui, "cover_at", lambda win, points, topmost_only=False: None if seen.append(1) or len(seen) > 1 else "提示气泡")
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok, r.error


def test_search_box_not_responding_is_not_group_not_found(chat):
    chat.search_dead = True
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "没有任何反应" in r.error and "搜不到" not in r.error
    assert r.reason == "wecom_unavailable" and r.nothing_sent and chat.sent == []


def test_recall_when_covered(chat):
    chat.cover = "POPO"
    result = recall_messages(chat, [{"kind": "文字", "value": "请清理缓存"}], "请清理缓存")
    assert not result.ok and result.reason == "wecom_unavailable" and not chat.recall_clicks


LONG = "您好，这个问题是因为数据集的权限没有同步过来，麻烦在管理后台重新保存一下再看"


def test_recall_own_long_message_spanning_full_width(chat):
    # 真机 12-03：自己发的长消息占满整行，文字左边缘已经过了「自己这边」的线，原来认不出、报「聊天里没找到」
    result = recall_messages(chat, [{"kind": "文字", "value": LONG, "wide": True}], LONG)
    assert result.ok and result.recalled == ["文字"], result.error


def test_recall_does_not_take_others_long_message(chat):
    # 别人发的同样一段长消息（客户转述、同事复制）也占满整行，但右边伸不到自己这边，不能撤
    result = recall_messages(chat, [{"kind": "文字", "value": LONG, "wide": True, "own": False}], LONG)
    assert not result.ok and result.reason == "not_found" and not chat.recall_clicks


def test_recall_checks_cover_before_right_click(chat, monkeypatch):
    # 翻找消息时没被挡住，右键前一刻 POPO 盖上来了：不右键、不点菜单
    asked = []

    def cover_at(win, points, topmost_only=False):
        asked.append(points)
        on_message = len(points) == 1 and 770 <= points[0][0] <= 890 and 150 <= points[0][1] <= 200
        return "POPO" if on_message else None

    monkeypatch.setattr(ui, "cover_at", cover_at)
    result = recall_messages(chat, [{"kind": "文字", "value": "请清理缓存"}], "请清理缓存")
    assert not result.ok and result.reason == "wecom_unavailable" and not chat.recall_clicks
    assert chat.recall_menu is None and len(asked[-1]) == 1  # 最后一次看的就是要右键的那个位置


def test_focus_stolen_during_mention_refills_once(chat):
    # 真机 12-03：打完 @ 成员列表一闪就没，键盘被 POPO 抢走，后面的字没进企业微信。
    # 现在：停手、切回企业微信、清空输入框重填一次，照样真正 @ 上，别的程序里一个键都没按
    chat.members = ["直到世界尽头"]
    chat.steal_on_at = 1
    r = chat.driver.send(G, "@直到世界尽头 您好，已经处理好了", mentions=[at("直到世界尽头", "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == ["直到世界尽头"] and chat.leaked == []
    assert chat.sent == [(G, "@直到世界尽头\u2005您好，已经处理好了")]  # 企业微信 @ 完自己加的空格
    assert "重填" in chat.driver.timing()


@pytest.mark.parametrize("sticky", [False, True])
def test_focus_keeps_being_stolen_nothing_sent(chat, sticky):
    # 又被抢走（或者切不回来）：不发，交给工作台换号或报错；不往别的程序里打字，能切回来就清空输入框
    chat.members = ["直到世界尽头"]
    chat.steal_on_at = 2
    chat.thief_sticky = sticky
    r = chat.driver.send(G, "@直到世界尽头 您好", mentions=[at("直到世界尽头", "wechat")])
    assert not r.ok and r.nothing_sent and r.reason == "wecom_unavailable"
    assert "POPO" in r.error and "未发送" in r.error
    assert chat.sent == [] and chat.leaked == []
    if not sticky:
        assert chat.inputs[G] == ""


@pytest.mark.parametrize("sticky", [False, True])
def test_send_key_never_goes_to_other_program(chat, monkeypatch, sticky):
    # 核对完群名、正要按发送键时键盘被抢走：先切回企业微信；切不回来就不按（不然会替那个人发出他打了一半的消息）
    verify = chat.driver.verify_header

    def verify_then_steal(*args):
        verify(*args)
        chat.thief, chat.thief_sticky = "POPO", sticky

    monkeypatch.setattr(chat.driver, "verify_header", verify_then_steal)
    r = chat.driver.send(G, "请清理缓存")
    assert chat.leaked == []
    if sticky:
        assert not r.ok and r.nothing_sent and r.reason == "wecom_unavailable" and chat.sent == []
    else:
        assert r.ok and chat.sent == [(G, "请清理缓存")]


@pytest.mark.parametrize("cover, ready", [(None, True), ("POPO", False)])
def test_status_reports_topmost_cover(monkeypatch, cover, ready):
    win = types.SimpleNamespace(pid=1, hwnd=1, visible=True)
    asked = []
    monkeypatch.setattr(ui, "desktop_locked", lambda: False)
    monkeypatch.setattr(ui, "find_main_window", lambda cfg: (win, "企业微信已就绪"))
    monkeypatch.setattr(ui, "user32", types.SimpleNamespace(IsIconic=lambda h: False), raising=False)
    monkeypatch.setattr(ui, "_window_rect", lambda hwnd: (0, 0, 1000, 800))
    monkeypatch.setattr(ui, "cover_at", lambda w, points, topmost_only=False: asked.append(topmost_only) or cover)
    driver = WeComDriver.__new__(WeComDriver)
    driver.cfg = CFG
    ok, detail = driver.status()
    assert ok is ready and asked == [True]  # 平时只算置顶的窗口：普通窗口发送时会被企业微信盖过去
    if not ready:
        assert "POPO" in detail and "置顶" in detail


@pytest.mark.parametrize("closable", [True, False])
def test_status_closes_firewall_prompt(monkeypatch, closable):
    # 真机 12-12：企业微信升级重启后 Windows 防火墙弹出置顶的「是否允许访问此应用」，挡在正中两天没人点。
    # 现在：看到挡住的是它就关掉、再看一次；关不掉照旧报没就绪，原因说成防火墙询问窗口
    win = types.SimpleNamespace(pid=1, hwnd=1, visible=True)
    prompt = ["PickerHost"]
    closed = []
    monkeypatch.setattr(ui, "desktop_locked", lambda: False)
    monkeypatch.setattr(ui, "find_main_window", lambda cfg: (win, "企业微信已就绪"))
    monkeypatch.setattr(ui, "user32", types.SimpleNamespace(IsIconic=lambda h: False), raising=False)
    monkeypatch.setattr(ui, "_window_rect", lambda hwnd: (0, 0, 1000, 800))
    monkeypatch.setattr(ui, "cover_at", lambda w, points, topmost_only=False: prompt[0] if prompt else None)
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)

    def close():
        closed.append(1)
        if closable:
            prompt.clear()
            return 1
        return 0

    monkeypatch.setattr(ui, "close_firewall_prompts", close)
    driver = WeComDriver.__new__(WeComDriver)
    driver.cfg = CFG
    ok, detail = driver.status()
    assert closed == [1] and ok is closable
    if not closable:
        assert "防火墙" in detail and "PickerHost" not in detail


def test_status_leaves_other_covers_alone(monkeypatch):
    win = types.SimpleNamespace(pid=1, hwnd=1, visible=True)
    monkeypatch.setattr(ui, "desktop_locked", lambda: False)
    monkeypatch.setattr(ui, "find_main_window", lambda cfg: (win, "企业微信已就绪"))
    monkeypatch.setattr(ui, "user32", types.SimpleNamespace(IsIconic=lambda h: False), raising=False)
    monkeypatch.setattr(ui, "_window_rect", lambda hwnd: (0, 0, 1000, 800))
    monkeypatch.setattr(ui, "cover_at", lambda w, points, topmost_only=False: "POPO")
    monkeypatch.setattr(ui, "close_firewall_prompts", lambda: pytest.fail("只关防火墙询问窗口，别的程序不动"))
    driver = WeComDriver.__new__(WeComDriver)
    driver.cfg = CFG
    ok, detail = driver.status()
    assert not ok and "POPO" in detail


def test_send_closes_firewall_prompt(chat, monkeypatch):
    chat.cover = "PickerHost"
    monkeypatch.setattr(ui, "close_firewall_prompts", lambda: setattr(chat, "cover", None) or 1)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok, r.error
    assert chat.sent == [("某客户-有数项目群", "回复")]


def test_close_firewall_prompts_only_ends_firewall_picker(monkeypatch):
    ended = []

    class Proc:
        def __init__(self, pid, name, cmdline, error=None):
            self.pid, self.info, self.error = pid, {"name": name, "cmdline": cmdline}, error

        def terminate(self):
            if self.error:
                raise self.error
            ended.append(self.pid)

    procs = [
        Proc(1, "PickerHost.exe", [r"C:\Windows\System32\PickerHost.Exe", "FirewallNotificationDialogServer", "-Embedding"]),
        Proc(2, "PickerHost.exe", [r"C:\Windows\System32\PickerHost.exe", "-Embedding"]),  # 选文件、分享这类，不动
        Proc(3, "WXWork.exe", ["WXWork.exe", "FirewallNotificationDialogServer"]),
        Proc(4, "PickerHost.exe", None),  # 读不到命令行：不动
        Proc(5, "PickerHost.exe", ["PickerHost.exe", "FirewallNotificationDialogServer"], error=PermissionError()),
    ]
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(process_iter=lambda attrs: iter(procs)))
    assert ui.close_firewall_prompts() == 1 and ended == [1]


def test_global_search_window_closed_and_group_reopened(chat):
    chat.stray_on_click = 1
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok, r.error
    assert chat.stray == {} and chat.sent == [("某客户-有数项目群", "回复")]


@pytest.mark.parametrize("esc_works", [True, False])
def test_global_search_window_twice_fails_without_sending(chat, esc_works):
    chat.stray_on_click, chat.stray_ignores_esc = 2, not esc_works
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "全局搜索" in r.error and chat.sent == []
    assert chat.stray == {}  # 弹出来的窗口都关掉了（Esc 关不掉就让它自己关）
    assert r.nothing_sent and r.reason is None  # 什么都没发出：工作台会过一会儿自动再试


def test_hopeless_failures_tell_workbench_not_to_retry(chat, monkeypatch):
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("同名群(3)", 20, 100, 200, 120),
                                                        OcrLine("同名群(5)", 20, 140, 200, 160)])
    assert chat.driver.send("同名群", "回复").reason == "ambiguous_group"
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("某客户-有数项", 20, 100, 200, 120)])
    assert chat.driver.send("某客户-有数项目群", "回复").reason == "name_truncated"  # 识字漏了省略号：认不出


def test_person_with_same_name_rejected(chat):
    # 标题没有人数：是个人聊天，不是群
    chat.groups = {"张三": None}
    r = chat.driver.send("张三", "回复")
    assert not r.ok and "不是「张三」" in r.error and chat.sent == []


def test_duplicate_results_rejected(chat, monkeypatch):
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("同名群(3)", 20, 100, 200, 120),
                                                        OcrLine("同名群(5)", 20, 140, 200, 160)])
    r = chat.driver.send("同名群", "回复")
    assert not r.ok and "2 个同名" in r.error and chat.sent == []


@pytest.mark.parametrize("similar_name", ["测试１群", "测试 1群"])
def test_group_name_requires_exact_characters(chat, monkeypatch, similar_name):
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine(f"{similar_name}(2)", 20, 100, 200, 120)])

    with pytest.raises(ui.UIError, match="搜不到"):
        chat.driver.open_group("测试1群")
    assert chat.current == "别的群"

    chat.groups[similar_name] = 2
    chat.current = similar_name
    with pytest.raises(ui.UIError, match="当前打开的聊天不是"):
        chat.driver.verify_header(RECT, "测试1群")


def test_paste_failed_not_sent(chat):
    chat.input_broken = True
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "输入框" in r.error and chat.sent == []
    assert r.nothing_sent and r.reason is None  # 没按过发送键，可以换号再发


def test_send_key_not_working_reported(chat):
    chat.send_broken = True
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "没有发出" in r.error and chat.sent == []
    assert chat.inputs["某客户-有数项目群"] == ""  # 留在输入框的内容已清掉，不会被误发
    assert not r.nothing_sent  # 按过发送键了，说不准，不能换号重发


@pytest.mark.parametrize("remaining", ["其他文字", ("图片", "未发.png")])
def test_text_send_requires_empty_input(chat, monkeypatch, remaining):
    original_press = chat.driver.gui.press

    def press(key):
        if key == "enter" and chat.focus == "input":
            chat.inputs[chat.current] = remaining
        else:
            original_press(key)

    monkeypatch.setattr(chat.driver.gui, "press", press)
    result = chat.driver.send("某客户-有数项目群", "回复")
    assert not result.ok and "输入框没有清空" in result.error
    assert chat.sent == []


def test_locked_screen(chat, monkeypatch):
    monkeypatch.setattr(ui, "desktop_locked", lambda: True)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "锁定" in r.error


def test_images_and_files_then_text(chat):
    files = [Path("截图.png"), Path("说明.pdf")]
    r = chat.driver.send("某客户-有数项目群", "请看上面的截图", files)
    assert r.ok, r.error
    assert chat.sent == [("某客户-有数项目群", ("图片", "截图.png")), ("某客户-有数项目群", ("文件", "说明.pdf")),
                         ("某客户-有数项目群", "请看上面的截图")]


def test_only_files(chat):
    assert chat.driver.send("某客户-有数项目群", "", [Path("a.jpg")]).ok
    assert chat.sent == [("某客户-有数项目群", ("图片", "a.jpg"))]


@pytest.mark.parametrize("approved", range(5))
def test_cli_prompts_before_every_test_message(monkeypatch, approved):
    group = "指定测试群"
    image = Path("测试图片.png")
    document = Path("测试文件.txt")
    opened = []
    sent = []
    answers = iter(["", group, *["y"] * approved, ""])

    def send(name, content, files=None, *, single=False):
        sent.append((name, content, files))
        return SendResult(True)

    driver = types.SimpleNamespace(status=lambda: (True, "就绪"), open_group=lambda name, *, single=False: opened.append(name), send=send)
    monkeypatch.setattr(ui, "WeComDriver", lambda cfg: driver)
    monkeypatch.setattr(agent_cli.config_mod, "load", lambda: types.SimpleNamespace(ui=CFG))
    monkeypatch.setattr(agent_cli, "_test_files", lambda folder: [image, document])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert agent_cli.cmd_test() == 0
    assert opened == [group]
    assert sent == [
        (group, "【测试】这是售后工作台自动发送的测试消息，请忽略。", None),
        (group, "", [image]),
        (group, "", [document]),
        (group, "【测试】上面是一张测试图片和一个测试文件，请忽略。", []),
    ][:approved]


def test_file_paste_failed_reports_progress(chat, monkeypatch):
    calls = []
    real = chat.driver.clip.set_files

    def flaky(paths):
        calls.append(paths)
        chat.paste_media_broken = True
        real(paths)

    chat.driver.clip.set_files = flaky
    r = chat.driver.send("某客户-有数项目群", "文字", [Path("a.png"), Path("b.zip")])
    assert not r.ok
    assert r.error.startswith("已发出：图片「a.png」；后面的没有发送。") and "文件「b.zip」" in r.error
    assert chat.sent == [("某客户-有数项目群", ("图片", "a.png"))]
    assert not r.nothing_sent  # 已经发出了一张图，换号重发会重复


def test_truncated_search_result_explained(chat, monkeypatch):
    # 识字漏掉了省略号、只剩开头一截：看不出是不是截断，不点，但要把原因说清楚
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("某客户-有数项", 20, 100, 200, 120)])
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "显示不全" in r.error and r.reason == "name_truncated"
    assert chat.sent == [] and chat.current == "别的群"


@pytest.mark.parametrize("ellipsis", ["…", "...", "台"])  # 真机 12-03：省略号被认成了「台」
def test_truncated_search_result_opened_then_title_checked(chat, ellipsis):
    # 搜索面板宽度固定，长群名显示成「开头一截…」：点开它，再逐字核对聊天标题
    del chat.groups["某客户-有数项目群二期"]
    chat.truncate_at, chat.ellipsis = 6, ellipsis
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok and chat.sent == [("某客户-有数项目群", "回复")]
    assert any("显示不全" in note for note in chat.driver._notes)


def test_truncated_result_of_another_group_not_sent(chat, monkeypatch):
    # 开头一截对得上、点开却是别的群（要发的群这个号搜不到）：标题核对不过，不发
    chat.groups = {"某客户-有数项目群二期": 8}
    chat.truncate_at = 6
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and r.nothing_sent and chat.sent == []
    assert chat.current == "某客户-有数项目群二期"


@pytest.mark.parametrize("joined", [False, True])
def test_truncated_result_with_ellipsis_unread_opened(chat, joined):
    # 真机 12-16 平台-小帆：「华能信托-海捷-网易-BD-支…(30) 外部 2分钟前」识字整个漏掉了省略号，
    # 4 条报了「搜不到群」（还说可能不在群里）。后面紧跟人数的开头一截也点开，再逐字核对聊天标题
    del chat.groups["某客户-有数项目群二期"]
    chat.truncate_at, chat.ellipsis = 6, ""
    chat.result_times = {"某客户-有数项目群": "2分钟前"}
    chat.time_joined = joined
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok and chat.sent == [("某客户-有数项目群", "回复")]
    assert any("显示不全" in note for note in chat.driver._notes)


def test_truncated_result_count_read_apart_opened(chat):
    # 真机 12-22 客服电脑2 测试1群：省略号没认出来，「(9)外部」「1分钟前」各认成一段，三次都没发
    del chat.groups["某客户-有数项目群二期"]
    chat.truncate_at, chat.ellipsis, chat.count_apart = 6, "", True
    chat.result_times = {"某客户-有数项目群": "1分钟前"}
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok and chat.sent == [("某客户-有数项目群", "回复")]
    assert any("「某客户-有数(23)外部1分钟前」" in note for note in chat.driver._notes)


def test_truncated_result_count_of_next_row_not_joined(chat, monkeypatch):
    # 人数在下一行（别的群的）不能拼过来
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("某客户-有数项", 20, 100, 200, 120),
                                                       OcrLine("(9)外部", 240, 140, 300, 160)])
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and r.reason == "name_truncated" and chat.sent == []


def test_truncated_result_unread_ellipsis_other_group_reports_not_found(chat, monkeypatch):
    # 省略号没认出来、点开却是名字正好是那一截的另一个群：不发，按搜不到群报（工作台会换群里别的号）
    chat.groups = {"某客户-有数": 8}
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("某客户-有数(8)外部", 20, 100, 200, 120)])
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and r.nothing_sent and chat.sent == []
    assert r.reason == "group_not_found" and "开头一截" in r.error


def test_two_truncated_results_ambiguous(chat):
    chat.truncate_at = 6  # 「某客户-有数项目群」「…二期」都显示成「某客户-有数…」
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.reason == "ambiguous_group" and "显示不全" in r.error and chat.sent == []


def test_match_truncated():
    from wecom_agent.matching import match_truncated
    name = "测试1群-外部客户两个员工账号"
    head = "测试1群-外部客户两个员工"
    assert match_truncated("测试1群-外部客户两个员工台（9）外部", name) == head  # 省略号认成了「台」
    assert match_truncated("测试1群-外部客户两个员工…(9)外部", name) == head
    assert match_truncated("测试1群-外部客户两个员工…(9)外", name) == head  # 标签只认出一个字
    assert match_truncated("测试1群-外部客户两个员工…(9)外格", name) == head  # 标签认错
    assert match_truncated("测试1群-外部客户两个员工...", name) == head
    assert match_truncated(name + "(9)", name) is None  # 完整的群名走逐字核对
    assert match_truncated("测试1群-外部客户两个员工", name) is None  # 看不出截断：可能是名字更短的另一个群
    # 省略号整个没认出来、后面紧跟人数（真机 12-16 测试1群「…员工…(9) 外部 1分钟前」、华能信托-海捷）
    assert match_truncated("测试1群-外部客户两个员工(9)外部", name) == head
    assert match_truncated("测试1群-外部客户两个员工(9) 外部 1分钟前", name) == head
    assert match_truncated("测试1群-外部客户两个员工…(9)外部1分钟前", name) == head
    assert match_truncated(name + "(9)外部1分钟前", name) is None
    assert match_truncated("测试1群-外部客户两个员工账号2(9)外部", name) is None
    # 真机 12-16 平台-小帆的识字原文（左括号全角、右括号半角）
    assert match_truncated("华能信托-海捷-网易-BD-支（30)外部", "华能信托-海捷-网易-BD-支持") == "华能信托-海捷-网易-BD-支"
    assert match_truncated("华能信托-海捷-网易-BD-支（30）外部", "华能信托-海捷-网易-BD-支持") == "华能信托-海捷-网易-BD-支"
    assert match_truncated(name + "2", name) is None
    assert match_truncated("测试2群-外部客户两个员工…", name) is None
    assert match_truncated("测试1群…", name) is None  # 太短


def test_truncated_name_only_matches_real_prefix():
    name = "测试1群-外部客户两个员工账号"
    assert ui.truncated_name(["测试1群-外部客户两个员工…"], name)
    assert ui.truncated_name(["测试1群-外部客户两"], name)  # 识字漏掉了省略号
    assert ui.truncated_name([name], name) is None  # 完整的群名不算
    assert ui.truncated_name(["测试"], name) is None  # 太短，可能是别的群
    assert ui.truncated_name(["测试2群-外部客户两个员工…"], name) is None
    assert ui.truncated_name(["测试1群-外部客户两个员工(9) 外部 1分钟前"], name)  # 只看名字那段
    assert ui.truncated_name([name + "(9) 外部"], name) is None


@pytest.mark.parametrize("scale, work, expected", [
    (1.0, (1920, 1040), (1600, 900)),
    (2.0, (2880, 1704), (2800, 1624)),  # 真机：2880×1800、缩放 200%，原来的 1280 太窄
    (1.5, (1920, 1040), (1840, 960)),
    (1.0, (1920, 1080), (1600, 900)),
    (1.0, (1440, 1000), (1360, 900)),
    (1.0, (1600, 940), (1520, 860)),  # 一般不比原来的默认值（1280×860）更小
    (1.0, (1280, 752), (1200, 672)),  # 真机 12-03 虚拟机：屏幕放不下默认大小时以屏幕为准，不超出屏幕
])
def test_fit_window_size(scale, work, expected):
    assert ui.fit_window_size(scale, *work, 40, 40) == expected


def test_key_points_skip_positions_not_calibrated_yet():
    # 校准时还没指过的位置都是 0：不拿窗口左上角当成要点的地方去查有没有被挡住
    driver = WeComDriver.__new__(WeComDriver)
    driver.cfg = UIConfig()
    assert driver._key_points(RECT) == []
    driver.cfg = UIConfig(search_x=0.15, search_y=0.05)
    assert driver._key_points(RECT) == [RECT.point(0.15, 0.05)]


@pytest.mark.parametrize("text", ["1233321", "666", "测试 123", "", " 42 ", "１２３"])
def test_clipboard_text_never_looks_like_a_handle(monkeypatch, text):
    # 真机联调：回复「1233321」时 pywin32 把纯数字的文字当成句柄编号，报「句柄无效」。
    # 现在交给它的是带结尾符的 UTF-16 字节，int() 认不出来，就不会被误当成句柄。
    import sys

    from wecom_agent.clipboard import Clipboard

    stored = {}
    fake_cb = types.SimpleNamespace(OpenClipboard=lambda: None, EmptyClipboard=lambda: None,
                                    CloseClipboard=lambda: None,
                                    SetClipboardData=lambda fmt, data: stored.update(fmt=fmt, data=data))
    monkeypatch.setitem(sys.modules, "win32clipboard", fake_cb)
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(CF_UNICODETEXT=13, CF_DIB=8, CF_HDROP=15))
    Clipboard().set_text(text)
    data = stored["data"]
    assert stored["fmt"] == 13 and isinstance(data, bytes)
    assert data.decode("utf-16-le") == text + "\0"
    with pytest.raises(ValueError):
        int(data)


def test_error_before_send_key_reported_as_not_sent(chat, monkeypatch):
    real = chat.driver.clip.set_text

    def set_text(text):
        if text == "1233321":
            raise OSError(6, "SetClipboardData", "句柄无效。")
        real(text)

    monkeypatch.setattr(chat.driver.clip, "set_text", set_text)
    r = chat.driver.send("某客户-有数项目群", "1233321", [Path("a.png")])
    assert not r.ok and r.error.startswith("已发出：图片「a.png」；发送程序出错，后面的没有发送")
    assert chat.sent == [("某客户-有数项目群", ("图片", "a.png"))]
    assert not r.nothing_sent
    r = chat.driver.send("某客户-有数项目群", "1233321")
    assert not r.ok and r.error.startswith("发送程序出错，没有发送") and "未确认" not in r.error
    assert r.nothing_sent


def test_error_after_send_key_reported_as_unknown(chat, monkeypatch):
    real = chat.driver.clip.set_text

    def set_text(text):
        if text == ui.CLIP_SENTINEL and chat.sent:
            raise OSError("剪贴板被占用")  # 按下发送键之后读输入框时出错
        real(text)

    monkeypatch.setattr(chat.driver.clip, "set_text", set_text)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "未确认最后一条是否发出" in r.error and not r.nothing_sent


def test_chat_switched_before_send_key_not_sent(chat, monkeypatch):
    # 回复已经填进输入框、还没按发送键时，界面被切到了别的聊天：按发送键前的核对要拦住
    real = chat.driver.gui.hotkey

    def hotkey(*keys):
        real(*keys)
        if keys == ("ctrl", "end"):
            chat.current, chat.focus = "某客户-有数项目群二期", "input"

    monkeypatch.setattr(chat.driver.gui, "hotkey", hotkey)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "当前打开的聊天不是" in r.error
    assert chat.sent == []


def test_header_checked_again_before_every_send_key(chat):
    # 每次按发送键前都重新截屏看标题：画面和刚识字核对过的一个像素都不差时不用重认，变了就必须重认
    assert chat.driver.send("某客户-有数项目群", "回复").ok
    assert chat.header_reads == 1

    frames = iter(range(100))
    real = chat.frame
    chat.frame = lambda box: ("标题", next(frames)) if box == HEADER else real(box)  # 标题区每次截屏都不一样
    chat.header_reads = 0
    assert chat.driver.send("某客户-有数项目群", "再回复").ok
    assert chat.header_reads >= 2


def test_chat_left_tracks_verified_title_and_resets_on_miss(chat, monkeypatch):
    d = chat.driver
    rect = Rect(-1600, 50, 1600, 900)
    results = d._results_box(rect)
    lines = [OcrLine("旁边的字", -1080, 70, -1010, 95), OcrLine("样例群(6)", -930, 70, -800, 95)]
    monkeypatch.setattr(d, "header_lines", lambda *args, **kwargs: lines)
    d.verify_header(rect, "样例群", Frame(("展开",)))
    assert d._chat_left == 0.4
    assert d._chat_box(rect)[0] == d._compose_box(rect)[0] == d._pane_box(rect)[0] == -960
    assert d.cfg.header_left == 0.3 and d._results_box(rect) == results
    lines[:] = [OcrLine("另一群(6)", -780, 70, -710, 90)]
    with pytest.raises(ui.UIError):
        d.verify_header(rect, "样例群", Frame(("切换",)))
    assert d._chat_box(rect)[0] == rect.left + 480
    assert d._chat_left == d.cfg.header_left
    lines[:] = [OcrLine("样例群(6)", -930, 70, -800, 95)]
    d.verify_header(rect, "样例群", Frame(("展开",)))
    assert d._chat_left == 0.4
    lines.clear()
    with pytest.raises(ui.UIError):
        d.verify_header(rect, "样例群", Frame(("空标题",)))
    assert d._compose_box(rect)[0] == rect.left + 480


def test_chat_left_uses_first_part_of_verified_split_title_on_slow_retry(chat, monkeypatch):
    d = chat.driver
    lines = [OcrLine("示例", 420, 22, 520, 44), OcrLine("群(9)", 524, 22, 580, 44)]
    monkeypatch.setattr(d, "header_lines", lambda *args, tuned=True: [] if tuned else lines)
    d.verify_header(RECT, "示例群", Frame(("拆开",)))
    assert d._chat_box(RECT)[0] == 390
    assert d.ocr.fallbacks == 1


def test_chat_left_heartbeat_warns_once_and_recovers(chat, monkeypatch, caplog):
    from wecom_agent.config import AgentConfig
    from wecom_agent.runner import Runner

    d = chat.driver
    monkeypatch.setattr(ui, "find_main_window", lambda cfg: (types.SimpleNamespace(visible=False), "已就绪"))
    lines = [OcrLine("样例群(6)", 430, 20, 600, 40)]
    monkeypatch.setattr(d, "header_lines", lambda *args, **kwargs: lines)
    beats = []
    runner = Runner(types.SimpleNamespace(heartbeat=lambda *args: beats.append(args)), d, AgentConfig())
    for i in range(2):
        d.verify_header(RECT, "样例群", Frame((i,)))
        runner.heartbeat_once()
    warning = "聊天区左边界和校准不一致：配置 0.3000，实际 0.4000，请重新校准"
    assert beats == [(True, "已就绪；" + warning)] * 2
    assert caplog.messages.count(warning) == 1
    lines[0].x0 = 360  # 正好偏 3%，照样按实测值用，心跳不再提醒
    d.verify_header(RECT, "样例群", Frame(("恢复",)))
    runner.heartbeat_once()
    assert beats[-1] == (True, "已就绪") and d._chat_left == 0.33


def test_search_results_reread_until_stable(chat, monkeypatch):
    # 识字期间搜索结果又多出一条同名的群：必须按新的列表重认，发现重名后拒绝发送
    monkeypatch.setattr(chat.driver.cfg, "search_wait", 1.5)
    one = [OcrLine("同名群(3)", 20, 100, 200, 120)]
    two = one + [OcrLine("同名群(5)", 20, 140, 200, 160)]
    reads = []

    def result_lines():
        return two if reads else one

    real_ocr = chat.ocr

    def ocr(box, image=None, like=None):
        lines = real_ocr(box, image, like)
        if box != HEADER:
            reads.append(len(lines))  # 第一次识字完成后，第二条才显示出来
        return lines

    real_frame = chat.frame
    monkeypatch.setattr(chat, "result_lines", result_lines)
    monkeypatch.setattr(chat, "frame", lambda box: (real_frame(box), len(result_lines())))
    chat.driver.ocr.read = ocr
    r = chat.driver.send("同名群", "回复")
    assert reads == [1, 2]
    assert not r.ok and "2 个同名" in r.error and chat.sent == []


def test_slow_search_still_found(chat, monkeypatch):
    # 搜索结果出来得慢：没搜到时不立刻报错，等到列表出现变化再认（最多等 search_wait 秒）
    monkeypatch.setattr(chat.driver.cfg, "search_wait", 1.5)
    real_lines = chat.result_lines
    started = ui.time.monotonic()
    monkeypatch.setattr(chat, "result_lines", lambda: real_lines() if ui.time.monotonic() - started > 1.0 else [])
    real_frame = chat.frame
    monkeypatch.setattr(chat, "frame", lambda box: (real_frame(box), len(chat.result_lines())))
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok, r.error
    assert chat.sent == [("某客户-有数项目群", "回复")]


def test_timing_logged(chat, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        assert chat.driver.send("某客户-有数项目群", "回复").ok
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("用时"))
    for step in ("窗口", "等搜索结果", "识别结果", "打开群", "填写并核对", "核对群名并按发送", "确认已发出"):
        assert step in line
    assert ("慢办法" in line) == (not chat.fast)


def test_window_placement_skipped_when_already_in_place(monkeypatch):
    calls = []
    rects = {7: (40, 40, 1280, 860)}
    fake32 = types.SimpleNamespace(
        IsWindowVisible=lambda h: True, IsIconic=lambda h: False, IsZoomed=lambda h: False,
        SetWindowPos=lambda h, z, x, y, w, hh, f: (calls.append("move"), rects.__setitem__(h, (x, y, w - 6, hh))),
        GetForegroundWindow=lambda: 7, GetAncestor=lambda h, f: h,
    )
    monkeypatch.setattr(ui, "user32", fake32, raising=False)
    monkeypatch.setattr(ui, "_window_rect", lambda h: rects[h])
    monkeypatch.setattr(ui, "_placed", {})
    monkeypatch.setattr(ui.time, "sleep", lambda s: calls.append("sleep"))
    win = ui.Window(7, "企业微信", "cls", True, 1280, 860, 99)
    cfg = UIConfig()
    assert ui.prepare_window(win, cfg) == Rect(40, 40, 1280, 860)
    assert calls == []  # 已经在指定位置、已经在最前面：不移动、不等待

    rects[7] = (300, 200, 900, 700)  # 窗口被人拖动过：摆回去。企业微信没完全接受指定的宽度
    assert ui.prepare_window(win, cfg) == Rect(40, 40, 1274, 860)
    assert calls == ["move", "sleep"]
    calls.clear()
    assert ui.prepare_window(win, cfg) == Rect(40, 40, 1274, 860)
    assert calls == []  # 停在上次摆好的位置：不用每次都再摆一遍


def test_keep_full_speed_asks_windows_not_to_throttle(monkeypatch):
    import ctypes

    calls = []

    class Kernel32:
        class _Fn:
            def __init__(self, fn):
                self.fn = fn

            def __call__(self, *args):
                return self.fn(*args)

        def __init__(self, known_masks):
            def set_info(handle, info_class, state, size):
                control, on = ctypes.cast(state, ctypes.POINTER(ctypes.c_uint32 * 3)).contents[1:]
                calls.append((info_class, control, on, size))
                return 1 if control in known_masks else 0

            self.GetCurrentProcess = self._Fn(lambda: -1)
            self.SetProcessInformation = self._Fn(set_info)

    fake_types = types.SimpleNamespace(ULONG=ctypes.c_uint32, HANDLE=ctypes.c_void_p, DWORD=ctypes.c_uint32,
                                       BOOL=ctypes.c_int)
    monkeypatch.setattr(ui, "wintypes", fake_types, raising=False)
    monkeypatch.setattr(ui.ctypes, "WinDLL", lambda name, use_last_error=False: Kernel32({0x5, 0x1}), raising=False)
    assert ui.keep_full_speed() is True
    assert calls == [(4, 0x5, 0, 12)]  # 4 = 省电限速这一项；状态为 0 = 运行速度和计时精度都不限

    calls.clear()  # 旧一些的系统不认识“计时精度”：只设运行速度
    monkeypatch.setattr(ui.ctypes, "WinDLL", lambda name, use_last_error=False: Kernel32({0x1}), raising=False)
    assert ui.keep_full_speed() is True
    assert [c[1] for c in calls] == [0x5, 0x1]

    monkeypatch.setattr(ui.ctypes, "WinDLL", lambda name, use_last_error=False: Kernel32(set()), raising=False)
    assert ui.keep_full_speed() is False  # 设不了也不报错，只是慢一些


POPUP = (10, 60, 320, 400)


def test_conversation_list_row_is_not_a_search_result(chat):
    # 真机上出现过：要发的群正好露在搜索面板下面的会话列表里，被数成了“2 个同名结果”。
    # 只在搜索面板里找结果，会话列表里的那一行就不算。
    chat.list_rows = [OcrLine("某客户-有数项目群(23)", 60, 500, 260, 520)]
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "2 个同名" in r.error  # 没有单独面板的版本：分不出来，宁可不发

    chat.popup = POPUP
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok, r.error
    assert chat.sent == [("某客户-有数项目群", "回复")]


def test_two_same_name_groups_in_popup_still_rejected(chat, monkeypatch):
    chat.popup = POPUP
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("同名群(3)", 20, 100, 200, 120),
                                                        OcrLine("同名群(5)", 20, 140, 200, 160)])
    r = chat.driver.send("同名群", "回复")
    assert not r.ok and "2 个同名" in r.error and chat.sent == []


def test_search_failure_keeps_what_was_seen(chat, monkeypatch, caplog):
    import logging

    events = []
    real_press = chat.driver.gui.press
    monkeypatch.setattr(ui, "save_screen", lambda tag: events.append(tag) or f"{tag}.png")
    monkeypatch.setattr(chat.driver.gui, "press", lambda key: (events.append(key), real_press(key)))
    chat.popup = POPUP
    with caplog.at_level(logging.WARNING, logger="wecom_agent"):
        r = chat.driver.send("某客户-有数", "回复")  # 只搜得到名字更长的群
    assert not r.ok and "搜不到" in r.error
    assert events[:2] == ["search", "esc"]  # 先截图，再关搜索面板
    seen = next(rec.getMessage() for rec in caplog.records if "搜索没通过" in rec.getMessage())
    assert "搜索面板" in seen and "某客户-有数项目群(23)@(20,100)" in seen and "search.png" in seen


def _list_reorders(chat, always=False):
    """会话列表：众诚群在最上面、湘财群在第二行；识字期间湘财群来了新消息被顶到最上面（识字花了 5 秒）。"""
    top, second = (20, 260, 200, 280), (20, 300, 200, 320)
    chat.results_hidden = True
    chat.groups.update({"众诚群": 4, "湘财群": 5})
    chat.list_rows = [OcrLine("众诚群(4)", *top), OcrLine("湘财群(5)", *second)]

    def reorder():
        if always or chat.list_rows[0].text.startswith("众诚群"):
            first, other = chat.list_rows
            chat.list_rows = [OcrLine(other.text, *top), OcrLine(first.text, *second)]
        ui.time.sleep(5)

    chat.on_list_read = reorder


def test_list_reorders_while_reading_clicks_new_position(chat):
    # 真机 12-03 虚拟机：没找到搜索面板、按整列找，识字 5 秒期间要发的群来了新消息被顶上去，
    # 按旧位置点中了挪过来的「众诚」。现在识字完再看一眼，变了就按新的重认，点的还是湘财群
    _list_reorders(chat)
    r = chat.driver.send("湘财群", "刚重启好")
    assert r.ok, r.error
    assert chat.sent == [("湘财群", "刚重启好")]


def test_list_keeps_changing_sends_nothing(chat):
    _list_reorders(chat, always=True)
    r = chat.driver.send("湘财群", "刚重启好")
    assert not r.ok and r.nothing_sent and "一直在变" in r.error and chat.sent == []
    assert r.reason is None  # 什么都没发出：工作台会自动重试


def test_timing_notes_when_popup_not_found(chat, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        assert chat.driver.send("某客户-有数项目群", "回复").ok
        chat.popup = POPUP
        assert chat.driver.send("某客户-有数项目群", "再回复").ok
    first, second = [r.getMessage() for r in caplog.records if r.getMessage().startswith("用时")]
    assert "没找到搜索面板" in first and "没找到搜索面板" not in second
    windows = [r.getMessage() for r in caplog.records if "看得见的窗口" in r.getMessage()]
    assert windows == ["没找到搜索面板，企业微信现在看得见的窗口：MainWnd@0,0,1280x752"]  # 只在没找到时记一次


# ---------- @ 群成员 ----------

G = "某客户-有数项目群"


def at(name, kind=""):
    from wecom_agent.mention import Mention

    return Mention(name, kind)


def test_mention_picked_from_member_list(chat):
    # 筛「张三」时「张三丰」排在前面，要点的是「张三@微信」那一行
    chat.members = ["张三丰", "张三@微信", "李四"]
    r = chat.driver.send(G, "@张三 您好，请清理缓存", mentions=[at("张三", "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == ["张三"]
    # 企业微信 @ 完自己加了空格，回复里名字后面的空格不再重复
    assert chat.sent == [(G, "@张三 您好，请清理缓存")]


def test_two_mentions_in_the_middle(chat):
    chat.members = ["李四", "张三@微信"]
    r = chat.driver.send(G, "好的 @李四 @张三 麻烦看下", mentions=[at("李四", "internal"), at("张三", "wechat")])
    assert r.ok and r.warning is None
    assert chat.picked == ["李四", "张三"]
    assert chat.sent == [(G, "好的 @李四 @张三 麻烦看下")]


def test_mention_when_wecom_adds_no_space(chat):
    chat.members = ["张三"]
    chat.at_space = ""
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三")])
    assert r.ok and r.warning is None and chat.sent == [(G, "@张三 您好")]


@pytest.mark.parametrize("kind, row", [("wechat", "张三@微信"), ("internal", "张三"), ("wecom", "张三@某某科技")])
def test_same_name_told_apart_by_source(chat, kind, row):
    chat.members = ["张三", "张三@微信", "张三@某某科技"]
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三", kind)])
    assert r.ok and r.warning is None
    assert chat.picked == [row.split("@")[0]] and len(chat.sent) == 1


def test_same_name_cannot_tell_sends_plain_text_and_warns(chat):
    chat.members = ["张三@微信", "张三@微信"]
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三", "wechat")])
    assert r.ok
    assert r.warning == "「张三」（群里有 2 个叫「张三」的人，分不清是哪一个）没 @ 上，按普通文字发出，对方收不到 @ 提醒"
    assert chat.picked == [] and chat.sent == [(G, "@张三 您好")]


def test_member_not_in_list_sends_plain_text(chat):
    chat.members = ["李四"]
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三")])
    assert r.ok and "没有找到「张三」" in r.warning
    assert chat.sent == [(G, "@张三 您好")]


def test_no_member_list_sends_plain_text(chat):
    chat.members = ["张三"]
    chat.at_keys = set()
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三")])
    assert r.ok and "没有弹出成员列表" in r.warning
    assert chat.sent == [(G, "@张三 您好")]


def test_at_typed_with_shift2_when_unicode_does_not_pop_up(chat):
    chat.members = ["张三"]
    chat.at_keys = {"shift2"}
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三")])
    assert r.ok and r.warning is None and chat.sent == [(G, "@张三 您好")]
    assert chat.driver._at_keys == "shift2"  # 记住了，下次直接用


def test_unexpected_input_falls_back_to_plain_text(chat):
    # 企业微信插进来的不是这个名字：整段按普通文字重新粘贴，所有人都算没 @ 上
    chat.members = ["张三"]
    chat.at_insert = "张三丰"
    r = chat.driver.send(G, "@张三 您好", mentions=[at("张三")])
    assert r.ok and "「张三」" in r.warning
    assert chat.sent == [(G, "@张三 您好")]


def test_mention_name_is_at_sign_at_end(chat):
    # 真机 12-04：客户的群昵称就叫「@」，回复末尾 @ 他。原来打「@」再打名字「@」，企业微信又弹一个列表，
    # 输入框里成了「@@@」，退回普通文字后末尾的 @ 又弹出列表，回车被列表吃掉，发不出去
    chat.members = ["@ @微信", "alexyang @微信", "李四"]
    content = "镜像也没有换，要不一起换掉？@@"
    r = chat.driver.send(G, content, mentions=[at("@", "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == ["@"]  # 不筛选，在刚弹出的列表里点中「@ @微信」
    assert [(g, t.rstrip()) for g, t in chat.sent] == [(G, content)]


def test_mention_name_is_at_sign_at_start(chat):
    chat.members = ["alexyang @微信", "@ @微信"]
    r = chat.driver.send(G, "@@ 11-25号反馈的问题处理好了", mentions=[at("@", "wechat")])
    assert r.ok and r.warning is None and chat.picked == ["@"]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, "@@ 11-25号反馈的问题处理好了")]


def test_at_sign_name_not_in_list_pasted_and_list_closed_before_send(chat):
    # 列表第一屏里没有他：按普通文字补上（粘贴，不逐字打 @），回复以 @ 结尾弹出的列表先收起再发
    chat.members = ["李四"]
    content = "要不一起换掉？@@"
    r = chat.driver.send(G, content, mentions=[at("@", "wechat")])
    assert r.ok, r.error
    assert "没有找到「@」" in r.warning
    assert chat.sent == [(G, content)] and chat.picked == []


def test_reply_ending_with_at_closes_member_list_before_send(chat):
    chat.members = ["李四"]
    r = chat.driver.send(G, "发到这个邮箱就行：support@")
    assert r.ok, r.error
    assert chat.sent == [(G, "发到这个邮箱就行：support@")] and chat.picked == []


def test_unrecognized_mention_at_end_closes_member_list_before_send(chat):
    # 真机 12-07 平台-小数：回复末尾「@PUMPKIN」，打 @ 时弹出的列表窗口输入名字后就看不见了（筛好的列表换了新窗口），
    # 列表里一个字没认出来、也没按 Esc；名字留在末尾，列表一直开着，按了 5 次发送键都被它拿去选人，一条没发出
    chat.members = ["比心PUMPKIN@微信", "李四"]
    chat.at_list_moves = True
    content = "能连上了，但是连上之后不通外网了。这个能帮忙处理下吗？ @PUMPKIN"
    r = chat.driver.send(G, content, mentions=[at("PUMPKIN", "wechat")])
    assert r.ok, r.error
    assert "「PUMPKIN」" in r.warning and "没 @ 上" in r.warning
    assert chat.sent == [(G, content)] and chat.picked == []


def test_member_list_at_end_that_cannot_be_closed_is_not_sent(chat):
    chat.members = ["比心PUMPKIN@微信"]
    chat.at_list_moves = True
    chat.at_ignores_esc = True
    r = chat.driver.send(G, "这个能帮忙处理下吗？ @PUMPKIN", mentions=[at("PUMPKIN", "wechat")])
    assert not r.ok and "回复末尾是「@PUMPKIN」" in r.error and "收不起来" in r.error
    assert chat.sent == [] and chat.picked == []


def test_mention_at_end_that_worked_does_not_wait_for_member_list(chat, monkeypatch):
    # 末尾那个人真 @ 上了：列表已经收起，按发送键前不用再等它弹出（每条省 0.8 秒）
    chat.members = ["张三@微信"]
    driver = chat.driver
    polls, inside = [], []
    original_popups, original_close = driver._popups, driver._close_member_list

    def popups():
        if inside:
            polls.append(1)
        return original_popups()

    def close(*args):
        inside.append(1)
        try:
            return original_close(*args)
        finally:
            inside.clear()

    monkeypatch.setattr(driver, "_popups", popups)
    monkeypatch.setattr(driver, "_close_member_list", close)
    r = driver.send(G, "好的，已经处理了 @张三", mentions=[at("张三", "wechat")])
    assert r.ok and r.warning is None, r.warning
    assert chat.picked == ["张三"] and polls == []


def test_mention_missing_from_text(chat):
    r = chat.driver.send(G, "您好", mentions=[at("王五")])
    assert r.ok and "找不到「@王五」" in r.warning and chat.sent == [(G, "您好")]


def test_member_list_found_by_screen_change_when_window_box_has_no_text(chat, monkeypatch):
    # 真机上窗口报的范围里认不出字（成员列表外面套着阴影窗口，位置也对不上）：按打 @ 前后画面变了的地方去认
    chat.members = ["sln@微信"]
    pane = chat.driver._pane_box(RECT)
    chat.changed = (10, 10, 200, 80)
    area = (pane[0] + 10, pane[1] + 10, pane[0] + 200, pane[1] + 80)
    original_ocr = chat.ocr

    def ocr(box, image=None, like=None):
        if box == chat.at_box:
            return []  # 阴影窗口的范围：没有字
        if box == area:
            return chat.at_lines()
        return original_ocr(box, image, like)

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)
    r = chat.driver.send(G, "@sln  你好", mentions=[at("sln", "wechat")])
    assert r.ok and r.warning is None, r.warning
    assert chat.picked == ["sln"]
    assert chat.sent == [(G, "@sln\u2005你好")]  # 名字后面多打的空格也不重复



def _misread(chat, monkeypatch, wrong):
    """成员列表识字时把某些字认错（wrong：真字 → 认成的字），点的位置不变。"""
    original_ocr = chat.ocr

    def ocr(box, image=None, like=None):
        lines = original_ocr(box, image, like)
        if box != chat.at_box:
            return lines
        out = []
        for ln in lines:
            text = ln.text
            for a, b in wrong.items():
                text = text.replace(a, b)
            out.append(OcrLine(text, ln.x0, ln.y0, ln.x1, ln.y1))
        return out

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)


@pytest.mark.parametrize("name, wrong", [
    ("思创科技-雒浩东", {"雒": ""}),  # 12-04 真机三次没 @ 上；云端复现识字漏掉「雒」
    ("智扬信达-王偲涵", {"偲": "德"}),
    ("广交数科吴嶷", {"嶷": "疑"}),
    ("吃魚皮の貓", {"魚": "鱼", "貓": "猫"}),
    ("sln", {"l": "I"}),
])
def test_mention_tolerates_misread_rare_characters(chat, monkeypatch, name, wrong):
    chat.members = ["李四", f"{name}@微信"]
    _misread(chat, monkeypatch, wrong)
    r = chat.driver.send(G, f"@{name} 您好", mentions=[at(name, "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == [name]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, f"@{name} 您好")]


def test_colleague_with_alias_in_brackets_is_mentioned(chat):
    # 12-07 真机：列表里是「平台-小帆(平台-小帆)」，点中后企业微信插进输入框的也是「@平台-小帆(平台-小帆) 」，
    # 整段核对把它当成「@平台-小帆」，照常发出（群里显示的就是企业微信 @ 这类同事本来的样子）
    chat.members = ["平台-小帆(平台-小帆)", "李四"]
    r = chat.driver.send(G, "@平台-小帆 帮忙看下", mentions=[at("平台-小帆", "internal")])
    assert r.ok and r.warning is None, r.warning
    assert chat.picked == ["平台-小帆(平台-小帆)"]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, "@平台-小帆(平台-小帆) 帮忙看下")]


def test_short_name_misread_is_not_guessed(chat, monkeypatch):
    # 两个字的名字认错一个字就不猜：可能是另一个人
    chat.members = ["李龙@微信"]
    _misread(chat, monkeypatch, {"龙": "尤"})
    r = chat.driver.send(G, "@李龙 您好", mentions=[at("李龙", "wechat")])
    assert r.ok and "没有找到「李龙」" in r.warning
    assert chat.picked == [] and chat.sent == [(G, "@李龙 您好")]


def test_short_name_with_unreadable_character(chat, monkeypatch):
    # 真机 12-23：微信客户「依阧」，「阧」不在识字的字表里，成员列表里认成「依科」，4 次都没 @ 上
    chat.members, chat.readable = ["依阧@微信", "李四"], frozenset("依科李四微信")
    _misread(chat, monkeypatch, {"阧": "科"})
    r = chat.driver.send(G, "@依阧 您好", mentions=[at("依阧", "wechat")])
    assert r.ok and not r.warning and chat.picked == ["依阧"], r.warning


def test_mention_shown_by_remark_picked_with_alias(chat):
    # 真机 12-07：「平台-小数」号把 PUMPKIN 备注成「比心PUMPKIN」，@ 列表按备注显示；选中后插进输入框的还是 PUMPKIN
    from wecom_agent.mention import Mention

    chat.members = ["比心PUMPKIN@微信", "李四"]
    chat.at_insert = "PUMPKIN"
    r = chat.driver.send(G, "@PUMPKIN 你们VPN怎么上不去了",
                         mentions=[Mention("PUMPKIN", "wechat", "wm1", ["比心PUMPKIN"])])
    assert r.ok and r.warning is None, r.warning
    assert chat.picked == ["比心PUMPKIN"]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, "@PUMPKIN 你们VPN怎么上不去了")]


def test_mention_shown_by_remark_found_without_alias(chat):
    # 工作台没给备注（旧版工作台、查不到）：列表里只有一行带着他的名字，也认
    chat.members = ["比心PUMPKIN@微信", "李四"]
    chat.at_insert = "PUMPKIN"
    r = chat.driver.send(G, "@PUMPKIN 你们VPN怎么上不去了", mentions=[at("PUMPKIN", "wechat")])
    assert r.ok and r.warning is None, r.warning
    assert chat.picked == ["比心PUMPKIN"]


def test_mention_filter_retried_with_remark_and_last_part(chat):
    """真机 12-17 泡泡 #71 锦江-三铝群：群昵称「晶立方-张学锋」，发送号给他的备注是「张学锋-锦江」，列表按备注显示、
    也按备注筛：打「晶立方-张学锋」筛空、列表自己收起。工作台给的备注是旧的「张学峰」（也筛不出），名字最后一段
    「张学锋」筛得出。选中后企业微信插进输入框的是群昵称。"""
    from wecom_agent.mention import Mention

    chat.members = ["张学锋-锦江@微信", "李四"]
    chat.at_closes_when_empty = True
    chat.at_insert = "晶立方-张学锋"
    r = chat.driver.send(G, "@晶立方-张学锋 您好", mentions=[Mention("晶立方-张学锋", "wechat", "wm1", ["张学峰", "剑啸西风"])])
    assert r.ok and r.warning is None, r.warning
    assert chat.picked == ["张学锋-锦江"]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, "@晶立方-张学锋 您好")]


def test_mention_filter_retries_then_plain_text(chat):
    # 换了几种字都筛不出（人已经不在群里）：名字按普通文字补齐，照常发出
    from wecom_agent.mention import Mention

    chat.members = ["李四"]
    chat.at_closes_when_empty = True
    r = chat.driver.send(G, "@晶立方-张学锋 您好", mentions=[Mention("晶立方-张学锋", "wechat", "wm1", ["张学峰"])])
    assert r.ok and "没有找到「晶立方-张学锋」" in r.warning
    assert chat.picked == [] and chat.sent == [(G, "@晶立方-张学锋 您好")]


def _split_rows(chat, monkeypatch, split):
    """成员列表识字时把某一行拆成几段（split：整行 → 各段的字），各段按字数在这一行里从左往右排。"""
    original_ocr = chat.ocr

    def ocr(box, image=None, like=None):
        lines = original_ocr(box, image, like)
        if box != chat.at_box:
            return lines
        out = []
        for ln in lines:
            parts = split.get(ln.text)
            if parts is None:
                out.append(ln)
                continue
            x = ln.x0
            for part in parts:
                width = 12 * len(part)
                out.append(OcrLine(part, x, ln.y0, x + width, ln.y1))
                x += width + 14  # 中间隔着认不出的表情
        # 输入框里回显的「@名字」（表情认不出）
        out.append(OcrLine("@" + re.sub(r"[^\w@]", "", chat.at_query or ""), 300, 720, 360, 740))
        return out

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)


def test_mention_name_with_emoji_split_by_ocr(chat, monkeypatch):
    # 真机 12-10 东北证券群：@「Ivy🌻」，表情认不出，他那一行被认成「Ivy 」和「@微信」两段，原来判没找到
    chat.members = ["Ivy🌻@微信", "李四"]
    _split_rows(chat, monkeypatch, {"Ivy🌻@微信": ["Ivy ", "@微信"]})
    r = chat.driver.send(G, "@Ivy🌻 麻烦看下", mentions=[at("Ivy🌻", "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == ["Ivy🌻"]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, "@Ivy🌻 麻烦看下")]


def test_mention_split_row_joined_when_emoji_read_as_junk(chat, monkeypatch):
    # 表情被认成一个乱字、和来源标签分成两段：单看哪段都不是「带微信标签的他」，拼回一行按相近的字认
    chat.members = ["Ivy🌻@微信", "李四"]
    _split_rows(chat, monkeypatch, {"Ivy🌻@微信": ["Ivy※", "@微信"]})
    r = chat.driver.send(G, "@Ivy🌻 麻烦看下", mentions=[at("Ivy🌻", "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == ["Ivy🌻"]


def test_mention_name_all_emoji(chat, monkeypatch):
    # 真机 12-10 中泰证券群：客户就叫「🎈」，打表情筛完列表只剩他一行，识字只认出「@微信」
    chat.members = ["🎈@微信", "李四"]
    _split_rows(chat, monkeypatch, {"🎈@微信": ["@微信"]})
    r = chat.driver.send(G, "@🎈 您好", mentions=[at("🎈", "wechat")])
    assert r.ok and r.warning is None, (r.error, r.warning)
    assert chat.picked == ["🎈"]
    assert [(g, t.replace("\u2005", " ")) for g, t in chat.sent] == [(G, "@🎈 您好")]


def test_mention_name_all_emoji_not_guessed_among_several(chat, monkeypatch):
    # 筛完还有两个只认出「@微信」的人：分不清，不选，名字按普通文字发出
    chat.members = ["🎈@微信", "🎈🎈@微信"]
    _split_rows(chat, monkeypatch, {"🎈@微信": ["@微信"], "🎈🎈@微信": ["@微信"]})
    r = chat.driver.send(G, "@🎈 您好", mentions=[at("🎈", "wechat")])
    assert r.ok and "分不清" in r.warning
    assert chat.picked == [] and chat.sent == [(G, "@🎈 您好")]


def test_member_rows_join_split_row_but_not_far_toolbar():
    # 12-10 东北证券那次识字的几段（坐标照日志）：工具栏的「快速会议」和他那一行一样高，但隔得远，不拼
    lines = [OcrLine("快速会议", 2144, 1061, 2260, 1090), OcrLine("Ivy ", 1039, 1074, 1090, 1100),
             OcrLine("@微信", 1115, 1075, 1180, 1100), OcrLine("@lvy", 926, 1122, 990, 1150),
             OcrLine("发送(S)", 2239, 1251, 2330, 1280)]
    rows = ui._member_rows(lines)
    assert [r.text for r in rows] == ["Ivy  @微信", "快速会议", "@lvy", "发送(S)"]
    assert (rows[0].x0, rows[0].y0, rows[0].x1, rows[0].y1) == (1039, 1074, 1180, 1100)


def test_loose_pick_of_someone_else_is_undone_by_final_check(chat):
    # 列表里没有他、只有一个名字里带着他名字的别人：点了以后输入框里是别人的名字，整段核对对不上，
    # 退回普通文字发出，不会 @ 错人
    chat.members = ["李龙飞@微信"]
    r = chat.driver.send(G, "@李龙 您好", mentions=[at("李龙", "wechat")])
    assert r.ok and "「李龙」" in r.warning
    assert chat.sent == [(G, "@李龙 您好")]


def test_mention_miss_logs_what_each_pass_saw(chat, monkeypatch, caplog):
    # 12-07 只记了最后一遍「识字范围 None…没有识别到文字」，看不出第一遍认出了什么
    import logging

    chat.members = ["王五@微信"]
    pane = chat.driver._pane_box(RECT)
    chat.changed = (10, 10, 200, 80)
    area = (pane[0] + 10, pane[1] + 10, pane[0] + 200, pane[1] + 80)
    original_ocr = chat.ocr
    shots = []
    monkeypatch.setattr(ui, "save_screen", lambda tag, **kw: shots.append((tag, kw.get("box"))))

    def ocr(box, image=None, like=None):
        if box == chat.at_box:
            return []
        if box == area:
            return [OcrLine("王五@微信", 500, 500, 600, 520), OcrLine("快速会议", 700, 500, 760, 520)]
        return original_ocr(box, image, like)

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)
    with caplog.at_level(logging.INFO, logger="wecom_agent"):
        r = chat.driver.send(G, "@张三 您好", mentions=[at("张三", "wechat")])
    assert r.ok and "没有找到「张三」" in r.warning
    said = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "前面按画面变化" in said and "王五@微信" in said and "快速会议" in said
    assert shots == [("mention-miss", area)]  # 只截成员列表那一块


# ---------- 引用回复 ----------


def quote_of(value, sender="张三", kind="text", own=False, **kw):
    from wecom_agent.server import Quote
    return Quote(sender_name=sender, msg_type=kind, content=value if kind == "text" else "",
                 prefix=f"「{sender}：{value}」\n- - -\n", from_self=own, **kw)


G2 = "某客户-有数项目群"
CUSTOMER = {"kind": "文字", "value": "报表导出一直转圈", "own": False, "sender": "张三"}
AT = "@张三 "  # 引用别人的消息时企业微信自动在输入框里加的 @


@pytest.mark.parametrize("scale", [1, 2])
def test_quote_skips_blue_bubble_and_nested_lines_but_keeps_left_body(chat, scale, monkeypatch, caplog):
    from PIL import Image, ImageDraw

    d = chat.driver
    box = (-160, 50, 800 * scale - 160, 500 * scale + 50)
    frame = Image.new("RGB", (800, 500), (245, 247, 250))
    draw = ImageDraw.Draw(frame)
    said = "合成样本甲"
    lines = []

    def line(x, y, color):
        draw.rectangle((x + 1, y + 4, x + 90, y + 12), fill=color)
        lines.append(OcrLine(said, box[0] + x * scale, box[1] + y * scale,
                             box[0] + (x + 100) * scale, box[1] + (y + 18) * scale))

    # 上面是原话，中间两处是对方气泡里引用的同样文字，最下面是横跨整屏的我方蓝气泡。
    draw.rectangle((20, 50, 200, 90), fill=(196, 213, 235))  # 被选中的左侧气泡
    draw.line((15, 0, 15, 499), fill=(225, 225, 225))  # 会话列表分隔线
    line(35, 62, "black")
    draw.rectangle((20, 125, 235, 270), fill=(228, 231, 235))
    line(46, 145, (110, 113, 119))
    draw.rectangle((32, 194, 34, 234), fill=(206, 209, 215))
    line(46, 205, "black")  # 即使字深，左侧的引用线也能分辨
    draw.rectangle((70, 302, 780, 420), fill=(201, 231, 255))
    line(90, 325, "black")
    frame = frame.resize((800 * scale, 500 * scale), Image.NEAREST)
    monkeypatch.setattr(d.ocr, "read", lambda *a, **kw: list(lines))
    with caplog.at_level("INFO", logger="wecom_agent"):
        assert d._locate_quote(box, frame, quote_of(said), said) == (
            lines[0].x0, lines[0].y0, lines[0].x1, lines[0].y1)
    assert "跳过我方气泡" in caplog.text and "跳过引用块" in caplog.text
    lines.pop(0)
    assert d._locate_quote(box, frame, quote_of(said), said) is None


def test_quote_from_self_keeps_own_side(chat, monkeypatch):
    d = chat.driver
    box = d._chat_box(RECT)
    text = "单元测试文本"
    lines = [OcrLine(text, 350, 100, 480, 120), OcrLine(text, 770, 150, 910, 170)]
    monkeypatch.setattr(d.ocr, "read", lambda *a, **kw: lines)
    assert d._locate_quote(box, Frame(), quote_of(text, own=True), text) == (770, 150, 910, 170)
    assert d._locate_quote(box, Frame(), quote_of(text), text) == (350, 100, 480, 120)
    lines[:] = [OcrLine(text, 393, 230, 965, 250)]  # 起点也在左侧的右对齐长气泡
    assert d._locate_quote(box, Frame(), quote_of(text), text) is None


def test_quote_customer_text_menu_with_delete_still_selects_quote(chat, monkeypatch):
    # 对方的文字也能在本地删除。菜单里有这一项时仍在原处引用，并核对引用条。
    chat.messages[G2] = [dict(CUSTOMER)]
    menu, right_click = chat.menu_lines, chat.driver.gui.rightClick
    clicks = []

    def right(x, y):
        clicks.append((x, y))
        right_click(x, y)

    monkeypatch.setattr(chat.driver.gui, "rightClick", right)
    monkeypatch.setattr(chat, "menu_lines", lambda: menu() + [OcrLine("删除", 600, 420, 660, 438)])
    result = chat.driver.send(G2, "已记录", quote=quote_of(CUSTOMER["value"]))
    assert result.ok and result.quote_mode == "native" and not result.warning
    assert len(clicks) == 1 and chat.recall_clicks == ["引用"]
    assert chat.quote_sent == [(G2, AT + "已记录", CUSTOMER["value"])]


@pytest.mark.parametrize("text", ["样本甲", "@样本甲", "样本"])
def test_auto_at_alone_cannot_verify_quote(chat, text):
    for at in ("@样本甲", "＠样本甲（别名）"):
        assert not chat.driver._looks_quoted([OcrLine(at, 320, 680, 400, 700)], quote_of(text, sender="样本甲"))


def test_quote_native(chat):
    chat.messages[G2] = [dict(CUSTOMER), {"kind": "文字", "value": "我们看一下"}]
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "请清理缓存后重试", "报表导出一直转圈")]
    assert chat.recall_clicks == ["引用"] and not chat.quoted


def test_quote_reply_not_pasted_before_auto_at(chat):
    # 真机 12-07 客服电脑2（0.9.6/0.9.7）：引用别人的消息后，粘贴前点了一下输入框，光标跑到自动加的「@名字」前面，
    # 回复粘在它前面，核对「输入框里有 10 个字，和回复对不上」，连着三次没发出。引用着时不再点输入框
    chat.messages[G2] = [dict(CUSTOMER), {"kind": "文字", "value": "我们看一下"}]
    chat.click_caret_home = True
    r = chat.driver.send(G2, "好的收到了", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "好的收到了", "报表导出一直转圈")]


def test_quote_with_mention_typed_after_auto_at(chat):
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.members = ["张三@微信", "李四@微信"]
    chat.click_caret_home = True
    from wecom_agent.mention import Mention
    r = chat.driver.send(G2, "@李四 帮忙看下", mentions=[Mention("李四", "wechat")], quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.picked == ["李四"]
    assert [(g, t.replace("\u2005", " ")) for g, t, _ in chat.quote_sent] == [(G2, (AT + "@李四 帮忙看下").replace("\u2005", " "))]


def test_plain_reply_click_then_caret_to_end(chat):
    # 没引用时照样先点输入框（单聊侧边栏会拿走键盘），点完按 ctrl+end，光标在哪都粘在末尾
    chat.click_caret_home = True
    r = chat.driver.send(G, "好的")
    assert r.ok, r.error
    assert chat.sent == [(G, "好的")]


def test_quote_does_not_repeat_auto_at(chat):
    # 回复开头本来就 @ 提问的客户：企业微信引用时已经 @ 了他，不再打一遍
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.members = ["张三@微信"]
    from wecom_agent.mention import Mention
    r = chat.driver.send(G2, "@张三 请清理缓存", mentions=[Mention("张三", "wechat")], quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "请清理缓存", "报表导出一直转圈")] and chat.picked == []


def test_quote_with_other_mention(chat):
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.members = ["张三@微信", "李四@微信"]
    from wecom_agent.mention import Mention
    r = chat.driver.send(G2, "@李四 帮忙看下", mentions=[Mention("李四", "wechat")], quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "@李四 帮忙看下", "报表导出一直转圈")] and chat.picked == ["李四"]


@pytest.mark.parametrize("said", ["相同的话", "报表导出一直转圈，换了浏览器也不行", "长" * 30 + "消息第 12 步\n后面还有一行"])
def test_quote_own_text_with_blank_bar(chat, said):
    # 真机 12-22 客服电脑2 测试群：引用自己发的，引用条一直是空的，带着它发出去是真引用、引的就是右键的那条
    chat.bar_blank = True
    chat.messages[G2] = [{"kind": "文字", "value": said},
                         {"kind": "文字", "value": said, "own": False, "sender": "张三"}]
    r = chat.driver.send(G2, "补充一下", quote=quote_of(said, sender="我", own=True))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, "补充一下", said)]


def test_quote_single_chat_blank_bar(chat):
    # 真机 12-22 客服电脑3 13:31：单聊里点「引用」只出来一条空灰条，12-16 起 14 条单聊引用一条都没成
    chat.auto_at, chat.bar_blank = False, True
    chat.messages["张三"] = [dict(CUSTOMER)]
    r = chat.driver.send("张三", "请清理缓存后重试", quote=quote_of("报表导出一直转圈"), single=True)
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [("张三", "请清理缓存后重试", "报表导出一直转圈")]


@pytest.mark.parametrize("broken", ["点中别的那条", "聊天挪动了", "字不够像", "下面还有一行", "上面还有一行"])
def test_quote_blank_bar_wrong_spot_is_written_out(chat, broken):
    # 引用条看不到原话：聊天里右键选中的不是那条、聊天挪动过、字和原话不够像，都不带引用，改成写明引用
    chat.auto_at, chat.bar_blank = False, True
    said = "订单 20261222 导出报错，麻烦看一下是什么原因，谢谢"
    chat.messages["张三"] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                           {"kind": "文字", "value": said, "own": False, "sender": "张三"}]
    chat.wrong_neighbor = broken == "点中别的那条"
    chat.moves_after_quote = 70 if broken == "聊天挪动了" else 0
    if broken == "字不够像":  # 聊天里的是另一个订单，差一个数字
        chat.messages["张三"][1]["value"] = said.replace("1222", "1223")
    if broken == "下面还有一行":  # 另一条更长的消息，原话只是其中一行
        chat.messages["张三"][1]["value"] = said + "\n还有别的问题"
    if broken == "上面还有一行":
        chat.messages["张三"][1]["value"] = "您好在吗\n" + said
    r = chat.driver.send("张三", "已经修好了", quote=quote_of(said), single=True)
    assert r.ok and r.quote_mode == "text" and "没出现这条消息的引用" in r.warning, (r.error, r.warning)
    assert not chat.quoted and not chat.quote_sent
    assert chat.sent == [("张三", f"「张三：{said}」\n- - -\n已经修好了")]


@pytest.mark.parametrize("broken", ["", "点中别的那条", "聊天挪动了", "是另一张像的图"])
def test_quote_own_image_with_blank_bar(chat, tmp_path, monkeypatch, broken):
    # 泡泡 #99 王博：引用自己发的图片，发出去只写「平台-小帆：[图片]」，客户看不出是哪张。
    # 引用条同样是空的，改在聊天里核对：右键选中的是那张、没挪动、和原图一格一格对得上，才带着引用发
    chat.bar_blank = True
    image = tmp_path / "报表截图.png"
    image.write_bytes(b"x")
    picture = {"kind": "图片", "value": image.name}
    chat.messages[G2] = [{"kind": "图片", "value": "别的.png"}, picture]
    x0, x1 = FakeChat.span(picture)
    chat.driver._locate_image = lambda box, frame, path, own=True, **kw: (x0, 220, x1, 240) if own else None
    chat.wrong_neighbor = broken == "点中别的那条"
    held, sure = [], []
    monkeypatch.setattr(ui, "spot_held", lambda box, a, b, at: held.append(at) or broken != "聊天挪动了")
    chat.driver._surely_picture = lambda box, shot, at, path: sure.append((at, path.name)) or broken != "是另一张像的图"
    r = chat.driver.send(G2, "看这张", quote=quote_of("[图片]", sender="我", own=True, kind="image", image=image))
    if broken:
        assert r.ok and r.quote_mode == "text" and not chat.quote_sent and not chat.quoted, (r.error, r.warning)
        assert len(held) == (broken != "点中别的那条") and len(sure) == (broken == "是另一张像的图")
    else:
        assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
        assert chat.quote_sent == [(G2, "看这张", image.name)]
        assert held == [(x0, 220, x1, 240)] and sure == [((x0, 220, x1, 240), image.name)]


def test_quote_group_member_blank_bar_not_trusted(chat):
    # 群里引用别人的，引用条本来有原话：一直是空的就不对劲，照旧去掉引用、写明引用
    chat.bar_blank = True
    chat.messages[G2] = [dict(CUSTOMER)]
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "text" and not chat.quote_sent and not chat.quoted


def test_quote_single_chat_bar_with_text_still_checked(chat):
    # 单聊的引用条要是显示了字，照平常核对引用条：对不上就去掉
    chat.auto_at, chat.wrong_neighbor = False, True
    chat.messages["张三"] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                           {"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三"}]
    r = chat.driver.send("张三", "选条形图组件即可", quote=quote_of("条形图怎么做"), single=True)
    assert r.ok and r.quote_mode == "text" and not chat.quoted and not chat.quote_sent, (r.error, r.warning)


def test_quote_blank_bar_long_message_second_line(chat, monkeypatch):
    # 长消息只按开头 60 个字找，只框住了第一行：接着的行补上再比，够比的字数才算
    d, said = chat.driver, "甲乙丙丁戊己庚辛壬癸" * 4 + "子丑寅卯辰巳午未申酉" * 5
    rows = [OcrLine(said[i:i + 40], 350, 200 + i, 780, 218 + i) for i in (0, 40, 80)]
    for row, y in zip(rows, (200, 224, 248)):
        row.y0, row.y1 = y, y + 18
    d._recall_seen = [OcrLine("上一条", 350, 120, 420, 138), *rows, OcrLine("下一条", 350, 330, 420, 348)]
    seen = "".join(ln.text for ln in d._rest_of_long(rows[:1], said))
    assert ui.surely_same(seen, said) and "下一条" not in seen
    assert not ui.surely_same(rows[0].text, said)
    assert d._rest_of_long(rows[:1], said[:40]) == rows[:1]  # 短消息不补：下面还有字就是另一条


def _compose(bars=(), text_in_bar=False, footer=True):
    """输入框那块的样子：白底，bars 是各条浅灰条的 (y0, y1)，最下面 16 行本来就是浅灰底。"""
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (700, 200), "white")
    draw = ImageDraw.Draw(image)
    for y0, y1 in bars:
        draw.rectangle([10, y0, 690, y1 - 1], fill=(247, 247, 248))
        if text_in_bar:
            draw.rectangle([20, y0 + 6, 120, y1 - 6], fill=(90, 90, 90))
    if footer:
        draw.rectangle([0, 184, 700, 200], fill=(247, 247, 248))
    return image


def test_blank_bar():
    base = _compose()
    assert ui.blank_bar(_compose([(40, 48)]), base)  # 真机 12-22：8 行
    assert ui.blank_bar(_compose([(40, 62)]), base)  # 12 月初更大的窗口：22 行
    assert not ui.blank_bar(base, base)
    assert not ui.blank_bar(_compose([(40, 67)], text_in_bar=True), base)  # 群里引用别人的：条里有原话
    assert not ui.blank_bar(_compose([(20, 100)]), base)  # 一大片灰的不是引用条
    assert not ui.blank_bar(base.resize((600, 200)), base)
    # 右边群成员栏、单聊侧边栏的字正好在灰条那几行；侧边栏把输入框挤窄了（真机 12-22 占 0.58）
    side, side_base = _compose([(40, 48)]), _compose()
    for image in (side, side_base):
        image.paste((250, 250, 250), (420, 0, 700, 200))
        image.paste((60, 60, 60), (450, 38, 520, 50))
    assert ui.blank_bar(side, side_base)
    # 开着群成员栏、引用自己发的图片：灰条只占 0.27（真机 12-22 客服电脑1）
    narrow = _compose()
    narrow.paste((247, 247, 248), (10, 40, 200, 48))
    assert ui.blank_bar(narrow, base)
    # 图片的引用条：缩略图下面露出一截灰底
    thumb = _compose([(40, 90)])
    thumb.paste((130, 160, 190), (12, 42, 688, 80))
    assert not ui.blank_bar(thumb, base)
    typed = _compose()
    typed.paste((0, 0, 0), (12, 44, 60, 60))  # 只有字、没有条
    assert not ui.blank_bar(typed, base)


def test_spot_marked():
    from PIL import Image
    box, before = (300, 80, 1000, 672), Image.new("RGB", (700, 592), (245, 245, 247))
    after = before.copy()
    after.paste((48, 152, 248), (50, 100, 200, 120))  # 右键过的那条蒙上一层蓝（真机的选中底色）
    after.paste((225, 225, 227), (50, 170, 200, 190))  # 另一条旁边悬停时出来的时间：变了，但不是变蓝
    assert ui.spot_marked(box, before, after, (350, 180, 500, 200))
    assert not ui.spot_marked(box, before, after, (350, 250, 500, 270))  # 变色的是上面那条
    assert not ui.spot_marked(box, before, before, (350, 180, 500, 200))


def test_surely_same():
    same = ui.surely_same
    assert same("报表导出一直转圈", "报表导出一直转圈") and same("看下 BI 报表", "看下 Bl 报表，")
    assert not same("报表导出一直转圏", "报表导出一直转圈")  # 短的差一个字也不算
    long = "订单 20261222 导出报错，麻烦看一下是什么原因，换了浏览器也还是不行"
    assert same(long, long + "[微笑]") and same(long.replace("麻", "床"), long)
    assert not same(long.replace("1222", "1223"), long)
    assert not same("「平台-小数：" + long + "」", long)  # 开头写明引用的那种回复、引用块里带名字的
    # 真机 12-22 测试群：「引」右边那一竖多认成一个字母
    assert same("单聊引1用短消息", "单聊引用短消息") and same(long.replace("浏览", "浏I览"), long)
    assert not same("方案2好", "方案好") and not same("第11步", "第1步") and not same("单聊引12用", "单聊引用")
    huge = "第一段说明" * 20
    assert same(huge[:80], huge) and not same("别的话" * 20, huge)
    assert not same("", "") and not same("？？", "！！")


def test_own_quote_block_is_skipped():
    # 自己的回复里引用过自己说的话：引用块里的灰字、竖线旁的字不是原话本身
    from PIL import Image, ImageDraw
    frame = Image.new("RGB", (700, 592), (245, 245, 247))
    draw = ImageDraw.Draw(frame)
    draw.rectangle([400, 90, 690, 170], fill=(202, 225, 255))  # 自己的蓝气泡
    draw.rectangle([412, 98, 413, 122], fill=(172, 194, 222))  # 引用竖线
    draw.rectangle([425, 105, 520, 113], fill=(120, 132, 150))
    draw.rectangle([425, 145, 520, 153], fill=(20, 20, 20))  # 正文黑字
    box = (300, 80, 1000, 672)
    assert ui._quote_line_kind(box, frame, OcrLine("说过的话", 725, 180, 820, 200), own=True)
    assert ui._quote_line_kind(box, frame, OcrLine("回复的话", 725, 220, 820, 240), own=True) is None


def test_quote_own_long_message_located_by_right_edge(chat, monkeypatch):
    # 自己发的长消息占满气泡，左边缘越过了「靠右」那条线：认最右边伸得够远的
    d = chat.driver
    box = d._chat_box(RECT)
    said = "这是一条自己发的长消息，每一行都占满了气泡的宽度，左边缘离聊天区左边很近"
    lines = [OcrLine(said, 393, 230, 965, 250)]
    monkeypatch.setattr(d.ocr, "read", lambda *a, **kw: lines)
    assert d._locate_quote(box, Frame(), quote_of(said, own=True), said) == (393, 230, 965, 250)
    assert d._locate_quote(box, Frame(), quote_of(said + "别的话别的话别的话别的话别的话别的话", own=True), "没说过的话没说过的话没说过的话") is None


def test_quote_strip_appears_late(chat):
    # 真机 12-03：点「引用」后要一秒多引用条才出来
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.quote_delay = 3
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "请清理缓存后重试", "报表导出一直转圈")]


def test_quote_wrong_message_is_dropped(chat):
    # 右键点中了上面那一条：引用条上的原话对不上，去掉引用、改成在开头写明引用的话，绝不带着错的引用发出
    chat.messages[G2] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                         {"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三"}]
    chat.wrong_neighbor = True
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.ok and r.quote_mode == "text" and "没出现这条消息的引用" in r.warning
    assert not chat.quote_sent and not chat.quoted
    assert chat.sent == [(G2, "「张三：条形图怎么做」\n- - -\n选条形图组件即可")]


def test_quote_sent_not_mistaken_for_leftover(chat):
    # 真机 12-03 13:18：引用回复已经发出，输入框空了；核对时 ctrl+c 复制出的是聊天里还选中着的原消息，
    # 不能因此报「输入框没有清空」
    chat.messages[G2] = [dict(CUSTOMER)]
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.chat_selected == "报表导出一直转圈" and chat.inputs[G2] == ""
    # 同一个群接着再发一条（不引用）：原消息还选中着，也照样认得出已发出
    r = chat.driver.send(G2, "还有问题随时找我")
    assert r.ok, r.error
    assert chat.sent[-1] == (G2, "还有问题随时找我")


def _compose_changes_after_send(chat, monkeypatch):
    # 真机 12-16 中粮：按发送键后企业微信窗口从 1280 宽变成约 1016 宽，输入框那块和填回复前的截图对不上了
    real = chat.frame

    def frame(box):
        if box[1] > 500 and box[3] == 800 and box[0] == 300 and chat.sent:
            return Frame(("输入框", "窗口变窄了", repr(chat.inputs.get(chat.current) or "")))
        return real(box)

    monkeypatch.setattr(chat, "frame", frame)


def test_quote_sent_with_compose_changed_counts_as_sent(chat, monkeypatch):
    # 复制出的是聊天里选中着的被引用那条、没有回复：输入框已经空了，算发出（不能报没清空，同事会重发出两条）
    _compose_changes_after_send(chat, monkeypatch)
    chat.messages[G2] = [dict(CUSTOMER)]
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)
    assert len(chat.quote_sent) == 1


def test_quote_not_sent_with_compose_changed_still_reported(chat, monkeypatch):
    _compose_changes_after_send(chat, monkeypatch)
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.send_broken = True
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert not r.ok and "输入框没有清空" in r.error


def test_copied_quoted():
    from wecom_agent.matching import copied_quoted
    assert copied_quoted(" @平台-小帆  老师 这个有结论了吗", "@平台-小帆 老师 这个有结论了吗", "GP侧状态有异常吗")
    assert not copied_quoted("@王洪祥 GP侧状态有异常吗", "@平台-小帆 老师 这个有结论了吗", "GP侧状态有异常吗")
    assert not copied_quoted("好的", "好的", "收到")  # 被引用那条太短，看不出
    assert not copied_quoted("报表导出一直转圈 请清理缓存后重试", "报表导出一直转圈", "请清理缓存后重试")


def test_text_left_in_input_still_reported(chat):
    # 真的没发出去（发送键没反应）：输入框里还是回复，照样报没清空、不算发出
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.send_broken = True
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert not r.ok and "输入框没有清空" in r.error


def test_quote_short_text_must_match_exactly(chat):
    # 聊天里只有差一个字的另一条：不当成要引用的那条
    chat.messages[G2] = [{"kind": "文字", "value": "柱形图怎么做", "own": False, "sender": "张三"}]
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.ok and r.quote_mode == "text" and "没找到" in r.warning and chat.recall_clicks == []


def test_quote_chat_moves_before_right_click(chat, monkeypatch):
    # 找到以后、右键之前来了新消息（或还在滚动）：画面动了就停稳重新找，右键点的还是要引用的那条
    chat.messages[G2] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                         {"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三"}]
    def found_then_move(tag):
        if tag == "quote-found":  # 刚找到，还没右键：上面多出一条，画面往下挪了一条
            chat.messages[G2].insert(0, {"kind": "文字", "value": "早一点的消息", "own": False, "sender": "李四"})

    monkeypatch.setattr(chat.driver, "_quote_shot", found_then_move)
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "选条形图组件即可", "条形图怎么做")]


SANHUA = ("我们这边想了解一下，YouData 的命令行工具（文档见 YouDataCLI.md）\n"
          "有对库表进行权限设置的能力吗。比如通过cli设置某个表的行列权限。")


@pytest.mark.parametrize("bar", [
    "有对库表进行权限设置的能力吗。比如通过c1i设置某个表的行列权限。",  # 只显示最后一段，还认错了一个字（真机 12-08 三花）
    "设置某个表的行列权限。",  # 只显示原话结尾、不到 12 个字（真机 12-08 思摩尔：「度怎么在中间的位置」）
])
def test_quote_bar_shows_only_part_of_long_message(chat, bar):
    # 真机 12-08：引用其实插对了，引用条只显示长消息的一段，核对没认出来，又删掉改成写明引用
    chat.messages[G2] = [{"kind": "文字", "value": SANHUA, "own": False, "sender": "罗生快开门", "wide": True,
                          "bar": bar}]
    r = chat.driver.send(G2, "可以，行列权限在 cli 里能设", quote=quote_of(SANHUA, sender="罗生快开门"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)
    assert chat.quote_sent == [(G2, "@罗生快开门" + chat.at_space + "可以，行列权限在 cli 里能设", SANHUA)]


@pytest.mark.parametrize("bar", ["设置某个表的", "我们这边想了解一下，别的事"])
def test_quote_bar_with_other_text_still_rejected(chat, bar):
    # 只在原话中间、又不够长的一小段，或者开头对上后面不是这条：都不算，照旧去掉引用写明原话
    chat.messages[G2] = [{"kind": "文字", "value": SANHUA, "own": False, "sender": "罗生快开门", "wide": True,
                          "bar": bar}]
    r = chat.driver.send(G2, "可以", quote=quote_of(SANHUA, sender="罗生快开门"))
    assert r.ok and r.quote_mode == "text" and "没出现这条消息的引用" in r.warning, (r.error, r.warning)
    assert not chat.quote_sent and not chat.quoted


@pytest.mark.parametrize("thumb_matches", [True, False])
def test_quote_image_checks_thumbnail_in_input(chat, tmp_path, thumb_matches):
    # 真机 12-08 嗨学网、中意人寿-数仓AI：引用图片其实插对了，引用条是一张缩略图、上面没有「图片」两个字，
    # 被当成对不上删掉了。现在拿原图在输入框里比缩略图：对上了就算引用上；对不上照旧去掉、写明引用
    image = tmp_path / "2026年10月总保费分析报告.png"
    image.write_bytes(b"x")
    picture = {"kind": "图片", "value": image.name, "own": False, "sender": "玉杰"}
    chat.messages[G2] = [picture, {"kind": "文字", "value": "我们看一下"}]
    bar_checks = []

    def locate_image(box, frame, path, own=True, **kw):
        if own is None:  # 核对输入框里引用条的缩略图（只露出最下面一截：tail）
            assert kw.get("tail") == ui.BAR_TAIL
            bar_checks.append(path.name)
            return (320, 600, 380, 660) if thumb_matches and chat.quoted.get(G2) is picture else None
        x0, x1 = FakeChat.span(picture)
        return (x0, 150, x1, 170) if not own and path.name == picture["value"] else None

    chat.driver._locate_image = locate_image
    r = chat.driver.send(G2, "这个报告我们看一下", quote=quote_of("[图片]", sender="玉杰", kind="image", image=image))
    assert bar_checks and bar_checks[0] == image.name
    if thumb_matches:
        assert r.ok and r.quote_mode == "native", (r.error, r.warning)
        # 企业微信自动加的「@玉杰」认出来了，回复前不再重复 @
        assert chat.quote_sent == [(G2, "@玉杰" + chat.at_space + "这个报告我们看一下", image.name)]
    else:
        assert r.ok and r.quote_mode == "text" and "没出现这条消息的引用" in r.warning, (r.error, r.warning)
        assert not chat.quote_sent and not chat.quoted


def test_quote_only_scrollbar_changed_still_quotes(chat, monkeypatch):
    # 真机 12-07 中鼎立天：右键前复查连着三次说画面变了，可那段时间群里没有新消息、三次找到的位置一模一样
    # （最可能是翻屏后滚动条淡出这种和消息无关的变化），结果没引用上。
    # 现在画面别处变了、要点的那条和它上下一圈没变，就照常点
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.spot_moves = False  # 要引用的那条没挪过
    monkeypatch.setattr(chat.driver, "_quote_shot",
                        lambda tag: setattr(chat, "decor", chat.decor + 1) if tag == "quote-found" else None)
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "请清理缓存后重试", "报表导出一直转圈")]


@pytest.mark.parametrize("setup,why", [
    (lambda c: c.messages.__setitem__(G2, []), "没找到"),
    (lambda c: setattr(c, "menu_quote", False), "没认出「引用」"),
    (lambda c: setattr(c, "quote_broken", True), "没出现这条消息的引用"),
])
def test_quote_falls_back_to_text(chat, setup, why):
    chat.messages[G2] = [dict(CUSTOMER)]
    setup(chat)
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "text" and why in r.warning, (r.error, r.warning)
    assert chat.sent == [(G2, "「张三：报表导出一直转圈」\n- - -\n请清理缓存后重试")]
    assert not chat.quote_sent and not chat.quoted and chat.recall_menu is None


def _is_compose(box):
    return box[1] > 500 and box[3] == 800 and box[0] == 300


MENU_BOX = (590, 290, 680, 440)  # 假的企业微信右键菜单窗口的范围（见 chat 夹具里的 list_popups）


def test_quote_reads_only_menu_window_fast(chat):
    # 真机 12-11~12-18：菜单是单独的小窗口时，原来先大范围识字（几乎次次漏认「引用」）、再只认菜单那块重认。
    # 现在直接只认菜单那块，先用快办法（按搜索结果区的放大倍数）；输入框那块也先用快办法
    chat.messages[G2] = [dict(CUSTOMER)]
    reads = []
    real = chat.driver.ocr.read

    def read(box, image=None, like=None):
        reads.append((box, like))
        return real(box, image, like)

    chat.driver.ocr.read = read
    r = chat.driver.send(G2, "刚重启好", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    menu_reads = [(box, like) for box, like in reads if chat.recall_menu is None and box == MENU_BOX]
    assert menu_reads == [(MENU_BOX, chat.driver._like(RECT))]
    # 没有大范围识字：认菜单的只有菜单那块
    assert not [box for box, _ in reads if box[0] >= 100 and box[1] != 80 and box[3] - box[1] > 400
                and not _is_compose(box) and box[2] - box[0] < 900]
    compose = [like for box, like in reads if _is_compose(box)]
    assert compose and all(like == chat.driver._like(RECT) for like in compose)  # 输入框都用快办法认对了


def test_quote_bar_misread_fast_reads_again_slow(chat):
    # 快办法没认出引用条上的原话：按原来的办法再认同一张，认对了照样算引用上（核对标准不变）
    chat.messages[G2] = [dict(CUSTOMER)]
    real = chat.driver.ocr.read
    slow = []

    def read(box, image=None, like=None):
        if _is_compose(box) and image is not None and image[3] == "None":
            lines = []  # 点「引用」前截的那张：上面还没有引用条（假的识字不看图，这里按截图时的样子给）
        else:
            lines = real(box, image, like)
        if _is_compose(box):
            if like is not None:
                return [ln for ln in lines if not ln.text.startswith("报表")]
            slow.append(box)
        return lines

    chat.driver.ocr.read = read
    r = chat.driver.send(G2, "刚重启好", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "刚重启好", "报表导出一直转圈")]
    assert len(slow) == 2  # 输入框原来的样子、出现引用条后的样子各按原来的办法认一次
    assert "引用条识字用了慢办法" in chat.driver.timing()


def test_quote_bar_wrong_both_ways_is_dropped(chat):
    # 两种办法认出的都对不上：照旧去掉引用、写明引用
    chat.messages[G2] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                         {"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三"}]
    chat.wrong_neighbor = True
    likes = []
    real = chat.driver.ocr.read

    def read(box, image=None, like=None):
        if _is_compose(box):
            likes.append(like)
        return real(box, image, like)

    chat.driver.ocr.read = read
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert r.ok and r.quote_mode == "text" and "没出现这条消息的引用" in r.warning
    assert not chat.quote_sent and None in likes and chat.driver._like(RECT) in likes


def test_scroll_back_to_newest_without_pause(chat, monkeypatch):
    # 回到最新消息时格与格之间不停 0.02 秒（没记着上次翻了几格时要滚 62 格）；往上翻屏照旧，滚完把停顿改回来
    chat.driver.gui.PAUSE = 0.02
    pauses = []
    real = chat.driver.gui.scroll
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (pauses.append((amount, chat.driver.gui.PAUSE)),
                                                                   real(amount)))
    chat.messages[G2] = [{"kind": "文字", "value": "上周五那个报表导不出来", "own": False, "sender": "张三", "dist": 3000}]
    r = chat.driver.send(G2, "已经修好了", quote=quote_of("上周五那个报表导不出来"))
    assert r.quote_mode == "native", (r.error, r.warning)
    downs = [pause for amount, pause in pauses if amount < 0]
    ups = [pause for amount, pause in pauses if amount > 0]
    assert len(downs) == 3 * 19 + 5 and set(downs) == {ui.FAST_WHEEL_PAUSE}
    assert ups and set(ups) == {0.02}
    assert chat.driver.gui.PAUSE == 0.02


def test_quote_menu_misread_reads_menu_again(chat):
    # 真机 12-03 虚拟机：右键菜单里有「引用」，第一次识字漏了；只认菜单那块再认一次就认出来了
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.menu_misses = 1
    r = chat.driver.send(G2, "刚重启好", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, AT + "刚重启好", "报表导出一直转圈")]


@pytest.mark.parametrize("late", [True, False])
def test_image_quote_menu_after_first_read(chat, tmp_path, late):
    # 12-16 2 号机：右键后一个菜单项也没认出。识字时才弹出来就补认，始终没弹就不再点、不按 Esc。
    image = tmp_path / "报表.png"
    image.write_bytes(b"x")
    chat.messages[G2] = [{"kind": "图片", "value": image.name, "own": False, "sender": "张三"}]
    chat.driver._locate_image = lambda *args, **kw: (350, 150, 470, 170)
    chat.esc_hides = True
    clicks = []
    chat.driver.gui.rightClick = lambda x, y: clicks.append((x, y))
    read = chat.driver.ocr.read
    first = True

    def delayed(box, **kw):
        nonlocal first
        if clicks and first:
            first = False
            if late:
                chat.right_click(*clicks[0])
            return []
        return read(box, **kw)

    chat.driver.ocr.read = delayed
    r = chat.driver.send(G2, "收到", quote=quote_of("[图片]", kind="image", image=image))
    assert r.ok and len(clicks) == 1 and chat.cover is None and len(chat.sent) == 1
    if late:
        assert r.quote_mode == "native" and chat.recall_clicks == ["引用"]
        assert chat.quote_sent == [(G2, AT + "收到", image.name)]
    else:
        assert r.quote_mode == "text" and "没认出菜单" in r.warning
        assert not chat.recall_clicks and not chat.quote_sent


def test_quote_menu_missing_after_image_still_sends_text(chat, tmp_path):
    # 真机 12-03：先发了图片，引用时菜单里认不出「引用」、按 Esc 关了菜单，键盘留在聊天记录上，
    # 回复粘贴不进输入框、没发出。现在先点回输入框，改成在开头写明引用的话照常发出
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.menu_misses = 2
    image = tmp_path / "image.png"
    image.write_bytes(b"x")
    r = chat.driver.send(G2, "刚重启好", files=[image], quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "text" and "没认出「引用」" in r.warning, (r.error, r.warning)
    assert chat.sent == [(G2, ("图片", "image.png")), (G2, "「张三：报表导出一直转圈」\n- - -\n刚重启好")]


def test_quote_not_sent_drops_quote(chat):
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.input_broken = True
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert not r.ok and r.nothing_sent and "没能把回复填进" in r.error
    assert not chat.quoted and not chat.sent  # 引用已去掉，不会带到下一条回复上


def test_too_long_reply_is_cancelled_and_reported(chat):
    # 真机 12-23 客服电脑1：1.4 万字按发送键弹出「字数超出限制…是否转为智能文档」，框一直开着，
    # 那条报了「已发出」，后面每一条都报「当前打开的聊天不是…」
    chat.max_chars = 5000
    r = chat.driver.send(G2, "长" * 14000)
    assert not r.ok and "14000 个字" in r.error and "没有发出" in r.error and not r.nothing_sent
    assert chat.too_long_clicks == ["取消"] and not chat.sent and not chat.inputs.get(G2)
    r = chat.driver.send(G2, "您好")
    assert r.ok and chat.sent == [(G2, "您好")]
    assert chat.driver.send(G2, "长" * 3000).ok and len(chat.sent) == 2


def test_too_long_prompt_left_open_is_closed_first(chat):
    chat.too_long = True
    r = chat.driver.send(G2, "您好")
    assert r.ok, r.error
    assert chat.too_long_clicks == ["取消"] and chat.sent == [(G2, "您好")]


@pytest.fixture()
def sheet(tmp_path):
    path = tmp_path / "清单.xlsx"
    path.write_bytes(b"x" * 2048)
    return path


def test_sheet_prompt_original_file_goes_out_directly(chat, sheet):
    # 真机 12-23：发要人填的表格弹出劝人转在线表格的说明，盖住整个窗口；点「使用原文件」直接发出去，不经过输入框
    chat.sheet_prompts = 1
    r = chat.driver.send(G2, "请看附件", files=[sheet])
    assert r.ok and chat.sheet_clicks == ["使用原文件"], r.error
    assert chat.sent == [(G2, ("文件", "清单.xlsx")), (G2, "请看附件")]


def test_sheet_prompt_original_file_in_input_is_sent(chat, sheet):
    # 要是点完只是放进了输入框，就照常按发送键
    chat.sheet_prompts, chat.sheet_sends = 1, False
    r = chat.driver.send(G2, "请看附件", files=[sheet])
    assert r.ok and chat.sheet_clicks == ["使用原文件"], r.error
    assert chat.sent == [(G2, ("文件", "清单.xlsx")), (G2, "请看附件")]


def test_sheet_prompt_file_not_seen_afterwards(chat, sheet, monkeypatch):
    # 点完在聊天里没看到文件：不再粘一次，也不能告诉工作台「肯定没发出」（会自动重发成两份）
    chat.sheet_prompts = 1
    monkeypatch.setattr(chat, "message_lines", lambda box: [])
    r = chat.driver.send(G2, "请看附件", files=[sheet])
    assert not r.ok and not r.nothing_sent and "请到群里确认" in r.error
    assert chat.sent == [(G2, ("文件", "清单.xlsx"))]


def test_sheet_prompt_old_copy_of_the_file_does_not_count(chat, sheet, monkeypatch):
    # 群里本来就有一份同名同样大小的，点完聊天区没有变化：没发出去，不能当成发出了
    chat.sheet_prompts = 1
    chat.messages[G2] = [{"kind": "文件", "value": "清单.xlsx", "own": True}]
    monkeypatch.setattr(chat, "send_sheet", lambda: None)
    r = chat.driver.send(G2, "请看附件", files=[sheet])
    assert not r.ok and "请到群里确认" in r.error and not chat.sent


def test_sheet_prompt_in_another_group_is_closed(chat, sheet, monkeypatch):
    # 点「使用原文件」就等于发送：点之前群名对不上，关掉说明、不发
    chat.sheet_prompts = 1
    real = chat.hotkey

    def hotkey(*keys):
        real(*keys)
        if chat.sheet_prompt:
            chat.current = "某客户-有数项目群二期"
    monkeypatch.setattr(chat.driver.gui, "hotkey", hotkey)
    r = chat.driver.send(G2, "请看附件", files=[sheet])
    assert not r.ok and r.nothing_sent and "当前打开的聊天不是" in r.error
    assert not chat.sheet_clicks and not chat.sheet_prompt and not chat.sent


def test_sheet_prompt_left_open_is_closed_first(chat):
    chat.sheet_prompt = True
    r = chat.driver.send(G2, "您好")
    assert r.ok and chat.sent == [(G2, "您好")] and not chat.sheet_clicks, r.error


def test_unknown_dialog_is_not_clicked(chat, monkeypatch):
    chat.sheet_prompt = True
    monkeypatch.setattr(chat, "SHEET", [ln for ln in chat.SHEET if ln.text != "使用原文件"])
    r = chat.driver.send(G2, "您好")
    assert not r.ok and r.nothing_sent and not chat.sheet_clicks and not chat.sent


def test_too_long_button_needs_all_three():
    lines = FakeChat.TOO_LONG
    assert WeComDriver._too_long_button(lines) == (750, 437)
    assert WeComDriver._too_long_button(lines[:4]) is None  # 没认出「取消」
    assert WeComDriver._too_long_button(lines[:3] + lines[4:]) is None
    assert WeComDriver._too_long_button(lines[2:]) is None  # 别的提示框也可能有「取消」


def test_unseen_characters_dropped_by_input_still_sent(chat):
    # 真机 12-23 客服电脑1：1.4 万字的回复里有两个表情后面跟着 U+FE0F，企业微信输入框把它们丢了，
    # 复制出来少两个字，三次都判「没能把回复填进企业微信的输入框」。真的少了字的照旧不发
    chat.input_drops = "\ufe0f\x7f"
    r = chat.driver.send(G2, "\u2757\ufe0f 先备份\n\U0001f6e0\ufe0f 再升级")
    assert r.ok and not r.warning, (r.error, r.warning)
    assert chat.sent == [(G2, "\u2757 先备份\n\U0001f6e0 再升级")]
    chat.messages[G2] = [dict(CUSTOMER)]
    r = chat.driver.send(G2, "\u2757\ufe0f 先备份", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    chat.input_drops = "份"
    r = chat.driver.send(G2, "\u2757\ufe0f 先备份")
    assert not r.ok and r.nothing_sent and "没能把回复填进" in r.error


def test_unseen_characters_after_mention_still_mention(chat):
    # 真机 12-17：三条回复「@名字」后面带着 U+007F，输入框里没有，核对不过，@ 没生效、按普通文字发出
    from wecom_agent.mention import Mention
    chat.input_drops, chat.members = "\x7f", ["张三@微信", "李四@微信"]
    r = chat.driver.send(G2, "@李四\x7f 帮忙看下", mentions=[Mention("李四", "wechat")])
    assert r.ok and not r.warning and chat.picked == ["李四"], (r.error, r.warning)


def test_quote_left_behind_is_reported(chat):
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.input_broken = True
    chat.drop_by = "nothing"
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert not r.ok and "可能还留着引用" in r.error


def test_quote_wrong_and_cannot_drop_sends_nothing(chat):
    chat.messages[G2] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                         {"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三"}]
    chat.wrong_neighbor = True
    chat.drop_by = "nothing"
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert not r.ok and r.nothing_sent and "把引用点掉" in r.error and not chat.sent


def test_quote_text_with_face(chat, monkeypatch):
    # 真机 12-23 客服电脑1：原话开头是表情，存档写成「[抱拳]」，聊天里是图、只认得出后面几个字，往上翻完也没找到（引用条上是字「[抱拳]」）
    chat.messages[G2] = [{"kind": "文字", "value": "[抱拳]好的吧", "shown": "好的吧", "bar": "[抱拳]好的吧",
                          "own": False, "sender": "张三"}]
    monkeypatch.setattr(ui, "beside_face", lambda box, frame, location: True)
    r = chat.driver.send(G2, "已处理", quote=quote_of("[抱拳]好的吧"))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)


def test_quote_text_with_face_is_not_the_one_without(chat, monkeypatch):
    # 字一样、旁边没有表情的是另一条
    chat.messages[G2] = [{"kind": "文字", "value": "好的吧", "own": False, "sender": "李四"}]
    monkeypatch.setattr(ui, "beside_face", lambda box, frame, location: False)
    r = chat.driver.send(G2, "已处理", quote=quote_of("[抱拳]好的吧"))
    assert r.ok and r.quote_mode == "text" and not chat.quote_sent


@pytest.mark.parametrize("bar_text, mode", [("[抱拳]好的吧", "native"), ("好的吧", "text")])
def test_quote_text_with_face_skips_the_plain_one_below(chat, monkeypatch, bar_text, mode):
    # 同一屏下面还有一条没有表情的同样的话：引上面有表情的那条；引用条上看不到表情就对不上，写明引用
    chat.messages[G2] = [{"kind": "文字", "value": "[抱拳]好的吧", "shown": "好的吧", "bar": bar_text, "own": False, "sender": "张三"},
                         {"kind": "文字", "value": "好的吧", "own": False, "sender": "李四"}]
    monkeypatch.setattr(ui, "beside_face", lambda box, frame, location: location[1] < box[1] + 100)
    r = chat.driver.send(G2, "已处理", quote=quote_of("[抱拳]好的吧"))
    assert r.ok and r.quote_mode == mode, (r.quote_mode, r.warning)
    assert [value for _, _, value in chat.quote_sent] == (["[抱拳]好的吧"] if mode == "native" else [])


@pytest.mark.parametrize("said", ["[图片]好的吧", "[163683]好的吧"])
def test_quote_brackets_that_are_not_faces(chat, monkeypatch, said):
    chat.messages[G2] = [{"kind": "文字", "value": "好的吧", "own": False, "sender": "李四"}]
    monkeypatch.setattr(ui, "beside_face", lambda box, frame, location: True)
    r = chat.driver.send(G2, "已处理", quote=quote_of(said))
    assert r.ok and r.quote_mode == "text" and not chat.quote_sent


def test_beside_face():
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (400, 100), "white")
    draw = ImageDraw.Draw(img)
    for x in range(100, 150, 4):  # 字：黑笔画，边上有一列红黄色的描边
        draw.line((x, 42, x, 58), fill="black", width=2)
        draw.line((x + 2, 42, x + 2, 58), fill=(240, 180, 100))
    draw.rectangle((152, 42, 240, 58), fill=(40, 110, 220))  # 蓝色的 @
    draw.rectangle((20, 30, 60, 70), fill=(230, 160, 60))  # 橙色的东西，离得远
    box, words = (300, 80, 700, 180), (400, 122, 541, 138)
    assert not ui.beside_face(box, img, words)
    draw.ellipse((78, 40, 97, 59), fill=(255, 200, 60))  # 紧挨着字左边的笑脸
    assert ui.beside_face(box, img, words)


def _cut(chat, monkeypatch, text, at):
    """识字把 text 这行切成两段，后半段从聊天区中间开始。"""
    real = chat.message_lines

    def lines(box):
        out = []
        for ln in real(box):
            if ln.text == text:
                out += [OcrLine(text[:at], ln.x0, ln.y0 + 1, 700, ln.y1), OcrLine(text[at:], 712, ln.y0, 900, ln.y1)]
            else:
                out.append(ln)
        return out
    monkeypatch.setattr(chat, "message_lines", lines)


@pytest.mark.parametrize("said", ["麻烦看下这个报错怎么处理@小易-紧急热线", "看下@小易"])
def test_quote_line_cut_in_two(chat, monkeypatch, said):
    # 真机 12-23 客服电脑1：客户的话末尾 @ 了人，那段有底色、被切成单独一段，当成了右边自己发的字，往上翻了 17 屏没找到
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "张三", "wide": True}]
    _cut(chat, monkeypatch, said, said.index("@"))
    r = chat.driver.send(G2, "已处理", quote=quote_of(said))
    assert r.ok and r.quote_mode == "native", (r.error, r.warning)


def test_row_tails_needs_a_head_close_by():
    from wecom_agent.matching import row_tails
    head, near, far = OcrLine("左边", 330, 100, 420, 118), OcrLine("接着", 430, 100, 520, 118), OcrLine("远处", 700, 100, 800, 118)
    own = OcrLine("自己发的", 700, 160, 900, 178)
    lines = [head, near, far, own]
    assert row_tails(lines, [head], 420) == [near]
    assert row_tails(lines, [], 420) == []


def test_quote_menu_item_over_quote_block(chat):
    # 真机 12-23 重庆医药群：点完「引用」鼠标正好停在别人消息的引用块上，弹出的浮框盖住输入框，连着 6 次没发出
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.hover_card, chat.esc_hides = "客户引用的一大段别的话，和要引用的那条没有关系", True
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "native" and chat.quote_sent and chat.cover is None, (r.error, r.warning)


def test_quote_drop_never_hides_wecom(chat):
    # 去不掉引用时不按 Esc：企业微信会缩进托盘
    chat.messages[G2] = [{"kind": "文字", "value": "折线图怎么做", "own": False, "sender": "张三"},
                         {"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "张三"}]
    chat.wrong_neighbor, chat.drop_by, chat.esc_hides = True, "nothing", True
    r = chat.driver.send(G2, "选条形图组件即可", quote=quote_of("条形图怎么做"))
    assert not r.ok and r.nothing_sent and chat.cover is None and not chat.sent


def test_quote_does_not_click_quote_text_outside_menu(chat, monkeypatch):
    chat.messages[G2] = [dict(CUSTOMER)]
    real = chat.menu_lines
    monkeypatch.setattr(chat, "menu_lines", lambda: [ln for ln in real() if ln.text != "引用"]
                        + [OcrLine("引用", 100, 700, 140, 720)])
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert r.ok and r.quote_mode == "text" and not chat.quote_sent and "引用" not in chat.recall_clicks


def test_quote_group_changed_before_click(chat, monkeypatch):
    chat.messages[G2] = [dict(CUSTOMER)]
    real = chat.driver.gui.rightClick

    def switched(x, y):
        real(x, y)
        chat.current = "某客户-有数项目群二期"

    monkeypatch.setattr(chat.driver.gui, "rightClick", switched)
    r = chat.driver.send(G2, "请清理缓存后重试", quote=quote_of("报表导出一直转圈"))
    assert not r.ok and "当前打开的聊天不是" in r.error and not chat.sent and "引用" not in chat.recall_clicks


def test_quote_image_without_download_falls_back(chat):
    r = chat.driver.send(G2, "收到", quote=quote_of("[图片]", kind="image"))
    assert r.ok and r.quote_mode == "text" and "图片没下载下来" in r.warning


@pytest.mark.parametrize("survives", [False, True])
def test_quote_focus_stolen_refill(chat, survives):
    # @ 时键盘被抢走、切回来清空重填：真机上全选删除会把引用一起删掉，就改成在开头写明引用；
    # 引用还在的话照样真引用（企业微信自动加的 @ 被清掉了，按原来的回复重填）。别的程序里一个键都没按
    chat.messages[G2] = [dict(CUSTOMER)]
    chat.members = ["张三@微信", "李四@微信"]
    chat.steal_on_at = 1
    if survives:
        chat.drop_by = "backspace"
    from wecom_agent.mention import Mention
    r = chat.driver.send(G2, "@李四 帮忙看下", mentions=[Mention("李四", "wechat")], quote=quote_of("报表导出一直转圈"))
    assert r.ok and chat.leaked == [], (r.error, r.warning)
    if survives:
        assert r.quote_mode == "native" and chat.quote_sent == [(G2, "@李四 帮忙看下", "报表导出一直转圈")]
    else:
        assert r.quote_mode == "text" and "重填时引用被清掉了" in r.warning and not chat.quote_sent
        assert chat.sent[-1][1].startswith("「张三：报表导出一直转圈」")


def test_quote_message_starting_with_at(chat):
    # 真机 12-04：客户的话本身以「@平台-小数」开头，引用条那行也以 @ 开头，被当成企业微信自动加的「@名字」去掉了，
    # 报「点了引用后输入框里没出现这条消息的引用」，改成了在开头写明引用的话
    said = "@平台-小数 收盘后是只把Neo4j下线的处理掉，另一个改路径等月底扩容再处理"
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "湘财-成圆", "wide": True}]
    r = chat.driver.send(G2, "好的，那我先把旧的停掉", quote=quote_of(said, sender="湘财-成圆"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent == [(G2, "@湘财-成圆" + chat.at_space + "好的，那我先把旧的停掉", said)]


def test_quote_right_click_avoids_at_name(chat):
    # 真机 12-04 广州公交群：要引用的话以「@BI-小易-紧急热线…」开头，原来右键点在正中、落在蓝色的 @ 名字上，
    # 不弹菜单；接着按 Esc，企业微信缩进托盘，报「被 explorer 挡住」，连着 6 次没发出
    said = "@BI-小易-紧急热线0571-22930369 这个是什么问题?"
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "广州公交-李工", "wide": True}]
    chat.at_names_dead = chat.esc_hides = True
    r = chat.driver.send(G2, "这个是导出超时了，我们看一下", quote=quote_of(said, sender="广州公交-李工"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)
    assert chat.quote_sent and chat.quote_sent[0][2] == said


def test_quote_right_click_avoids_at_name_without_space(chat):
    # 真机 12-09 三花、嗨学网：识字没认出 @名字后面的空格，整行都当成名字躲开、点了框的正中，又落在名字上
    said = "@BI-小易-紧急热线0571-22930369 这个是什么问题?"
    chat.messages[G2] = [{"kind": "文字", "value": said, "shown": said.replace(" ", ""), "own": False,
                          "sender": "三花-李江蔚", "wide": True}]
    chat.at_names_dead = chat.esc_hides = True
    r = chat.driver.send(G2, "这个是导出超时了，我们看一下", quote=quote_of(said, sender="三花-李江蔚"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)


def test_quote_no_menu_does_not_press_esc(chat):
    # 右键后什么都没弹出来：不按 Esc（按了企业微信会缩进托盘），改成在开头写明引用的话照常发出
    said = "@BI-小易-紧急热线0571-22930369"
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "广州公交-李工", "wide": True}]
    chat.at_names_dead = chat.esc_hides = True
    r = chat.driver.send(G2, "在的", quote=quote_of(said, sender="广州公交-李工"))
    assert r.ok and r.quote_mode == "text" and "没认出菜单" in r.warning, (r.error, r.warning)
    assert chat.cover is None and len(chat.sent) == 1


def test_recall_right_click_avoids_at_name(chat):
    # 自己发的回复常以「@客户」开头：撤回时右键也要避开 @ 名字
    sent = "@广州公交-李工 好的，收到"
    chat.messages[G2] = [{"kind": "文字", "value": sent, "own": True, "wide": True}]
    chat.at_names_dead = chat.esc_hides = True
    r = chat.driver.recall(G2, sent)
    assert r.ok, r.error
    assert chat.recall_order == [sent]


def test_click_spot_skips_mentions():
    from wecom_agent.ui import click_spot

    box = (0, 0, 1000, 100)
    line = OcrLine("@BI-小易-紧急热线0571-22930369 这个是什么问题?", 100, 40, 500, 60)
    x, y = click_spot([line], box)
    assert x > 100 + 400 * 30 / 46 and y == 50  # 落在「这个是什么问题?」上
    tail = OcrLine("麻烦看下 @张三", 100, 40, 300, 60)
    assert click_spot([tail], box)[0] < 100 + 200 * 9 / 15  # 「麻烦看下」那段
    assert click_spot([OcrLine("@张三", 100, 40, 160, 60)], box) == (500, 50)  # 整条都是 @：点框的正中
    assert click_spot([line], (600, 0, 900, 100)) == (750, 50)  # 框外的字不算


def test_click_spot_when_space_after_mention_not_read():
    # 真机 12-09 三花、嗨学网：识字没认出 @名字后面的空格，整行都被当成名字躲开了
    from wecom_agent.ui import click_spot

    box = (0, 0, 1000, 100)
    name = "BI-小易-紧急热线0571-22930369"
    line = OcrLine(f"@{name}这个是什么问题?", 100, 40, 500, 60)
    assert click_spot([line], box) == (500, 50)  # 不知道名字：整行都躲，只能点框的正中
    x, _ = click_spot([line], box, [name])
    assert x > 100 + 400 * 30 / 46  # 知道名字：落在「这个是什么问题?」上
    alias = OcrLine(f"@{name}({name})帮忙看下", 100, 40, 700, 60)
    total = 2 * len(name) + 3 + 8
    assert click_spot([alias], box, [name])[0] > 100 + 600 * (total - 8) / total  # 括号里的别名也躲开
    other = OcrLine("@网易-唐伊杰老师帮忙看下", 100, 40, 400, 60)
    assert click_spot([other], box, [name]) == (500, 50)  # 不是原话里 @ 的名字：照旧整段都躲


@pytest.mark.parametrize("bar", ["设备ID：706，麻..", "设备ID：706，麻…", "这台设备为什么一直连不上"])
def test_quote_bar_truncated_counts(chat, monkeypatch, bar):
    # 真机 12-04（客服电脑1）：长消息的引用条末尾被截断成「..」、或只显示其中一段，看得到的那段对上原话也算引用上了
    said = "设备ID：706，麻烦帮忙看一下这台设备为什么一直连不上"
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "张三", "wide": True}]
    real = chat.ocr

    def ocr(box, image=None, like=None):
        lines = real(box, image, like)
        return [OcrLine(bar, ln.x0, ln.y0, ln.x1, ln.y1) if ln.text == said else ln for ln in lines] if box[0] == 300 and box[3] == 800 else lines

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)
    r = chat.driver.send(G2, "我们看一下", quote=quote_of(said))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)


def test_quote_bar_part_of_other_message_not_accepted(chat, monkeypatch):
    # 截断的开头太短、或者看得到的那段不在原话里：不算引用上，去掉引用、改成写明引用的话
    said = "设备ID：706，麻烦帮忙看一下这台设备为什么一直连不上"
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "张三", "wide": True}]
    real = chat.ocr

    def ocr(box, image=None, like=None):
        lines = real(box, image, like)
        if box[0] == 300 and box[3] == 800:
            return [OcrLine("设备ID..", ln.x0, ln.y0, ln.x1, ln.y1) if ln.text == said else ln for ln in lines]
        return lines

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)
    r = chat.driver.send(G2, "我们看一下", quote=quote_of(said))
    assert r.ok and r.quote_mode == "text" and not chat.quote_sent


FOUR_LINES = "@平台-小帆 您好\n昨晚的任务又跑失败了麻烦看看\n报错：看下附件图\n报错和上周一样\n现在下游都在等数据"


def bar(*texts):
    """输入框里从上到下的几行字。"""
    return [OcrLine(t, 320, 640 + i * 20, 600, 656 + i * 20) for i, t in enumerate(texts)]


@pytest.mark.parametrize("texts,ok", [
    (["昨晚的任务又跑失…"], True),  # 真机 12-18 客服电脑3：4 行的消息，引用条只显示第 2 行开头 8 个字和省略号
    (["三=", "昨晚的任务又跑失..", "@张三"], True),  # 引用条边上的图标认成了「三=」
    (["报错：看下附件图…"], True),  # 真机那条 8 个字里有一个是冒号
    (["昨晚的任务又跑…"], False),  # 7 个字
    (["昨晚的任务又跑失"], False),  # 没有省略号：不是被截断的开头，也不是结尾
    (["昨晚的任务又跑失。"], False),  # 一个句号不当成省略号：可能是另一条「…又跑失。」
    (["的任务又跑失败了…"], False),  # 在一行中间
    (["昨晚的任务又跑完…"], False),  # 差一个字
])
def test_quote_bar_line_head_with_ellipsis(chat, texts, ok):
    assert chat.driver._looks_quoted(bar(*texts), quote_of(FOUR_LINES)) is ok


def test_quote_bar_line_head_does_not_count_mentioned_name(chat):
    # 好几条消息都以 @ 同一个人开头：名字对上说明不了是哪条，名字后面还要够 8 个字
    d = chat.driver
    said = "@平台-小帆 您好\n@平台-小数 麻烦看看昨晚的任务为什么又失败了"
    assert not d._looks_quoted(bar("@平台-小数麻烦看看…"), quote_of(said))
    assert not d._looks_quoted(bar("@平台-小数…"), quote_of(said))
    assert d._looks_quoted(bar("@小数麻烦看看昨晚的任…"), quote_of(said.replace("平台-小数", "小数")))


@pytest.mark.parametrize("texts,ok", [
    (["等数据呢吗"], False),  # 对不上
    (["都在等数据", "@张三"], True),  # 真机 12-18 客服电脑1：引用条只露出原话最后几个字
    (["三=", "都在等数据", "@张三"], True),
    (["等数据", "@张三"], False),  # 3 个字太少
    (["都在等数据"], False),  # 没有自动 @，不知道引的是谁的
    (["都在等数据", "@李四"], False),  # 自动 @ 的是别人
    (["又跑失败了", "@张三"], False),  # 在原话中间，不是结尾
    (["上周一样", "@张三"], False),  # 是某一行的结尾、不是整条的结尾：露出来的应该是最后一行
    (["都在等数据…", "@张三"], False),  # 后面还有字
    (["那个报表也打不开", "都在等数据", "@张三"], False),  # 上面一行不是原话
    (["报错和上周一样", "都在等数据", "@张三"], True),
    (["！？。！？", "@张三"], False),  # 只有标点
])
def test_quote_bar_only_last_words(chat, texts, ok):
    said = FOUR_LINES + ("！？。！？" if texts[0] == "！？。！？" else "")
    assert chat.driver._looks_quoted(bar(*texts), quote_of(said)) is ok


@pytest.mark.parametrize("texts,nearby,ok", [
    (["都在等数据", "@张三"], ["那边的人也都在等数据"], False),  # 别的消息也是这几个字结尾
    (["都在等数据", "@张三"], ["都在等数据"], False),
    (["都在等数据", "@张三"], ["都在等数据的人有几个"], True),
    (["昨晚的任务又跑失…"], ["昨晚的任务又跑失败了今天好了"], False),  # 别的消息有一行开头一样
    (["昨晚的任务又跑失…"], ["昨晚的任务"], True),
])
def test_quote_bar_glimpse_refused_when_nearby_message_also_matches(chat, texts, nearby, ok):
    chat.driver._quote_nearby = nearby
    assert chat.driver._looks_quoted(bar(*texts), quote_of(FOUR_LINES)) is ok


def test_lines_nearby_leaves_out_own_lines(chat):
    # 长消息只按开头 60 个字找，下面接着的几行还是它自己的；再往下别的消息说了一样的话，不算它自己的
    said = "第一段" * 25 + "现在下游都在等数据"
    d = chat.driver
    texts = ["李四", "昨天就好了", "第一段" * 12, "第一段" * 13, "现在下游都在等数据", "王五", "现在下游都在等数据"]
    d._recall_seen = [OcrLine(t, 350, 100 + i * 30, 700, 120 + i * 30) for i, t in enumerate(texts)]
    assert d._lines_nearby((350, 160, 700, 180), said) == ["李四", "昨天就好了", "王五", "现在下游都在等数据"]
    # 短消息整条都在找到的范围里：下面的都是别的消息
    d._recall_seen = [OcrLine(t, 350, 100 + i * 30, 700, 120 + i * 30) for i, t in enumerate(["都在等数据", "都在等"])]
    assert d._lines_nearby((350, 100, 700, 120), "都在等数据") == ["都在等"]


HOTLINE = "@BI-小易-紧急热线 "


@pytest.mark.parametrize("said,texts,ok", [
    # 群里好多条都以 @ 同一个号开头：名字一样不算对上，要看后面说的话（回归时旁边的消息有 2% 会被当成引对了）
    ("报表打不开了麻烦看下", [HOTLINE + "报表打不开了麻烦看下", "@张三"], True),
    ("报表打不开了麻烦看下", ["@Bl-小易-紧急热线报表打不开了麻烦看下", "@张三"], True),  # 名字认错一个字
    ("在吗", ["@B1-小易-紧急热线在吗", "@张三"], True),
    ("报表打不开了麻烦看下", [HOTLINE + "数据不对麻烦看下", "@张三"], False),
    ("报表打不开了麻烦看下", ["好的我看看", "@BI-小易-紧急热线"], False),  # 点中了这个号发的：自动 @ 的是它
    ("报表打不开了麻烦看下", ["@BI-小易-紧急热线", "@张三"], False),
    ("报表打不开了麻烦看下", ["@BI-小易-紧急…", "@张三"], False),  # 只露出名字
    ("报表打不开了麻烦看下", [HOTLINE + "报表打…", "@张三"], True),  # 名字占掉大半，露出的是原话开头
    ("报表打不开了麻烦看下", [HOTLINE + "数据不…", "@张三"], False),
    ("在吗", [HOTLINE + "在吗", "@张三"], True),
    ("在吗", [HOTLINE + "你们在吗", "@张三"], False),  # 短的一字不差才算
])
def test_quote_bar_ignores_mentioned_name(chat, said, texts, ok):
    assert chat.driver._looks_quoted(bar(*texts), quote_of(HOTLINE + said)) is ok
    if ok:
        assert chat.driver._quote_at == "张三"


def test_quote_bar_name_and_few_words_refused_when_nearby_starts_the_same(chat):
    chat.driver._quote_nearby = ["@bi-小易-紧急热线报表打印不出来"]
    assert not chat.driver._looks_quoted(bar(HOTLINE + "报表打…", "@张三"), quote_of(HOTLINE + "报表打不开了麻烦看下"))


def test_quote_bar_with_misread_name_at_the_end(chat):
    # 真机 12-18 客服电脑1：引用条露出结尾 22 个字，后面跟着 @ 的名字，「BI」认成了「B1」
    said = "昨晚的任务又跑失败了现在下游都在等数据" * 2 + "请帮忙尽快恢复一下 @BI-小易-紧急热线"
    assert chat.driver._looks_quoted(bar("下游都在等数据请帮忙尽快恢复一下@B1-小易-紧急热线", "@张三"), quote_of(said))


@pytest.mark.parametrize("nearby,ok", [([], True), (["昨晚的任务又跑失败了第3次麻烦看看"], False),
                                       (["昨晚的任务又跑失败了第2次麻烦看看"], True)])
def test_quote_bar_same_as_nearby_message_not_ours(chat, nearby, ok):
    # 两条只差一个数字：露出来的和旁边那条一字不差、和原话差一个字，引的是旁边那条
    chat.driver._quote_nearby = nearby
    shown = "昨晚的任务又跑失败了第3次麻烦看看"
    assert chat.driver._looks_quoted(bar(shown, "@张三"), quote_of("昨晚的任务又跑失败了第2次麻烦看看")) is ok


def test_quote_only_mention_must_be_whole(chat):
    d = chat.driver
    assert d._looks_quoted(bar("@数帆小易", "@张三"), quote_of("@数帆小易"))
    assert not d._looks_quoted(bar("@数帆小易 帮看下", "@张三"), quote_of("@数帆小易"))
    # 点中的是数帆小易说的话：自动加的 @ 正好和原话一样，不算（回归里剩下的错认一多半是这种）
    assert not d._looks_quoted(bar("好的我看看", "@数帆小易"), quote_of("@数帆小易"))
    assert not d._looks_quoted(bar("@数帆小易"), quote_of("@数帆小易"))
    # 名字里的 I 认成 1、括号里又写了一遍（真机 12-16 客服电脑1）
    assert d._looks_quoted(bar("三=", "@B1-小易-紧急热线(B1-小易-紧急热线)", "@张三"), quote_of("@BI-小易-紧急热线"))
    assert d._quote_at == "张三"
    # 手打的 @ 后面没留空格：整句都像是名字，照平常的比
    said = "@数帆小易麻烦看看昨晚的任务为什么又跑失败了现在下游都在等数据"
    assert d._looks_quoted(bar("@数帆小易麻烦看看昨晚的任务为什…", "@张三"), quote_of(said))


@pytest.mark.parametrize("nearby,mode", [("好的", "native"), ("那边的人也都在等数据", "text")])
def test_quote_only_last_words_shown_end_to_end(chat, nearby, mode):
    said = "昨晚的任务又跑失败了，现在下游都在等数据"
    chat.messages[G2] = [{"kind": "文字", "value": said, "own": False, "sender": "张三", "wide": True, "bar": "都在等数据"},
                         {"kind": "文字", "value": nearby, "own": False, "sender": "李四"}]
    r = chat.driver.send(G2, "我们看一下", quote=quote_of(said))
    assert r.ok and r.quote_mode == mode, (r.error, r.warning)
    assert chat.quote_sent == ([(G2, AT + "我们看一下", said)] if mode == "native" else [])


def test_quote_short_message_only_mention(chat):
    # 真机 12-04：客户只发了「@数帆小易」，引用条也只有这一行 @，照样认得出
    chat.messages[G2] = [{"kind": "文字", "value": "@数帆小易", "own": False, "sender": "张三"}]
    r = chat.driver.send(G2, "在的，请讲", quote=quote_of("@数帆小易"))
    assert r.ok and r.quote_mode == "native" and not r.warning, (r.error, r.warning)


@pytest.mark.parametrize("display,name", [("sln@微信", "sln"), ("李金泽@国投证券", "李金泽"), ("sln微信", "sln")])
def test_single_contact_send(chat, display, name):
    from wecom_agent.mention import Mention
    chat.groups = {display: None}
    chat.messages[display] = []
    result = chat.driver.send(name, "@张工 你好", mentions=[Mention("张工", "wechat")], single=True)
    assert result.ok and chat.sent == [(display, "@张工 你好")]
    assert not chat.picked


def test_single_contact_shown_with_remark_corp(chat):
    # 真机 12-16 平台-小帆：备注「飞」、备注企业「通用技术集团」的微信好友，企业微信里显示成「飞-通用技术集团@微信」，
    # 只认「飞」时 2 条私聊报「搜不到联系人」。工作台把「飞-通用技术集团」一起给过来，逐字对上也认
    display = "飞-通用技术集团@微信"
    chat.groups = {"平台-余聪勇@微信": None, display: None, "李胜飞@德邦快递": None}
    chat.messages[display] = []
    r = chat.driver.send("飞", "老集群现在有监控", single=True, shown_as=["飞-通用技术集团"])
    assert r.ok, r.error
    assert chat.sent == [(display, "老集群现在有监控")]


def test_single_remark_corp_not_guessed(chat):
    # 工作台没给这个写法：「飞-某公司」可能是另一个人，照旧不认、不发
    chat.groups = {"飞-通用技术集团@微信": None}
    r = chat.driver.send("飞", "你好", single=True)
    assert not r.ok and r.reason == "group_not_found" and not chat.sent
    r = chat.driver.send("飞", "你好", single=True, shown_as=["飞-别的公司"])
    assert not r.ok and r.reason == "group_not_found" and not chat.sent


def _panel_with_records(chat, monkeypatch, result, record):
    """搜索面板分区：「联系人/群聊」里一个结果，「聊天记录」里同名的又一个（企业微信按消息内容搜到的）。"""
    chat.popup = POPUP

    def lines():
        if not chat.search:
            return []
        return [OcrLine("联系人" if "@" in result else "群聊", 20, 70, 60, 86), OcrLine(result, 60, 100, 200, 116),
                OcrLine("聊天记录", 20, 150, 80, 166), OcrLine(record, 60, 180, 200, 196),
                OcrLine("3条相关聊天记录", 60, 200, 200, 216)]
    monkeypatch.setattr(chat, "result_lines", lines)


def test_single_contact_also_in_chat_records_is_sent(chat, monkeypatch):
    # 真机 12-17 客服电脑3 平台-小帆单聊「杨诚」（泡泡 #59）：搜索面板「聊天记录」里又出现一个「杨诚@微信」，
    # 被当成 2 个同名的联系人没发。聊天记录分区里的不算，只认联系人里的那个
    chat.groups = {"杨诚@微信": None}
    chat.messages["杨诚@微信"] = []
    _panel_with_records(chat, monkeypatch, "杨诚@微信", "杨诚@微信")
    r = chat.driver.send("杨诚", "好的", single=True)
    assert r.ok, r.error
    assert chat.sent == [("杨诚@微信", "好的")]


def test_group_also_in_chat_records_is_sent(chat, monkeypatch):
    chat.groups["某客户-有数项目群"] = 23
    _panel_with_records(chat, monkeypatch, "某客户-有数项目群(23)", "某客户-有数项目群(23)")
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert r.ok, r.error
    assert chat.sent == [("某客户-有数项目群", "回复")]


def test_only_chat_records_is_not_a_contact(chat, monkeypatch):
    # 联系人里没有、只在聊天记录里出现：点了打开的是消息搜索，按搜不到报，不去点
    chat.groups = {"杨诚@微信": None}
    _panel_with_records(chat, monkeypatch, "杨某@微信", "杨诚@微信")
    r = chat.driver.send("杨诚", "好的", single=True)
    assert not r.ok and r.reason == "group_not_found" and not chat.sent


def test_single_paste_taken_by_sidebar_is_pasted_again(chat):
    # 真机 12-07 平台-小数单聊「帅仔」：右边网页侧边栏加载完把键盘拿走，「好的」粘贴没进输入框，三次都报
    # 「没能把回复填进企业微信的输入框」。输入框还是空的：点一下输入框再粘贴一次
    chat.groups = {"帅仔@微信": None}
    chat.messages["帅仔@微信"] = []
    chat.sidebar_steals = 1
    r = chat.driver.send("帅仔", "好的", single=True)
    assert r.ok, r.error
    assert chat.sent == [("帅仔@微信", "好的")]


def test_single_image_taken_by_sidebar_is_pasted_again(chat):
    # 真机 12-07 16:16 帅仔单聊：侧边栏 0.5 秒就看着不动了，图片粘贴时它才加载完把键盘拿走，报「没能把图片放进输入框」
    chat.groups = {"帅仔@微信": None}
    chat.messages["帅仔@微信"] = []
    chat.sidebar_steals = 1
    r = chat.driver.send("帅仔", "", files=[Path("image.png")], single=True)
    assert r.ok, r.error
    assert chat.sent == [("帅仔@微信", ("图片", "image.png"))]


def test_paste_taken_twice_is_not_sent(chat):
    chat.groups = {"帅仔@微信": None}
    chat.messages["帅仔@微信"] = []
    chat.sidebar_steals = 2
    r = chat.driver.send("帅仔", "好的", single=True)
    assert not r.ok and r.error == "没能把回复填进企业微信的输入框，未发送"
    assert chat.sent == [] and len(chat.sidebar_text) == 2  # 最多粘两次


def test_single_rejects_similar_contact_and_counted_group(chat):
    chat.groups = {"sln微信@微信": None, "sln": 3}
    result = chat.driver.send("sln", "你好", single=True)
    assert not result.ok and result.reason == "group_not_found" and not chat.sent
    assert result.error == "在企业微信里搜不到联系人「sln」（备注可能改了，或这个号没有加他），未发送"


@pytest.mark.parametrize("labels", [("张工@微信", "张工@公司"), ("sln", "sln")])
def test_single_ambiguous_results(chat, monkeypatch, labels):
    chat.groups = {labels[0]: None}
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine(t, 20, 100 + i * 40, 200, 120 + i * 40)
                                                       for i, t in enumerate(labels)] if chat.search else [])
    name = "张工" if labels[0].startswith("张工") else "sln"
    result = chat.driver.send(name, "你好", single=True)
    assert not result.ok and result.reason == "ambiguous_group" and not chat.sent
    assert result.error == f"搜索「{name}」有 2 个同名的联系人，无法确定是哪一个，未发送"


def test_single_wrong_header_never_sends(chat, monkeypatch):
    chat.groups = {"sln@微信": None}
    real_click = chat.driver.gui.click
    def click(x, y):
        real_click(x, y)
        if chat.current == "sln@微信":
            chat.current = "其他人@微信"
    monkeypatch.setattr(chat.driver.gui, "click", click)
    result = chat.driver.send("sln", "你好", single=True)
    assert not result.ok and not chat.sent
    assert "当前打开的聊天不是和「sln」的单聊" in result.error


def test_single_recall_quote_and_files(chat):
    display = "sln@微信"
    chat.groups = {display: None}
    chat.messages[display] = [{"kind": "文字", "value": "之前发错了"}]
    result = chat.driver.recall("sln", "之前发错了", single=True)
    assert result.ok and result.recalled == ["文字"]
    chat.messages[display] = [{"kind": "文字", "value": "条形图怎么做", "own": False, "sender": "sln"}]
    result = chat.driver.send("sln", "选条形图", files=[Path("a.png"), Path("b.txt")],
                              quote=quote_of("条形图怎么做"), single=True)
    assert result.ok and result.quote_mode == "native", (result.error, result.warning)
    assert chat.sent[:2] == [(display, ("图片", "a.png")), (display, ("文件", "b.txt"))]
    assert chat.quote_sent[-1][2] == "条形图怎么做"


def test_single_split_search_and_title(chat, monkeypatch):
    chat.groups = {"sln@微信": None}
    chat.messages["sln@微信"] = []
    monkeypatch.setattr(chat, "result_lines", lambda: [OcrLine("sln@微信", 20, 100, 120, 120)] if chat.search else [])
    original = chat.driver.ocr.read
    def read(box, image=None, like=None):
        rows = original(box, image=image, like=like)
        if box == HEADER and chat.current == "sln@微信":
            return [OcrLine("sln", 400, 20, 430, 40), OcrLine("@微信", 431, 20, 480, 40)]
        if chat.search and box != HEADER:
            return [OcrLine("sln", 20, 100, 60, 120), OcrLine("@微信", 61, 100, 120, 120)]
        return rows
    monkeypatch.setattr(chat.driver.ocr, "read", read)
    assert chat.driver.send("sln", "你好", single=True).ok
    assert chat.sent == [("sln@微信", "你好")]


def test_single_truncated_search_requires_full_header(chat):
    name = "很长的联系人名字完整名称"
    chat.groups = {name + "@微信": None}
    chat.messages[name + "@微信"] = []
    chat.truncate_at = 9
    assert chat.driver.send(name, "你好", single=True).ok
    assert chat.sent == [(name + "@微信", "你好")]


def test_cli_single_routes_all_steps(monkeypatch):
    answers = iter(["2", "sln", "y", "y", "y", "y"])
    calls = []
    driver = types.SimpleNamespace(status=lambda: (True, "就绪"),
        open_group=lambda name, *, single=False: calls.append(("open", name, single)),
        send=lambda name, content, files=None, *, single=False: (calls.append(("send", name, single)) or SendResult(True)))
    monkeypatch.setattr(ui, "WeComDriver", lambda cfg: driver)
    monkeypatch.setattr(agent_cli.config_mod, "load", lambda: types.SimpleNamespace(ui=CFG))
    monkeypatch.setattr(agent_cli, "_test_files", lambda folder: [Path("a.png"), Path("b.txt")])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert agent_cli.cmd_test() == 0
    assert calls == [("open", "sln", True)] + [("send", "sln", True)] * 4


# ---------- 企业微信弹出登录 / 扫码验证窗口（12-04 真机） ----------


def _spy_gui(chat):
    acted = []
    gui = chat.driver.gui
    chat.driver.gui = types.SimpleNamespace(
        click=lambda *a, **k: acted.append(("click", a)) or gui.click(*a, **k),
        press=lambda *a, **k: acted.append(("press", a)) or gui.press(*a, **k),
        hotkey=lambda *a, **k: acted.append(("hotkey", a)) or gui.hotkey(*a, **k),
        rightClick=lambda *a, **k: acted.append(("rightClick", a)) or gui.rightClick(*a, **k),
        moveTo=gui.moveTo, scroll=gui.scroll, FailSafeException=gui.FailSafeException)
    return acted


def test_verify_window_up_touches_nothing(chat, monkeypatch):
    # 12-04 17:09、17:54：「当前设备环境异常，需通过手机企业微信扫码进行安全验证」窗口铺满屏幕，
    # 旧版当成主窗口去搜群、按了 Esc，企业微信随即退出了登录。现在一个键都不按
    monkeypatch.setattr(ui, "login_window", lambda name: 777)
    acted = _spy_gui(chat)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "扫码" in r.error and acted == [] and chat.sent == []
    assert r.reason == "wecom_unavailable" and r.nothing_sent  # 工作台换同组别的号发，不记成不在群里


def test_no_failure_screenshot_while_qr_window_is_up(monkeypatch, tmp_path):
    """12-07 客服电脑1：验证窗口弹着时三次发送失败，各留了一张整屏截图，上面是二维码（等于登录凭据）。现在不留。"""
    monkeypatch.setattr(ui, "LOG_DIR", tmp_path)
    shots = []
    monkeypatch.setattr(ui, "screenshot", lambda box=None: shots.append(box))
    monkeypatch.setattr(ui, "login_window", lambda name: 777)
    assert ui.save_screen("failed") is None and shots == []
    assert not (tmp_path / "screens").exists() or not any((tmp_path / "screens").iterdir())


def test_verify_window_popping_up_mid_send_stops_before_next_key(chat, monkeypatch):
    seen = []
    monkeypatch.setattr(ui, "login_window", lambda name: (seen.append(1), 777 if len(seen) > 2 else None)[1])
    acted = _spy_gui(chat)
    r = chat.driver.send("某客户-有数项目群", "回复")
    assert not r.ok and "扫码" in r.error and chat.sent == [] and r.nothing_sent
    assert not any(kind == "press" and a == ("esc",) for kind, a in acted)  # 弹出来以后没再按键


def test_main_window_never_the_verify_window(monkeypatch):
    W = types.SimpleNamespace
    main = W(hwnd=1, title="企业微信", class_name="WeWorkWindow", visible=False, width=1280, height=752, pid=9)
    verify = W(hwnd=2, title="企业微信", class_name="WeChatLogin", visible=True, width=1280, height=752, pid=9)
    monkeypatch.setattr(ui, "list_windows", lambda name: (True, [verify, main]))
    win, detail = ui.find_main_window(UIConfig())
    assert win is None and "扫码" in detail  # 以前按大小认成了主窗口
    monkeypatch.setattr(ui, "list_windows", lambda name: (True, [main]))
    win, detail = ui.find_main_window(UIConfig())
    assert win is main and "托盘" in detail


def test_wait_still_waits_for_sidebar_to_stop_changing(chat, monkeypatch):
    # 单聊右边侧边栏加载时在转圈：等到连着两次截屏一样才往下填；一直在变就等到上限
    frames = iter([1, 2, 3, 3])
    monkeypatch.setattr(chat.driver, "_grab", lambda *boxes: [next(frames)])
    assert chat.driver._wait_still((0, 0, 10, 10), 6.0) is True
    counter = iter(range(10_000))
    monkeypatch.setattr(chat.driver, "_grab", lambda *boxes: [next(counter)])
    assert chat.driver._wait_still((0, 0, 10, 10), 1.0) is False


# ---- 这个号给群设了备注（真机 12-07：平台-小数把「长安汽车-网易-BD-支持」备注成「自助分析」，搜群名只出来「自助分析(35)」） ----

REMARKED = "长安汽车-网易-BD-支持"
RECENT = ["我的识别码是 ABC-123，麻烦帮忙看一下报表为什么打不开", "好的谢谢"]


def remarked(chat, *, popup=True):
    chat.groups[REMARKED] = 35
    chat.remarks[REMARKED] = "自助分析"
    chat.messages[REMARKED] = [{"kind": "文字", "value": "我的识别码是 ABC-123，麻烦帮忙\n看一下报表为什么打不开",
                                "own": False}]
    if popup:
        chat.popup = POPUP


def test_remarked_group_sent_after_recent_chat_matches(chat):
    remarked(chat)
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert r.ok, r.error
    assert chat.sent == [(REMARKED, "已经在查了")]
    assert any("自助分析" in note for note in chat.driver._notes)
    assert not any("显示不全" in note for note in chat.driver._notes)


def test_remarked_group_not_sent_when_recent_chat_differs(chat):
    remarked(chat)
    r = chat.driver.send(REMARKED, "已经在查了", recent=["别的群里说的话，和这个群一点关系都没有"])
    assert not r.ok and "自助分析" in r.error and "设了备注" in r.error
    assert f"往上看了 {ui.REMARK_PAGES} 屏聊天，和工作台记的这个群最近的聊天都对不上" in r.error
    assert r.reason == "group_not_found" and r.nothing_sent and chat.sent == []
    assert chat.inputs.get(REMARKED, "") == ""  # 一个字都没填


def test_remarked_group_recent_chat_found_a_few_screens_up(chat):
    # 最新一屏只有图片和短话（真机 12-09 海澜集团群：两张大截图把前面的文字顶出去了）：往上翻两屏找到就发
    remarked(chat)
    chat.messages[REMARKED] = [
        {"kind": "文字", "value": "我的识别码是 ABC-123，麻烦帮忙看一下报表为什么打不开", "own": False, "dist": 1300},
        {"kind": "图片", "value": "截图.png", "own": False},
        {"kind": "文字", "value": "收到", "own": True, "dist": 0}]
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert r.ok, r.error
    assert chat.sent == [(REMARKED, "已经在查了")]


def test_remarked_group_recent_chat_too_far_up_not_sent(chat):
    # 只往上看 REMARK_PAGES 屏：再往上才有的老消息不拿来核对，宁可不发
    remarked(chat)
    chat.messages[REMARKED] = [
        {"kind": "文字", "value": "我的识别码是 ABC-123，麻烦帮忙看一下报表为什么打不开", "own": False, "dist": 3000},
        {"kind": "文字", "value": "收到", "own": True, "dist": 0}]
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert not r.ok and f"往上看了 {ui.REMARK_PAGES} 屏" in r.error and r.reason == "group_not_found" and chat.sent == []
    assert chat.offset == 0  # 核对完滚回了最新消息


def test_remarked_group_without_recent_chat_not_sent(chat):
    remarked(chat)
    for recent in (None, ["好的谢谢"]):  # 太短的话哪个群都有，不算数
        r = chat.driver.send(REMARKED, "已经在查了", recent=recent)
        assert not r.ok and "自助分析" in r.error and r.reason == "group_not_found" and chat.sent == []


def test_remark_path_needs_single_group_result(chat):
    remarked(chat)
    chat.groups[REMARKED + "-运维"] = 12
    chat.remarks[REMARKED + "-运维"] = "运维群"
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert not r.ok and r.reason == "group_not_found" and chat.sent == []


def test_remark_path_not_taken_for_group_found_by_member(chat):
    remarked(chat)
    chat.extra_results = ["包含：长安汽车-网易-BD-支持"]
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert not r.ok and r.reason == "group_not_found" and chat.sent == []


def test_remark_path_only_in_search_popup(chat):
    remarked(chat, popup=False)  # 没找到搜索面板、按整列认的：列表里还有别的会话，不按备注点
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert not r.ok and r.reason == "group_not_found" and chat.sent == []


def test_similar_named_group_is_not_a_remark(chat):
    chat.popup = POPUP
    chat.groups.pop("某客户-有数项目群")
    chat.messages["某客户-有数项目群二期"] = [{"kind": "文字", "value": RECENT[0], "own": False}]
    # 只搜到名字更长的另一个群：不能当成备注，聊天对上了也不发
    r = chat.driver.send("某客户-有数项目群", "回复", recent=RECENT)
    assert not r.ok and r.reason == "group_not_found" and chat.sent == []


def test_remark_only_trusted_within_this_send(chat):
    remarked(chat)
    assert chat.driver.send(REMARKED, "已经在查了", recent=RECENT).ok
    # 下一次发到别的群：标题按那个群自己的名字核对，不沿用上一次的备注
    assert chat.driver.send("某客户-有数项目群", "回复").ok
    assert chat.driver._aliases == {}
    assert chat.sent == [(REMARKED, "已经在查了"), ("某客户-有数项目群", "回复")]


# ---- 识字把群名里的 I 认成 l（真机 12-09 数帆小易：搜「恒丰银行-网易-BI运维-支持」只出来这一个群，
# 识字认成「…Bl…」，右边的「41分钟前」又拼进了这一行，2 条报了「搜不到群」） ----

HENGFENG = "恒丰银行-网易-BI运维-支持"
HF_RECENT = ["报表数据今天早上没有更新，麻烦帮忙看一下调度", "好的"]


def look_alike(chat, monkeypatch, *, header=None, joined=False):
    """搜索面板里把 BI 认成 Bl；header：聊天标题里把 BI 认成什么（None = 认对了）。"""
    chat.popup = POPUP
    chat.groups[HENGFENG] = 42
    chat.result_times[HENGFENG] = "41分钟前"
    chat.time_joined = joined
    chat.messages[HENGFENG] = [{"kind": "文字", "value": HF_RECENT[0], "own": False}]
    original = chat.ocr

    def ocr(box, image=None, like=None):
        lines = original(box, image, like)
        wrong = "Bl" if box == chat.popup else header if box == HEADER else None
        if not wrong:
            return lines
        return [OcrLine(ln.text.replace("BI", wrong), ln.x0, ln.y0, ln.x1, ln.y1) for ln in lines]

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)


@pytest.mark.parametrize("header", [None, "Bl", "B1"])
@pytest.mark.parametrize("joined", [False, True])
def test_look_alike_group_sent_after_recent_chat_matches(chat, monkeypatch, header, joined):
    look_alike(chat, monkeypatch, header=header, joined=joined)
    r = chat.driver.send(HENGFENG, "已经在查了", recent=HF_RECENT)
    assert r.ok, r.error
    assert chat.sent == [(HENGFENG, "已经在查了")]
    assert any("识字认成了「恒丰银行-网易-Bl运维-支持」" in note for note in chat.driver._notes)


def test_look_alike_group_not_sent_when_recent_chat_differs(chat, monkeypatch):
    # 标题也认成了 Bl（不是群名本身）：要对上最近的聊天才发
    look_alike(chat, monkeypatch, header="Bl")
    r = chat.driver.send(HENGFENG, "已经在查了", recent=["别的群里说的话，和这个群一点关系都没有"])
    assert not r.ok and "长得像" in r.error and "最近的聊天都对不上" in r.error
    assert r.reason == "group_not_found" and r.nothing_sent and chat.sent == []
    assert chat.inputs.get(HENGFENG, "") == ""


def test_look_alike_group_without_recent_chat_not_sent(chat, monkeypatch):
    look_alike(chat, monkeypatch, header="Bl")
    r = chat.driver.send(HENGFENG, "已经在查了", recent=None)
    assert not r.ok and "长得像" in r.error and "没有这个群最近的聊天" in r.error
    assert r.reason == "group_not_found" and chat.sent == []


@pytest.mark.parametrize("recent", [None, ["别的群里说的话，和这个群一点关系都没有"]])
def test_look_alike_group_sent_when_title_is_the_name(chat, monkeypatch, recent):
    # 只有搜索面板里认错了、点开后标题就是群名本身：和搜到同名结果一样，按标题核对过就发，不看最近的聊天
    look_alike(chat, monkeypatch)
    r = chat.driver.send(HENGFENG, "已经在查了", recent=recent)
    assert r.ok, r.error
    assert chat.sent == [(HENGFENG, "已经在查了")]
    assert any("标题就是「恒丰银行-网易-BI运维-支持」" in note for note in chat.driver._notes)
    assert chat.driver._aliases == {}  # 按群名本身核对标题，不再认 Bl


def test_look_alike_header_still_checked(chat, monkeypatch):
    # 标题只有 I、l、1 不分；差了别的字（这里 BI 认成 BD）就当不是这个群，不发
    look_alike(chat, monkeypatch, header="BD")
    r = chat.driver.send(HENGFENG, "已经在查了", recent=HF_RECENT)
    assert not r.ok and r.nothing_sent and chat.sent == []
    assert "标题不是它" in r.error


# ---- 真机 12-09 海澜集团（客服电脑2）：搜索结果里「澜」认成「润」，点开的就是这个群；可最近的长消息刚好在可视区上面，
# 屏上只有图片和「收到」，三次核对都没对上、没发，提示还说成「设了备注」 ----

HAILAN = "海澜集团-网易-BD-支持"
HL_RECENT = ["@蒹葭 麻烦下载下这些升级包，放到服务器上", "收到"]


def misread_hailan(chat, monkeypatch, dist):
    chat.popup = POPUP
    chat.groups[HAILAN] = 21
    chat.messages[HAILAN] = [{"kind": "文字", "value": HL_RECENT[0], "own": False, "dist": dist},
                             {"kind": "文字", "value": "收到", "own": False, "dist": 0}]
    original = chat.ocr

    def ocr(box, image=None, like=None):
        lines = original(box, image, like)
        if box != chat.popup and box != HEADER:
            return lines
        return [OcrLine(ln.text.replace("澜", "润"), ln.x0, ln.y0, ln.x1, ln.y1) for ln in lines]

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)


def test_misread_group_checks_older_pages_then_sends(chat, monkeypatch):
    scrolls = []
    misread_hailan(chat, monkeypatch, dist=900)  # 不在最新一屏，往上翻一两屏就看得到
    original = chat.driver.gui.scroll
    monkeypatch.setattr(chat.driver.gui, "scroll", lambda amount: (scrolls.append(amount), original(amount)))
    r = chat.driver.send(HAILAN, "已经下载好了", recent=HL_RECENT)
    assert r.ok, r.error
    assert chat.sent == [(HAILAN, "已经下载好了")]
    assert any("识字认成了「海润集团-网易-BD-支持」（群名只差一两个字" in note for note in chat.driver._notes)
    assert any(amount > 0 for amount in scrolls)  # 往上翻过
    assert chat.offset == 0  # 核对完滚回了最新消息


def test_misread_group_not_sent_when_older_pages_differ_either(chat, monkeypatch):
    misread_hailan(chat, monkeypatch, dist=9000)  # 往上几屏都看不到：照样不发
    r = chat.driver.send(HAILAN, "已经下载好了", recent=HL_RECENT)
    assert not r.ok and r.reason == "group_not_found" and r.nothing_sent and chat.sent == []
    assert "只差一两个字，多半是识字认错了" in r.error and "设了备注" not in r.error
    assert f"往上看了 {ui.REMARK_PAGES} 屏" in r.error
    assert chat.offset == 0


# ---- 同一件事，点开后标题就是群名本身（0.9.22）：识字把群名里的一个字认成了别的字（真机 12-09 平台-小数：搜「海澜集团-网易-BD-支持」只出来这一个群，
# 搜索面板里认成「海润集团…」；这个号没设备注，点开后标题是对的，可最新一屏只有两张截图和「@平台-小帆」「收到」，
# 和工作台记的最近的聊天对不上，三次都没发） ----

HL_TEXTS = ["@蒹葭 老师你们的大版本是9.0版本码，帮忙在eaysops这边截个图", "老师麻烦帮忙生产环境easyops这边复制一下"]


def misread(chat, monkeypatch, *, header=False):
    """搜索面板里把「澜」认成「润」；header=True：聊天标题里也认成「润」。最近的文字都被图片顶到了上面几屏外。"""
    chat.popup = POPUP
    chat.groups[HAILAN] = 21
    chat.messages[HAILAN] = [
        {"kind": "文字", "value": HL_TEXTS[0], "own": False, "dist": 4000},
        {"kind": "图片", "value": "easyops.png", "own": True},
        {"kind": "文字", "value": "@平台-小帆", "own": False, "dist": 120},
        {"kind": "文字", "value": "收到", "own": True, "dist": 0}]
    original = chat.ocr

    def ocr(box, image=None, like=None):
        lines = original(box, image, like)
        if box == chat.popup or (header and box == HEADER):
            return [OcrLine(ln.text.replace("澜", "润"), ln.x0, ln.y0, ln.x1, ln.y1) for ln in lines]
        return lines

    monkeypatch.setattr(chat.driver.ocr, "read", ocr)


@pytest.mark.parametrize("recent", [HL_TEXTS, None])
def test_misread_group_sent_when_title_is_the_name(chat, monkeypatch, recent):
    misread(chat, monkeypatch)
    r = chat.driver.send(HAILAN, "麻烦下载下这些升级安装包", recent=recent)
    assert r.ok, r.error
    assert chat.sent == [(HAILAN, "麻烦下载下这些升级安装包")]
    assert any("识字认成了「海润集团-网易-BD-支持」（群名只差一两个字" in note for note in chat.driver._notes)
    assert any("标题就是「海澜集团-网易-BD-支持」" in note for note in chat.driver._notes)
    assert chat.offset == 0  # 标题对上了就不翻屏


def test_misread_group_title_also_misread_checks_recent_chat(chat, monkeypatch):
    # 标题也认错了：当不了群名本身，要对上最近的聊天；最近的文字在 REMARK_PAGES 屏以外，不发，并说清楚多半是识字认错了
    misread(chat, monkeypatch, header=True)
    r = chat.driver.send(HAILAN, "麻烦下载下这些升级安装包", recent=HL_TEXTS)
    assert not r.ok and r.reason == "group_not_found" and r.nothing_sent and chat.sent == []
    assert "只差一两个字，多半是识字认错了" in r.error and "设了备注" not in r.error
    # 最近的文字往上两屏就看得到：照常发
    chat.messages[HAILAN][0]["dist"] = 1300
    r = chat.driver.send(HAILAN, "麻烦下载下这些升级安装包", recent=HL_TEXTS)
    assert r.ok, r.error


def test_remarked_group_with_time_on_the_right(chat):
    # 设了备注的群右边带着时间：照样按备注点开核对
    remarked(chat)
    chat.result_times[REMARKED] = "昨天"
    r = chat.driver.send(REMARKED, "已经在查了", recent=RECENT)
    assert r.ok, r.error
    assert chat.sent == [(REMARKED, "已经在查了")]


def test_recall_in_remarked_group(chat):
    remarked(chat)
    chat.messages[REMARKED].append({"kind": "文字", "value": "已经在查了"})
    r = chat.driver.recall(REMARKED, "已经在查了", recent=RECENT)
    assert r.ok, r.error
    assert chat.recall_order == ["已经在查了"]



def test_keep_awake_asks_windows_not_to_sleep_or_turn_off_screen(monkeypatch):
    import ctypes

    calls = []

    class Kernel32:
        def __init__(self, result):
            def set_state(flags):
                calls.append(flags)
                return result

            self.SetThreadExecutionState = set_state

    fake_types = types.SimpleNamespace(DWORD=ctypes.c_uint32)
    monkeypatch.setattr(ui, "wintypes", fake_types, raising=False)
    monkeypatch.setattr(ui.ctypes, "WinDLL", lambda name, use_last_error=False: Kernel32(0x80000000), raising=False)
    assert ui.keep_awake() is True
    assert calls == [0x80000003]  # 一直有效 + 不睡眠 + 不关屏
    monkeypatch.setattr(ui.ctypes, "WinDLL", lambda name, use_last_error=False: Kernel32(0), raising=False)
    assert ui.keep_awake() is False  # 设不了也不报错，照常发送


def test_debug_shots_saved_in_background(monkeypatch, tmp_path):
    # quote_debug 的排查截图：当场截、后台用快的压缩存，发送不等它；后台卡住时多出来的不存；只留最近 50 张
    import threading
    import time as real_time

    monkeypatch.setattr(ui, "LOG_DIR", tmp_path)
    monkeypatch.setattr(ui, "_later_shots", None)
    monkeypatch.setattr(ui, "login_window", lambda name: False)
    folder = tmp_path / "screens"
    folder.mkdir()
    for i in range(52):
        (folder / f"20200101-0000{i:02d}-old.png").write_bytes(b"old")
    gate = threading.Event()
    saved = []

    class Shot:
        def save(self, path, **kw):
            gate.wait(5)
            saved.append(kw)
            path.write_bytes(b"png")

    monkeypatch.setattr(ui, "screenshot", lambda box=None: Shot())
    started = real_time.monotonic()
    for n in range(ui.LATER_SHOTS_MAX + 3):
        ui.save_screen_later(f"quote-page{n}")
    assert real_time.monotonic() - started < 1  # 没等存盘
    gate.set()
    deadline = real_time.monotonic() + 5
    while real_time.monotonic() < deadline and (len(saved) < ui.LATER_SHOTS_MAX or not ui._later_shots.empty()):
        real_time.sleep(0.02)
    real_time.sleep(0.1)
    assert ui.LATER_SHOTS_MAX <= len(saved) <= ui.LATER_SHOTS_MAX + 1
    assert all(kw == {"compress_level": 1} for kw in saved)
    assert len(list(folder.glob("*.png"))) == 50
    # 弹着登录 / 扫码验证窗口：画面上有二维码，不截
    monkeypatch.setattr(ui, "login_window", lambda name: True)
    monkeypatch.setattr(ui, "screenshot", lambda box=None: pytest.fail("不该截图"))
    ui.save_screen_later("quote-menu")


def test_recall_new_notice_avoids_redundant_local_read(chat, monkeypatch):
    locate = chat.driver._locate_recall
    calls = []

    def track(box, *args):
        if chat.recall_clicks:
            calls.append(box)
        return locate(box, *args)

    monkeypatch.setattr(chat.driver, "_locate_recall", track)
    result = recall_messages(chat, [{"kind": "文字", "value": "核验新增提示"}], "核验新增提示")
    assert result.ok and chat.recall_clicks == ["撤回"] and not calls


@pytest.mark.parametrize("remaining", [False, True])
def test_recall_without_new_notice_rechecks_target(chat, monkeypatch, remaining):
    messages = [{"kind": "系统", "value": "你撤回了一条消息"}, {"kind": "文字", "value": "核验原位置"}]
    locate = chat.driver._locate_recall
    checked = []

    def track(box, *args):
        if chat.recall_clicks:
            checked.append(box)
            assert args[2:4] == ("核验原位置", ["样本甲"])
            return (600, 220, 700, 240) if remaining else None
        return locate(box, *args)

    original = chat.driver.gui.click

    def click(x, y):
        original(x, y)
        if chat.recall_clicks:
            messages[-1].update(kind="系统", value="无提示的改变")

    messages[-1]["value"] = "@样本甲 核验原位置"
    monkeypatch.setattr(chat.driver, "_locate_recall", track)
    monkeypatch.setattr(chat.driver.gui, "click", click)
    chat.messages["某客户-有数项目群"] = messages
    result = chat.driver.recall("某客户-有数项目群", "核验原位置", auto_at=["样本甲"])
    assert checked and chat.recall_clicks == ["撤回"] and result.ok == (not remaining)
    if remaining:
        assert not result.recalled and "没确认撤回成功" in result.error


def test_recall_two_menu_candidates_never_click(chat, monkeypatch):
    menu = chat.menu_lines
    monkeypatch.setattr(chat, "menu_lines", lambda: menu() + [OcrLine("撤回", 600, 280, 660, 295)])
    result = recall_messages(chat, [{"kind": "文字", "value": "重复菜单项"}], "重复菜单项")
    assert not result.ok and "无法确认右键菜单" in result.error and not chat.recall_clicks
