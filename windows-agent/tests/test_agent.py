"""电脑端发送程序中不依赖 Windows 的部分：群名核对、配置读写、主循环。"""

import pytest

from wecom_agent import config as config_mod
from wecom_agent.config import AgentConfig
from wecom_agent.matching import (drop_record_rows, find_title, match_title, near_miss, recent_seen,
                                  remark_title, section_head)
from wecom_agent.runner import RecallResult, Runner, SendResult
from wecom_agent.server import Attachment, ServerError, ServerRejected, Task


# ---------- 群名核对 ----------


def test_match_title_exact_with_count_and_tags():
    assert match_title("某客户-有数项目群", "某客户-有数项目群").member_count is None
    assert match_title("某客户-有数项目群(23)", "某客户-有数项目群").member_count == 23
    assert match_title("某客户 - 有数项目群（23）外部", "某客户-有数项目群").member_count == 23  # 全角括号、空格
    assert match_title("某客户一有数项目群", "某客户-有数项目群")  # OCR 把横线认成「一」
    assert match_title("abc数据群", "ABC数据群")
    # 不做模糊匹配：多一个字、少一个字、前缀都不算
    for text in ("某客户-有数项目群2", "某客户-有数项目", "A某客户-有数项目群", "某客户-有数项目群(23)x"):
        assert match_title(text, "某客户-有数项目群") is None
    assert match_title("", "") is None


def test_exact_title_ignores_full_width_punctuation_only():
    # 真机 12-03：识字把「BD&BI」认成「BD＆BI」、括号认成全角，逐字核对对不上，报了「搜不到群」
    name = "广州公交-网易-BD&BI-支持"
    assert match_title("广州公交-网易-BD＆BI-支持（48）外部", name, exact_name=True).member_count == 48
    assert match_title("广州公交－网易—BD&BI-支持(48)", name, exact_name=True)
    assert match_title("某客户(北京)项目群", "某客户（北京）项目群", exact_name=True)
    # 数字、字母、空格、汉字仍逐字比：名字相近的群不能当成同一个
    for text in ("测试１群(3)", "测试 1群(3)", "测试l群(3)"):
        assert match_title(text, "测试1群", exact_name=True) is None
    assert match_title("广州公交-网易-ＢＤ&BI-支持(48)", name, exact_name=True) is None
    assert match_title("某客户一期群(3)", "某客户-期群", exact_name=True) is None


def test_title_tag_misread_after_count():
    # 真机 12-03/04 虚拟机（1280×800）：搜索结果里「外部」标签字小，认成「外」「外格」，报了「搜不到群」
    name = "嗨学网-网易-BD-支持"
    assert match_title("嗨学网-网易-BD-支持（17）外", name, exact_name=True).member_count == 17
    assert match_title("九州通-网易-BD-支持（20）外格", "九州通-网易-BD-支持", exact_name=True).member_count == 20
    assert match_title("嗨学网-网易-BD-支持(17) 内", name, exact_name=True).member_count == 17
    assert match_title("嗨学网-网易-BD-支持(17)@微信", name, exact_name=True)
    # 认不准的标签只认在人数后面、最多 3 个字：名字多一个字的另一个群、人数后面一长串、数字，都不算
    for text in ("嗨学网-网易-BD-支持外", "嗨学网-网易-BD-支持外(17)", "嗨学网-网易-BD-支持(17)外部群聊天",
                 "嗨学网-网易-BD-支持(17)2", "嗨学网-网易-BD-支持(17)(3)", "嗨学网-网易-BD-支持(17)ab"):
        assert match_title(text, name, exact_name=True) is None


def test_find_title_split_and_require_count():
    assert find_title(["某客户群", "(12)"], "某客户群", require_count=True).member_count == 12
    assert find_title(["某客户群"], "某客户群", require_count=True) is None  # 同名的个人聊天没有人数
    assert find_title(["其他群(3)", "设置"], "某客户群") is None


# ---------- 配置 ----------


def test_config_roundtrip(tmp_path):
    path = tmp_path / "config.ini"
    cfg = config_mod.load(path)
    assert cfg.server.agent_id == "客服电脑1" and not cfg.ui.calibrated
    cfg.server.url, cfg.server.token = "http://10.0.0.5:8000/", "abc"
    cfg.ui.search_x, cfg.ui.calibrated, cfg.ui.window_width = 0.1234, True, 1400
    config_mod.save(cfg, path)
    loaded = config_mod.load(path)
    assert loaded.server.url == "http://10.0.0.5:8000" and loaded.server.token == "abc"
    assert loaded.ui.search_x == 0.1234 and loaded.ui.calibrated is True and loaded.ui.window_width == 1400
    assert loaded.ui.find_pages == 20  # 往上翻找消息最多 20 屏（12-07 从 6 改）


def test_old_config_without_find_pages(tmp_path):
    # 发送电脑上已有的 config.ini 里没有 find_pages：用默认 20 屏；写了就按写的
    path = tmp_path / "config.ini"
    path.write_text("[ui]\npage_notches = 3\ncalibrated = true\n", encoding="utf-8")
    assert config_mod.load(path).ui.find_pages == 20
    path.write_text("[ui]\nfind_pages = 30\n", encoding="utf-8")
    assert config_mod.load(path).ui.find_pages == 30


# ---------- 主循环 ----------


class FakeServer:
    def __init__(self):
        self.tasks: list[Task] = []
        self.reports: list[tuple[str, bool, str | None]] = []
        self.flags: list[tuple[str, bool, str | None]] = []  # (任务, nothing_sent, reason)
        self.warnings: list[tuple[str, str]] = []
        self.fail_reports = 0
        self.reject_report = False
        self.claim_error: Exception | None = None
        self.retry_after = 0.0
        self.heartbeats: list[tuple[bool, str]] = []
        self.waits: list[float] = []
        self.long_poll = False
        self.clock = None

    def heartbeat(self, ready, detail):
        self.heartbeats.append((ready, detail))

    def claim(self, wait=0, *, recall_only=False):
        if recall_only:
            if self.claim_error:
                raise self.claim_error
            for i, task in enumerate(self.tasks):
                if task.kind == "recall":
                    return self.tasks.pop(i), 0
            return None, 0
        self.waits.append(wait)
        if self.claim_error:
            raise self.claim_error
        if not self.tasks and self.long_poll and self.clock is not None:
            self.clock.t += wait  # 新版工作台：没有任务时留着请求，等满 wait 秒才回
        return (self.tasks.pop(0) if self.tasks else None), self.retry_after

    def download(self, att, folder):
        if att.id == "bad":
            raise ServerError("404")
        path = folder / att.filename
        path.write_bytes(b"x")
        return path

    def report(self, task_id, ok, error, warning=None, nothing_sent=False, reason=None, quote_mode=None):
        self.flags.append((task_id, nothing_sent, reason))
        self.quote_modes = getattr(self, "quote_modes", []) + [(task_id, quote_mode)]
        if warning:
            self.warnings.append((task_id, warning))
        if self.reject_report:
            raise ServerRejected("409")
        if self.fail_reports:
            self.fail_reports -= 1
            raise ServerError("network")
        self.reports.append((task_id, ok, error))


