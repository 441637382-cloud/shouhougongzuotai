import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from app.config import settings

log = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='feishu-event')
_thread = None
_loop = None
_ws = {}  # app_id -> 长连接客户端
_stopping = False
# 每个走长连接的机器人各一条：connected 连着没有，last_error 最近的连接错误，last_event_at 后台启动后最近一次收到事件，
# proven 以前收到过事件（存在库里，重启后还算数），since 这次连上的时间，catch_up 刚连上、断开期间的消息还没补
_conns = {}
# poll_ok / poll_error 是最近一轮轮询的。
_state = {'bot_name': None, 'bot_open_id': None, 'tenant_key': None,
          'last_event_at': None, 'poll_ok': None, 'poll_error': None}
EVENTS = ('im.message.receive_v1', 'im.message.recalled_v1', 'im.chat.member.bot.added_v1',
          'im.chat.member.bot.deleted_v1', 'im.chat.updated_v1', 'im.chat.disbanded_v1',
          'im.chat.member.user.added_v1', 'im.chat.member.user.deleted_v1')


_bots = {}  # app_id -> {'open_id', 'name', 'error'}：主应用以外的机器人身份（主应用在 _state 里）


def bot(app_id=None):
    """机器人身份 {'open_id', 'name'}，按应用缓存，第一次用时向飞书查；查不到返回带 error 的 dict。"""
    from app.channels.feishu.client import apps, get_client
    configured = apps()
    if not configured:
        return {}
    primary = configured[0][0]
    app_id = app_id or primary
    if app_id == primary and _state.get('bot_open_id'):
        return {'open_id': _state['bot_open_id'], 'name': _state['bot_name'], 'error': None}
    cached = _bots.get(app_id)
    if cached and cached.get('open_id'):
        return cached
    client = get_client(app_id)
    if client is None:
        return {}
    try:
        data = client.bot_info()
        info = {'open_id': data.get('open_id'), 'name': data.get('app_name'), 'error': None}
    except Exception as exc:
        info = {'open_id': None, 'name': None, 'error': str(exc)}
    _bots[app_id] = info
    if app_id == primary and info['open_id']:
        _state['bot_open_id'], _state['bot_name'] = info['open_id'], info['name']
    return info


def bot_name(app_id=None):
    """只看缓存，不联网（列表接口里每条都要用）。"""
    from app.channels.feishu.client import apps
    configured = apps()
    if not configured:
        return None
    if (app_id or configured[0][0]) == configured[0][0]:
        return _state.get('bot_name')
    return (_bots.get(app_id) or {}).get('name')


def live_apps():
    """长连接连着、并且真收到过事件的机器人：它们的群平时不用轮询。
    从没收到过事件的照旧轮询：飞书后台没改成长连接、或改了没发版时，连接照样连得上，却一个事件都收不到。
    收到过就记在库里：不然每次重启后，夜里没人说话的机器人会一直轮询到有人说话为止，白占接口额度。
    以后又收不到了（后台被改回去），定时补漏会发现漏了消息，见 distrust。"""
    from app.channels.feishu.client import listen_apps
    return [a for a in listen_apps() if (c := _conns.get(a) or {}).get('connected') and (c.get('last_event_at') or c.get('proven'))]


def _proven_key(app_id):
    return 'feishu_live_' + app_id


def trust(session, app_id):
    """长连接推来了消息：记下这个机器人的实时接收是通的。"""
    conn = _conns.get(app_id)
    if conn is None or conn.get('proven'):
        return
    from app.models import SyncCursor
    session.merge(SyncCursor(key=_proven_key(app_id), value='1'))
    session.commit()
    conn['proven'] = True


def distrust(session, app_id):
    """连着的时候有消息没推过来：改回轮询，直到再收到事件。"""
    from app.models import SyncCursor
    session.merge(SyncCursor(key=_proven_key(app_id), value='0'))
    session.commit()
    if app_id in _conns:
        _conns[app_id].update(proven=False, last_event_at=None)


