"""每周盲评抽样、匿名材料、评审权限和汇总。"""
from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import delete, select

from app import blind, db
from app.config import settings
from app.metrics.common import midnight
from app.models import BlindReview, Staff, SuggestionStatus as S, SyncCursor, Team
from app.tickets.worktime import BEIJING
from tests.test_developer_role import _member
from tests.test_metrics import at, conversation, link, message, question

WEEK = date(2026, 12, 14)
URL = "/api/blind"


def test_sample_previous_week_and_assign(client, monkeypatch):
    monkeypatch.setattr(settings, "metrics_exclude_groups", " 测试1群,演示")
    _member(client, "处理人", "BI 组")
    _member(client, "同组", "BI 组")
    _member(client, "甲", "中台组")
    _member(client, "乙", "中台组")
    _member(client, "开发", "开发", role="developer")
    with db.SessionLocal() as session:
        team = session.scalar(select(Team).where(Team.name == "中台组"))
        session.add_all([Staff(name="停用", username="no", password_hash="unused", active=False, team_id=team.id),
                         Staff(name="未绑定", username="none", password_hash="", team_id=team.id)])
        start = midnight(WEEK)
        c = conversation(session)
        # 数据中台的给中台组评；没认出产品的按回这条的人（BI 组）猜成有数，给 BI 组里别的人（泡泡 #86）
        included = [question(session, c, S.EDITED, when=start - timedelta(days=7), reply_kind="answer",
                             content="建议", handled_by="处理人", products=["ed"] if i < 4 else None).id for i in range(7)]
        included.append(question(session, c, S.ANSWERED, when=start - timedelta(microseconds=1), content="建议",
                                 handled_by="处理人").id)
        for name in ("演示群", "客户测试1群"):
            question(session, conversation(session, name), S.ANSWERED, name=name, content="建议")
        question(session, c, S.EDITED, reply_kind="hold", content="建议")
        question(session, c, S.ADOPTED, reply_kind="answer", content="")
        question(session, c, S.ANSWERED, when=start, content="建议")
        question(session, c, S.ANSWERED, when=start - timedelta(days=8), content="建议")
        session.commit()
        assert blind.sample(session, WEEK) == len(included)
        assert blind.sample(session, WEEK) == 0
        batch = list(session.scalars(select(BlindReview)))
        assert {r.suggestion_id for r in batch} == set(included)
        assert Counter(r.reviewer for r in batch) == {"甲": 2, "乙": 2, "同组": 4}
        assert {r.reviewer: r.line for r in batch} == {"甲": "ed", "乙": "ed", "同组": "bi"}
        assert all(r.week == WEEK.isoformat() for r in batch)


