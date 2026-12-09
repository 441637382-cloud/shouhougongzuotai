import asyncio
import io
import json
import logging
import urllib.error

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.ops_repurchase import customer, potential, refresh, scheduler
from app.ops_support import scheduler as support_scheduler

ROUTES = [('get', '/api/ops/repurchase'), ('get', '/api/ops/repurchase/status'),
          ('get', '/api/ops/repurchase/customer'), ('post', '/api/ops/repurchase/customer'),
          ('get', '/api/ops/repurchase/progress'), ('post', '/api/ops/repurchase/progress'),
          ('get', '/api/ops/repurchase/potential'), ('post', '/api/ops/repurchase/potential'),
          ('get', '/api/ops/maintenance-churn'), ('post', '/api/ops/maintenance-churn')]


def test_auth_and_unconfigured(client, monkeypatch):
    monkeypatch.setattr(settings, 'ops_repurchase_db_config_file', '')
    assert client.post('/api/staff', json={'name':'测试支持', 'username':'tech', 'password':'password123', 'role':'support'}).status_code == 201
    tech, anon = TestClient(app), TestClient(app)
    assert tech.post('/api/auth/login', json={'username':'tech', 'password':'password123'}).status_code == 200
    for method, route in ROUTES:
        assert getattr(anon, method)(route).status_code == 401
        assert getattr(tech, method)(route).status_code == 403
        r = getattr(client, method)(route)
        assert r.status_code == 503 and r.json() == {'detail': '复购数据未配置。'}


def test_overlay_status_validation_and_conflict(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'ops_repurchase_db_config_file', '/fixture/config')
    monkeypatch.setattr(settings, 'ops_data_dir', str(tmp_path))
    assert client.get('/api/ops/repurchase').status_code == 404
    path = tmp_path / 'repurchase'; path.mkdir()
    snap = {'customers': [{'customer': '甲', 'sales': '旧'}]}
    (path / 'repurchase-snapshot.json').write_text(json.dumps(snap, ensure_ascii=False))
    monkeypatch.setattr(customer, 'overlay', lambda s, p: {**s, 'live': True})
    assert client.get('/api/ops/repurchase').json() == {**snap, 'live': True}
    assert client.get('/api/ops/repurchase/status').json() == {'canRefresh':False, 'canMark':True, 'canProgress':True, 'canEditCustomer':True, 'databaseSync':True}
    # 状态码和文案同旧服务：potential 的键检查是 400，其余校验错误由模块抛出、一律 503
    r = client.post('/api/ops/repurchase/potential', json={'customer':'甲'})
    assert r.status_code == 400 and r.json() == {'detail': '标记请求格式有误。'}
    r = client.post('/api/ops/repurchase/progress', content=b'invalid')
    assert r.status_code == 503 and r.json() == {'detail': '请求格式有误。'}
    assert client.post('/api/ops/repurchase/progress', json={}).status_code == 503
    r = client.post('/api/ops/repurchase/customer', json={})
    assert r.status_code == 503 and r.json() == {'detail': '客户资料请求格式有误。'}
    r = client.post('/api/ops/maintenance-churn', json=[])
    assert r.status_code == 503 and r.json() == {'detail': '标注请求格式有误。'}
    assert client.post('/api/ops/maintenance-churn', content=b' ' * 4097).status_code == 413
    def conflict(*args):
        raise potential.PotentialConflict('已变化。')
    monkeypatch.setattr(potential, 'update', conflict)
    r = client.post('/api/ops/repurchase/potential', json={'customer':'甲','team':'zhishu','potential':True,'expected':False})
    assert r.status_code == 409 and r.json() == {'detail':'已变化。'}


def test_scheduler_preserves_last_snapshot_and_permissions(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'ops_data_dir', str(tmp_path))
    monkeypatch.setattr(settings, 'ops_repurchase_db_config_file', '/fixture/config')
    monkeypatch.setattr(settings, 'ops_repurchase_scope_file', '')
    monkeypatch.setattr(refresh, 'read_db', lambda *args: {'customers':[{'customer':'甲'}], 'syncedAt':'now'})
    assert scheduler.check_once()['state'] == 'succeeded'
    root = tmp_path / 'repurchase'; saved = (root / 'repurchase-snapshot.json').read_bytes()
    def fail(*args): raise ValueError('失败')
    monkeypatch.setattr(refresh, 'read_db', fail)
    assert scheduler.check_once()['state'] == 'failed'
    assert (root / 'repurchase-snapshot.json').read_bytes() == saved
    assert root.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in root.iterdir())


def test_support_round_logs_to_stdout(capsys, client, monkeypatch, tmp_path):
    from app.main import configure_ops_logging
    configure_ops_logging()
    monkeypatch.setattr(settings, 'ops_data_dir', str(tmp_path))
    async def result(): return {'state':'skipped', 'message':'没有变化'}
    monkeypatch.setattr(support_scheduler, 'launch', lambda _: asyncio.create_task(result()))
    asyncio.run(support_scheduler.check_once())
    assert '运营看板自动检查：skipped 没有变化' in capsys.readouterr().out
    assert logging.getLogger('app.ops_support').propagate is False
    # 失败那轮仍按 warning 记，同样打到标准输出
    async def failed(): return {'state':'failed', 'message':'自动检查超时'}
    monkeypatch.setattr(support_scheduler, 'launch', lambda _: asyncio.create_task(failed()))
    asyncio.run(support_scheduler.check_once())
    assert '运营看板自动检查：failed 自动检查超时' in capsys.readouterr().out
    # 复购同步每轮也留一行
    monkeypatch.setattr(settings, 'ops_repurchase_scope_file', '')
    monkeypatch.setattr(refresh, 'read_db', lambda *args: {'customers':[], 'syncedAt':'now'})
    scheduler.check_once()
    assert '复购同步：succeeded' in capsys.readouterr().out


