"""泡泡渠道及反馈的本地测试，不访问真实接口。"""
import pytest

from app import db, popo_feedback
from app.config import settings
from app.models import PopoFeedback


@pytest.mark.parametrize(("data", "expected"), [
    ({"msgType": 1, "notify": "文字"}, "文字"),
    ({"msgType": 171, "fileInfo": {"name": "说明.pdf"}}, "[文件] 说明.pdf"),
    ({"msgType": 142, "videoInfo": {"fileName": "演示.mp4"}}, "[视频] 演示.mp4"),
    ({"msgType": 161, "mergeTitle": "记录", "notify": "甲:好<br />乙:收到"}, "[聊天记录] 记录\n甲:好\n乙:收到"),
    ({"msgType": 182, "notify": "云文档"}, "云文档"),
    ({"msgType": 211, "notify": "回复"}, "回复"),
    ({"msgType": 213, "notify": "多条回复"}, "多条回复"),
    ({"msgType": "invalid"}, "[其他消息]"),
])
def test_popo_content_types(data, expected):
    from app.channels.popo.events import content_of
    assert content_of(data)[1] == expected


def test_message_parsing_and_private_id(client):
    from datetime import datetime, timezone
    from app.channels.popo.events import to_message_in
    from app.channels.popo.ids import is_p2p, p2p_email

    event = {"meta": {"auth": "secret"}, "eventType": "IM_CHAT_TO_ROBOT_AT_MSG",
             "eventData": {"uuid": "123-1", "sessionId": "123", "sessionType": 3,
                           "from": "USER@EXAMPLE.COM", "addtime": "2026-12-09 12:30:00",
                           "notify": "@技术支持小易 测试<br />[img]https://example.com/a[/img]", "msgType": 1}}
    msg = to_message_in(event)
    assert msg.content == "测试\n[图片]" and msg.sender_id == "user@example.com"
    assert msg.sent_at == datetime(2026, 12, 9, 4, 30, tzinfo=timezone.utc)
    assert "meta" not in msg.raw and "https://" not in str(msg.raw)
    event["eventData"].update(sessionType=1, sessionId="USER@EXAMPLE.COM", notify="hello")
    msg = to_message_in(event)
    assert is_p2p(msg.group_id) and p2p_email(msg.group_id) == "user@example.com"


def test_feedback_drops_meta_and_scrub_preserves_other_fields(client, monkeypatch, capsys):
    monkeypatch.setattr(settings, "popo_feedback_groups", "123")
    monkeypatch.setattr(settings, "popo_feedback_ack", "")
    event = {"eventType": popo_feedback.GROUP_AT, "meta": {"auth": {"fabricAgentToken": "secret"}},
             "eventData": {"uuid": "one", "sessionId": "123", "from": "a@example.com", "notify": "hello"}}
    popo_feedback.record(event)
    with db.SessionLocal() as session:
        fb = session.query(PopoFeedback).one()
        assert fb.raw == {"eventType": event["eventType"], "eventData": event["eventData"]}
        assert "meta" in event  # 不影响原始事件及中转
        fb.raw = event
        session.commit()
    assert popo_feedback.main(["scrub"]) == 0
    assert "1 条" in capsys.readouterr().out
    with db.SessionLocal() as session:
        assert session.query(PopoFeedback).one().raw == {"eventType": event["eventType"], "eventData": event["eventData"]}
    assert popo_feedback.main(["scrub"]) == 0
    assert "0 条" in capsys.readouterr().out
