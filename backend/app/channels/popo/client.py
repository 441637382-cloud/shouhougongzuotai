"""泡泡公用账号（「有数支持」）的开放平台接口。发消息结果不明时不重发，平台锁号必须人工处理。"""
import json
import threading
import time

import httpx

from app import popo
from app.config import settings


class PopoLocked(popo.PopoError):
    """65337：平台锁号，不能自动重试。"""


_EXPIRED = (40014, 42001)
_lock = threading.Lock()
_token = None


def account():
    return settings.popo_account.strip().lower()


def credentials():
    """邮件申请到的接口账号：JSON 文件，含 appId、appSecret。"""
    try:
        with open(settings.popo_app_file, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise popo.PopoError('读不到泡泡接口凭据') from None
    if not isinstance(data, dict) or not data.get('appId') or not data.get('appSecret'):
        raise popo.PopoError('泡泡接口凭据不完整')
    return {'appId': str(data['appId']), 'appSecret': str(data['appSecret'])}


def _http(method, path, what, token=None, **kwargs):
    try:
        response = httpx.request(method, settings.popo_open_url.rstrip('/') + path, timeout=15, follow_redirects=False,
                                 headers={'Open-Access-Token': token} if token else {}, **kwargs)
    except httpx.HTTPError as exc:
        raise popo.PopoUnreachable(f'泡泡{what}失败（{type(exc).__name__}）') from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    code = body.get('errcode') if isinstance(body, dict) else None
    if response.status_code != 200 or code != 0:
        # 平台错误文字可能回显敏感内容，只向调用方暴露错误码
        error = PopoLocked if code == 65337 else popo.PopoError
        raise error(f'泡泡{what}失败（HTTP {response.status_code}，errcode={code}）', code=code)
    return body.get('data')


def _access_token(fresh=False):
    global _token
    with _lock:
        if _token and not fresh and _token[0] == settings.popo_app_file and _token[2] > time.time():
            return _token[1]
        try:
            data = _http('POST', '/token', '取令牌', json=credentials()) or {}
        except popo.PopoUnreachable:
            raise popo.PopoError('连不上泡泡开放平台') from None  # 还没开始发，不是「结果未知」
        value = data.get('openAccessToken')
        if not isinstance(value, str) or not value:
            raise popo.PopoError('泡泡接口令牌无效')
        expires = data.get('accessExpiredAt')
        until = expires / 1000 - 600 if isinstance(expires, (int, float)) else time.time() + 3600
        _token = (settings.popo_app_file, value, until)
        return value


def _call(method, path, what, **kwargs):
    try:
        return _http(method, path, what, _access_token(), **kwargs)
    except popo.PopoError as exc:
        if exc.code not in _EXPIRED:
            raise
    return _http(method, path, what, _access_token(fresh=True), **kwargs)


def send(receiver, content, private=False, at_uids=None):
    """发文字；图片先 upload_image，再把 [img]地址[/img] 当文字发。返回消息编号。"""
    payload = {'sender': account(), 'receiver': receiver, 'message': content}
    if at_uids and not private:
        payload['atUids'] = at_uids
    return (_call('POST', '/robot/v1/p2p' if private else '/robot/v1/team', '发送', json=payload) or {}).get('msgId')


def upload_image(data, filename):
    url = (_call('POST', '/util/v1/fp/image', '传图片', files={'file': (filename, data)}) or {}).get('url')
    if not url:
        raise popo.PopoError('泡泡未返回图片地址')
    return url


def recall(msg_id, session_id, session_type):
    return _call('POST', '/app-http/v1/session/recall', '撤回',
                 json={'uid': account(), 'uuid': msg_id, 'sessionId': session_id, 'sessionType': session_type})


def file_download_url(file_id):
    url = (_call('GET', '/app-http/v2/ufile/download', '查文件', params={'uid': account(), 'fileId': file_id}) or {}).get('downloadUrl')
    if not url:
        raise popo.PopoError('泡泡未返回文件下载地址')
    return url


def group_name(group_id):
    return str((_call('GET', '/team/v1/team-info', '查群名', params={'tid': group_id, 'uid': account()}) or {}).get('name') or '').strip()


# ---- 消息订阅（app/channels/popo/subscribe.py 用） ----

def subscribe(url, token, aes_key):
    return _call('POST', '/sub-config/v1/subscribe', '配置订阅地址',
                 # 工作台域名只对办公网放行，公网推过来会被网关回 403，所以要从办公网推
                 json={'requestUrl': url, 'token': token, 'aesKey': aes_key, 'openMsgOpen': True, 'pushToOffice': True})


P2P, GROUP_AT, RECALL = 4, 5, 6
TEAMS_PER_CALL = 5  # 平台一次最多加 5 个群（多了回 414）；加过的群会保留，重复加不报错


def add_subscription(auth_types, teams=None):
    payload = {'uid': account(), 'authTypes': auth_types}
    if teams:
        payload['teams'] = teams
    return _call('POST', '/sub-config/v1/add', '添加订阅', json=payload)


def subscribe_teams(teams):
    """这些群收全部消息（没 @ 公用账号的也推过来）。"""
    teams = [int(x) for x in teams]
    for i in range(0, len(teams), TEAMS_PER_CALL):
        add_subscription([P2P, GROUP_AT, RECALL], teams[i:i + TEAMS_PER_CALL])


def subscriptions():
    return (_call('GET', '/sub-config/v1/show', '查订阅') or {}).get('list') or []


def set_push(on):
    return _call('GET', '/sub-config/v1/sub-status', '开关推送', params={'open': 'true' if on else 'false'})
