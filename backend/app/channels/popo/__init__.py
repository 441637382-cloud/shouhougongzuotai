from sqlalchemy import func, select

from app.channels.base import ChannelAdapter
from app.models import Channel, Staff


class PopoAdapter(ChannelAdapter):
    channel = Channel.POPO

    async def parse(self, request):
        raise NotImplementedError("泡泡事件由回调入口接收")

    def is_customer(self, message):
        sender = (message.sender_id or "").strip().lower()
        if (message.raw or {}).get("source") == "workbench" or sender == "popo-bot" or sender.endswith("@app.robot.popo.com"):
            return False
        if not sender:
            return True
        from app import db
        with db.SessionLocal() as session:
            return session.scalar(select(Staff.id).where(func.lower(Staff.email) == sender)) is None

    def sender_kind(self, message):
        return "corp" if self.is_customer(message) else "internal"
