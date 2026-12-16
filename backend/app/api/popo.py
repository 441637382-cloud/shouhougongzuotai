"""泡泡群管理。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app import auth, routing
from app.config import settings
from app.db import get_session
from app.models import Channel, GroupName, Message, PopoGroup

router = APIRouter(prefix='/api/popo', dependencies=[Depends(auth.require_admin)])


def row(session, group):
    count, last = session.execute(select(func.count(Message.id), func.max(Message.sent_at)).where(
        Message.channel == Channel.POPO, Message.group_id == group.group_id)).one()
    owner = routing.owner_of(session, Channel.POPO, group.group_id)
    name = session.get(GroupName, (Channel.POPO, group.group_id))
    allowed = {x.strip() for x in settings.popo_send_allow_groups.split(',') if x.strip()}
    return dict(group_id=group.group_id, name=name.name if name else None, receiving=group.receiving,
                all_messages=group.all_messages,
                test_send=not allowed or group.group_id in allowed, message_count=count, last_message_at=last,
                first_seen_at=group.first_seen_at, last_error=group.last_error,
                owner={'id': str(owner.id), 'name': owner.name} if owner else None)


@router.get('/chats')
def chats(session: Session = Depends(get_session)):
    groups = [row(session, g) for g in session.scalars(select(PopoGroup))]
    groups.sort(key=lambda g: g['last_message_at'].timestamp() if g['last_message_at'] else 0, reverse=True)
    count, last = session.execute(select(func.count(func.distinct(Message.group_id)), func.max(Message.sent_at)).where(
        Message.channel == Channel.POPO, Message.group_id.startswith('p2p:'))).one()
    return {'groups': groups, 'p2p': {'count': count, 'last_message_at': last}}


class ReceiveIn(BaseModel):
    receiving: bool


@router.patch('/chats/{group_id}')
def patch_chat(group_id: str, body: ReceiveIn, session: Session = Depends(get_session)):
    group = session.get(PopoGroup, group_id)
    if not group:
        raise HTTPException(404, '泡泡群不存在')
    group.receiving = body.receiving
    session.commit()
    return row(session, group)
