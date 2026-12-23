"""核对 OCR 识别出的文字是不是目标群名。宁可认不出（报失败），也不能认错（发错群）。"""

import re
import unicodedata
from difflib import SequenceMatcher
from dataclasses import dataclass
from datetime import date, datetime, time as clock, timedelta

# 群名后面的人数，如「某客户项目群(23)」
_COUNT = r"\((\d{1,5})\)"
# 群名后面可能出现的标签
_TAGS = ("外部", "内部", "全员", "@微信")
# 标签字小、识字常认不准（真机 12-03/04 虚拟机 1280×800：「外部」认成「外」「外格」，报了「搜不到群」）。
# 群名、人数都逐字对上以后，人数后面最多 3 个汉字都当成标签；只认在人数后面：
# 群名本身多几个字的另一个群（没有人数隔开）不会被当成它
_TAG_MISREAD = r"[\u4e00-\u9fff]{1,3}"


def _suffix_pattern(norm=lambda tag: tag) -> str:
    """群名后面的显示尾缀：人数（后面可带标签，认不准也算），或只有完整标签。"""
    tags = "|".join(re.escape(norm(tag)) for tag in _TAGS)
    return rf"(?:{_COUNT}\s*(?:{tags}|{_TAG_MISREAD})?|(?:{tags}))"


# 各种横线：OCR 常把群名里的「-」认成「一」「—」等
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—―−ー一"})


# 识字常把群名里的半角标点认成全角（真机 12-03：「BD&BI」认成「BD＆BI」，括号也认成全角，3 条报了「搜不到群」）。
# 逐字核对群名前只把标点、符号折成半角，横线统一成「-」；数字、字母、空格和汉字仍逐字比
# （「测试１群」「测试 1群」不能当成「测试1群」，「一期」里的「一」也不能当成横线）。
_PUNCT_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—―−"})


def _fold_char(c: str) -> str:
    if "\uff01" <= c <= "\uff5e":
        half = chr(ord(c) - 0xFEE0)
        if not half.isalnum():
            return half
    return c


def fold_punct(text: str) -> str:
    """全角标点转半角、各种横线转「-」，其余字符不变（长度不变）。"""
    return "".join(_fold_char(c) for c in text).translate(_PUNCT_DASHES)


# 识字分不清的几个字形：大写 I、小写 l、数字 1、竖线（真机 12-09 数帆小易：「恒丰银行-网易-BI运维-支持」的 BI 认成了 Bl，
# 逐字核对没过，2 条报了「搜不到群」）。只在「整个搜索面板只搜到这一个群、点开后核对过最近的聊天」时才按它们算同一个字
_GLYPHS = str.maketrans({c: "l" for c in "Il1|"})


def fold_glyphs(text: str) -> str:
    """把 I、l、1、| 都当成同一个字（长度不变）。"""
    return text.translate(_GLYPHS)


def look_alike(shown: str, name: str) -> bool:
    """shown 和 name 是不是只差 I、l、1 这类识字分不清的字（标点不分全角半角）。"""
    a, b = fold_punct(shown.strip()), fold_punct(name.strip())
    return a != b and fold_glyphs(a) == fold_glyphs(b)


def near_miss(shown: str, name: str, most: int = 2) -> bool:
    """shown 和 name 一样长、只差一两个字：多半是识字认错了字（真机 12-09 客服电脑2：「海澜集团」认成「海润集团」），
    不是这个号给群设了备注。只用来决定提示怎么说；点开后照样要核对最近的聊天才发（也可能真有名字只差一个字的别的群）。"""
    a, b = fold_glyphs(fold_punct(shown.strip())), fold_glyphs(fold_punct(name.strip()))
    if a == b or len(a) != len(b) or len(b) < 6:
        return False
    return sum(x != y for x, y in zip(a, b)) <= most


