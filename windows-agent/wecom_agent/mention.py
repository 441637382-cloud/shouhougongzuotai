"""回复里要 @ 的群成员：把回复拆成「文字、@某人、文字……」，在 @ 成员列表里认出要选的那一个。

只做纯文字处理，不碰界面，便于测试。真正在企业微信里打 @、选人的是 ui.WeComDriver。
宁可选不中（按普通文字发出并告诉工作台），也不能选错人。
"""

import re
import unicodedata
from dataclasses import dataclass, field

# 企业微信 @ 完一个人后，常在名字后面跟一个特殊空格；比较输入框内容时把这些都当成普通空格
_SPACES = re.compile(r"[  -​  　]")
# 看不见的字符：表情后面的变体选择符、连接符、控制字符等。企业微信的输入框会丢掉其中一些
# （12-23 客服电脑1：1.4 万字的回复里两个 U+FE0F 没了，三次都判成没填进去、没发出；12-17 三条「@名字」后面的 U+007F 也是），
# 比较输入框内容时两边都不算
INVISIBLE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x9f\xad\u200c-\u200f\u202a-\u202e\u2060-\u2064\ufe00-\ufe0f\ufeff]")
# 成员列表里外部联系人名字后面的来源标签，如「张三@微信」「李四@某某公司」
_SOURCE_TAG = re.compile(r"^\s*[@＠]\s*(\S.*)$")
# 名字后面括号里的别名：企业微信对设了别名的同事显示成「名字(别名)」（12-07 真机：「平台-小帆(平台-小帆)」）
_ALIAS_NOTE = re.compile(r"^\s*[(（][^()（）]*[)）]")
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—―−ー一"})
QUERY_MAX = 12  # 打 @ 后最多再输入多少个字来筛选成员


@dataclass
class Mention:
    name: str  # 群里显示的名字（群昵称优先），和企业微信 @ 列表里的一致
    kind: str = ""  # internal 本企业员工 / wechat 微信用户 / wecom 其他企业的企业微信用户
    user_id: str = ""
    # 同一个人在 @ 列表里可能显示的别的名字：这台电脑登录的号给他设的备注、他的微信名（工作台给的）。
    # 12-07 「平台-小数」号把 PUMPKIN 备注成「比心PUMPKIN」，列表里按备注显示，只认 PUMPKIN 就认不出
    aliases: list[str] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        out = [self.name]
        for alias in self.aliases:
            if alias and alias.strip() and alias not in out:
                out.append(alias)
        return out


def split(content: str, mentions: list[Mention]) -> tuple[list[str | Mention], list[Mention]]:
    """按 mentions 的先后顺序在回复里找「@名字」，拆成文字和要 @ 的人交替的几段。

    返回 (各段, 回复里找不到的 @)。找不到的不 @，原文照常发出。
    """
    parts: list[str | Mention] = []
    missing: list[Mention] = []
    pos = 0
    for m in mentions:
        if not m.name:
            continue
        at = content.find("@" + m.name, pos)
        if at < 0:
            missing.append(m)
            continue
        parts.append(content[pos:at])
        parts.append(m)
        pos = at + 1 + len(m.name)
    parts.append(content[pos:])
    return [p for p in parts if p != ""], missing


def query_of(name: str) -> str:
    """打 @ 后接着输入哪几个字来筛选成员：名字里第一个空白之前的部分（企业微信遇到空格会收起列表）。

    名字里的 @ 也不打：在成员列表里再打 @ 会又弹出一个列表（12-04 群昵称就叫「@」的客户，按了发送键
    却被列表吃掉）。名字开头就是 @ 时返回空，不筛选。
    """
    return re.split(r"[\s@＠]", name.strip(), maxsplit=1)[0][:QUERY_MAX]


# 「公司-名字」这类群昵称里分隔公司和名字的符号
_SEGMENT_SEP = re.compile(r"[-_—–－＿·・|｜/／]")


def retry_queries(m: Mention, first: str) -> list[str]:
    """用名字筛不出人（成员列表筛空了自己收起）时，换着再筛的字，最多三个：
    这个号给他设的备注、名字最后一段（「晶立方-张学锋」的「张学锋」）、其他别名（微信名）。

    12-17 泡泡 #71 锦江-三铝群：群昵称「晶立方-张学锋」，发送号给他的备注是「张学锋-锦江」，企业微信
    按「晶立方-张学锋」筛不出他（列表按备注显示、也按备注筛）；工作台拿到的备注还是旧的「张学峰」。"""
    parts = [p for p in _SEGMENT_SEP.split(m.name.strip()) if p.strip()]
    tried = [m.aliases[0]] if m.aliases else []
    if len(parts) > 1:
        tried.append(parts[-1])
    tried += m.aliases[1:]
    out: list[str] = []
    for text in tried:
        q = query_of(text)
        if len(q) >= 2 and q != first and q not in out:
            out.append(q)
    return out[:3]


