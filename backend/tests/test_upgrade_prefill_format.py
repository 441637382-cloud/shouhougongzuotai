"""仅模拟升级预填。没有实际网关、通知或业务提交。"""
import json
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from app import db
from app.ai import llm
from app.api import upgrades
from app.models import Channel, Message, UpgradeRequest
from tests.test_upgrades import people


def test_upgrade_prefill_instructions():
    hint = llm.json_instruction(upgrades.AIOut)
    for field in upgrades.AIOut.model_fields:
        assert f'"{field}": ' in hint
    assert hint.count("JSON null") == 2 and "ISO 8601" in hint
    assert "low / medium / high" in hint and "是 / 否" in hint
    assert "字符串" in hint


@pytest.mark.parametrize("mode", ["ok", "partial", "empty", "unspecified", "bad_json", "bad_type",
                                  "bad_time", "retry", "unavailable", "timeout"])
def test_prefill_response(people, monkeypatch, caplog, mode):
    clients, _, sent = people
    with db.SessionLocal() as session:
        row = Message(channel=Channel.WECOM, external_id="mock", group_id="group",
                      sender_id="wm"+"a"*24, content="请升级至 6.15，时间待定", sent_at=datetime.now(timezone.utc))
        session.add(row)
        session.commit()
        mid = str(row.id)
    calls = []
    def reply(req):
        calls.append(req)
        assert req.url.host == "mock.invalid"
        if mode == "timeout":
            raise httpx.ReadTimeout("simulated timeout")
        if mode == "unavailable":
            return httpx.Response(503)
        data = dict(target_version="6.15", expected_start=None, expected_end=None, detail="版本升级",
                    expected_time_note="时间待定", risk_level="low", script_upgrade="否")
        if mode == "partial":
            data = {"detail": "版本升级"}
        elif mode == "empty":
            data = {}
        elif mode == "unspecified":
            data.update(target_version="9.0", expected_start="2026-12-29T16:00:00+08:00", script_upgrade="是")
        elif mode == "bad_type":
            data["risk_level"] = "invalid-sensitive-test"
        elif mode == "bad_time":
            data["expected_end"] = ""
        content = "non-json" if mode == "bad_json" or (mode == "retry" and len(calls) == 1) else json.dumps(data)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
    with httpx.Client(transport=httpx.MockTransport(reply)) as mock:
        provider = llm.OpenAICompatibleProvider("https://mock.invalid/v1", "", "mock", client=mock)
        monkeypatch.setattr(upgrades, "get_provider", lambda: provider)
        r = clients["支持"].post("/api/upgrades/prefill", json={"channel":"wecom","group_id":"group","message_ids":[mid]})
    assert r.status_code == 200
    obj = r.json()
    assert "请升级至 6.15" in obj["quote"] and obj["source_message_ids"] == [mid]
    assert not sent
    assert len(calls) == (2 if mode in ("retry", "bad_json", "bad_type", "bad_time") else 1)
    if mode in ("ok","retry","partial","unspecified"):
        assert not obj["ai_error"] and obj["ai"]["detail"] == "版本升级"
        assert obj["ai"]["target_version"] == ("6.15" if mode in ("ok","retry") else "")
    else:
        assert "手工填写" in obj["ai_error"]
    assert obj["ai"]["expected_start"] is None and obj["ai"]["script_upgrade"] == "否"
    if mode == "bad_type":
        assert "risk_level" in caplog.text and "invalid-sensitive-test" not in caplog.text
    with db.SessionLocal() as session:
        assert not session.scalar(select(UpgradeRequest))