def normalize(text: str) -> str:
    """全角转半角、统一横线、英文转小写、去掉空白。OCR 对这些识别不稳定，群名和识别结果按同样规则处理后再比较。"""
    text = unicodedata.normalize("NFKC", text).translate(_DASHES).lower()
    return re.sub(r"\s+", "", text)


@dataclass
class TitleMatch:
    text: str
    member_count: int | None


def match_title(text: str, name: str, *, exact_name: bool = False, glyphs: bool = False) -> TitleMatch | None:
    """text 是否就是群名 name（允许后面带人数和标签）。不做模糊匹配。

    exact_name=True：群名部分逐字比较（发送和校准都用这个）。真机测试发现按 normalize 比较时，
    「测试１群」「测试 1群」会被当成「测试1群」，有打开相近名字的群的风险。代价是群名里有空格等
    识字认不准的字符时会核对不过、报失败，由人手动发送。
    glyphs=True：I、l、1、| 当成同一个字（只用于搜索时已核对过最近聊天的群，见 look_alike）。
    """
    if exact_name:
        folded, want = fold_punct(text), fold_punct(name)
        if glyphs:
            folded, want = fold_glyphs(folded), fold_glyphs(want)
        if not want or not folded.startswith(want):
            return None
        # 群名逐字核对（标点不分全角半角），显示尾缀里的括号、人数和标签单独处理。
        target, t = "", normalize(text[len(name):])
    else:
        target, t = normalize(name), normalize(text)
        if not target:
            return None
    m = re.fullmatch(re.escape(target) + _suffix_pattern(normalize) + "?", t)
    if not m:
        return None
    return TitleMatch(text, int(m.group(1)) if m.group(1) else None)


_ELLIPSIS = "….·。"


def match_truncated(text: str, name: str) -> str | None:
    """搜索结果里的群名被省略号截断了（搜索面板宽度是固定的，长群名放不下）时，text 是不是 name 的开头一截。

    是就返回看到的那一截，不是返回 None。这只用来决定点哪一条：点开后还会逐字核对聊天标题，对不上就不发，
    所以不会因此发错群。要看得出被截断了：末尾有省略号，或省略号被识字认成了一个别的字，
    或者后面紧跟着人数（省略号整个没认出来，真机 12-16）。只有开头一截、后面什么都没有的不算。
    省略号没看到的（cut_unseen）可能真是名字就是这一截的另一个群，点开后标题对不上就按搜不到群报。
    """
    return _truncated(text, name)[0]


