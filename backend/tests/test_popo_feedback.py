"""泡泡群里 @ 机器人的 bug 和建议：验签解密、记下、回「收到」、命令行回结果。"""
import hashlib
import json
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from app import popo, popo_feedback
from app.config import settings
from app.main import app
from app.models import PopoFeedback

AES = "0123456789abcdefFEDCBA9876543210"
TOKEN = "event-token"
GROUP = "6764551"


@pytest.fixture()
def events(client, tmp_path, monkeypatch):
    (tmp_path / "token").write_text(TOKEN + "\n")
    (tmp_path / "aes").write_text(AES + "\n")
    monkeypatch.setattr(settings, "popo_event_token_file", str(tmp_path / "token"))
    monkeypatch.setattr(settings, "popo_event_aes_file", str(tmp_path / "aes"))
    monkeypatch.setattr(settings, "popo_feedback_groups", GROUP + ", 123")
    monkeypatch.setattr(settings, "popo_robot_file", str(tmp_path / "robot.json"))
    monkeypatch.setattr(settings, "ops_popo_relay_url", "")
    sent = []

    def send_text(receiver, content):
        sent.append((receiver, content))
        return f"m{len(sent)}"

    monkeypatch.setattr(popo, "send_text", send_text)
    monkeypatch.setattr(popo_feedback, "_later", lambda fn, *args: fn(*args))
    return sent


def signed(event: dict, ts: str | None = None, token: str = TOKEN) -> tuple[str, bytes]:
    ts = ts or str(int(time.time() * 1000))
    nonce = "abc123"
    sig = hashlib.sha256("".join(sorted([token, ts, nonce])).encode()).hexdigest()
    body = json.dumps({"encrypt": popo_feedback.encrypt(json.dumps(event, ensure_ascii=False), AES)}).encode()
    return f"/popo/autoloop-callback?signature={sig}&timestamp={ts}&nonce={nonce}", body


def at_event(uuid="u-1", group=GROUP, notify="@技术支持小易 导出报错了<br />[img]https://img.example/a.png?x=1&amp;y=2[/img]看下"):
    return {"eventType": popo_feedback.GROUP_AT,
            "eventData": {"from": "zhangsan@corp.netease.com", "to": "robot", "sessionId": group,
                          "notify": notify, "msgType": 1, "uuid": uuid}}


def test_crypto_same_as_relay():
    """和中转 relay.cjs 的 Node 写法互相解得开。"""
    text = "success 中文"
    enc = popo_feedback.encrypt(text, AES)
    assert popo_feedback.decrypt(enc, AES) == text
    if not shutil.which("node"):
        pytest.skip("没有 node")
    js = ("const c=require('crypto');const k=process.argv[1];"
          "const d=c.createDecipheriv('aes-128-cbc',Buffer.from(k.slice(0,16)),Buffer.from(k.slice(16,32)));"
          "process.stdout.write(Buffer.concat([d.update(Buffer.from(process.argv[2],'base64')),d.final()]).toString());"
          "const e=c.createCipheriv('aes-128-cbc',Buffer.from(k.slice(0,16)),Buffer.from(k.slice(16,32)));"
          "process.stderr.write(Buffer.concat([e.update('来自 node','utf8'),e.final()]).toString('base64'));")
    out = subprocess.run(["node", "-e", js, AES, enc], capture_output=True, text=True, check=True)
    assert out.stdout == text
    assert popo_feedback.decrypt(out.stderr, AES) == "来自 node"