def has_at(text: str) -> bool:
    return "@" in text or "＠" in text


def _symbol(ch: str) -> bool:
    """表情和符号（🌻、🎈、★、肤色、连接表情用的不可见字符）：识字认不出，比较名字时两边都去掉。"""
    return unicodedata.category(ch) in ("So", "Sk", "Me", "Cf", "Co") or "\ufe00" <= ch <= "\ufe0f"


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_DASHES)
    text = "".join(ch for ch in text if not _symbol(ch))
    return re.sub(r"\s+", "", text).lower()


# 算汉字、但只有一笔的字：识字当成线条，从来不认成字
_STROKES = frozenset("丨丶丿亅")


def symbols_only(name: str) -> bool:
    """名字里没有一个识字认得出的字：全是表情、符号（12-10 中泰证券群的客户就叫「🎈」），
    或者只有下划线、点这类标点（12-17 泡泡 #61 中矿舟山群的客户就叫「_」，成员列表里识字只认出「@微信」），
    或者只有一笔的字（有个群的微信客户就叫「丨」，12-16 到 12-23 @ 他 21 次都没 @ 上，也是只认出「@微信」）。
    名字里有 @ 的不算：@ 不打进去筛选（见 query_of），成员列表没筛过，只认出来源标签的行不知道是谁。"""
    return bool(name.strip()) and not has_at(name) and not any(
        ch.isalnum() and ch not in _STROKES for ch in _norm(name))


@dataclass
class Candidate:
    text: str
    tag: str | None  # 名字后面的来源标签（「微信」「某某公司」），没有时为 None
    exact: bool  # 名字逐字相同（不只是全角半角、横线、空格的差别）


def candidate(text: str, name: str) -> Candidate | None:
    """成员列表里识别出的一行是不是这个人（允许后面带括号里的别名、来源标签）。不做模糊匹配。"""
    raw = text.strip()
    for exact, a, b in ((True, raw, name.strip()), (False, _norm(raw), _norm(name))):
        if not b or not a.startswith(b):
            continue
        rest = _ALIAS_NOTE.sub("", a[len(b):], count=1)
        if not rest.strip():
            return Candidate(raw, None, exact)
        tag = _SOURCE_TAG.match(rest)
        if tag:
            return Candidate(raw, tag.group(1).strip(), exact)
    return None


KIND_LABEL = {"internal": "同事", "wechat": "微信用户", "wecom": "其他企业的人"}


def _tag_clash(tag: str | None, kind: str) -> bool:
    """认出了来源标签，又明明白白不是他那种来源：是另一个同名的人。

    没认出标签（None）不算对不上：识字可能把客户的「@微信」拆成单独一段（12-10「Ivy🌻」），不能因此不认。"""
    return bool(kind) and tag is not None and not _tag_fits(tag, kind)


def _tag_fits(tag: str | None, kind: str) -> bool:
    if kind == "internal":
        return tag is None
    if kind == "wechat":
        return tag is not None and "微信" in tag and "企业" not in tag
    if kind == "wecom":
        return tag is not None and not ("微信" in tag and "企业" not in tag)
    return True


# 识字常把这些认混（12-07 云端复现：「sln」认成「sIn」）：比较时当成同一个
_LOOKALIKE = str.maketrans({"i": "l", "1": "l", "|": "l", "丨": "l", "0": "o"})


def _fold(text: str) -> str:
    return _norm(text).translate(_LOOKALIKE)


def _distance(a: str, b: str) -> int:
    """两段字差几个字（增、删、换各算一个）。"""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _allowed(name: str) -> int:
    """名字认错几个字以内还算他：两个字以内的一个都不能错，再长的大约每 2.5 个字容一个，最多 3 个。"""
    n = len(name)
    return 0 if n <= 2 else min(3, max(1, int(n * 0.4)))


def _split_tag(text: str) -> tuple[str, str | None]:
    """成员列表一行拆成名字和来源标签（最后一个 @ 后面的「微信」「某某公司」）。"""
    raw = text.strip()
    at = max(raw.rfind("@"), raw.rfind("＠"))
    if at <= 0:
        return raw, None
    return raw[:at].strip(), raw[at + 1:].strip() or None


