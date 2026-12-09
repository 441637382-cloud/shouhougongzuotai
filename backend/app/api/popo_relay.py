"""泡泡回调：原样转给本机中转（中转验签，处理私聊和卡片按钮）；群里 @ 机器人的事件这里自己也解开记下（app/popo_feedback.py）。"""
import asyncio
import urllib.error
import urllib.request

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from app import popo_feedback
from app.config import settings

router = APIRouter()
MAX_BODY = 256 * 1024  # 合并转发及多图事件加密后可能较长


def forward(target, method, data, content_type):
    headers = {'Content-Type': content_type} if data is not None else {}
    outgoing = urllib.request.Request(target, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(outgoing, timeout=1.2) as reply:
            return Response(reply.read(65536), status_code=reply.status,
                            headers={'Content-Type': reply.headers.get('Content-Type', 'text/plain')})
    except urllib.error.HTTPError as error:
        return Response(error.read(4096), status_code=error.code,
                        headers={'Content-Type': error.headers.get('Content-Type', 'text/plain')})
    except Exception:
        return Response('relay unavailable', status_code=502, media_type='text/plain')


@router.api_route('/popo/autoloop-callback', methods=['GET', 'POST'])
async def callback(request: Request):
    relay = settings.ops_popo_relay_url.rstrip('/')
    data = await request.body() if request.method == 'POST' else None
    if data is not None and len(data) > MAX_BODY:
        raise HTTPException(413, '请求内容过长。')
    handled = data is not None and await asyncio.to_thread(popo_feedback.receive, dict(request.query_params), data)
    if not relay.startswith('http://'):
        if handled:
            return Response(popo_feedback.ack_body(), media_type='application/json')
        raise HTTPException(404, '未找到。')
    target = relay + '/popo/autoloop-callback'
    query = request.scope['query_string']
    if query:
        target += '?' + query.decode('latin-1')
    reply = await asyncio.to_thread(forward, target, request.method, data,
                                    request.headers.get('content-type', 'application/json'))
    if handled and reply.status_code >= 300:  # 中转没接住（没开、太长被拒）：事件已验过签，替它回执，免得泡泡一直重推
        return Response(popo_feedback.ack_body(), media_type='application/json')
    return reply


@router.api_route('/popo/channel-callback', methods=['GET', 'POST'])
async def channel_callback(request: Request):
    token = settings.popo_channel_event_token_file
    aes = settings.popo_channel_event_aes_file
    if not token or not aes:
        raise HTTPException(404, '未找到。')
    data = await request.body() if request.method == 'POST' else None
    if data is not None and len(data) > MAX_BODY:
        raise HTTPException(413, '请求内容过长。')
    decoded = await asyncio.to_thread(popo_feedback.decode_event, dict(request.query_params), data, token, aes)
    if decoded is None:
        raise HTTPException(404, '未找到。')
    try:
        from app.channels.popo import dispatch
        if isinstance(decoded[0], dict):
            dispatch.route(decoded[0], exclude_feedback=True)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("泡泡渠道分流失败")
    return Response(popo_feedback.ack_body(aes), media_type='application/json')
