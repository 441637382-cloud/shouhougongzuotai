"""通道监控：出问题持续几分钟才报、同一问题不刷屏、恢复再报一次、几项合成一张卡片；告警页的接口。"""

from datetime import datetime, timedelta, timezone

import pytest

from app import db, monitor, popo
from app.config import settings
from app.models import (AlertEvent, AlertState, CandidateStatus, Channel, KnowledgeCandidate, SendAgent, SendStatus,
                        SendTask, TokenUsage)

ME = "yiyongjie@corp.netease.com"


class Clock:
    def __init__(self):
        self.base = datetime.now(timezone.utc)
        self.offset = timedelta()

    def __call__(self):
        return self.base + self.offset

    def skip(self, **kw):
        self.offset += timedelta(**kw)


@pytest.fixture()
def env(client, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(monitor, "now", clock)
    sent = []

    def send(receiver, **kw):
        if env_state["fail"]:
            raise popo.PopoError("泡泡返回错误（HTTP 200，errcode=65612）robot has no visible for user")
        sent.append({"to": receiver, **kw})
        return "msg-1"

    env_state = {"fail": False}
    monkeypatch.setattr(popo, "ready", lambda: True)
    monkeypatch.setattr(popo, "send", send)
    monkeypatch.setattr(settings, "send_agent_token", "token")
    monkeypatch.setattr(settings, "monitor_receivers", ME)
    monkeypatch.setattr(settings, "sso_redirect_uri", "https://help-analysis.163yun.com/api/auth/sso/callback")
    monkeypatch.setattr(monitor, "_beats", {})
    return clock, sent, env_state


def agent(agent_id="客服电脑2", ready=True, unready_minutes=0, account="平台-小数"):
    with db.SessionLocal() as session:
        row = session.get(SendAgent, agent_id) or SendAgent(agent_id=agent_id)
        row.last_seen = datetime.now(timezone.utc)
        row.wecom_ready = ready
        row.account_name = account
        row.detail = None if ready else "企业微信未登录（只看到了登录窗口），请在这台电脑上登录客服账号"
        row.unready_since = None if ready else datetime.now(timezone.utc) - timedelta(minutes=unready_minutes)
        session.add(row)
        session.commit()


def states():
    with db.SessionLocal() as session:
        return {s.key: s for s in session.query(AlertState).all()}


def test_send_agent_not_ready_reports_after_debounce_then_repeats_and_recovers(env):
    clock, sent, _ = env
    agent(ready=False, unready_minutes=1)
    assert monitor.run_once() == []  # 才 1 分钟，不报
    assert states()["send_agent:客服电脑2"].status == "bad"
    clock.skip(minutes=2)
    assert monitor.run_once() == []
    clock.skip(minutes=3)  # 持续 6 分钟了
    notices = monitor.run_once()
    assert [n.kind for n in notices] == ["problem"]
    assert len(sent) == 1 and sent[0]["to"] == ME
    card = sent[0]
    assert "发送电脑 平台-小数" in card["title"] and "出问题" in card["title"]  # 用登录的企业微信号的名字
    assert "企业微信没就绪" in card["body"] and "登录窗口" in card["body"]
    assert card["url"] == "https://help-analysis.163yun.com/#team/alerts" and card["prefix"] == "alert"
    # 没恢复：30 分钟内不再报
    for _ in range(3):
        clock.skip(minutes=9)
        agent(ready=False, unready_minutes=7)
        assert monitor.run_once() == []
    clock.skip(minutes=4)  # 距上次通知 31 分钟
    assert [n.kind for n in monitor.run_once()] == ["repeat"]
    assert "还没恢复" in sent[-1]["title"]
    # 第二次之后间隔加倍：再过 31 分钟不报，过 61 分钟才报
    clock.skip(minutes=31)
    assert monitor.run_once() == []
    clock.skip(minutes=30)
    assert [n.kind for n in monitor.run_once()] == ["repeat"]
    assert len(sent) == 3
    # 恢复：报一次「已恢复」，之后安静
    agent(ready=True)
    assert [n.kind for n in monitor.run_once()] == ["recovery"]
    assert "已恢复" in sent[-1]["title"] and "前后" in sent[-1]["body"]
    clock.skip(minutes=40)
    assert monitor.run_once() == []
    assert len(sent) == 4
    with db.SessionLocal() as session:
        kinds = [e.kind for e in session.query(AlertEvent).order_by(AlertEvent.id)]
    assert kinds == ["problem", "repeat", "repeat", "recovery"]


def test_short_blip_is_not_reported(env):
    clock, sent, _ = env
    agent(ready=False, unready_minutes=0)
    monitor.run_once()
    clock.skip(minutes=3)
    monitor.run_once()
    agent(ready=True)
    clock.skip(minutes=1)
    assert monitor.run_once() == []
    assert sent == []
    assert states()["send_agent:客服电脑2"].status == "ok"


def test_offline_agent_and_problems_in_same_round_share_one_card(env, monkeypatch):
    clock, sent, _ = env
    agent("客服电脑1", ready=True, account="数帆小易")
    agent("客服电脑2", ready=False, unready_minutes=20)
    with db.SessionLocal() as session:
        session.get(SendAgent, "客服电脑1").last_seen = datetime.now(timezone.utc) - timedelta(minutes=10)
        session.commit()
    notices = monitor.run_once()
    assert sorted(n.state.key for n in notices) == ["send_agent:客服电脑1", "send_agent:客服电脑2"]
    assert len(sent) == 1
    assert sent[0]["title"] == "【工作台告警】2 项出问题"
    assert "离线" in sent[0]["body"] and "没就绪" in sent[0]["body"]


def test_muted_item_is_not_reported(env, client):
    clock, sent, _ = env
    agent(ready=False, unready_minutes=20)
    r = client.put("/api/monitor/items/send_agent:客服电脑2/mute", json={"muted": True})
    assert r.status_code == 200, r.text
    assert monitor.run_once() == []
    row = next(i for i in client.get("/api/monitor").json()["items"] if i["key"] == "send_agent:客服电脑2")
    assert row["status"] == "bad" and row["muted"] is True
    assert sent == []


def test_popo_failure_is_recorded_and_retried_later(env):
    clock, sent, state = env
    state["fail"] = True
    agent(ready=False, unready_minutes=20)
    assert [n.kind for n in monitor.run_once()] == ["problem"]
    with db.SessionLocal() as session:
        event = session.query(AlertEvent).one()
    assert event.ok is False and "65612" in event.error
    assert states()["send_agent:客服电脑2"].notified_at is None
    clock.skip(minutes=1)
    assert monitor.run_once() == []  # 刚失败过，5 分钟内不再试
    state["fail"] = False
    clock.skip(minutes=5)
    assert [n.kind for n in monitor.run_once()] == ["problem"]
    assert len(sent) == 1
    assert states()["send_agent:客服电脑2"].notify_count == 1


def test_wecom_archive_errors_reported_with_ip_hint(env, monkeypatch):
    clock, sent, _ = env
    monkeypatch.setattr(settings, "wecom_corp_id", "corp")
    monkeypatch.setattr(settings, "wecom_archive_secret", "secret")
    monkeypatch.setattr(settings, "wecom_archive_private_key_files", {"2": "/tmp/x.pem"})
    monitor.note_ok("wecom_archive")
    monitor.run_once()
    assert states()["wecom_archive"].status == "ok"
    for _ in range(3):
        monitor.note_error("wecom_archive", RuntimeError("GetChatData 失败：301042 whiteip not match"))
    monitor.run_once()
    row = states()["wecom_archive"]
    assert row.status == "bad" and "可信 IP" in row.detail
    clock.skip(minutes=6)
    assert [n.state.key for n in monitor.run_once()] == ["wecom_archive"]
    assert "会话存档" in sent[0]["title"]
    monitor.note_ok("wecom_archive")
    assert [n.kind for n in monitor.run_once()] == ["recovery"]


def _task(status, error=None, agent_id="客服电脑1", minutes_ago=1, channel=Channel.WECOM, queued_minutes=None):
    t = datetime.now(timezone.utc)
    with db.SessionLocal() as session:
        task = SendTask(channel=channel, group_id="g1", group_name="测试1群", content="hi", status=status,
                        agent_id=agent_id if status != SendStatus.QUEUED else None, assigned_agent=agent_id,
                        error=error, created_at=t - timedelta(minutes=queued_minutes or minutes_ago),
                        finished_at=None if status == SendStatus.QUEUED else t - timedelta(minutes=minutes_ago))
        session.add(task)
        session.commit()


def test_three_failed_sends_in_a_row_and_backlog(env):
    clock, sent, _ = env
    agent("客服电脑1", ready=True, account="数帆小易")
    _task(SendStatus.SENT, minutes_ago=30)
    _task(SendStatus.FAILED, "没找到群", minutes_ago=20)
    _task(SendStatus.FAILED, "没找到群", minutes_ago=10)
    monitor.run_once()
    assert states()["send_fail:wecom:客服电脑1"].status == "ok"
    _task(SendStatus.FAILED, "窗口被挡住", minutes_ago=1)
    # 连着 3 条没发出，从第一条失败算已经 20 分钟：马上报
    assert [n.state.key for n in monitor.run_once()] == ["send_fail:wecom:客服电脑1"]
    row = states()["send_fail:wecom:客服电脑1"]
    assert row.status == "bad" and "连着 3 条" in row.detail and "窗口被挡住" in row.detail
    _task(SendStatus.QUEUED, queued_minutes=3, agent_id="客服电脑1")
    assert monitor.run_once() == []  # 排了 3 分钟：超过 2 分钟才算排队，再过 2 分钟才报
    clock.skip(minutes=2)
    assert [n.state.key for n in monitor.run_once()] == ["send_backlog:wecom"]
    assert "排队超过 2 分钟" in sent[-1]["body"]
    _task(SendStatus.SENT, minutes_ago=0)
    with db.SessionLocal() as session:
        for task in session.query(SendTask).filter(SendTask.status == SendStatus.QUEUED):
            task.status = SendStatus.CANCELLED
        session.commit()
    assert sorted(n.state.key for n in monitor.run_once()) == ["send_backlog:wecom", "send_fail:wecom:客服电脑1"]
    assert sent[-1]["title"] == "【工作台恢复】2 项已恢复"


def test_model_gateway_failures_from_usage(env, monkeypatch):
    clock, sent, _ = env
    with db.SessionLocal() as session:
        for i in range(3):
            session.add(TokenUsage(purpose="suggest", model="deepseek-flash", ok=False, error="网关 502 Bad Gateway",
                                   created_at=datetime.now(timezone.utc) - timedelta(minutes=10 - i)))
        session.add(TokenUsage(purpose="suggest", model="deepseek-flash", ok=False, error="eval", is_eval=True,
                               created_at=datetime.now(timezone.utc)))
        session.commit()
    # 连着 3 次失败、从第一次失败算已经 10 分钟：这一轮就报
    assert [n.state.key for n in monitor.run_once()] == ["llm"]
    row = states()["llm"]
    assert row.status == "bad" and "502" in row.detail
    assert "AI 回复建议" in sent[0]["title"]
    with db.SessionLocal() as session:
        session.add(TokenUsage(purpose="round_query", model="deepseek-flash", ok=True))
        session.commit()
    assert [n.kind for n in monitor.run_once()] == ["recovery"]


def test_cards_not_synced_for_a_day(env, monkeypatch):
    clock, sent, _ = env
    monkeypatch.setattr(settings, "cards_sync_token", "t")
    with db.SessionLocal() as session:
        cand = KnowledgeCandidate(question="怎么导出", answer="点导出", status=CandidateStatus.APPROVED,
                                  reviewed_at=datetime.now(timezone.utc) - timedelta(hours=40), branch="有数",
                                  customer_question="怎么导出", kind="howto")
        session.add(cand)
        session.flush()
        cand.card_id = "bi-verified-wb-" + cand.id.hex[:12]
        session.commit()
    monitor.run_once()
    row = states()["cards_sync"]
    assert row.status == "bad" and "1 条" in row.detail and "没有记录" in row.detail


def test_failed_check_category_keeps_states(env, monkeypatch):
    clock, sent, _ = env
    agent(ready=False, unready_minutes=20)
    assert len(monitor.run_once()) == 1

    def boom(session):
        raise RuntimeError("查库出错")

    monkeypatch.setattr(monitor, "check_wecom", boom)
    clock.skip(minutes=1)
    monitor.run_once()
    assert states()["send_agent:客服电脑2"].notified_at is not None  # 没删掉，恢复正常后不会当新问题再报一遍


def test_alert_page_api_settings_test_and_drill(env, client):
    clock, sent, _ = env
    data = client.get("/api/monitor").json()
    assert data["receivers"] == [ME] and data["after_minutes"] == 5 and data["popo_ready"] is True
    r = client.put("/api/monitor/settings", json={"receivers": ["zhangsan", "ZhangSan@corp.netease.com", ME],
                                                  "after_minutes": 3, "repeat_minutes": 60})
    assert r.status_code == 200, r.text
    assert r.json()["receivers"] == ["zhangsan@corp.netease.com", ME]
    assert r.json()["after_minutes"] == 3 and r.json()["repeat_minutes"] == 60
    assert client.put("/api/monitor/settings", json={"receivers": ["不是邮箱 x"]}).status_code == 422
    # 测试：发给每个接收人
    r = client.post("/api/monitor/test")
    assert r.status_code == 200, r.text
    assert [s["to"] for s in sent] == ["zhangsan@corp.netease.com", ME]
    assert "测试" in sent[0]["title"]
    sent.clear()
    # 演练：1 分钟后报，结束后报恢复，然后清掉
    r = client.post("/api/monitor/drill", json={"minutes": 3})
    assert r.status_code == 200 and r.json()["drill"]["by"] == "李四"
    assert client.post("/api/monitor/drill", json={"minutes": 3}).status_code == 409
    assert client.post("/api/monitor/check").status_code == 200
    assert sent == []
    clock.skip(minutes=1, seconds=5)
    client.post("/api/monitor/check")
    assert len(sent) == 2 and "演练" in sent[0]["title"]
    assert client.delete("/api/monitor/drill").status_code == 200
    data = client.post("/api/monitor/check").json()
    assert "已恢复" in sent[-1]["title"]
    assert data["drill"] is None and not any(i["key"] == "drill" for i in data["items"])
    assert [e["kind"] for e in data["events"]] == ["recovery", "problem", "test"]


def test_alert_page_is_admin_only(env, client):
    teams = {t["name"]: t["id"] for t in client.get("/api/teams").json()}
    r = client.post("/api/staff", json={"name": "王五", "username": "wangwu", "password": "secret-123",
                                        "role": "support", "team_id": next(iter(teams.values()))})
    assert r.status_code in (200, 201), r.text
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as other:
        assert other.post("/api/auth/login", json={"username": "wangwu", "password": "secret-123"}).status_code == 200
        assert other.get("/api/monitor").status_code == 403


def test_watchdog_reports_backend_down_and_recovery(env, monkeypatch):
    """后台之外的看门狗：健康检查连着 3 次没响应才报，恢复了再说一声；接收人读告警页的设置。"""
    import httpx

    from app import watchdog

    clock, sent, _ = env
    monkeypatch.setattr(watchdog, "now", clock)
    calls = {"down": False}

    def handler(request):
        if calls["down"]:
            raise httpx.ConnectTimeout("timeout")
        return httpx.Response(200, json={"status": "ok"})

    dog = watchdog.Watchdog(engine=db.engine, http=httpx.Client(transport=httpx.MockTransport(handler)))
    with db.SessionLocal() as session:
        monitor.set_setting(session, "receivers", ["yiyongjie"])
        session.commit()
    assert dog.tick() == []
    calls["down"] = True
    assert dog.tick() == [] and dog.tick() == []
    assert dog.tick() == [("problem", "backend")]
    assert sent[-1]["to"] == ME and sent[-1]["title"] == "【工作台告警】工作台后台出问题"
    assert "没响应" in sent[-1]["body"] and sent[-1]["prefix"] == "watchdog"
    clock.skip(minutes=10)
    assert dog.tick() == []
    clock.skip(minutes=25)
    assert dog.tick() == [("repeat", "backend")]
    assert "还没恢复" in sent[-1]["title"]
    calls["down"] = False
    assert dog.tick() == [("recovery", "backend")]
    assert sent[-1]["title"] == "【工作台恢复】工作台后台已恢复"
    with db.SessionLocal() as session:
        assert [e.kind for e in session.query(AlertEvent).order_by(AlertEvent.id)] == ["problem", "repeat", "recovery"]


def test_watchdog_retries_failed_popo_every_few_minutes(env, monkeypatch):
    """泡泡没发出去：隔 5 分钟再试，不每分钟记一条；发出去之后恢复照常报。"""
    import httpx

    from app import watchdog

    clock, sent, state = env
    monkeypatch.setattr(watchdog, "now", clock)
    dog = watchdog.Watchdog(engine=db.engine, http=httpx.Client(transport=httpx.MockTransport(
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused")))))
    state["fail"] = True
    assert dog.tick() == [] and dog.tick() == []
    assert dog.tick() == [("problem", "backend")] and not sent
    for _ in range(4):
        clock.skip(minutes=1)
        assert dog.tick() == []
    state["fail"] = False
    clock.skip(minutes=1)
    assert dog.tick() == [("problem", "backend")] and len(sent) == 1
    with db.SessionLocal() as session:
        events = session.query(AlertEvent).order_by(AlertEvent.id).all()
        assert [(e.kind, e.ok) for e in events] == [("problem", False), ("problem", True)]
        assert "65612" in events[0].error


def test_watchdog_notices_monitor_stopped(env, monkeypatch):
    import httpx

    from app import watchdog

    clock, sent, _ = env
    monkeypatch.setattr(watchdog, "now", clock)
    monkeypatch.setattr(settings, "monitor_enabled", True)  # 测试里后台循环是关的，这里当作开着
    dog = watchdog.Watchdog(engine=db.engine, http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"status": "ok"}))))
    agent(ready=True)
    monitor.run_once()  # alert_states 里有了最近一次检查的时间
    clock.skip(minutes=10)
    for _ in range(2):
        assert dog.tick() == []
    assert dog.tick() == [("problem", "monitor")]
    assert "通道监控" in sent[-1]["body"]