def test_blind_only_mine_and_anonymous(client):
    _, reviewer = _member(client, "评审人", "中台组")
    _, other = _member(client, "处理人", "BI 组")
    with db.SessionLocal() as session:
        c = conversation(session)
        session.add(link())
        for i in range(8):
            message(session, c, at(7, 10, i), content=f"历史{i}", sender_name="张经理")
        message(session, c, at(7, 10, 8), content="上一题答复", sender_id="staff", sender_name="处理人")
        first = message(session, c, at(7, 10, 9), content="@处理人 甲公司如何导出")
        s = question(session, c, S.EDITED, when=at(7, 10, 10), content="建议长文", short_reply="建议短句",
                     handled_by="处理人", reply_kind="answer", adoption="major", final_content="实际发的答案",
                     knowledge=[{"title": "引用标题", "cited": True, "author": "处理人", "snippet": "内部知识"},
                                {"title": "未引用", "cited": False}], products=["zs"])
        s.covers = [str(first.id), str(s.message_id)]
        message(session, c, at(7, 10, 11), content="实际发的答案", sender_id="staff")
        session.commit()
    assert other.post(URL + "/sample", json={}).status_code == 403
    assert client.post(URL + "/sample", json={"week": "2026-12-15"}).status_code == 422
    r = client.post(URL + "/sample", json={"week": WEEK.isoformat()})
    assert r.json() == {"count": 1, "week": WEEK.isoformat()}
    assert other.get(URL + "/mine").json() == []
    r = reviewer.get(URL + "/mine")
    assert r.status_code == 200
    item, = r.json()
    assert item["products"] == ["zs"] and item["group_name"] == "知数"
    assert item["content"] == "建议长文" and item["short_reply"] == "建议短句"
    assert item["knowledge_titles"] == ["引用标题"]
    assert "如何导出" in item["customer_text"] and item["customer_text"].endswith("问题")
    assert len(item["history"]) == 6 and item["history"][0] == {"role": "客户", "content": "历史3"}
    assert item["history"][-1] == {"role": "我方", "content": "上一题答复"}
    for value in ("实际发的答案", "处理人", "甲公司", "张经理", "BI 客户群", "客户甲", "内部知识", "未引用",
                  "adoption", "handled_by", "final_content", "group_id", str(s.id)):
        assert value not in r.text
    url = URL + "/" + item["id"]
    assert other.post(url, json={"verdict": "wrong"}).status_code == 403
    assert client.post(url, json={"verdict": "wrong"}).status_code == 403
    assert reviewer.post(url, json={"verdict": "unknown"}).status_code == 422
    assert reviewer.post(url, json={"verdict": "send"}).json()["judged_at"]
    assert reviewer.get(URL + "/mine").json() == []
    assert reviewer.post(url, json={"verdict": "partial", "note": "缺少步骤"}).json()["note"] == "缺少步骤"
    assert reviewer.get(URL + "/summary").status_code == 403
    assert client.get(URL + "/summary").json()["weeks"][0]["partial"] == 1


def test_schedule_and_same_team_fallback(client, monkeypatch):
    _member(client, "支持甲", "BI 组")
    with db.SessionLocal() as session:
        c = conversation(session)
        question(session, c, S.ANSWERED, content="建议", handled_by="支持甲")
        session.commit()
        assert blind.sample(session, WEEK) == 0  # 唯一能登录的评审就是处理人
    _member(client, "支持乙", "BI 组")
    when = datetime(2026, 12, 14, 9, tzinfo=BEIJING)
    assert blind.check_week(when) == 0
    monkeypatch.setattr(settings, "blind_review_enabled", True)
    assert blind.check_week(when - timedelta(minutes=1)) == 0
    assert blind.check_week(when) == 1
    assert blind.check_week(when + timedelta(days=2)) == 0
    # 下一批到周三还没抽（比如周五才上线）就不自动抽了，留给管理员手动抽
    assert blind.check_week(when + timedelta(days=9)) == 0
    with db.SessionLocal() as session:
        assert session.scalar(select(BlindReview.reviewer)) == "支持乙"


def test_summary_and_limit(client):
    _, developer = _member(client, "开发", "开发", role="developer")
    assert client.get(URL + "/summary").json() == {"weeks": [], "products": []}
    with db.SessionLocal() as session:
        c = conversation(session)
        for i, verdict in enumerate(["send", "tweak", "wrong", "partial", "unsure", None]):
            s = question(session, c, S.EDITED, reply_kind="answer", adoption="minor" if i == 0 else "unused",
                         same_meaning=i == 1, products=["bi"] if i < 4 else ["bi", "ed"], content="建议")
            session.add(BlindReview(suggestion_id=s.id, reviewer="李四", week=WEEK.isoformat(), verdict=verdict))
        for i in range(22):
            old = question(session, c, S.ANSWERED, content="建议")
            session.add(BlindReview(suggestion_id=old.id, reviewer="李四", week="2026-12-07"))
        session.commit()
    assert len(client.get(URL + "/mine").json()) == 20
    data = developer.get(URL + "/summary?weeks=1").json()
    week, = data["weeks"]
    assert week == dict(week=WEEK.isoformat(), total=6, judged=5, send=1, tweak=1, partial=1, wrong=1,
                        unsure=1, ai_cannot_rate=0.5, adopted_rate=2 / 6)
    bi, mixed = data["products"]
    assert bi["key"] == "bi" and bi["adopted_rate"] == 0.5 and bi["ai_cannot_rate"] == 0.5
    assert mixed["key"] == "mixed" and mixed["ai_cannot_rate"] is None
    assert len(client.get(URL + "/summary").json()["weeks"]) == 2


