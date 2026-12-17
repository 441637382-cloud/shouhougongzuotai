"""运营指标、客户列表的缓存：10 分钟内用同一份、过时先给旧的再后台重算、同一份只算一次、默认两份预先算好。"""
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.api import metrics as api
from app.metrics import cache

URL = "/api/ops/metrics"
BEIJING = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _wait_idle():
    for _ in range(200):
        with cache._lock:
            if not cache._running:
                return
        time.sleep(.01)
    raise AssertionError("后台重算没结束")


def counter(values):
    calls = []

    def compute(session):
        calls.append(session)
        return values[min(len(calls), len(values)) - 1]
    return compute, calls


def test_fresh_then_stale_while_revalidate(client, monkeypatch):
    compute, calls = counter(["一", "二"])
    assert cache.get("k", compute) == "一"
    assert cache.get("k", compute) == "一" and len(calls) == 1
    monkeypatch.setattr(cache, "FRESH", 0)
    assert cache.get("k", compute) == "一"  # 先给上一份，后台去算
    _wait_idle()
    assert len(calls) == 2
    monkeypatch.setattr(cache, "FRESH", 600)
    assert cache.get("k", compute) == "二"
    monkeypatch.setattr(cache, "FRESH", 0)
    monkeypatch.setattr(cache, "STALE", 0)
    assert cache.get("k", compute) == "二" and len(calls) == 3  # 太旧了就当场算


def test_same_query_computed_once(client):
    gate = threading.Event()
    calls = []

    def slow(session):
        calls.append(1)
        gate.wait(5)
        return len(calls)

    results = []
    threads = [threading.Thread(target=lambda: results.append(cache.get("k", slow))) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(.1)
    gate.set()
    for t in threads:
        t.join(5)
    assert results == [1, 1, 1, 1] and len(calls) == 1


def test_failure_is_not_cached(client):
    calls = []

    def flaky(session):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("库断了")
        return "好了"

    with pytest.raises(RuntimeError):
        cache.get("k", flaky)
    assert cache.get("k", flaky) == "好了" and not cache._running


def test_background_failure_keeps_old(client, monkeypatch):
    calls = []

    def compute(session):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("库断了")
        return len(calls)

    assert cache.get("k", compute) == 1
    monkeypatch.setattr(cache, "FRESH", 0)
    assert cache.get("k", compute) == 1
    _wait_idle()
    assert cache.get("k", compute) == 1  # 后台失败了，旧的还在，再后台算一次
    _wait_idle()
    monkeypatch.setattr(cache, "FRESH", 600)
    assert cache.get("k", compute) == 3


def test_warm_defaults_match_pages(client, monkeypatch):
    built = []
    monkeypatch.setattr(api.dashboard, "build", lambda session, period, *a: built.append(("dashboard", period)) or {"ok": 1})
    monkeypatch.setattr(api.issues, "customer_list", lambda session, period, q: built.append(("customers", period)) or {"customers": []})
    sunday = datetime(2026, 12, 20, 10, tzinfo=BEIJING)
    assert api.warm(sunday) == 0
    night = datetime(2026, 12, 17, 22, tzinfo=BEIJING)
    assert api.warm(night) == 0 and not built
    now = datetime(2026, 12, 17, 9, 30, tzinfo=BEIJING)
    assert api.warm(now) == 2 and api.warm(now) == 0
    assert [(k, str(p.start), str(p.end)) for k, p in built] == [
        ("dashboard", "2026-12-10", "2026-12-16"), ("customers", "2025-12-18", "2026-12-17")]
    # 网页默认打开的就是这两份（运营指标近 7 天不含今天、客户问题清单近一年），直接用算好的
    assert client.get(URL, params=dict(start="2026-12-10", end="2026-12-16")).json() == {"ok": 1}
    assert client.get(URL + "/customers", params=dict(start="2025-12-18", end="2026-12-17")).json() == {"customers": []}
    assert len(built) == 2
    client.get(URL, params=dict(start="2026-12-10", end="2026-12-16", channel="popo"))
    assert len(built) == 3
