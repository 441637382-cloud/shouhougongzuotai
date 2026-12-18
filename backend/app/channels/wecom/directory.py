"""查询企业微信群名称、是否外部群、群成员的名字。结果在进程内缓存。"""

import logging
import threading
import time
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

API = "https://qyapi.weixin.qq.com/cgi-bin"
MEMBER_RECHECK = 600  # 发消息的人不在缓存的成员名单里（刚进群）时，同一个群最多每 10 分钟重查一次
# 发送前要查的号不在缓存的名单里时，名单超过这么多秒就重查：号可能是刚拉进群的（12-03 新群被误判成不在群里）
MEMBER_REFRESH = 60
# 两个接口都说群 id 无效（如联调假数据、已解散的群）：重试也查不到，按查询成功一样缓存 1 天，免得每 10 分钟报一次错。
# 客户自己（个人微信）建的群也一样：客户群接口说「不是外部群」（90501），内部群接口说「只支持内部群」（301059），
# 群名、成员名单都拿不到（12-08 只有平台-小帆在的两个「未命名」群）
INVALID_ID_ERRCODES = {"externalcontact/groupchat/get": {40050, 90501}, "msgaudit/groupchat/get": {301039, 301059}}


@dataclass
class GroupInfo:
    name: str | None
    is_external: bool | None  # None 表示查不到，由调用方按发送人推断
    # 成员 userid → 群里显示的名字（群昵称优先）。只有外部客户群查得到，内部群接口不给名字
    members: dict[str, str] = field(default_factory=dict)
    member_ids: set[str] = field(default_factory=set)
    # 两个接口都明确说查不到这个群（客户自己建的群、群主不在客户联系范围里等）：成员名单这里拿不到，不是没查成
    missing: bool = False


class _TokenCache:
    def __init__(self, corp_id: str, secret: str):
        self.corp_id, self.secret = corp_id, secret
        self._token, self._expires = "", 0.0
        self._lock = threading.Lock()

    def get(self, client: httpx.Client) -> str:
        with self._lock:
            if time.time() < self._expires - 60:
                return self._token
            r = client.get(f"{API}/gettoken", params={"corpid": self.corp_id, "corpsecret": self.secret})
            data = r.json()
            if data.get("errcode"):
                raise RuntimeError(f"gettoken 失败：{data.get('errcode')} {data.get('errmsg')}")
            self._token, self._expires = data["access_token"], time.time() + data.get("expires_in", 7200)
            return self._token