def test_move_to_other_line(client):
    """泡泡 #86 姜瑜：认不出组的、分错组的，评的人转给另一组；不转给回这条的人，评过的不能转。"""
    _, bi = _member(client, "BI甲", "BI 组")
    _member(client, "BI乙", "BI 组")
    _, zt = _member(client, "中台甲", "中台组")
    with db.SessionLocal() as session:
        c = conversation(session)
        s1 = question(session, c, S.ANSWERED, when=midnight(WEEK) - timedelta(days=1), content="建议",
                      handled_by="BI乙", products=["bi", "ed"])
        session.add(BlindReview(suggestion_id=s1.id, reviewer="中台甲", week=WEEK.isoformat()))
        session.commit()
    item, = zt.get(URL + "/mine").json()
    assert item["line"] is None
    url = f"{URL}/{item['id']}/move"
    assert bi.post(url, json={"line": "bi"}).status_code == 403
    assert zt.post(url, json={"line": "xx"}).status_code == 422
    assert zt.post(url, json={"line": "ed"}).status_code == 409  # 中台组只有自己
    r = zt.post(url, json={"line": "bi"})
    assert r.json()["reviewer"] == "BI甲" and r.json()["line"] == "bi"  # BI乙 是回这条的人
    assert zt.get(URL + "/mine").json() == []
    assert bi.get(URL + "/mine").json()[0]["line"] == "bi"
    assert bi.post(f"{URL}/{item['id']}", json={"verdict": "send"}).status_code == 200
    assert bi.post(url, json={"line": "ed"}).status_code == 409


def test_realign_unjudged_of_current_week_once(client):
    """泡泡 #86 上线前这周已经分给别组、还没评的，按产品线重分一次；评过的、以前几周的不动。"""
    _member(client, "BI甲", "BI 组")
    _member(client, "BI乙", "BI 组")
    _member(client, "中台甲", "中台组")
    _member(client, "中台乙", "中台组")
    with db.SessionLocal() as session:
        c = conversation(session)

        def add(reviewer, products, handler, week=WEEK.isoformat(), verdict=None):
            s = question(session, c, S.ANSWERED, content="建议", handled_by=handler, products=products)
            row = BlindReview(suggestion_id=s.id, reviewer=reviewer, week=week, verdict=verdict)
            session.add(row)
            session.flush()
            return row.id

        wrong = add("中台甲", ["bi"], "BI乙")
        guessed = add("BI甲", None, "中台甲")  # 没认出产品：按回这条的人的组
        fine = add("BI甲", ["zs"], "BI乙")
        unknown = add("BI甲", None, None)
        judged = add("中台甲", ["bi"], "BI乙", verdict="send")
        old = add("中台甲", ["bi"], "BI乙", week="2026-12-07")
        session.commit()
        get = lambda i: (lambda r: (r.reviewer, r.line))(session.get(BlindReview, i))  # noqa: E731
        session.execute(delete(SyncCursor).where(SyncCursor.key == blind.REALIGN_KEY))  # 启动时在空库上跑过一次
        session.commit()
        assert blind.realign_once(session) == 2
        assert get(wrong) == ("BI甲", "bi") and get(guessed) == ("中台乙", "ed")
        assert get(fine) == ("BI甲", "bi") and get(unknown) == ("BI甲", None)
        assert get(judged) == ("中台甲", None) and get(old) == ("中台甲", None)
        session.get(BlindReview, wrong).line = None
        session.commit()
        assert blind.realign_once(session) == 0 and get(wrong) == ("BI甲", None)