def _connected(conn):
    conn.update(connected=True, last_error=None, since=datetime.now(timezone.utc), catch_up=True)


def status():
    """给页面看的状态，只读缓存。connected：走长连接的机器人都连着，且最近一轮轮询成功（有轮询的机器人时）。"""
    from app.channels.feishu.client import apps, listen_apps
    configured = apps()
    listen = set(listen_apps())
    bots = []
    for index, (app_id, _) in enumerate(configured):
        info = ({'open_id': _state.get('bot_open_id'), 'name': _state.get('bot_name'), 'error': None}
                if index == 0 and _state.get('bot_open_id') else _bots.get(app_id) or {})
        conn = (_conns.get(app_id) or {}) if app_id in listen else {}
        bots.append({'app_id': app_id, 'name': info.get('name'), 'ready': bool(info.get('open_id')), 'error': info.get('error'),
                     'mode': 'listen' if app_id in listen else 'poll',
                     'connected': bool(conn.get('connected')) if app_id in listen else None,
                     'listen_error': conn.get('last_error'), 'last_event_at': conn.get('last_event_at')})
    names = '、'.join(b['name'] for b in bots if b['name']) or None
    live = [b for b in bots if b['mode'] == 'listen']
    polled = [b for b in bots if b['mode'] == 'poll']
    connected = bool(configured) and all(b['connected'] for b in live) and (bool(_state['poll_ok']) if polled else True)
    ready = connected and all(b['ready'] for b in bots)
    detail = (next((f"{b['name'] or b['app_id']}：{b['listen_error']}" for b in live if b['listen_error']), None)
              or _state['poll_error']
              or next((f"{b['name'] or b['app_id']}：{b['error']}" for b in bots if b['error']), None))
    mode = 'poll' if not live else 'listen' if not polled else 'mixed'
    if mode == 'poll':
        note = '和七鱼并行：每分钟读一次群消息'
    elif mode == 'listen':
        note = '实时收消息'
    else:
        note = (f"{'、'.join(b['name'] or b['app_id'] for b in live)}实时收消息；"
                f"{'、'.join(b['name'] or b['app_id'] for b in polled)}和七鱼并行，每分钟读一次")
    return {**_state, 'connected': connected, 'enabled': bool(configured), 'mode': mode, 'mode_note': note,
            'bots': bots, 'bot_names': names, 'ready': ready, 'detail': detail}


def _process(kind, event, app_id):
    try:
        from app.channels.feishu.sync import handle_event
        handle_event(kind, event, app_id)
    except Exception:
        log.exception('处理飞书事件失败 type=%s', kind)


def _dispatch(kind, obj, app_id):
    header = obj.header
    safe_header = {key: value for key, value in vars(header).items() if key != 'token'} if header else {}
    event = {'header': safe_header, 'event': obj.event}
    _state['tenant_key'] = safe_header.get('tenant_key') or _state['tenant_key']
    _state['last_event_at'] = datetime.now(timezone.utc)
    (_conns.get(app_id) or {})['last_event_at'] = _state['last_event_at']
    _executor.submit(_process, kind, event, app_id)


def _run(pairs):
    """走长连接的机器人共用这一个线程、一个事件循环。飞书 SDK 的长连接都挂在它模块里那一个事件循环上，
    它的 start() 会一直占着线程，所以不用 start()，照它的做法把每个机器人的连接都挂到这个循环上。"""
    global _loop
    try:
        import lark_oapi.ws.client as wsc
        _loop = asyncio.new_event_loop()
        wsc.loop = _loop
        asyncio.set_event_loop(_loop)
        for app_id, _ in pairs:
            bot(app_id)
        for app_id, app_secret in pairs:
            _loop.create_task(_open(app_id, app_secret))
        _loop.run_forever()
    except Exception as exc:
        if not _stopping:
            for app_id, _ in pairs:
                _conns[app_id].update(connected=False, last_error=str(exc))
            log.warning('飞书长连接启动失败: %s', exc)


