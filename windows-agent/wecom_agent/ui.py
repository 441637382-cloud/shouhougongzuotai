"""操作官方企业微信 Windows 客户端。

只做一个人坐在电脑前会做的事：把企业微信窗口切到前面、点搜索框输入群名、点开搜索结果、
在输入框粘贴回复、按发送键。每一步都截屏识字核对，任何一步对不上就报失败，不发送。
不读写企业微信进程内存、不注入、不模拟通信协议。
"""

import ctypes
import logging
import re
import struct
import sys
import time
import unicodedata
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from datetime import datetime
from pathlib import Path

from wecom_agent import mention as mentions
from wecom_agent.config import LOG_DIR, UIConfig
from wecom_agent.matching import (QUOTE_HEAD, close_inside, drop_at_alias, find_file_name, find_text_block, find_title,
                                  find_contact_title, match_contact, match_contact_truncated, _visual_rows,
                                  copied_quoted, drop_record_rows,
                                  look_alike, match_title, match_truncated, near_miss, row_time, same_glyphs as _same_glyphs, cut_unseen,
                                  group_row, in_reading_order, mention_names, message_text, normalize, quote_target, recent_seen,
                                  recent_usable, remark_title, row_tails, separator_time)
from wecom_agent.mention import INVISIBLE, Mention
from wecom_agent.runner import RecallResult, SendResult

log = logging.getLogger("wecom_agent")

if sys.platform == "win32":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                    ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
                    ("rcNormalPosition", wintypes.RECT)]

SW_SHOW, SW_RESTORE = 5, 9
SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
GA_ROOT, GA_ROOTOWNER = 2, 3
GWL_EXSTYLE, WS_EX_TOPMOST = -20, 0x0008
COVER_RECHECK = 0.4  # 发现企业微信被挡住时，隔这么久再看一次（提示气泡之类一闪就没的窗口不算）
# Windows 防火墙「是否允许访问此应用」的询问窗口由这个进程带这个参数开出来（见 close_firewall_prompts）
FIREWALL_PROMPT_EXE, FIREWALL_PROMPT_ARG = "pickerhost.exe", "FirewallNotificationDialogServer"
MAIN_TITLE = "企业微信"
CLIP_SENTINEL = "__wecom_agent_empty__"
PASTE_SETTLE = 0.05  # 往剪贴板放好内容后稍等再粘贴，让系统里监听剪贴板的程序先读完
# 单聊打开后最多等多少秒让右边的网页侧边栏（服务总结 / 企业名片…）加载完：真机 12-07 它加载完会把键盘拿走，
# 粘贴进不了输入框
SINGLE_SETTLE_MAX = 6.0
REMARK_SETTLE_MAX = 3.0  # 按备注点开群后，最多等聊天记录加载多少秒再识字核对最近的聊天
# 按备注点开群后，最新一屏没看到工作台记的最近聊天时，最多一共看几屏（最新一屏 + 往上翻）。
# 真机 12-09 海澜集团（客服电脑2）：最近一条长消息刚好在可视区上面，屏上只有图片和「收到」，三次都没对上、没发
REMARK_PAGES = 4
RESULTS_STABLE = 0.5  # 搜索结果识字后，至少要这么久没有再变化才去点
RESULTS_CHANGES = 3  # 识字期间搜索结果变了就重认；连着变这么多次就不点（不停有新消息进来）
AT_POPUP_WAIT = 0.8  # 打 @ 后最多等成员列表弹出多少秒
AT_FILTER_WAIT = 1.0  # 输入名字后最多等成员列表筛选好多少秒
AT_CLOSE_WAIT = 0.6  # 选中成员后最多等成员列表收起多少秒
# 回复末尾的「@」或「@名字」（后面没有空白）：光标停在这后面时企业微信会弹出 @ 成员列表，回车会被它吃掉
TAIL_AT = re.compile(r"[@＠]([^\s@＠]*)$")
# @ 成员列表和它外面画阴影的窗口的类名（真机 12-04 客服电脑1：DuiMenuWnd、PerryShadowWnd）。
# 打 @ 时认到的类名也会记下来一起算
AT_LIST_CLASSES = frozenset({"DuiMenuWnd", "PerryShadowWnd"})
# 自己发的消息在右边：气泡靠右、文字在气泡里左对齐，所以每一行（包括多行消息最后那行短的）左边缘都离左边较远；
# 别人的消息从左边头像旁开始（约消息区宽度的 5%~10%）。行（或图片）的左边缘在这个比例以右才算自己发的；真机可调
OWN_LEFT = 0.15
# 自己发的长消息会占满气泡最大宽度，每行左边缘可能越过 OWN_LEFT（真机 12-03：89 个字的回复撤回时「没找到」）；
# 这时改认「最右边伸到消息区这个比例以右」的块。别人发的同样内容的长消息几乎不可能出现，
# 万一认错了，右键菜单里也没有「撤回」，不会撤掉别人的消息。
OWN_RIGHT = 0.70
# 自己发的引用回复：被引用的话长时气泡很宽，回复从气泡最左边写起，也越过 OWN_LEFT（真机 12-23：离左边 100~124 像素，
# 消息区宽 890~985；别人发的字离左边 16~66 像素，别人气泡里的引用块、文件卡片也在内）。
# 按 OWN_LEFT 没找到、而且前面有自动加的「@名字」可以核对时，才放宽到这里
OWN_LEFT_WIDE = 0.08
LONG_TEXT = 12  # 去掉空白、符号后至少这么多字才按长消息放宽
MENU_ANCHORS = {"复制", "转发", "多选", "收藏", "删除", "引用", "另存为", "翻译", "回复"}  # 右键菜单里常见的项
RECALL_TOOLBAR_HEIGHT = 0.06  # 输入框上方工具栏占窗口高度的比例；真机可调
RECALL_IMAGE_SCORE = 0.85  # 图片匹配阈值；真机可调
IMAGE_STEP = 1.08  # 找图片时粗找：每次把原图放大这个倍数再比
IMAGE_PEAKS = 2  # 粗找没对上时，最像的几个宽度附近逐个像素细找
IMAGE_PROMISING = 0.4  # 粗找分数低于这个的宽度不值得细找（附近也不会有峰）
IMAGE_FLAT = 1  # 缩好的图明暗差（标准差）不到这么多：几乎一片空白，比不出来
CHAT_MIN_HEIGHT = 32  # 真机 12-16：聊天里 12~25 行的边线也能得 0.99，真小图 107×34 仍要能认
CHAT_SLOP = 3  # 12-16 复现：描边、阴影和取整会让缩略图的宽高差几像素
CHAT_CLEAR_SCORE = 0.93  # 已经很像，省掉余下相邻尺寸的试比。是否命中仍看 RECALL_IMAGE_SCORE
CHAT_INSET = 8  # 图的四边离外面气泡的边缘都至少这么远，算嵌在回复里的小图
# 引用条里的图在真机 12-08 约露出 44 像素，12-16 2 号机只有 15 像素，最多比下面这么多
BAR_TAIL = 30
BAR_MIN_TAIL = 12  # 给 12-16 2 号机的 15 行留几行余量，不能只凭一两行边线认图
BAR_STEP = 1.05  # 输入框里的缩略图比聊天里的大、缩放比也不一样，峰很窄：粗找每步放大 5%（再细找）
BAR_PEAKS = 3
# 点了「撤回」后可能弹出的小窗里要点的按钮：二次确认，或第一次撤回时只出一次的说明
# （「你可以撤回24小时内发送的消息（旧版本不支持此功能）」，点「我知道了」后才真正撤回）
RECALL_CONFIRM_BUTTONS = ("撤回", "确定", "我知道了", "知道了")
# 回复太长时按了发送键，企业微信弹出「提示：字数超出限制无法发出，是否需将消息转为智能文档发出？」，
# 两个按钮「确认发送」「取消」（真机 12-23 客服电脑1，1.4 万字；发成过的最长 3,102 字）。只点「取消」，绝不点「确认发送」。
# 企业微信的提示框是单独的窗口，类名 WeWorkMessageBoxFrame
MESSAGE_BOX_CLASS = "WeWorkMessageBoxFrame"
TOO_LONG_TIP = "字数超出限制"
TOO_LONG_BUTTONS = ("确认发送", "取消")
# 粘贴表格文件时企业微信可能弹出「发送到聊天」的说明，劝人转成在线表格：蓝按钮「转为在线表格」、下面一行「使用原文件」、
# 右上角 ×。是单独的窗口，类名 WDialog，和主窗口一样大，说明是正中一张 319×307 的卡片。看着像要多人填写的表就弹
# （真机 12-23：同一个号，3 行的小表没弹，20 行等人填的登记表弹了）。绝不点「转为在线表格」
SHEET_PROMPT_CLASS = "WDialog"
SHEET_PROMPT_TITLE = "发送到聊天"
SHEET_PROMPT_KEEP = "使用原文件"
SHEET_PROMPT_HALF = (220, 200)  # 从窗口正中往左右、上下各看这么多像素
SHEET_SENT_WAIT = 10.0  # 点「使用原文件」后最多等多久在聊天里看到这份文件（识字慢的电脑上看一次要一两秒）
RECALL_VERIFY_SECONDS = 5.0  # 撤回要等服务器回应，最多看这么久「撤回了一条消息」出没出来
WHEEL_NOTCH = 120  # 滚轮一格。pyautogui 在 Windows 上把 scroll 的参数原样当滚轮量发出，scroll(1) 只有一格的 1/120
# 往上翻找消息（撤回、引用）每次翻几格、最多看几屏在 config.ini [ui] page_notches、find_pages 里（默认 3 格、20 屏）。
# 真机 12-03：滚轮一格约 200 像素，聊天区才 832 像素高，原来一次翻 5 格比一屏还高，夹在两屏之间的消息永远看不到
# 12-07 用户要能引用上一个工作日的消息：最多看的屏数从 6 改成 20（往上约 1.1 万像素，约 14 个整屏）
FIND_PAGES = 20  # 找消息时最多看几屏（最新一屏 + 往上翻 19 次）；config.ini 没写 find_pages 时用这个
FIND_SETTLE = 3.0  # 翻屏找消息时每屏最多等多久停稳：第一屏前刚往下滚了很多格；翻得远时企业微信可能在加载更早的消息
TOP_STILL_PAGES = 3  # 连着这么多次往上翻、聊天记录都没动 = 已经到最早的消息，不再接着翻（小群不用白翻满 20 屏）
RECALL_BOTTOM_NOTCHES = 20  # 每次开始找之前，先往下滚几格回到最新消息（不够往上翻的总格数时按总格数多滚几格）
FAST_WHEEL_PAUSE = 0.004  # 往下滚回最新消息时格与格之间停多久（秒）
QUOTE_WAIT = 4.0  # 点「引用」后最多等输入框里出现引用条多少秒（真机 12-03：要一秒多才出来）
BLANK_SURE = 0.6  # 单聊、引用自己发的：空的引用条出来这么多秒还是空的，就按它本来就不显示原话处理（见 _picked_right）
BLANK_ROWS = (4, 40)  # 空的引用条有多少行像素高（真机：1280×752 的窗口 8 行，12 月初更大的窗口 22 行）
# 引用条至少占输入框那块这么宽（真机：单聊右边开着侧边栏时 0.58；12-22 客服电脑1 开着群成员栏、引用自己发的图片时 255 像素，0.27）
BLANK_WIDTH = 0.2
SPOT_SLACK = (30, 10)  # 点完「引用」再找一遍，那条的位置左右、上下最多差这么多像素（识字的框会差几个像素；消息只会上下挪，一条至少 40）
FACE_SIZE = 22  # 表情图大约多宽（像素）：只看字两边这么宽
FACE_BLOCK = 8  # 看多大一小块（像素）
FACE_SOLID = 0.85  # 这一小块里暖色至少占这么多才算表情
# 存档里写成「[…]」、但不是表情的
NOT_FACES = {"图片", "动画表情", "文件", "视频", "语音", "链接", "聊天记录", "小程序", "位置", "名片", "红包", "日程", "会议"}
SPOT_MARKED = 0.2  # 右键后要引用的那条至少这么多像素变蓝，才算选中的是它
LINE_GAP = 0.8  # 同一个气泡里上下两行隔不到这么多倍行高，不同的两条消息隔得远得多
HELD_SLACK = 12  # 引用条是空的、引用的是图片时：点「引用」前后那张图的位置上下左右各找这么多像素，看有没有挪动
HELD_SCORE = 0.9  # 蒙上那层蓝以后，同一张图的蓝色通道还得这么像
SAME_CELL = 24  # 核对是不是同一张图：切成这么大的小格，一格一格比
SAME_CELL_SLACK = 3  # 每一格上下左右挪这么多像素找最像的（缩放取整、描边会差一两个像素）
SAME_CELL_FLAT = 8  # 明暗差不到这么多的格子（留白、底色）不比
SAME_CELL_SCORE = 0.8  # 一格至少这么像才算对上（12-22 用 40 张真图、349 对错图试：0.6 会放过几张完全不同的，0.8 真图仍全过）
SAME_CELL_SHARE = 0.95  # 有内容的格子里至少这么多对上，才是同一张图
SAME_MIN_SIDE = 100  # 缩小过的图在聊天里长边至少这么多像素（真图最小 156；大截图会在文字、别的图上凑出 73×34 的一小块）
BLANK_EXACT = 20  # 引用条是空的、只能按聊天里那条核对时：原话不超过这么多字的要一字不差
QUOTE_SETTLE = 1.5  # 滚动后最多等聊天区停稳多少秒（企业微信滚动有动画，没停稳就点会点到别的消息）
QUOTE_EXACT = 8  # 原话不超过这么多字时，引用条上的字必须和原话开头一字不差（差一个字可能就是另一条消息）
QUOTE_CHECK = 12  # 核对引用条时比原话开头这么多字
QUOTE_TRUNCATED = 8  # 引用条末尾被截断（带省略号）时，看得到的开头至少这么多字、且是原话开头（0.9.34 起某一行开头也行）才算
QUOTE_LETTERS = 6  # 上面这么多字里，汉字、字母、数字至少这么多个（标点说明不了是哪条）
QUOTE_END = 4  # 引用条只露出原话最后几个字、不到 QUOTE_TRUNCATED 时，至少这么多字、且自动 @ 的就是原话发送人才算
MENU_WAIT = 2.5  # 右键后最多等菜单弹出多少秒（虚拟机 1 核时菜单出来得慢，等 1 秒常常还没出来）
QUOTE_MENU = ("引用",)  # 右键菜单里引用那一项（企业微信 5.0：复制 | 转发、引用、多选 | …）
# 往上找消息时看到比要找的那条早这么多秒以上的时间分隔线（聊天区正中的「14:32」「昨天 14:32」），再往上就都是更早的消息了，
# 不用再翻（12-07 中粮信托：第 1 屏就有、却没认出来，白翻了 20 屏、54 秒）。分隔线只到分钟，再留 2 分钟余量
SEPARATOR_MARGIN = 180
SEPARATOR_SPAN = (0.2, 0.65)  # 时间分隔线在聊天区正中：中点要落在识字范围宽度的这一段里（右边可能带着群成员栏）
# 找图片时不识字；为了认出时间分隔线，没找到的那屏只认这一竖条（比整屏快）。碰到竖条左右边的字不算：那是气泡里被截断的话
SEPARATOR_STRIP = (0.1, 0.75)
SPOT_MARGIN = 24  # 右键前复查：要点的那条消息上下左右各多看这么多像素，这一块没变就照常点
# 聊天区右边的群成员栏：分界线只在识字范围右半边找；线右边至少这么多列纯底色才算（真机 12-09：客服电脑1 22 列、客服电脑2 11 列）
PANEL_FROM = 0.5
PANEL_GAP = 6


def _now() -> datetime:
    """现在的本机时间（测试里换掉）。"""
    return datetime.now()


def local_time(value) -> datetime | None:
    """工作台给的时间（ISO，带时区）换成本机时间（不带时区，和聊天里显示的时间一样）；没有或认不出返回 None。"""
    if not value:
        return None
    try:
        when = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


class UIError(Exception):
    """操作没完成、消息没有发出。文字直接显示给工作台的用户。"""


class GroupNotFound(UIError):
    """这个号的企业微信里搜不到这个群（多半不在群里）。工作台会改派给群里的其他号。"""


class WeComUnavailable(UIError):
    """企业微信现在操作不了（被别的窗口挡住、搜索框没反应等），和这个号在不在群里无关。

    工作台据此把这台发送电脑先当作不可用、改派给同组别的号，不会把这个号记成「不在群里」。
    """


class WindowBlocked(WeComUnavailable):
    """企业微信被别的程序的窗口挡住了（真机上出现过：POPO 盖在企业微信上面，点击和打字都进了 POPO）。"""


class FocusLost(WindowBlocked):
    """打字、粘贴前发现键盘在别的程序那里（真机 12-03：有人在发送电脑上用 POPO，@ 到一半键盘被抢走）。"""

    def __init__(self, who: str):
        super().__init__(f"键盘被「{who}」抢走了，未发送（这台电脑有人在用？请不要在发送电脑上用{who}，"
                         "发送时也不要点别的窗口）")
        self.who = who


class NeedsScan(WeComUnavailable):
    """企业微信弹出了登录 / 扫码验证窗口（真机 12-04：「当前设备环境异常，需通过手机企业微信扫码进行安全验证」）。

    这时一个键都不能按：12-04 两台都是发送程序把这个窗口当成主窗口去搜群、按了 Esc，企业微信随即退出了登录。
    """


class GroupAmbiguous(UIError):
    """搜出几个同名的群，分不清是哪个。再试也一样，工作台不自动重试。"""


class NameTruncated(UIError):
    """搜索结果里群名显示不全，认不准是不是这个群。再试也一样，工作台换群里别的号发、不自动重试。"""


class StrayWindow(UIError):
    """点开搜索结果后企业微信弹出了别的窗口（真机 12-03：「全局搜索」大窗口盖住了聊天标题）。"""


class TooLong(UIError):
    """企业微信嫌这条字数太多不让发，弹出了「字数超出限制」的提示框（见 _cancel_too_long）。"""


def failure_reason(exc: Exception) -> str | None:
    """回报给工作台的失败种类。group_not_found：这个号搜不到这个群；wecom_unavailable：企业微信现在操作不了；
    ambiguous_group / name_truncated：同名群、群名显示不全，再试也一样（工作台不自动重试）。"""
    if isinstance(exc, GroupNotFound):
        return "group_not_found"
    if isinstance(exc, WeComUnavailable):
        return "wecom_unavailable"
    if isinstance(exc, GroupAmbiguous):
        return "ambiguous_group"
    if isinstance(exc, NameTruncated):
        return "name_truncated"
    return None


@dataclass
class Window:
    hwnd: int
    title: str
    class_name: str
    visible: bool
    width: int  # 还原状态下的大小（最小化时也能拿到）
    height: int
    pid: int = 0


@dataclass
class Rect:
    left: int
    top: int
    width: int
    height: int

    def point(self, fx: float, fy: float) -> tuple[int, int]:
        return int(self.left + fx * self.width), int(self.top + fy * self.height)

    def box(self, l: float, t: float, r: float, b: float) -> tuple[int, int, int, int]:
        x0, y0 = self.point(l, t)
        x1, y1 = self.point(r, b)
        return x0, y0, x1, y1

    def chat_left(self, title_x: int) -> float:
        """校准和每次打开聊天用同一把尺子。标题给的是屏幕坐标。"""
        return round(max(0, title_x - 30 - self.left) / self.width, 4)


@dataclass
class OcrLine:
    text: str
    x0: int  # 屏幕坐标
    y0: int
    x1: int
    y1: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x0 + self.x1) // 2, (self.y0 + self.y1) // 2


_MENTION_RUN = re.compile(r"[@＠][^\s@＠]+")


def _said(lines: list["OcrLine"]) -> str:
    return "；".join(f"{ln.text}@({ln.x0},{ln.y0})" for ln in lines) or "没有识别到文字"


def _member_rows(lines: list["OcrLine"]) -> list["OcrLine"]:
    """@ 成员列表里被识字拆成几段的同一行拼回一行（同一行、中间隔得近的才拼，隔得远的照旧分开）。

    真机 12-10 东北证券群 @「Ivy🌻」：表情认不出，他那一行被认成「Ivy 」和「@微信」两段，
    单看哪一段都不是「带微信标签的他」。同一高度但隔得远的（输入框上面工具栏的「快速会议」）不拼。
    """
    out: list[OcrLine] = []
    for row in _visual_rows(lines):
        group = [row[0]]
        for ln in row[1:]:
            height = max(max(x.y1 for x in group) - min(x.y0 for x in group), ln.y1 - ln.y0, 1)
            if ln.x0 - max(x.x1 for x in group) <= 3 * height:
                group.append(ln)
                continue
            out.append(_joined(group))
            group = [ln]
        out.append(_joined(group))
    return out


def _joined(group: list["OcrLine"]) -> "OcrLine":
    if len(group) == 1:
        return group[0]
    return OcrLine(" ".join(ln.text for ln in group), min(ln.x0 for ln in group), min(ln.y0 for ln in group),
                   max(ln.x1 for ln in group), max(ln.y1 for ln in group))


def _char_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def _mention_spans(text: str, names: list[str]):
    """一行识字结果里的「@名字」各占哪几个字。names：原话里 @ 的名字（matching.mention_names）。

    一般「@」到下一个空格就是名字。真机 12-09 三花、嗨学网：识字没认出名字后面的空格，
    「@BI-小易-紧急热线0571-22930369这个…」整行都被当成名字躲开，一个能点的字都不剩。
    知道原话里 @ 的是谁时，只躲名字那么长（后面紧跟「(别名)」也算上）。
    """
    for m in _MENTION_RUN.finditer(text):
        end, run = m.end(), text[m.start() + 1:m.end()]
        for name in names:
            if len(name) < len(run) and SequenceMatcher(None, normalize(run[:len(name)]), normalize(name)).ratio() >= 0.8:
                end = m.start() + 1 + len(name)
                alias = _AT_ALIAS_TAIL.match(text, end)
                end = alias.end() if alias else end
                break
        yield m.start(), end


_AT_ALIAS_TAIL = re.compile(r"[(（][^()（）]{1,40}[)）]")


def click_spot(lines: list["OcrLine"], box: tuple[int, int, int, int], names: list[str] | None = None) -> tuple[int, int]:
    """右键点一条消息时点哪里：框里不带「@名字」的最长一段字的中间。

    真机 12-04：消息以「@BI-小易-紧急热线… 这个是什么问题?」开头，框的正中落在蓝色的 @ 名字上，
    右键不弹菜单。按字宽（汉字算两个）估每个字的位置；整条都是 @ 名字（或认不出字）时还点框的正中。
    names：原话里 @ 了谁，识字漏了名字后面的空格时靠它只躲名字本身。
    """
    best: tuple[int, tuple[int, int]] | None = None
    for ln in lines:
        cx, cy = ln.center
        if not (box[0] <= cx <= box[2] and box[1] <= cy <= box[3]) or not ln.text:
            continue
        text = ln.text
        widths = [_char_width(ch) for ch in text]
        total = sum(widths)
        masked = [False] * len(text)
        for a, b in _mention_spans(text, names or []):
            masked[a:b] = [True] * (b - a)
        i = 0
        while i < len(text):
            if masked[i] or text[i].isspace():
                i += 1
                continue
            j = i
            while j < len(text) and not masked[j]:
                j += 1
            end = j
            while end > i and text[end - 1].isspace():
                end -= 1
            weight = sum(widths[i:end])
            if best is None or weight > best[0]:
                mid = sum(widths[:i]) + weight / 2
                best = (weight, (int(ln.x0 + (ln.x1 - ln.x0) * mid / total), cy))
            i = j
    if best is not None:
        return best[1]
    return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2


def set_dpi_aware() -> None:
    """让截屏、窗口位置、鼠标坐标都用实际像素，避免缩放 125%/150% 时错位。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def keep_full_speed() -> bool:
    """告诉 Windows 不要给本程序限速。成功返回 True。

    发送时企业微信在最前面，本程序的窗口在后面。Windows 11 会把这样的后台程序放进省电模式（EcoQoS），
    挪到小核上慢慢跑。真机（大小核 CPU）上实测：识一次搜索结果的字，被限速时约 5 秒，不限速约 0.3 秒。
    这里只是让本程序自己退出省电模式，不影响别的程序。
    """
    try:
        class Throttling(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetProcessInformation.restype = wintypes.BOOL
        # 4 = ProcessPowerThrottling。ControlMask 里点名要管的项目，StateMask 为 0 表示这些项目都不限。
        # 0x1 运行速度，0x4 计时精度（旧一些的系统不认识 0x4，那就只设运行速度）
        for mask in (0x1 | 0x4, 0x1):
            state = Throttling(1, mask, 0)
            if kernel32.SetProcessInformation(kernel32.GetCurrentProcess(), 4, ctypes.byref(state),
                                              ctypes.sizeof(state)):
                return True
        return False
    except Exception:  # noqa: BLE001  设不了只是慢一些，不影响发送
        log.exception("关闭后台限速失败")
        return False


def keep_awake() -> bool:
    """发送程序运行期间不让 Windows 因为没人碰就关屏、睡眠（随之锁屏）。成功返回 True。

    12-07 17:10 客服电脑1（插电的笔记本，设置 5 分钟不操作就关屏、睡眠）没人碰就待机锁了屏，
    发送程序自己的模拟点击挡不住待机，锁屏这 10 分钟工作台发不出去；12-01 到 12-03 也各有一次。
    ES_CONTINUOUS 只在调用它的线程活着时有效：要在一直跑的主线程里调，程序退出后系统自动恢复原来的电源设置。
    不改系统设置；人自己按 Win+L 锁屏还是会锁。
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD
        # ES_CONTINUOUS 一直有效 | ES_SYSTEM_REQUIRED 不睡眠 | ES_DISPLAY_REQUIRED 不关屏
        return bool(kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002))
    except Exception:  # noqa: BLE001  设不了照常发送，只是没人碰时可能锁屏
        log.exception("设置不自动关屏、睡眠失败")
        return False


# ---------------- 窗口 ----------------

DEFAULT_WINDOW_SIZE = (1280, 860)  # UIConfig 里没改过时的窗口大小
# 校准时自动选的窗口大小（缩放 100% 时的像素）。窗口窄了，搜索结果里长群名会显示不全（真机上
# 缩放 200%、宽 1280 像素时 15 个字的群名就被截断），所以尽量宽。
AUTO_WIDTH, AUTO_HEIGHT = 1600, 900


def fit_window_size(scale: float, work_width: int, work_height: int, x: int, y: int) -> tuple[int, int]:
    """按屏幕缩放比例算企业微信窗口的大小（实际像素），不超出屏幕可用区域。

    work_width/work_height 是窗口左上角 (x, y) 所在屏幕可用区域的宽高，x、y 是窗口左上角相对可用区域的位置。
    """
    margin_x, margin_y = max(x, 0), max(y, 0)
    room_w, room_h = work_width - 2 * margin_x, work_height - 2 * margin_y
    width = min(round(AUTO_WIDTH * scale), room_w)
    height = min(round(AUTO_HEIGHT * scale), room_h)
    # 一般不比原来的默认大小更小；但屏幕本身放不下时以屏幕为准（真机 12-03：虚拟机 1280×800、任务栏占 48，
    # 窗口被放成 1280×860，下半截超出屏幕、输入框被任务栏盖住，校准做不下去）
    return min(max(width, DEFAULT_WINDOW_SIZE[0]), room_w), min(max(height, DEFAULT_WINDOW_SIZE[1]), room_h)


