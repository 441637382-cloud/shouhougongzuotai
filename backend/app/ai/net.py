"""调模型、检索接口时，连不上就等一下再连几次。

真机 12-22 泡泡 #96：有一下域名解析失败（Name or service not known），AI 建议当场判成生成失败，要同事点「重新生成」。
只重试没连上的（域名解析不了、连接被拒、连接超时）：请求还没发出去，不会重复计费；连上以后出的错照旧直接报。
"""

import logging
import time
from collections.abc import Callable

import httpx

log = logging.getLogger(__name__)

WAITS = (1, 3, 6)  # 每次没连上后等多少秒再连，都没连上就按原来的办法报错
QUICK = (1,)  # 查知识、向量：连不上时建议照样能写，只多试一次，不拖着


def connect(send: Callable[[], httpx.Response], waits: tuple[float, ...] = WAITS,
            *, deadline: float | None = None) -> httpx.Response:
    for wait in waits:
        try:
            return send()
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if deadline is not None and deadline - time.monotonic() <= wait:
                raise
            log.warning("没连上，%d 秒后再连：%s", wait, exc)
            time.sleep(wait)
    return send()
