"""只读探测：小帆刚加的好友（wm2A6sUgAAxJ5RkF…）单聊里名字显示成编号。只打印是否有名字、计数、时间、错误码，不打印名字。"""
from sqlalchemy import func, select

from app import colleagues
from app.channels.wecom import single
from app.channels.wecom.directory import API, GroupDirectory
from app.config import settings
from app.db import SessionLocal
from app.models import (Channel, ColleagueAccount, Conversation, Message, Suggestion, WecomContact, WecomFriend)

PFX = "wm2A6sUgAAxJ5RkF"
HINTS = colleagues.AUTO_NAME_HINTS

with SessionLocal() as s:
    gids = sorted(set(s.scalars(select(Message.group_id).where(
        Message.channel == Channel.WECOM, Message.group_id.like(f"single:%:{PFX}%")).distinct())))
    exts = {single.parse(g)[1] for g in gids} | set(s.scalars(select(WecomFriend.external_userid).where(
        WecomFriend.external_userid.like(f"{PFX}%")))) | set(s.scalars(select(Message.sender_id).where(
        Message.channel == Channel.WECOM, Message.sender_id.like(f"{PFX}%")).distinct()))
    print("匹配到的外部联系人个数", len(exts), "单聊个数", len(gids))
    for ext in exts:
        print("== 联系人", ext[:16] + "…", "长度", len(ext))
        c = s.get(WecomContact, ext)
        print("WecomContact 有记录", c is not None,
              *(("名字非空", bool(c.name), "名字带公司字样", any(h in (c.name or "") for h in HINTS), "type", c.type,
                 "updated_at", c.updated_at, "follow 里的号", sorted(c.follow or {}),
                 "各号备注非空", {k: bool((v or {}).get("remark")) for k, v in (c.follow or {}).items()}) if c else ()))
        for f in s.scalars(select(WecomFriend).where(WecomFriend.external_userid == ext)):
            print("好友名单", f.account_id, "名字非空", bool(f.name), "名字就是编号", f.name == ext,
                  "名字带公司字样", any(h in (f.name or "") for h in HINTS), "added_at", f.added_at,
                  "synced_at", f.synced_at, "定到客户", bool(f.customer), "群数", len(f.groups or []))
        for a in s.scalars(select(ColleagueAccount).where(ColleagueAccount.sender_id == ext)):
            print("同事名单", "is_colleague", a.is_colleague, "source", getattr(a, "source", None), "有名字", bool(a.name))
        names = [n for (n,) in s.execute(select(Message.sender_name).where(
            Message.channel == Channel.WECOM, Message.sender_id == ext, ~Message.group_id.like("single:%")).distinct())]
        print("在群里说过话：群数", s.scalar(select(func.count(func.distinct(Message.group_id))).where(
            Message.channel == Channel.WECOM, Message.sender_id == ext, ~Message.group_id.like("single:%"))),
            "群里认出的名字个数", len([n for n in names if n and n != ext]),
            "名字带公司字样", any(h in (n or "") for n in names for h in HINTS))
        resolved = (c and single.display_name(c, "PingTai-XiaoFan")) or None
        print("按现在的资料算出的名字非空", bool(resolved and resolved != ext),
              "按名字/名单算是同事", colleagues.is_colleague(Channel.WECOM, ext, resolved),
              "和工作台成员同名", bool(resolved) and resolved in colleagues.staff_names())
    for g in gids:
        ext = single.parse(g)[1]
        rows = s.execute(select(Message.sent_at, Message.sender_id == ext, Message.sender_name == ext,
                                Message.group_name == ext, Message.received_at).where(
            Message.channel == Channel.WECOM, Message.group_id == g).order_by(Message.sent_at)).all()
        print("== 单聊", g.split(":")[1], "消息数", len(rows))
        for at, from_him, sn_is_id, gn_is_id, recv in rows:
            print("  ", at, "收到", recv, "他发的", from_him, "发言人名字是编号", sn_is_id, "群名是编号", gn_is_id)
        for conv in s.scalars(select(Conversation).where(Conversation.channel == Channel.WECOM, Conversation.group_id == g)):
            print("  会话", "开着" if conv.ended_at is None else "已结束", "opened_at", conv.opened_at, "ended_at", conv.ended_at,
                  "处理人数", len(conv.handlers) if hasattr(conv, "handlers") else "?")
        print("  AI 建议条数", s.scalar(select(func.count()).select_from(Suggestion).join(
            Message, Message.id == Suggestion.message_id).where(Message.group_id == g)))
    s.rollback()

d = GroupDirectory(settings.wecom_corp_id, None, settings.wecom_contact_secret, contact_proxy=settings.wecom_contact_proxy)
for ext in exts:
    token = d._contact.get(d._contact_client)
    data = d._contact_client.get(f"{API}/externalcontact/get", params={"access_token": token, "external_userid": ext}).json()
    ec = data.get("external_contact") or {}
    fu = data.get("follow_user") or []
    print("现在查企业微信 externalcontact/get：errcode", data.get("errcode"), "errmsg", data.get("errmsg"),
          "有名字", bool(ec.get("name")), "名字带公司字样", any(h in (ec.get("name") or "") for h in HINTS),
          "type", ec.get("type"), "加他的号", sorted(f.get("userid") for f in fu),
          "各号加好友时间", {f.get("userid"): f.get("createtime") for f in fu},
          "各号备注非空", {f.get("userid"): bool(f.get("remark")) for f in fu})
