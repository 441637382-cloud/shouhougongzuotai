"""粗查一段文字里有没有不能给别的客户看的信息（手机号、邮箱、IP、密码口令）。

只是兜底：客户名称、人名、账号这类没有固定格式的，由 AI 检查（app/ai/auto_review.py）。
"""

import re
import traceback

# 前后只排除字母数字和点，汉字紧挨着写的也要认出来（re 的 \w 包含汉字）
_IP = re.compile(r"(?<![A-Za-z0-9_.])(?:\d{1,3}\.){3}\d{1,3}(?![A-Za-z0-9_]|\.\d)")
_PATTERNS = [
    ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("邮箱", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")),
    ("密码或密钥", re.compile(
        r"(?i)(?:密码|口令|password|passwd|pwd|token|secret|access[_ ]?key|secret[_ ]?key)\s*(?:是|为)?\s*[:：=]\s*\S{4,}")),
]
# 四段数字也可能是版本号（如 6.3.0.1）：第一段 10 以上、前面不是 v / 版本 的才算 IP
_VERSION_BEFORE = re.compile(r"(?i)(?:v|版本|version)\s*$")


def _ips(text: str) -> list[str]:
    out = []
    for m in _IP.finditer(text):
        parts = [int(p) for p in m.group(0).split(".")]
        if any(p > 255 for p in parts) or parts[0] < 10 or m.group(0) in ("127.0.0.1",):
            continue
        if _VERSION_BEFORE.search(text[max(0, m.start() - 8):m.start()]):
            continue
        out.append(m.group(0))
    return out


def hits(text: str | None) -> list[str]:
    """查到的敏感信息类别，如 ["手机号", "IP 地址"]；没有返回空。"""
    text = text or ""
    checked = re.sub(r"(?i)((?:密码|口令|password|passwd|pwd|token|secret|access[_ ]?key|secret[_ ]?key)\s*(?:是|为)?\s*[:：=]\s*)\[密码\]", "", text)
    found = [label for label, pattern in _PATTERNS if pattern.search(checked)]
    if _ips(text):
        found.append("IP 地址")
    return found


def trace(exc: BaseException) -> str:
    """写日志用：错误类型和出错位置，不带错误说明（数据库、模型的报错里常带客户原文）。"""
    return type(exc).__name__ + "\n" + "".join(traceback.format_tb(exc.__traceback__)).rstrip()


# 口语写法没有分隔符时只认紧随的半角值，避免把「密码过期」「账号权限问题」当作凭据。
_ACCOUNT = r"(?:账号|帐号|账户|帐户|用户名)"
_SECRET = r"(?:密码|口令|账密|帐密|(?i:\b(?:password|passwd|pwd)\b))"
_PAIR_LABEL = rf"(?:{_ACCOUNT}\s*(?:[/／]\s*)?(?:密码|口令)|账密|帐密)"
_PAIR = re.compile(rf"{_PAIR_LABEL}(?!错误|过期|异常)\s*(?:是|为)?\s*[:：=]?\s*"
                   r"(?:[^\s，。；、,;|/／]+\s*[/／]\s*[^\s，。；、,;|]+|[!-~]+[ \t]+[!-~]+)")
_VALUE = r"(?!\[(?:密码|账号|邮箱|手机号|IP)\])([!-~]+)"
_PASSWORD = re.compile(rf"(?<!\[)({_SECRET})(\s*(?:已?(?:修改|重置|改))?(?:是|为)?\s*[:：=]?\s*){_VALUE}")
# 「root/xxx 登录」「admin / xxx」这种没写「密码」两个字的。前面是斜杠、点的当成网址路径不管。
_LOGIN = re.compile(r"(?i)(?<![\w./-])(?:root|admin|administrator|postgres|oracle)\s*[/／]\s*"
                    r"(?=[!-~]*[0-9@#$%^&*!])(?=[!-~]*[a-z])[!-.0-~]{4,}(?![!-~])")
# 「密码已经修改了，修改为 xxx」这种中间隔了话的
_CHANGED = re.compile(r"((?:密码|口令)[^。；;\r\n]{0,20}?改(?:为|成)\s*[:：]?\s*)(?=[!-~]*\d)[!-~]{6,}")
_USER = re.compile(rf"(?<!\[)({_ACCOUNT})(\s*(?:是|为)?\s*[:：=]?\s*){_VALUE}")


def _credential(m, *, password=False, paired=False):
    label, separator, value = m.groups()
    if value[0] in ":=" or value in (",", ";", ".", "|"):
        return m.group()
    if password:
        if separator.rstrip().endswith((":", "：", "=")):
            separator = separator.rstrip() + " "
        return label + separator + "[密码]"
    if not separator and value.rstrip(",.|").isalpha() and not paired:
        return m.group()
    return label + separator + "[账号]"


def _mask_segment(m):
    segment = _PASSWORD.sub(lambda v: _credential(v, password=True), m.group())
    paired = "[密码]" in segment
    return _USER.sub(lambda v: _credential(v, paired=paired), segment)


def mask(text: str | None) -> str:
    """遮盖常见敏感值，版本号不作为 IP。"""
    text = text or ""
    text = _PAIR.sub("[账号]/[密码]", text)
    text = _LOGIN.sub("[账号]/[密码]", text)
    text = _PATTERNS[0][1].sub("[手机号]", text)
    text = _PATTERNS[1][1].sub("[邮箱]", text)
    text = _PATTERNS[2][1].sub(lambda m: re.sub(r"(?<=[:：=])\s*\S{4,}$", " [密码]", m.group()), text)
    text = _CHANGED.sub(r"\1[密码]", text)
    text = re.sub(r"[^。；;\r\n]+", _mask_segment, text)
    ips = set(_ips(text))
    return _IP.sub(lambda m: "[IP]" if m.group() in ips and not _VERSION_BEFORE.search(text[max(0, m.start()-8):m.start()]) else m.group(), text)
