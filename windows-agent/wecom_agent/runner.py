"""主循环：心跳、领取任务、操作企业微信发送、回报结果。

不依赖 Windows，便于测试；真正操作界面的是 ui.WeComDriver。
"""

import logging
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from wecom_agent.config import AgentConfig
from wecom_agent.server import Server, ServerError, ServerRejected, Task

log = logging.getLogger("wecom_agent")

WORKDIR_PREFIX = "wecom-agent-"
WORKDIR_KEEP_SECONDS = 3600


@contextmanager
def workdir():
    """放下载下来的附件的临时目录，用完删掉。

    发出大文件后企业微信还在后台上传、还开着这个文件，Windows 删不掉（WinError 32）。以前删不掉会抛异常，
    发送程序退出重启、发出去了也没回报结果（12-04 60.8MB 实测）。现在删不掉就先留着，下次发送前清掉一小时以前的。
    """
    sweep_workdirs()
    path = tempfile.mkdtemp(prefix=WORKDIR_PREFIX)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def sweep_workdirs(now: float | None = None) -> None:
    cutoff = (now or time.time()) - WORKDIR_KEEP_SECONDS
    for old in Path(tempfile.gettempdir()).glob(WORKDIR_PREFIX + "*"):
        try:
            if old.is_dir() and old.stat().st_mtime < cutoff:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass


@dataclass
class SendResult:
    ok: bool
    error: str | None = None
    warning: str | None = None  # 发出去了，但有没做到的（如有人没 @ 上），工作台会提示
    # 失败时：确定什么都没发出（一个发送键都没按过）。工作台可以放心换同组的别的号再发
    nothing_sent: bool = False
    # 失败的种类。group_not_found：这个号的企业微信里搜不到这个群；
    # wecom_unavailable：企业微信现在操作不了（被别的窗口挡住、搜索没反应），和在不在群里无关
    reason: str | None = None
    # 引用回复实际怎么发的：native 在企业微信里点了「引用」/ text 在回复开头写明引用的话
    quote_mode: str | None = None


@dataclass
class RecallResult:
    ok: bool  # 这次发出的几条（图片、文件、文字）都撤回了
    error: str | None = None  # 没全撤回时的说明，直接显示给工作台的用户
    recalled: list[str] = field(default_factory=list)  # 撤回了的部分，如「文字」「图片「a.png」」
    reason: str | None = None  # expired：超过撤回时间；not_found：聊天里没找到；group_not_found：搜不到群


class Driver(Protocol):
    def status(self) -> tuple[bool, str]:
        """(企业微信是否可用, 说明)。"""

    def send(self, group_name: str, content: str, files: list[Path] | None = None,
             mentions: list | None = None, quote=None, *, single: bool = False,
             recent: list[str] | None = None, shown_as: list[str] | None = None) -> SendResult:
        """打开群、核对群名、先发图片和文件再发文字（文字里要 @ 的人在企业微信里真正 @）。
        quote：文字要引用的群消息，引用不上就在开头写明引用的话。任何一步不确定都要返回失败，不能发错群。
        recent：工作台记的这个群最近几条文字消息，群在这个号里显示成备注时用来核对是不是这个群。
        shown_as：单聊的好友在企业微信里还可能显示成的名字（备注加备注的企业），逐字核对时也认。"""

    def recall(self, group_name: str, content: str, files: list[Path] | None = None,
               mentions: list | None = None, sent_at: str | None = None, *, single: bool = False,
               recent: list[str] | None = None, shown_as: list[str] | None = None,
               auto_at: list[str] | None = None, sizes: list[int | None] | None = None) -> RecallResult:
        """打开群、核对群名，在聊天里找到之前由本号发出的这几条（图片、文件、文字），右键「撤回」。
        files 里图片已下载（用来认出是哪张），文件只有名字、没有下载。
        auto_at：引用别人的回复，前面自动加的「@名字」可能是哪几个名字。sizes：files 里各个多少字节。
        找不准就不撤，返回失败；只撤自己发的，不能撤错别的消息。"""