async def _open(app_id, app_secret):
    """一个机器人的长连接，照 SDK 的 Client.start()：先连一次，连不上按它的规则重连，再开心跳。"""
    import lark_oapi as lark
    from lark_oapi.ws.exception import ClientException
    conn = _conns[app_id]
    builder = lark.EventDispatcherHandler.builder('', '')
    for kind in EVENTS:
        builder.register_p2_customized_event(kind, lambda obj, k=kind: _dispatch(k, obj, app_id))
    ws = _ws[app_id] = lark.ws.Client(app_id, app_secret, event_handler=builder.build(),
                                      domain=settings.feishu_domain, auto_reconnect=True)
    ws.on_reconnecting = lambda: conn.update(connected=False)
    ws.on_reconnected = lambda: _connected(conn)
    # SDK 首次连接没有回调，包装连接方法以准确记录首次成功。
    connect = ws._connect
    async def connected():
        await connect()
        if ws._conn is not None:
            _connected(conn)
    ws._connect = connected
    try:
        await ws._connect()
    except ClientException as exc:  # 凭据不对、连接数超了：SDK 也是直接放弃，不重连
        conn.update(connected=False, last_error=str(exc))
        log.warning('飞书长连接连不上 app=%s: %s', app_id, exc)
        return
    except Exception as exc:
        conn.update(connected=False, last_error=str(exc))
        log.warning('飞书长连接连不上，重连 app=%s: %s', app_id, exc)
        await ws._disconnect()
        try:
            await ws._reconnect()
        except Exception as again:
            if not _stopping:
                conn.update(connected=False, last_error=str(again))
                log.warning('飞书长连接重连失败 app=%s: %s', app_id, again)
            return
    _loop.create_task(ws._ping_loop())


def _pushed_lately(session, app_id):
    """还没有记录时（刚升级上来）看最近收的消息：推送来的带事件编号，轮询来的没有。"""
    from sqlalchemy import select
    from app.models import Channel, FeishuChat, Message
    raws = session.scalars(select(Message.raw).join(FeishuChat, FeishuChat.chat_id == Message.group_id).where(
        Message.channel == Channel.FEISHU, FeishuChat.app_id == app_id).order_by(Message.sent_at.desc()).limit(200))
    return any(((raw or {}).get('header') or {}).get('event_id') for raw in raws)


def _was_proven(app_id):
    from app import db
    from app.models import SyncCursor
    try:
        with db.SessionLocal() as session:
            row = session.get(SyncCursor, _proven_key(app_id))
            return row.value == '1' if row is not None else _pushed_lately(session, app_id)
    except Exception:
        log.warning('读不到飞书实时接收的记录，先按轮询处理 app=%s', app_id, exc_info=True)
        return False


def start():
    """给 listen_apps() 里的机器人开长连接（共用一个线程）；其余机器人由 main 里的轮询收消息。"""
    global _thread, _stopping
    from app.channels.feishu.client import apps, listen_apps
    live = listen_apps()
    if not live or (_thread and _thread.is_alive()):
        return
    secrets = dict(apps())
    _stopping = False
    _conns.clear()
    for app_id in live:
        _conns[app_id] = {'connected': False, 'last_error': None, 'last_event_at': None, 'proven': _was_proven(app_id)}
    _thread = threading.Thread(target=_run, args=([(a, secrets[a]) for a in live],), name='feishu-listener', daemon=True)
    _thread.start()


def stop():
    global _stopping
    _stopping = True
    for conn in _conns.values():
        conn['connected'] = False
    if _loop and _loop.is_running() and _ws:
        clients = list(_ws.values())
        for ws in clients:
            ws._auto_reconnect = False
        async def disconnect():
            try:
                for ws in clients:
                    try:
                        await ws._disconnect()
                    except Exception:
                        pass
            finally:
                _loop.stop()
        asyncio.run_coroutine_threadsafe(disconnect(), _loop)
