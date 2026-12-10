"""泡泡渠道接口。网络错误不重发，平台锁号必须人工处理。"""
import hashlib
import json
import threading
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from app import popo
from app.config import settings


class PopoLocked(popo.PopoError):
    """65337：平台锁号，不能自动重试。"""


_lock = threading.Lock()
_token = None


def _access_token(fresh=False):
    global _token
    if not settings.popo_channel_robot_file and not settings.popo_channel_app_id:
        return popo._access_token(fresh=fresh)
    path = settings.popo_channel_robot_file or settings.popo_robot_file
    app_id = settings.popo_channel_app_id or settings.popo_robot_app_id
    with _lock:
        if _token and not fresh and _token[0] == (path, app_id) and _token[2] > time.time():
            return _token[1]
        try:
            with open(path, encoding='utf-8') as f:
                robot = json.load(f)
        except (OSError, ValueError):
            raise popo.PopoError('读不到泡泡机器人凭据') from None
        data = popo._post('/token', {'appKey': robot.get('appKey'), 'appSecret': robot.get('appSecret')})
        value = data.get('accessToken')
        if not isinstance(value, str):
            raise popo.PopoError('泡泡机器人令牌无效')
        claims = popo._claims(value)
        if app_id and str(claims.get('appId')) != app_id:
            raise popo.PopoError('泡泡机器人身份不匹配，检查凭据文件')
        exp = claims.get('exp')
        until = exp - 120 if isinstance(exp, (int, float)) else time.time() + 1800
        _token = ((path, app_id), value, min(until, time.time() + 3600))
        return value


def _raise_safe(exc):
    if exc.code == 65337:
        raise PopoLocked('泡泡机器人已被平台锁定，请人工解封', code=65337) from None
    # 平台错误文字可能回显敏感内容，只向调用方暴露错误码。
    raise popo.PopoError(f'泡泡接口返回错误（errcode={exc.code}）', code=exc.code) from None


def _request(call):
    try:
        return call(_access_token())
    except popo.PopoUnreachable:
        raise
    except popo.PopoError as exc:
        if exc.code not in (-1, 42001):
            _raise_safe(exc)
    try:
        return call(_access_token(fresh=True))
    except popo.PopoUnreachable:
        raise
    except popo.PopoError as exc:
        _raise_safe(exc)


def _post(endpoint, payload):
    return _request(lambda token: popo._post(endpoint, payload, token))


def send(receiver, msg_type, message, reply_ids=None):
    payload = {'receiver': receiver, 'msgType': msg_type, 'message': message}
    if reply_ids:
        payload['replyMsgIds'] = reply_ids
    return (_post('/im/send-msg', payload).get('msgInfo') or {}).get(receiver)


def upload(data, filename):
    info = _post('/im/file', {'fileName': filename, 'fileType': Path(filename).suffix.lstrip('.').lower(),
                              'fileMd5': hashlib.md5(data).hexdigest()})
    url, key = info.get('uploadUrl'), info.get('fileKey')
    if not url or not key:
        raise popo.PopoError('泡泡文件预注册返回无效')

    def transfer(token):
        try:
            response = httpx.post(url, files={'file': (filename, data, 'application/octet-stream')},
                                  headers={'Open-Access-Token': token}, timeout=30, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise popo.PopoUnreachable(f'泡泡上传失败（{type(exc).__name__}）') from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = body.get('errcode') if isinstance(body, dict) else None
        if response.status_code != 200 or code != 0:
            raise popo.PopoError(f'泡泡上传失败（HTTP {response.status_code}，errcode={code}）', code=code)
        return key
    return _request(transfer)


def recall(msg_id, session_id, session_type):
    return _post(f'/im/{quote(str(msg_id), safe="")}/recall', {'sessionId': session_id, 'sessionType': session_type})


def sticker(msg_id, session_id, sticker_id, op):
    return _post('/im/sticker-quick-reply', {'msgId': msg_id, 'sessionId': session_id,
                                              'stickerId': sticker_id, 'opType': op})


def _get(endpoint, what, params=None):
    def get(token):
        try:
            response = httpx.get(settings.popo_base_url.rstrip('/') + endpoint, params=params,
                                 headers={'Open-Access-Token': token}, timeout=15, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise popo.PopoUnreachable(f'泡泡{what}查询失败（{type(exc).__name__}）') from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = body.get('errcode') if isinstance(body, dict) else None
        if response.status_code != 200 or code != 0:
            raise popo.PopoError(f'泡泡{what}查询失败（HTTP {response.status_code}，errcode={code}）', code=code)
        return body.get('data') or {}
    return _request(get)


def file_download_url(file_id):
    url = _get(f'/im/file/{quote(str(file_id), safe="")}/download', '文件').get('downloadUrl')
    if not url:
        raise popo.PopoError('泡泡未返回文件下载地址')
    return url


def group_name(group_id):
    return str(_get(f'/team/{quote(str(group_id), safe="")}/info', '群信息').get('name') or '').strip()


def group_members(group_id):
    """群成员的邮箱和姓名。"""
    out, seen = {}, 0
    for page in range(1, 51):
        data = _get(f'/team/{quote(str(group_id), safe="")}/members', '群成员', {'page': page, 'limit': 100})
        records = data.get('records') or []
        seen += len(records)
        for item in records:
            uid, name = str(item.get('uid') or '').strip().lower(), str(item.get('name') or '').strip()
            if uid and name:
                out[uid] = name
        if not records or seen >= int(data.get('total') or 0):
            break
    return out