def auto_window_size(cfg: UIConfig) -> tuple[int, int] | None:
    """读出窗口所在屏幕的缩放比例和可用区域，算出合适的窗口大小。读不到时返回 None（保持原来的大小）。"""
    try:
        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD)]

        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
        monitor = user32.MonitorFromPoint(wintypes.POINT(cfg.window_x, cfg.window_y), 1)  # 找不到时用主屏
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(wintypes.UINT),
                                            ctypes.POINTER(wintypes.UINT)]
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        if shcore.GetDpiForMonitor(monitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) != 0 or not dpi_x.value:
            return None
        work = info.rcWork
        return fit_window_size(dpi_x.value / 96, work.right - work.left, work.bottom - work.top,
                               cfg.window_x - work.left, cfg.window_y - work.top)
    except Exception:  # noqa: BLE001  读不到就不调整，不影响校准
        log.exception("读取屏幕缩放比例失败，窗口大小保持不变")
        return None



def _text(func, hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    func(hwnd, buf, 512)
    return buf.value


def list_windows(process_name: str) -> tuple[bool, list[Window]]:
    """(进程是否在运行, 该进程的顶层窗口)。"""
    import psutil

    pids = set()
    for p in psutil.process_iter(["name"]):
        if (p.info.get("name") or "").lower() == process_name.lower():
            pids.add(p.pid)
    windows: list[Window] = []

    def callback(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            wp = WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(WINDOWPLACEMENT)
            user32.GetWindowPlacement(hwnd, ctypes.byref(wp))
            r = wp.rcNormalPosition
            windows.append(Window(hwnd, _text(user32.GetWindowTextW, hwnd), _text(user32.GetClassNameW, hwnd),
                                  bool(user32.IsWindowVisible(hwnd)), r.right - r.left, r.bottom - r.top,
                                  pid.value))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return bool(pids), windows


def desktop_locked() -> bool:
    """屏幕锁定或切到了登录界面时，任何界面操作都不会生效。"""
    hdesk = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not hdesk:
        return True
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        ok = user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))  # UOI_NAME
        return bool(ok) and buf.value.lower() != "default"
    finally:
        user32.CloseDesktop(hdesk)


LOGIN_CLASSES = ("WeChatLogin",)  # 企业微信的登录窗口、扫码安全验证窗口（12-04 真机：验证窗口几乎铺满屏幕，和主窗口一样大）
NEEDS_SCAN = "企业微信弹出了登录或扫码验证窗口，要用手机扫码（发送程序不会去点它），请管理员在工作台「团队设置 · 发送号」里扫码"


def login_window(process_name: str) -> int | None:
    """企业微信现在有没有看得见的登录 / 扫码验证窗口（有就返回它）。只按窗口类名找，很快，每次点击、打字前都能查。"""
    if sys.platform != "win32":
        return None
    own = process_name[:-4] if process_name.lower().endswith(".exe") else process_name
    user32.FindWindowExW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    for cls in LOGIN_CLASSES:
        hwnd = user32.FindWindowExW(None, None, cls, None)
        while hwnd:
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if _process_name(pid.value).lower() == own.lower():
                    return hwnd
            hwnd = user32.FindWindowExW(None, hwnd, cls, None)
    return None


def find_main_window(cfg: UIConfig) -> tuple[Window | None, str]:
    running, windows = list_windows(cfg.process_name)
    if not running:
        return None, "企业微信没有运行"
    if any(w.visible and w.class_name in LOGIN_CLASSES for w in windows):
        # 验证窗口和主窗口一样大，以前按大小认成了主窗口，去搜群、按 Esc，企业微信就退出了登录（12-04）
        return None, NEEDS_SCAN
    big = [w for w in windows if w.width >= cfg.min_main_width and w.height >= cfg.min_main_height
           and w.class_name not in LOGIN_CLASSES]
    visible = [w for w in big if w.visible]
    if visible:
        # 优先标题就是「企业微信」的主窗口（单独弹出的聊天窗口标题是群名）
        visible.sort(key=lambda w: (w.title != MAIN_TITLE, -(w.width * w.height)))
        return visible[0], "企业微信已就绪"
    hidden_main = [w for w in big if w.title == MAIN_TITLE]
    if hidden_main:
        return hidden_main[0], "企业微信已就绪（窗口在托盘里，发送时会自动打开）"
    if any(w.visible and w.width > 0 for w in windows):
        return None, "企业微信未登录（只看到了登录窗口），请在这台电脑上登录客服账号"
    return None, "企业微信窗口没有打开（可能缩到了托盘），请双击托盘图标打开"


def window_alive(win: Window) -> bool:
    """上次找到的企业微信主窗口还在不在（同一个窗口、同一个进程、标题没变、看得见）。

    还在就不用每次发送都把所有进程和窗口重新找一遍。
    """
    hwnd = win.hwnd
    if not win.pid or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return False
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value == win.pid and _text(user32.GetWindowTextW, hwnd) == win.title


def find_search_popup(pid: int) -> tuple[int, int, int, int] | None:
    """企业微信的搜索下拉面板现在在屏幕上的位置（左、上、右、下）；没打开、或认不准是哪个时返回 None。

    在搜索框里输入后，结果显示在一个单独的小窗口里（5.0 版里窗口类名是 SearchResultWindow2），
    它只盖住左边会话列表的上半截。只在这个面板里找搜索结果，才不会把面板下面露出来的会话列表
    也当成搜索结果（真机上出现过：要发的群正好露在面板下面，被数成了“2 个同名结果”）。
    """
    found: list[tuple[int, int, int, int]] = []
    name = _process_name(pid)

    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd) and "searchresult" in _text(user32.GetClassNameW, hwnd).lower():
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            # 有的版本搜索面板可能由企业微信的另一个同名进程画：同名进程的也算
            if owner.value == pid or _process_name(owner.value) == name:
                x, y, w, h = _window_rect(hwnd)
                if w >= 100 and h >= 40:
                    found.append((x, y, x + w, y + h))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found[0] if len(found) == 1 else None


def describe_windows(pid: int) -> str:
    """排查用：企业微信（主进程和同名进程）现在看得见的顶层窗口：类名@左,上,宽x高（另一个进程的注明进程号）。"""
    name = _process_name(pid)
    rows: list[str] = []

    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid or _process_name(owner.value) == name:
                x, y, w, h = _window_rect(hwnd)
                other = "" if owner.value == pid else f"(进程{owner.value})"
                rows.append(f"{_text(user32.GetClassNameW, hwnd)}{other}@{x},{y},{w}x{h}")
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return "；".join(rows) or "没有"


def list_popups(pid: int, main_hwnd: int) -> dict[int, tuple[str, tuple[int, int, int, int]]]:
    """企业微信除主窗口以外、现在看得见的小窗口：{窗口: (类名, (左, 上, 右, 下))}。

    打 @ 后弹出的成员列表是单独的小窗口（和搜索下拉面板一样），对比打 @ 前后多出来的那个就是它。
    """
    found: dict[int, tuple[str, tuple[int, int, int, int]]] = {}

    def callback(hwnd, _):
        if hwnd != main_hwnd and user32.IsWindowVisible(hwnd):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid:
                x, y, w, h = _window_rect(hwnd)
                if w >= 60 and h >= 30:
                    found[hwnd] = (_text(user32.GetClassNameW, hwnd), (x, y, x + w, y + h))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


def close_window(hwnd: int) -> None:
    """让企业微信自己的一个小窗口关掉（和点它右上角的关闭一样）。"""
    if user32.IsWindow(hwnd):
        user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


def popup_box(hwnds: list[int]) -> tuple[int, int, int, int] | None:
    """这几个小窗口合起来现在在屏幕上占的范围；都已经关掉或看不见了返回 None。

    企业微信的成员列表外面还套着几个画阴影的窗口（类名 PerryShadowWnd），真机上打 @ 后先认到的是阴影，
    所以把打 @ 后多出来的窗口合在一起看，范围里一定有成员列表本身。
    """
    boxes = []
    for hwnd in hwnds:
        if user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
            x, y, w, h = _window_rect(hwnd)
            if w > 0 and h > 0:
                boxes.append((x, y, x + w, y + h))
    if not boxes:
        return None
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def type_unicode(text: str) -> None:
    """逐字输入文字（Unicode 键盘消息）。不经过输入法，中文也能直接打进去；用来在 @ 后输入名字筛选成员。"""
    if not text:
        return

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
    units = struct.unpack(f"<{len(text.encode('utf-16-le')) // 2}H", text.encode("utf-16-le"))
    events = []
    for unit in units:
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            ev = INPUT(type=1)  # INPUT_KEYBOARD
            ev.u.ki = KEYBDINPUT(0, unit, flags, 0, 0)
            events.append(ev)
    array = (INPUT * len(events))(*events)
    sent = user32.SendInput(len(events), array, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise UIError(f"输入文字失败（只送出了 {sent}/{len(events)} 个按键），未发送")


def _is_foreground(hwnd: int) -> bool:
    fg = user32.GetForegroundWindow()
    return fg == hwnd or user32.GetAncestor(fg, GA_ROOTOWNER) == hwnd


def _foreground(hwnd: int) -> bool:
    if _is_foreground(hwnd):
        return True
    # 先按一下 Alt，Windows 才允许后台程序把别的窗口切到前面
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    deadline = time.monotonic() + 0.6
    while True:
        time.sleep(0.05)
        if _is_foreground(hwnd):
            time.sleep(0.15)  # 刚切到前面，等它画完
            return True
        if time.monotonic() >= deadline:
            return False


def set_console_title(title: str) -> None:
    """给运行本程序的黑色窗口起个名字，之后靠它把窗口找回来（见 console_front）。"""
    if sys.platform == "win32":
        ctypes.WinDLL("kernel32").SetConsoleTitleW(title)


def disable_quick_edit() -> None:
    """关掉黑色窗口的「快速编辑」。

    开着时在窗口文字上点一下鼠标就进入选字状态（标题前多出「选择」），程序随即暂停，按回车只会退出选字：
    12-03 虚拟机校准时就这样「按回车没反应」。发送程序的窗口被人误点也会在打印日志时卡住、不再发送。
    """
    if sys.platform != "win32":
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
    mode = wintypes.DWORD()
    if handle and kernel32.GetConsoleMode(wintypes.HANDLE(handle), ctypes.byref(mode)):
        # 去掉 ENABLE_QUICK_EDIT_MODE；要带上 ENABLE_EXTENDED_FLAGS 这个改动才生效
        kernel32.SetConsoleMode(wintypes.HANDLE(handle), wintypes.DWORD((mode.value & ~0x0040) | 0x0080))


def console_front(title: str) -> bool:
    """把运行本程序的黑色窗口切回最前面。

    小屏幕上企业微信几乎铺满整个屏幕，切到前面后会把黑色窗口整个盖住，人按的回车、输入的群名会进企业微信
    （虚拟机上 12-03 校准时「按回车没反应」）。所以每次要人按回车或输入之前先调这个。
    老式控制台的窗口就是 GetConsoleWindow；Windows 终端里 GetConsoleWindow 是个看不见的替身窗口，
    要按标题（set_console_title 起的名字）找它真正的窗口。
    """
    if sys.platform != "win32":
        return False
    found: list[int] = []

    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd) and title in _text(user32.GetWindowTextW, hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    console = ctypes.WinDLL("kernel32").GetConsoleWindow()
    for hwnd in found + ([console] if console else []):
        if _foreground(hwnd):
            return True
    return False


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def _process_name(pid: int) -> str:
    try:
        import psutil

        name = psutil.Process(pid).name()
    except Exception:  # noqa: BLE001
        return "别的程序"
    return name[:-4] if name.lower().endswith(".exe") else name


def close_firewall_prompts() -> int:
    """关掉 Windows 防火墙「是否要允许公共网络和专用网络访问此应用?」的询问窗口，返回关掉了几个。

    真机 12-12：企业微信凌晨自己升级、重启后，新版的 WXWorkWeb.exe 要联网，Windows 弹出这个置顶的询问，
    挡在企业微信正中，没人点就一直挡着，这台两天发不出消息。窗口是 PickerHost.exe 带
    FirewallNotificationDialogServer 参数开的；结束这个进程等于这次不回答：防火墙规则一条不改，
    那个程序照旧按默认规则（不让别人主动连进来），企业微信收发不受影响。
    不点「允许」也不点「取消」：两个都会往防火墙里加规则。
    """
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return 0
    closed = 0
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if (proc.info.get("name") or "").lower() != FIREWALL_PROMPT_EXE:
                continue
            if FIREWALL_PROMPT_ARG.lower() not in " ".join(proc.info.get("cmdline") or []).lower():
                continue
            proc.terminate()
            closed += 1
        except Exception:  # noqa: BLE001  进程刚好自己退了、没权限：当作没关掉，照旧报被挡住
            continue
    return closed


def cover_message(who: str) -> str:
    """被置顶窗口挡住时报给工作台的原因。"""
    if who.lower() == FIREWALL_PROMPT_EXE[:-4]:
        return ("企业微信被 Windows 防火墙「是否允许访问此应用」的询问窗口挡住了，自动关没关掉，发不了消息"
                "（请到发送电脑上点这个窗口的「取消」）")
    return f"企业微信被「{who}」的置顶窗口挡住了，发不了消息（请把{who}缩小或取消置顶）"


def cover_at(win: Window, points: list[tuple[int, int]], topmost_only: bool = False) -> str | None:
    """这几个屏幕位置上、最上面的窗口是不是企业微信自己的。是就返回 None；不是就返回挡住它的程序名。

    只看「在最前面」不够：真机上 POPO 盖在企业微信上面，企业微信自己仍然算前台窗口，
    点击和打字却都落进了 POPO。所以点之前看一下要点的位置上到底是谁的窗口。
    topmost_only：只算设了置顶的窗口（平时检查状态用，普通窗口发送时会被企业微信盖过去）。
    """
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    own = None
    for x, y in points:
        hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
        if not hwnd:
            continue
        root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
        if pid.value == win.pid:
            continue
        if topmost_only and not user32.GetWindowLongW(root, GWL_EXSTYLE) & WS_EX_TOPMOST:
            continue
        name = _process_name(pid.value)
        own = own or _process_name(win.pid)
        if name.lower() == own.lower():
            continue  # 企业微信自己的另一个进程（如单独的小窗口），不算被挡住
        return name
    return None


def focused_class(win: Window) -> str:
    """企业微信窗口里现在拿着键盘的那个子窗口的类名（只用来写日志排查）；查不出返回 ""。"""
    if sys.platform != "win32" or win is None:
        return ""
    try:
        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                        ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND),
                        ("hwndMenuOwner", wintypes.HWND), ("hwndMoveSize", wintypes.HWND),
                        ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]

        tid = user32.GetWindowThreadProcessId(win.hwnd, None)
        info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        if not tid or not user32.GetGUIThreadInfo(tid, ctypes.byref(info)) or not info.hwndFocus:
            return ""
        name = _text(user32.GetClassNameW, info.hwndFocus)
        return name if info.hwndFocus != win.hwnd else f"{name}（主窗口本身）"
    except Exception:  # noqa: BLE001  只是排查信息
        return ""


def focus_owner(win: Window) -> str | None:
    """键盘现在打给谁：是企业微信（含它自己的小窗口，如 @ 成员列表）返回 None，不是就返回那个程序的名字。

    真机 12-03：打完 @ 成员列表一闪就没了，后面打的名字和粘贴的正文都没进企业微信——
    这台电脑上有人在用 POPO，键盘被抢走了。打字、粘贴前看一下，不往别的程序里打字。
    """
    fg = user32.GetForegroundWindow()
    if not fg:
        return None
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
    if pid.value == win.pid:
        return None
    name, own = _process_name(pid.value), _process_name(win.pid)
    return None if name.lower() == own.lower() else name


_placed: dict[int, tuple[int, int, int, int]] = {}  # 窗口上次摆好后实际停在哪（企业微信不一定接受指定的大小）


def prepare_window(win: Window, cfg: UIConfig) -> Rect:
    """把企业微信主窗口还原、摆到固定位置和大小、切到最前面。已经摆好、已经在最前面时什么都不用等。"""
    hwnd = win.hwnd
    target = (cfg.window_x, cfg.window_y, cfg.window_width, cfg.window_height)
    shown = False
    if not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, SW_SHOW)
        shown = True
    if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        shown = True
    current = _window_rect(hwnd)
    if shown or (current != target and current != _placed.get(hwnd)):
        user32.SetWindowPos(hwnd, 0, *target, SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.3)
        _placed[hwnd] = _window_rect(hwnd)
    if not _foreground(hwnd):
        raise UIError("没能把企业微信窗口切到最前面（屏幕可能锁定，或被别的窗口挡住），未发送")
    return Rect(*_window_rect(hwnd))


# ---------------- 截屏识字 ----------------


def screenshot(box: tuple[int, int, int, int] | None = None):
    from PIL import ImageGrab

    return ImageGrab.grab(bbox=box, all_screens=True)


def same_pixels(a, b) -> bool:
    """两张截图是不是一模一样（每个像素都相同）。"""
    return a.size == b.size and a.tobytes() == b.tobytes()


def differs(a, b) -> bool:
    """两张截图有没有看得出的差别。输入光标一闪一闪那样的小变化不算（不到万分之三的像素）。"""
    if a.size != b.size:
        return True
    from PIL import ImageChops

    diff = ImageChops.difference(a.convert("L"), b.convert("L")).point(lambda v: 255 if v > 32 else 0)
    return diff.histogram()[255] > a.size[0] * a.size[1] * 0.0003


def changed_box(a, b) -> tuple[int, int, int, int] | None:
    """两张同样大小的截图里，看得出变化的部分在图里的范围（左、上、右、下）；没变化返回 None。"""
    if a.size != b.size:
        return None
    from PIL import ImageChops

    diff = ImageChops.difference(a.convert("L"), b.convert("L")).point(lambda v: 255 if v > 32 else 0)
    return diff.getbbox()


def image_widths(limit: int, peak: int | None = None, step: float = IMAGE_STEP) -> list[int]:
    """找图片时要把原图缩到哪些宽度去比。

    peak 不给：从 40 像素起每次放大 step 倍的粗找。给了 peak：这个宽度前后各一步之内逐个像素细找。
    真机 12-07 东北证券：624×114 的截图在聊天里显示成 482 像素宽，只有 479~485 这几个宽度分数过得了门槛
    （差 3 个像素就掉到 0.85 以下），粗找挨着的两步 467（0.62）和 504（0.55）正好把它跨过去了。
    """
    if peak is not None:
        return [w for w in range(int(peak / step), min(limit, round(peak * step)) + 1) if w >= 40]
    out, width = [], 40
    while width <= limit:
        out.append(width)
        width = max(width + 1, round(width * step))
    return out