class FakeDriver:
    def __init__(self, results=None):
        self.sent: list[tuple[str, str]] = []
        self.mentions: list = []
        self.results = results or []

    def status(self):
        return True, "企业微信已就绪"

    def send(self, group_name, content, files=None, mentions=None, quote=None, *, single=False, recent=None,
             shown_as=None):
        self.recents = getattr(self, "recents", []) + [recent]
        self.shown_as_seen = getattr(self, "shown_as_seen", []) + [shown_as]
        self.singles = getattr(self, "singles", []) + [single]
        self.sent.append((group_name, content) if not files else (group_name, content, [f.name for f in files]))
        self.mentions.append(mentions)
        self.quotes = getattr(self, "quotes", []) + [quote]
        r = self.results.pop(0) if self.results else SendResult(True)
        if isinstance(r, Exception):
            raise r
        return r


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _runner(server, driver, **kw):
    clock = Clock()
    cfg = AgentConfig(poll_seconds=3, heartbeat_seconds=15, min_interval_seconds=5, **kw)
    return Runner(server, driver, cfg, sleep=lambda s: None, clock=clock), clock


def test_send_and_report():
    server, driver = FakeServer(), FakeDriver([SendResult(True), SendResult(False, "搜不到群")])
    server.tasks = [Task("t1", "群A", "你好"), Task("t2", "群B", "在的")]
    runner, clock = _runner(server, driver)
    assert runner.step() == 0
    assert driver.sent == [("群A", "你好")]
    # 两次发送之间至少间隔 5 秒
    assert runner.step() == 5 and server.reports == [("t1", True, None)]
    clock.t += 5
    runner.step()
    clock.t += 5
    assert runner.step() == 3  # 回报 t2，然后没有任务了
    assert server.reports[-1] == ("t2", False, "搜不到群")


def test_report_retried_until_accepted_and_no_new_claim_meanwhile():
    server, driver = FakeServer(), FakeDriver()
    server.tasks = [Task("t1", "群A", "你好"), Task("t2", "群B", "在的")]
    server.fail_reports = 2
    runner, clock = _runner(server, driver)
    runner.step()
    clock.t += 10
    assert runner.step() == 3 and runner.step() == 3  # 网络问题，回报失败，先不领新任务
    assert len(driver.sent) == 1
    runner.step()
    assert server.reports == [("t1", True, None)] and len(driver.sent) == 2


def test_rejected_report_dropped():
    server, driver = FakeServer(), FakeDriver()
    server.tasks = [Task("t1", "群A", "你好")]
    server.reject_report = True
    runner, clock = _runner(server, driver)
    runner.step()
    clock.t += 10
    runner.step()
    assert runner.pending is None


def test_driver_crash_reported_as_unknown():
    server, driver = FakeServer(), FakeDriver([RuntimeError("boom")])
    server.tasks = [Task("t1", "群A", "你好")]
    runner, clock = _runner(server, driver)
    runner.step()
    clock.t += 10
    runner.step()
    task_id, ok, error = server.reports[0]
    assert not ok and "确认" in error and "boom" in error
    assert server.flags[0] == ("t1", False, None)  # 说不准发没发出，不能换号重发


def test_not_sent_and_reason_reported():
    result = SendResult(False, "搜不到群", nothing_sent=True, reason="group_not_found")
    server, driver = FakeServer(), FakeDriver([result])
    server.tasks = [Task("t1", "群A", "你好")]
    runner, _ = _runner(server, driver)
    runner.step()
    runner.step()
    assert server.reports == [("t1", False, "搜不到群")]
    assert server.flags[-1] == ("t1", True, "group_not_found")


def test_claim_errors_and_rate_limit():
    server, driver = FakeServer(), FakeDriver()
    runner, _ = _runner(server, driver)
    server.retry_after = 7
    assert runner.step() == 7
    server.claim_error = ServerError("down")
    assert runner.step() == 10


def test_heartbeat():
    server, driver = FakeServer(), FakeDriver()
    runner, _ = _runner(server, driver)
    runner.heartbeat_once()
    assert server.heartbeats == [(True, "企业微信已就绪")]


def test_attachments_downloaded_and_passed():
    server, driver = FakeServer(), FakeDriver()
    server.tasks = [Task("t1", "群A", "看图", [Attachment("a1", "截图.png")]), Task("t2", "群A", "", [Attachment("bad", "x.pdf")])]
    runner, clock = _runner(server, driver)
    runner.step()
    assert driver.sent == [("群A", "看图", ["截图.png"])]
    clock.t += 10
    runner.step()
    clock.t += 10
    runner.step()
    assert len(driver.sent) == 1  # 附件下载失败，不发送
    assert server.flags[-1] == ("t2", True, None)  # 什么都没发出，工作台可以换号
    assert server.reports[-1][1] is False and "下载" in server.reports[-1][2]


def test_long_poll_asks_again_immediately():
    # 新版工作台会留着领任务的请求，一有任务马上返回：它等满了还没有任务，就立刻接着问，不再空等 3 秒
    server, driver = FakeServer(), FakeDriver()
    runner, clock = _runner(server, driver)
    server.long_poll, server.clock = True, clock
    assert runner.step() == 0
    assert server.waits == [20]
    # 旧版工作台不会等，立刻回“没有任务”：还是每 3 秒问一次，不会变成不停地问
    server.long_poll = False
    assert runner.step() == 3


def test_long_poll_can_be_turned_off():
    server, driver = FakeServer(), FakeDriver()
    runner, _ = _runner(server, driver, long_poll_seconds=0)
    assert runner.step() == 3 and server.waits == [0]


def test_mentions_passed_to_driver_and_warning_reported():
    from wecom_agent.mention import Mention

    server = FakeServer()
    driver = FakeDriver([SendResult(True, warning="「张三」（群里有 2 个叫「张三」的人，分不清是哪一个）没 @ 上")])
    at = [Mention("张三", "wechat", "wmA")]
    server.tasks = [Task("t1", "群A", "@张三 你好", mentions=at)]
    runner, clock = _runner(server, driver)
    runner.step()
    assert driver.mentions == [at]
    clock.t += 5
    runner.step()
    assert server.reports == [("t1", True, None)]
    assert server.warnings == [("t1", "「张三」（群里有 2 个叫「张三」的人，分不清是哪一个）没 @ 上")]


def test_claim_says_it_can_mention_and_reads_mentions(monkeypatch):
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Server

    sent = []

    def post(path, body, timeout=None):
        sent.append((path, body))
        if path.endswith("/claim"):
            return {"task": {"id": "t1", "group_name": "群A", "content": "@张三 你好",
                             "mentions": [{"name": "张三", "kind": "wechat", "user_id": "wmA",
                                           "aliases": ["比心张三", "", None]}, {"name": ""}]},
                    "retry_after": 0}
        return {}

    server = Server(ServerConfig())
    monkeypatch.setattr(server, "_post", post)
    task, _ = server.claim(5)
    assert sent[0][1]["features"] == ["mentions", "recall", "quote", "single_chat", "scan"]
    assert task.chat_type == "group"
    assert [(m.name, m.kind, m.user_id, m.aliases) for m in task.mentions] == [("张三", "wechat", "wmA", ["比心张三"])]
    assert task.kind == "send"
    server.report("t1", True, None, "没 @ 上")
    assert sent[-1][1]["warning"] == "没 @ 上" and sent[-1][1]["error"] is None
    assert sent[-1][1]["nothing_sent"] is False and sent[-1][1]["reason"] is None
    server.report("t2", False, "搜不到群", nothing_sent=True, reason="group_not_found")
    assert sent[-1][1]["nothing_sent"] is True and sent[-1][1]["reason"] == "group_not_found"
    server.report("t3", True, None, nothing_sent=True, reason="group_not_found")  # 成功时这两个不带
    assert sent[-1][1]["nothing_sent"] is False and sent[-1][1]["reason"] is None


# ---------- 撤回 ----------


