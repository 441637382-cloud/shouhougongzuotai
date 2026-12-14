"""维保到期跟进：只给管理员；增改删、乐观锁、自动记变化、跟进记录、导入脚本。"""

from fastapi.testclient import TestClient

from app.main import app
from app.renewals import seed

BASE = "/api/ops/renewals"


def _item(client, **kw):
    body = {"customer": "大长江摩托", "expire_on": "2026-11-22", "sales": "魏志刚", "stage": "找销售推进", **kw}
    r = client.post(BASE, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_admin_only(client):
    assert client.post("/api/staff", json={"name": "测试支持", "username": "tech", "password": "password123",
                                           "role": "support"}).status_code == 201
    tech, anon = TestClient(app), TestClient(app)
    assert tech.post("/api/auth/login", json={"username": "tech", "password": "password123"}).status_code == 200
    for method, path in [("get", BASE), ("post", BASE), ("put", BASE + "/1"), ("delete", BASE + "/1?version=1"),
                         ("get", BASE + "/1/notes"), ("post", BASE + "/1/notes")]:
        assert getattr(anon, method)(path).status_code == 401
        assert getattr(tech, method)(path).status_code == 403


def test_create_list_update_and_history(client):
    it = _item(client)
    assert it["stage"] == "找销售推进" and it["version"] == 1 and it["note_count"] == 1
    # 同名同产品不能重复加
    assert client.post(BASE, json={"customer": "大长江摩托"}).status_code == 409
    # 分类不在列表里、客户为空都不收
    assert client.post(BASE, json={"customer": "甲", "stage": "随便"}).status_code == 422
    assert client.post(BASE, json={"customer": "  "}).status_code == 422

    body = {**{k: it[k] for k in ("customer", "product", "expire_basis", "fpm", "sales", "support", "situation")},
            "expire_on": "2027-11-22", "stage": "已续保", "next_step": "", "next_on": None, "version": 1}
    r = client.put(f"{BASE}/{it['id']}", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "已续保" and r.json()["version"] == 2
    # 拿旧版本再改：提示刷新
    r = client.put(f"{BASE}/{it['id']}", json={**body, "sales": "别人"})
    assert r.status_code == 409 and "刷新" in r.json()["detail"]

    r = client.post(f"{BASE}/{it['id']}/notes", json={"body": "  销售说合同已签  "})
    assert r.status_code == 201 and r.json()["body"] == "销售说合同已签" and r.json()["author"] == "李四"
    assert client.post(f"{BASE}/{it['id']}/notes", json={"body": "   "}).status_code == 422

    notes = client.get(f"{BASE}/{it['id']}/notes").json()
    assert [n["kind"] for n in notes] == ["note", "change", "change"]
    assert "分类：找销售推进 → 已续保" in notes[1]["body"] and "维保到期：2026-11-22 → 2027-11-22" in notes[1]["body"]

    data = client.get(BASE).json()
    assert data["stages"][0] == "找销售推进" and "today" in data
    row = data["items"][0]
    assert row["last_note"]["body"] == "销售说合同已签" and row["note_count"] == 3


def test_sort_and_delete(client):
    a = _item(client, customer="乙", stage="已续保", expire_on="2027-01-01")
    _item(client, customer="丙", expire_on="2026-12-30")
    _item(client, customer="丁", expire_on="2026-11-01")
    names = [i["customer"] for i in client.get(BASE).json()["items"]]
    assert names == ["丁", "丙", "乙"]  # 先按分类，再按到期从早到晚
    assert client.delete(f"{BASE}/{a['id']}?version=9").status_code == 409
    assert client.delete(f"{BASE}/{a['id']}?version=1").status_code == 204
    assert client.get(f"{BASE}/{a['id']}/notes").status_code == 404
    assert [i["customer"] for i in client.get(BASE).json()["items"]] == ["丁", "丙"]


def test_seed_import(client):
    data = {"imported_at": "2026-12-01T18:00:00+08:00", "items": [
        {"customer": "中原证券", "product": "BI", "expire_on": "2026-12-10", "expire_basis": "FPM", "fpm": "6258 x",
         "sales": "金兵", "support": "姜瑜", "stage": "找销售推进", "situation": "未见续保", "next_step": "找销售",
         "next_on": None, "notes": [{"author": "易永洁", "body": "盘点核对：需要找销售推进"}]},
        {"customer": "江苏农信", "stage": "在途", "next_on": "2027-01-04", "notes": []},
    ]}
    r = seed.load(data, apply=False)
    assert r["added"] == ["中原证券", "江苏农信"] and client.get(BASE).json()["items"] == []
    r = seed.load(data, apply=True)
    assert r["added"] == ["中原证券", "江苏农信"]
    items = {i["customer"]: i for i in client.get(BASE).json()["items"]}
    assert items["中原证券"]["last_note"] is None and items["中原证券"]["note_count"] == 2
    notes = client.get(f"{BASE}/{items['中原证券']['id']}/notes").json()
    assert {n["author"] for n in notes} == {"盘点导入", "易永洁"} and all(n["kind"] == "change" for n in notes)
    assert items["江苏农信"]["next_on"] == "2027-01-04" and items["江苏农信"]["product"] == "BI"
    # 再导一次全部跳过
    assert seed.load(data, apply=True) == {"added": [], "skipped": ["中原证券", "江苏农信"], "applied": True}


def test_seed_main(client, tmp_path, monkeypatch, capsys):
    import json
    import sys

    f = tmp_path / "seed.json"
    f.write_text(json.dumps({"items": [{"customer": "甲", "stage": "待定"}]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["seed", str(f)])
    seed.main()
    assert "预演，会导入 1 家" in capsys.readouterr().out and client.get(BASE).json()["items"] == []
    monkeypatch.setattr(sys, "argv", ["seed", str(f), "--apply"])
    seed.main()
    assert [i["customer"] for i in client.get(BASE).json()["items"]] == ["甲"]


def test_stale_page_cannot_delete_or_overwrite_after_new_note(client):
    """甲打开页面后，乙加了一条跟进：甲拿旧页面删客户、保存都要提示刷新，乙的跟进留着。"""
    it = _item(client, customer="戊")
    stale = it["version"]
    r = client.post(f"{BASE}/{it['id']}/notes", json={"body": "乙：销售说下周签"})
    assert r.status_code == 201 and r.json()["version"] == stale + 1
    assert client.delete(f"{BASE}/{it['id']}?version={stale}").status_code == 409
    body = {k: it[k] for k in ("customer", "product", "expire_on", "expire_basis", "fpm", "sales", "support",
                               "stage", "situation", "next_step", "next_on")}
    r = client.put(f"{BASE}/{it['id']}", json={**body, "situation": "甲的旧内容", "version": stale})
    assert r.status_code == 409 and "刷新" in r.json()["detail"]
    notes = client.get(f"{BASE}/{it['id']}/notes").json()
    assert notes[0]["body"] == "乙：销售说下周签"
    # 刷新后拿到新版本就能正常删，跟进记录一起删掉
    fresh = next(i for i in client.get(BASE).json()["items"] if i["id"] == it["id"])
    assert fresh["version"] == stale + 1 and fresh["note_count"] == 2
    assert client.delete(f"{BASE}/{it['id']}?version={fresh['version']}").status_code == 204
    assert client.get(f"{BASE}/{it['id']}/notes").status_code == 404
    from app import db
    from app.renewals.models import RenewalNote
    from sqlalchemy import func, select
    with db.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(RenewalNote).where(RenewalNote.item_id == it["id"])) == 0
