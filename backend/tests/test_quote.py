"""引用回复：工作台选一条群消息引用，各渠道能做真引用就做，做不到在回复开头写明引用的话。"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import db, quotes, send_queue
from app.config import settings
from app.models import Channel, Message, MessageType, SendTask

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GROUP = {
    "channel": "wecom", "group_id": "wrABC", "group_name": "某客户-有数项目群", "is_external_group": True,
    "sender_id": "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345", "sender_name": "张三",
}


@pytest.fixture()
def sending(client, monkeypatch):
    monkeypatch.setattr(settings, "send_agent_token", TOKEN)
    monkeypatch.setattr(settings, "send_min_interval_seconds", 0)
    return client


def _msg(client, n=1, content="报表导出一直转圈怎么办？", **kw):
    r = client.post("/api/messages", json={**GROUP, "external_id": f"m{n}", "content": content,
                                           "sent_at": datetime.now(timezone.utc).isoformat(), **kw})
    assert r.status_code == 201
    return r.json()["id"]


def _online(client, agent="pc1"):
    assert client.post("/api/agent/heartbeat", headers=AUTH, json={"agent_id": agent, "wecom_ready": True}).status_code == 200


def _send(client, quote, content="您好，请清理缓存后重试", **kw):
    return client.post("/api/conversations/send", json={"channel": "wecom", "group_id": "wrABC", "content": content,
                                                         "quote_message_id": quote, **kw})


def _claim(client, features, agent="pc1"):
    r = client.post("/api/agent/claim", headers=AUTH, json={"agent_id": agent, "features": features})
    assert r.status_code == 200
    return r.json()["task"]


def test_summary_and_prefix():
    long = Message(sender_name="张三", msg_type=MessageType.TEXT, content="第一行\n  第二行" + "很长" * 30)
    assert quotes.summary(long).startswith("第一行 第二行很长") and quotes.summary(long).endswith("…")
    assert len(quotes.summary(long)) == quotes.SUMMARY_CHARS + 1
    assert quotes.summary(Message(msg_type=MessageType.IMAGE, content="[图片]")) == "[图片]"
    assert quotes.summary(Message(msg_type=MessageType.FILE, content="[文件] 报表.xlsx")) == "[文件] 报表.xlsx"
    short = Message(sender_name=None, msg_type=MessageType.TEXT, content="好的")
    assert quotes.with_prefix(short, "收到") == "「群成员：好的」\n- - - - - - - - - - - - - - -\n收到"
    # 引用图片写上几点发的（北京时间），不然客户看不出是哪张；收到的引用回复拼成同样格式时不写
    image = Message(sender_name="平台-小帆", msg_type=MessageType.IMAGE, content="[图片]",
                    sent_at=datetime(2026, 12, 22, 10, 32, 10, tzinfo=timezone.utc))
    said = quotes.with_prefix(image, "看这张")
    assert said.startswith("「平台-小帆：[图片]（12月22日 18:32 发的）」\n")
    assert quotes.split_quote(said) == ("平台-小帆", "[图片]（12月22日 18:32 发的）", "看这张")
    image.sent_at = image.sent_at.replace(tzinfo=None)  # 数据库读回来的不带时区
    assert quotes.with_prefix(image, "看这张") == said
    assert quotes.prefix(image, when=False).startswith("「平台-小帆：[图片]」")


def test_wecom_native_quote(sending):
    _online(sending)
    mid = _msg(sending)
    r = _send(sending, mid)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["quote"] == {"message_id": mid, "sender_name": "张三", "summary": "报表导出一直转圈怎么办？", "msg_type": "text"}
    assert out["quote_mode"] is None  # 还没发出

    task = _claim(sending, ["mentions", "recall", "quote"])
    assert task["content"] == "您好，请清理缓存后重试"  # 新版发送程序自己在企业微信里点「引用」
    q = task["quote"]
    assert q["sender_name"] == "张三" and q["content"] == "报表导出一直转圈怎么办？" and q["msg_type"] == "text"
    assert q["prefix"].startswith("「张三：报表导出") and q["from_self"] is False

    r = sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                     json={"agent_id": "pc1", "ok": True, "quote_mode": "native"})
    assert r.status_code == 200
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task["id"]))
        assert t.quote_mode == "native" and str(t.quote_message_id) == mid and t.warning is None


def test_own_quote_of_image_shows_the_picked_one(sending):
    """泡泡 #90 宋奔：工作台里引用三天前那张图发出去，客户当天又发了一张，页面按时间猜成了当天那张。
    发送记录里记着引用的是哪条，会话页直接用它。"""
    from app.models import Attachment
    _online(sending)
    ago = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    picked = _msg(sending, 1, "[图片]", msg_type="image", sent_at=ago)
    _msg(sending, 2, "[图片]", msg_type="image")
    with db.SessionLocal() as s:
        att = Attachment(filename="a.png", mime="image/png", size=3, sha256="0" * 64, source="channel")
        s.add(att)
        s.flush()
        s.get(Message, uuid.UUID(picked)).attachment_id = att.id
        s.commit()
        att_id = str(att.id)
    assert _send(sending, picked, "收到，我们看下").status_code == 201
    task = _claim(sending, ["mentions", "recall", "quote"])
    assert sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                        json={"agent_id": "pc1", "ok": True, "quote_mode": "native"}).status_code == 200
    # 会话存档回来的：引用只有「[图片]」，不说是哪张
    r = sending.post("/api/messages", json={
        **GROUP, "external_id": "a1", "sender_id": "XiaoYi", "sender_name": "数帆小易",
        "content": '这是一条引用/回复消息：\n"张三：\n[图片]"\n------\n收到，我们看下',
        "sent_at": datetime.now(timezone.utc).isoformat()})
    assert r.status_code == 201

    def shown():
        items = sending.get("/api/conversation", params={"channel": "wecom", "group_id": "wrABC"}).json()["items"]
        return {i["message"]["external_id"]: i["message"] for i in items}

    msgs = shown()
    assert msgs["a1"]["sent_by"] == "李四"
    assert msgs["a1"]["quoted_id"] == picked and msgs["a1"]["quoted_attachment"]["id"] == att_id
    assert msgs["m1"]["quoted_id"] is None and msgs["m2"]["quoted_id"] is None
    with db.SessionLocal() as s:  # 那张图后来撤回了：不再给
        s.get(Message, uuid.UUID(picked)).recalled_at = datetime.now(timezone.utc)
        s.commit()
    assert shown()["a1"]["quoted_id"] is None


def _page(seed: int, changed: int | None = None, height: int = 700, crop: tuple | None = None) -> bytes:
    """像网页截图的假图：白底、一行行深浅不一的字。changed：第几行换了几个字；crop：截的边界不一样。"""
    import random
    from io import BytesIO

    from PIL import Image, ImageDraw

    rng = random.Random(seed)
    image = Image.new("RGB", (1200, height), "white")
    draw = ImageDraw.Draw(image)
    for row, top in enumerate(range(10, height - 30, 32)):
        x = 16
        while x < 1000:
            n = rng.randint(30, 200)
            shade = rng.randint(30, 160)
            draw.rectangle((x, top, x + (n // 2 if row == changed and x < 300 else n), top + 16), fill=(shade,) * 3)
            x += n + rng.randint(10, 60)
    out = BytesIO()
    (image.crop(crop) if crop else image).save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("others,twin", [
    ([], False),
    ([("自己", _page(1))], False),  # 一模一样的那张又发了一次：引哪张客户看到的都一样
    ([("自己", _page(2)), ("自己", _page(1, height=400))], False),
    ([("自己", _page(1, changed=4))], True),  # 同一个页面又截了一张，只差几个字
    ([("自己", _page(2)), ("自己", _page(1, changed=4, crop=(6, 6, 1188, 694)))], True),  # 手工截的边界差几个像素
    ([("自己", _page(1, changed=4, crop=(0, 0, 1000, 700)))], True),  # 少截了几列
    ([("客户", _page(1, changed=4))], False),  # 别人发的在聊天左边，不会认混
    ([("坏图", b"not an image")], False),
])
def test_own_image_with_twin_is_written_out(sending, others, twin):
    """泡泡 #99：引用自己发的图片，企业微信的引用条是空的，发送程序只能看聊天里那张像不像；
    还有一张几乎一样的图时分不清，直接在开头写明是几点发的。"""
    from app import attachments
    from app.models import SendAgent

    _online(sending)
    with db.SessionLocal() as s:
        s.get(SendAgent, "pc1").account_id = "XiaoFan"
        s.commit()
    own = {"sender_id": "XiaoFan", "sender_name": "平台-小帆", "msg_type": "image"}
    ids = [_msg(sending, 1, "[图片]", **own)]
    ids += [_msg(sending, i, "[图片]", **({"msg_type": "image"} if who == "客户" else own))
            for i, (who, _) in enumerate(others, 2)]
    with db.SessionLocal() as s:
        for mid, data in zip(ids, [_page(1), *(data for _, data in others)]):
            s.get(Message, uuid.UUID(mid)).attachment_id = attachments.save(s, data, "图.png", "channel").id
        s.commit()
        said = quotes.prefix(s.get(Message, uuid.UUID(ids[0])))
    assert _send(sending, ids[0], "看这张").status_code == 201
    task = _claim(sending, ["mentions", "recall", "quote"])
    if twin:
        assert task["quote"] is None and task["content"] == said + "看这张" and "发的）" in said
    else:
        assert task["quote"]["from_self"] is True and task["content"] == "看这张"
    assert sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                        json={"agent_id": "pc1", "ok": True, "quote_mode": None if twin else "native"}).status_code == 200
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task["id"]))
        assert (t.quote_mode, t.warning) == (("text", send_queue.TWIN_QUOTE) if twin else ("native", None))


def test_twin_check_gives_up_after_a_while(sending, monkeypatch):
    # 发送程序正等着领任务：比太久就不比了，按有近似的图算，退回写明是几点发的
    from app import attachments

    ids = [_msg(sending, i, "[图片]", msg_type="image") for i in (1, 2)]
    with db.SessionLocal() as s:
        for i, mid in enumerate(ids):
            s.get(Message, uuid.UUID(mid)).attachment_id = attachments.save(s, _page(i), "图.png", "channel").id
        s.commit()
        assert not quotes.has_twin(s, s.get(Message, uuid.UUID(ids[0])))
        monkeypatch.setattr(quotes, "TWIN_SECONDS", -1)
        assert quotes.has_twin(s, s.get(Message, uuid.UUID(ids[0])))


def test_wecom_agent_falls_back_to_text(sending):
    _online(sending)
    mid = _msg(sending)
    task = _claim(sending, ["mentions", "recall", "quote"]) if _send(sending, mid).status_code == 201 else None
    r = sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH,
                     json={"agent_id": "pc1", "ok": True, "quote_mode": "text", "warning": "群里没找到原消息，改成在开头写明引用的话"})
    assert r.status_code == 200
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task["id"]))
        assert t.quote_mode == "text" and "没找到原消息" in t.warning
        assert send_queue.sent_text(s, t).startswith("「张三：报表导出一直转圈怎么办？」\n")


def test_old_agent_gets_prefixed_text(sending):
    _online(sending)
    mid = _msg(sending)
    assert _send(sending, mid).status_code == 201
    task = _claim(sending, ["mentions", "recall"])
    assert task["quote"] is None
    assert task["content"] == "「张三：报表导出一直转圈怎么办？」\n- - - - - - - - - - - - - - -\n您好，请清理缓存后重试"
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True})
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task["id"]))
        assert t.quote_mode == "text" and "旧版本" in t.warning


def test_quote_checks(sending):
    _online(sending)
    mid = _msg(sending)
    other = sending.post("/api/messages", json={**GROUP, "group_id": "wrOTHER", "group_name": "另一个群", "external_id": "x1", "content": "别的群",
                                                 "sent_at": datetime.now(timezone.utc).isoformat()}).json()["id"]
    r = _send(sending, other)
    assert r.status_code == 422 and "不在这个群" in r.json()["detail"]
    r = _send(sending, str(uuid.uuid4()))
    assert r.status_code == 422
    r = _send(sending, mid, content="  ")
    assert r.status_code == 422
    with db.SessionLocal() as s:
        s.get(Message, uuid.UUID(mid)).recalled_at = datetime.now(timezone.utc)
        s.commit()
    r = _send(sending, mid)
    assert r.status_code == 422 and "撤回" in r.json()["detail"]
    assert _send(sending, None).status_code == 201  # 不引用照常发


def test_resend_keeps_quote(sending):
    _online(sending)
    mid = _msg(sending)
    tid = _send(sending, mid).json()["id"]
    task = _claim(sending, ["mentions", "recall", "quote"])
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": False, "error": "x"})
    r = sending.post(f"/api/send-tasks/{tid}/resend")
    assert r.status_code == 200, r.text
    assert r.json()["quote"]["message_id"] == mid


def _archive(session, sender, content, at, n):
    session.add(Message(channel=Channel.WECOM, external_id=f"arch{n}", group_id="wrABC", group_name="某客户-有数项目群",
                        sender_id=sender, sender_name="客服", msg_type=MessageType.TEXT, content=content, sent_at=at))
    session.commit()


@pytest.mark.parametrize("mode,archived", [
    ("text", "「张三：报表导出一直转圈怎么办？」\n- - - - - - - - - - - - - - -\n您好，请清理缓存后重试"),
    ("native", "您好，请清理缓存后重试"),
    ("native", "「张三：报表导出一直转圈怎么办？」\n------\n您好，请清理缓存后重试"),
])
def test_landed_with_quote(sending, mode, archived):
    _online(sending)
    mid = _msg(sending)
    _send(sending, mid)
    task = _claim(sending, ["mentions", "recall", "quote"])
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True, "quote_mode": mode})
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task["id"]))
        _archive(s, "yiyongjie", archived, datetime.now(timezone.utc) + timedelta(seconds=1), 1)
        found = send_queue.landed(s, [t])[t.id]
        assert found.complete and found.messages[0].content == archived


@pytest.mark.parametrize("claim_path", ["/api/agent/claim", "/api/agent/claim-recall"])
@pytest.mark.parametrize("mode,content,archived,names", [
    # 12-23：企业微信在引用回复前面自动加「@名字 」，撤回时不知道就在聊天里找不到这条
    ("native", "好的", '这是一条引用/回复消息：\n"张三：\n报表导出一直转圈怎么办？"\n------\n@张三(张工) 好的', ["张三(张工)"]),
    ("native", "好的❗\ufe0f\n第二行", '这是一条引用/回复消息：\n"张三：\n报表"\n------\n@小 张 好的❗\n第二行', ["小 张"]),
    ("native", "@张三 好的", '这是一条引用/回复消息：\n"张三：\n报表"\n------\n@张三 好的', []),  # 自己写了 @，没有再加一个
    ("native", "好的", "好的", []),
    ("native", "好的", None, ["张三"]),  # 存档还没到：用被引用那条的发送人
    ("native", "@李四 好的", None, []),
    ("text", "好的", None, []),
])
def test_recall_knows_auto_at(sending, mode, content, archived, names, claim_path):
    _online(sending)
    mid = _msg(sending)
    tid = _send(sending, mid, content=content).json()["id"]
    _claim(sending, ["mentions", "recall", "quote"])
    sending.post(f"/api/agent/tasks/{tid}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True, "quote_mode": mode})
    if archived:
        with db.SessionLocal() as s:
            _archive(s, "yiyongjie", archived, datetime.now(timezone.utc) + timedelta(seconds=1), 1)
    assert sending.post(f"/api/send-tasks/{tid}/recall").status_code == 200
    features = ["mentions", "recall", "quote"]
    got = sending.post(claim_path, headers=AUTH, json={"agent_id": "pc1", "features": features}).json()["recall"]
    if archived is None and names:  # 刚发出就撤回：先等几秒存档，等不到再用发送人名字
        assert got is None
        with db.SessionLocal() as s:
            s.get(SendTask, uuid.UUID(tid)).recall_requested_at -= send_queue.RECALL_ARCHIVE_WAIT
            s.commit()
        got = sending.post(claim_path, headers=AUTH, json={"agent_id": "pc1", "features": features}).json()["recall"]
    assert got["id"] == tid and got["content"] == content and got["auto_at"] == names


@pytest.mark.parametrize("content,expected", [
    ("「张三：报表打不开」\n- - - - - - - - - - - - - - -\n清一下缓存", ("张三", "报表打不开", "清一下缓存")),
    ("回复: 报表打不开\n- - - - - - - - - - - - - - - - - -\n清一下缓存", (None, "报表打不开", "清一下缓存")),
    ('这是一条引用/回复消息：\n"李四：\n报表打不开"\n------\n清一下缓存', ("李四", "报表打不开", "清一下缓存")),
    # 引用套引用：按最后一条分隔线拆，被引用的那条只取它自己的回复
    ("「张三：「李四：原话」\n- - - - - - - - - - - - - - -\n中间的回复」\n- - - - - - - - - - - - - - -\n最后的回复",
     ("张三", "中间的回复", "最后的回复")),
    ("第一段\n------\n第二段", None),  # 普通消息里的分隔线
    ("「张三：报表打不开」\n- - - - - - - - - - - - - - -\n", None),  # 没有回复
    ("普通的一句话", None),
])
def test_split_quote(content, expected):
    assert quotes.split_quote(content) == expected


def test_agent_gets_own_reply_of_quoted_quote(sending):
    # 引用的那条自己就是引用回复：群里气泡上只显示回复部分，发送电脑按回复部分去找
    _online(sending)
    mid = _msg(sending, content="「李四：报表打不开」\n- - - - - - - - - - - - - - -\n是哪个报表？")
    assert _send(sending, mid).json()["quote"]["summary"] == "是哪个报表？"
    task = _claim(sending, ["mentions", "recall", "quote"])
    assert task["quote"]["content"] == "是哪个报表？" and task["quote"]["prefix"].startswith("「张三：是哪个报表？」")


MOBILE = "这是一条引用/回复消息：\n"


@pytest.mark.parametrize("content, own, summary", [
    (MOBILE + "好的[抱拳]", "好的[抱拳]", "好的[抱拳]"),
    (MOBILE + "第一行\n第二行", "第一行\n第二行", "第一行 第二行"),
    (MOBILE, "", "[消息]"),  # 回复是表情这类没有字的
    (MOBILE + '"李四：\n报表打不开"\n------\n清一下缓存', "清一下缓存", "清一下缓存"),
])
def test_mobile_reply_without_divider(sending, content, own, summary):
    # 12-23：手机端的引用回复有时没有分隔线，「这是一条引用/回复消息：」下面直接就是回复，群里看不到这一行
    _online(sending)
    mid = _msg(sending, content=content)
    assert _send(sending, mid).json()["quote"]["summary"] == summary
    task = _claim(sending, ["mentions", "recall", "quote"])
    assert task["quote"]["content"] == own and task["quote"]["prefix"].startswith(f"「张三：{summary}」\n")


def test_landed_with_old_mobile_prefix(sending):
    # 以前发出去的，开头几行里带着「这是一条引用/回复消息：」：照样和存档对得上，会话页不显示成两条
    _online(sending)
    mid = _msg(sending, content=MOBILE + "麻烦看下这个报表为什么一直打不开，谢谢，比较着急")
    _send(sending, mid)
    task = _claim(sending, ["mentions", "recall", "quote"])
    sending.post(f"/api/agent/tasks/{task['id']}/result", headers=AUTH, json={"agent_id": "pc1", "ok": True, "quote_mode": "text"})
    old = "「张三：这是一条引用/回复消息： 麻烦看下这个报表为什么一直打不开，…」\n- - - - - - - - - - - - - - -\n您好，请清理缓存后重试"
    with db.SessionLocal() as s:
        t = s.get(SendTask, uuid.UUID(task["id"]))
        _archive(s, "yiyongjie", old, datetime.now(timezone.utc) + timedelta(seconds=1), 1)
        assert send_queue.landed(s, [t])[t.id].messages[0].content == old