def loose(text: str, name: str) -> str | None:
    """名字逐字对不上时，这一行像不像他。像就返回怎么认的，不像返回 None。

    - 名字认错了一两个字：生僻字、繁体字识字常认错或漏掉（12-07 云端复现：雒浩东→浩东、偲→德、嶷→疑、
      魚→鱼、貓→猫），大小写 I/l、数字 0/字母 o 也常认混；
    - 列表里显示的是备注名，备注里带着他的名字（「比心PUMPKIN」）。
    """
    base, tag = _split_tag(text)
    a, b = _fold(base), _fold(name)
    if not a or not b or base.startswith(("@", "＠")):
        return None
    if a == b:
        return "识字认混了大小写或形近的字母"
    # 备注只有外部联系人有，成员列表里他那一行后面带来源标签（「@微信」）；不带标签的行可能是聊天区里的字
    if tag is not None and len(b) >= 2 and b in a:
        return "列表里的名字带着他的名字（多半是备注名）"
    if _allowed(b) and abs(len(a) - len(b)) <= _allowed(b) and _distance(a, b) <= _allowed(b):
        return "识字认错了个别字"
    return None


def _reads_as(base: str, name: str, readable: frozenset[str]) -> bool:
    """名字里有字表（readable）里没有的字时，识字认出的 base 是不是只在这些字上和名字不一样。

    字表里没有的字再清楚也认不对，会认成别的字、拆成两个或漏掉；名字里其余的字都要对得上，至少有一个。"""
    chars = _norm(name)
    odd = {ch for ch in chars if ch.isalnum() and ch not in readable}
    if not odd or not any(ch.isalnum() and ch not in odd for ch in chars):
        return False
    pattern = "".join(".{0,2}" if ch in odd else re.escape(_fold(ch)) for ch in chars)
    return re.fullmatch(pattern, _fold(base)) is not None


def _pick_unreadable(texts: list[str], m: Mention, readable: frozenset[str]) -> int | None:
    """名字里有识字的字表里没有的字：成员列表按他的名字筛过、只剩一个带来源标签的人，来源和其余的字都对得上，就是他。

    真机 12-23 微信客户「依阧」：「阧」不在字表里，四次认成「依科」「依」，两个字的名字错一个字不猜（见 _allowed），都没 @ 上。
    万一点错了人，插进输入框的名字和回复对不上，发送前整段核对会退回普通文字。员工没有来源标签，不这样认。"""
    if m.kind not in ("wechat", "wecom"):
        return None
    rows = [(i, base, tag) for i, (base, tag) in enumerate(map(_split_tag, texts)) if tag is not None]
    if len(rows) != 1:
        return None
    i, base, tag = rows[0]
    return i if _tag_fits(tag, m.kind) and any(_reads_as(base, n, readable) for n in m.names) else None


def _tag_only(text: str) -> str | None:
    """成员列表一行只认出了来源标签（「@微信」「@某某公司」），名字一个字都没认出来：返回标签，否则 None。"""
    raw = _norm(text)
    if not raw.startswith("@") or "@" in raw[1:]:
        return None
    return raw[1:] or None


def _pick_symbols_only(texts: list[str], m: Mention) -> tuple[int | None, str]:
    """名字全是表情或符号时，在按它筛过的成员列表里找只认出来源标签的那一行。

    真机 12-10 中泰证券群 @「🎈」：企业微信按表情筛得出他（列表只剩「🎈 @微信」一行），识字只认出「@微信」。
    只在知道他是微信用户或其他企业的人时这样认（员工没有来源标签，一行什么字都认不出）；
    输入框里回显的「@🎈」可能被认成「@」加一个乱字，所以其他企业的标签至少要两个字。
    这样的行正好一行才选；点错了人，插进输入框的名字和回复对不上，发送前整段核对会退回普通文字。
    """
    if m.kind not in ("wechat", "wecom"):
        return None, f"「{m.name}」名字全是表情或符号，识字认不出，成员列表里找不到他"
    rows = [i for i, t in enumerate(texts)
            if (tag := _tag_only(t)) and _tag_fits(tag, m.kind) and (m.kind == "wechat" or len(tag) >= 2)]
    if len(rows) == 1:
        return rows[0], f"名字全是表情或符号、识字认不出，按筛选后成员列表里唯一一个来源对得上的「{texts[rows[0]].strip()}」认的"
    if rows:
        return None, f"「{m.name}」名字全是表情或符号，筛选后成员列表里有 {len(rows)} 个来源对得上的人，分不清是哪一个"
    return None, f"「{m.name}」名字全是表情或符号，识字认不出，成员列表里找不到他"