def test_recall_matching_text_blocks():
    from wecom_agent.matching import find_text_block
    from wecom_agent.ui import OcrLine

    lines = [OcrLine("第一行", 500, 10, 700, 30), OcrLine("第二行🙂", 500, 32, 700, 52),
             OcrLine("第一行第二行", 500, 100, 700, 120)]
    assert find_text_block(lines, "第一行\n第二行") == (500, 100, 700, 120)
    assert find_text_block(lines[:2], "第一行\n第二行") == (500, 10, 700, 52)
    assert find_text_block([OcrLine("你好啊", 1, 1, 20, 20)], "你好") is None
    assert find_text_block([OcrLine("@张三你好", 1, 1, 20, 20)], "@张三 你好")


def test_text_block_with_auto_at():
    from wecom_agent.matching import find_text_block
    from wecom_agent.ui import OcrLine

    def found(*texts, said, names):
        lines = [OcrLine(t, 500, 10 + 24 * i, 700, 30 + 24 * i) for i, t in enumerate(texts)]
        return find_text_block(lines, said, auto_at=names)

    said, box = "目前开发还在排期受理中。", (500, 58, 700, 78)
    bubble = ("样本名字甲乙:", "这个需求什么时候能上线", "@样本名字甲乙" + said)  # 真机 12-23：识字没认出名字后面的空格
    lines = [OcrLine(t, 500, 10 + 24 * i, 700, 30 + 24 * i) for i, t in enumerate(bubble)]
    assert find_text_block(lines, said) is None  # 原来：名字拉低了相似度，没找到
    assert found(*bubble, said=said, names=["样本名字甲乙"]) == box
    assert found("@样本名字", "甲乙" + said, said=said, names=["样本名字甲乙"])  # 名字折了行
    assert found("@BI-小易-紧急热线好的", said="好的", names=["BI-小易-紧急热线"])
    assert found("@B1-小易-紧急热线好的", said="好的", names=["BI-小易-紧急热线"])  # 名字识错一个字
    assert found("@样本甲(甲工)好的", said="好的", names=["样本甲"])  # 设了别名的同事
    assert found("@样本甲收到", said="收到", names=["别的名字", "样本甲"])
    assert found("@样木名字甲乙" + said, said=said, names=["样本名字甲乙"])  # 说的话够长，名字认错一个字也认
    assert found("@公交-李工 " + said, "@公交-王工 " + said, said=said, names=["公交-李工"])[1] == 10  # 名字全对的优先
    assert found("@样本甲已经处理了", said="已经处理好了", names=["样本甲"])  # 识字漏一个字
    assert found("@样本甲乙丙已经处理好了", said="已经处理好了", names=["样本甲"]) is None
    # 话短时名字差一个字就是回给别人的另一条
    for text in ("@BI-小易-紧急热线收到", "@BI-小数-紧急热线好的", "@样本甲好的", "好的", "BI-小易-紧急热线好的"):
        assert found(text, said="好的", names=["BI-小易-紧急热线"]) is None, text


def test_text_block_leaves_out_next_sender_name():
    # 真机 12-09 三花：消息下面紧挨着下一条的发送人名字，拼上也过 0.8，原来框进了名字、右键落在名字上
    from wecom_agent.matching import find_text_block, mention_names
    from wecom_agent.ui import OcrLine

    content = "@BI-小易-紧急热线0571-22930369 帮忙看下这个数据集为什么一直刷新不出来"
    lines = [OcrLine("三花-王五", 903, 590, 1060, 618),
             OcrLine("@BI-小易-紧急热线0571-22930369帮忙看下这个数据集为什么一直刷新不出来", 903, 628, 2162, 668),
             OcrLine("三花-李江蔚", 903, 708, 1080, 738)]
    assert find_text_block(lines, content) == (903, 628, 2162, 668)
    # 一样的话出现两次时还取下面那条
    lower = [OcrLine(ln.text, ln.x0, ln.y0 + 300, ln.x1, ln.y1 + 300) for ln in lines]
    assert find_text_block(lines + lower, content) == (903, 928, 2162, 968)
    assert mention_names("@张三 @张三丰 你好 @张三") == ["张三丰", "张三"]
    assert mention_names("没有@") == []


def test_at_alias_folded_for_matching():
    # 企业微信把 @群主 显示成「@名字(名字)」，存档原话没有括号：不去括号相似度只有 0.7 左右，认不出
    from wecom_agent.matching import drop_at_alias, find_text_block, message_text, quote_target
    from wecom_agent.ui import OcrLine

    content = ("@BI-小易-紧急热线0571-22930369 @网易-唐伊杰 老师，帮忙看一下，这个用户后台给她设置了权限，"
               "但是登录还是显示无权限，项目列表也点不动，麻烦帮忙看一下怎么回事")
    lines = [OcrLine("@BI-小易-紧急热线0571-22930369(BI-小易-紧急热线0571-22930369) @网易-唐伊杰 老师，帮忙看一", 10, 100, 700, 120),
             OcrLine("下，这个用户后台给她设置了权限，但是登录还是显示无权限，项目列表也点不动，麻烦帮忙看一下怎么回", 10, 124, 700, 144),
             OcrLine("事", 10, 148, 30, 168)]
    target = quote_target(content)
    assert find_text_block(lines, target) is None
    # 长消息只比开头 60 个字：框到开头那几行（最像），不再往下拼
    assert find_text_block(lines, target, fold=drop_at_alias) == (10, 100, 700, 144)
    assert drop_at_alias(message_text("@张三(张三) 你好(测试)")) == "@张三你好(测试)"
    assert drop_at_alias(message_text("你好(测试)")) == "你好(测试)"  # 不是跟在 @名字 后面的括号不动


def test_separator_time():
    from datetime import datetime
    from wecom_agent.matching import separator_time

    now = datetime(2026, 12, 7, 14, 40)  # 星期一
    cases = {"14:32": datetime(2026, 12, 7, 14, 32), "昨天 14:32": datetime(2026, 12, 6, 14, 32),
             "昨天14:32": datetime(2026, 12, 6, 14, 32), "星期五 09:05": datetime(2026, 12, 4, 9, 5),
             "周五 9:05": datetime(2026, 12, 4, 9, 5), "星期一 10:00": datetime(2026, 11, 30, 10, 0),
             "11月20日 15:00": datetime(2026, 11, 20, 15, 0), "2025年11月20日 15:00": datetime(2025, 11, 20, 15, 0),
             "12月25日 10:00": datetime(2025, 12, 25, 10, 0), "下午3:05": datetime(2026, 12, 7, 15, 5),
             "11/2 15:00": datetime(2026, 11, 2, 15, 0), "11/2115:00": datetime(2026, 11, 21, 15, 0),
             "１４：３２": datetime(2026, 12, 7, 14, 32)}
    for text, when in cases.items():
        assert separator_time(text, now) == when, text
    for text in ["折线图14:32", "14:32到", "12月32日 10:00", "25:00", "14:3", "", "董沁",
                 "00:06", "03:15"]:  # 小时补 0 的是视频、语音时长（真机 12-08 中意人寿：视频的「00:06」）
        assert separator_time(text, now) is None, text
    assert separator_time("9:31", now) == datetime(2026, 12, 7, 9, 31)


def test_recall_matching_file_name():
    from wecom_agent.matching import find_file_name
    from wecom_agent.ui import OcrLine

    lines = [OcrLine("年度...报告.xlsx", 500, 10, 700, 30),
             OcrLine("年度…报告.xlsx", 500, 50, 700, 70),
             OcrLine("年度…报告.xls", 500, 90, 700, 110)]
    assert find_file_name(lines, "年度财务报告.xlsx") == (500, 50, 700, 70)
    assert find_file_name(lines, "年度财务报告.pdf") is None