def _truncated(text: str, name: str) -> tuple[str | None, bool]:
    want = fold_punct(name)
    shown = fold_punct(text.strip())
    # 右边的时间（「2分钟前」）可能被识字拼进这一行：跟在人数、标签后面的才去掉
    if m := re.fullmatch(rf"(.*?{_suffix_pattern()})\s*{_ROW_TIME}", shown):
        shown = m.group(1)
    counted = re.search(rf"{_suffix_pattern()}\s*$", shown) is not None
    shown = re.sub(rf"\s*{_suffix_pattern()}?\s*$", "", shown)
    if not shown or shown == want:
        return None, False
    min_len = max(6, len(want) // 2)
    unseen = False
    head = shown.rstrip(_ELLIPSIS)
    if head == shown:
        if counted and want.startswith(shown):
            # 省略号整个没认出来（真机 12-16 平台-小帆：「华能信托-海捷-网易-BD-支…(30) 外部」认成「…BD-支(30)外部」，
            # 4 条报了「搜不到群」）：看到的就是开头一截。也可能真有一个名字就是这一截的群，
            # 点开后逐字核对聊天标题，对不上就不发，不会发错群
            head, unseen = shown, True
        else:
            # 省略号被认成了一个别的字（真机 12-03：「…员工…」认成「…员工台」）
            head = shown[:-1]
            if len(head) >= len(want) or shown[-1] == want[len(head)]:
                return None, False
    if len(head) < min_len or len(head) >= len(want) or not want.startswith(head):
        return None, False
    return head, unseen


def cut_unseen(text: str, name: str) -> bool:
    """match_truncated 认出的这一截后面一个省略号都没看到（识字整个漏掉了，也可能真有一个名字就是这一截的群）。"""
    return _truncated(text, name)[1]


def find_title(
    lines: list[str], name: str, require_count: bool = False, *, exact_name: bool = False, glyphs: bool = False
) -> TitleMatch | None:
    """在聊天窗口标题区域识别出的文字里找群名。

    OCR 可能把群名和人数拆成两段，所以也试一下把整行拼起来。
    require_count：校准时看到标题带人数（说明是群聊），发送时也要求带人数，避免打开了同名的个人聊天。
    """
    candidates = list(lines) + (["".join(lines)] if len(lines) > 1 else [])
    for text in candidates:
        m = match_title(text, name, exact_name=exact_name, glyphs=glyphs)
        if m and (m.member_count is not None or not require_count):
            return m
    return None


# 这个号给群设了备注时，企业微信搜真群名搜得到这个群，但结果里、聊天标题里都只显示备注
# （真机 12-07：平台-小数把「长安汽车-网易-BD-支持」备注成了「自助分析」，搜群名只出来「自助分析(35) 外部」）
_GROUP_ROW = re.compile(rf"(.+?)\s*{_COUNT}\s*(?:{'|'.join(re.escape(tag) for tag in _TAGS)}|{_TAG_MISREAD})?")


# 搜索结果右边显示的时间（这个群最近一条消息是什么时候）：「刚刚」「41分钟前」「3小时前」「昨天」「昨天 10:46」
# 「星期三」「10:46」「12/08」「2026/12/08」「12月8日」。真机 12-09 数帆小易：识字把右边的「41分钟前」拼进了群名那一行，
# 这一行就不像「显示名(人数) 标签」了，没被当成候选群
_ROW_TIME = (r"(?:刚刚|\d{1,2}\s*(?:分钟|小时)前|(?:昨天|前天)(?:\s*\d{1,2}:\d{2})?|(?:星期|周)[一二三四五六日天]"
             r"|\d{1,2}:\d{2}|(?:\d{2,4}[/\-年])?\d{1,2}[/\-月]\d{1,2}日?)")


def row_time(text: str) -> bool:
    """识字的这一段是不是只是搜索结果右边的时间。"""
    return re.fullmatch(_ROW_TIME, fold_punct(text.strip())) is not None


# 企业微信的搜索面板按分区列结果：「联系人」「群聊」「聊天记录」……，分区标题靠左、结果往右缩进。
# 「聊天记录」等分区列的是哪个聊天里有这几个字的消息，点它打开的是消息搜索、不是那个聊天，不能算搜到的人或群
# （真机 12-17 客服电脑3 平台-小帆单聊搜「杨诚」：联系人里一个「杨诚@微信」，聊天记录里又一个「杨诚@微信」，
# 被当成 2 个同名的联系人，两次都没发）
_SEARCH_SECTIONS = ("联系人", "群聊", "聊天记录", "文档", "文件", "微盘", "邮件", "日程", "会议", "收藏", "审批",
                    "应用", "小程序", "公众号", "功能", "部门")
_KEEP_SECTIONS = ("联系人", "群聊")
_SECTION_INDENT = 12  # 分区标题至少比结果靠左这么多像素才算标题（名字就叫「群聊」的人、群不会被当成标题）


def section_head(text: str) -> str | None:
    """这一段字是不是搜索面板的分区标题（右边可能带「查看更多」）：是就返回分区名。"""
    folded = re.sub(r"\s+", "", fold_punct(text))
    return next((name for name in _SEARCH_SECTIONS
                 if re.fullmatch(re.escape(name) + r"(?:(?:查看)?(?:更多|全部)\S{0,6})?", folded)), None)


def drop_record_rows(lines: list) -> list:
    """搜索面板里只留「联系人」「群聊」分区（和第一个分区标题上面）的行，去掉「聊天记录」等分区里的和分区标题本身。

    认不出靠左的分区标题时原样返回（和原来一样按全部结果数同名）。"""
    heads = [ln for ln in lines if section_head(ln.text)]
    rest = sorted(ln.x0 for ln in lines if not section_head(ln.text))
    if not heads or not rest:
        return lines
    indent = rest[len(rest) // 2]  # 结果的缩进：按中位数，右边单独认出的时间不影响
    heads = sorted((h for h in heads if h.x0 <= indent - _SECTION_INDENT), key=lambda h: h.y0)
    if not heads:
        return lines

    def section(line) -> str | None:
        above = [h for h in heads if h.y1 <= (line.y0 + line.y1) / 2]
        return section_head(above[-1].text) if above else None

    return [ln for ln in lines if ln not in heads and section(ln) in (None, *_KEEP_SECTIONS)]


def group_row(text: str) -> str | None:
    """搜索结果的这一行是不是一个群（「显示名(人数)」，后面可带标签、再带时间）：是就返回显示名。

    时间只在人数、标签后面才去掉：名字里带日期、没有人数的那一行照样不算群。
    """
    row = re.sub(rf"\s*{_ROW_TIME}$", "", fold_punct(text.strip()))
    m = _GROUP_ROW.fullmatch(row)
    return m.group(1).strip() if m else None


def remark_title(text: str, name: str) -> str | None:
    """搜群名 name 搜出来的这一行，是不是一个显示名和群名完全不一样的群：是就返回显示名（多半是备注）。

    显示名和群名有包含关系的不算（名字相近的另一个群，或者群名显示不全），显示名末尾是省略号的也不算。
    显示名和群名只差 I、l、1 这类字的（识字认错，look_alike）也返回。
    这只用来决定点不点开它：点开后还要拿聊天里看得到的和工作台记的最近几条聊天对上（recent_seen），才会发。
    """
    shown = group_row(text)
    if not shown or shown[-1] in _ELLIPSIS:
        return None
    a, b = normalize(shown), normalize(name)
    if not a or not b or a in b or b in a:
        return None
    return shown


RECENT_MIN = 8  # 最近的聊天去掉标点空白后至少这么多字才拿来核对（「好的谢谢」这种哪个群都有）
RECENT_PROBE = 12  # 连续这么多个字对得上就算看到了这条（长消息识字难免认错个别字，不要求整条一字不差）
_EMOJI = re.compile(r"\[[^\[\]\s]{1,6}\]")  # 存档里的表情写成「[微笑]」，聊天里显示的是图


def _letters(text: str) -> str:
    """只留汉字、字母、数字（英文转小写）：识字对标点、空格认不稳。"""
    return "".join(ch for ch in normalize(_EMOJI.sub("", text)) if ch.isalnum())


def recent_usable(recent: list[str] | None) -> bool:
    """工作台记的最近几条里有没有够长、能拿来核对的（recent_seen 只认这些）。"""
    return any(len(_letters(text)) >= RECENT_MIN for text in recent or [])


def recent_seen(lines: list[str], recent: list[str]) -> int:
    """聊天区识字的结果（按屏幕上从上到下的顺序）里，看得到 recent（工作台记的这个群最近几条文字消息）里的几条。

    每条只要有连续 RECENT_PROBE 个字对得上就算（短于这个数的要整条对上）；太短的不算数。
    """
    screen = _letters("".join(lines))
    seen = 0
    for text in recent:
        key = _letters(text)
        if len(key) < RECENT_MIN:
            continue
        width = min(len(key), RECENT_PROBE)
        if any(key[i:i + width] in screen for i in range(len(key) - width + 1)):
            seen += 1
    return seen


def copied_quoted(copied: str, quoted: str, reply: str) -> bool:
    """引用发出后读输入框复制出来的，是不是聊天里还选中着的被引用那条（说明输入框已经空了，回复发出去了）。

    企业微信输入框空着时按 ctrl+c，复制的是聊天里选中的那条（点「引用」时右键选中的）。
    要对上被引用那条连续 RECENT_PROBE 个字（短的要整条对上），又看不到回复本身，才算。
    """
    def plain(text: str) -> str:  # 只留汉字、字母、数字（「一」不当横线去掉）
        return "".join(ch for ch in unicodedata.normalize("NFKC", text).lower() if ch.isalnum())

    q, c, r = plain(quoted), plain(copied), plain(reply)
    if len(q) < RECENT_MIN or not c or not r or r in c:
        return False
    width = min(len(q), RECENT_PROBE)
    return any(q[i:i + width] in c for i in range(len(q) - width + 1))


def match_contact(text: str, name: str) -> TitleMatch | None:
    """单聊标题、搜索结果是不是这个联系人：名字逐字核对，后面只能跟「@微信」「@公司简称」这样的标签
    （识字漏掉 @ 的「微信」也认，标签前可以有空格）；带人数「(n)」的是同名的群，不算。"""
    folded, want = fold_punct(text), fold_punct(name)
    if not want or not folded.startswith(want):
        return None
    suffix = folded[len(want):]
    if re.fullmatch(r"(?:|\s*微信|\s*@[^@\s]{1,20})", suffix) and not re.search(r"\(\d{1,5}\)", suffix):
        return TitleMatch(text, None)
    return None


def find_contact_title(lines: list[str], name: str) -> TitleMatch | None:
    # 名字和标签、人数被拆开时先作为整体核对，不能单独接受前半段。
    if len(lines) > 1:
        joined = "".join(lines)
        if result := match_contact(joined, name):
            return result
    for i, text in enumerate(lines):
        if i + 1 < len(lines) and match_contact(text, name):
            following = fold_punct(lines[i + 1])
            if following.startswith(("@", "微信", "(")):
                continue
        if result := match_contact(text, name):
            return result
    return None


def match_contact_truncated(text: str, name: str) -> str | None:
    # 去掉联系人来源标签后复用群聊截断检查，点开后仍须核对完整标题。
    text = re.sub(r"(?:[@＠][^@＠\s]{1,20}|微信)$", "", text)
    return match_truncated(text, name)


def close_inside(part: str, whole: str, ratio: float = 0.85) -> bool:
    """part 是不是 whole 里连着的一段，允许识字认错一两个字：whole 里和 part 一样长的某一段，相似度到 ratio 就算。"""
    if not part or len(part) > len(whole) + 2:
        return False
    n = len(part)
    return any(SequenceMatcher(None, whole[i:i + n], part).ratio() >= ratio
               for i in range(max(1, len(whole) - n + 1)))


def message_text(text: str) -> str:
    # 表情等符号在截图识字中通常不存在，两边按同一口径去掉。
    return "".join(c for c in normalize(text) if not unicodedata.category(c).startswith(("S", "C")))


_MESSAGE_GLYPHS = str.maketrans("i1|", "lll")


def same_glyphs(text: str) -> str:
    """I、l、1、| 当成同一个字（text 是 message_text 处理过的，大写已变小写；长度不变）。"""
    return text.translate(_MESSAGE_GLYPHS)


def _visual_rows(lines):
    """把识字结果按屏幕上的行排好：同一行（上下有一半以上重叠）的几段按从左到右拼起来。

    识字有时把一行拆成几段，几段的上沿差一两个像素；直接按上沿排序会把后半段排到前半段前面。
    """
    rows: list[list] = []
    for line in sorted(lines, key=lambda ln: ((ln.y0 + ln.y1) / 2, ln.x0)):
        if rows:
            row = rows[-1]
            top, bottom = min(x.y0 for x in row), max(x.y1 for x in row)
            overlap = min(bottom, line.y1) - max(top, line.y0)
            if overlap >= 0.5 * min(bottom - top, line.y1 - line.y0):
                row.append(line)
                continue
        rows.append([line])
    return [sorted(row, key=lambda ln: ln.x0) for row in rows]


def in_reading_order(lines) -> list:
    """几段字按屏幕上看的先后排好（一行一行、从左到右）。"""
    return [ln for row in _visual_rows(lines) for ln in row]


def row_tails(lines, heads, left: float) -> list:
    """别人说的一行被识字切成几段时，紧跟在 heads 后面、起点已经过了 left 的那几段。

    真机 12-23 客服电脑1：客户的话末尾 @ 了人，@ 的名字有底色、被切成单独一段，起点在聊天区中间，
    按左边缘分左右时当成了右边自己发的字，剩下的半句对不上原话，往上翻了 17 屏也没找到。"""
    tails = []
    for row in _visual_rows(lines):
        last = None
        for ln in row:
            if any(ln is head for head in heads):
                last = ln
            elif last is not None and ln.x0 >= left and ln.x0 - last.x1 <= 2 * (ln.y1 - ln.y0):
                tails.append(ln)
                last = ln
            else:
                last = None
    return tails


_AT_ALIAS = re.compile(r"(@[^@()]{1,40}?)\([^()]{1,40}\)")


def drop_at_alias(text: str) -> str:
    """去掉「@名字(别名)」里的括号那段（用在 message_text 处理过的字上）。

    真机 12-07 中粮信托群：企业微信把消息里的 @群主 显示成「@BI-小易-紧急热线…(BI-小易-紧急热线…)」，
    会话存档原话里没有括号，多出来 25 个字，引用时比对过不了。只用来比对、两边都去：名字本身带括号时两边一样去掉。
    """
    return _AT_ALIAS.sub(r"\1", text)


AUTO_AT = 0.6  # 说的话够长时，自动加的「@名字」识字认错几个字也算（两个字的名字错一个：4/6）
AUTO_AT_SAID = 12  # 说的话至少这么多字才许名字认错：「@某某-李工 好的」和「@某某-王工 好的」差一个字就是另一条


def find_text_block(lines, content: str, *, reach_right: float | None = None, fold=None,
                    auto_at: list[str] | None = None):
    """找相邻识字行组成的消息，返回最下面匹配块的屏幕范围。

    reach_right：只认最右边伸到这个横坐标以右的块（自己发的消息靠右，长消息会占满宽度）。
    fold：比对前两边都再这样处理一下（如 drop_at_alias）。
    auto_at：只认前面有「@名字」的块，名字是其中一个。名字和后面说的话分开比：连着比时名字长、话短的，
    「@某某好的」和「@某某收到」有九成一样；话短、名字长的又因为多了名字对不上（真机 12-23）。

    从每一行起往下拼，取最像的那块（一样像取行少的）。真机 12-09 三花、嗨学网：长消息下面紧挨着下一条的
    发送人名字，拼上名字相似度还过 0.8，原来取「最下面」的块就把名字也框了进去，右键落在名字上、弹出的不是消息菜单。
    """
    fold = fold or (lambda text: text)
    target = fold(message_text(content))
    if not target:
        return None
    ats = [same_glyphs(message_text("@" + name)) for name in auto_at or []]
    ats += [at for at in map(drop_at_alias, ats) if at not in ats]

    def alike(text: str) -> float:
        return float(text == target) if len(target) <= 3 else SequenceMatcher(None, text, target).ratio()

    def score_of(text: str) -> tuple[bool, float]:
        """（@ 的名字对得上，说的话有多像）。"""
        if not ats:
            return True, alike(text)
        rests = [t[len(at):] for t in (text, drop_at_alias(text)) for at in ats if same_glyphs(t).startswith(at)]
        if len(target) < AUTO_AT_SAID:  # 「李工」和「李工程师」：名字后面多出几个字的是回给别人的
            rests = [t for t in rests if abs(len(t) - len(target)) <= 1]
        if rests:
            return True, max(alike(t) for t in rests)
        head = same_glyphs(drop_at_alias(text[:-len(target)]))
        close = (len(target) >= AUTO_AT_SAID and head.startswith("@")
                 and max(SequenceMatcher(None, head, at).ratio() for at in ats) >= AUTO_AT)
        return False, alike(text[-len(target):]) if close else 0.0

    longest = 1.5 * len(target) + 10 + max(map(len, ats), default=0)
    rows = _visual_rows(lines)
    candidates = []
    for start in range(len(rows)):
        block: list = []
        best: tuple[tuple[bool, float], tuple] | None = None
        for row in rows[start:]:
            if block:
                previous = block[-1]
                height = max(max(x.y1 for x in previous) - min(x.y0 for x in previous),
                             max(x.y1 for x in row) - min(x.y0 for x in row), 1)
                if min(x.y0 for x in row) - max(x.y1 for x in previous) >= 1.6 * height:
                    break
            block.append(row)
            items = [item for r in block for item in r]
            text = fold(message_text("".join(item.text for item in items)))
            score = score_of(text)
            if score[1] >= (1.0 if len(target) <= 3 else 0.8):
                box = (min(x.x0 for x in items), min(x.y0 for x in items),
                       max(x.x1 for x in items), max(x.y1 for x in items))
                if (reach_right is None or box[2] >= reach_right) and (best is None or score > best[0]):
                    best = (score, box)
            if len(text) > longest:
                break  # 已经比要找的长很多了，再往下拼只会更不像
        if best:
            candidates.append((best[0][0], best[1]))
    # 最下面的那块；名字一字不差的排在认错了几个字的前面
    return max(candidates, key=lambda c: (c[0], c[1][3], c[1][1]))[1] if candidates else None


_MENTION_NAME = re.compile(r"[@＠]([^\s@＠]+)")


def mention_names(text: str) -> list[str]:
    """原话里 @ 了哪些名字（不带 @，长的在前）。企业微信 @ 完会自动在名字后面加一个空格，存档原话里也有。"""
    return sorted({m.group(1) for m in _MENTION_NAME.finditer(text or "")}, key=len, reverse=True)


QUOTE_HEAD = 60  # 找要引用的长消息时只比开头这么多字（太长的消息一屏放不下）

_SEPARATOR = re.compile(
    r"(?:(?P<y>\d{4})年)?"
    r"(?:(?P<mo>\d{1,2})月(?P<d>\d{1,2})日"
    r"|(?P<y2>\d{4})[/-](?P<mo2>\d{1,2})[/-](?P<d2>\d{1,2}?)"
    r"|(?P<mo3>\d{1,2})[/-](?P<d3>\d{1,2}?)"
    r"|(?P<rel>昨天|前天)"
    r"|(?:星期|周)(?P<wd>[一二三四五六日天]))?"
    r"\s*(?P<ap>凌晨|早上|上午|中午|下午|晚上)?\s*"
    r"(?P<h>[01]\d|2[0-3]|\d):(?P<mi>[0-5]\d)")
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def separator_time(text: str, now: datetime) -> datetime | None:
    """聊天里时间分隔线（「14:32」「昨天 14:32」「星期五 09:05」「11月20日 15:00」「2025年11月20日 15:00」）
    表示的本机时间；不是这种整行只有时间的字返回 None。now：现在的本机时间（算「昨天」「星期五」是哪天）。"""
    raw = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()
    m = _SEPARATOR.fullmatch(raw)
    if not m:
        return None
    g = m.groupdict()
    today = now.date()
    try:
        if g["rel"]:
            day = today - timedelta(days=1 if g["rel"] == "昨天" else 2)
        elif g["wd"]:
            day = today - timedelta(days=(today.weekday() - _WEEKDAY[g["wd"]]) % 7 or 7)
        elif g["y2"]:
            day = date(int(g["y2"]), int(g["mo2"]), int(g["d2"]))
        elif g["mo"] or g["mo3"]:
            month, dom = (int(g["mo"]), int(g["d"])) if g["mo"] else (int(g["mo3"]), int(g["d3"]))
            day = date(int(g["y"]) if g["y"] else today.year, month, dom)
            if not g["y"] and day > today:  # 没写年份、月日比今天还晚：是去年的
                day = date(today.year - 1, month, dom)
        else:
            day = today
    except ValueError:  # 不存在的日期（识字认错）
        return None
    if (len(g["h"]) == 2 and g["h"][0] == "0"
            and not any(g[k] for k in ("y", "mo", "y2", "mo3", "rel", "wd", "ap"))):
        # 只有「00:06」这样小时带 0 的：企业微信的时间分隔线写「9:31」不补 0，这是视频、语音的时长
        # （真机 12-08 中意人寿：视频缩略图右下角的「00:06」正好在聊天区中间，被当成分隔线，第 1 屏就停了）
        return None
    hour = int(g["h"])
    if g["ap"] in ("下午", "晚上") and hour < 12 or g["ap"] == "中午" and hour < 11:
        hour += 12
    if hour > 23:
        return None
    return datetime.combine(day, clock(hour, int(g["mi"])))


def quote_target(content: str) -> str:
    """找要引用的消息时拿来比对的那段：短消息整条，长消息只取开头（按 message_text 的口径数字数）。"""
    text = message_text(content)
    return text[:QUOTE_HEAD] if len(text) > QUOTE_HEAD else content


FILE_NAME_ROWS = 3  # 文件卡片里的文件名最多按折成几行拼
_SHOWN_SIZE = re.compile(r"(\d+(?:\.(\d+))?)(字节|[kmg]?b|[kmg])")
_SIZE_UNITS = {"字": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}


def size_fits(text: str, size: int) -> bool | None:
    """文件卡片上写的大小（「1.96M」）和 size 个字节对不对得上；这行字不是大小时返回 None。"""
    m = _SHOWN_SIZE.fullmatch(normalize(text).translate(str.maketrans("il|o", "1110")))
    if m is None:
        return None
    unit = _SIZE_UNITS[m.group(3)[0]]
    return abs(float(m.group(1)) * unit - size) <= unit / 10 ** len(m.group(2) or "")


def find_file_name(lines, name: str, size: int | None = None):
    """文件名可完整显示，也可在中间用省略号截断；取最下面的匹配。

    文件名长时在卡片里折成两行（真机 12-23：24 个字的 PDF，第一行 13 个字，两次撤回都报没找到）：
    左边对齐、上下挨着的几行拼起来再比。
    size：文件有多少字节。文件名下面写的大小对不上的是另一个同名文件，不算（同一天同一个群：1.96M 那份发出后，
    又发了一份名字一字不差的 1.73M）；大小对得上的排在没认出大小的前面。"""
    target = same_glyphs(normalize(name))

    def matched(text: str) -> bool:
        parts = re.split(r"(?:…|\.{2,})", same_glyphs(normalize(text)), maxsplit=1)
        if len(parts) == 1:
            return parts[0] == target
        head, tail = parts
        return bool(len(head) >= 2 and len(tail) >= 2 and len(head) + len(tail) <= len(target)
                    and target.startswith(head) and target.endswith(tail))

    def below(line):
        """紧挨着在 line 下面、左边对齐的那一行。"""
        height = line.y1 - line.y0
        near = [ln for ln in lines if ln is not line and abs(ln.x0 - line.x0) <= height
                and ln.center[1] > line.y1 and ln.y0 - line.y1 <= height]
        return min(near, key=lambda ln: ln.y0, default=None)

    matches = []
    for line in lines:
        block, row = [], line
        while row is not None and len(block) < FILE_NAME_ROWS:
            block.append(row)
            if matched("".join(ln.text for ln in block)):
                under = below(row)
                fits = size_fits(under.text, size) if size is not None and under is not None else None
                if fits is not False:
                    matches.append((bool(fits), (min(ln.x0 for ln in block), block[0].y0,
                                                 max(ln.x1 for ln in block), block[-1].y1)))
                break
            row = below(row)
    return max(matches, key=lambda m: (m[0], m[1][3], m[1][1]))[1] if matches else None