def _chat_blocks(rgb, screen) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    """聊天内容的上下沿，以及底色上整块的图片或气泡（左、上、宽、高）。"""
    import cv2
    import numpy as np

    # 图里的灰线可能和聊天底色灰度相同，量边用原色。
    background = tuple(int(np.bincount(c.ravel()).argmax()) for c in cv2.split(rgb[::4, ::4]))
    mask = cv2.bitwise_not(cv2.inRange(rgb, background, background))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((17, 17), np.uint8))  # 去掉字和水印
    # 真机 12-16：截图多带了群名下的分隔线和输入框上沿。暗线要横跨大半屏且伸到图外。
    height, width = screen.shape
    middle = screen[:, width // 2]
    span = (screen == middle[:, None]).sum(axis=1)
    lines = np.flatnonzero((middle < min(background)) & (span >= width * 0.75)
                           & (span > np.count_nonzero(mask, axis=1)))
    top = int(lines[0]) + 1 if lines.size and lines[0] < height * 0.1 else 0
    bottom = int(lines[-1]) if lines.size and lines[-1] >= height * 0.9 else height
    contours, _ = cv2.findContours(mask[top:bottom], cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    blocks = [(x, y + top, w, h) for x, y, w, h in map(cv2.boundingRect, contours) if w >= 40 and h >= CHAT_MIN_HEIGHT]
    return top, bottom, blocks


@dataclass(frozen=True)
class _BarThumbnail:
    x: int
    y: int
    width: int
    visible: int
    clipped: bool  # 上边紧贴卡片顶，工具栏可能挡住了图片上半截
    padding: int


def _bar_thumbnail(screen) -> _BarThumbnail | None:
    """先找引用卡片，再从卡片底色中量图片。宽图连同留白可能超过输入框的一半。"""
    import cv2
    import numpy as np

    # 真机 12-16 2 号机灰卡片露出 27 行，底下 12 行是留白。用留白取底色，两边各跳过 4 列避开竖条和圆角。
    background = np.bincount(screen.ravel()).argmax()
    mask = (screen != background).astype(np.uint8)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for x, y, w, h in map(cv2.boundingRect, contours):
        if w < 40 or w >= screen.shape[1] or h <= 4:
            continue
        card = screen[y:y + h, x + 4:x + w - 4]
        color = card[-1, card.shape[1] // 2]
        if color == background or not (card[-4:] == color).all():
            continue
        ink = (card != color).astype(np.uint8)
        left, top, width, height = cv2.boundingRect(ink)
        # 文字引用也是同样的卡片，几行零散的字不当成图片。
        if width >= 40 and cv2.countNonZero(ink) >= width * height * 0.6:
            return _BarThumbnail(x + 4 + left, y + top, width, height, top == 0, h - top - height)
    return None


def _bar_score(source, screen, thumb: _BarThumbnail) -> float:
    """只在量到的缩略图框里核对。完整可见时按框的比例居中裁，贴顶时按被遮挡的高度取原图下段。"""
    import cv2
    import numpy as np

    x, y, w, h = thumb.x, thumb.y, thumb.width, thumb.visible
    if h < BAR_MIN_TAIL:
        log.info("引用：缩略图 %d×%d，露出太少，相似度 0.00", w, h)
        return 0.0
    sh, sw = source.shape
    natural = round(w * sh / sw)
    # 12-18 只有 1 张可核对原图的竖图（1206×2622）。露出 45×15、下方留白 12，
    # 按原比例缩到 45×98 取底部得 0.00，压成 45×60 再取底部得 0.999。
    # 因此仅在宽度接近留白的 45/12 = 3.75 倍时，按 60/45 = 4/3 限高。
    # 这是单样本推断，其他缩放比例只做了合成图测试。
    min_width = abs(w - 3.75 * thumb.padding) <= max(1, w * 0.03)
    full_height = min(natural, round(w * 4 / 3)) if min_width else natural
    part = "整张"
    if abs(natural - h) <= max(1, h * 0.03) or h == full_height:
        template = cv2.resize(source, (w, h), interpolation=cv2.INTER_AREA)
    elif thumb.clipped and full_height > h:
        # 先缩再取最后 h 行，保留原有等比缩放的亚像素边界，避免白底细字错开一行。
        part = f"缩到 {w}×{full_height} 的底部 {h} 行"
        template = _image_tail(source, w, full_height, h)
    else:
        # 上方有留白，量到的是完整框。只比居中的等比裁剪，不在原图里滑动找相似小块。
        cw, ch = min(sw, round(sh * w / h)), min(sh, round(sw * h / w))
        if min(cw, ch) < 2:
            return 0.0
        left, top = (sw - cw) // 2, (sh - ch) // 2
        part = f"正中 ({left},{top}) {cw}×{ch}"
        template = cv2.resize(source[top:top + ch, left:left + cw], (w, h), interpolation=cv2.INTER_AREA)
    # 两侧和下沿有描边，不能让描边贡献分数。
    patch = screen[y:y + h - 1, x + 1:x + w - 1]
    template = template[:-1, 1:-1]
    score = 0.0
    if min(np.std(template), np.std(patch)) > IMAGE_FLAT:
        score = max(0.0, float(cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)[0, 0]))
    log.info("引用：原图 %d×%d，取%s，比缩略图 %d×%d，相似度 %.3f", sw, sh, part, w, h, score)
    return score


def _image_tail(source, width: int, height: int, shown: int):
    """只需下沿时，避免把极窄长的错图放大成数十万行。正常缩小的图保留整张缩放的取整方式。"""
    import cv2

    if height > source.shape[0] and shown < height:
        rows = max(1, round(shown * source.shape[0] / height))
        return cv2.resize(source[-rows:], (width, shown), interpolation=cv2.INTER_AREA)
    return cv2.resize(source, (width, height), interpolation=cv2.INTER_AREA)[-shown:]


def panel_left(frame) -> int | None:
    """聊天区（frame 是识字范围的截图）右边群成员栏的分界线在第几列（相对截图左边）；没认出返回 None。

    真机 12-09（两台、9 个群一样）：聊天区和成员栏底色一样（245,247,250），中间只隔一条 1~2 像素宽的灰线
    （229,232,234），从群名下面那行一直到窗口底；线右边先是十几到二十几列纯底色，再是成员头像和名字。
    识字范围原来一直伸到窗口右边：自己发的消息靠右，和成员栏里同一高度的「网易数帆 >」被拼成一行，
    右键落到了两者中间的空白处。认法：右半边里找一到三列「从上到下几乎都是同一个、比右边暗 8 以上的灰」，
    右边紧跟 PANEL_GAP 列从上到下纯底色。滚动条那几列颜色随滑块变，不会被当成线。
    """
    try:
        import numpy as np

        gray = np.asarray(frame.convert("L"), dtype=np.int16)[::2]  # 隔一行取一行，够用也快
    except Exception:  # noqa: BLE001  测试里的假截图等：当没有成员栏
        return None
    if gray.ndim != 2 or gray.shape[0] < 20 or gray.shape[1] < 100:
        return None
    start = int(gray.shape[1] * PANEL_FROM)
    part = gray[:, start:]
    med = np.median(part, axis=0)
    steady = (np.abs(part - med) <= 3).mean(axis=0)
    for i in range(1, len(med) - PANEL_GAP - 3):
        for width in (1, 2, 3):
            line, after = slice(i, i + width), slice(i + width, i + width + PANEL_GAP)
            if ((steady[line] >= 0.9).all() and (med[line] <= med[i + width] - 8).all()
                    and (steady[after] >= 0.93).all() and np.ptp(med[after]) <= 2
                    and (med[i - 1] >= med[i] + 8 or steady[i - 1] < 0.9)):
                return start + i
    return None


def _letter_count(text: str) -> int:
    """汉字、字母、数字有几个（标点不算）。"""
    return sum(c.isalnum() for c in text)


_STRAY = re.compile(r"(?<=[\u4e00-\u9fff])l(?=[\u4e00-\u9fff])")  # 汉字的一竖多认成的 I / l / 1（_same_glyphs 处理过，都是 l）
_FACE = re.compile(r"\[[^\[\]\s]{1,6}\]")  # 存档里的表情写成「[微笑]」，聊天里显示的是图


def _drop_names(text: str, names: list[str]) -> str:
    """去掉「@名字」，只留说的话（用在 message_text 处理过的字上）。names：原话里 @ 的名字，不带 @，长的在前。

    群里好多条都以「@BI-小易-紧急热线」开头：带着名字比，前 12 个字有 11 个一样，旁边随便哪条都对得上。
    名字里的 I、l、1 不分（真机 12-16~12-18 客服电脑1：7 条里的「BI」都认成了「B1」）；
    开头的名字识字认错一两个字、或者名字没露全就被截断了，也认得出来。"""
    for name in names:
        want = _same_glyphs("@" + name)
        while (at := _same_glyphs(text).find(want)) >= 0:
            text = text[:at] + text[at + len(want):]
    if text.startswith("@"):
        seen = text.rstrip(".…。·")
        for name in names:
            if len(seen) > 1 and ("@" + name).startswith(seen):
                return ""
            n = len(name) + 1
            if len(text) >= n and SequenceMatcher(None, text[:n], "@" + name).ratio() >= 0.8:
                return text[n:]
    return text


def _quote_line_kind(box, frame, line: OcrLine, own: bool = False) -> str | None:
    """对方原话不能是右对齐的长气泡、蓝底正文、引用竖线旁的字或灰色小字。只检查候选行。
    own：找的是这个号自己发的，只看是不是引用竖线旁的字、灰色小字（自己的回复里也会引用自己说过的话）。"""
    left, top = box[:2]
    x, y = line.x0 - left, line.y0 - top
    end, bottom = line.x1 - left, line.y1 - top
    if not own and x > box[2] - line.x1 and end >= 0.9 * (box[2] - left):
        return "我方气泡"
    if not hasattr(frame, "convert") or end <= x or bottom <= y:
        return None
    import numpy as np

    patch = np.asarray(frame.crop((x, y, end, bottom)).convert("RGB"), dtype=np.int16)
    r, g, b = np.moveaxis(patch, 2, 0)
    # 只认成片的亮蓝底。左侧正文中的链接、@ 和蓝灰色选区（蓝通道约 235）都不算。
    if not own and ((b - r >= 28) & (g - r >= 10) & (b >= 240) & (r >= 120)).mean() > 0.4:
        return "我方气泡"
    # 引用块的浅灰竖线比左右底色约暗 20，宽度、距文字的距离都按识字行高取。
    height = bottom - y
    if x > 0:
        strip = np.asarray(frame.crop((max(0, x - 2 * height), y, x, bottom)).convert("L"), dtype=np.int16)
        gap = max(1, round(height * 0.25))
        if strip.shape[1] > 2 * gap:
            before, mid, after = strip[:, :-2 * gap], strip[:, gap:-gap], strip[:, 2 * gap:]
            # 两边必须在同一气泡底色上，不能把会话列表和聊天区之间的整屏分隔线认成引用竖线。
            bar = ((mid >= 100) & (mid < 222) & (before - mid >= 10) & (np.abs(before - after) <= 2))
            if bar.mean(axis=0).max() >= 0.8:
                return "引用块"
    # 竖线被截掉时再看字色。正文有深色笔画，引用块和昵称只有灰字。
    if (r.min() >= 75 and g.min() >= 75 and b.min() >= 75
            and ((np.ptp(patch, axis=2) < 30) & (g < 180)).mean() >= 0.02):
        return "引用块或昵称的灰字"
    return None


def _without_faces(text: str) -> str:
    """去掉存档里的表情码；「[图片]」「[文件]」这类占位和「[163683]」这样的编号不是表情，留着。"""
    return _FACE.sub(lambda m: m[0] if m[0][1:-1] in NOT_FACES or m[0][1:-1].isdigit() else "", text)


def beside_face(box, frame, location) -> bool:
    """location 这几行字里面或紧挨着的左右，有没有表情图：一小块几乎全是黄、红这类暖色。

    只数暖色像素分不开：字的边上有红黄色的描边（ClearType），字多了比一张表情还多（真机 12-23：表情 208~251 个，
    十来个字的普通话也有 193 个）。看 8×8 的一小块里暖色占几成：表情 0.95 以上，普通字最多 0.67，橙色的公司名 0.70。"""
    import numpy as np

    left, top, right, bottom = (v - box[i % 2] for i, v in enumerate(location))
    area = (max(0, left - FACE_SIZE), max(0, top - 4), min(frame.size[0], right + FACE_SIZE), min(frame.size[1], bottom + 4))
    patch = np.asarray(frame.crop(area).convert("RGB"), dtype=np.int16)
    if min(patch.shape[:2]) < FACE_BLOCK:
        return False
    warm = (patch[..., 0] - patch[..., 2] >= 60) & (patch[..., 0] >= 150)
    total = np.pad(warm.astype(np.int32).cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    n = FACE_BLOCK
    blocks = total[n:, n:] - total[:-n, n:] - total[n:, :-n] + total[:-n, :-n]
    return bool(blocks.max() >= FACE_SOLID * n * n)


def spot_still(box, a, b, location) -> bool:
    """box 这块的两张截图里，要点的那条消息（屏幕坐标 location）连同上下左右 SPOT_MARGIN 像素是不是一模一样。
    往上挤了一条、往下滚了一点，这一块都会变；只有别处变了才算这条没动。"""
    if a.size != b.size:
        return False
    width, height = a.size
    area = (max(0, location[0] - box[0] - SPOT_MARGIN), max(0, location[1] - box[1] - SPOT_MARGIN),
            min(width, location[2] - box[0] + SPOT_MARGIN), min(height, location[3] - box[1] + SPOT_MARGIN))
    if area[2] <= area[0] or area[3] <= area[1]:
        return False
    return same_pixels(a.crop(area), b.crop(area))


def spot_marked(box, before, after, location) -> bool:
    """右键过的那条消息会一直选中着、蒙上一层蓝：要引用的那条（屏幕坐标 location）变蓝的地方够不够多。

    真机 12-22 拿 60 次引用的截图量过：引对的那条变蓝 0.41 以上，引错的都是 0，同一屏别的行最多 0.08。"""
    if before.size != after.size:
        return False
    import numpy as np

    area = (max(0, location[0] - box[0]), max(0, location[1] - box[1]),
            min(before.size[0], location[2] - box[0]), min(before.size[1], location[3] - box[1]))
    if area[2] <= area[0] or area[3] <= area[1]:
        return False

    def blue(image):
        rgb = np.asarray(image.crop(area).convert("RGB"), dtype=np.int16)
        return rgb[:, :, 2] - rgb[:, :, 0]

    return bool((blue(after) - blue(before) >= 30).mean() >= SPOT_MARKED)


def spot_held(box, before, after, location) -> bool:
    """点「引用」前后，那张图还在不在原来的位置：聊天往上挤了一条、滚了一点都不算。

    右键过的图蒙着一层蓝，只有蓝色通道是整张均匀地变（真机 12-22：没挪动时归一化相关 7 张里 6 张 ≥0.98），
    灰度不是（0.59~0.996），所以只比蓝色通道。"""
    if before.size != after.size:
        return False
    import cv2
    import numpy as np

    width, height = before.size
    x0, y0 = max(0, location[0] - box[0]), max(0, location[1] - box[1])
    x1, y1 = min(width, location[2] - box[0]), min(height, location[3] - box[1])
    if x1 - x0 < 6 or y1 - y0 < 6:
        return False
    old, new = (np.asarray(image.convert("RGB").getchannel("B")) for image in (before, after))
    # 选中后图的外沿会多一圈一两像素的蓝框，小图上占比大（真机 12-22：240×48 的图因此只有 0.76），四边各让开 2 像素
    x0, y0, x1, y1 = x0 + 2, y0 + 2, x1 - 2, y1 - 2
    piece = old[y0:y1, x0:x1]
    if min(piece.shape) < 2 or np.std(piece) <= IMAGE_FLAT:
        return False
    ax, ay = max(0, x0 - HELD_SLACK), max(0, y0 - HELD_SLACK)
    scores = cv2.matchTemplate(new[ay:min(height, y1 + HELD_SLACK), ax:min(width, x1 + HELD_SLACK)], piece,
                               cv2.TM_CCOEFF_NORMED)
    _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
    return score >= HELD_SCORE and abs(ax + dx - x0) <= 1 and abs(ay + dy - y0) <= 1


def same_picture(source, shown) -> tuple[float, int]:
    """聊天里露出来的这块（shown，灰度）是不是原图（source，灰度）：一格一格比，返回（对上的格子占多少，比了几格）。

    找图时整张只比一个分数，两张像的截图分数都很高。这里引用条看不到缩略图、没有第二遍可以核对，要分得更细。
    两边都切格去对方里找，取低的那个：原图大片空白、聊天里那张却写满了字的也要拦下。
    只露出上半截或下半截时，两头各按原比例对一次，取像的那头。
    只差一行小字、一个数字的分不出来（聊天里字只有几像素高），那种由工作台先判断、不让真引用（quotes.has_twin）。"""
    import cv2
    import numpy as np

    h, w = shown.shape
    full = round(w * source.shape[0] / source.shape[1])
    if h > full + CHAT_SLOP or h * 3 < full:
        return 0.0, 0
    if max(w, full) < SAME_MIN_SIDE and w < source.shape[1] * 0.9:
        return 0.0, 0
    whole = cv2.resize(source, (w, h if abs(full - h) <= CHAT_SLOP else full), interpolation=cv2.INTER_AREA)
    soft = lambda image: cv2.GaussianBlur(image, (3, 3), 0)  # noqa: E731  缩放的办法不一样，细字的边差一点，先抹平
    shown = soft(shown)

    def matched(cells, other) -> tuple[float, int]:
        good = total = 0
        for y in range(2, h - SAME_CELL // 2, SAME_CELL):
            for x in range(2, w - SAME_CELL // 2, SAME_CELL):
                cell = cells[y:min(h - 2, y + SAME_CELL), x:min(w - 2, x + SAME_CELL)]
                if np.std(cell) < SAME_CELL_FLAT:
                    continue
                around = other[max(0, y - SAME_CELL_SLACK):y + cell.shape[0] + SAME_CELL_SLACK,
                               max(0, x - SAME_CELL_SLACK):x + cell.shape[1] + SAME_CELL_SLACK]
                total += 1
                good += float(cv2.matchTemplate(around, cell, cv2.TM_CCOEFF_NORMED).max()) >= SAME_CELL_SCORE
        return (good / total, total) if total else (0.0, 0)

    parts = [whole] if whole.shape[0] == h else [whole[:h], whole[-h:]]
    return max(min(matched(part, shown), matched(shown, part)) for part in map(soft, parts))


def blank_bar(now, base) -> bool:
    """输入框里新出来一条空的引用条：连着几行（真机 12-22 是 8 行）新变成浅灰底（247 上下），上面没有字。

    只看灰条自己那几列：右边群成员栏、单聊侧边栏的字正好在同一高度时，不能当成条里的字（真机 12-22 两次客户会话）。
    灰条上面紧挨着的得是白的，不然是图片缩略图的下半截。"""
    if now.size != base.size:
        return False
    import numpy as np

    grey, was = (np.asarray(image.convert("L"), dtype=np.int16) for image in (now, base))
    fresh = (grey >= 243) & (grey <= 251) & ~((was >= 243) & (was <= 251))
    start = None
    for y, grown in enumerate([*(fresh.mean(axis=1) > BLANK_WIDTH), False]):
        if grown and start is None:
            start = y
        elif not grown and start is not None:
            columns = fresh[start:start + 2].all(axis=0)  # 最上面两行是留白，有字的条里这两行也没有字：这就是灰条占的那几列
            span = np.flatnonzero(columns)
            # 灰条得连成一片：中间断开的那几列是缩略图（真机 12-22 一条 27 行高的图片引用条）
            if (BLANK_ROWS[0] <= y - start <= BLANK_ROWS[1] and start >= 2 and span.size
                    and span.size >= (span[-1] - span[0] + 1) * 0.97
                    and (grey[start:y, columns] < 200).mean() < 0.002
                    and (grey[start - 2:start, columns] >= 252).mean() > 0.95):
                return True
            start = None
    return False


def surely_same(seen: str, content: str) -> bool:
    """聊天里认出的 seen 就是原话 content：引用条看不到原话、只能靠它核对时用，比找消息时严。

    只比汉字、字母、数字；夹在两个汉字中间的单个 I/l/1 两边都去掉（真机 12-22：「引用」认成「引1用」）；
    不超过 BLANK_EXACT 个字的一字不差（I/l/1 不分）；更长的开头要像、数字一个不差、
    总共差不到一成。长消息只比开头那段（quote_target）。"""
    def letters(text: str) -> str:
        plain = _same_glyphs("".join(c for c in drop_at_alias(message_text(_FACE.sub("", text))) if c.isalnum()))
        return _STRAY.sub("", plain)

    whole = letters(content)
    want, got = letters(quote_target(content)), letters(seen)
    if not want:
        return False
    if len(whole) > len(want):
        got = got[:len(want)]
    if len(want) <= BLANK_EXACT:
        return got == want
    digits = lambda t: re.sub(r"\D", "", t.replace("o", "0").replace("l", "1"))  # noqa: E731
    return (SequenceMatcher(None, got[:8], want[:8]).ratio() >= 0.85 and digits(got) == digits(want)
            and SequenceMatcher(None, got, want).ratio() >= 0.92)


class Ocr:
    """离线识字（RapidOCR，不联网）。模型在发送程序启动时加载好（约 1~2 秒），不占第一条消息的时间。"""

    def __init__(self, threads: int = 0):
        self._engine = None
        self._kwargs: dict = {}
        self.threads = threads  # 识字用几个线程，0 = 用识字组件的默认值（全部核心）
        self.spent = 0.0  # 累计识字用时（秒），用于分步计时
        self.fallbacks = 0  # 用了几次“放大后再认一遍”的慢办法
        self._readable: frozenset[str] | None = None

    def _load(self):
        if self._engine is None:
            import inspect

            from rapidocr_onnxruntime import RapidOCR

            # 默认每个核心开一个线程。大小核的 CPU 上这样反而慢：真机 16 核，默认 16 线程识一次 1 秒多，
            # 4 个线程 0.38 秒，6 个线程 0.31 秒
            self._engine = RapidOCR(intra_op_num_threads=self.threads) if self.threads > 0 else RapidOCR()
            # 屏幕上的字都是正的，不需要“判断文字是否倒置”这一步
            if "use_cls" in inspect.signature(self._engine.__call__).parameters:
                self._kwargs = {"use_cls": False}
        return self._engine

    def readable(self) -> frozenset[str] | None:
        """识字模型的字表：不在里面的字再清楚也认不对。模型没带字表就不知道，返回 None。"""
        if self._readable is None:
            rec = getattr(self._load(), "text_rec", None)
            self._readable = frozenset(getattr(getattr(rec, "postprocess_op", None), "character", None) or ())
        return self._readable or None

    def warm(self) -> None:
        """提前加载模型并空跑一次，第一条消息就不用等。"""
        import numpy as np

        self._load()(np.full((96, 320, 3), 255, dtype=np.uint8), **self._kwargs)

    def read(self, box: tuple[int, int, int, int], image=None,
             like: tuple[int, int] | None = None) -> list[OcrLine]:
        """认出屏幕上一块区域里的文字。image 是这块区域已经截好的图，没给就现截。

        like 是另一块区域（搜索结果区）的宽高。识字组件找字之前，会把窄的图放大到短边 736 像素：
        聊天标题那样的窄条会被放大好几倍，一次要 1 秒左右，是整个发送过程里最慢的一步，而且没有必要——
        标题和搜索结果在同一个窗口里，字一样大。给了 like，就按搜索结果区会被放大的倍数来处理这张图。
        """
        import numpy as np

        engine = self._load()
        img = image if image is not None else screenshot(box)
        started = time.monotonic()
        det = getattr(engine, "text_det", None)
        default = getattr(det, "limit_side_len", None)
        tuned = False
        if (like and min(like) > 0 and isinstance(default, (int, float))
                and getattr(det, "limit_type", None) == "min"):
            ratio = max(1.0, default / min(like))
            want = int(round(min(img.size) * ratio))
            if 32 <= want < default:
                det.limit_side_len, tuned = want, True
        try:
            result, _ = engine(np.array(img.convert("RGB")), **self._kwargs)
        finally:
            if tuned:
                det.limit_side_len = default
        self.spent += time.monotonic() - started
        lines = []
        for points, text, _score in result or []:
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            lines.append(OcrLine(text, box[0] + int(min(xs)), box[1] + int(min(ys)),
                                 box[0] + int(max(xs)), box[1] + int(max(ys))))
        return lines


def save_screen(tag: str, process_name: str = "WXWork.exe", box: tuple[int, int, int, int] | None = None) -> str | None:
    """失败时留一张截图在 logs/screens，方便排查。只保存在这台电脑上，保留最近 50 张。box：只截这一块。

    企业微信弹着登录 / 扫码验证窗口时不截：画面上是二维码，等于登录凭据，不能留在磁盘上（12-07 客服电脑1 留下过三张）。
    """
    try:
        if login_window(process_name):
            log.info("企业微信弹着登录 / 扫码验证窗口，画面上有二维码，不留截图")
            return None
        folder = LOG_DIR / "screens"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now():%Y%m%d-%H%M%S}-{tag}.png"
        (screenshot(box) if box is not None else screenshot()).save(path)
        for old in sorted(folder.glob("*.png"))[:-50]:
            old.unlink(missing_ok=True)
        return str(path)
    except Exception:  # noqa: BLE001
        log.exception("保存截图失败")
        return None


_later_shots = None  # 排查截图的后台存盘队列（第一次用时建）
LATER_SHOTS_MAX = 4  # 后台最多积几张没存完的排查截图；再多就不存这张（不让排查拖慢发送、也不多占内存）


def save_screen_later(tag: str, process_name: str = "WXWork.exe") -> None:
    """排查用的截图（quote_debug）：当场截下整屏，交给后台线程用快的压缩存盘，发送不用等它存完。

    真机 12-18：三台都开着 quote_debug，每条引用存 4 张以上整屏截图，原来当场按默认压缩存，每张要几百毫秒。
    和 save_screen 一样：弹着登录 / 扫码验证窗口时不截；只留最近 50 张。"""
    global _later_shots
    try:
        if login_window(process_name):
            log.info("企业微信弹着登录 / 扫码验证窗口，画面上有二维码，不留截图")
            return
        if _later_shots is None:
            import queue
            import threading

            _later_shots = queue.Queue(maxsize=LATER_SHOTS_MAX)
            threading.Thread(target=_store_shots, args=(_later_shots,), name="排查截图存盘", daemon=True).start()
        path = LOG_DIR / "screens" / f"{datetime.now():%Y%m%d-%H%M%S}-{tag}.png"
        _later_shots.put_nowait((path, screenshot()))
    except Exception:  # noqa: BLE001  队列满或截图失败：这张排查截图不要了，照常发送
        log.info("排查截图「%s」没存（后台还在存前几张或截图失败）", tag)


def _store_shots(shots) -> None:
    while True:
        path, image = shots.get()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            image.save(path, compress_level=1)
            for old in sorted(path.parent.glob("*.png"))[:-50]:
                old.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            log.exception("保存排查截图失败")


def _plain(text: str) -> str:
    """比较输入框内容时用：统一换行，去掉看不见的字符（见 INVISIBLE）和首尾空白。"""
    return INVISIBLE.sub("", text.replace("\u200b", "").replace("\r\n", "\n").replace("\r", "\n")).strip()


def _same_text(a: str, b: str) -> bool:
    return _plain(a) == _plain(b)


# ---------------- 发送 ----------------


def truncated_name(texts: list[str], name: str) -> str | None:
    """搜索结果里有没有一行是群名的开头一截（窗口太窄时企业微信用省略号截断长群名）。

    只用来把失败原因说清楚：截断的结果不能确认是哪个群，不会去点。
    """
    for text in texts:
        head = text.strip()
        if shown := group_row(head):  # 后面跟着人数、标签、时间的只看名字那段
            head = shown
        head = head.rstrip(".…·。 ")
        if head != name and len(head) >= max(4, len(name) // 2) and name.startswith(head):
            return text.strip()
    return None


class WeComDriver:
    _title_left: float | None = None  # 这次打开聊天后按已核对的标题量到的左边界，不改校准值
    _layout_warning = ""  # 最近一次量到的偏差，供心跳报告

    def __init__(self, cfg: UIConfig, clipboard=None):
        set_dpi_aware()
        import pyautogui

        from wecom_agent.clipboard import Clipboard

        pyautogui.FAILSAFE = True  # 紧急停止：把鼠标甩到屏幕任意一个角
        # 每次点击、按键后的停顿。等界面反应靠下面各步“等到就绪再继续”，不靠这个停顿
        pyautogui.PAUSE = 0.02
        self.gui = pyautogui
        self.cfg = cfg
        self.full_speed = keep_full_speed()
        self.ocr = Ocr(cfg.ocr_threads)
        self.clip = clipboard or Clipboard()
        self._reset()

    def _reset(self) -> None:
        self._single = False
        self._result_texts: list[str] = []
        self._result_lines: list[OcrLine] = []
        self._in_popup = False  # 这次的搜索结果是不是在搜索下拉面板里找的
        self._truncated_hit = False  # 这次认的搜索结果是不是群名显示不全、按开头一截认的
        self._cut_unseen = False  # 按开头一截认的、却一个省略号都没认出来
        self._contact_shown: list[str] = []  # 单聊：好友在企业微信里还可能显示成的名字（备注加备注的企业，工作台给的）
        # 搜群名没有同名结果、只搜到一个显示名不一样的群（多半是这个号给群设了备注）时：(那一行, 显示名)
        self._remark: tuple[OcrLine, str] | None = None
        self._aliases: dict[str, str] = {}  # 这次发送里，群名 -> 核对过的备注名（聊天标题显示的是备注）
        self._recent: list[str] = []  # 工作台记的这个群最近几条文字消息（按备注打开时用来核对是不是这个群）
        self._search_moved = True  # 输入群名后搜索区有没有过变化
        self._recall_seen: list[OcrLine] = []  # 找消息（撤回、引用）时最后一屏识别到的文字（没找到时写进日志）
        self._pages_seen: list[str] = []  # 找消息时每一屏从哪条到哪条（没找到时写进日志，看翻屏有没有漏）
        self._image_best: float | None = None  # 找图片时这一屏最像的那块有多像（找的不是图片时为 None）
        # 各个聊天上次找消息后停在往上多少格（发送程序启动后还没找过的聊天按最远算），下次只要往下滚这么多就回到最新消息
        self._left_up: dict[tuple[str, bool], int] = {}
        self._pressed = False
        self._ever_pressed = False  # 这次发送有没有按过发送键（没按过 = 肯定什么都没发出去）
        self._win: Window | None = None  # 上次找到的企业微信主窗口
        self._header_seen: tuple[str, object] | None = None  # (群名, 已经识字核对过的标题截图)
        self._title_left = None
        self._layout_warning = ""
        self._marks: list[tuple[str, float]] = []  # 分步计时
        self._notes: list[str] = []
        self._warnings: list[str] = []  # 发出去了、但有没做到的（如没 @ 上），回报给工作台
        self._at_keys: str | None = None  # 打 @ 用哪种按键能弹出成员列表：unicode / shift2（第一次试出来后记住）
        self._at_space: bool | None = None  # 企业微信 @ 完一个人后会不会自己在名字后面加空格（第一次看出来后记住）
        self._at_classes: set[str] = set(AT_LIST_CLASSES)  # @ 成员列表的窗口类名（打 @ 时认到的也记下）
        self._quote_mode: str | None = None  # 这次的引用怎么发的：native 点了「引用」/ text 在开头写明引用的话
        # 引用放进输入框后：(输入框那块区域, 点「引用」前那块区域的样子)，没发出时用来把引用去掉
        self._quote_area: tuple[tuple[int, int, int, int], object] | None = None
        self._quote_at: str | None = None  # 点「引用」后企业微信在输入框里自动加的「@名字」里的名字
        self._quote_nearby: list[str] = []  # 右键前那一屏里，要引用的那条以外的各行字（只露几个字时核对用）

    # ---- 状态 ----

    def status(self) -> tuple[bool, str]:
        if not self.cfg.calibrated:
            return False, "发送程序还没有校准，请在发送电脑上运行 2-calibrate.bat"
        if desktop_locked():
            return False, "发送电脑的屏幕已锁定，无法操作企业微信（请设置为不锁屏）"
        win, detail = find_main_window(self.cfg)
        if win is None:
            return False, detail
        if win.visible and not user32.IsIconic(win.hwnd):
            # 置顶的窗口发送时也会盖在企业微信上面，提前报出来，工作台就不会把消息派给这台
            points = self._key_points(Rect(*_window_rect(win.hwnd)))
            who = cover_at(win, points, topmost_only=True)
            if self._dismiss_prompt(who):
                time.sleep(COVER_RECHECK)
                who = cover_at(win, points, topmost_only=True)
            if who:
                return False, cover_message(who)
        return True, f"{detail}；{self._layout_warning}" if self._layout_warning else detail

    @staticmethod
    def _dismiss_prompt(who: str | None) -> bool:
        """挡住企业微信的是 Windows 防火墙的询问窗口就把它关掉；关掉了返回 True，调用方再看一次。"""
        if not who or who.lower() != FIREWALL_PROMPT_EXE[:-4]:
            return False
        if closed := close_firewall_prompts():
            log.info("Windows 防火墙弹出「是否允许访问此应用」的询问，挡住了企业微信，已关掉 %d 个（没改防火墙设置）", closed)
        return bool(closed)

    # ---- 分步计时 ----

    def _mark(self, label: str) -> None:
        self._marks.append((label, time.monotonic()))

    def timing(self) -> str:
        """这次发送每一步用了多久，写进日志，方便看时间花在哪。"""
        if len(self._marks) < 2:
            return ""
        steps = [f"{label} {t - self._marks[i][1]:.2f}" for i, (label, t) in enumerate(self._marks[1:])]
        total = self._marks[-1][1] - self._marks[0][1]
        extra = f"；其中识字 {self.ocr.spent:.2f}" if getattr(self.ocr, "spent", 0) else ""
        notes = f"；{'、'.join(self._notes)}" if self._notes else ""
        return f"共 {total:.2f} 秒：{'｜'.join(steps)}{extra}{notes}"

    # ---- 基本操作 ----

    def _keys(self, combo: str) -> None:
        if login_window(self.cfg.process_name):
            # 12-04 真机：验证窗口弹出来时按了 Esc，企业微信随即退出了登录。弹着这个窗口一个键都不按
            raise NeedsScan(f"{NEEDS_SCAN}，未发送")
        keys = [k.strip().lower() for k in combo.split("+") if k.strip()]
        if len(keys) == 1:
            self.gui.press(keys[0])
        else:
            self.gui.hotkey(*keys)

    def _grab(self, *boxes: tuple[int, int, int, int]) -> list:
        """同一时刻截下屏幕上的几块区域（只截一次屏）。"""
        left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
        full = screenshot((left, top, max(b[2] for b in boxes), max(b[3] for b in boxes)))
        return [full.crop((b[0] - left, b[1] - top, b[2] - left, b[3] - top)) for b in boxes]

    def _wait_changed(self, box, before, timeout: float) -> bool:
        """等屏幕上这块区域和 before 相比有了变化。最多等 timeout 秒。"""
        deadline = time.monotonic() + timeout
        while True:
            time.sleep(0.05)
            if differs(self._grab(box)[0], before):
                return True
            if time.monotonic() >= deadline:
                return False

    def _wait_still(self, box, timeout: float, gap: float = 0.3) -> bool:
        """等屏幕上这块区域不再变化（隔 gap 秒截两次一样）。最多等 timeout 秒；一直在变返回 False。"""
        deadline = time.monotonic() + timeout
        last = self._grab(box)[0]
        while True:
            time.sleep(gap)
            frame = self._grab(box)[0]
            if not differs(frame, last):
                return True
            if time.monotonic() >= deadline:
                return False
            last = frame

    def _paste(self, text: str) -> None:
        self.clip.set_text(text)
        time.sleep(PASTE_SETTLE)
        self._keys("ctrl+v")

    def _read_input(self, x: int | None = None, y: int | None = None) -> str | None:
        """全选复制输入框里的内容。返回文字；空输入框返回 ""；里面有图片、文件等时返回 None。

        x, y 给出时先点一下输入框；输入框里已有图片或文件时不要点，以免点开预览。
        """
        self.clip.set_text(CLIP_SENTINEL)
        if x is not None:
            self.gui.click(x, y)
        self._keys("ctrl+a")
        self._keys("ctrl+c")
        # 输入框是空的时候剪贴板不会变，只能等满这段时间才能下结论；有内容时一复制出来就返回
        deadline = time.monotonic() + 0.25
        while True:
            time.sleep(0.03)
            if self.clip.get_text() != CLIP_SENTINEL:
                time.sleep(0.03)  # 等它把剪贴板写完整再读
                return self.clip.get_text()
            if time.monotonic() >= deadline:
                return ""

    def _clear_input(self, x: int, y: int) -> None:
        self.gui.click(x, y)
        self._keys("ctrl+a")
        self._keys("delete")

    def _copied_by_wecom(self) -> bool:
        """剪贴板里现在的内容是不是企业微信自己放进去的。"""
        try:
            pid = self.clip.owner_pid()
            if not pid:
                return False
            import psutil

            return psutil.Process(pid).name().lower() == self.cfg.process_name.lower()
        except Exception:  # noqa: BLE001  查不出来就当作不是，走慢一点的核对办法
            return False

    def _paste_and_check(self, expect: str | None, slow_wait: float,
                         x: int | None = None, y: int | None = None) -> bool:
        """把剪贴板里的内容粘贴进输入框，并核对确实进去了。expect 是要发的文字；图片、文件传 None。

        粘贴后紧接着按全选、复制。这三个按键企业微信是按顺序处理的，所以一看到企业微信往剪贴板里
        写了东西，就知道粘贴已经做完，不用固定等一段时间；它复制出来的就是输入框里现在的全部内容，
        和要发的文字一样才算通过（图片、文件：复制出了东西就说明输入框里有东西）。
        认不出是不是企业微信写的剪贴板时，退回原来的办法：等够时间，再用占位文字读一遍输入框。
        """
        self._check_focus()  # 不往别的程序里粘贴（回复内容会出现在别人的聊天框里）
        seq = self.clip.sequence()
        started = time.monotonic()
        self._keys("ctrl+v")
        while self.clip.sequence() == seq and time.monotonic() - started < 1.0:
            self._keys("ctrl+a")
            self._keys("ctrl+c")
            # 大图片粘贴得慢：这一轮没复制出东西就再全选、复制一轮
            waited = time.monotonic()
            while self.clip.sequence() == seq and time.monotonic() - waited < 0.2:
                time.sleep(0.02)
        if self.clip.sequence() != seq and self._copied_by_wecom():
            if expect is None or self._input_is(self.clip.get_text() or "", expect):
                return True
        if "输入框核对用了慢办法" not in self._notes:
            self._notes.append("输入框核对用了慢办法")
        left = slow_wait - (time.monotonic() - started)
        if left > 0:
            time.sleep(left)
        got = self._read_input(x, y)
        return got != "" if expect is None else self._input_is(got or "", expect)

    def _input_is(self, got: str, expect: str) -> bool:
        """输入框里复制出来的和要发的一样。引用了消息时，复制出来的前面可能带着被引用的话，以回复结尾也算。"""
        if _same_text(got, expect):
            return True
        tail = _plain(expect)
        return self._quote_area is not None and bool(tail) and _plain(got).endswith(tail)

    def _wait_sent(self, x: int | None, y: int | None, pane, before, empty=None,
                   quoted: str | None = None, reply: str | None = None) -> bool:
        """按发送键后核对输入框清空了（说明消息发出去了）。

        先等聊天区的画面有变化——企业微信对发送键有反应了（最多等 1 秒），再读输入框；
        还没清空就隔一会儿再读，总共最多约 3 秒。

        empty：(输入框那块, 填回复前空输入框的截图)。输入框是空的时候按 ctrl+c，企业微信会复制聊天里选中的字
        （真机 12-03：右键「引用」过的那条消息一直选中着），复制出了字也不一定是输入框里的；
        这时输入框那块和空的时候一模一样，就算已经清空了。
        quoted、reply：点了「引用」发的，被引用那条的原话和回复。复制出来的就是被引用那条、里面没有回复，
        也算已经清空了：真机 12-16 平台-小帆两条引用回复（东呈 0.9.24、中粮 0.9.26）其实已经发进群里，
        输入框那块却和填回复前对不上（中粮那次企业微信窗口中途从 1280 宽变成约 1016 宽），判成没发出，
        同事重新发送，群里出现两条一样的。
        """
        self._wait_changed(pane, before, 1.0)
        time.sleep(0.1)
        deadline = time.monotonic() + 2.0
        while True:
            text = self._read_input(x, y)
            if reply is not None and self._cancel_too_long():
                # 框开着时输入框点不进去、什么都复制不出来，看着像是清空了（真机 12-23：没发出去却报了已发出）
                raise TooLong(f"这条有 {len(reply)} 个字，超过了企业微信一条消息的上限，没有发出。请拆成几条，或存成文件再发")
            if text == "":
                return True
            if empty is not None and not differs(self._grab(empty[0])[0], empty[1]):
                log.info("发送后复制出的字不是输入框里的（%s），输入框已和填回复前一样是空的，算已发出",
                         (text or "非文字")[:12])
                return True
            if quoted and reply and text and copied_quoted(text, quoted, reply):
                log.info("发送后复制出的是聊天里选中着的被引用那条（%s），里面没有回复，输入框已经空了，算已发出",
                         text[:12])
                return True
            if time.monotonic() >= deadline:
                # 判没发出时留下当时读到的，便于对照（不写原文：单聊里客户可能发了密码之类）
                same = empty is not None and not differs(self._grab(empty[0])[0], empty[1])
                log.warning("按发送键后约 3 秒输入框还没清空：复制出%s；输入框那块%s填回复前一样",
                            "图片或文件" if text is None else f" {len(text)} 个字", "和" if same else "不和")
                return False
            time.sleep(0.2)

    # ---- 打开群并核对 ----

    def window(self) -> Rect:
        if desktop_locked():
            raise UIError("发送电脑的屏幕已锁定，无法操作企业微信，未发送")
        if login_window(self.cfg.process_name):
            raise NeedsScan(f"{NEEDS_SCAN}，未发送")
        win = self._win if self._win is not None and window_alive(self._win) else None
        if win is None:
            win, detail = find_main_window(self.cfg)
            if win is None:
                raise (NeedsScan if detail == NEEDS_SCAN else UIError)(f"{detail}，未发送")
            self._win = win
        rect = prepare_window(win, self.cfg)
        self._ensure_front(rect)
        return rect

    def _key_points(self, rect: Rect) -> list[tuple[int, int]]:
        """要点、要打字的几个位置：搜索框、输入框、聊天标题。校准时还没记下的位置（都是 0）不算。"""
        c = self.cfg
        spots = [(c.search_x, c.search_y), (c.input_x, c.input_y),
                 ((self._chat_left + c.header_right) / 2, (c.header_top + c.header_bottom) / 2)]
        return [rect.point(fx, fy) for fx, fy in spots if fx or fy]

    def _ensure_front(self, rect: Rect, points: list[tuple[int, int]] | None = None) -> None:
        """点击、粘贴之前确认这些位置上露出来的是企业微信，不是别的程序（不然字会打进别的程序里）；
        企业微信弹出了登录 / 扫码验证窗口就停手（按一个键都可能让它退出登录）。"""
        if login_window(self.cfg.process_name):
            raise NeedsScan(f"{NEEDS_SCAN}，未发送")
        points = points or self._key_points(rect)
        who = cover_at(self._win, points)
        if who:
            self._dismiss_prompt(who)
            time.sleep(COVER_RECHECK)
            who = cover_at(self._win, points)
        if who:
            raise WindowBlocked(f"企业微信被「{who}」的窗口挡住了，未发送（请把{who}缩小或取消置顶，"
                                "不要盖住企业微信；这台电脑有人在用时也会这样）")

    def _header_box(self, rect: Rect) -> tuple[int, int, int, int]:
        # 标题是测量依据。每次用同一块区域认标题、比缓存，不能用上一次量到的位置裁掉新标题。
        c = self.cfg
        return rect.box(c.header_left, c.header_top, c.header_right, c.header_bottom)

    @property
    def _chat_left(self) -> float:
        return self.cfg.header_left if self._title_left is None else self._title_left

    def _set_chat_left(self, rect: Rect, title: OcrLine) -> None:
        actual = self._title_left = rect.chat_left(title.x0)
        configured = self.cfg.header_left
        warning = ""
        if round(abs(actual - configured), 4) > 0.03:
            warning = f"聊天区左边界和校准不一致：配置 {configured:.4f}，实际 {actual:.4f}，请重新校准"
            if warning != self._layout_warning:
                log.warning("%s", warning)
        self._layout_warning = warning

    def _results_box(self, rect: Rect) -> tuple[int, int, int, int]:
        c = self.cfg
        return rect.box(c.results_left, c.results_top, c.results_right, c.results_bottom)

    def _chat_box(self, rect: Rect) -> tuple[int, int, int, int]:
        """标题和输入工具栏之间的消息区，引用、撤回、按备注核对最近聊天共用。"""
        c = self.cfg
        return rect.box(self._chat_left, c.header_bottom, 1, c.input_y - RECALL_TOOLBAR_HEIGHT)

    def _compose_box(self, rect: Rect) -> tuple[int, int, int, int]:
        """输入框（含上面的工具栏），从聊天区下沿到窗口底部。引用条和引用时自动加的「@名字」都出现在这里面；
        和聊天区不重叠，聊天里被右键选中的那条变色不算这里的变化。"""
        box = self._chat_box(rect)
        return (box[0], box[3], box[2], rect.box(0, 0, 1, 1)[3])

    def _pane_box(self, rect: Rect) -> tuple[int, int, int, int]:
        """聊天区：标题下面的消息和输入框。"""
        return rect.box(self._chat_left, self.cfg.header_bottom, 1, 1)

    def _like(self, rect: Rect) -> tuple[int, int]:
        """搜索结果区的宽高：识字窄条（标题、右键菜单、输入框）时按它会被放大的倍数放大，见 Ocr.read 的 like。"""
        x0, y0, x1, y1 = self._results_box(rect)
        return x1 - x0, y1 - y0

    def header_lines(self, rect: Rect, frame=None, tuned: bool = True) -> list[OcrLine]:
        return self.ocr.read(self._header_box(rect), image=frame, like=self._like(rect) if tuned else None)

    def _header_is(self, rect: Rect, name: str, frame, slow: bool = True) -> tuple[bool, list[str]]:
        """截好的标题图里是不是这个群。先用快办法识字；没对上再用原来的慢办法认一遍，两种都对不上才算不是。"""
        shown = self._aliases.get(name, name)  # 这个号给群设了备注：标题显示的是备注（打开时已核对过最近的聊天）
        # 搜索结果里群名只差 I、l、1 这类字（识字认错）、点开时已核对过最近的聊天：标题也按这几个字不分来核对
        glyphs = look_alike(shown, name)
        need = self.cfg.require_member_count

        def matches(lines: list[OcrLine]) -> bool:
            texts = [line.text for line in lines]
            if self._single:
                match = next((m for n in self._contact_names(name) if (m := find_contact_title(texts, n))), None)
            else:
                match = (find_title(texts, name, need, exact_name=True, glyphs=glyphs)
                         or (shown != name and not glyphs and find_title(texts, shown, need, exact_name=True)))
            if not match:
                return False
            # 只用通过原有核对的那行。标题和人数被拆开、拼起来才匹配时，从第一段开始量。
            title = max((ln for ln in lines if ln.text == match.text), key=lambda ln: ln.x0, default=lines[0])
            self._set_chat_left(rect, title)
            return True

        lines = self.header_lines(rect, frame)
        if matches(lines):
            return True, [ln.text for ln in lines]
        if slow:
            again = self.header_lines(rect, frame, tuned=False)
            if matches(again):
                self.ocr.fallbacks = getattr(self.ocr, "fallbacks", 0) + 1
                if "标题识字用了慢办法" not in self._notes:
                    self._notes.append("标题识字用了慢办法")
                return True, [ln.text for ln in again]
        self._title_left = None
        return False, [ln.text for ln in lines]

    def _contact_names(self, name: str) -> list[str]:
        """单聊时这个好友可能显示成的名字：工作台记的名字，和企业微信里备注加备注企业的写法（「飞-通用技术集团」）。
        每个都逐字核对，后面只许跟「@微信」「@公司简称」。"""
        return [name] + [n for n in self._contact_shown if n != name]

    def verify_header(self, rect: Rect, name: str, frame=None) -> None:
        """核对当前打开的聊天就是这个群，不是就报错。"""
        if frame is None:
            frame = self._grab(self._header_box(rect))[0]
        seen = self._header_seen
        if seen is not None and seen[0] == name and same_pixels(frame, seen[1]):
            return  # 和这次发送里刚识字核对过的画面一个像素都不差，认出来的字不会变
        ok, texts = self._header_is(rect, name, frame)
        if not ok:
            self._header_seen = None  # 下次即使切回原画面，也要重测刚刚失效的左边界
            seen_text = "、".join(texts) or "没有识别到文字"
            if self._single:
                raise UIError(f"当前打开的聊天不是和「{name}」的单聊（标题识别为：{seen_text}），未发送")
            if remark := self._aliases.get(name):
                raise UIError(f"当前打开的聊天不是「{name}」（{self._shown_as(name, remark)}；标题识别为：{seen_text}），未发送")
            raise UIError(f"当前打开的聊天不是「{name}」（标题识别为：{seen_text}），未发送")
        self._header_seen = (name, frame)

    def _wait_header(self, rect: Rect, name: str) -> None:
        """点开搜索结果后，等聊天标题变成这个群。每一次都是截屏识字后严格核对，最多等 open_wait 秒。"""
        box = self._header_box(rect)
        deadline = time.monotonic() + self.cfg.open_wait
        last, slow_tried = None, False
        while True:
            time.sleep(0.08)
            frame = self._grab(box)[0]
            changed = last is None or not same_pixels(frame, last)
            if changed or not slow_tried:
                # 画面刚变：用快办法认。画面不再变了还没对上：再用慢办法认一遍
                ok, _ = self._header_is(rect, name, frame, slow=not changed)
                slow_tried = not changed
                if ok:
                    self._header_seen = (name, frame)
                    return
            last = frame
            if time.monotonic() >= deadline:
                break
        self.verify_header(rect, name)  # 最后再完整核对一次，对不上就报错

    def _search_view(self, rect: Rect) -> tuple[tuple[int, int, int, int], object]:
        """现在该在哪块区域里找搜索结果：(区域, 这块区域的截图)。

        搜索下拉面板开着就只看面板；找不到面板（别的版本可能不是单独的窗口）才看校准时记下的整列。
        """
        pid = getattr(self._win, "pid", 0)
        box = (find_search_popup(pid) if pid else None) or self._results_box(rect)
        return box, self._grab(box)[0]

    @staticmethod
    def _view_differs(a, b) -> bool:
        return a[0] != b[0] or differs(a[1], b[1])

    def search_results(self, rect: Rect, name: str, view=None) -> list[OcrLine]:
        c = self.cfg
        whole = self._results_box(rect)
        box, frame = view or self._search_view(rect)
        # 面板比整列小，识字组件会把它放大好几倍再找字（慢）；按整列的倍数处理，字的大小本来就一样
        lines = self.ocr.read(box, image=frame, like=(whole[2] - whole[0], whole[3] - whole[1]))
        self._result_lines = lines
        self._result_texts = [line.text for line in lines]
        self._in_popup = box != whole
        _, sy = rect.point(c.search_x, c.search_y)
        hx0, hy0, hx1, hy1 = self._header_box(rect)

        def is_result(line: OcrLine) -> bool:
            cx, cy = line.center
            return (not (line.y0 - 4 <= sy <= line.y1 + 4)  # 搜索框里就是刚输入的群名
                    and not (hx0 <= cx <= hx1 and hy0 <= cy <= hy1))  # 当前打开的聊天标题

        shown = [line for line in lines if is_result(line)]
        if self._in_popup:
            # 只认「联系人」「群聊」分区：「聊天记录」里同名的那一行是有这几个字的消息，不是又一个人或群
            kept = drop_record_rows(shown)
            if len(kept) != len(shown):
                log.info("搜索面板里「聊天记录」等分区和分区标题共 %d 行不算搜索结果", len(shown) - len(kept))
            shown = kept
        self._remark = None
        if self._single:
            rows = _visual_rows(shown)
            combined = [OcrLine("".join(ln.text for ln in row), min(ln.x0 for ln in row),
                                min(ln.y0 for ln in row), max(ln.x1 for ln in row),
                                max(ln.y1 for ln in row)) for row in rows]
            names = self._contact_names(name)
            hits = [line for line in combined if any(match_contact(line.text, n) for n in names)]
            truncated = [line for line in combined
                         if line not in hits and any(match_contact_truncated(line.text, n) for n in names)]
            self._truncated_hit = bool(truncated) and not hits
            self._cut_unseen = False
            return hits + truncated
        hits = [line for line in shown if match_title(line.text, name, exact_name=True)]
        # 搜索面板宽度固定，长群名会被省略号截断：没有一字不差的结果时，认开头一截对得上的。
        # 点开后 _wait_header 还会逐字核对聊天标题，对不上就不发
        self._truncated_hit = not hits
        found = hits or [line for line in shown if match_truncated(line.text, name)]
        if not found:
            # 真机 12-22 客服电脑2：省略号没认出来，「(9)外部」「1分钟前」又各认成一段，按段看不出名字被截断了。
            # 把同一行的几段拼起来再认一遍；点的位置还是名字那一段
            rows = [(row[0], "".join(ln.text for ln in row)) for row in _visual_rows(shown) if len(row) > 1]
            found = [replace(first, text=text) for first, text in rows if match_truncated(text, name)]
        # 省略号一个都没认出来（真机 12-16 华能信托-海捷）：也可能真有一个名字就是这一截的群，点开后标题对不上按搜不到群报
        self._cut_unseen = not hits and bool(found) and all(cut_unseen(line.text, name) for line in found)
        if not found:
            self._remark = self._remark_row(shown, name)
        return found

    def _remark_row(self, shown: list[OcrLine], name: str) -> tuple[OcrLine, str] | None:
        """搜群名没有同名的结果时，看是不是只搜到一个显示名完全不一样的群（这个号多半给群设了备注）。

        只认搜索面板里的、整个面板只有这一个群、并且没有「包含：某人」（按群成员搜到的群）的情况；
        点开后还要核对最近的聊天（_check_remark），对上了才发。
        """
        if not self._in_popup or any("包含" in text for text in self._result_texts):
            return None
        # 右边单独认出来的时间（「41分钟前」）不拼进群名那一行，点的位置也只按群名那段算
        shown = [ln for ln in shown if not row_time(ln.text)]
        rows = [OcrLine("".join(ln.text for ln in row), min(ln.x0 for ln in row), min(ln.y0 for ln in row),
                        max(ln.x1 for ln in row), max(ln.y1 for ln in row)) for row in _visual_rows(shown)]
        groups = [row for row in rows if group_row(row.text)]
        if len(groups) != 1:
            return None
        remark = remark_title(groups[0].text, name)
        return (groups[0], remark) if remark else None

    def _settled_results(self, rect: Rect, name: str, before) -> list[OcrLine]:
        """等搜索结果出齐，再识字找出和群名完全一样的结果。before 是输入群名之前的样子。

        原来是输入群名后固定等 search_wait 秒再识字。现在：
        1. 等结果变了样（面板弹出来，或内容换了）、并且连续两次截屏一样，就开始识字，不用等满；
           搜索面板还没出来时等满 search_wait 秒再按整列认（慢的电脑面板出来得晚，整列里的会话列表来条新消息就变）；
        2. 识字完再截一次屏：列表在这期间又变了（比如又加载出一条、来了新消息）就按新的重认一遍，
           已经等满 search_wait 秒也要重认，不能按旧的位置去点；连着变 RESULTS_CHANGES 次就不点；
        3. 还没搜到就接着等，直到列表有变化或者等满 search_wait 秒（和原来一样久）才算搜不到。
        所以去点之前，认的那一版列表至少有约半秒没有变化。
        """
        deadline = time.monotonic() + self.cfg.search_wait
        last = None
        whole = self._results_box(rect)
        self._search_moved = False  # 输入群名后搜索区有没有过任何变化（没有 = 搜索框根本没接到字）
        while True:
            time.sleep(0.08)
            view = self._search_view(rect)
            self._search_moved = self._search_moved or self._view_differs(view, before)
            settled = last is not None and not self._view_differs(view, last) and self._view_differs(view, before)
            if settled and view[0] != whole:
                break
            if time.monotonic() >= deadline:
                break
            last = view
        self._mark("等搜索结果")
        changes = 0
        while True:
            started = time.monotonic()
            hits = self.search_results(rect, name, view)
            left = RESULTS_STABLE - (time.monotonic() - started)
            if left > 0:
                time.sleep(left)
            latest = self._search_view(rect)
            self._search_moved = self._search_moved or self._view_differs(latest, before)
            if self._view_differs(latest, view):
                # 识字期间列表变了。真机 12-03 虚拟机：识字 5 秒，期间要发的群来了新消息、被顶到最上面，
                # 按识字时的位置点下去，点中的是挪上来的别的群
                changes += 1
                if changes >= RESULTS_CHANGES:
                    self._search_failed()
                    raise UIError("搜索结果在识字期间一直在变（可能不停有新消息进来），没法确定该点哪一个，未发送")
                view = latest
                continue
            if hits or time.monotonic() >= deadline:
                break
            # 还没搜到：等到列表有变化再认，或者等满 search_wait 秒
            while not self._view_differs(latest, view) and time.monotonic() < deadline:
                time.sleep(0.05)
                latest = self._search_view(rect)
            if not self._view_differs(latest, view):
                break
            self._search_moved = True
            view = latest
        self._mark("识别结果")
        if not self._in_popup and "没找到搜索面板，按整列找的结果" not in self._notes:
            self._notes.append("没找到搜索面板，按整列找的结果")
            self._log_windows()
        return hits

    def _log_windows(self) -> None:
        """没找到搜索面板时记下企业微信现在有哪些窗口（虚拟机上一直认不出面板，查是窗口类名还是进程不一样）。"""
        pid = getattr(self._win, "pid", 0)
        if not pid:
            return
        try:
            log.info("没找到搜索面板，企业微信现在看得见的窗口：%s", describe_windows(pid))
        except Exception:  # noqa: BLE001  只是排查信息，不影响发送
            log.exception("列企业微信的窗口失败")

    def _search_failed(self) -> None:
        """搜索没通过：先把当时看到的留下来（截图、认出的每一行），再关掉搜索面板。"""
        shot = save_screen("search")
        seen = "；".join(f"{ln.text}@({ln.x0},{ln.y0})" for ln in self._result_lines) or "没有识别到文字"
        log.warning("搜索没通过。%s里识别到：%s（截图 %s）",
                    "搜索面板" if self._in_popup else "左侧整列", seen, shot)
        self._keys("esc")

    def open_group(self, name: str, *, single: bool = False) -> Rect:
        self._single = single
        try:
            return self._open_group(name)
        except StrayWindow as exc:
            log.warning("%s，重新搜索、打开一次", exc)
            self._mark("关掉弹出的窗口")
            return self._open_group(name)
        except (NeedsScan, WindowBlocked, GroupAmbiguous, NameTruncated):
            raise  # 要扫码、被别的程序挡住，或搜索有反应：和提示框无关
        except UIError:
            # 上一条太长，「字数超出限制」的框还开着：点什么都没反应，后面每一条都会报「当前打开的聊天不是…」
            # （真机 12-23 客服电脑1）。点掉它再重来一次
            if not self._cancel_too_long():
                raise
            self._mark("关掉字数超限的提示框")
            return self._open_group(name)

    def _cancel_too_long(self) -> bool:
        """企业微信弹着「字数超出限制」的提示框就点「取消」，确认它关掉了返回 True；没弹返回 False。

        只在提示框窗口里认字，提示、「确认发送」、「取消」三样都认出来才点。"""
        def button():
            for cls, box in self._popups().values():
                if cls == MESSAGE_BOX_CLASS:
                    lines = self.ocr.read(box)
                    log.info("企业微信弹着提示框：%s", _said(lines))
                    if at := self._too_long_button(lines):
                        return at
            return None

        cancel = button()
        if cancel is None:
            return False
        log.warning("企业微信弹着「字数超出限制」的提示框，点「取消」关掉")
        save_screen("too-long")
        self._ensure_front(prepare_window(self._win, self.cfg), [cancel])
        for _ in range(2):
            self.gui.click(*cancel)
            time.sleep(0.5)
            cancel = button()
            if cancel is None:
                return True
        raise WindowBlocked("企业微信弹着「字数超出限制」的提示框，没能关掉，未发送（请到发送电脑上点「取消」）")

    @staticmethod
    def _too_long_button(lines: list[OcrLine]) -> tuple[int, int] | None:
        tip = next((ln for ln in lines if TOO_LONG_TIP in normalize(ln.text)), None)
        if tip is None:
            return None
        below = {normalize(ln.text): ln for ln in lines if ln.y0 >= tip.y1}
        return below["取消"].center if all(name in below for name in TOO_LONG_BUTTONS) else None

    def _sheet_prompt(self) -> tuple[int, int] | None:
        """企业微信弹着劝人把表格转成在线表格的说明时，返回「使用原文件」的位置；没弹返回 None。"""
        for cls, box in self._popups().values():
            if cls == SHEET_PROMPT_CLASS:
                # 只认正中那张卡片：整个窗口都认，慢的发送电脑上一次要好几秒（真机 12-23）。大小按整个窗口的倍数处理
                x, y = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
                w, h = SHEET_PROMPT_HALF
                card = (max(box[0], x - w), max(box[1], y - h), min(box[2], x + w), min(box[3], y + h))
                lines = self.ocr.read(card, like=(box[2] - box[0], box[3] - box[1]))
                title = next((ln for ln in lines if normalize(ln.text) == SHEET_PROMPT_TITLE), None)
                keep = next((ln for ln in lines if normalize(ln.text) == SHEET_PROMPT_KEEP), None)
                if title and keep and keep.y0 >= title.y1:
                    return keep.center
                log.warning("企业微信弹着一个没见过的整窗的框（截图 %s）", save_screen("dialog"))
        return None

    def _close_sheet_prompt(self) -> bool:
        """弹着转在线表格的说明就按 Esc 关掉（什么都不会发出去），确认它关掉了返回 True；没弹返回 False。

        框开着时点哪里、按什么键都进不了聊天，后面每一条都发不出去（真机 12-23 客服电脑3：堵了 4 分多钟，
        后来别的操作失败时按的 Esc 才把它关掉）。"""
        if self._sheet_prompt() is None:
            return False
        log.warning("企业微信弹着「转为在线表格」的说明，按 Esc 关掉（截图 %s）", save_screen("sheet-prompt"))
        for _ in range(2):
            self._keys("esc")
            time.sleep(0.5)
            if self._sheet_prompt() is None:
                return True
        raise WindowBlocked("企业微信弹着「转为在线表格」的说明，没能关掉，未发送（请到发送电脑上点它右上角的 ×）")

    def _use_original_file(self, rect: Rect, name: str, keep: tuple[int, int], path: Path, label: str, before) -> bool:
        """在转在线表格的说明里点「使用原文件」。文件已经发进群里返回 True；还在输入框里、要按发送键返回 False。

        真机 12-23 客服电脑1：点了就直接发出去，不经过输入框；按 Esc 关掉再粘还会弹。所以点之前和按发送键一样核对群名，
        点完在聊天里看到这份文件才算发出；看不到就报「请到群里确认」，不自动重发，免得发成两份。
        before：粘贴前的聊天区。和那时一模一样，说明看到的是以前发过的同一份文件，不算。"""
        try:
            self.verify_header(rect, name)
        except UIError:
            self._close_sheet_prompt()
            raise
        log.warning("粘贴%s后企业微信弹出「转为在线表格」的说明，点「使用原文件」（截图 %s）", label, save_screen("sheet-prompt"))
        self._ensure_front(rect, [keep])
        pressed = self._pressed, self._ever_pressed
        self._pressed = self._ever_pressed = True
        self.gui.click(*keep)
        chat = self._chat_box(rect)
        deadline = time.monotonic() + SHEET_SENT_WAIT
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if any(cls == SHEET_PROMPT_CLASS for cls, _ in self._popups().values()):
                continue
            if self._read_input() is None:
                self._pressed, self._ever_pressed = pressed
                return False
            now = self._grab(chat)[0]
            if differs(now, before) and self._locate_recall(chat, now, "文件", path, size=path.stat().st_size):
                return True
        raise UIError(f"企业微信弹出「转为在线表格」的说明，点了「使用原文件」后没在聊天里看到{label}，可能已经发出，请到群里确认")

    def _open_group(self, name: str) -> Rect:
        self._header_seen = None
        self._title_left = None
        self._aliases = {}
        rect = self.window()
        self._mark("窗口")
        if self._close_sheet_prompt():  # 上一条留下的
            self._mark("关掉转在线表格的说明")
        self.gui.click(*rect.point(self.cfg.search_x, self.cfg.search_y))
        time.sleep(0.15)
        self._keys("ctrl+a")
        before = self._search_view(rect)
        self._paste(name)
        hits = self._settled_results(rect, name, before)
        remark = None
        if not hits and self._remark and not self._single:
            # 只搜到一个显示名不一样的群（识字认错了字，或这个号给群设了备注）：点开它，
            # 标题就是群名本身、或者聊天里对上了工作台记的最近的聊天才发（_check_remark）
            line, remark = self._remark
            hits, self._truncated_hit, self._cut_unseen = [line], False, False
            self._aliases[name] = remark
            if look_alike(remark, name) or near_miss(remark, name):
                self._notes.append(f"搜群名只搜到一个群，群名识字认成了「{remark}」（{self._why_differs(name, remark)}），"
                                   "点开后核对")
            else:
                self._notes.append(f"搜群名只搜到显示为「{remark}」的群（这个号给群设的备注），点开后核对")
        if not hits:
            self._search_failed()
            if not self._search_moved:
                # 输入群名后搜索区一点变化都没有：搜索框没接到字（被挡住、弹了提示框、掉线或卡住），
                # 不能据此说这个号不在群里
                raise WeComUnavailable(f"在企业微信里搜索「{name}」没有任何反应（可能被别的窗口挡住、弹出了提示框、"
                                       "掉线或卡住了），未发送。请到发送电脑上看一下企业微信")
            if cut := truncated_name(self._result_texts, name):
                raise NameTruncated(f"搜索结果里群名显示不全（只看到「{cut}」），无法确认是不是「{name}」，未发送")
            if self._single:
                raise GroupNotFound(f"在企业微信里搜不到联系人「{name}」（备注可能改了，或这个号没有加他），未发送")
            raise GroupNotFound(f"在企业微信里搜不到群「{name}」（这个号可能不在这个群里，或群名改了），未发送")
        if len(hits) > 1:
            self._search_failed()
            if self._single:
                raise GroupAmbiguous(f"搜索「{name}」有 {len(hits)} 个同名的联系人，无法确定是哪一个，未发送")
            if self._truncated_hit:
                raise GroupAmbiguous(f"搜索「{name}」有 {len(hits)} 个结果群名显示不全、开头都和它一样，"
                                     "无法确定是哪个群，未发送")
            raise GroupAmbiguous(f"搜索「{name}」有 {len(hits)} 个同名结果，无法确定是哪个群，未发送")
        if self._truncated_hit:
            self._notes.append(f"搜索结果里群名显示不全（「{hits[0].text}」），按开头一截点开后核对聊天标题")
        popups = self._popups()
        self.gui.click(*hits[0].center)
        try:
            self._wait_header(rect, name)
        except UIError:
            stray = {h: v for h, v in self._popups().items() if h not in popups}
            if not stray:
                if remark:
                    raise GroupNotFound(f"在企业微信里搜「{name}」只搜到一个显示为「{remark}」的群，点开后标题不是它，未发送")
                if self._cut_unseen:
                    raise GroupNotFound(f"在企业微信里搜「{name}」只搜到名字是它开头一截的群（「{hits[0].text}」），"
                                        "点开后标题不是它（这个号可能不在这个群里，或群名改了），未发送")
                raise
            # 点开后多出了窗口（如「全局搜索」）盖住了聊天：留下截图，关掉它，由 open_group 重新打开一次
            shot = save_screen("stray")
            log.warning("点开搜索结果后企业微信弹出了别的窗口：%s（截图 %s），关掉后重新打开",
                        "；".join(f"{cls}{box}" for cls, box in stray.values()), shot)
            self._close_stray(stray)
            raise StrayWindow("点开搜索结果后，企业微信弹出了别的窗口（如「全局搜索」）盖住了聊天，已经关掉，未发送")
        time.sleep(0.1)  # 标题换过来了，稍等输入框也换好
        if remark:
            self._check_remark(rect, name, remark)
        self._mark("打开群")
        return rect

    def _check_remark(self, rect: Rect, name: str, remark: str) -> None:
        """搜索结果里显示成「remark」的那个群点开了：确认它就是这个群才往下发，确认不了就不发（宁可不发，不能发错群）。

        1. 标题就是群名本身：是搜索面板里的小字认错了（真机 12-09 平台-小数：「海澜」认成「海润」，这个号没设备注），
           和搜到同名结果点开一样，按标题核对过就发，不再要求对上最近的聊天（工作台没记着最近的聊天也能发）；
        2. 标题是别的名字（这个号给群设了备注，或标题也认错了）：拿聊天里看得到的和工作台记的这个群最近几条文字消息
           对一对，最新一屏对不上再往上翻几屏（_remark_seen_up），一条都对不上就不发。
        """
        if self._title_is_name(rect, name):
            self._notes.append(f"点开后标题就是「{name}」，是搜索结果里认错了字")
            log.info("「%s」搜索结果识字成「%s」，点开后标题就是这个群名，照常发", name, remark)
            self._mark("核对标题")
            return
        if not recent_usable(self._recent):
            raise GroupNotFound(f"在企业微信里搜「{name}」只搜到一个显示为「{remark}」的群"
                                f"（{self._why_differs(name, remark)}），点开后标题也不是群名，"
                                "工作台又没有这个群最近的聊天可以核对是不是它，未发送")
        box = self._chat_box(rect)
        if not self._wait_still(box, REMARK_SETTLE_MAX):
            log.info("按备注点开群后 %.0f 秒聊天区还在变，照常识字核对", REMARK_SETTLE_MAX)
        frame = self._grab(box)[0]
        lines = ["".join(ln.text for ln in row) for row in _visual_rows(self._chat_lines(box, frame))]
        seen = recent_seen(lines, self._recent)
        pages = 1
        if not seen:
            # 最新一屏没看到（最近的长消息可能刚好被图片、短消息顶到上面去了）：往上翻几屏再找，之后滚回最新消息
            shot = save_screen("remark")
            log.info("「%s」按「%s」点开后最新一屏认出 %d 行字，没对上工作台记的最近 %d 条（截图 %s），往上翻几屏再找",
                     name, remark, len(lines), len(self._recent), shot)
            seen, pages = self._remark_seen_up(rect, box, name)
        self._mark("核对最近的聊天")
        if seen:
            log.info("「%s」搜索结果显示为「%s」（%s）：聊天里对上了工作台记的最近 %d 条里的 %d 条%s，当它是这个群",
                     name, remark, self._why_differs(name, remark), len(self._recent), seen,
                     f"（看了 {pages} 屏）" if pages > 1 else "")
            return
        shot = save_screen("remark")
        log.warning("「%s」按搜索结果里的「%s」点开后，看了 %d 屏，和工作台记的最近 %d 条都对不上；各屏：%s（截图 %s）",
                    name, remark, pages, len(self._recent), "；".join(self._pages_seen), shot)
        raise GroupNotFound(f"在企业微信里搜「{name}」只搜到一个显示为「{remark}」的群（{self._why_differs(name, remark)}），"
                            f"点开后往上看了 {pages} 屏聊天，和工作台记的这个群最近的聊天都对不上，怕发错群，未发送")

    def _remark_seen_up(self, rect: Rect, box, name: str) -> tuple[int, int]:
        """按备注点开的群：从最新一屏往上翻（最多 REMARK_PAGES 屏），找工作台记的最近几条聊天。
        返回 (对上了几条, 看了几屏)。不管找没找到，都滚回最新消息（后面引用、发送要从最新处开始）。"""
        seen = 0

        def locate(frame):
            nonlocal seen
            ocr = self._chat_lines(box, frame)
            self._recall_seen = ocr  # 给 _find_up 记每屏从哪条到哪条
            seen = recent_seen(["".join(ln.text for ln in row) for row in _visual_rows(ocr)], self._recent)
            return (0, 0) if seen else None

        area = [((box[0] + box[2]) // 2, (box[1] + box[3]) // 2), ((box[0] + box[2]) // 2, box[1] + 10)]
        chat = (name, bool(self._single))
        try:
            self._find_up(box, locate, lambda: self._ensure_front(rect, area), chat=chat, pages=REMARK_PAGES)
        finally:
            went = self._left_up.get(chat, 0)
            if went:
                self._wheel(-(went + 5))
                time.sleep(0.1)
                self._left_up[chat] = 0
        # 找到的那屏 _find_up 不记进 _pages_seen（找到就返回了）
        return seen, len(self._pages_seen) + (1 if seen else 0) or 1

    def _title_is_name(self, rect: Rect, name: str) -> bool:
        """点开的聊天标题是不是群名本身（逐字核对，和搜到同名结果时一样严）。
        是的话去掉这次的备注别名，后面发送前核对标题也只认群名本身；不是就留着别名照旧。"""
        remark = self._aliases.pop(name, None)
        previous_left = self._title_left
        frame = self._grab(self._header_box(rect))[0]
        ok, _ = self._header_is(rect, name, frame)
        if ok:
            self._header_seen = (name, frame)
        elif remark is not None:
            self._aliases[name] = remark
            self._title_left = previous_left  # 这里只是试认原名，已核对的备注标题仍有效
        return ok

    @staticmethod
    def _why_differs(name: str, remark: str) -> str:
        if look_alike(remark, name):
            return "群名只差 I、l、1 这类长得像的字，多半是识字认错了"
        if near_miss(remark, name):
            return "群名只差一两个字，多半是识字认错了"
        return "多半是这个号给群设了备注"

    @staticmethod
    def _shown_as(name: str, remark: str) -> str:
        if look_alike(remark, name) or near_miss(remark, name):
            return f"搜索结果里群名识字认成了「{remark}」"
        return f"这个号给它设的备注「{remark}」"

    def _close_stray(self, stray: dict[int, tuple[str, tuple[int, int, int, int]]]) -> None:
        """关掉点开搜索结果后多出来的企业微信窗口：先按 Esc（它刚弹出来，键盘在它那里），没关掉再让它自己关。"""
        self._keys("esc")
        time.sleep(0.3)
        for hwnd in stray:
            if hwnd in self._popups():
                close_window(hwnd)
        time.sleep(0.3)

    # ---- 撤回 ----

    def recall(self, group_name: str, content: str, files: list[Path] | None = None,
               mentions: list[Mention] | None = None, sent_at: str | None = None, *, single: bool = False,
               recent: list[str] | None = None, shown_as: list[str] | None = None,
               auto_at: list[str] | None = None, sizes: list[int | None] | None = None) -> RecallResult:
        """按发送顺序逐条撤回，并在每次操作前核对群名。recent、shown_as 见 send，auto_at 见 _locate_recall，
        sizes 是 files 里各个多少字节。"""
        from wecom_agent.clipboard import is_image

        items = [("图片" if is_image(p) else "文件", p, f"{'图片' if is_image(p) else '文件'}「{p.name}」")
                 for p in files or []]
        if content:
            items.append(("文字", content, "文字"))
        size_of = dict(zip(files or [], sizes or []))
        done, failures = [], []
        box = None
        current = 0
        self._pressed = self._ever_pressed = False
        self._marks, self._notes, self._warnings = [("开始", time.monotonic())], [], []
        self._recent = list(recent or [])
        self._contact_shown = list(shown_as or []) if single else []
        self.ocr.spent = 0.0
        try:
            rect = self.open_group(group_name, single=single)
            box = self._chat_box(rect)
            if self.cfg.recall_debug:
                save_screen("recall-open")
            # 消息区里滚轮、右键要落的几个位置：被别的程序（如 POPO）的窗口盖住时，看到的不是这个群的聊天
            area = [((box[0] + box[2]) // 2, (box[1] + box[3]) // 2), (box[0] + (box[2] - box[0]) // 4, box[3] - 10),
                    (box[2] - (box[2] - box[0]) // 4, box[3] - 10), ((box[0] + box[2]) // 2, box[1] + 10)]
            for current, (kind, value, label) in enumerate(items):
                # 每条从最新位置开始，避免上一次向上翻页后漏掉后发的消息。
                size = size_of.get(value) if kind == "文件" else None
                locate = lambda frame: self._locate_recall(box, frame, kind, value, auto_at, size)  # noqa: E731
                location, frame = self._find_up(
                    box, locate, lambda: self._ensure_front(rect, area),
                    (lambda n: save_screen(f"recall-page{n}")) if self.cfg.recall_debug else None,
                    chat=(group_name, bool(single)), sent_at=local_time(sent_at), image=kind == "图片")
                self._mark(f"查找{label}")
                if frame is None:
                    raise UIError("聊天记录一直在滚动，没法确定要撤回的消息在哪，未撤回")
                if not location:
                    shot = save_screen("recall-notfound")
                    log.warning("撤回时没找到%s；各屏：%s；最后一屏消息区识别到：%s（截图 %s）", label,
                                "；".join(self._pages_seen),
                                "；".join(f"{ln.text}@({ln.x0},{ln.y0},{ln.x1},{ln.y1})" for ln in self._recall_seen)
                                or "没有文字", shot)
                    failures.append((label, "聊天里没找到", "not_found"))
                    continue
                self.verify_header(rect, group_name)
                # 右键前再看一眼画面没动（没在滚动、没来新消息把它顶上去），动了就停稳后重新找
                location = self._recheck(box, frame, location, locate)
                if not location:
                    raise UIError("聊天记录在动（可能来了新消息），没找准要撤回的消息，未撤回")
                # 避开消息里的「@名字」：右键点在上面不弹菜单
                x, y = click_spot(self._recall_seen if kind != "图片" else [], location,
                                  mention_names(value) + (auto_at or []) if kind == "文字" else None)
                self._ensure_front(rect, [(x, y)])  # 右键之前确认这里露出来的是企业微信
                before = self._popups()
                self.gui.rightClick(x, y)
                # 右键菜单一般是单独的小窗口；万一这个版本画在主窗口里，就只看点击点周围（下面要认出菜单项才会点）
                popup = self._wait_popup(before, MENU_WAIT)
                time.sleep(0.1)  # 菜单弹出后稍等它画完再识字
                if self.cfg.recall_debug:
                    save_screen("recall-menu")
                windows = self._popups()
                ranges = [windows[h][1] for h in popup[0] if h in windows] if popup else []
                sx, sy = rect.width / DEFAULT_WINDOW_SIZE[0], rect.height / DEFAULT_WINDOW_SIZE[1]
                # 多屏时坐标可以是负数，截屏超出屏幕的部分是黑的，不用裁。
                ranges.append((int(x - 300 * sx), int(y - 450 * sy), int(x + 300 * sx), int(y + 450 * sy)))
                # 不能叫 area：上面找下一条时还要用（真机 12-18、12-22：图片加文字一起撤，第二样报错没撤）
                menu_box = (min(b[0] for b in ranges), min(b[1] for b in ranges),
                            max(b[2] for b in ranges), max(b[3] for b in ranges))
                menu = self.ocr.read(menu_box)
                log.info("右键菜单附近识别到：%s", "；".join(f"{ln.text}@({ln.x0},{ln.y0})" for ln in menu) or "没有文字")
                anchors = [ln for ln in menu if normalize(ln.text) in MENU_ANCHORS]
                if not anchors:
                    if popup:  # 什么都没弹出来时不按 Esc：真机 12-04 这时按 Esc 企业微信缩进了托盘
                        self._keys("esc")
                    raise UIError("右键后没认出菜单，没有撤回，请到群里看一下")
                choices = [ln for ln in menu if normalize(ln.text) == "撤回"]
                if not choices:
                    self._keys("esc")
                    failures.append((label, "撤回菜单中没有‘撤回’，可能已超过撤回时间", "expired"))
                    continue
                # 识字范围包含聊天画面：单独一行「撤回」也可能是聊天内容，只认旁边有其他菜单项的那个。
                choices = [ln for ln in choices if any(abs(ln.center[0] - anchor.center[0]) <= 180 * sx
                                                        and abs(ln.center[1] - anchor.center[1]) <= 300 * sy
                                                        for anchor in anchors)]
                if len(choices) != 1:
                    raise UIError("无法确认右键菜单中的撤回选项，请到群里看一下")
                self.verify_header(rect, group_name)
                before_frame = self._grab(box)[0]
                before_lines = self.ocr.read(box, image=before_frame)
                self.gui.click(*choices[0].center)
                self._mark(f"点击撤回{label}")
                # 仅识别点击后新增窗口，不能把原来的右键菜单当确认框。
                confirm = self._wait_popup(windows, 1.0)
                if confirm:
                    new_windows = self._popups()
                    for handle in confirm[0]:
                        if handle not in new_windows:
                            continue
                        buttons = self.ocr.read(new_windows[handle][1])
                        log.info("点撤回后弹出小窗：%s", "；".join(ln.text for ln in buttons) or "没有文字")
                        button = next((ln for ln in buttons if normalize(ln.text) in RECALL_CONFIRM_BUTTONS), None)
                        if button:
                            self.verify_header(rect, group_name)
                            self.gui.click(*button.center)
                            break
                margin = max(30, location[3] - location[1])
                near = lambda ln: location[1] - margin <= ln.center[1] <= location[3] + margin
                had_notice = any("撤回了一条消息" in ln.text and near(ln) for ln in before_lines)
                notices_before = sum("撤回了一条消息" in ln.text for ln in before_lines)
                nearby_box = (box[0], max(box[1], location[1] - margin), box[2],
                              min(box[3], location[3] + margin))
                # 撤回要等服务器回应，消息不一定马上消失：隔一会儿再看，最多看 RECALL_VERIFY_SECONDS 秒
                ends = time.monotonic() + RECALL_VERIFY_SECONDS
                while True:
                    time.sleep(0.3)
                    self.verify_header(rect, group_name)
                    after = self._grab(box)[0]
                    after_lines = self.ocr.read(box, image=after)
                    has_notice = any("撤回了一条消息" in ln.text and near(ln) for ln in after_lines)
                    more_notices = sum("撤回了一条消息" in ln.text for ln in after_lines) > notices_before
                    # 原判据不变。整屏已确认新增提示时，局部识字不会改变结果。
                    # 没有新增提示且画面有变化时，仍要重新截取原位置核对（含引用和附件）。
                    recalled = (has_notice and not had_notice) or more_notices
                    if not recalled and differs(before_frame, after):
                        nearby_frame = self._grab(nearby_box)[0]
                        recalled = not self._locate_recall(nearby_box, nearby_frame, kind, value, auto_at, size)
                    if recalled or time.monotonic() >= ends:
                        break
                if self.cfg.recall_debug:
                    save_screen("recall-after")
                if not recalled:
                    raise UIError("点了撤回但没确认撤回成功，请到群里看一下")
                done.append(label)
                self._mark(f"确认撤回{label}")
            if failures:
                error = (f"已撤回：{'、'.join(done)}；" if done else "") + "未撤回：" + "；".join(
                    f"{label}（{why}）" for label, why, _ in failures)
                return RecallResult(False, error, done, failures[0][2])
            return RecallResult(True, recalled=done)
        except Exception as exc:  # noqa: BLE001  出错后不能继续操作其他消息
            try:
                self._keys("esc")
            except Exception:  # noqa: BLE001
                pass
            shot = save_screen("recall-error")
            try:
                lines = self.ocr.read(box) if box else []
                seen = "；".join(f"{ln.text}@({ln.x0},{ln.y0},{ln.x1},{ln.y1})" for ln in lines) or "没有识别到文字"
            except Exception:  # noqa: BLE001
                seen = "识字失败"
            log.warning("撤回失败：%s；消息区：%s（截图 %s）", exc, seen, shot, exc_info=True)
            remaining = [item[2] for item in items[current:]]
            failed = [f"{label}（{why}）" for label, why, _ in failures]
            if remaining:
                failed.append("、".join(remaining))
            detail = ("撤回被人工中止，请到群里确认撤回情况" if isinstance(exc, self.gui.FailSafeException)
                      else str(exc).replace("未发送", "未撤回"))
            error = (f"已撤回：{'、'.join(done)}；" if done else "") + \
                    (f"未确认撤回：{'；'.join(failed)}；" if failed else "") + detail
            return RecallResult(False, error, done, failure_reason(exc))
        finally:
            self._mark("结束")
            if timing := self.timing():
                log.info("撤回用时%s", timing)

    def _find_up(self, box, locate, before_page=None, shot=None, chat=None, sent_at: datetime | None = None,
                 image: bool = False, pages: int | None = None):
        """从最新消息往上一屏一屏地找。每屏等画面停稳再认（企业微信滚动有动画，没停稳就点会点到别的消息）。

        每次翻 page_notches 格，比聊天区矮、相邻两屏有重叠，不会有消息夹在两屏之间看不到。
        before_page()：每屏认之前做的检查；shot(n)：第 n 屏没找到时留截图（排查用）。
        chat：(群名, 是不是单聊)，记下这次往上翻了多少格，下次在这个聊天里找时往下滚够就行。
        sent_at：要找的消息是什么时候发的（本机时间）；某屏看到更早的时间分隔线就不再往上翻。
        image：找的是图片（以图找图，不识字）；这时为了看时间分隔线，只认聊天区正中那一竖条的字。
        pages：最多看几屏，不给按 config.ini 的 find_pages（核对按备注点开的群时只看几屏）；
               先回到最新消息时照样按 find_pages 算最远翻过多少格（发送程序刚启动、聊天停在上面很远时也回得来）。
        返回 (位置, 那一屏的截图)；没找到返回 (None, 最后一屏)；画面一直在动返回 (None, None)。
        """
        step = max(1, int(getattr(self.cfg, "page_notches", 3) or 3))
        most = self._find_pages()
        pages = min(pages, most) if pages else most
        if before_page:
            before_page()  # 滚轮之前先确认鼠标下面是企业微信，免得滚到盖在上面的别的程序
        self.gui.moveTo((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
        # 先回到最新消息：上次在这个聊天里找时可能往上翻了很多格、停在那里（撤回后、没发出时），往下滚得比那更多才回得来。
        # 记着上次翻了几格就按几格；没记着（发送程序刚启动、还没在这个聊天里找过）按最远的 step × (pages - 1) 格。
        # 这样最多看的屏数调大后，找近处的消息也不用每次多滚几十格（一格约 0.02 秒）
        farthest = step * (most - 1)
        left = self._left_up.get(chat, farthest) if chat is not None else farthest
        self._wheel(-max(RECALL_BOTTOM_NOTCHES, left + 5), fast=True)
        time.sleep(0.1)  # 滚轮发出后稍等动画开始，免得在还没动的时候就当成停稳了
        self._recall_seen, self._pages_seen = [], []
        frame = last = None
        still = 0  # 连着几次往上翻了画面都没动
        went_up = 0  # 这次往上翻了几格
        try:
            for page in range(pages):
                if before_page:
                    before_page()
                frame = self._settled(box, FIND_SETTLE)
                if frame is None:
                    return None, None
                if last is not None and not differs(frame, last):
                    # 往上翻了画面却没动：已经到最早的消息（也可能企业微信还在加载更早的，所以连着几次不动才停）。
                    # 和上一屏一模一样，不用再认一遍
                    still += 1
                    self._pages_seen.append(f"第{page + 1}屏 没动")
                    if still >= TOP_STILL_PAGES:
                        log.info("找消息：往上翻到第 %d 屏，聊天记录连着 %d 次没动，已经到最早的消息，不再往上翻",
                                 page + 1, still)
                        return None, frame
                else:
                    still, last = 0, frame
                    self._recall_seen, self._image_best = [], None
                    location = locate(frame)
                    if location:
                        if page >= 6:  # 原来最多看 6 屏；记一下翻到第几屏才找到，看 20 屏够不够、慢了多少
                            log.info("找消息：往上翻到第 %d 屏才找到", page + 1)
                        return location, frame
                    lines = self._recall_seen
                    if image:
                        # 找图片是以图找图、不识字，所以这屏不是「没认出字」；记一下最像的那块有多像。
                        # 为了还能看到时间分隔线，只认聊天区正中那一竖条的字
                        # （12-07 东北证券：引用图片，图就在第 1 屏却没对上，又白翻了 19 屏、42 秒）
                        best = "" if self._image_best is None else f"（最像 {self._image_best:.2f}）"
                        brief = f"图片没对上{best}"
                        lines = self._separator_lines(box, frame) if sent_at is not None else []
                    else:
                        brief = self._page_brief(lines)
                    self._pages_seen.append(f"第{page + 1}屏 {brief}")
                    if shot:
                        shot(page + 1)
                    passed = self._older_separator(box, lines, sent_at)
                    if passed:
                        log.info("找消息：第 %d 屏有时间分隔线「%s」，比要找的消息早，再往上都是更早的消息，不再往上翻",
                                 page + 1, passed)
                        return None, frame
                if page < pages - 1:
                    went_up += step  # 先记再滚：滚到一半出错也按滚完算，下次宁可多往下滚
                    self._wheel(step)
                    time.sleep(0.1)
            return None, frame
        finally:
            if chat is not None:
                self._left_up[chat] = went_up

    @staticmethod
    def _older_separator(box, lines: list[OcrLine], sent_at: datetime | None) -> str | None:
        """这一屏里有没有比 sent_at 早 SEPARATOR_MARGIN 秒以上的时间分隔线：有就返回那行字。

        分隔线下面的消息都不早于它；它上面的都早于它的下一分钟。要找的消息比它晚 3 分钟以上，就不可能在它上面。
        只认聊天区正中、整行只有时间的字（消息里说的「14:32」在左右两边的气泡里，不算）。"""
        if sent_at is None or not lines:
            return None
        width = box[2] - box[0]
        low, high = box[0] + SEPARATOR_SPAN[0] * width, box[0] + SEPARATOR_SPAN[1] * width
        now = _now()
        for ln in lines:
            if not low <= (ln.x0 + ln.x1) / 2 <= high:
                continue
            when = separator_time(ln.text, now)
            if when is not None and (sent_at - when).total_seconds() >= SEPARATOR_MARGIN:
                return ln.text
        return None

    def _separator_lines(self, box, frame) -> list[OcrLine]:
        """只认聊天区正中一竖条（SEPARATOR_STRIP）里的字，用来看有没有时间分隔线。
        碰到竖条左右边的字不要：那是左右两边气泡里被竖条截断的话，截出来的半句可能正好像「14:00」。"""
        width = box[2] - box[0]
        left, right = int(SEPARATOR_STRIP[0] * width), int(SEPARATOR_STRIP[1] * width)
        if right - left < 2:
            return []
        strip = (box[0] + left, box[1], box[0] + right, box[3])
        lines = self.ocr.read(strip, image=frame.crop((left, 0, right, frame.size[1])))
        edge = 4
        return [ln for ln in lines if ln.x0 > strip[0] + edge and ln.x1 < strip[2] - edge]

    def _find_pages(self) -> int:
        """找消息时最多看几屏：config.ini [ui] find_pages，没写或写错用 FIND_PAGES。"""
        try:
            return max(1, int(getattr(self.cfg, "find_pages", FIND_PAGES) or FIND_PAGES))
        except (TypeError, ValueError):
            return FIND_PAGES

    @staticmethod
    def _page_brief(lines: list[OcrLine]) -> str:
        """一屏从哪条到哪条（只记开头几个字），日志里看翻屏有没有漏掉中间的消息。"""
        if not lines:
            return "没认出字"
        rows = sorted(lines, key=lambda ln: (ln.y0, ln.x0))
        cut = lambda t: t if len(t) <= 10 else t[:10] + "…"  # noqa: E731
        return f"「{cut(rows[0].text)}」…「{cut(rows[-1].text)}」{len(rows)}行"

    def _recheck(self, box, frame, location, locate):
        """右键前再看一眼：画面还和找到时一样就用原来的位置；变了（还在滚动、来了新消息）就等停稳重新找，
        最多 3 次。找不准返回 None。

        画面别处变了、要点的那条消息和它上下一圈没变，也照常点：消息还在原地，点不错。
        真机 12-07 中鼎立天（客服电脑2）：三次复查画面都变了、三次找到的位置一模一样，最后没引用上；
        那段时间群里没有新消息，截图里也没有动图，最可能是滚动条停下后淡出这类和消息无关的变化。"""
        for attempt in range(3):
            now = self._grab(box)[0]
            if not differs(now, frame):
                return location
            changed = changed_box(frame, now)
            if spot_still(box, frame, now, location):
                log.info("找消息：右键前画面有变化（在 %s），要点的那条和它上下没变，照常点",
                         self._box_text(box, changed))
                return location
            log.info("找消息：右键前画面变了（在 %s），等停稳重新找", self._box_text(box, changed))
            frame = self._settled(box) if attempt < 2 else None
            location = locate(frame) if frame is not None else None
            if not location:
                return None
        return location

    @staticmethod
    def _box_text(box, changed) -> str:
        """日志里写变化的范围（换成屏幕坐标）。"""
        if not changed:
            return "看不出哪里"
        return f"({box[0] + changed[0]},{box[1] + changed[1]})-({box[0] + changed[2]},{box[1] + changed[3]})"

    def _wheel(self, notches: int, fast: bool = False) -> None:
        """滚轮滚几格：正数往上（看更早的消息），负数往下。一格发一次，不依赖程序怎么处理一次滚多格。

        fast：格与格之间只停 FAST_WHEEL_PAUSE 秒（平时每次操作后停 0.02 秒）。回到最新消息时用：往下滚过头没关系，
        没记着上次翻了几格时要滚 62 格，原来光滚就一秒多。"""
        pause = getattr(self.gui, "PAUSE", None) if fast else None
        if pause is not None:
            self.gui.PAUSE = min(pause, FAST_WHEEL_PAUSE)
        try:
            for _ in range(abs(notches)):
                self.gui.scroll(WHEEL_NOTCH if notches > 0 else -WHEEL_NOTCH)
        finally:
            if pause is not None:
                self.gui.PAUSE = pause

    def _chat_lines(self, box, frame) -> list[OcrLine]:
        """识字聊天区找消息。右边有群成员栏时只认分界线左边：成员栏里的名字不是聊天内容，
        和靠右的自己的消息在同一高度时会被拼成一行（真机 12-09）。"""
        right = panel_left(frame)
        if right is None:
            return self.ocr.read(box, image=frame)
        return self.ocr.read((box[0], box[1], box[0] + right, box[3]), image=frame.crop((0, 0, right, frame.size[1])))

    def _locate_recall(self, box, frame, kind, value, auto_at: list[str] | None = None, size: int | None = None):
        """要撤回的那条在哪。auto_at：引用别人的回复，企业微信在最前面自动加了「@名字」，聊天里显示成
        「@名字 回复」，只拿回复去比，短的就对不上（真机 12-23：12 个字的回复，30 天里 24 条引用回复有 13 条没找到）。"""
        if kind == "图片":
            return self._locate_image(box, frame, value)
        lines = self._chat_lines(box, frame)
        self._recall_seen = lines
        width = box[2] - box[0]
        own, wide = ([ln for ln in lines if ln.x0 >= box[0] + left * width] for left in (OWN_LEFT, OWN_LEFT_WIDE))
        if kind != "文字":
            return find_file_name(own, value.name, size)
        long = len(message_text(value)) >= LONG_TEXT
        # 引用别人的短回复，前面没有那个「@名字」的就是另一条（「好的」这种常有好几条），不能撤
        for at in ([auto_at] if auto_at else []) + ([None] if long or not auto_at else []):
            found = find_text_block(own, value, auto_at=at)
            if found is None and at:
                found = find_text_block(wide, value, auto_at=at)
            if found is None and long:
                found = find_text_block(lines, value, reach_right=box[0] + OWN_RIGHT * width, auto_at=at)
            if found:
                return found
        return None

    def _locate_image(self, box, frame, path, own: bool | None = True, tail: int | None = None,
                      step: float = IMAGE_STEP, peaks: int = IMAGE_PEAKS):
        """聊天里先量图，贴着上下沿的只比露出的部分，没对上再按多种宽度找整张。
        own：只找自己这边（右侧）发的；False：只找别人（左侧）发的；
        None：不分左右（核对输入框里引用条的缩略图）。tail：只拿缩好的图最下面这么多像素去找（上面被挡住时）；
        step、peaks：粗找每步放大几倍、没对上时在最像的几个宽度附近细找。"""
        self._image_best = 0.0  # 12-16 2 号机核对引用条时，如果图露得太少就返回，不能留下刚才在聊天里找到的分数
        try:
            import cv2
            import numpy as np
        except ImportError:
            return None
        # cv2.imread 在 Windows 上打不开带中文的路径，先读成字节再解码。
        try:
            source = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        except OSError:
            return None
        if source is None or source.shape[0] < 2 or source.shape[1] < 2:
            return None
        rgb = np.asarray(frame.convert("RGB"))
        screen = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        if own is None and tail and (thumb := _bar_thumbnail(screen)):
            self._image_best = _bar_score(source, screen, thumb)
            if self._image_best < RECALL_IMAGE_SCORE:
                return None
            x, y = box[0] + thumb.x, box[1] + thumb.y
            return x, y, x + thumb.width, y + thumb.visible
        # 真机 12-16：宽图占聊天区 568/963，量不到外框时也要搜到。输入框仍只搜半屏。
        half = screen.shape[1] // 2
        limit = half if own is None else screen.shape[1] * 2 // 3
        side = int(screen.shape[1] * OWN_LEFT)
        top, bottom, blocks = _chat_blocks(rgb, screen) if own is not None else (0, screen.shape[0], [])
        scored: dict[tuple, tuple[float, tuple[int, int, int, int] | None]] = {}

        def compare(area, template, cut_top=0, cut_bottom=0):
            contrast = np.std(template)
            if contrast <= IMAGE_FLAT:
                return None
            # 真机 12-16：聊天里的深色顶栏比细边线宽得多。边缘主导分数时，先找里面的内容，再连边核对。
            if template.shape[0] >= 4:
                # 下半截被挡住时，顶栏仍按完整高度算。
                dy = round((template.shape[0] + cut_top + cut_bottom) * (0.03 if own is None else 0.15))
                dx = max(1, round(template.shape[1] * 0.03))
                rows = slice(max(1, dy - cut_top), -max(1, dy - cut_bottom))
                inner = template[rows, dx:-dx]
                inner_contrast = np.std(inner)
                if inner_contrast < contrast * (0.5 if own is None else 0.7):
                    if inner_contrast <= IMAGE_FLAT:
                        return None
                    scores = cv2.matchTemplate(area[rows, dx:-dx], inner, cv2.TM_CCOEFF_NORMED)
                    if scores.max() >= RECALL_IMAGE_SCORE:
                        np.minimum(scores, cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED), out=scores)
                    return scores
            return cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED)

        def check_block(x, y, w, shown):
            """先按实测宽度核对，再试附近几列。只在量到的块边上找，不跨到另一侧。"""
            pad = CHAT_SLOP
            # 12-16 审查：被截的图离分隔线或底边差一两行也算贴边，不能因此整张放弃。
            near_top, near_bottom = y - top <= pad, bottom - (y + shown) <= pad
            edge = near_top or near_bottom
            y0, y1 = max(top, y - pad), min(bottom, y + shown + pad)
            for width in sorted(range(max(40, w - pad), w + pad + 1), key=lambda n: abs(n - w)):
                height = round(width * source.shape[0] / source.shape[1])
                if height < CHAT_MIN_HEIGHT or shown * 3 < height:  # 至少露出三分之一
                    continue
                if height > shown + pad and not edge:
                    continue
                if shown > height + pad and width != w:  # 大块粘连，只按量到的宽度找整图
                    continue
                x0 = max(side if own else 0, x - pad, x + w - width - pad)
                x1 = x + min(w, width) + pad
                if not own:
                    x1 = min(x1, side - 1 + width)
                area = screen[y0:y1, x0:x1]
                if width > area.shape[1]:
                    continue
                # 缩图本身也可能取整到另一行。若上方粘了别的内容，按等比高度在块内上下找。
                heights = [height]
                if 0 < abs(height - shown) <= pad:
                    heights.append(shown)
                for h in heights:
                    # 贴边时，未截断的一端也可能量偏。少取几行，在上下各几行内对齐这一端。
                    visible = h
                    if edge and h > shown:
                        visible = max(shown - pad, CHAT_MIN_HEIGHT, (h + 2) // 3)
                    if visible > area.shape[0]:
                        continue
                    cut_top = h - visible if near_top else 0
                    cut_bottom = h - visible - cut_top
                    template = cv2.resize(source, (width, h), interpolation=cv2.INTER_AREA)[cut_top:cut_top + visible]
                    scores = compare(area, template, cut_top, cut_bottom)
                    if scores is None:
                        continue
                    _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
                    left = box[0] + x0 + dx
                    upper = y if cut_top else y0 + dy
                    lower = y + shown if cut_bottom else y0 + dy + visible
                    scored[(x, y, width, h)] = (score, (left, box[1] + upper, left + width, box[1] + lower))
                    if score >= CHAT_CLEAR_SCORE:
                        return

        later = []
        for x, y, w, shown in blocks:
            if (x >= side) != own:
                continue
            # 半屏内的整图量得不准时，优先保留原粗找的命中位置。
            height = round(w * source.shape[0] / source.shape[1])
            if w <= half and y - top > CHAT_SLOP and bottom - (y + shown) > CHAT_SLOP and shown != height:
                later.append((x, y, w, shown))
            else:
                check_block(x, y, w, shown)
        score, spot = max(scored.values(), key=lambda s: s[0], default=(-1.0, None))
        if score >= RECALL_IMAGE_SCORE:
            self._image_best = score
            return spot

        def look(width: int, near: tuple[int, int, int, int] | None = None) -> float:
            """把原图缩到这么宽，在聊天区（给了 near 就只在它附近）找最像的一块：返回有多像（0~1），顺便记下在哪。"""
            if own is not None and near is not None and (width, None) in scored:
                return scored[(width, None)][0]  # 这个宽度已搜过整屏，不必再搜其中一块
            key = (width, near)
            if key in scored:
                return scored[key][0]
            height = round(width * source.shape[0] / source.shape[1])
            score, spot = -1.0, None
            if tail and height > tail:
                shown = tail
            else:
                shown = height
            # 只比左边缘在目标一侧的位置，省掉另一侧的整屏搜索。
            x0 = side if own else 0
            x1 = side - 1 + width if own is False else screen.shape[1]
            y0, y1 = top, bottom
            if near is not None:  # 细找：只在粗找找到的位置附近找，快得多
                margin = SPOT_MARGIN + width // 10
                x0, y0 = max(x0, near[0] - margin), max(top, near[1] - margin)
                x1, y1 = min(x1, near[0] + width + margin), min(bottom, near[1] + shown + margin)
            area = screen[y0:y1, x0:x1]
            if (2 if own is None else CHAT_MIN_HEIGHT) <= shown <= area.shape[0] and width <= area.shape[1]:
                template = _image_tail(source, width, height, shown)
                scores = compare(area, template)
                if scores is not None:
                    # 真机 12-16：回复气泡里还嵌着同一张小图。四周都缩在另一个大块里的不算独立消息。
                    for x, y, w, h in blocks:
                        if width + 2 * CHAT_INSET <= w and shown + 2 * CHAT_INSET <= h:
                            cv2.rectangle(scores, (x - x0 + CHAT_INSET, y - y0 + CHAT_INSET),
                                          (x - x0 + w - width - CHAT_INSET, y - y0 + h - shown - CHAT_INSET),
                                          -1, cv2.FILLED)
                    _, score, _, point = cv2.minMaxLoc(scores)
                    spot = (box[0] + x0 + point[0], box[1] + y0 + point[1],
                            box[0] + x0 + point[0] + width, box[1] + y0 + point[1] + shown)
            scored[key] = (score, spot)
            return score

        coarse = image_widths(limit, step=step)
        wide_step = 1 + (step - 1) / 2
        if own is not None and coarse:
            # 宽图相邻两档能差四十多列，白底细字在两端都可能不到 0.4。中间再比一次。
            if round(coarse[-1] * wide_step) < limit:
                coarse.append(limit)
            coarse += [(a + b) // 2 for a, b in zip(coarse, coarse[1:]) if b > half]
        ranked = sorted(coarse, key=look, reverse=True)
        if not ranked or look(ranked[0]) < RECALL_IMAGE_SCORE:
            for block in later:
                check_block(*block)
        matched = any(score >= RECALL_IMAGE_SCORE for score, _ in scored.values())
        for peak in ranked[:peaks]:
            if look(peak) < IMAGE_PROMISING:
                break
            wide = own is not None and peak > half
            if matched:
                if not wide or look(peak) < RECALL_IMAGE_SCORE:
                    break
                widths = range(max(40, peak - CHAT_SLOP), min(limit, peak + CHAT_SLOP) + 1)
            else:
                widths = image_widths(limit, peak, wide_step if wide else step)
            spot = scored[(peak, None)][1]
            near = (spot[0] - box[0], spot[1] - box[1], spot[2] - box[0], spot[3] - box[1])
            # 宽图从峰值往两边找，找到清楚的整图就停。输入框仍查完原来的几个峰。
            best = look(peak)
            if wide:
                widths = sorted(widths, key=lambda n: abs(n - peak))
            for width in widths:
                best = max(best, look(width, near))
                if wide and width >= peak + CHAT_SLOP and best >= CHAT_CLEAR_SCORE:
                    break
            if wide and best >= RECALL_IMAGE_SCORE:
                break
        score, spot = max(scored.values(), key=lambda s: s[0], default=(-1.0, None))
        self._image_best = max(score, 0.0)
        if own is None and tail and spot:
            w, h = spot[2] - spot[0], spot[3] - spot[1]
            part = "底部" if round(w * source.shape[0] / source.shape[1]) > h else "整张"
            log.info("引用：未量到缩略图框，按原图比例搜%s %d×%d，相似度 %.3f", part, w, h, self._image_best)
        return spot if score >= RECALL_IMAGE_SCORE else None

    # ---- 引用 ----

    def _quote(self, rect: Rect, name: str, quote) -> str | None:
        """在聊天里找到要引用的那条消息，右键点「引用」，核对输入框里的引用条就是这条。

        引用上了返回 None（之后填回复、按发送键，发出去的就是引用回复）；没做到返回原因，调用方改成
        在回复开头写明引用的话。每次点之前都核对群名；找不准就不点，引用条上的原话对不上就去掉，绝不引用错别的消息。

        真机 12-03：往上翻屏后企业微信还在滚动时就截图找，右键时画面已经往下挪了一条，点中了上面那条；
        现在等聊天区停稳再找、右键前再确认画面没动。引用条出现在输入框里（工具栏下面），只显示原话、
        不显示是谁发的；引用别人的消息时企业微信还会在输入框里自动加「@名字」。
        """
        kind = quote.msg_type
        if kind == "text":
            value = quote.content
        elif kind == "file":
            value = quote.filename
        elif kind == "image":
            value = quote.image
        else:
            return "这类消息发送电脑认不出来"
        if not value:
            return "图片没下载下来，认不出是哪张" if kind == "image" else "原消息没有内容可以比对"
        self._quote_at, self._quote_nearby = None, []
        self._quote_rest = rect.point(self.cfg.input_x, self.cfg.input_y)  # 鼠标停在这里不弹东西：平时粘贴就点这里
        box = self._chat_box(rect)
        compose = self._compose_box(rect)
        locate = lambda frame: self._locate_quote(box, frame, quote, value)  # noqa: E731
        location, frame = self._find_up(box, locate, shot=lambda n: self._quote_shot(f"quote-page{n}"),
                                        chat=(name, bool(self._single)), sent_at=local_time(quote.sent_at),
                                        image=kind == "image")
        self._mark("查找引用的消息")
        if frame is None:
            return "聊天记录一直在滚动，没法确定原消息的位置"
        if not location:
            self._quote_shot("quote-notfound")
            log.info("引用：往上 %d 屏内都没找到要引用的消息；各屏：%s", len(self._pages_seen), "；".join(self._pages_seen))
            return "聊天里最近几屏没找到这条消息"
        self._quote_shot("quote-found")
        self.verify_header(rect, name)
        # 输入框那块、右键菜单都是窄条：按搜索结果区的放大倍数识字（快办法，同核对标题）。识字组件默认把短边放大到
        # 736 像素，高约 160 像素的输入框要放大 4.6 倍、一次一秒多（真机 12-18 三台引用中位 15 秒里识字占 10.5 秒）；
        # 快办法没认准时，下面照旧用原来的办法再认一遍，核对的标准不变
        like = self._like(rect)
        base = self._grab(compose)[0]
        base_texts = {normalize(ln.text) for ln in self.ocr.read(compose, image=base, like=like)}
        # 右键前再看一眼：画面还和找到时一样（没在滚动、没有新消息把它顶上去），不一样就停稳了重新找
        location = self._recheck(box, frame, location, locate)
        if not location:
            return "聊天记录在动（可能来了新消息），这次没找准原消息"
        if kind == "text":
            self._quote_nearby = self._lines_nearby(location, value)
        # 避开消息里的「@名字」：右键点在上面不弹菜单（真机 12-04 广州公交群连着 6 次引用失败）
        x, y = click_spot(self._recall_seen if kind != "image" else [], location,
                          mention_names(value) if kind == "text" else None)
        self._ensure_front(rect, [(x, y)])  # 右键前确认那条消息上面没盖着别的程序的窗口
        before = self._popups()
        was = self._grab(box)[0]
        self.gui.rightClick(x, y)
        popup = self._wait_popup(before, MENU_WAIT)
        time.sleep(0.1)  # 菜单弹出后稍等它画完再识字
        self._quote_shot("quote-menu")
        windows = self._popups()
        menus = [windows[h][1] for h in popup[0] if h in windows] if popup else []
        sx, sy = rect.width / DEFAULT_WINDOW_SIZE[0], rect.height / DEFAULT_WINDOW_SIZE[1]
        ranges = menus + [(int(x - 300 * sx), int(y - 450 * sy), int(x + 300 * sx), int(y + 450 * sy))]
        area = (min(b[0] for b in ranges), min(b[1] for b in ranges), max(b[2] for b in ranges), max(b[3] for b in ranges))

        def in_menu(ln: OcrLine) -> bool:
            return any(b[0] <= ln.center[0] <= b[2] and b[1] <= ln.center[1] <= b[3] for b in menus)

        def items(menu: list[OcrLine]) -> tuple[list[OcrLine], list[OcrLine]]:
            anchors = [ln for ln in menu if normalize(ln.text) in MENU_ANCHORS]
            choices = [ln for ln in menu if normalize(ln.text) in QUOTE_MENU]
            if menus:
                # 菜单是单独的小窗口：只认窗口里的那一项，聊天内容里正好有「引用」两个字也不会点错
                return [ln for ln in anchors if in_menu(ln)], [ln for ln in choices if in_menu(ln)]
            # 万一这个版本把菜单画在主窗口里：只认旁边还有别的菜单项的那个
            return anchors, [ln for ln in choices if any(a is not ln and abs(ln.center[0] - a.center[0]) <= 180 * sx
                                                         and abs(ln.center[1] - a.center[1]) <= 300 * sy for a in anchors)]

        if menus:
            # 菜单是单独的小窗口，只认它里面的项：直接只认菜单那块，用快办法。原来先大范围识字再只留菜单里的，
            # 真机 12-11~12-18 三台 387 条引用里 357 次大范围没认出「引用」、又只认菜单那块重认一遍，白花一秒多
            menu_box = (min(b[0] for b in menus), min(b[1] for b in menus), max(b[2] for b in menus), max(b[3] for b in menus))
            anchors, choices = items(self.ocr.read(menu_box, like=like))
        else:
            anchors, choices = items(self.ocr.read(area))
        log.info("引用：右键菜单里认出：%s", "、".join(ln.text for ln in anchors + choices) or "没有")
        if kind == "image" and not menus and not anchors:
            # 真机 12-16 2 号机两次右键后没认出菜单，连只认菜单那一步也没走。大范围识字期间若新弹出了窗口，只再认它。
            menus = [bounds for h, (_, bounds) in self._popups().items() if h not in before]
            log.info("引用：图片右键后补查，发现 %d 个新窗口", len(menus))
        if menus and len(choices) != 1:
            # 真机 12-03 虚拟机：菜单截图里「引用」明明在，识字却漏了（只认出复制、转发、收藏、翻译）。
            # 稍等菜单画完，只认菜单那一块、按原来的办法（放大更多）再认一次
            time.sleep(0.2)
            menu_box = (min(b[0] for b in menus), min(b[1] for b in menus), max(b[2] for b in menus), max(b[3] for b in menus))
            anchors, choices = items(self.ocr.read(menu_box))
            log.info("引用：只认菜单那块，认出：%s", "、".join(ln.text for ln in anchors + choices) or "没有")
        if not anchors or len(choices) != 1:
            if menus or anchors:  # 什么都没弹出来时不按 Esc：真机 12-04 这时按 Esc 企业微信缩进了托盘
                self._keys("esc")
            return "右键菜单里没认出「引用」" if anchors else "右键后没认出菜单"
        self.verify_header(rect, name)
        self.gui.click(*choices[0].center)
        # 「引用」那一项可能正好盖在别人消息的引用块上：点完鼠标停在那里，企业微信弹出原消息的大浮框，盖住输入框，
        # 认不出引用条也去不掉（真机 12-23 重庆医药群：一条回复连着 6 次没发出）。马上把鼠标挪到输入框里
        self.gui.moveTo(*self._quote_rest)
        self._mark("点引用")
        self._quote_area = (compose, base)  # 从这里起输入框上可能有引用了，没发出要去掉
        # 单聊、引用这个号自己发的：引用条是空的，改在聊天里核对右键的是哪条（图片 0.9.39 起也这样，泡泡 #99）
        blank = self._single or bool(quote.from_self)
        lines = self._wait_quote(compose, base, base_texts, quote, like,
                                 (lambda: self._picked_right(box, was, location, locate, quote, value)) if blank else None)
        self._quote_shot("quote-set")
        if lines is not None:
            if lines:
                log.info("引用：输入框里出现了引用：%s", "；".join(f"{ln.text}@({ln.x0},{ln.y0})" for ln in lines))
            return None
        # 没等到对得上的引用条：可能是没引用上，也可能引用错了那条、或者出来得太晚——都去掉，改成在开头写明引用的话；
        # 去不掉（输入框和点「引用」前不一样）就不发，免得引用错
        if not self._drop_quote():
            raise UIError("点了「引用」后没认出输入框里的引用是不是要引用的那条，也没能去掉，未发送。"
                          "请到发送电脑上看一下企业微信的输入框，把引用点掉")
        return "点了「引用」后输入框里没出现这条消息的引用"

    def _lines_nearby(self, location, content: str) -> list[str]:
        """右键前那一屏里，要引用的那条以外的各行字：引用条只露出几个字时，看别的消息是不是也对得上。

        长消息只按开头 QUOTE_HEAD 个字找（quote_target），location 下面接着的各行还是它自己的，到第一行不是原话的为止。"""
        full = drop_at_alias(message_text(content))
        own = len(message_text(content)) > QUOTE_HEAD
        nearby = []
        for ln in sorted(self._recall_seen, key=lambda ln: (ln.y0, ln.x0)):
            x, y = ln.center
            if location[0] <= x <= location[2] and location[1] <= y <= location[3]:
                continue
            text = drop_at_alias(message_text(ln.text))
            if own and y > location[3]:
                if text in full or close_inside(text, full):
                    continue
                own = False
            nearby.append(text)
        return nearby

    def _settled(self, box, timeout: float = QUOTE_SETTLE):
        """等这块画面停下来（滚动动画放完）：隔一小会儿连续两次截图一样才算停稳，返回停稳后的截图；一直在动返回 None。"""
        frame = self._grab(box)[0]
        deadline = time.monotonic() + timeout
        while True:
            time.sleep(0.12)
            now = self._grab(box)[0]
            if not differs(now, frame):
                return now
            if time.monotonic() >= deadline:
                return None
            frame = now

    def _picked_right(self, box, was, location, locate, quote, value) -> bool:
        """引用条是空的、看不到原话时，改在聊天里核对引的是不是这条。was：右键前一刻的聊天区。

        真机 12-22 客服电脑2 测试群：单聊里、引用这个号自己发的，输入框里只有一条 8 像素高的空灰条，放什么字都不显示原话，
        剪贴板里也没有；带着它发出去，会话存档里是真引用、引的就是右键的那条。所以这里核对右键点中的是哪条：
        ①右键过的那条会一直选中着、蒙上一层蓝，变蓝的得是要引用的那条；②点完再找一遍，那条还在原来的位置（右键时聊天没有挪动）；
        ③那条的字和原话对得上，比平时严（没有引用条可以再对一遍）。有一样对不上就不带引用。"""
        frame = self._settled(box)
        if frame is None:
            log.info("引用：引用条是空的，聊天区一直在动，没法核对引的是哪条")
            return False
        if not spot_marked(box, was, frame, location):
            log.info("引用：引用条是空的，聊天里选中的不是要引用的那条")
            return False
        if quote.msg_type == "image":
            # 选中的图蒙着一层蓝，拿原图再找一遍找不准：看那块画面挪没挪，再拿原图一格一格核对右键前的那张
            if not spot_held(box, was, frame, location):
                log.info("引用：引用条是空的，点完再看，那张图不在原来的位置")
                return False
            if not self._surely_picture(box, was, location, value):
                return False
            log.info("引用：引用条是空的（单聊、引用自己发的都这样），聊天里右键选中的就是要引用的那张图")
            self._notes.append("引用条是空的，按聊天里右键的那张图核对")
            return True
        again = locate(frame)
        if not again or any(abs(a - b) > SPOT_SLACK[i % 2] for i, (a, b) in enumerate(zip(again, location))):
            log.info("引用：引用条是空的，点完再找，那条不在原来的位置：%s，原来 %s", again, location)
            return False
        if quote.msg_type == "text":
            inside = [ln for ln in self._recall_seen
                      if again[0] <= ln.center[0] <= again[2] and again[1] <= ln.center[1] <= again[3]]
            if not surely_same("".join(ln.text for ln in self._rest_of_long(inside, value)), value):
                log.info("引用：引用条是空的，聊天里那条和原话不够像，说不准是不是它")
                return False
            if self._more_in_bubble(box, frame, inside, quote):
                log.info("引用：引用条是空的，聊天里那条除了原话还有别的字，不是它")
                return False
        log.info("引用：引用条是空的（单聊、引用自己发的都这样），聊天里右键选中的就是要引用的那条")
        self._notes.append("引用条是空的，按聊天里右键的那条核对")
        return True

    def _surely_picture(self, box, shot, location, path) -> bool:
        """聊天里 location 那张图就是原图 path：引用条看不到缩略图、只能靠它核对时用，比找图时严。"""
        import cv2
        import numpy as np

        try:
            source = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        except OSError:
            return False
        if source is None:
            return False
        area = tuple(v - box[i % 2] for i, v in enumerate(location))
        share, cells = same_picture(source, np.asarray(shot.crop(area).convert("L")))
        ok = cells >= 3 and share >= SAME_CELL_SHARE
        log.info("引用：聊天里那张图和原图比了 %d 格，对上 %.2f%s", cells, share, "" if ok else "，说不准是不是它")
        return ok

    def _rest_of_long(self, inside, content: str) -> list[OcrLine]:
        """聊天里对上原话的那几行。长消息只按开头找，框住的可能差最后一行：同一气泡里接着的行补上，够比的字数为止。"""
        lines = sorted(inside, key=lambda ln: (ln.y0, ln.x0))
        if not lines or len(message_text(content)) <= QUOTE_HEAD:
            return lines
        height = sorted(ln.y1 - ln.y0 for ln in lines)[len(lines) // 2]
        for ln in sorted(self._recall_seen, key=lambda ln: (ln.y0, ln.x0)):
            if len(message_text("".join(x.text for x in lines))) >= QUOTE_HEAD + 10:
                break
            last = lines[-1]
            if ln not in lines and ln.y0 > last.y0 and ln.y0 - last.y1 < LINE_GAP * height and ln.x0 < last.x1 and ln.x1 > last.x0:
                lines.append(ln)
        return lines

    def _more_in_bubble(self, box, frame, inside, quote) -> bool:
        """对上原话的那几行（inside）紧挨着的上下还有没有别的字：有就是另一条更长的消息，原话只是其中一段。
        引用块里的字不算；长消息只比了开头，下面接着的是它自己的。"""
        top, bottom = min(ln.y0 for ln in inside), max(ln.y1 for ln in inside)
        left, right = min(ln.x0 for ln in inside), max(ln.x1 for ln in inside)
        near = LINE_GAP * sorted(ln.y1 - ln.y0 for ln in inside)[len(inside) // 2]
        long = len(message_text(quote.content)) > QUOTE_HEAD
        return any(ln not in inside and ln.x0 < right and ln.x1 > left
                   and (0 <= top - ln.y1 + near / 2 < near * 1.5 or not long and 0 <= ln.y0 - bottom + near / 2 < near * 1.5)
                   and not _quote_line_kind(box, frame, ln, bool(quote.from_self)) for ln in self._recall_seen)

    def _wait_quote(self, compose, base, base_texts, quote, like=None, on_blank=None) -> list[OcrLine] | None:
        """点「引用」后等输入框里出现这条消息的引用条。对上了返回新出现的字；等不到或对不上返回 None。

        like：先用快办法识字（base_texts 也是快办法认的，见 _quote）；没对上再按原来的办法认同一张，
        两种都对不上才算这张对不上。引用图片不再认第二遍：核对靠比缩略图，认字认不出图片。
        on_blank：引用条可能一直是空的时（单聊、引用自己发的）给，引用条空了 BLANK_SURE 秒就由它核对，对上了返回空列表。"""
        deadline = time.monotonic() + QUOTE_WAIT
        seen: list[OcrLine] = []
        slow_base = None  # 按原来的办法认出的输入框原有的字（要用时才认）
        blank_since = None  # 从什么时候起引用条是空的

        while True:
            now = self._grab(compose)[0]
            if on_blank is not None and blank_bar(now, base):
                blank_since = blank_since or time.monotonic()
                if time.monotonic() - blank_since >= BLANK_SURE:
                    return [] if on_blank() else None
                time.sleep(0.1)
                continue
            blank_since = None
            if differs(now, base):
                time.sleep(0.15)  # 引用条出来后稍等它画完再识字
                shot = self._grab(compose)[0]
                seen = [ln for ln in self.ocr.read(compose, image=shot, like=like) if normalize(ln.text) not in base_texts]
                if self._looks_quoted(seen, quote, (compose, shot)):
                    return seen
                if like is not None and quote.msg_type != "image":
                    if slow_base is None:
                        slow_base = {normalize(ln.text) for ln in self.ocr.read(compose, image=base)}
                    seen = [ln for ln in self.ocr.read(compose, image=shot) if normalize(ln.text) not in slow_base]
                    if self._looks_quoted(seen, quote, (compose, shot)):
                        if "引用条识字用了慢办法" not in self._notes:
                            self._notes.append("引用条识字用了慢办法")
                        return seen
            if time.monotonic() >= deadline:
                log.info("引用：点「引用」后输入框里新出现的字：%s（和要引用的那条对不上）",
                         "；".join(f"{ln.text}@({ln.x0},{ln.y0})" for ln in seen) or "没有")
                return None
            time.sleep(0.2)

    def _locate_quote(self, box, frame, quote, value):
        """要引用的消息在聊天里的位置。原话里有表情（存档写成「[抱拳]」，聊天里是图）的短消息，带着表情码对不上时，
        去掉表情码再找，那条的字旁边要真有表情图才算（没有表情的「好的」是另一条）。"""
        found = self._locate_words(box, frame, quote, value)
        if found or quote.msg_type != "text":
            return found
        bare = _without_faces(value)
        if bare == value or not _letter_count(message_text(bare)):
            return None
        seen = left = self._recall_seen
        found = self._locate_words(box, frame, quote, bare, lines=left)
        while found and not beside_face(box, frame, found):
            log.info("引用：(%d,%d)-(%d,%d) 的字对得上，旁边却没有表情，不是要引用的那条", *found)
            rest = [ln for ln in left if not (found[0] <= ln.center[0] <= found[2] and found[1] <= ln.center[1] <= found[3])]
            found = self._locate_words(box, frame, quote, bare, lines=rest) if len(rest) < len(left) else None
            left = rest
        self._recall_seen = seen
        return found

    def _locate_words(self, box, frame, quote, value, lines=None):
        """别人发的在左边，这个号自己发的在右边；同样的话有几条时取最下面（最新）的。lines：这一屏已经认好的字。"""
        own = bool(quote.from_self)
        if quote.msg_type == "image":
            found = self._locate_image(box, frame, value, own=own)
            if found:
                log.info("引用：在 (%d,%d)-(%d,%d) 找到要引用的图片", *found)
            return found
        lines = self._chat_lines(box, frame) if lines is None else lines
        self._recall_seen = lines
        threshold = box[0] + OWN_LEFT * (box[2] - box[0])
        heads = [ln for ln in lines if (ln.x0 >= threshold) == own]
        target = quote_target(value) if quote.msg_type == "text" else None
        while heads:
            side = heads if own else heads + row_tails(lines, heads, threshold)
            # 企业微信有时把 @ 某人显示成「@名字(名字)」，存档原话里没有括号：两边都去掉括号再比
            found = (find_text_block(side, target, fold=drop_at_alias) if target is not None
                     else find_file_name(side, value, quote.size))
            if not found:
                break
            inside = [ln for ln in side if found[0] <= ln.center[0] <= found[2] and found[1] <= ln.center[1] <= found[3]]
            skipped = [(ln, why) for ln in inside if any(ln is head for head in heads)
                       and (why := _quote_line_kind(box, frame, ln, own))]
            if skipped:
                for ln, why in skipped:
                    log.info("引用：跳过%s里的同样文字 (%d,%d)", why, ln.x0, ln.y0)
                    heads.remove(ln)
                continue  # 同一屏上面还可能有真正的原话
            if target is not None and len(drop_at_alias(message_text(target))) <= QUOTE_EXACT:
                # 短消息差一个字就可能是另一条：要一字不差
                seen = drop_at_alias(message_text("".join(ln.text for ln in in_reading_order(inside))))
                if seen != drop_at_alias(message_text(target)):
                    return None
            log.info("引用：在 (%d,%d)-(%d,%d) 找到要引用的消息", *found)
            return found
        if own and target is not None and len(message_text(target)) >= LONG_TEXT:
            # 自己发的长消息占满气泡，左边缘可能越过 OWN_LEFT：同撤回，认最右边伸得够远的那块
            lines = [ln for ln in lines if not _quote_line_kind(box, frame, ln, own)]
            found = find_text_block(lines, target, reach_right=box[0] + OWN_RIGHT * (box[2] - box[0]), fold=drop_at_alias)
            if found:
                log.info("引用：在 (%d,%d)-(%d,%d) 找到自己发的长消息", *found)
            return found
        return None

    def _looks_quoted(self, lines: list[OcrLine], quote, seen=None) -> bool:
        """引用条上的原话（文件名）对得上要引用的那条。seen：(输入框那块的位置, 截图)，引用图片时比画面用。

        引用条只显示原话、不显示是谁发的；企业微信自动加的「@名字」那行不算（名字对上说明不了引用对了），
        只把它记下来，填回复时不再重复 @ 这个人。
        """
        def joined(rows: list[OcrLine]) -> str:
            return drop_at_alias(message_text("".join(ln.text for ln in sorted(rows, key=lambda ln: (ln.y0, ln.x0)))))

        if quote.msg_type == "image":
            # 图片的引用条是一张缩略图，上面没有「图片」两个字，认出的字是图里的字或者什么都没有
            # （真机 12-08 嗨学网、中意人寿-数仓AI：引用对了，却因为认不出「图片」被当成对不上删掉）。
            # 拿原图在输入框那块里比画面，对上了才算；以「@」开头的那行是企业微信自动加的 @
            ats = [ln for ln in lines if normalize(ln.text).startswith("@")]
            ok = seen is not None and self._bar_image(seen[0], seen[1], quote)
            if ok and ats:
                self._quote_at = normalize(ats[0].text)[1:] or None
            return ok
        is_text = quote.msg_type == "text"
        plain = lambda t: drop_at_alias(message_text(t))  # noqa: E731
        full = plain(quote.content if is_text else quote.filename or "")
        names = sorted((n for n in map(message_text, mention_names(quote.content)) if n), key=len, reverse=True) if is_text else []
        # 只比说的话，不比 @ 的名字（见 _drop_names）；只 @ 了人、没说话的，整条一字不差才算
        # （太长的多半是手打的「@名字」后面没留空格，整句都被当成了名字，照平常的比）
        said = _drop_names(full, names)
        exact = is_text and len(said) <= QUOTE_EXACT
        only_names = is_text and not _letter_count(said) and len(full) <= 2 * QUOTE_CHECK
        if not _letter_count(said):
            said, exact = full, False
            names = names if only_names else []
        head = said[:QUOTE_CHECK]
        if not head:
            return False
        # 原话每一段（按换行分）：引用条只显示长消息的最后一段时，看到的是某一段的结尾
        ends = [said] + ([_drop_names(plain(part), names) for part in quote.content.split("\n")] if is_text else [])
        auto = plain("@" + (getattr(quote, "sender_name", "") or ""))  # 企业微信引用别人时自动加的
        ats = [ln for ln in lines if normalize(ln.text).startswith("@")]
        autos = [ln for ln in ats if len(auto) > 1 and plain(ln.text) == auto]

        def matches(rows: list[OcrLine]) -> bool:
            """引用条上看得到的字对得上原话。只显示了一部分的（真机 12-04：末尾截断成「..」、长消息只显示其中一段）：
            截断的至少 QUOTE_TRUNCATED 个字且是原话开头；是原话某一段的结尾也至少 QUOTE_TRUNCATED 个字
            （真机 12-08 思摩尔：72 个字的消息，引用条只有「度怎么在中间的位置」）；其余至少 QUOTE_CHECK 个字，
            识字认错一两个字也算（真机 12-08 三花：「CLI」认成「CLl」）；更短的看 glimpse。"""
            raw = [plain(ln.text) for ln in sorted(rows, key=lambda ln: (ln.y0, ln.x0))]
            text, shown = _drop_names(joined(rows), names), [_drop_names(t, names) for t in raw]
            if exact:  # 短消息差一个字就可能是另一条，也不能只是另一条里的一段
                return said in shown or text == said
            for row in shown:  # 露出来的和同一屏别的消息一字不差、和原话却差几个字：引的是那一条
                cut = row.rstrip(".…。·")
                if _letter_count(cut) >= QUOTE_TRUNCATED and cut not in said and any(
                        cut in t or t in cut and _letter_count(t) >= QUOTE_TRUNCATED
                        for t in (_drop_names(t, names) for t in self._quote_nearby)):
                    return False
            if head in text or len(said) > QUOTE_EXACT and close_inside(head, text):
                return True
            if len(said) <= QUOTE_EXACT:
                return False
            for row in shown + ([text] if len(rows) > 1 else []):
                cut = row.rstrip(".…。·")
                if len(cut) >= QUOTE_TRUNCATED and (cut != row and said.startswith(cut)
                                                    or any(e.endswith(row) for e in ends if e)):
                    return True
                if len(cut) >= QUOTE_CHECK and (cut in said or close_inside(cut, said)):
                    return True
            return is_text and glimpse(raw, shown)

        def glimpse(raw: list[str], shown: list[str]) -> bool:
            """引用条只露出几个字（真机 12-18 泡泡 #76：引用其实都引对了，却被去掉改成写明引用）。这几种算：
            ①带省略号，是原话某一行的开头，够 QUOTE_TRUNCATED 个字（客服电脑3：4 行的消息只显示第 2 行的 8 个字）；
            ②带省略号，开头 @ 的名字占掉了大半，后面露出的是原话开头；
            ③是原话最后几个字，够 QUOTE_END 个字，并且自动 @ 的就是原话发送人（客服电脑1：只露出结尾 6 个字）。
            右键前那一屏里有别的消息也对得上时都不算：说不准引的是哪条。"""
            nearby = [_drop_names(t, names) for t in self._quote_nearby]
            for was, row in zip(raw, shown):
                cut = row.rstrip(".…。·")
                if len(row) - len(cut) < 2 or any(t.startswith(cut) for t in nearby):
                    continue
                if len(cut) >= QUOTE_TRUNCATED and _letter_count(cut) >= QUOTE_LETTERS and any(e.startswith(cut) for e in ends):
                    return True
                if was.startswith("@") and was != row and _letter_count(cut) >= 2 and said.startswith(cut):
                    return True
            # 引用条贴着输入框最下面，露出来的最后一行就是原话的结尾；上面要是还有够 QUOTE_END 个字的行，也得在原话里
            # （再短的是引用条边上的图标认出来的，真机 12-18 两台都有一行 2 个字、带「=」的）
            last = shown[-1] if shown else ""
            return (bool(autos) and QUOTE_END <= _letter_count(last) and len(last) < QUOTE_TRUNCATED and said.endswith(last)
                    and all(row in said or _letter_count(row) < QUOTE_END for row in shown)
                    and not any(t.endswith(last) for t in nearby))

        rest = [ln for ln in lines if ln not in ats]
        ok = not only_names and bool(joined(rest)) and matches(rest)
        if only_names:
            # 原话只 @ 了人：最下面那行 @ 是企业微信自动加的（点中的是被 @ 的那个人说的话时，它正好和原话一样），
            # 要上面另有一行就是原话
            ok = any(_same_glyphs(plain(ln.text)) == _same_glyphs(full)
                     for ln in sorted(ats, key=lambda ln: (ln.y0, ln.x0))[:-1])
        elif not ok and ats and full.startswith("@"):
            # 被引用的话本身以「@某人」开头（真机 12-04：客户说「@平台-小数 收盘后…」「@数帆小易」）：引用条那行也以 @ 开头，
            # 不能都当成企业微信自动加的「@名字」。算上这些行再比一次；自动加的是自己对不上原话的那行
            original = [ln for ln in lines if ln not in autos]
            ok = bool(joined(original)) and matches(original)
        if ok:
            at = autos or [ln for ln in ats if not (plain(ln.text) in full or matches([ln])
                                                    or _drop_names(plain(ln.text), names) != plain(ln.text))]
            if at:
                self._quote_at = normalize(at[0].text)[1:] or None
        return ok

    def _bar_image(self, compose, shot, quote) -> bool:
        """引用图片时输入框里那张缩略图是不是要引用的那张：拿原图在输入框那块里比画面（和找图片同一个阈值）。

        真机 12-08 中意人寿-数仓AI：缩略图是整张原图缩小（1585×274 缩成宽 696，比聊天里的大），但输入框只露出
        卡片最下面约 44 像素，上面被工具栏挡住；整张去比最高 0.49，只拿最下面一段比 0.98~0.99。
        量到卡片时只比框内对应的那一段；量不出卡片时仍拿最下面 BAR_TAIL 像素粗找、再细找。"""
        path = getattr(quote, "image", None)
        if not path:
            return False
        found = self._locate_image(compose, shot, path, own=None, tail=BAR_TAIL, step=BAR_STEP, peaks=BAR_PEAKS)
        log.info("引用：输入框里%s要引用的那张图（最像 %.2f）", "找到了" if found else "没找到",
                 self._image_best or 0.0)
        return found is not None

    def _skip_auto_at(self, content: str, at: list[Mention]) -> tuple[str, list[Mention]]:
        """引用别人的消息时企业微信已经在输入框里 @ 了他：回复开头要是也 @ 他，这一个不再重复打。"""
        who = self._quote_at
        if not who:
            return content, at
        stripped = content.lstrip()
        for name in dict.fromkeys(m.name for m in at if normalize(m.name) == who):
            lead = "@" + name
            if stripped.startswith(lead):
                rest = stripped[len(lead):].lstrip(" \u2005")
                index = next(i for i, m in enumerate(at) if m.name == name)
                log.info("企业微信引用时已经 @ 了「%s」，回复开头的 @ 不再重复", name)
                return rest, at[:index] + at[index + 1:]
        return content, at

    def _drop_quote(self) -> bool:
        """把放进输入框的引用去掉（回复没发出时）。输入框那块恢复成点「引用」前的样子才算去掉了。

        真机 12-03：全选、删除会把输入框里的字、自动加的「@名字」和引用条一起删掉。
        """
        compose, base = self._quote_area or (None, None)
        self._quote_area = None
        if compose is None:
            return True
        try:
            if self._win is not None and focus_owner(self._win):
                # 键盘在别的程序那里：先把企业微信切回来，切不回来就不按键（不往别的程序里按删除）
                _foreground(self._win.hwnd)
                time.sleep(COVER_RECHECK)
                if focus_owner(self._win):
                    log.warning("回复没发出，键盘在别的程序那里，没去掉输入框上的引用")
                    return False
            def clean() -> bool:
                now = self._grab(compose)[0]
                return not differs(now, base) and not blank_bar(now, base)

            self.gui.moveTo(*self._quote_rest)  # 鼠标停在聊天里的引用块上时，弹出的浮框会盖住输入框
            # 不用鼠标点（引用条可能正好在要点的位置上），只按键：全选删除，不行再退格。
            # 不按 Esc：什么都没弹着时按 Esc，企业微信会缩进托盘
            gone = False
            for combo in ("ctrl+a", "delete", "backspace", "backspace"):
                self._keys(combo)
                if combo != "ctrl+a":
                    time.sleep(0.2)
                    if clean():
                        gone = True
                        break
            if gone:
                time.sleep(0.5)  # 引用条出来得晚的话这时才冒出来：再看一次
                gone = clean()
        except Exception:  # noqa: BLE001  去引用出错也要把原来的错报出去
            log.exception("去掉引用出错")
            gone = False
        self._quote_shot("quote-drop")
        log.warning("%s", "已去掉输入框里的引用" if gone else "没能确认去掉了输入框里的引用")
        return gone

    def _quote_fallback(self, quote, content: str, why: str) -> str:
        """真引用做不到：回复开头写明引用的是谁的哪句话。"""
        self._quote_mode = "text"
        self._warnings.append(f"企业微信里没能引用原消息（{why}），改成在回复开头写明引用的话")
        log.info("没能引用原消息（%s），在回复开头写明引用的话", why)
        return quote.prefix + content

    def _quote_still_there(self) -> bool:
        """清空输入框后引用还在不在（输入框那块和点「引用」前不一样，说明引用条还在）。"""
        compose, base = self._quote_area
        now = self._grab(compose)[0]
        if differs(now, base) or blank_bar(now, base):
            return True
        self._quote_area = None
        return False

    def _quote_shot(self, tag: str) -> None:
        """排查引用时（config.ini 里 quote_debug = true）留一张截图，后台存盘。平时不截，不耽误发送。"""
        if getattr(self.cfg, "quote_debug", False):
            save_screen_later(tag, self.cfg.process_name)

    # ---- 发送 ----

    def send(self, group_name: str, content: str, files: list[Path] | None = None,
             mentions: list[Mention] | None = None, quote=None, *, single: bool = False,
             recent: list[str] | None = None, shown_as: list[str] | None = None) -> SendResult:
        """先逐个发图片、文件（各算一条消息），再发文字。mentions 是文字里要真正 @ 的人，按出现的先后。

        quote：文字要引用的群消息（server.Quote）。在聊天里找到它、右键「引用」再填回复；
        找不到或引用不上就在回复开头加上 quote.prefix（写明引用了谁的哪句话）照常发出，并报给工作台。
        recent：工作台记的这个群最近几条文字消息。这个号给群设了备注、搜群名只搜到一个显示成备注的群时，
        点开它、和聊天里看得到的对上了才发。
        shown_as：单聊的好友在企业微信里还可能显示成的名字（备注加备注的企业，如「飞-通用技术集团」），
        搜索结果、聊天标题逐字对上其中一个也算。
        """
        self._single = single
        self._recent = list(recent or [])
        self._contact_shown = list(shown_as or []) if single else []
        done: list[str] = []
        self._pressed = False  # 是否已按下发送键、还没核对结果
        self._ever_pressed = False
        self._marks, self._notes, self._warnings = [("开始", time.monotonic())], [], []
        self._quote_mode = None
        self.ocr.spent = 0.0
        try:
            self._send(group_name, content, files or [], done, [] if single else mentions or [], quote)
            return SendResult(True, warning="；".join(self._warnings) or None, quote_mode=self._quote_mode)
        except UIError as exc:
            shot = save_screen("failed")
            log.warning("未发送：%s（截图 %s）", exc, shot)
            prefix = f"已发出：{'、'.join(done)}；后面的没有发送。" if done else ""
            return SendResult(False, prefix + str(exc), nothing_sent=self._nothing_sent(done), reason=failure_reason(exc))
        except self.gui.FailSafeException:
            return SendResult(False, "发送被人工中止（鼠标移到了屏幕角落），请到群里确认是否已发出")
        except Exception as exc:  # noqa: BLE001  程序自身出错（如剪贴板写入失败）
            shot = save_screen("error")
            log.exception("发送出错（截图 %s）", shot)
            prefix = f"已发出：{'、'.join(done)}；" if done else ""
            if self._pressed:
                return SendResult(False, f"{prefix}发送程序出错，未确认最后一条是否发出，请到群里确认：{exc}")
            # 还没按发送键就出错了，这一条肯定没有发出去
            return SendResult(False, f"{prefix}发送程序出错，{'后面的' if done else ''}没有发送：{exc}",
                              nothing_sent=self._nothing_sent(done))
        finally:
            if timing := self.timing():
                log.info("用时%s", timing)

    def _nothing_sent(self, done: list[str]) -> bool:
        """一个发送键都没按过：这个群里肯定什么都没发出去，工作台可以放心换别的号再发。"""
        return not done and not self._ever_pressed

    def _press_send(self, rect: Rect, name: str, ix: int, iy: int):
        """按发送键前再核对一次群名（防止期间有弹窗或切换），对不上就清空输入框。

        返回按发送键前一刻聊天区的截图，用来判断企业微信对发送键有没有反应。
        """
        header, pane = self._grab(self._header_box(rect), self._pane_box(rect))
        try:
            self.verify_header(rect, name, header)
        except UIError:
            self._clear_input(ix, iy)
            raise
        if self._win is not None and focus_owner(self._win):
            # 发送键不能按进别的程序（会替用这台电脑的人发出他打了一半的消息）：切回企业微信再看一次
            time.sleep(COVER_RECHECK)
            _foreground(self._win.hwnd)
            self._check_focus()
        self._pressed = self._ever_pressed = True
        self._keys(self.cfg.send_key)
        return pane

    def _send(self, name: str, content: str, files: list[Path], done: list[str], at: list[Mention], quote=None) -> None:
        from wecom_agent.clipboard import is_image

        rect = self.open_group(name, single=self._single)
        ix, iy = rect.point(self.cfg.input_x, self.cfg.input_y)
        pane = self._pane_box(rect)
        self._clear_input(ix, iy)  # 清掉输入框里可能残留的草稿
        if self._single:
            # 单聊右边有个网页侧边栏（服务总结 / 企业名片…），刚打开时在加载，加载完会把键盘拿走（真机 12-07）：
            # 等画面不再变了再填
            if not self._wait_still(pane, SINGLE_SETTLE_MAX):
                log.info("单聊打开 %.0f 秒画面还在变，照常往下填", SINGLE_SETTLE_MAX)
            self._mark("等单聊侧边栏加载")

        for path in files:
            kind = "图片" if is_image(path) else "文件"
            label = f"{kind}「{path.name}」"
            sent = False
            chat = self._grab(self._chat_box(rect))[0]
            for attempt in range(2):
                if is_image(path):
                    self.clip.set_image(path)
                else:
                    self.clip.set_files([path])
                self._ensure_front(rect, [(ix, iy)])
                self.gui.click(ix, iy)
                time.sleep(0.1)
                # 核对：输入框里有东西了
                if self._paste_and_check(None, 0.8):
                    break
                if keep := self._sheet_prompt():
                    sent = self._use_original_file(rect, name, keep, path, label, chat)
                    break
                # 输入框还是空的：键盘多半被单聊右边刚加载完的侧边栏拿走了（真机 12-07 16:16 帅仔单聊图片），
                # 点一下输入框再粘一次；输入框里有东西就不重粘
                got = self._read_input(ix, iy)
                log.warning("粘贴%s后核对没通过（第 %d 次）：%s", label, attempt + 1, self._paste_miss(got))
                if attempt == 0 and got == "":
                    time.sleep(0.3)
                    if "第一次粘贴没进输入框，点输入框后重粘了一次" not in self._notes:
                        self._notes.append("第一次粘贴没进输入框，点输入框后重粘了一次")
                    continue
                raise UIError(f"没能把{label}放进企业微信的输入框，未发送")
            if not sent:
                before = self._press_send(rect, name, ix, iy)
                # 核对：输入框空了，说明发出去了
                if not self._wait_sent(None, None, pane, before):
                    self._clear_input(ix, iy)
                    raise UIError(f"按了发送键，但{label}还留在输入框里，没有发出，未发送")
            done.append(label)
            self._pressed = False
            self._mark(f"发{kind}")

        if not content:
            return
        # 填回复前空输入框的样子：发出后核对输入框清空时用（见 _wait_sent）
        compose = self._compose_box(rect)
        time.sleep(0.1)  # 刚清空的输入框稍等它画完
        empty = (compose, self._grab(compose)[0])
        full_content, full_at = content, at
        if quote is not None:
            why = self._quote(rect, name, quote)
            if why:
                content = self._quote_fallback(quote, content, why)
                # 右键过那条消息、按 Esc 关了菜单：键盘还在聊天记录上（那条消息选中着），粘贴进不了输入框
                # （真机 12-03 虚拟机：报「没能把回复填进企业微信的输入框」）。先点回输入框再填
                self._ensure_front(rect, [(ix, iy)])
                self.gui.click(ix, iy)
                time.sleep(0.1)
            else:
                self._quote_mode = "native"
                content, at = self._skip_auto_at(content, at)
        idle = self._popups()  # 填回复前企业微信的小窗口：按发送键前看有没有多出 @ 成员列表
        try:
            self._ensure_front(rect, [(ix, iy)])  # 粘贴前确认输入框上面没有别的程序的窗口
            # 核对 1：回复确实进了输入框（而不是别处）
            kept = len(self._warnings)
            self._at_done = []
            for attempt in range(2):
                try:
                    if at:
                        self._fill_with_mentions(rect, content, at, ix, iy)
                    else:
                        self._fill_plain(content, ix, iy)
                    break
                except FocusLost as lost:
                    # 键盘被别的程序抢走了：把企业微信切回来、清空输入框，从头再填一次；切不回来或又被抢就不发
                    log.warning("填回复时键盘被「%s」抢走了（第 %d 次）", lost.who, attempt + 1)
                    if not self._refocus_and_clear(ix, iy) or attempt == 1:
                        raise  # 第二次：能切回来就先清空输入框，不留填了一半的回复
                    del self._warnings[kept:]
                    self._notes.append("键盘被别的程序抢走过，清空后重填了一次")
                    if self._quote_area is not None:
                        # 清空输入框时企业微信自动加的「@名字」也没了，按原来的回复重填
                        content, at = full_content, full_at
                        if not self._quote_still_there():
                            # 引用也跟着清掉了（真机 12-03：全选、删除会连引用一起删掉）：改成在开头写明引用的话再填
                            content = self._quote_fallback(quote, content, "重填时引用被清掉了")
            self._mark("填写并核对")
            self._close_member_list(idle, content, ix, iy)
            # 核对 2：按发送键前再确认一次还是这个群
            before = self._press_send(rect, name, ix, iy)
            self._mark("核对群名并按发送")
            # 核对 3：输入框清空了，说明消息发出去了
            quoted = quote.content if quote is not None and self._quote_mode == "native" else None
            try:
                sent = self._wait_sent(ix, iy, pane, before, empty, quoted, content)
            except TooLong:
                self._clear_input(ix, iy)
                raise
            if not sent:
                self._clear_input(ix, iy)
                raise UIError("按了发送键，但输入框没有清空。请到群里确认消息有没有发出，再检查企业微信的发送快捷键设置")
            self._mark("确认已发出")
            if self._quote_mode == "native":
                self._quote_shot("quote-sent")
        except UIError as exc:
            # 引用已经放进输入框、消息却没发出：把引用去掉，免得下一条回复带着它发出去
            if self._quote_area is not None and not self._drop_quote():
                exc.args = (f"{exc}。企业微信输入框上可能还留着引用，请到发送电脑上把它点掉",)
            raise
        finally:
            self._quote_area = None

    # ---- 填写回复、@ 群成员 ----

    def _fill_plain(self, content: str, ix: int, iy: int) -> None:
        """整段回复粘贴进输入框并核对。

        没有引用时，粘贴前先点一下输入框、把光标放到末尾。粘贴后输入框还是空的（键盘被别处拿走了，
        真机 12-07 单聊右边的网页侧边栏加载完会拿走键盘），再点一下输入框重新粘贴一次；
        输入框里有别的东西就不重粘，免得填两遍。

        引用着消息时不点：输入框上面有引用条、开头有企业微信自动加的「@名字」，点了光标会跑到「@名字」前面，
        回复粘在它前面，核对对不上（真机 12-07 0.9.6/0.9.7 客服电脑2 引用回复连着三次「输入框里有 10 个字」没发出）。
        """
        quoting = self._quote_area is not None
        for attempt in range(2):
            self._check_focus()
            if not quoting:
                self.gui.click(ix, iy)
                time.sleep(0.1)
                self._keys("ctrl+end")
            self.clip.set_text(content)
            time.sleep(PASTE_SETTLE)
            if self._paste_and_check(content, 0.4, ix, iy):
                break
            got = self._read_input(ix, iy)
            log.warning("粘贴后核对没通过（第 %d 次）：%s", attempt + 1, self._paste_miss(got))
            if attempt == 0 and got == "" and not quoting:
                time.sleep(0.3)
                if "第一次粘贴没进输入框，点输入框后重粘了一次" not in self._notes:
                    self._notes.append("第一次粘贴没进输入框，点输入框后重粘了一次")
                continue
            self._clear_input(ix, iy)
            raise UIError("没能把回复填进企业微信的输入框，未发送")
        self._keys("ctrl+end")  # 取消全选

    def _paste_miss(self, got: str | None) -> str:
        """粘贴核对没通过时写进日志的排查信息：输入框里有没有字、剪贴板是谁写的、键盘在企业微信的哪个子窗口。
        不写复制出的原文（单聊里客户可能发了密码之类）。"""
        if got is None:
            what = "输入框里是图片或文件"
        elif got == "":
            what = "输入框是空的"
        else:
            what = f"输入框里有 {len(got)} 个字，和回复对不上"
        owner = ""
        try:
            pid = self.clip.owner_pid()
            if pid:
                import psutil

                owner = psutil.Process(pid).name()
        except Exception:  # noqa: BLE001  只是排查信息
            owner = ""
        focus = focused_class(self._win) if self._win is not None else ""
        return f"{what}；剪贴板最后由「{owner or '查不出'}」写入；键盘在企业微信的「{focus or '查不出'}」"

    def _fill_with_mentions(self, rect: Rect, content: str, at: list[Mention], ix: int, iy: int) -> None:
        """一段一段填：文字用粘贴，要 @ 的人和手打一样——输入 @、输入名字、在弹出的成员列表里点中他。

        这样对方收到的是真正的 @ 提醒。某个人没 @ 上（成员列表没弹出、找不到、同名分不清），
        就把他的名字按普通文字补上，照常发出，并把原因报给工作台。
        最后整段核对；对不上就清空输入框，整段按普通文字重新粘贴（所有人都算没 @ 上），还对不上才不发。
        """
        parts, missing = mentions.split(content, at)
        names = [m.name for m in at]
        failed: list[str] = [f"「{m.name}」（回复里找不到「@{m.name}」）" for m in missing]
        real: list[str] = []
        self._fill_parts(rect, parts, failed, real, ix, iy)
        got = self._input_now()
        if getattr(self.cfg, "mention_debug", False):
            try:
                log.info("@ 后输入框复制出：%r；剪贴板格式：%s", got, self.clip.formats())
            except Exception:  # noqa: BLE001  只是排查信息
                log.exception("读剪贴板格式失败")
        if not (mentions.same_text(got or "", content, names)
                or (self._quote_area is not None and mentions.ends_with(got or "", content, names))):
            log.warning("@ 之后输入框里的内容和回复对不上，改为整段按普通文字发出。输入框：%r；回复：%r", got, content)
            self._clear_input(ix, iy)
            self._fill_plain(content, ix, iy)
            failed = [f"「{n}」" for n in names]
            real = []
            if "@ 后核对没通过，按普通文字发出" not in self._notes:
                self._notes.append("@ 后核对没通过，按普通文字发出")
        self._keys("ctrl+end")
        self._at_done = real
        if real:
            log.info("已在企业微信里 @：%s", "、".join(real))
        if failed:
            self._warnings.append(f"{'、'.join(failed)}没 @ 上，按普通文字发出，对方收不到 @ 提醒")

    def _fill_parts(self, rect: Rect, parts: list, failed: list[str], real: list[str], ix: int, iy: int) -> None:
        """按顺序填：文字粘贴，要 @ 的人走 _mention。每一步前看键盘还在不在企业微信。"""
        self.gui.click(ix, iy)
        time.sleep(0.1)
        self._keys("ctrl+end")  # 引用着时输入框开头有自动加的「@名字」，点了光标可能跑到它前面
        after_at = False
        for part in parts:
            self._check_focus()
            if isinstance(part, str):
                # 企业微信 @ 完会自己加一个空格，回复里名字后面的空格就不再重复输入
                if after_at and self._at_space:
                    part = part.lstrip(" ")
                after_at = False
                if part:
                    self.clip.set_text(part)
                    time.sleep(PASTE_SETTLE)
                    self._check_focus()
                    self._keys("ctrl+v")
                continue
            problem = self._mention(rect, part)
            if problem:
                failed.append(f"「{part.name}」（{problem}）")
                after_at = False
                continue
            real.append(part.name)
            after_at = True
            if self._at_space is None:
                self._at_space = bool(re.search(r"\s$", self._input_now()))
                log.info("企业微信 @ 完一个人后%s自动加空格", "会" if self._at_space else "不会")
        self._check_focus()

    def _refocus_and_clear(self, ix: int, iy: int) -> bool:
        """键盘被抢走后：把企业微信切回前台、清空输入框（不留填了一半的回复）。

        切不回来（输入框被别的窗口挡住、或者点了以后键盘还在别的程序）就什么都不按，返回 False。
        """
        time.sleep(COVER_RECHECK)
        _foreground(self._win.hwnd)
        if cover_at(self._win, [(ix, iy)]):
            return False
        self.gui.click(ix, iy)
        time.sleep(0.1)
        if focus_owner(self._win):
            return False
        self._keys("ctrl+a")
        self._keys("delete")
        return True

    def _check_focus(self) -> None:
        """打字、粘贴前看键盘是不是还在企业微信；不在就停下（不往别的程序里打字）。"""
        if self._win is not None and (who := focus_owner(self._win)):
            raise FocusLost(who)

    def _input_now(self, timeout: float = 1.0) -> str:
        """全选、复制输入框现在的内容。不先动剪贴板，所以前面还没处理完的粘贴不会被打乱。

        复制出来就返回文字（企业微信按顺序处理按键，复制到的一定是之前的粘贴、输入都做完以后的内容）；
        一直复制不出东西（输入框是空的）返回 ""。最后把光标放回末尾。
        """
        seq = self.clip.sequence()
        started = time.monotonic()
        text = ""
        while time.monotonic() - started < timeout:
            self._keys("ctrl+a")
            self._keys("ctrl+c")
            waited = time.monotonic()
            while self.clip.sequence() == seq and time.monotonic() - waited < 0.2:
                time.sleep(0.02)
            if self.clip.sequence() != seq:
                time.sleep(0.03)  # 等它把剪贴板写完整再读
                text = self.clip.get_text() or ""
                break
        self._keys("ctrl+end")
        return text

    def _popups(self) -> dict[int, tuple[str, tuple[int, int, int, int]]]:
        win = self._win
        return list_popups(win.pid, win.hwnd) if win is not None and win.pid else {}

    def _wait_popup(self, before: dict, timeout: float) -> tuple[list[int], str] | None:
        """等打 @ 后多出来的成员列表小窗口。返回 (多出来的各个窗口, 类名说明)。

        成员列表和它的阴影是几个窗口，不一定同时出现：看到第一个后再稍等一下，把一起弹出的都算上。
        """
        deadline = time.monotonic() + timeout
        while True:
            time.sleep(0.05)
            new = {h: v for h, v in self._popups().items() if h not in before or before[h] != v}
            if new:
                time.sleep(0.1)
                new = {h: v for h, v in self._popups().items() if h not in before or before[h] != v} or new
                return list(new), "、".join(f"{c}{r}" for c, r in new.values())
            if time.monotonic() >= deadline:
                return None

    def _type_at(self) -> tuple[list[int], str] | None:
        """在输入框里打一个 @，等成员列表弹出来。返回 (成员列表的各个窗口, 类名说明)；没弹出返回 None。

        先用 Unicode 键盘消息打 @（不受输入法影响）；没弹出就删掉它，改按 Shift+2 再打一次。
        哪种能弹出来记住，下次直接用。
        """
        ways = [self._at_keys] if self._at_keys else ["unicode", "shift2"]
        for way in ways:
            self._check_focus()
            before = self._popups()
            if way == "unicode":
                type_unicode("@")
            else:
                self.gui.hotkey("shift", "2")
            popup = self._wait_popup(before, AT_POPUP_WAIT)
            if popup is not None:
                now = self._popups()
                self._at_classes.update(now[h][0] for h in popup[0] if h in now)
                if self._at_keys != way:
                    log.info("打 @ 用 %s 能弹出成员列表（多出来的窗口：%s）", way, popup[1])
                self._at_keys = way
                return popup
            if way != ways[-1]:
                # 没弹出：删掉刚打的 @（确实打进去了才删），换一种按键再试
                self._check_focus()
                if self._input_now().endswith("@"):
                    self._keys("backspace")
        return None

    def _close_popup(self, hwnds: list[int]) -> None:
        if popup_box(hwnds) is not None:
            self._keys("esc")
            deadline = time.monotonic() + AT_CLOSE_WAIT
            while popup_box(hwnds) is not None and time.monotonic() < deadline:
                time.sleep(0.05)

    def _wait_filtered(self, pane: tuple[int, int, int, int], before) -> None:
        """输入名字后，等成员列表筛选好：聊天区和输入名字前不一样、并且连续两次截屏一样（最多等 AT_FILTER_WAIT 秒）。

        看整个聊天区而不只看成员列表窗口：真机上窗口报的位置和列表实际画的位置对不上。
        """
        deadline = time.monotonic() + AT_FILTER_WAIT
        last = None
        while True:
            time.sleep(0.06)
            frame = self._grab(pane)[0]
            if last is not None and not differs(frame, last) and differs(frame, before):
                return
            if time.monotonic() >= deadline:
                return
            last = frame

    def _mention(self, rect: Rect, m: Mention) -> str | None:
        """在输入框当前位置真正 @ 这个人。做到了返回 None；没做到返回原因，并把名字按普通文字补齐。"""
        query = mentions.query_of(m.name)
        pane = self._pane_box(rect)
        pane_before = self._grab(pane)[0]  # 打 @ 之前聊天区的样子：认不出成员列表窗口时，靠画面变化找它
        self._check_focus()
        popup = self._type_at()
        if popup is None:
            self._debug_shot("mention-nopopup")
            self._check_focus()
            self._type_name(m.name)  # 名字按普通文字补上
            return "企业微信没有弹出成员列表"
        hwnds, cls = popup
        spots, index, why = self._filter_and_pick(rect, pane, pane_before, hwnds, cls, m, query)
        typed = query
        if index is None and "分不清" not in why:
            # 用名字筛空了（列表自己收起）：退掉「@筛选字」，换备注、名字最后一段、微信名再筛（泡泡 #71）
            for alt in mentions.retry_queries(m, query):
                if not self._undo_query(hwnds, typed):
                    break
                log.info("@%s：按「%s」筛不出，换「%s」再筛", m.name, typed, alt)
                pane_before = self._grab(pane)[0]
                popup = self._type_at()
                if popup is None:
                    self._check_focus()
                    self._type_name(m.name)
                    return "企业微信没有弹出成员列表"
                hwnds, cls = popup
                typed = alt
                wider = mentions.Mention(m.name, m.kind, m.user_id, [*m.aliases, alt])
                spots, index, alt_why = self._filter_and_pick(rect, pane, pane_before, hwnds, cls, wider, alt)
                if index is not None:
                    why = alt_why or f"按「{alt}」筛出来认的"
                    break
        if index is not None and why:
            log.info("@%s：%s", m.name, why)
            if "按相近的字认出要 @ 的人" not in self._notes:
                self._notes.append("按相近的字认出要 @ 的人")
        if index is None:
            self._check_focus()  # 成员列表一闪就没、什么都没认出来：多半是键盘被抢走了
            self._close_popup(hwnds)
            if typed == query:
                self._type_name(m.name[len(query):])
            else:  # 换了字筛的：退掉那几个字，名字按普通文字补齐
                for _ in typed:
                    self._keys("backspace")
                self._type_name(m.name)
            return why
        self._check_focus()
        self.gui.click(*spots[index].center)
        deadline = time.monotonic() + AT_CLOSE_WAIT
        while popup_box(hwnds) is not None and time.monotonic() < deadline:
            time.sleep(0.04)
        if popup_box(hwnds) is not None:
            self._close_popup(hwnds)
            if typed == query:
                self._type_name(m.name[len(query):])
            else:
                for _ in typed:
                    self._keys("backspace")
                self._type_name(m.name)
            return "点了成员列表里的名字，但列表没有收起"
        return None

    def _undo_query(self, hwnds: list[int], typed: str) -> bool:
        """收起成员列表，把刚打的「@筛选字」退掉，好换个字再筛。输入框结尾不是它就不动，返回 False。"""
        self._check_focus()
        self._close_popup(hwnds)
        if not self._input_now().endswith("@" + typed):
            return False
        for _ in range(len(typed) + 1):
            self._keys("backspace")
        return True

    def _filter_and_pick(self, rect: Rect, pane, pane_before, hwnds: list[int], cls: str, m: Mention,
                         query: str) -> tuple[list[OcrLine], int | None, str]:
        """成员列表已弹出：打筛选字，认出列表里的各行，找要 @ 的人。返回 (认的是哪些行, 第几行, 说明)。"""
        if query:
            before = self._grab(pane)[0]
            self._check_focus()
            type_unicode(query)
            self._wait_filtered(pane, before)
        # 名字里没有能用来筛选的字（12-04 客户的群昵称就叫「@」）：不筛，在刚弹出的列表里找他
        whole = self._results_box(rect)
        like = (whole[2] - whole[0], whole[3] - whole[1])
        # 成员列表在哪：看打 @ 前后聊天区画面变了的地方（真机上窗口报的位置和列表实际画的位置对不上，
        # 只在窗口范围里认不出字）。画面看不出变化、或者那里没认出这个人，再到窗口范围里认一次
        lines: list[OcrLine] = []
        area = None
        seen: list[str] = []  # 每一遍在哪儿认的、认出了什么：认不出人时都写进日志（12-07 只记了最后一遍，查不出原因）
        found = changed_box(pane_before, self._grab(pane)[0])
        if found:
            area = (pane[0] + found[0], pane[1] + found[1], pane[0] + found[2], pane[1] + found[3])
            lines = self.ocr.read(area, like=like)
        else:
            seen.append("按画面变化：打 @ 前后画面看不出变化")
        texts = [line.text for line in lines]
        spots, index, why = self._pick_member(lines, m)
        if index is None and not any(mentions.candidate(t, n) for t in texts for n in m.names):
            if found:
                seen.append(f"按画面变化（识字范围 {area}）：{_said(lines)}")
                self._fail_shot(area)
            area = popup_box(hwnds)
            lines = self.ocr.read(area, like=like) if area else []
            spots, index, why = self._pick_member(lines, m)
            if "按窗口范围找的成员列表" not in self._notes:
                self._notes.append("按窗口范围找的成员列表")
            if area is None:
                seen.append("按窗口范围：成员列表窗口已经看不见了")
        log.info("@%s：成员列表（%s，按「%s」筛，识字范围 %s）里识别到：%s%s", m.name, cls, query, area, _said(lines),
                 "".join(f"｜前面{s}" for s in seen))
        self._debug_shot("mention-list")
        return spots, index, why

    def _pick_member(self, lines: list[OcrLine], m: Mention) -> tuple[list[OcrLine], int | None, str]:
        """在成员列表识字结果里找要 @ 的人：先一段一段认；认不出时把识字拆开的同一行拼回去再认一次。
        返回 (认的是哪些行, 第几行, 说明)。"""
        readable = self.ocr.readable()
        index, why = mentions.pick([ln.text for ln in lines], m, readable)
        if index is not None:
            return lines, index, why
        rows = _member_rows(lines)
        if len(rows) == len(lines):
            return lines, index, why
        row_index, row_why = mentions.pick([ln.text for ln in rows], m, readable)
        if row_index is None:
            return lines, index, why
        return rows, row_index, row_why or f"识字把他那一行拆成了几段，拼成「{rows[row_index].text}」认出的"

    def _close_member_list(self, idle: dict, content: str, ix: int, iy: int) -> None:
        """回复末尾是「@」或没 @ 上的「@名字」时，光标停在它后面，企业微信会弹出（或留着）@ 成员列表，
        这时按回车是在列表里选人，消息发不出去。按发送键前等一下看它弹没弹，弹了先按 Esc 收起；
        收不起来就清空输入框，不发。

        真机 12-04：客户的群昵称就叫「@」，回复末尾是「@@」。
        真机 12-07：回复末尾是「@PUMPKIN」，成员列表里没认出他（群里显示备注「比心PUMPKIN @微信」），
        名字按普通文字留在末尾，按了 5 次发送键都被列表吃掉、一条没发出。
        末尾那个人真 @ 上了（列表已经收起）就不用等。
        """
        tail = TAIL_AT.search(content)
        if tail is None or (tail.group(1) and tail.group(1) in self._at_done):
            return
        # 只认成员列表那几种窗口（新消息提醒等别的小窗口不管，不乱按 Esc）
        deadline = time.monotonic() + AT_POPUP_WAIT
        while True:
            time.sleep(0.05)
            found = {h: v for h, v in self._popups().items()
                     if (h not in idle or idle[h] != v) and v[0] in self._at_classes}
            if found or time.monotonic() >= deadline:
                break
        hwnds = list(found)
        if not hwnds or popup_box(hwnds) is None:
            return
        log.info("按发送键前企业微信弹着 @ 成员列表（%s），先收起", "、".join(f"{c}{r}" for c, r in found.values()))
        self._check_focus()
        self._close_popup(hwnds)
        if popup_box(hwnds) is not None:
            self._clear_input(ix, iy)
            raise UIError(f"回复末尾是「{tail.group(0)}」，企业微信弹出的成员列表收不起来，未发送")
        if "按发送键前收起了 @ 成员列表" not in self._notes:
            self._notes.append("按发送键前收起了 @ 成员列表")

    def _type_name(self, text: str) -> None:
        """没 @ 上的名字按普通文字补上。名字里有 @ 的粘贴进去：逐字打 @ 会又弹出成员列表，
        之后按的发送键被列表吃掉，消息发不出去（12-04 群昵称就叫「@」的客户）。"""
        if not text:
            return
        if not mentions.has_at(text):
            type_unicode(text)
            return
        self.clip.set_text(text)
        time.sleep(PASTE_SETTLE)
        self._check_focus()
        self._keys("ctrl+v")

    def _fail_shot(self, box: tuple[int, int, int, int] | None) -> None:
        """@ 时成员列表里认不出人：只截成员列表那一块留在 logs/screens（不截整屏），方便查是显示成了什么。"""
        if box is not None:
            save_screen("mention-miss", box=box)

    def _debug_shot(self, tag: str) -> None:
        """调试 @ 时（config.ini 里 mention_debug = true）留一张截图。平时不截，不耽误发送。"""
        if getattr(self.cfg, "mention_debug", False):
            save_screen(tag)


__all__ = ["Ocr", "OcrLine", "Rect", "UIError", "WeComDriver", "find_main_window", "normalize", "save_screen"]