def test_file_name_wrapped_in_card():
    # 真机 12-23 客服电脑2：文件名长，卡片里折成两行，下面是文件大小；识字也是两行
    from wecom_agent.matching import find_file_name
    from wecom_agent.ui import OcrLine

    name = "样本项目升级操作手册第二版本10.0-10.pdf"
    card = [OcrLine("样本项目升级操作手册第二版", 600, 100, 790, 118), OcrLine("本10.0-10.pdf", 601, 122, 700, 140),
            OcrLine("1.96M", 600, 143, 640, 159)]
    assert find_file_name(card, name) == (600, 100, 790, 140)
    assert find_file_name(card, name.replace("-10.", "-11.")) is None  # 差一个数字就是另一个文件
    # 下面那行没对齐、隔得远：不是同一张卡片
    assert find_file_name([card[0], OcrLine("本10.0-10.pdf", 660, 122, 760, 140)], name) is None
    assert find_file_name([card[0], OcrLine("本10.0-10.pdf", 600, 160, 700, 178)], name) is None
    # 折行加省略号
    assert find_file_name([OcrLine("样本项目升级操", 600, 100, 700, 118), OcrLine("作手…-10.pdf", 600, 122, 700, 140)], name)
    # 同名的又发了一份、大小不一样（真机 12-23：先发 1.96M、后发 1.73M）：按大小认是哪一份
    newer = [OcrLine(ln.text.replace("1.96", "1.73"), ln.x0, ln.y0 + 200, ln.x1, ln.y1 + 200) for ln in card]
    assert find_file_name(card + newer, name, 2056461) == (600, 100, 790, 140)
    assert find_file_name(card + newer, name, 1811266) == (600, 300, 790, 340)
    assert find_file_name(newer, name, 2056461) is None  # 屏上只有另一份：往上接着找，不拿它顶
    assert find_file_name(card + newer, name) == (600, 300, 790, 340)
    assert find_file_name(card[:2], name, 2056461)  # 没认出大小：照原来的办法认
    # 同一个文件发了两次：取下面那张
    lower = [OcrLine(ln.text, ln.x0, ln.y0 + 200, ln.x1, ln.y1 + 200) for ln in card]
    assert find_file_name(card + lower, name) == (600, 300, 790, 340)


def test_shown_file_size():
    from wecom_agent.matching import size_fits

    # 真机 12-23 三张卡片写的大小
    assert size_fits("1.96M", 2056461) and size_fits("1.85M", 1934985) and size_fits("1.73 M", 1811266)
    assert size_fits("1.73M", 2056461) is False and size_fits("l.96M", 2056461)
    assert size_fits("35K", 35 * 1024 + 300) and size_fits("35.3KB", 35 * 1024 + 300) and size_fits("800B", 800)
    assert size_fits("35K", 40 * 1024) is False
    for text in ("10.0-10.pdf", "已下载", "14:19", "1.96", ""):
        assert size_fits(text, 2056461) is None


def test_claim_reads_recall_and_reports_recall_result(monkeypatch):
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Server

    sent = []

    def post(path, body, timeout=None):
        sent.append((path, body))
        if path.endswith("/claim"):
            return {"task": None, "retry_after": 0,
                    "recall": {"id": "t9", "group_name": "群A", "content": "发错了",
                               "attachments": [{"id": "a1", "filename": "截图.png", "size": 3}],
                               "sent_at": "2026-11-30T10:00:00+00:00", "deadline": "2026-11-30T10:02:00+00:00",
                               "auto_at": ["样本甲", ""]}}
        return {}

    server = Server(ServerConfig())
    monkeypatch.setattr(server, "_post", post)
    task, _ = server.claim(5)
    assert task.kind == "recall" and task.id == "t9" and task.content == "发错了"
    assert task.attachments[0].filename == "截图.png" and task.sent_at.startswith("2026-11-30T10:00")
    assert task.auto_at == ["样本甲"] and task.attachments[0].size == 3
    server.report_recall("t9", False, "图片没找到", ["文字"], "not_found")
    assert sent[-1] == ("/api/agent/tasks/t9/recall-result",
                        {"agent_id": "客服电脑1", "ok": False, "error": "图片没找到", "recalled": ["文字"],
                         "reason": "not_found"})
    server.report_recall("t9", True, None, ["文字"], "not_found")  # 成功时不带 reason
    assert sent[-1][1]["reason"] is None and sent[-1][1]["error"] is None


class RecallServer(FakeServer):
    def __init__(self):
        super().__init__()
        self.recalls: list[tuple] = []
        self.downloads: list[str] = []

    def download(self, att, folder):
        self.downloads.append(att.filename)
        return super().download(att, folder)

    def report_recall(self, task_id, ok, error, recalled=None, reason=None):
        if self.fail_reports:
            self.fail_reports -= 1
            raise ServerError("network")
        self.recalls.append((task_id, ok, error, list(recalled or []), reason))


class RecallDriver(FakeDriver):
    def __init__(self, results=None):
        super().__init__()
        self.recall_calls: list[tuple] = []
        self.recall_results = results or []

    def recall(self, group_name, content, files=None, mentions=None, sent_at=None, *, single=False, recent=None,
               shown_as=None, auto_at=None, sizes=None):
        self.recall_recents = getattr(self, "recall_recents", []) + [recent]
        self.recall_sizes = sizes
        self.recall_singles = getattr(self, "recall_singles", []) + [single]
        self.recall_calls.append((group_name, content, [(f.name, f.exists()) for f in files or []], sent_at))
        r = self.recall_results.pop(0) if self.recall_results else RecallResult(True, recalled=["文字"])
        if isinstance(r, Exception):
            raise r
        return r


def test_recall_runs_and_reports_without_counting_as_send():
    server, driver = RecallServer(), RecallDriver()
    server.tasks = [Task("t1", "群A", "发错了", [Attachment("a1", "截图.png"), Attachment("a2", "报表.xlsx", 2056461)],
                         kind="recall", sent_at="2026-11-30T10:00:00+00:00"),
                    Task("t2", "群A", "改好的回复")]
    runner, clock = _runner(server, driver)
    assert runner.step() == 0
    # 图片下载下来比对画面；文件只按名字找，不下载
    assert driver.recall_calls == [("群A", "发错了", [("截图.png", True), ("报表.xlsx", False)],
                                    "2026-11-30T10:00:00+00:00")]
    assert driver.recall_sizes == [None, 2056461]
    assert server.downloads == ["截图.png"] and driver.sent == []
    assert runner.step() == 0  # 撤回不占发送间隔：马上回报并领下一条去发
    assert server.recalls == [("t1", True, None, ["文字"], None)]
    assert driver.sent == [("群A", "改好的回复")]


def test_recall_error_and_report_retry():
    server, driver = RecallServer(), RecallDriver([RuntimeError("boom")])
    server.tasks = [Task("t1", "群A", "发错了", kind="recall")]
    server.fail_reports = 1
    runner, clock = _runner(server, driver)
    runner.step()
    assert runner.step() == runner.cfg.poll_seconds  # 回报失败，稍后重试
    runner.step()
    task_id, ok, error, recalled, reason = server.recalls[0]
    assert task_id == "t1" and not ok and "boom" in error and "看一下" in error and recalled == []


# ---------- @ 群成员的文字处理 ----------


def test_split_mentions_in_order_and_repeated():
    from wecom_agent.mention import Mention, split

    a, b = Mention("张三"), Mention("李四")
    parts, missing = split("@张三 你好，@李四 和 @张三 看下", [a, b, a, Mention("王五")])
    assert parts == [a, " 你好，", b, " 和 ", a, " 看下"]
    assert [m.name for m in missing] == ["王五"]


