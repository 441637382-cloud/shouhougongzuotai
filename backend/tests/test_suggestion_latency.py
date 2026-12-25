import json
from datetime import datetime, timezone

import pytest

from app import routing
from app.ai import latency, worker
from tests.test_round_media import post, snapshot


@pytest.fixture
def rows(monkeypatch):
    events = []
    monkeypatch.setattr(latency.log, "info", lambda fmt, payload: events.append(json.loads(payload)))
    return events


def body(s):
    version = s.updated_at.replace(tzinfo=timezone.utc)
    return dict(suggestion_id=str(s.id), updated_at=version.isoformat(),
                visible_at=datetime.now(timezone.utc).isoformat(), surface="desktop")


URL = "/api/suggestions/visible"


def test_visible_scope_and_version(client, rows, monkeypatch):
    mid = post(client, 1, "Private sample?")
    s = snapshot(mid)
    assert [e["event"] for e in rows] == ["queued", "ready"]
    data = body(s)
    assert client.post(URL, json={**data, "surface": "other"}).status_code == 422
    assert client.post(URL, json={**data, "body": "no"}).status_code == 422
    assert client.post(URL, json={**data, "updated_at": "2020-01-01T00:00:00Z"}).status_code == 204
    assert len(rows) == 2
    with monkeypatch.context() as patch:
        patch.setattr(routing, "visible", lambda *_: set())
        assert client.post(URL, json=data).status_code == 403
        assert len(rows) == 2
    for surface in ("mobile", "desktop"):
        assert client.post(URL, json={**data, "surface": surface}).status_code == 204
        assert rows[-1]["event"] == "visible" and rows[-1]["surface"] == surface
        assert rows[-1]["version"] == rows[1]["version"]
    assert len({e["key"] for e in rows}) == 1
    for private in ("Private sample", str(mid), str(s.id), "wrA", s.content):
        assert private not in json.dumps(rows, ensure_ascii=False)
    assert snapshot(mid).updated_at == s.updated_at
    client.cookies.clear()
    assert client.post(URL, json=data).status_code == 401


def test_round_and_failure(client, rows, monkeypatch, fake_llm):
    jobs = []
    monkeypatch.setattr(worker, "schedule", lambda delay, fn, mid: jobs.append((fn, mid)))
    a = post(client, 1, "[图片]", msg_type="image")
    b = post(client, 2, "Please check?", 3)
    jobs[1][0](b)
    jobs[0][0](a)
    assert [r["event"] for r in rows] == ["queued", "queued", "ready"]
    assert rows[2]["first"] == rows[0]["received"] <= rows[2]["last"] == rows[1]["received"]
    assert rows[2]["media"] == ["image", "text"]
    assert rows[2]["inputs"] == [rows[0]["key"], rows[1]["key"]]
    fake_llm.error = RuntimeError("fake failure")
    worker.regenerate(b)
    jobs[-1][0](b)
    assert rows[-1]["event"] == "failed"
    assert client.post(URL, json=body(snapshot(b))).status_code == 204
    assert rows[-1]["event"] == "failed"


def test_denominators_and_first_visible():
    from scripts.suggestion_latency import summarize

    events = [dict(event="queued", key=k, at=1, received=1, media="text") for k in "abcdef"]
    for k in "abce":
        events.append(dict(event="failed" if k == "c" else "ready", key=k, inputs=[k], at=2, version=1,
                           first=1, last=1, media=["text"]))
    for k, v, t in (("a", 1, 3), ("a", 1, 4), ("b", 2, 10), ("e", 1, 16000002)):
        events.append(dict(event="visible", key=k, at=t, version=v, browser=t))
    r = summarize(events[::-1], 0, 10, 20000000)["text"]
    assert r["eligible"] == 6 and r["unresolved"] == 2 and r["failed"] == 1
    assert r["unseen"] == 1 and r["ready"] == 3 and r["first_met"] == r["ready_met"] == 1
    assert r["first_to_ack"]["over"] == 1 and r["first_to_ack"]["n"] == 2


def test_input_and_version_denominators():
    from scripts.suggestion_latency import summarize, SECOND as U

    def draft(v):
        return dict(event="ready", first=U, last=U, at=v*U, inputs=["a"], key="a", media=["text"], version=v)

    def receipt(v, delay):
        return dict(event="visible", at=(v+delay)*U, browser=(v+delay)*U, version=v, key="a")

    events = [draft(2), receipt(2, 1), draft(10), receipt(10, 8)]
    r = summarize(events, 0, 20*U, 30*U)["text"]
    assert r["ready"] == 2 and r["ready_met"] == 1 and r["ready_to_ack"]["over"] == 1
    assert r["total"] == r["first_met"] == r["eligible"] == 1
    events += [draft(10), receipt(10, 9), draft(19), receipt(19, 22)]
    r = summarize(events, 0, 20*U, 30*U)["text"]
    assert (r["ready"], r["unseen"], r["ready_met"], r["ready_to_ack"]["n"]) == (3, 1, 1, 2)
    assert r["first_to_ack"]["n"] == 1 and r["ready_to_ack"]["p95_s"] == 8
    later = summarize(events, 10*U, 20*U, 30*U)["text"]
    assert later["total"] == 0 and later["ready"] == 2 and later["unseen"] == 1
    early = summarize(events, 0, 2*U, 30*U)["text"]
    assert early["first_met"] == 1 and early["ready"] == 0