class Runner:
    def __init__(self, server: Server, driver: Driver, cfg: AgentConfig, sleep=time.sleep, clock=time.monotonic,
                 watcher=None):
        self.server, self.driver, self.cfg = server, driver, cfg
        self.sleep, self.clock = sleep, clock
        self.watcher = watcher  # scan.Watcher：企业微信要扫码时把画面传给工作台（没有就不管扫码）
        self._scan_warned: float | None = None
        self.pending: tuple[str, SendResult | RecallResult] | None = None  # 已发送（或撤回）但还没成功回报的结果
        self.last_send: float | None = None
        self.stop = threading.Event()
        self.ui_lock = threading.Lock()  # 发送时不做状态检查，避免抢窗口

    # ---------- 心跳 ----------

    def heartbeat_once(self) -> float:
        """报一次状态，返回过多久再报。企业微信要扫码时顺便把画面传给工作台、照做工作台上点的按钮，几秒一次。"""
        shot = None
        with self.ui_lock:
            ready, detail = self.driver.status()
            if self.watcher is not None:
                try:
                    shot = self.watcher.tick()
                except Exception:  # noqa: BLE001  看扫码出错不影响心跳和发送
                    log.exception("看企业微信要不要扫码时出错")
        if shot is not None and shot.blocking:
            ready, detail = False, f"{shot.note}。请管理员在工作台「团队设置 · 发送号」里扫码"
        elif shot is not None and shot.kind == "not_running":
            detail = shot.note
        commands: list[dict] = []
        try:
            commands = self.server.heartbeat(ready, detail) or []
        except (ServerError, ServerRejected) as exc:
            log.warning("心跳失败：%s", exc)
        if self.watcher is not None:
            self._publish()
            if commands:
                with self.ui_lock:
                    self.watcher.handle(commands)
                self._publish()
            if self.watcher.interval:
                return self.watcher.interval
        return self.cfg.heartbeat_seconds

    def _publish(self) -> None:
        try:
            self.watcher.publish(self.server)
        except (ServerError, ServerRejected) as exc:
            if self._scan_warned is None or self.clock() - self._scan_warned >= 60:  # 工作台连不上时不刷屏
                log.warning("把扫码画面传给工作台失败：%s", exc)
                self._scan_warned = self.clock()
        except Exception:  # noqa: BLE001
            log.exception("把扫码画面传给工作台出错")

    def heartbeat_loop(self) -> None:
        while not self.stop.is_set():
            wait = self.cfg.heartbeat_seconds
            try:
                wait = self.heartbeat_once()
            except Exception:  # noqa: BLE001  心跳出错不能让程序退出
                log.exception("检查企业微信状态出错")
            self.stop.wait(wait)

    # ---------- 发送 ----------

    def step(self) -> float:
        """处理一轮，返回下一轮前要等的秒数。"""
        if self.pending:
            task_id, result = self.pending
            try:
                if isinstance(result, RecallResult):
                    self.server.report_recall(task_id, result.ok, result.error, result.recalled, result.reason)
                else:
                    self.server.report(task_id, result.ok, result.error, result.warning,
                                       nothing_sent=result.nothing_sent, reason=result.reason,
                                       quote_mode=result.quote_mode)
            except ServerError as exc:
                log.warning("回报结果失败，稍后重试：%s", exc)
                return self.cfg.poll_seconds
            except ServerRejected as exc:
                log.error("服务端拒收结果，放弃回报：%s", exc)
            self.pending = None

        remaining = 0.0 if self.last_send is None else self.cfg.min_interval_seconds - (self.clock() - self.last_send)
        if remaining > 0:
            # 发送冷却仍生效，只领原账号的撤回。给响应留出余量，旧服务端或请求失败时照原间隔等待。
            if remaining <= 0.25 or self.cfg.long_poll_seconds <= 0:
                return remaining
            asked = self.clock()
            try:
                task, _ = self.server.claim(min(remaining - 0.25, self.cfg.long_poll_seconds), recall_only=True)
            except (ServerError, ServerRejected, ValueError, KeyError, TypeError):
                log.warning("暂不能单独领取撤回，按原发送间隔等待")
                task = None
            if task is None or task.kind != "recall":
                return max(0.0, remaining - (self.clock() - asked))
        else:
            asked = self.clock()
            try:
                task, retry_after = self.server.claim(self.cfg.long_poll_seconds)
            except (ServerError, ServerRejected) as exc:
                log.warning("领取任务失败：%s", exc)
                return max(self.cfg.poll_seconds, 10)
            if task is None:
                if self.cfg.long_poll_seconds > 0 and self.clock() - asked >= self.cfg.long_poll_seconds / 2:
                    return retry_after  # 工作台已经替我们等过了，马上接着问
                # 工作台立刻回了“没有任务”（旧版工作台，或限速中）：隔一会儿再问
                return max(self.cfg.poll_seconds, retry_after)

        started = self.clock()
        if task.kind == "recall":
            # 撤回不是发消息，不算进两次发送的间隔
            self.pending = (task.id, self._recall(task))
            log.info("从领到撤回任务到撤回完成用了 %.2f 秒", self.clock() - started)
            return 0
        self.pending = (task.id, self._send(task))
        self.last_send = self.clock()
        log.info("从领到任务到发送完成用了 %.2f 秒", self.last_send - started)
        return 0

    def _recall(self, task: Task) -> RecallResult:
        from wecom_agent.clipboard import is_image

        log.info("开始撤回 %s（「%s」）", task.id, task.group_name)
        with workdir() as tmp:
            files: list[Path] = []
            for a in task.attachments:
                if is_image(Path(a.filename)):
                    try:
                        files.append(self.server.download(a, Path(tmp)))  # 图片要比对画面才认得出是哪张
                        continue
                    except Exception as exc:  # noqa: BLE001  下载不到就只按名字找，找不到会报出来
                        log.warning("下载要撤回的图片失败：%s", exc)
                # 文件在聊天里显示文件名，按名字找就行，不用下载
                files.append(Path(tmp) / a.id / Path(a.filename.replace("\\", "/")).name)
            with self.ui_lock:
                try:
                    result = self.driver.recall(task.group_name, task.content, files, task.mentions, task.sent_at,
                                                single=task.chat_type == "single", recent=task.recent,
                                                shown_as=task.shown_as, auto_at=task.auto_at,
                                                sizes=[a.size for a in task.attachments])
                except Exception as exc:  # noqa: BLE001
                    log.exception("撤回出错")
                    result = RecallResult(False, f"发送程序撤回时出错，请到企业微信群里看一下撤回了没有：{exc}")
        if result.ok:
            log.info("已撤回 %s", task.id)
        else:
            log.warning("没有全部撤回 %s：%s", task.id, result.error)
        return result

    def _send(self, task: Task) -> SendResult:
        log.info("开始发送 %s 到「%s」", task.id, task.group_name)
        with workdir() as tmp:
            try:
                files = [self.server.download(a, Path(tmp)) for a in task.attachments]
            except Exception as exc:  # noqa: BLE001
                log.warning("下载附件失败：%s", exc)
                return SendResult(False, f"发送电脑下载图片或文件失败，未发送：{exc}", nothing_sent=True)
            quote = task.quote
            if quote is not None and quote.attachment is not None:
                try:
                    quote.image = self.server.download(quote.attachment, Path(tmp))  # 比对画面认出是哪张图
                except Exception as exc:  # noqa: BLE001  下载不到就认不出图，改成在开头写明引用的话
                    log.warning("下载要引用的图片失败：%s", exc)
            with self.ui_lock:
                try:
                    result = self.driver.send(task.group_name, task.content, files,
                                              [] if task.chat_type == "single" else task.mentions, quote,
                                              single=task.chat_type == "single", recent=task.recent,
                                              shown_as=task.shown_as)
                except Exception as exc:  # noqa: BLE001
                    log.exception("发送出错")
                    result = SendResult(False, f"发送程序出错，未确认是否发出，请到群里确认：{exc}")
        if result.ok:
            log.info("已发送 %s%s", task.id, f"（{result.warning}）" if result.warning else "")
        else:
            log.warning("发送失败 %s：%s", task.id, result.error)
        return result

    def run(self) -> None:
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        while not self.stop.is_set():
            wait = self.step()
            if wait > 0:
                self.sleep(wait)