def test_query_stops_at_space_and_is_short():
    from wecom_agent.mention import query_of

    assert query_of("John Smith") == "John"
    assert query_of("国投证券_朱燕军") == "国投证券_朱燕军"
    assert len(query_of("一" * 30)) == 12
    assert query_of("@") == ""  # 群昵称就叫「@」：不筛选（再打 @ 会又弹一个列表）
    assert query_of("张三@ABC") == "张三"


def test_pick_prefers_exact_and_tolerates_width_differences():
    from wecom_agent.mention import Mention, pick

    m = Mention("国投证券_朱燕军", "wechat")
    # 识字把半角下划线认成全角：只差全角半角也认
    assert pick(["国投证券＿朱燕军@微信", "朱燕军"], m) == (0, "")
    # 逐字相同的优先
    assert pick(["国投证券＿朱燕军", "国投证券_朱燕军@微信"], m) == (1, "")
    # 名字只是开头一样的不算
    assert pick(["国投证券_朱燕军2"], m)[0] is None



def test_pick_loose_when_nothing_matches_exactly():
    from wecom_agent.mention import Mention, pick

    m = Mention("思创科技-雒浩东", "wechat")
    # 识字漏了生僻字；输入框里回显的「@…」不算成员
    i, how = pick(["@思创科技-浩东", "思创科技-浩东@微信", "快速会议"], m)
    assert i == 1 and "认错了个别字" in how
    # 来源对不上的不认（要的是微信用户）
    assert pick(["思创科技-浩东@某某科技"], m)[0] is None
    # 两行都像：分不清，不选
    i, why = pick(["思创科技-浩东@微信", "思创科技-雜浩东@微信"], m)
    assert i is None and "分不清" in why
    # 大小写、形近字母
    assert pick(["sIn@微信"], Mention("sln", "wechat"))[0] == 0
    assert pick(["PUMPKlN@微信"], Mention("PUMPKIN", "wechat"))[0] == 0
    # 两个字的名字错一个字不认
    assert pick(["李虎@微信"], Mention("李龙", "wechat"))[0] is None
    # 逐字对得上的优先，不看相近的
    assert pick(["张三丰@微信", "张三@微信"], Mention("张三", "wechat")) == (1, "")


def test_pick_name_with_character_ocr_cannot_read():
    # 12-23 真机：「阧」不在识字的字表里，成员列表里认成「依科」，有一次漏掉了
    from wecom_agent.mention import Mention, pick

    known = frozenset("依科云李龙虎张三微信某公司")
    m = Mention("依阧", "wechat")
    for seen in ("依科@微信", "依@微信"):
        i, how = pick(["@依叫", seen], m, known)
        assert i == 1 and "生僻字" in how
        assert pick([seen], m)[0] is None  # 不知道字表就不猜
    for texts in (["依科@微信", "依云@微信"], ["云科@微信"], ["依科@某某公司"], ["依科"], ["@微信"]):
        assert pick(texts, m, known)[0] is None, texts
    # 字表里有的字认错了照旧不猜；一个认得出的字都没有也不猜；员工不这样认
    assert pick(["李虎@微信"], Mention("李龙", "wechat"), known)[0] is None
    assert pick(["科@微信"], Mention("阧", "wechat"), known)[0] is None
    assert pick(["依科"], Mention("依阧", "internal"), known)[0] is None


def test_pick_colleague_shown_with_alias_in_brackets():
    # 12-07 真机：@平台-小帆 时成员列表里这一行是「平台-小帆(平台-小帆)」，原来认不出
    from wecom_agent.mention import Mention, pick

    m = Mention("平台-小帆", "internal")
    assert pick(["平台-小帆(平台-小帆)", "@平台-小帆"], m) == (0, "")
    assert pick(["张三（Zhang San）@微信"], Mention("张三", "wechat")) == (0, "")
    # 括号里的不是别名、名字本身不一样的照旧不认
    assert pick(["平台-小帆2(平台-小帆)"], m)[0] is None
    # 两个同名（括号里别名不同）分不清
    assert pick(["张三(a)", "张三(b)"], Mention("张三", "internal"))[0] is None


def test_pick_by_alias_from_workbench():
    from wecom_agent.mention import Mention, pick

    m = Mention("PUMPKIN", "wechat", "wm1", ["比心PUMPKIN"])
    assert m.names == ["PUMPKIN", "比心PUMPKIN"]
    assert pick(["比心PUMPKIN@微信"], m) == (0, "")
    # 没给备注时，只有一行带着他的名字也认，说明里写清楚
    i, how = pick(["比心PUMPKIN@微信", "李四"], Mention("PUMPKIN", "wechat"))
    assert i == 0 and "备注" in how
    # 不带来源标签的行（可能是聊天区里新来的消息）只是带着他的名字不算
    assert pick(["PUMPKIN你们看下"], Mention("PUMPKIN"))[0] is None
    # 名字里带着他名字的不止一行：分不清
    assert pick(["比心PUMPKIN@微信", "PUMPKIN2号@微信"], Mention("PUMPKIN", "wechat"))[0] is None


def test_pick_names_with_emoji():
    from wecom_agent.mention import Mention, pick, symbols_only

    # 12-10 东北证券：表情认不出，「Ivy🌻」认成「Ivy」，比较名字时两边都去掉表情
    assert pick(["Ivy @微信"], Mention("Ivy🌻", "wechat")) == (0, "")
    assert pick(["Ivy ", "@微信", "@lvy"], Mention("Ivy🌻", "wechat"))[0] == 0
    assert symbols_only("🎈") and symbols_only("🌻 🌻") and symbols_only("👍🏻")
    assert not symbols_only("Ivy🌻") and not symbols_only("") and not symbols_only("@")
    # 12-10 中泰：名字全是表情，识字只认出「@微信」（那次识字范围里还有工具栏、输入框回显、发送键）
    i, how = pick(["@微信", "干", "快速会议", '"', "@@", "发送（S）"], Mention("🎈", "wechat"))
    assert i == 0 and "表情" in how
    # 只认出标签的不止一行：分不清
    i, why = pick(["@微信", "@微信"], Mention("🎈", "wechat"))
    assert i is None and "分不清" in why
    # 来源对不上、不知道是什么人、员工：都不选
    assert pick(["@某某科技"], Mention("🎈", "wechat"))[0] is None
    assert pick(["@微信"], Mention("🎈"))[0] is None
    assert pick(["@微信"], Mention("🎈", "internal"))[0] is None
    # 其他企业的人：标签至少两个字（输入框回显的「@🎈」可能被认成「@」加一个乱字）
    assert pick(["@网易", "@干"], Mention("🎈", "wecom"))[0] == 0
    assert pick(["@干"], Mention("🎈", "wecom"))[0] is None