def test_popo_off_and_forward(client, monkeypatch):
    from app.api import popo_relay
    anon = TestClient(app)
    monkeypatch.setattr(settings, 'ops_popo_relay_url', '')
    assert anon.get('/popo/autoloop-callback').status_code == 404
    monkeypatch.setattr(settings, 'ops_popo_relay_url', 'https://fixture')
    assert anon.get('/popo/autoloop-callback').status_code == 404
    monkeypatch.setattr(settings, 'ops_popo_relay_url', 'http://fixture')
    class Reply:
        status = 201
        headers = {'Content-Type':'application/json'}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): assert size == 65536; return b'{"ok":true}'
    def open_(req, timeout):
        assert req.full_url == 'http://fixture/popo/autoloop-callback?a=1%2B2'
        assert req.data == b'body' and req.get_header('Content-type') == 'text/plain' and timeout == 1.2
        return Reply()
    monkeypatch.setattr(popo_relay.urllib.request, 'urlopen', open_)
    r = anon.post('/popo/autoloop-callback?a=1%2B2', content=b'body', headers={'Content-Type':'text/plain'})
    assert r.status_code == 201 and r.content == b'{"ok":true}' and r.headers['content-type'] == 'application/json'
    # 免登录入口限制 256 KB，以容纳合并转发和多图事件
    assert anon.post('/popo/autoloop-callback', content=b'x' * (256 * 1024 + 1)).status_code == 413
    def error(*args, **kwargs):
        raise urllib.error.HTTPError('http://fixture', 418, 'err', {'Content-Type':'text/plain'}, io.BytesIO(b'bad'))
    monkeypatch.setattr(popo_relay.urllib.request, 'urlopen', error)
    r = anon.get('/popo/autoloop-callback')
    assert r.status_code == 418 and r.text == 'bad'
    monkeypatch.setattr(popo_relay.urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(OSError()))
    r = anon.get('/popo/autoloop-callback')
    assert r.status_code == 502 and r.text == 'relay unavailable'


def test_get_and_successful_post_without_origin(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'ops_repurchase_db_config_file', '/fixture/config')
    monkeypatch.setattr(settings, 'ops_data_dir', str(tmp_path))
    directory = tmp_path / 'repurchase'; directory.mkdir()
    (directory / 'repurchase-snapshot.json').write_text('{"customers":[{"customer":"甲"}]}')
    monkeypatch.setattr(customer, 'read', lambda snap, path, name: {'customer': name})
    monkeypatch.setattr(potential, 'update', lambda snap, path, name, team, desired, expected: {'flags':[{'customer':name, 'zhishu':desired}]})
    assert client.get('/api/ops/repurchase/customer?customer=甲').json() == {'customer':'甲'}
    r = client.post('/api/ops/repurchase/potential', json={'customer':'甲','team':'zhishu','potential':True,'expected':False})
    assert r.status_code == 200 and r.json()['flags'][0]['zhishu'] is True


def test_connection_file_validation_and_fake_mysql(monkeypatch, tmp_path):
    import sys
    import types
    calls = []
    fake = types.SimpleNamespace(connect=lambda **kw: calls.append(kw) or object(),
                                 cursors=types.SimpleNamespace(DictCursor=object), MySQLError=type('DBError', (Exception,), {}))
    monkeypatch.setitem(sys.modules, 'pymysql', fake)
    path = tmp_path / 'connection.json'
    path.write_text(json.dumps({'type':'mysql', 'readOnly':True, 'host':'fixture', 'username':'fixture', 'password':'fixture'}))
    path.chmod(0o644)
    import pytest
    with pytest.raises(potential.PotentialError): potential.connect(path)
    path.chmod(0o600)
    assert potential.connect(path) is not None and calls[0]['database'] == 'sw_ticket'
    path.write_text(json.dumps({'type':'mysql', 'readOnly':False}))
    with pytest.raises(potential.PotentialError): potential.connect(path)


def test_popo_get_and_upstream_error_limit(monkeypatch):
    from app.api import popo_relay
    monkeypatch.setattr(settings, 'ops_popo_relay_url', 'http://fixture')
    class Reply:
        status = 200
        headers = {'Content-Type':'text/plain'}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): return b'check'
    def open_(req, timeout):
        assert req.method == 'GET' and req.data is None
        assert req.full_url.endswith('/popo/autoloop-callback?nonce=123')
        return Reply()
    monkeypatch.setattr(popo_relay.urllib.request, 'urlopen', open_)
    anon = TestClient(app)
    assert anon.get('/popo/autoloop-callback?nonce=123').text == 'check'
    def error(*args, **kwargs):
        raise urllib.error.HTTPError('http://fixture', 503, 'error', {'Content-Type':'text/plain'}, io.BytesIO(b'x' * 5000))
    monkeypatch.setattr(popo_relay.urllib.request, 'urlopen', error)
    r = anon.get('/popo/autoloop-callback')
    assert r.status_code == 503 and len(r.content) == 4096
    assert anon.get('/api/health').json() == {'status':'ok'}
