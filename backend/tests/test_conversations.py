"""按群翻看完整聊天记录。"""

from datetime import datetime, timedelta, timezone

CUSTOMER = "wmAbCdEfGhIjKlMnOpQrStUvWxYz012345"
T0 = datetime(2026, 11, 19, 8, 0, tzinfo=timezone.utc)


def _msg(client, n, group="wrA", name="客户A群", sender=CUSTOMER, content=None, msg_type="text", minutes=None):
    r = client.post("/api/messages", json={
        "channel": "wecom", "external_id": f"{group}-{n}", "group_id": group, "group_name": name,
        "is_external_group": True, "sender_id": sender, "msg_type": msg_type,
        "content": content or f"第{n}条", "sent_at": (T0 + timedelta(minutes=n if minutes is None else minutes)).isoformat(),
    })
    assert r.status_code == 201
    return r.json()["id"]


def _conv(client, **params):
    r = client.get("/api/conversation", params={"channel": "wecom", "group_id": "wrA", **params})
    assert r.status_code == 200, r.text
    return r.json()


def _texts(page):
    return [i["message"]["content"] for i in page["items"]]


def test_full_history_with_staff_and_files(client):
    _msg(client, 1)
    _msg(client, 2, sender="zhangsan", content="员工回复")
    _msg(client, 3, msg_type="image", content="[图片]")
    page = _conv(client)
    assert _texts(page) == ["第1条", "员工回复", "[图片]"]  # 从早到晚，员工发言和图片都在
    # 客户消息带 AI 建议；后面员工在群里回了话，这条一并算已回复
    assert page["items"][0]["suggestion"]["status"] == "answered"
    assert page["items"][2]["suggestion"]["status"] == "ready"  # 我方回话后客户又发了图片：也在等我们回
    assert page["items"][1]["suggestion"] is None
    assert [i["message"]["from_customer"] for i in page["items"]] == [True, False, True]
    assert [i["message"]["sender_kind"] for i in page["items"]] == ["wechat", "internal", "wechat"]  # 来源标注
    assert not page["has_more_before"]


def test_paging_older_and_newer(client):
    ids = [_msg(client, n) for n in range(1, 8)]
    latest = _conv(client, limit=3)
    assert _texts(latest) == ["第5条", "第6条", "第7条"] and latest["has_more_before"]
    older = _conv(client, limit=3, before=ids[4])
    assert _texts(older) == ["第2条", "第3条", "第4条"] and older["has_more_before"]
    oldest = _conv(client, limit=3, before=ids[1])
    assert _texts(oldest) == ["第1条"] and not oldest["has_more_before"]
    newer = _conv(client, limit=2, after=ids[1])
    assert _texts(newer) == ["第3条", "第4条"] and newer["has_more_after"]


def test_anchor_and_same_timestamp(client):
    ids = [_msg(client, n) for n in range(1, 10)]
    # 同一分钟内的多条消息也不会丢或重复
    same = [_msg(client, n, minutes=20) for n in (20, 21, 22)]
    page = _conv(client, anchor=ids[4], limit=4)
    assert _texts(page) == ["第3条", "第4条", "第5条", "第6条", "第7条"]
    assert page["has_more_before"] and page["has_more_after"]
    seen, cursor = [], ids[0]
    while True:
        p = _conv(client, limit=2, after=cursor)
        seen += [i["message"]["id"] for i in p["items"]]
        if not p["has_more_after"]:
            break
        cursor = seen[-1]
    assert set(seen) == set(ids[1:] + same)
    assert len(seen) == len(set(seen)) == 11


def test_anchor_with_no_older(client):
    """页面刷新已显示的消息：从最早那条往后取，不再多查一半用不上的旧消息。"""
    ids = [_msg(client, n) for n in range(1, 10)]
    page = _conv(client, anchor=ids[4], limit=3, older=0)
    assert _texts(page) == ["第5条", "第6条", "第7条", "第8条"]
    assert page["has_more_before"] and page["has_more_after"]
    tail = _conv(client, anchor=ids[6], limit=5, older=0)
    assert _texts(tail) == ["第7条", "第8条", "第9条"] and not tail["has_more_after"]
    # 之前取 1 条，其余都取它之后的
    assert _texts(_conv(client, anchor=ids[4], limit=4, older=1)) == ["第4条", "第5条", "第6条", "第7条", "第8条"]