def test_pick_names_with_only_punctuation():
    """12-17 泡泡 #61 中矿舟山群：微信客户的名字就是一个下划线「_」，识字认不出，成员列表里只认出「@微信」。"""
    from wecom_agent.mention import Mention, pick, symbols_only

    assert symbols_only("_") and symbols_only("...") and symbols_only("_ _") and symbols_only("·")
    assert not symbols_only("A_") and not symbols_only("_1") and not symbols_only("@_") and not symbols_only("小_")
    # 那次客服电脑3 日志里按画面变化认出的三段：只有「@微信」是只认出来源标签的行
    i, how = pick(["ban", "@微信", "九口贝几"], Mention("_", "wechat"))
    assert i == 1 and "符号" in how
    assert pick(["@微信", "@微信"], Mention("_", "wechat"))[0] is None
    assert pick(["@微信"], Mention("_", "internal"))[0] is None
    # 12-23：名字是只有一笔的字「丨」，那次客服电脑2 日志里认出的几段（「@二」是输入框里回显的「@丨」）
    assert symbols_only("丨") and symbols_only("丨丨") and not symbols_only("丨哥")
    i, how = pick(["@微信", "快速会议", '"', "@二", "发送（S）"], Mention("丨", "wechat"))
    assert i == 0 and "符号" in how
    assert pick(["1@微信", "@1"], Mention("丨", "wechat"))[0] == 0  # 认成了形近的字
    # 识字认得出下划线时照常按名字认
    assert pick(["ban", "_ @微信"], Mention("_", "wechat")) == (1, "")


def test_comparable_ignores_wecom_space_after_mention():
    from wecom_agent.mention import same_text

    assert same_text("@张三 您好", "@张三 您好", ["张三"])
    assert same_text("@张三 您好\r\n第二行", "@张三您好\n第二行", ["张三"])
    assert not same_text("@张三 您好", "@张三 你好", ["张三"])
    # 设了别名的同事：企业微信插进输入框的是「@名字(别名) 」（12-07 真机）
    assert same_text("@平台-小帆(平台-小帆)\u2005测试", "@平台-小帆 测试", ["平台-小帆"])
    assert same_text("@张三（Zhang）\u2005您好", "@张三 您好", ["张三"])
    assert not same_text("@平台-小帆(平台-小帆)测试", "@平台-小帆 测", ["平台-小帆"])
    assert not same_text("@张三丰 您好", "@张三 您好", ["张三"])
    # 回复里自己写着括号（紧挨着名字）：企业微信 @ 后补一个空格，照样对得上
    assert same_text("@张三 (说明)您好", "@张三(说明)您好", ["张三"])
    assert same_text("@张三 （说明）您好", "@张三（说明）您好", ["张三"])
    # 引用回复：输入框前面带着引用条，只看结尾
    from wecom_agent.mention import ends_with
    assert ends_with("「李四：在吗」\n@平台-小帆(平台-小帆)\u2005看下", "@平台-小帆 看下", ["平台-小帆"])
    assert not ends_with("「李四：在吗」\n@平台-小帆(平台-小帆)\u2005看看", "@平台-小帆 看下", ["平台-小帆"])


def test_quote_parsed_downloaded_passed_and_mode_reported(monkeypatch):
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Quote, Server

    body = {"task": {"id": "t1", "group_name": "群A", "content": "好的", "attachments": [], "mentions": [],
                     "quote": {"sender_name": "张三", "msg_type": "image", "content": "", "prefix": "「张三：[图片]」\n- -\n",
                               "attachment": {"id": "a1", "filename": "截图.png"}, "from_self": False,
                               "sent_at": "2026-12-03T10:00:00+00:00"}}, "retry_after": 0}
    srv = Server(ServerConfig())
    monkeypatch.setattr(srv, "_post", lambda path, data, timeout=None: body)
    task, _ = srv.claim()
    assert task.quote == Quote("张三", "image", "", "「张三：[图片]」\n- -\n", None, task.quote.attachment, False,
                               sent_at="2026-12-03T10:00:00+00:00")
    assert task.quote.attachment.filename == "截图.png"

    server, driver = FakeServer(), FakeDriver([SendResult(True, quote_mode="native")])
    server.tasks = [task]
    runner, _ = _runner(server, driver)
    runner.step()
    runner.step()
    assert driver.quotes[0] is task.quote and task.quote.image.name == "截图.png"
    assert server.quote_modes == [("t1", "native")]


def test_calibrate_brings_console_back_before_asking(monkeypatch):
    """企业微信铺满屏幕会盖住黑色窗口：要人按回车前先把黑色窗口切回来，按回车后再切到企业微信去指位置。"""
    from wecom_agent import calibrate

    steps = []

    class Gui:
        def position(self):
            steps.append("position")
            return 10, 20

    class Driver:
        gui = Gui()

        def window(self):
            steps.append("wecom")

    monkeypatch.setattr(calibrate, "console_front", lambda title: steps.append("console") or True)
    monkeypatch.setattr("builtins.input", lambda prompt="": steps.append("enter") or "")
    monkeypatch.setattr(calibrate.time, "sleep", lambda s: None)
    assert calibrate._ask_position(Driver(), "搜索框", seconds=1) == (10, 20)
    assert steps == ["console", "enter", "wecom", "position", "console"]


def test_contact_matching_strict_and_split():
    from wecom_agent.matching import match_contact, find_contact_title, match_contact_truncated
    for text in ("sln", "sln@微信", "sln＠国投证券", "sln微信", "sln @微信"):
        assert match_contact(text, "sln")
    for text in ("sln微信@微信", "sln(3)", "sln（3）", "sln@", "sln@a b", "sln@" + "a" * 21, "Sln@微信"):
        assert not match_contact(text, "sln")
    assert find_contact_title(["sln", "@微信"], "sln")
    assert not find_contact_title(["sln", "(3)"], "sln")
    assert not find_contact_title(["sln", "微信@微信"], "sln")
    assert not find_contact_title(["sln微信", "@微信"], "sln")
    assert match_contact_truncated("很长的联系人名字…@微信", "很长的联系人名字完整名称")


def test_claim_chat_type_for_send_and_recall(monkeypatch):
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Server
    server = Server(ServerConfig())
    for key, chat_type in [("task", "single"), ("recall", "single"), ("task", None), ("recall", None)]:
        data = {"id": "1", "group_name": "sln", "content": "hello"}
        if chat_type:
            data["chat_type"] = chat_type
        monkeypatch.setattr(server, "_post", lambda *a, **kw: {key: data})
        task, _ = server.claim()
        assert task.chat_type == (chat_type or "group")
        assert task.kind == ("send" if key == "task" else "recall")


def test_runner_routes_single_and_suppresses_mentions():
    from wecom_agent.mention import Mention
    server, driver = RecallServer(), RecallDriver()
    at = [Mention("张工", "wechat")]
    server.tasks = [Task("1", "sln", "@张工 你好", mentions=at, chat_type="single"),
                    Task("2", "sln", "@张工 你好", kind="recall", chat_type="single")]
    runner, clock = _runner(server, driver)
    runner.step()
    clock.t += 5
    runner.step()
    assert driver.singles == [True] and driver.mentions == [[]]
    assert driver.recall_singles == [True]


def test_recent_chat_passed_from_claim_to_driver(monkeypatch):
    """工作台给的这个群最近几条聊天交给发送和撤回（群在这个号里显示成备注时点开核对用）；旧版工作台不给也照常。"""
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Server
    server = Server(ServerConfig())
    for key in ("task", "recall"):
        data = {"id": "1", "group_name": "长安汽车", "content": "hi", "recent": ["最近一条聊天的原话", "", None, 3]}
        monkeypatch.setattr(server, "_post", lambda *a, **kw: {key: data})
        assert server.claim()[0].recent == ["最近一条聊天的原话"]
        data.pop("recent")
        assert server.claim()[0].recent == []

    server, driver = RecallServer(), RecallDriver()
    server.tasks = [Task("1", "长安汽车", "你好", recent=["最近一条聊天的原话"]),
                    Task("2", "长安汽车", "你好", kind="recall", recent=["最近一条聊天的原话"])]
    runner, clock = _runner(server, driver)
    runner.step()
    clock.t += 5
    runner.step()
    assert driver.recents == [["最近一条聊天的原话"]] and driver.recall_recents == [["最近一条聊天的原话"]]


