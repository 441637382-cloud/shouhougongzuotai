import threading
import time
from app.channels.feishu import client as clientmod


# 群名、成员名单缓存多久。群改名、有人进出群时飞书会推事件，缓存当场作废；这里只是兜底，不用频繁重查（每次都占接口额度）
CHAT_SECONDS = 3600
MEMBER_SECONDS = 1800
# 名单里没有的人（刚进群的、已退群的、机器人）：名单拉了不到一分钟不重查；为他重查过仍没有，一小时内不再为他查
NEW_MEMBER_SECONDS = 60
MISSING_SECONDS = 3600


class Directory:
    def __init__(self, client=None):
        self.client = client
        self.chats = {}
        self.member_cache = {}
        self.missing = {}  # (群, 人) -> 上次专门为他重查名单的时间
        self._lock = threading.RLock()

    def _client(self, chat_id):
        client = self.client or clientmod.client_for_chat(chat_id)
        if client is None:
            raise RuntimeError('飞书未配置')
        return client

    def invalidate(self, chat_id):
        with self._lock:
            self.chats.pop(chat_id, None)
            self.member_cache.pop(chat_id, None)
            self.missing = {k: at for k, at in self.missing.items() if k[0] != chat_id}

    def chat(self, chat_id):
        with self._lock:
            now = time.monotonic()
            entry = self.chats.get(chat_id)
            if not entry or now - entry[0] >= CHAT_SECONDS:
                data = self._client(chat_id).get_chat(chat_id)
                entry = (now, (data.get('name'), bool(data.get('external', False))))
                self.chats[chat_id] = entry
            return entry[1]

    def members(self, chat_id, member=None):
        with self._lock:
            now = time.monotonic()
            entry = self.member_cache.get(chat_id)
            unknown = bool(entry and member and member not in entry[1] and now - entry[0] >= NEW_MEMBER_SECONDS
                           and now - self.missing.get((chat_id, member), float('-inf')) >= MISSING_SECONDS)
            if unknown:
                self.missing[(chat_id, member)] = now
            if not entry or now - entry[0] >= MEMBER_SECONDS or unknown:
                entry = (now, self._client(chat_id).chat_members(chat_id))
                self.member_cache[chat_id] = entry
            return entry[1]


directory = Directory()