class GroupDirectory:
    def __init__(self, corp_id: str, archive_secret: str, contact_secret: str = "",
                 client: httpx.Client | None = None, contact_proxy: str = "",
                 contact_client: httpx.Client | None = None):
        self._client = client or httpx.Client(timeout=10)
        # 客户联系接口可以单独走代理（经有可信 IP 的服务器出网）；会话存档接口仍然直连
        self._contact_client = contact_client or (
            httpx.Client(timeout=10, proxy=contact_proxy) if contact_proxy else self._client)
        self._archive = _TokenCache(corp_id, archive_secret) if archive_secret else None
        self._contact = _TokenCache(corp_id, contact_secret) if contact_secret else None
        self._contacts: dict[str, tuple[dict | None, float]] = {}
        self._cache: dict[str, tuple[GroupInfo, float, float]] = {}  # 群 → (信息, 过期时间, 查询时间)

    def lookup(self, room_id: str, member: str | None = None, max_age: float | None = None) -> GroupInfo:
        """member：发这条消息的人。缓存的成员名单里没有他（刚进群）时重查一次成员名单。
        max_age：缓存超过这么多秒就重查（工作台 @ 人时要新一些的名单）。"""
        from app.channels.wecom import single
        ids = single.parse(room_id)
        if ids:
            data = self.contact(ids[1])
            name = single.display_name(data, ids[0]) if data else None
            return GroupInfo(name, True, {ids[1]: name} if name else {}, set(ids))
        now = time.time()
        cached = self._cache.get(room_id)
        if cached:
            info, expires, fetched = cached
            new_member = bool(member and info.members and member not in info.members)
            stale = max_age is not None and now - fetched >= max_age
            if now < expires and not (new_member and now - fetched >= MEMBER_RECHECK) and not stale:
                return info
        invalid: list[str] = []
        info = self._lookup_external(room_id, invalid) or self._lookup_internal(room_id, invalid)
        # 查询成功缓存 1 天（群名、成员可能变）；失败只缓存 10 分钟，之后重试，期间沿用上次查到的。
        # 两个接口都明确说群 id 无效的，重试没用，也缓存 1 天
        ttl = 86400 if info or len(invalid) == 2 else 600
        info = info or (cached[0] if cached else GroupInfo(None, None, missing=len(invalid) == 2))
        self._cache[room_id] = (info, now + ttl, now)
        return info

    def forget_contact(self, external_userid: str) -> None:
        """忘掉这个人上次没查到的结果，下次 contact 马上再查（刚加的好友过几秒就查得到了）。"""
        cached = self._contacts.get(external_userid)
        if cached and cached[0] is None:
            del self._contacts[external_userid]

    def contact(self, external_userid: str) -> dict | None:
        now = time.time()
        cached = self._contacts.get(external_userid)
        if cached and now < cached[1]:
            return cached[0]
        data = None
        if self._contact:
            try:
                token = self._contact.get(self._contact_client)
                data = self._contact_client.get(f"{API}/externalcontact/get", params={
                    "access_token": token, "external_userid": external_userid}).json()
                if data.get("errcode") or not data.get("external_contact"):
                    # 刚加的好友第一句进来时常查不到（企业微信那边还没认他是好友），10 分钟后再查；好友名单同步时会补名字
                    log.warning("查询外部联系人没查到 %s…: %s %s", external_userid[:8], data.get("errcode"), data.get("errmsg"))
                    data = None
            except Exception:
                log.warning("查询外部联系人失败", exc_info=True)
        self._contacts[external_userid] = (data, now + (86400 if data else 600))
        return data

    def friends(self, userid: str, max_pages: int = 100) -> list[dict] | None:
        """这个员工号（如数帆小易）的全部企业微信好友（外部联系人），每个带 external_contact 和这个号的 follow_info。
        一页 100 个，按 next_cursor 翻完。没配客户联系 Secret、或任一页查失败返回 None（调用方别当成「没有好友」）。"""
        if not self._contact:
            return None
        result: list[dict] = []
        cursor = ""
        for _ in range(max_pages):
            data = self._post(self._contact, "externalcontact/batch/get_by_user",
                              {"userid_list": [userid], "cursor": cursor, "limit": 100}, self._contact_client)
            if data is None:
                return None
            result += [item for item in data.get("external_contact_list") or []
                       if (item.get("external_contact") or {}).get("external_userid")]
            cursor = data.get("next_cursor") or ""
            if not cursor:
                return result
        log.warning("%s 的企业微信好友超过 %d 页，没有拉完", userid, max_pages)
        return None

    def members(self, room_id: str) -> dict[str, str]:
        """群成员 userid → 群里显示的名字。缓存超过 10 分钟就重查，刚进群的人也能 @ 到。"""
        return self.lookup(room_id, max_age=MEMBER_RECHECK).members

    def cached_member_ids(self, room_id: str) -> set[str]:
        """只看缓存里的成员名单，不管多旧都不去企业微信重查；没查过就是空的。给打开群、刷新聊天记录这种
        只为显示的地方用（12-07 打开群时现查名单，每次多等 0.3–1 秒）。"""
        cached = self._cache.get(room_id)
        return set(cached[0].member_ids) if cached and cached[0].member_ids else set()

    def roster(self, room_id: str, max_age: float | None = None) -> set[str] | None:
        """群成员 id；接口明确查不到这个群时返回 None，没查成（网络、权限等出错）返回空集合。"""
        info = self.lookup(room_id, max_age=max_age)
        return None if info.missing and not info.member_ids else set(info.member_ids)

    def member_ids(self, room_id: str, fresh: bool = False, max_age: float | None = None) -> set[str]:
        """fresh：要查的人不在缓存的名单里时用，名单超过 1 分钟就重查一次。max_age：调用方自己定多久重查。"""
        age = max_age if max_age is not None else (MEMBER_REFRESH if fresh else MEMBER_RECHECK)
        return self.lookup(room_id, max_age=age).member_ids

    def _post(self, tokens: _TokenCache, path: str, body: dict, client: httpx.Client | None = None,
              invalid: list[str] | None = None) -> dict | None:
        client = client or self._client
        try:
            token = tokens.get(client)
            data = client.post(f"{API}/{path}", params={"access_token": token}, json=body).json()
        except Exception as exc:  # noqa: BLE001  查群名失败不影响消息入库
            log.warning("查询群信息失败 %s: %s", path, exc)
            return None
        if data.get("errcode"):
            log.warning("查询群信息失败 %s: %s %s", path, data.get("errcode"), data.get("errmsg"))
            if invalid is not None and data.get("errcode") in INVALID_ID_ERRCODES.get(path, ()):
                invalid.append(path)
            return None
        return data

    def _lookup_external(self, room_id: str, invalid: list[str] | None = None) -> GroupInfo | None:
        """外部客户群：需要「客户联系」Secret。need_name=1 时成员名单带每个人的名字。"""
        if not self._contact:
            return None
        data = self._post(self._contact, "externalcontact/groupchat/get", {"chat_id": room_id, "need_name": 1},
                          self._contact_client, invalid)
        if not data:
            return None
        chat = data.get("group_chat", {})
        members = {}
        for m in chat.get("member_list", []):
            # 群昵称（如「国投证券_朱燕军」）比微信名更好认，和企业微信群里显示的一致
            name = (m.get("group_nickname") or m.get("name") or "").strip()
            if m.get("userid") and name:
                members[m["userid"]] = name[:128]
        return GroupInfo(chat.get("name") or None, True, members,
                         {m["userid"] for m in chat.get("member_list", []) if m.get("userid")})

    def _lookup_internal(self, room_id: str, invalid: list[str] | None = None) -> GroupInfo | None:
        """内部群：用会话存档 Secret 查询。"""
        if not self._archive:
            return None
        data = self._post(self._archive, "msgaudit/groupchat/get", {"roomid": room_id}, invalid=invalid)
        if data:
            return GroupInfo(data.get("roomname") or None, False, member_ids={
                m["memberid"] for m in data.get("members", []) if m.get("memberid")})
        return None
