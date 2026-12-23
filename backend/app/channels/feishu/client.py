"""飞书机器人 REST 接口。"""
import json
import threading
import time
from email.message import Message
from pathlib import Path
from urllib.parse import quote

import httpx

from app.channels.feishu import usage
from app.config import settings

HINTS = {230002: '机器人不在群里', 230027: '缺少权限或未开对外共享', 230020: '发送太频繁',
         99991400: '发送太频繁', 230110: '消息已删除', 231203: '群开启了保密模式，不能获取消息',
         usage.EXHAUSTED: '飞书本月的接口调用额度用完了，要升级飞书套餐或等下月 1 号恢复'}
EXPIRED = {99991663, 99991664, 99991661, 99991668}


class FeishuError(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg
        self.hint = HINTS.get(code, msg)
        super().__init__(self.hint)


class FeishuClient:
    def __init__(self, app_id, app_secret, domain, transport=None):
        self.app_id, self.app_secret = app_id, app_secret
        self.http = httpx.Client(base_url=domain.rstrip('/'), transport=transport, timeout=30)
        self._token, self._expires = '', 0
        self._lock = threading.Lock()

    def token(self):
        with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            response = self.http.post('/open-apis/auth/v3/tenant_access_token/internal',
                                      json={'app_id': self.app_id, 'app_secret': self.app_secret})
            body = response.json() if 'application/json' in response.headers.get('content-type', '') else {}
            if body.get('code', 0):
                raise FeishuError(body['code'], body.get('msg', '获取令牌失败'))
            response.raise_for_status()
            self._token = body['tenant_access_token']
            self._expires = time.monotonic() + max(0, int(body.get('expire', 7200)) - 300)
            return self._token

    def _request(self, method, path, **kwargs):
        for attempt in range(2):
            token = self.token()
            response = self.http.request(method, path, headers={'Authorization': 'Bearer ' + token}, **kwargs)
            # 飞书的业务错误（机器人不在群里、令牌过期等）常常是 HTTP 400 带 JSON，先读错误码再看状态码，
            # 不然提示只剩一句「400 Bad Request」，令牌过期也不会自动重取。
            if 'application/json' in response.headers.get('content-type', ''):
                body = response.json()
                code = body.get('code', 0)
                if code in EXPIRED and not attempt:
                    with self._lock:
                        if self._token == token:
                            self._token = ''
                    continue
                if code:
                    if code == usage.EXHAUSTED:
                        usage.note_exhausted()
                    raise FeishuError(code, body.get('msg', '飞书接口错误'))
                response.raise_for_status()
                usage.record(self.app_id, method, path)
                return body
            response.raise_for_status()
            usage.record(self.app_id, method, path)
            return response
        raise FeishuError(-1, '令牌失效')

    def bot_info(self):
        body = self._request('GET', '/open-apis/bot/v3/info')
        return body.get('bot', body.get('data', {}))

    def get_chat(self, chat_id):
        return self._request('GET', f'/open-apis/im/v1/chats/{quote(chat_id, safe="")}').get('data', {})

    def _pages(self, path, params):
        while True:
            data = self._request('GET', path, params=params).get('data', {})
            yield from data.get('items', [])
            if not data.get('has_more') or not data.get('page_token'):
                break
            params = {**params, 'page_token': data['page_token']}

    def chat_members(self, chat_id):
        return {m.get('member_id') or m.get('open_id'): m.get('name', '') for m in self._pages(
            f'/open-apis/im/v1/chats/{quote(chat_id, safe="")}/members',
            {'member_id_type': 'open_id', 'page_size': 100}) if m.get('member_id') or m.get('open_id')}

    def list_messages(self, chat_id, start_time, end_time=None):
        params = {'container_id_type': 'chat', 'container_id': chat_id, 'start_time': str(int(start_time)),
                  'sort_type': 'ByCreateTimeAsc', 'page_size': 50}
        if end_time is not None:
            params['end_time'] = str(int(end_time))
        yield from self._pages('/open-apis/im/v1/messages', params)

    def send(self, chat_id, msg_type, content, uuid):
        data = self._request('POST', '/open-apis/im/v1/messages', params={'receive_id_type': 'chat_id'},
                             json={'receive_id': chat_id, 'msg_type': msg_type,
                                   'content': json.dumps(content, ensure_ascii=False), 'uuid': uuid})
        return data['data']['message_id']

    def reply(self, message_id, msg_type, content, uuid):
        """引用回复群里的一条消息（不开话题，群里显示成引用）。"""
        data = self._request('POST', f'/open-apis/im/v1/messages/{quote(message_id, safe="")}/reply',
                             json={'msg_type': msg_type, 'content': json.dumps(content, ensure_ascii=False),
                                   'reply_in_thread': False, 'uuid': uuid})
        return data['data']['message_id']

    def upload_image(self, data, filename):
        return self._request('POST', '/open-apis/im/v1/images', data={'image_type': 'message'},
                             files={'image': (filename, data)})['data']['image_key']

    def upload_file(self, data, filename):
        ext = Path(filename).suffix.lower().lstrip('.')
        kind = ext if ext in ('pdf', 'doc', 'xls', 'ppt', 'mp4', 'opus') else 'stream'
        return self._request('POST', '/open-apis/im/v1/files', data={'file_type': kind, 'file_name': filename},
                             files={'file': (filename, data)})['data']['file_key']

    def list_chats(self):
        """机器人所在的群（含外部群）。"""
        return list(self._pages('/open-apis/im/v1/chats', {'page_size': 100}))

    def tenant_key(self):
        """本企业的 tenant_key，用来分辨群里谁是自己人（轮询模式下没有事件头可看）。"""
        return ((self._request('GET', '/open-apis/tenant/v2/tenant/query').get('data') or {}).get('tenant') or {}).get('tenant_key')

    def recall(self, message_id):
        return self._request('DELETE', f'/open-apis/im/v1/messages/{quote(message_id, safe="")}')

    def edit(self, message_id, msg_type, content):
        """直接改机器人自己发的文字消息（飞书「编辑消息」），群里原消息就地改掉。
        飞书的限制：只能改文字和富文本、一条最多改 20 次、超过租户设的可编辑时间不能改。"""
        return self._request('PUT', f'/open-apis/im/v1/messages/{quote(message_id, safe="")}',
                             json={'msg_type': msg_type, 'content': json.dumps(content, ensure_ascii=False)})

    def download_resource(self, message_id, file_key, kind):
        response = self._request('GET', f'/open-apis/im/v1/messages/{quote(message_id, safe="")}/resources/{quote(file_key, safe="")}', params={'type': kind})
        if not isinstance(response, httpx.Response):
            raise FeishuError(-1, '下载内容不是文件')
        header = Message()
        header['content-disposition'] = response.headers.get('content-disposition', '')
        return response.content, header.get_filename()


_clients = {}
_clients_lock = threading.Lock()


def apps():
    """配置了的机器人应用 [(app_id, app_secret)]，第一个是主应用。"""
    pairs = [(settings.feishu_app_id, settings.feishu_app_secret),
             (settings.feishu_app_id_2, settings.feishu_app_secret_2),
             (settings.feishu_app_id_3, settings.feishu_app_secret_3)]
    return [(a.strip(), b.strip()) for a, b in pairs if a and a.strip() and b and b.strip()]


def primary_app():
    configured = apps()
    return configured[0][0] if configured else None


def listen_apps():
    """配了走长连接实时收事件的机器人（App ID 列表），空列表就是全部轮询。"""
    configured = [a for a, _ in apps()]
    chosen = [a.strip() for a in settings.feishu_listen_app.split(',') if a.strip()]
    if chosen:
        return [a for a in configured if a in chosen]
    return configured if settings.feishu_listen else []


def polled_apps():
    """要轮询群历史收消息的机器人：没走长连接的，和长连接断着、或从没收到过事件的（见 listener.live_apps）。"""
    from app.channels.feishu import listener
    live = set(listener.live_apps())
    return [a for a, _ in apps() if a not in live]


def get_client(app_id=None):
    """app_id 为空时给主应用；指定了但没配置的应用返回 None。"""
    configured = apps()
    if not configured:
        return None
    if app_id is None:
        app_id, secret = configured[0]
    else:
        secret = dict(configured).get(app_id)
        if secret is None:
            return None
    key = (app_id, secret, settings.feishu_domain)
    with _clients_lock:
        client = _clients.get(key)
        if client is None:
            client = _clients[key] = FeishuClient(*key)
        return client


def app_of_chat(chat_id):
    from app import db
    from app.models import FeishuChat
    with db.SessionLocal() as session:
        chat = session.get(FeishuChat, chat_id)
        return chat.app_id if chat else None


def client_for_chat(chat_id):
    """用这个群所属的机器人应用；还没登记过的群用主应用。"""
    return get_client(app_of_chat(chat_id))
