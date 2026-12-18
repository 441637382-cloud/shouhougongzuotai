"""12-18 会话切换提速：缓存、先查后锁这些省掉的工作不能让结果变（数字跟着变化、该清理的照样清理）。"""

import uuid
from datetime import timedelta

from sqlalchemy import event, select

from app import db, routing, send_queue
from app.api import candidates as candidates_api
from app.channels import dingtalk
from app.models import (CandidateStatus as C, Channel, GroupLineOwner, GroupOwner, GroupTeamOwner, KnowledgeCandidate,
                        SendStatus, SendTask, Staff, SyncCursor, Team)


def _queries(fn):
    """fn 执行期间发了几条 SQL。"""
    seen = []

    def count(*_):
        seen.append(1)

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        result = fn()
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    return result, len(seen)


def test_counts_cached_until_candidates_change(client):
    url = "/api/candidates/counts"
    assert client.get(url).json()["pending"] == 0
    with db.SessionLocal() as session:
        cand = KnowledgeCandidate(status=C.PENDING)
        session.add(cand)
        session.commit()
        assert client.get(url).json()["by_status"] == {"pending": 1}  # 新增：条数变了
        first = client.get(url).json()
        cand.status = C.APPROVED
        session.commit()
        after = client.get(url).json()  # 改状态：更新时间变了
    assert first["by_status"] == {"pending": 1} and after["by_status"] == {"approved": 1}
    assert len(candidates_api._counts_cache) == 1


def test_counts_cache_expires(client, monkeypatch):
    url = "/api/candidates/counts"
    client.get(url)
    key = next(iter(candidates_api._counts_cache))
    version, _, out = candidates_api._counts_cache[key]
    out.by_status = {"pending": 99}  # 缓存里的旧数字
    assert client.get(url).json()["by_status"] == {"pending": 99}
    candidates_api._counts_cache[key] = (version, -1e9, out)  # 过了有效期重新数
    assert client.get(url).json()["by_status"] == {}


def test_expire_stale_if_due(client):
    with db.SessionLocal() as session:
        _, n = _queries(lambda: send_queue.expire_stale_if_due(session))
        assert n == 1  # 没有要处理的：只查一条，不加锁、不提交
        old = send_queue._now() - timedelta(minutes=send_queue.settings.send_queue_timeout_minutes + 1)
        task = SendTask(channel=Channel.FEISHU, group_id="g", group_name="群", content="hi", status=SendStatus.QUEUED, created_at=old)
        session.add(task)
        session.commit()
        send_queue.expire_stale_if_due(session)
        session.refresh(task)
        assert task.status == SendStatus.FAILED and "排队超过" in task.error


def test_dingtalk_self_info_cached(client):
    dingtalk.save_self({"open_dingtalk_id": "me", "user_name": "小易", "corp_id": "ours"})
    assert dingtalk.self_info()["open_dingtalk_id"] == "me"
    info, n = _queries(dingtalk.self_info)
    assert info["open_dingtalk_id"] == "me" and n == 0  # 几秒内复用，不再查库
    info["open_dingtalk_id"] = "changed"  # 拿到的是副本，改了不影响缓存
    assert dingtalk.self_info()["open_dingtalk_id"] == "me"
    dingtalk.save_self({"open_dingtalk_id": "other", "user_name": "小易", "corp_id": "ours"})
    assert dingtalk.self_info()["open_dingtalk_id"] == "other"  # 本进程换号马上跟上
    with db.SessionLocal() as session:
        dingtalk.clear_self(session)
        session.commit()
    assert dingtalk.self_info() == {}


def test_owner_rows_same_as_lookup(client):
    with db.SessionLocal() as session:
        team = Team(name="提速测试组")
        session.add(team)
        session.flush()
        a = Staff(name="甲", username="jia", password_hash="x", team_id=team.id)
        b = Staff(name="乙", username="yi", password_hash="x", team_id=team.id)
        session.add_all([a, b])
        session.flush()
        session.add_all([GroupOwner(channel=Channel.WECOM, group_id="g1", owner_id=a.id),
                         GroupTeamOwner(channel=Channel.WECOM, group_id="g1", team_id=team.id, owner_id=b.id),
                         GroupLineOwner(channel=Channel.WECOM, group_id="g2", line="ed", owner_id=b.id)])
        session.commit()
        rows = routing.OwnerRows(session)
        assert rows.group[(Channel.WECOM, "g1")].owner is session.get(Staff, a.id)
        for gid in ("g1", "g2", "g3"):
            assert routing.owner_of(session, Channel.WECOM, gid, rows) == routing.owner_of(session, Channel.WECOM, gid)
            assert (routing.team_owner(session, Channel.WECOM, gid, team, rows)
                    == routing.team_owner(session, Channel.WECOM, gid, team))


def test_plain_commit_does_not_wait_for_vector_reload(client):
    """后台整份重读问答向量时拿着锁；登录校验那种不动向量的提交不能跟着排队（12-18 上线后全站卡 5 秒）。"""
    import threading
    import time

    from app.ai import similar

    held, release = threading.Event(), threading.Event()

    def reload():
        with similar._vector_lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=reload)
    t.start()
    held.wait(5)
    try:
        start = time.monotonic()
        with db.SessionLocal() as s:
            staff = s.scalars(select(Staff)).first()
            staff.name = staff.name
            s.commit()
            s.commit()
        assert time.monotonic() - start < 1
    finally:
        release.set()
        t.join()