def test_anchor_from_other_group_404(client):
    other = _msg(client, 1, group="wrB")
    r = client.get("/api/conversation", params={"channel": "wecom", "group_id": "wrA", "anchor": other})
    assert r.status_code == 404


def test_groups_list(client):
    _msg(client, 1)
    _msg(client, 2, sender="zhangsan", content="员工回复")
    _msg(client, 5, group="wrB", name="客户B群")
    _msg(client, 6, group="wrC", name=None)
    groups = client.get("/api/groups").json()
    assert [g["group_id"] for g in groups] == ["wrC", "wrB", "wrA"]  # 最近有消息的在前
    a = groups[2]
    # 员工在群里回了话：之前客户发的都算已回复，待处理清零
    assert a["group_name"] == "客户A群" and a["message_count"] == 2 and a["pending_count"] == 0
    assert groups[1]["pending_count"] == 1
    assert a["last_content"] == "员工回复"
    assert [g["group_id"] for g in client.get("/api/groups", params={"q": "b群"}).json()] == ["wrB"]


def test_set_group_name_when_channel_has_none(client):
    """外部群查不到群名时，技术支持在工作台里填写：已入库的消息改名，之后进来的消息也带上，自动发送能用它找群。"""
    from app import db, send_queue
    from app.models import Channel

    _msg(client, 1, group="wrX", name=None)
    groups = {g["group_id"]: g for g in client.get("/api/groups").json()}
    assert groups["wrX"]["group_name"] is None

    r = client.put("/api/groups/name", json={"channel": "wecom", "group_id": "wrX", "name": "  某客户-有数项目群 ",
                                             "operator": "小王"})
    assert r.status_code == 200, r.text
    assert r.json() == {"channel": "wecom", "group_id": "wrX", "name": "某客户-有数项目群", "duplicate": False}
    groups = {g["group_id"]: g for g in client.get("/api/groups").json()}
    assert groups["wrX"]["group_name"] == "某客户-有数项目群"

    _msg(client, 2, group="wrX", name=None)  # 之后进来、渠道仍查不到群名的消息
    assert all(i["message"]["group_name"] == "某客户-有数项目群"
               for i in _conv(client, group_id="wrX")["items"])
    with db.SessionLocal() as s:
        assert send_queue.target_group_name(s, Channel.WECOM, "wrX") == "某客户-有数项目群"

    # 和别的群同名时提醒（这两个群自动发送会被拒绝）
    _msg(client, 1, group="wrY", name=None)
    r = client.put("/api/groups/name", json={"channel": "wecom", "group_id": "wrY", "name": "某客户-有数项目群"})
    assert r.json()["duplicate"] is True


def test_set_group_name_validation(client):
    _msg(client, 1, group="wrX", name=None)
    assert client.put("/api/groups/name", json={"channel": "wecom", "group_id": "wrX", "name": "   "}).status_code == 422
    assert client.put("/api/groups/name", json={"channel": "wecom", "group_id": "nope", "name": "x"}).status_code == 404


def test_updates_version_changes_on_new_message_and_suggestion(client):
    v0 = client.get("/api/updates")
    assert v0.status_code == 200
    _msg(client, 1)
    v1 = client.get("/api/updates").json()["version"]
    assert v1 != v0.json()["version"]
    assert client.get("/api/updates").json()["version"] == v1  # 没有变化时版本号不变

    sug = _conv(client)["items"][0]["suggestion"]
    assert client.post(f"/api/suggestions/{sug['id']}/dismiss", json={}).status_code == 200
    assert client.get("/api/updates").json()["version"] != v1


