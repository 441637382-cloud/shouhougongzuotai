"""排查用：单聊里、引用这个号自己发的消息时，企业微信的引用条是空的（8 像素高的灰条，没有原话），核对不了。

只在测试群、回复以 PREFIX 开头、引用这个号自己发的文字时走这里：点了「引用」后依次试几种办法，每步存一张输入框截图、
记一行结果，最后带着引用条照常发出去，到会话存档里看是不是真引用。平时的发送不会走到这里。
查清后连同 ui.py 里的调用一起删掉。
"""

import logging
import time
from datetime import datetime
from pathlib import Path

from wecom_agent.config import LOG_DIR

log = logging.getLogger("wecom_agent")

GROUP = "测试1群-外部客户两个员工账号"
PREFIX = "【引用条排查】"
LINES = "第一行\n第二行\n第三行"


def wanted(group: str, content: str, quote) -> bool:
    return (group == GROUP and content.startswith(PREFIX) and quote is not None
            and bool(quote.from_self) and quote.msg_type == "text")


def bar_rows(shot) -> str:
    """灰底（247 上下）占了哪些行：整行大半是灰底才算。"""
    grey = shot.convert("L")
    w, h = grey.size
    data = grey.tobytes()
    rows = [y for y in range(h) if sum(1 for v in data[y * w:(y + 1) * w] if 244 <= v <= 250) > w * 0.5]
    return f"{rows[0]}-{rows[-1]} 共 {len(rows)} 行" if rows else "没有"


class Probe:
    def __init__(self, driver, compose, base_texts, quote):
        self.driver, self.compose, self.base_texts, self.quote = driver, compose, base_texts, quote
        self.out: Path = LOG_DIR / "quote-probe" / f"{datetime.now():%Y%m%d-%H%M%S}"
        self.out.mkdir(parents=True, exist_ok=True)

    def look(self, tag: str, wait: float = 1.0) -> bool:
        from wecom_agent.ui import normalize

        time.sleep(wait)
        shot = self.driver._grab(self.compose)[0]
        shot.save(self.out / f"{tag}.png")
        seen = [ln for ln in self.driver.ocr.read(self.compose, image=shot) if normalize(ln.text) not in self.base_texts]
        ok = self.driver._looks_quoted(seen, self.quote, (self.compose, shot))
        log.info("引用条排查 %s：灰条 %s；核对%s；认出 %s", tag, bar_rows(shot), "通过" if ok else "不过",
                 [ln.text for ln in seen])
        return ok

    def copied(self, tag: str) -> None:
        """全选复制，看剪贴板里有没有能认出引用的是哪条的东西。各格式原样存成文件（只有测试群的内容）。"""
        self.driver.clip.set_text("__probe__")
        self.driver._keys("ctrl+a")
        self.driver._keys("ctrl+c")
        time.sleep(0.4)
        for index, (name, data) in enumerate(self.driver.clip.raw()):
            if data is not None:
                (self.out / f"clip-{tag}-{index}.bin").write_bytes(data)
            log.info("引用条排查 %s：剪贴板 %d %s %s", tag, index, name, "读不出" if data is None else f"{len(data)} 字节")
        self.look(f"{tag}-选中着", 0.1)
        self.driver._keys("end")

    def erase(self, text: str) -> None:
        for _ in text:
            self.driver._keys("backspace")

    def resize(self) -> None:
        """窗口窄 60 像素再改回来，逼企业微信把输入框重新排一遍。"""
        from wecom_agent.ui import SWP_NOACTIVATE, SWP_NOZORDER, _window_rect, user32

        hwnd = self.driver._win.hwnd
        left, top, width, height = _window_rect(hwnd)
        try:
            user32.SetWindowPos(hwnd, 0, left, top, width - 60, height, SWP_NOZORDER | SWP_NOACTIVATE)
            time.sleep(0.6)
        finally:
            user32.SetWindowPos(hwnd, 0, left, top, width, height, SWP_NOZORDER | SWP_NOACTIVATE)

    def run(self) -> None:
        self.look("1-点了引用")
        self.copied("2-空条时复制")
        self.driver._paste("测")
        self.look("3-放一个字")
        self.erase("测")
        self.driver._paste(LINES)
        self.look("4-放三行字")
        self.erase(LINES)
        self.look("5-删掉三行字")
        self.resize()
        self.look("6-改窗口宽再改回")
        self.driver._paste("测")
        self.look("7-改宽后放一个字")
        self.copied("8-有字时复制")
        self.erase("测")
        self.look("9-删掉这个字")