def pick(texts: list[str], m: Mention, readable: frozenset[str] | None = None) -> tuple[int | None, str]:
    """在成员列表识别出的各行里找要 @ 的人。返回 (第几行, 说明)。

    找到时说明一般为空；是按相近的字认出来的，说明里写怎么认的。找不到或分不清时第几行为 None，说明写原因。

    1. 只看名字和要 @ 的人一样的行（可以带来源标签）；逐字相同的优先，没有才看只差全角半角、横线、空格的。
       名字以外还认工作台给的他的别的名字（这个号给他设的备注、他的微信名）。
       认出了来源标签、又明明白白不是他那种来源的（要 @ 微信用户，这行是「@某某公司」）是另一个同名的人，不算
       （12-17 泡泡 #68 国贸信托群两个「张艳荣」：只剩其他企业那位名字逐字相同时，原来会直接点她）。
    2. 同名的不止一个时，按来源（员工没有标签、微信用户带「@微信」、其他企业带公司名）再筛一次。
    3. 还剩不止一个，就分不清是哪一个，不选。
    4. 一个逐字对得上的都没有时，再找「像他」的行（识字认错个别字、备注名里带着他的名字，见 loose），
       来源也要对得上，并且只有一行像才选。列表已经被企业微信按打进去的名字筛过；万一点错了人，
       企业微信插进输入框的名字和回复对不上，发送前整段核对会退回普通文字，不会 @ 错人。
    5. 名字里有识字的字表（readable，不知道就不给）里没有的字，见 _pick_unreadable。
    名字里的表情、符号识字认不出，比较时两边都去掉（「Ivy🌻」认作「Ivy」）；名字全是表情或符号的见 _pick_symbols_only。
    """
    names = m.names
    found, other = [], []
    for i, t in enumerate(texts):
        c = next((c for n in names if (c := candidate(t, n))), None)
        if c and _tag_clash(c.tag, m.kind):
            other.append(c.text)
        elif c:
            found.append((i, c))
    if not found:
        close = [(i, how) for i, t in enumerate(texts)
                 if (how := next((h for n in names if (h := loose(t, n))), None))
                 and (not m.kind or _tag_fits(_split_tag(t)[1], m.kind))]
        if len(close) == 1:
            i, how = close[0]
            return i, f"按相近的字认的「{texts[i].strip()}」：{how}"
        if len(close) > 1:
            return None, f"成员列表里有 {len(close)} 个和「{m.name}」相近的名字，分不清是哪一个"
        if readable and (i := _pick_unreadable(texts, m, readable)) is not None:
            return i, f"名字里有识字认不出的生僻字，按筛选后成员列表里只剩的「{texts[i].strip()}」认的"
        if symbols_only(m.name):
            return _pick_symbols_only(texts, m)
        if other:
            return None, f"成员列表里叫「{m.name}」的只有来源对不上的（{'、'.join(other)}），不是要 @ 的{KIND_LABEL.get(m.kind, '人')}"
        return None, f"成员列表里没有找到「{m.name}」"
    exact = [(i, c) for i, c in found if c.exact]
    found = exact or found
    if len(found) == 1:
        return found[0][0], ""
    fits = [(i, c) for i, c in found if _tag_fits(c.tag, m.kind)] if m.kind else []
    if len(fits) == 1:
        return fits[0][0], ""
    return None, f"群里有 {len(found)} 个叫「{m.name}」的人，分不清是哪一个"


def comparable(text: str, names: list[str], *, drop_alias: bool = False) -> str:
    """比较输入框内容时用：统一换行和特殊空格，去掉每个「@名字」后面紧跟的空白（企业微信会自己加一个）。

    drop_alias：「@名字(别名)」也当成「@名字」。设了别名的同事，企业微信 @ 上以后插进输入框的就是这样
    （12-07 真机：点中「平台-小帆(平台-小帆)」后输入框里是「@平台-小帆(平台-小帆) 」）。只用在输入框那边。
    """
    alias = r"(?:[(（][^()（）\n]*[)）])?" if drop_alias else ""
    text = _SPACES.sub(" ", INVISIBLE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")))
    for name in sorted(set(names), key=len, reverse=True):
        text = re.sub(re.escape("@" + name) + alias + r"[ \t]*", "@" + name + " ", text)
    return re.sub(r" +\n", "\n", text).strip()


def _box_readings(got: str, names: list[str]) -> list[str]:
    # 回复里自己写着「@张三(说明)」时，输入框原样对得上；别名那种去掉括号才对得上：两种读法都试
    return [comparable(got, names), comparable(got, names, drop_alias=True)]


def same_text(got: str, expected: str, names: list[str]) -> bool:
    want = comparable(expected, names)
    return want in _box_readings(got, names)


def ends_with(got: str, expected: str, names: list[str]) -> bool:
    """引用回复时输入框前面可能还带着引用条：只看结尾。"""
    want = comparable(expected, names)
    return any(have.endswith(want) for have in _box_readings(got, names))