def test_updates_group_version_only_changes_with_that_group(client):
    _msg(client, 1)
    params = {"channel": "wecom", "group_id": "wrA"}
    first = client.get("/api/updates", params=params).json()
    assert first["group"]
    assert client.get("/api/updates", params=params).json() == first  # 没有变化时都不变

    _msg(client, 1, group="wrB", name="客户B群")  # 别的群来消息：总版本变，这个群的不变
    other = client.get("/api/updates", params=params).json()
    assert other["version"] != first["version"] and other["group"] == first["group"]

    _msg(client, 2)  # 这个群来消息
    mine = client.get("/api/updates", params=params).json()
    assert mine["group"] != other["group"]

    sug = _conv(client)["items"][-1]["suggestion"]  # AI 建议被处理
    assert client.post(f"/api/suggestions/{sug['id']}/dismiss", json={}).status_code == 200
    handled = client.get("/api/updates", params=params).json()
    assert handled["group"] != mine["group"]

    from app import db
    from app.models import Channel, SendStatus, SendTask
    with db.SessionLocal() as s:  # 工作台发出一条：发件箱有变化
        task = SendTask(channel=Channel.WECOM, group_id="wrA", group_name="客户A群", content="收到")
        s.add(task)
        s.commit()
        queued = client.get("/api/updates", params=params).json()["group"]
        assert queued != handled["group"]
        task.status = SendStatus.SENT
        task.finished_at = datetime.now(timezone.utc)
        s.commit()
    assert client.get("/api/updates", params=params).json()["group"] != queued  # 发出去了也算变化
    assert "group" not in client.get("/api/updates").json()  # 不带群时照旧只有总版本号


def test_updates_requires_login(client):
    client.cookies.clear()
    assert client.get("/api/updates").status_code == 401


def _search(client, **params):
    r = client.get("/api/conversation/search", params={"channel": "wecom", "group_id": "wrA", **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_search_by_words_sender_and_day(client):
    """群里查找聊天记录（12-09 胡耀民提）：按关键字、谁说的、哪天（北京时间），从新到旧。"""
    _msg(client, 1, content="报表导出 Excel 超时")
    _msg(client, 2, sender="zhangsan", content="导出超时我们看一下")
    _msg(client, 3, content="好的")
    _msg(client, 4, content="今天又导出失败了 100%", minutes=60 * 24)  # 第二天（北京时间 11-20 16:04）
    _msg(client, 5, group="wrB", content="别的群里的导出")
    # 什么条件都没给：只给说过话的人，最近说过话的在前
    empty = _search(client)
    assert empty["hits"] == [] and [s["sender_id"] for s in empty["senders"]] == [CUSTOMER, "zhangsan"]
    assert empty["senders"][0]["count"] == 3
    hits = _search(client, q="导出")
    assert [h["content"] for h in hits["hits"]] == ["今天又导出失败了 100%", "导出超时我们看一下", "报表导出 Excel 超时"]
    assert not hits["has_more"]
    assert [h["content"] for h in _search(client, q="excel")["hits"]] == ["报表导出 Excel 超时"]  # 不分大小写
    assert [h["content"] for h in _search(client, q="100%")["hits"]] == ["今天又导出失败了 100%"]  # % 不当通配符
    assert _search(client, q="%")["hits"][0]["content"] == "今天又导出失败了 100%"
    assert [h["content"] for h in _search(client, q="导出", sender_id="zhangsan")["hits"]] == ["导出超时我们看一下"]
    day1 = _search(client, start="2026-11-19", end="2026-11-19")
    assert [h["content"] for h in day1["hits"]] == ["好的", "导出超时我们看一下", "报表导出 Excel 超时"]
    assert [h["content"] for h in _search(client, start="2026-11-20")["hits"]] == ["今天又导出失败了 100%"]
    capped = _search(client, q="导出", limit=2)
    assert len(capped["hits"]) == 2 and capped["has_more"]


def test_group_version_changes_when_image_recognized(client):
    """图片识别完（「识别中…」变成识别出的字）也算这个群有变化，会话页马上刷新（泡泡 #52）。"""
    import uuid

    from app import db
    from app.models import Attachment, Message

    mid = _msg(client, 1, msg_type="image", content="[图片]")
    params = {"channel": "wecom", "group_id": "wrA"}
    with db.SessionLocal() as s:
        att = Attachment(filename="a.png", mime="image/png", size=3, sha256="0" * 64, source="channel",
                         extract_status="pending")
        s.add(att)
        s.flush()
        s.get(Message, uuid.UUID(mid)).attachment_id = att.id
        s.commit()
        downloaded = client.get("/api/updates", params=params).json()["group"]
        att.extract_status, att.extracted_text = "done", "报表截图"
        att.extracted_at = datetime.now(timezone.utc)
        s.commit()
    assert client.get("/api/updates", params=params).json()["group"] != downloaded