def test_shown_as_passed_from_claim_to_driver(monkeypatch):
    """单聊好友在企业微信里还可能显示成的名字（「飞-通用技术集团」）从工作台交给发送；旧版工作台不给也照常。"""
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Server
    server = Server(ServerConfig())
    data = {"id": "1", "group_name": "飞", "content": "hi", "chat_type": "single", "shown_as": ["飞-通用技术集团", "", 3]}
    monkeypatch.setattr(server, "_post", lambda *a, **kw: {"task": data})
    assert server.claim()[0].shown_as == ["飞-通用技术集团"]
    data.pop("shown_as")
    assert server.claim()[0].shown_as == []

    server, driver = RecallServer(), RecallDriver()
    server.tasks = [Task("1", "飞", "你好", chat_type="single", shown_as=["飞-通用技术集团"])]
    runner, _ = _runner(server, driver)
    runner.step()
    assert driver.shown_as_seen == [["飞-通用技术集团"]]


def test_big_file_still_locked_after_send_is_reported(monkeypatch, tmp_path):
    """发出大文件后企业微信还开着它、临时目录删不掉：照样回报已发出，不能抛异常让发送程序退出（12-04 60.8MB 实测）。"""
    import os
    import shutil

    from wecom_agent import runner as runner_mod

    monkeypatch.setattr(runner_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(runner_mod.tempfile, "tempdir", str(tmp_path))
    real_rmtree = shutil.rmtree

    def locked(path, ignore_errors=False, **kw):
        if not ignore_errors:
            raise PermissionError(32, "另一个程序正在使用此文件，进程无法访问。")
        if str(path).startswith(str(tmp_path / runner_mod.WORKDIR_PREFIX)) and "old" not in str(path):
            return None  # 删不掉，先留着
        return real_rmtree(path, ignore_errors=True)

    monkeypatch.setattr(runner_mod.shutil, "rmtree", locked)
    old = tmp_path / (runner_mod.WORKDIR_PREFIX + "old")
    old.mkdir()
    os.utime(old, (0, 0))  # 一小时以前留下的：下次发送前清掉

    server, driver = FakeServer(), FakeDriver()
    server.tasks = [Task("t1", "群A", "手册", [Attachment("a1", "用户手册.docx")])]
    runner, clock = _runner(server, driver)
    assert runner.step() == 0
    assert driver.sent == [("群A", "手册", ["用户手册.docx"])]
    clock.t += 5
    runner.step()
    assert server.reports == [("t1", True, None)]
    assert not old.exists()
    assert [p.name.startswith(runner_mod.WORKDIR_PREFIX) for p in tmp_path.iterdir()] == [True]


@pytest.mark.parametrize("text,remark", [
    ("自助分析(35) 外部", "自助分析"),
    ("自助分析（35）外部", "自助分析"),  # 全角括号
    ("自助分析 (35)", "自助分析"),
    ("长安汽车-网易-BD-支持二期(8)", None),  # 名字更长的另一个群
    ("长安汽车(8)", None),  # 名字是它开头一截的另一个群
    ("长安汽车-网易…(35)", None),  # 群名显示不全
    ("自助分析…(35)", None),  # 备注显示不全：点开后标题也对不上，不点
    ("张三", None),  # 不是群
    ("包含：长安汽车-网易-BD-支持", None),
])
def test_remark_title(text, remark):
    assert remark_title(text, "长安汽车-网易-BD-支持") == remark


@pytest.mark.parametrize("text,shown", [
    ("恒丰银行-网易-Bl运维-支持(42)外部 41分钟前", "恒丰银行-网易-Bl运维-支持"),  # 真机 12-09
    ("恒丰银行-网易-Bl运维-支持（42）外部41分钟前", "恒丰银行-网易-Bl运维-支持"),
    ("自助分析(35) 外部 昨天 18:05", "自助分析"),
    ("自助分析(35)外部 10：46", "自助分析"),
    ("自助分析(35) 星期三", "自助分析"),
    ("自助分析(35) 12/08", "自助分析"),
    ("自助分析(35) 2026/12/08", "自助分析"),
    ("自助分析(35) 刚刚", "自助分析"),
    ("自助分析(35) 3小时前", "自助分析"),
    ("周报群12/08", None),  # 名字里带日期、没有人数：不是群
    ("41分钟前", None),
])
def test_group_row_ignores_time_on_the_right(text, shown):
    from wecom_agent.matching import group_row
    assert group_row(text) == shown


def test_row_time():
    from wecom_agent.matching import row_time
    for text in ("41分钟前", "昨天", "昨天 18:05", "10:46", "10：46", "星期三", "12/08", "12月8日", "2026-12-08", "刚刚"):
        assert row_time(text), text
    for text in ("自助分析(35)", "外部", "测试1群", "12", "包含：张三"):
        assert not row_time(text), text


def test_near_name():
    # 0.9.21（123358d）的 near_name 用例，合到 main 已有的 near_miss 上（同一个判断，只留一个函数）
    name = "海澜集团-网易-BD-支持"
    assert near_miss("海润集团-网易-BD-支持", name)  # 识字认错一个字（真机 12-09）
    assert near_miss("海润集团－网易－BD－支持", name)  # 全角横线也算
    assert not near_miss(name, name)
    assert not near_miss("自助分析", "长安汽车-网易-BD-支持")  # 备注
    assert not near_miss("海澜集团-网易-BD-支持二期", name)  # 名字更长的另一个群
    assert not near_miss("海润之家-网易-BI-支持", name)  # 差了好几个字


def test_look_alike_glyphs():
    from wecom_agent.matching import look_alike
    name = "恒丰银行-网易-BI运维-支持"
    assert look_alike("恒丰银行-网易-Bl运维-支持", name)
    assert look_alike("恒丰银行-网易-B1运维-支持", name)
    assert look_alike("恒丰银行－网易－Bl运维－支持", name)  # 全角横线也算
    assert not look_alike(name, name)  # 一模一样的不算「只差几个字形」
    assert not look_alike("恒丰银行-网易-BD运维-支持", name)
    assert not look_alike("恒丰银行-网易-BI运维-支持二期", name)
    assert not look_alike("自助分析", "长安汽车-网易-BD-支持")
    # 标题核对：只有点开时核对过最近聊天的群才按字形不分来比
    assert remark_title("恒丰银行-网易-Bl运维-支持(42)外部 41分钟前", name) == "恒丰银行-网易-Bl运维-支持"
    assert match_title("恒丰银行-网易-Bl运维-支持(42)", name, exact_name=True) is None
    assert match_title("恒丰银行-网易-Bl运维-支持(42)", name, exact_name=True, glyphs=True).member_count == 42
    assert match_title("恒丰银行-网易-BD运维-支持(42)", name, exact_name=True, glyphs=True) is None
    assert find_title(["恒丰银行-网易-B1运维-支持(42) 外部"], name, True, exact_name=True, glyphs=True)


def test_recent_seen_tolerates_wrapping_and_misread_ends():
    recent = ["我的识别码是 ABC-123，麻烦帮忙看一下报表为什么打不开[微笑]", "好的谢谢", "另一个群才有的一句话，这里看不到"]
    # 换行拆开、标点空格认得不一样、开头一个字认错，都还算看到了这一条；「好的谢谢」太短不算数
    assert recent_seen(["孔煜", "我的识刖码是ABC一123,麻烦帮忙", "看一下报表为什么打不开", "好的谢谢"], recent) == 1
    assert recent_seen(["好的谢谢", "收到"], recent) == 0
    assert recent_seen([], recent) == 0



def test_near_miss_one_or_two_chars_misread():
    # 真机 12-09：「海澜集团」认成「海润集团」是识字认错，不是设了备注
    assert near_miss("海润集团-网易-BD-支持", "海澜集团-网易-BD-支持")
    assert near_miss("海润集困-网易-BD-支持", "海澜集团-网易-BD-支持")
    assert not near_miss("海润集困-网异-BD-支持", "海澜集团-网易-BD-支持")  # 差三个字：不算
    assert not near_miss("自助分析", "长安汽车-网易-BD-支持")  # 备注：长度都不一样
    assert not near_miss("海澜集团-网易-BD-支持", "海澜集团-网易-BD-支持")
    assert not near_miss("测试2群", "测试1群")  # 太短的名字差一个字就是另一个群，不往识字认错上说


def test_search_panel_keeps_only_contacts_and_groups():
    # 真机 12-17 客服电脑3 搜「杨诚」识到的原样（位置是左上角）：联系人一个，聊天记录里又出现一次
    from wecom_agent.ui import OcrLine
    seen = [("联系人", 88, 66), ("杨诚@微信", 141, 103), ("微信联系人", 140, 125), ("群聊", 89, 176),
            ("上海证券-网易-BD-支持（21）外部", 142, 213), ("昨天", 430, 221), ("包含：杨诚", 141, 235),
            ("聊天记录", 90, 287), ("上海证券-网易-BD-支持（21)", 142, 322), ("28条相关聊天记录", 141, 346),
            ("杨诚@微信", 141, 386), ("杨诚：……", 146, 409), ("进入全局搜素（Ctrl+Alt+F）", 141, 472),
            ("查找所有聊天、邮件、文档、微盘等", 141, 495)]
    lines = [OcrLine(t, x, y, x + 12 * len(t), y + 16) for t, x, y in seen]
    kept = [ln.text for ln in drop_record_rows(lines)]
    assert kept == ["杨诚@微信", "微信联系人", "上海证券-网易-BD-支持（21）外部", "昨天", "包含：杨诚"]
    # 认不出靠左的分区标题：原样不动（名字就叫「群聊」的结果和别的结果一样缩进，不当标题）
    flat = [OcrLine("群聊", 141, 100, 170, 116), OcrLine("杨诚@微信", 141, 140, 230, 156)]
    assert drop_record_rows(flat) == flat
    assert section_head("聊天记录 查看更多") == "聊天记录" and section_head("28条相关聊天记录") is None


def test_pick_skips_same_name_from_another_source():
    """12-17 泡泡 #68 国贸信托群两个「张艳荣」：微信那位（发送号备注「国贸信托张艳荣」）和浙商金汇信托的企业微信用户。"""
    from wecom_agent.mention import Mention, pick

    rows = ["张艳荣@浙商金汇信托", "国贸信托张艳荣@微信"]
    # 带着备注：按备注认出微信那位
    assert pick(rows, Mention("张艳荣", "wechat", "wm1", ["国贸信托张艳荣", "云夜九星"])) == (1, "")
    # 没拿到备注：名字逐字相同的只有其他企业那位，来源对不上不点她，按「带着他名字的备注」认出微信那位
    i, how = pick(rows, Mention("张艳荣", "wechat"))
    assert i == 1 and "备注" in how
    # 只剩来源对不上的同名人：不选，说明写清楚
    i, why = pick(["张艳荣@浙商金汇信托"], Mention("张艳荣", "wechat"))
    assert i is None and "来源对不上" in why and "微信用户" in why
    # 要 @ 其他企业那位：照常点她
    assert pick(rows, Mention("张艳荣", "wecom")) == (0, "")
    # 要 @ 同事、列表里同名的是客户：不点
    assert pick(["张艳荣@微信"], Mention("张艳荣", "internal"))[0] is None
    # 没认出来源标签的行不算对不上（识字可能把「@微信」拆到别处）；不知道是什么人时照旧
    assert pick(["张艳荣", "@微信"], Mention("张艳荣", "wechat")) == (0, "")
    assert pick(["张艳荣@浙商金汇信托"], Mention("张艳荣")) == (0, "")


def test_retry_queries_for_member_filter():
    from wecom_agent.mention import Mention, retry_queries

    # 备注、名字最后一段、微信名；和第一次筛的一样的、一个字的不要
    assert retry_queries(Mention("晶立方-张学锋", "wechat", "wm1", ["张学峰", "剑啸西风"]), "晶立方-张学锋") == \
        ["张学峰", "张学锋", "剑啸西风"]
    assert retry_queries(Mention("国投证券_朱燕军", "wechat"), "国投证券_朱燕军") == ["朱燕军"]
    assert retry_queries(Mention("张三", "wechat"), "张三") == []
    assert retry_queries(Mention("PUMPKIN", "wechat", "wm1", ["PUMPKIN", "比心PUMPKIN"]), "PUMPKIN") == ["比心PUMPKIN"]
    assert retry_queries(Mention("公司-李", "wechat"), "公司-李") == []


def test_recall_during_send_interval_no_duplicate_or_early_send():
    server, driver = RecallServer(), RecallDriver()
    server.tasks = [Task("a", "群甲", "一"), Task("b", "群乙", "二")]
    runner, clock = _runner(server, driver)
    runner.step()
    clock.t += 3.5
    server.tasks.append(Task("a", "群甲", "一", kind="recall"))
    assert runner.step() == 0
    assert driver.recall_calls == [("群甲", "一", [], None)]
    assert driver.sent == [("群甲", "一")]
    server.fail_reports = 1
    assert runner.step() == 3
    assert runner.step() == 1.5
    assert server.recalls == [("a", True, None, ["文字"], None)]
    assert len(driver.recall_calls) == len(driver.sent) == 1
    clock.t += 1.5
    runner.step()
    assert driver.sent[-1] == ("群乙", "二")


@pytest.mark.parametrize("error", [ServerRejected("404"), ServerError("timeout")])
def test_cooldown_error_does_not_advance_send(error):
    server, driver = FakeServer(), FakeDriver()
    server.tasks = [Task("a", "群甲", "一"), Task("b", "群乙", "二")]
    runner, clock = _runner(server, driver)
    runner.step()
    server.claim_error = error
    assert runner.step() == 5
    assert len(driver.sent) == 1
    clock.t += 5
    server.claim_error = None
    runner.step()
    assert driver.sent[-1] == ("群乙", "二")


def test_recall_only_separate_path_and_reject_send(monkeypatch):
    from wecom_agent.config import ServerConfig
    from wecom_agent.server import Server

    server = Server(ServerConfig())

    def post(path, body, timeout):
        assert path == "/api/agent/claim-recall"
        assert body["wait"] == 4.75
        return {"task": {"id": "b", "group_name": "群乙", "content": "二"}}

    monkeypatch.setattr(server, "_post", post)
    with pytest.raises(ServerRejected):
        server.claim(4.75, recall_only=True)


def test_cooldown_wait_budget_and_poll_disabled(monkeypatch):
    server, driver = FakeServer(), FakeDriver()
    runner, clock = _runner(server, driver)

    def claim(wait, *, recall_only):
        assert recall_only and wait == 4.75
        clock.t += wait
        return None, 0

    monkeypatch.setattr(server, "claim", claim)
    runner.last_send = clock.t
    assert runner.step() == 0.25
    assert runner.step() == 0.25
    runner.cfg.long_poll_seconds = 0
    runner.last_send = clock.t
    assert runner.step() == 5
    assert not driver.sent