def test_group_at_recorded_and_acked(events):
    anon = TestClient(app)
    url, body = signed(at_event())
    r = anon.post(url, content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 200
    assert popo_feedback.decrypt(r.json()["success"], AES) == "success"
    from app import db
    with db.SessionLocal() as s:
        fb = s.query(PopoFeedback).one()
        assert fb.group_id == GROUP and fb.sender == "zhangsan@corp.netease.com" and fb.sender_name == "zhangsan"
        assert fb.text == "@技术支持小易 导出报错了\n[图片1]看下"
        assert fb.images == ["https://img.example/a.png?x=1&y=2"]
        assert fb.acked_at is not None and fb.status == "new"
        assert fb.replies[0]["text"] == "收到"
    assert events == [(GROUP, "收到")]
    # 泡泡重推同一条：不重复记、不重复回
    url, body = signed(at_event())
    assert anon.post(url, content=body).status_code == 200
    assert len(events) == 1


def test_ignored_and_refused(events):
    anon = TestClient(app)
    from app import db
    # 别的群、私聊、校验地址都不记
    for event in (at_event(uuid="u-2", group="999"),
                  {"eventType": "IM_P2P_TO_ROBOT_MSG", "eventData": {"from": "a@b.com", "notify": "hi", "uuid": "p"}},
                  {"eventType": "valid_url"}):
        url, body = signed(event)
        assert anon.post(url, content=body).status_code == 200  # 验签过了照样回执
    # 签名不对、时间太久：不认，中转也没开 → 404
    url, body = signed(at_event(uuid="u-3"), token="wrong")
    assert anon.post(url, content=body).status_code == 404
    url, body = signed(at_event(uuid="u-4"), ts=str(int(time.time()) - 3600))
    assert anon.post(url, content=body).status_code == 404
    with db.SessionLocal() as s:
        assert s.query(PopoFeedback).count() == 0
    assert events == []
    # 群号认不出（字段名对不上）：先记下以免漏，但不回
    url, body = signed({"eventType": popo_feedback.GROUP_AT, "eventData": {"from": "a@b.com", "notify": "x", "uuid": "u-5"}})
    assert anon.post(url, content=body).status_code == 200
    with db.SessionLocal() as s:
        assert s.query(PopoFeedback).one().group_id == ""
    assert events == []


def test_relay_still_gets_it(events, monkeypatch):
    """中转照转；中转没接住时替它回执。"""
    from app.api import popo_relay
    from fastapi.responses import Response
    monkeypatch.setattr(settings, "ops_popo_relay_url", "http://fixture")
    calls = []

    def forward(target, method, data, content_type):
        calls.append(target)
        return Response("relay unavailable", status_code=502)

    monkeypatch.setattr(popo_relay, "forward", forward)
    anon = TestClient(app)
    url, body = signed(at_event(uuid="u-6"))
    r = anon.post(url, content=body)
    assert r.status_code == 200 and popo_feedback.decrypt(r.json()["success"], AES) == "success"
    assert calls and calls[0].startswith("http://fixture/popo/autoloop-callback?signature=")
    # 不是机器人事件（卡片按钮回调）：原样给中转的回复
    r = anon.post("/popo/autoloop-callback", content=b'{"x":1}')
    assert r.status_code == 502


def test_ack_failure_kept(events, monkeypatch):
    def broken(receiver, content):
        raise popo.PopoError("泡泡返回错误（HTTP 200，errcode=40001）")

    monkeypatch.setattr(popo, "send_text", broken)
    url, body = signed(at_event(uuid="u-7"))
    assert TestClient(app).post(url, content=body).status_code == 200
    from app import db
    with db.SessionLocal() as s:
        fb = s.query(PopoFeedback).one()
        assert fb.acked_at is None and "40001" in fb.ack_error


def test_cli(events, capsys, tmp_path, monkeypatch):
    anon = TestClient(app)
    for uuid in ("c-1", "c-2"):
        url, body = signed(at_event(uuid=uuid))
        anon.post(url, content=body)
    assert popo_feedback.main(["list"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["id"] for r in rows] == [1, 2] and rows[0]["images"] == 1 and rows[0]["acked"]
    assert "img.example" not in json.dumps(rows)  # 图片地址不打印

    assert popo_feedback.main(["show", "1"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["fields"]["eventData"]["sessionId"] == "str[7]（数字）"
    assert "img.example" not in json.dumps(shown)

    assert popo_feedback.main(["reply", "1", "已修好，刷新页面就行"]) == 0
    assert events[-1] == (GROUP, "已修好，刷新页面就行")
    assert popo_feedback.main(["mark", "1", "done", "--kind", "bug", "--note", "PR #170"]) == 0
    capsys.readouterr()
    assert popo_feedback.main(["list"]) == 0
    assert [json.loads(line)["id"] for line in capsys.readouterr().out.splitlines()] == [2]
    assert popo_feedback.main(["list", "--all"]) == 0
    done = json.loads(capsys.readouterr().out.splitlines()[0])
    assert done["status"] == "done" and done["kind"] == "bug" and [r["text"] for r in done["replies"]] == ["收到", "已修好，刷新页面就行"]

    class R:
        status_code = 200
        headers = {"content-type": "image/png"}
        content = b"\x89PNG"

    import httpx
    monkeypatch.setattr(httpx, "get", lambda url, **kw: R())
    assert popo_feedback.main(["images", "1", str(tmp_path / "img")]) == 0
    out = capsys.readouterr().out
    assert out.strip().endswith("fb1_1.png") and "img.example" not in out
    assert (tmp_path / "img" / "fb1_1.png").read_bytes() == b"\x89PNG"
    assert popo_feedback.main(["show", "99"]) == 1


def test_clean():
    text, images = popo_feedback.clean("a&lt;b<br/>c<span>d</span>[IMG] u1 [/IMG][img]u2[/img]")
    assert text == "a<b\ncd[图片1][图片2]" and images == ["u1", "u2"]


def test_monitor_item(events, monkeypatch):
    from app import db, monitor
    with db.SessionLocal() as s:
        assert monitor.check_popo_feedback(s)[0].state == "ok"
    monkeypatch.setattr(popo, "send_text", lambda *a: (_ for _ in ()).throw(popo.PopoError("机器人不在群里")))
    url, body = signed(at_event(uuid="m-1"))
    TestClient(app).post(url, content=body)
    with db.SessionLocal() as s:
        item = monitor.check_popo_feedback(s)[0]
        assert item.state == "bad" and "机器人不在群里" in item.detail
    monkeypatch.setattr(settings, "popo_feedback_groups", "")
    with db.SessionLocal() as s:
        assert monitor.check_popo_feedback(s)[0].state == "off"


def _post(event):
    url, body = signed(event)
    assert TestClient(app).post(url, content=body).status_code == 200


def test_progress_query(events, fake_llm, monkeypatch):
    """有人 @ 机器人问进度：按处理记录回状态，不回「收到」。"""
    from app import db
    FI = popo_feedback.FeedbackIntent
    fake_llm.results[FI] = FI(intent="feedback", title="导出 Excel 报错")
    _post(at_event(uuid="q-1", notify="@技术支持小易 导出 Excel 报错"))
    fake_llm.results[FI] = FI(intent="feedback", title="加个批量结束按钮")
    _post(at_event(uuid="q-2", notify="@技术支持小易 建议加个批量结束"))
    assert [c for _, c in events] == ["收到", "收到"]
    assert popo_feedback.main(["mark", "1", "done", "--kind", "bug", "--outcome", "刷新页面就好"]) == 0
    assert popo_feedback.main(["mark", "2", "skip", "--kind", "suggestion", "--outcome", "先放到下个月规划"]) == 0

    # 对得上是哪一条：只回那条
    fake_llm.results[FI] = FI(intent="query", refers_to=[1])
    _post(at_event(uuid="q-3", notify="@技术支持小易 导出那个修好了吗"))
    reply = events[-1][1]
    assert reply.startswith("#1 导出 Excel 报错：已修好上线（") and reply.endswith("，刷新页面就好")
    with db.SessionLocal() as s:
        q = s.get(PopoFeedback, 3)
        assert q.kind == "query" and q.status == "done" and q.acked_at
    # 问的不在候选里（编号乱写）、对不上：列这个人最近报的，问进度的那几条不算
    fake_llm.results[FI] = FI(intent="query", refers_to=[99])
    _post(at_event(uuid="q-4", notify="@技术支持小易 我上次报的呢"))
    lines = events[-1][1].splitlines()
    assert lines[0] == "没对上是哪一条，你最近报的："
    assert lines[1] == "#2 加个批量结束按钮：暂不处理，先放到下个月规划" and lines[2].startswith("#1 导出 Excel 报错：已修好上线")
    assert len(lines) == 3
    with db.SessionLocal() as s:  # 没对上是哪条：留着给 Claude 看，不当处理完
        q = s.get(PopoFeedback, 4)
        assert q.kind == "query" and q.status == "new" and q.acked_at
    # 换个人来问、没报过：当新的一条记下
    fake_llm.results[FI] = FI(intent="query")
    event = at_event(uuid="q-5", notify="@技术支持小易 进度怎么样")
    event["eventData"]["from"] = "lisi@corp.netease.com"
    _post(event)
    assert events[-1][1] == "收到"
    with db.SessionLocal() as s:
        q = s.get(PopoFeedback, 5)
        assert q.kind is None and q.status == "new"
    # 待处理、在修
    fake_llm.results[FI] = FI(intent="feedback")
    _post(at_event(uuid="q-6", notify="@技术支持小易 会话页白屏了"))
    assert popo_feedback.main(["mark", "6", "doing", "--kind", "bug"]) == 0
    fake_llm.results[FI] = FI(intent="query", refers_to=[6, 1])
    _post(at_event(uuid="q-7", notify="@技术支持小易 这两个呢"))
    assert events[-1][1].splitlines()[0] == "#6 会话页白屏了：正在修"


def test_progress_query_without_ai(events, fake_llm):
    """模型出错时按关键字猜：短句问「修好了吗」当问进度，长的、带图的当新反馈。"""
    fake_llm.error = RuntimeError("网关挂了")
    _post(at_event(uuid="r-1", notify="@技术支持小易 导出报错"))
    _post(at_event(uuid="r-2", notify="@技术支持小易 修好了吗"))
    assert events[0][1] == "收到" and events[1][1].startswith("没对上是哪一条，你最近报的：\n#1 ")
    _post(at_event(uuid="r-3", notify="@技术支持小易 修好了吗[img]https://img.example/b.png[/img]"))
    assert events[2][1] == "收到"


def dm(uuid, notify, sender="kaifa@corp.netease.com"):
    return {"eventType": popo_feedback.PRIVATE, "meta": {"auth": "secret"},
            "eventData": {"from": sender, "to": "robot", "sessionId": sender, "sessionType": 1, "notify": notify, "msgType": 1, "uuid": uuid}}


@pytest.fixture()
def relay(events, monkeypatch):
    """开着中转，记下转给它的事件。"""
    from app.api import popo_relay
    from fastapi.responses import Response
    monkeypatch.setattr(settings, "popo_feedback_people", "Kaifa@corp.netease.com")
    monkeypatch.setattr(settings, "ops_popo_relay_url", "http://fixture")
    calls = []

    def forward(target, method, data, content_type):
        calls.append(target)
        return Response("ok")

    monkeypatch.setattr(popo_relay, "forward", forward)
    return calls


def test_private_from_listed_person(events, relay, fake_llm, capsys):
    """名单里的人私聊机器人：记下、私聊回，不转给中转；接着说的并成一条，只回一次。"""
    from app import db
    FI = popo_feedback.FeedbackIntent
    fake_llm.results[FI] = FI(intent="other")
    url, body = signed(dm("d-1", "在吗[img]https://img.example/1.png[/img]"))
    r = TestClient(app).post(url, content=body)
    assert popo_feedback.decrypt(r.json()["success"], AES) == "success" and relay == []
    assert events == [("kaifa@corp.netease.com", "收到")]
    for _ in range(2):  # 泡泡重推
        _post(dm("d-2", "想要一个按客户查版本的接口<br/>看图[img]https://img.example/2.png[/img]"))
    file = dm("d-9", "")
    file["eventData"] |= {"msgType": 171, "fileInfo": {"name": "接口说明.docx"}}
    _post(file)
    assert len(events) == 1
    with db.SessionLocal() as s:
        fb = s.query(PopoFeedback).one()
        assert fb.text == "在吗[图片1]\n想要一个按客户查版本的接口\n看图[图片2]\n[文件] 接口说明.docx" and len(fb.images) == 2
        assert fb.group_id == "" and fb.kind is None and "secret" not in json.dumps(fb.raw)

    capsys.readouterr()
    assert popo_feedback.main(["reply", "1", "已经加好了"]) == 0
    assert events[-1] == ("kaifa@corp.netease.com", "已经加好了")
    assert popo_feedback.main(["mark", "1", "done", "--kind", "suggestion", "--title", "按客户查版本", "--outcome", "已经加好了"]) == 0
    # 处理过的不再并进去；问进度的按本人私聊说过的回
    fake_llm.results[FI] = FI(intent="query", refers_to=[1])
    _post(dm("d-3", "上次那个好了吗"))
    assert events[-1][1].startswith("#1 按客户查版本：已做好上线（")
    fake_llm.results[FI] = FI(intent="query", refers_to=[1])
    _post(at_event(uuid="d-4", notify="@技术支持小易 上次那个好了吗"))
    assert events[-1] == (GROUP, "收到")  # 私聊说的不带到群里


def test_private_question_is_not_a_progress_query(events, relay, fake_llm):
    """12-23 第一条私聊问「某客户现在是哪个日期更新的哪个版本」，被认成问进度：回了「没查到」、直接标完成。"""
    from app import db
    FI = popo_feedback.FeedbackIntent
    fake_llm.results[FI] = FI(intent="query")
    _post(dm("e-1", "某客户现在是哪个日期更新的哪个版本"))
    assert events == [("kaifa@corp.netease.com", "收到")]
    with db.SessionLocal() as s:
        fb = s.query(PopoFeedback).one()
        assert fb.status == "new" and fb.kind is None and fb.done_at is None


def test_private_from_others_goes_to_relay(events, relay):
    from app import db
    _post(dm("d-5", "你好", sender="other@corp.netease.com"))
    _post({**dm("d-6", ""), "eventType": "IM_P2P_USER_RECALL_MSG"})  # 撤回等别的事件照旧转
    assert len(relay) == 2 and events == []
    with db.SessionLocal() as s:
        assert s.query(PopoFeedback).count() == 0


def test_private_says_more_while_ai_is_reading(events, relay, monkeypatch):
    """刚说完一句「好了吗」、判断的时候又补了新问题：不能当成问进度的结掉。"""
    from app import db
    FI = popo_feedback.FeedbackIntent
    seen = []

    def classify(session, fb, candidates):
        seen.append(fb.text)
        if len(seen) == 1:
            _post(dm("d-8", "还有个新需求"))
            return FI(intent="query")
        return FI(intent="feedback")

    monkeypatch.setattr(popo_feedback, "classify", classify)
    _post(dm("d-7", "好了吗"))
    assert seen == ["好了吗", "好了吗\n还有个新需求"] and events == [("kaifa@corp.netease.com", "收到")]
    with db.SessionLocal() as s:
        assert s.query(PopoFeedback).one().status == "new"


def test_add_manual(events, capsys):
    assert popo_feedback.main(["add", "--sender", "w@corp.netease.com", "--name", "王五", "--text", "群里口头报的", "--title", "口头报的"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["group"] == "123" or row["group"] == GROUP
    assert popo_feedback.main(["add", "--sender", "w@corp.netease.com", "--text", "群里口头报的"]) == 1
    assert events == []
