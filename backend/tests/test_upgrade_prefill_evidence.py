from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select

from app import db
from app.api import upgrades
from app.models import Message, Channel, UpgradeRequest
from tests.test_upgrades import people


def test_customer_evidence_only(people, monkeypatch):
    clients, _, sent = people
    class Mock:
        def generate(self, *_):
            return upgrades.AIOut(expected_start="2026-12-29T06:00:00+08:00",
                                  expected_time_note="06:00",script_upgrade="是"), "mock"
    monkeypatch.setattr(upgrades, "get_provider", Mock)
    with db.SessionLocal() as s:
        m=Message(channel=Channel.WECOM,external_id=str(uuid4()),group_id="group",sender_id="wm"+"a"*24,
                  sender_name="6.15",content="12月29日16:00升级，无需脚本",sent_at=datetime.now(timezone.utc))
        s.add(m)
        s.commit()
        mid=str(m.id)
    r=clients["支持"].post("/api/upgrades/prefill",json=dict(channel="wecom",group_id="group",message_ids=[mid]))
    assert r.status_code==200
    ai=r.json()["ai"]
    assert (ai["expected_start"],ai["script_upgrade"])==(None,"否")
    assert not ai["expected_time_note"] and not sent
    with db.SessionLocal() as s:
        assert not s.scalar(select(UpgradeRequest))


def test_version_boundaries():
    for text in ("当前版本 7.0", "请升到 17.0", "请升到 7.0.1", "请升到 7.0-beta",
                 "不要升到 7.0", "目标版本 7.0 或 8.0", "请升级至7.0，暂不升级", "请升到 7.0？", "升级到7.0可以吗？"):
        assert upgrades._target(text, "7.0") == "", text
    assert upgrades._target("请升级至 7.0，时间另定", "7.0") == "7.0"
    assert upgrades._target("目标版本：V7.0.2", "V7.0.2") == "V7.0.2"


def test_script_conflicts():
    for text in ("无需脚本", "不需要执行脚本", "这次不用跑脚本", "脚本无需升级", "没有脚本", "无需升级脚本"):
        assert upgrades._script(text, "是") == "否", text
    for text in ("脚本", "脚本需要吗？", "无需脚本，必须执行脚本", "可能升级脚本", "脚本待确认", "需要脚本，暂缓"):
        assert upgrades._script(text, "是") == "", text
    assert upgrades._script("请执行脚本", "否") == ""
    assert upgrades._script("请执行脚本", "是") == "是"


def test_time_requires_same_date_hour_minute_and_zone():
    start="2026-12-29T16:00:00+08:00"
    end="2026-12-29T18:00:00+08:00"
    draft=upgrades.AIOut(expected_start=start)
    assert upgrades._ground_draft(draft,"2026年12月29日16:00升级")["expected_start"]==start
    for text in ("2026-12-29 06:00", "2026-12-29 16:05", "2026年12月29日16:00或18:00",
                 "2026-12-29\n16:00", "2026-12-29 16:00:30", "2026-12-29 16:00取消",
                 "12月29日16:00", "2026-12-29 16:00，2026-12-30 16:00", "2026-12-29 下午4点"):
        assert upgrades._ground_draft(draft,text)["expected_start"] is None, text
    for bad in ("2026-12-29T06:00:00+08:00","2026-12-29T16:00:00","2026-12-29T16:00:01+08:00",
                "2026-12-29T16:00:00Z","2026-12-09T16:00:00+08:00"):
        assert upgrades._ground_draft(upgrades.AIOut(expected_start=bad),"2026-12-29 16:00")["expected_start"] is None
    assert not upgrades._ground_draft(upgrades.AIOut(expected_time_note="6:00"),"16:00升级")["expected_time_note"]
    pair=upgrades.AIOut(expected_start=start,expected_end=end)
    ok=upgrades._ground_draft(pair,"2026-12-29 16:00至18:00")
    assert (ok["expected_start"],ok["expected_end"])==(start,end)
    for text in ("2026-12-29 16:00", "2026-12-29 16:00，18:00", "2026-12-29 18:00到16:00"):
        result=upgrades._ground_draft(pair,text)
        assert not result["expected_start"] and not result["expected_end"]


def test_yearless_raw_note_survives_model_year():
    for note in ("12月29日16:00", "12-29 16:00"):
        for proposed in (note, ""):
            draft = upgrades.AIOut(expected_time_note=proposed, expected_start="2026-12-29T16:00:00+08:00")
            ai = upgrades._ground_draft(draft, note + "升级，不需要脚本")
            assert ai["expected_time_note"] == note
            assert ai["expected_start"] is None and ai["expected_end"] is None
            assert ai["script_upgrade"] == "否"


def test_time_and_script_independent():
    start = "2026-12-29T16:00:00+08:00"
    note = "2026年12月29日16:00"
    draft = upgrades.AIOut(expected_time_note=note, expected_start=start, script_upgrade="是")
    for text in (note+"升级，不需要脚本", "无需脚本。"+note+"升级", note+"升级；脚本不用执行"):
        ai = upgrades._ground_draft(draft, text)
        assert (ai["expected_start"], ai["expected_time_note"], ai["script_upgrade"]) == (start, note, "否")
    for text in ("不要"+note+"升级，无需脚本", note+"升级，取消升级", note+"升级，时间待定",
                 note+"升级，改到18:00", note+"升级，或明天", note+"升级，脚本改到18:00"):
        ai = upgrades._ground_draft(draft, text)
        assert not ai["expected_time_note"] and ai["expected_start"] is None, text


def test_yearless_conflicts_not_copied():
    for note, text in (("12-29 16:00", "12-29 16:00 或 17:00"), ("12月29日16:00", "取消12月29日16:00升级"),
                       ("12月29日16:00", "12月29日16:00，12月30日17:00"), ("6:00", "12月29日16:00"),
                       ("12-29 16:00", "12-29 16:00，时间待定")):
        ai = upgrades._ground_draft(upgrades.AIOut(expected_time_note=note, expected_start="2026-12-29T16:00:00+08:00"), text)
        assert not ai["expected_time_note"] and ai["expected_start"] is None
