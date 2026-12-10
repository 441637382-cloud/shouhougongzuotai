from app.channels.base import ChannelAdapter
from app.models import Channel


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
        from app import colleagues
        from app.channels.popo import client
        if sender == client.account():
            return False  # 同事登录公用账号，在泡泡里直接回的
        return sender not in colleagues.staff_emails()

    def sender_kind(self, message):
        return "corp" if self.is_customer(message) else "internal"
