"""只读探测：「还没聊过的微信好友」能对上几个群、几家客户。只打印数量，不打印任何名字。"""
import re
from collections import Counter

from sqlalchemy import and_, func, select

from app import colleagues
from app.channels.wecom import friends, single
from app.db import SessionLocal
from app.models import Channel, CustomerGroupLink, CustomerProfile, Message, WecomFriend

SEP = re.compile(r"[-_—\s（(·/|]")


def norm(v):
    return re.sub(r"\s+", "", v or "").replace("（", "(").replace("）", ")")


with SessionLocal() as s:
    chatted = {g for (g,) in s.execute(select(Message.group_id).where(
        Message.channel == Channel.WECOM, Message.group_id.like("single:%")).distinct())}
    rows = friends.choices(s, "", chatted)
    exts = {r.external_userid for r in rows}
    print("可发起好友", len(rows), "不同的人", len(exts))

    last = (select(Message.group_id, func.max(Message.sent_at).label("at"))
            .where(Message.channel == Channel.WECOM).group_by(Message.group_id).subquery())
    latest = s.execute(select(Message.group_id, Message.sender_id, Message.raw, Message.is_external_group)
                       .join(last, and_(Message.group_id == last.c.group_id, Message.sent_at == last.c.at))
                       .where(Message.channel == Channel.WECOM)).all()
    members, no_tolist, ext_groups = {}, set(), set()
    for gid, sender, raw, external in latest:
        if gid.startswith("single:"):
            continue
        if external:
            ext_groups.add(gid)
        tl = raw.get("tolist") if isinstance(raw, dict) else None
        if isinstance(tl, list) and tl:
            members.setdefault(gid, set()).update(x for x in tl if isinstance(x, str))
            members[gid].add(sender)
        else:
            no_tolist.add(gid)
    for gid in list(no_tolist):
        for sender, raw in s.execute(select(Message.sender_id, Message.raw).where(
                Message.channel == Channel.WECOM, Message.group_id == gid).order_by(Message.sent_at.desc()).limit(5)):
            tl = raw.get("tolist") if isinstance(raw, dict) else None
            if isinstance(tl, list) and tl:
                members[gid] = set(x for x in tl if isinstance(x, str)) | {sender}
                no_tolist.discard(gid)
                break
    print("企业微信群", len({g for g, *_ in latest if not g.startswith('single:')}), "其中外部群", len(ext_groups),
          "最近 5 条都没收件人名单的群", len(no_tolist))

    by_member = {}
    for gid, ids in members.items():
        for x in ids & exts:
            by_member.setdefault(x, set()).add(gid)
    by_sender = {}
    for gid, sender in s.execute(select(Message.group_id, Message.sender_id).where(
            Message.channel == Channel.WECOM, Message.sender_id.in_(exts)).distinct()):
        if not gid.startswith("single:"):
            by_sender.setdefault(sender, set()).add(gid)
    in_groups = {x: by_member.get(x, set()) | by_sender.get(x, set()) for x in exts}
    print("在群成员名单里的人", len(by_member), "在群里说过话的人", len(by_sender),
          "合起来能对上至少一个群的人", sum(1 for v in in_groups.values() if v))
    print("每人所在群数分布", sorted(Counter(min(len(v), 6) for v in in_groups.values()).items()))

    links = {g: c for g, c in s.execute(select(CustomerGroupLink.group_id, CustomerGroupLink.customer).where(
        CustomerGroupLink.channel == Channel.WECOM, CustomerGroupLink.customer.is_not(None)))}
    profiles = list(s.scalars(select(CustomerProfile)))
    names = {p.name for p in profiles}
    print("客户档案", len(profiles), "对上客户的企业微信群", sum(1 for g in links if not g.startswith('single:')))

    def corp_match(companies):
        out = set()
        companies = [norm(c) for c in companies if c]
        for p in profiles:
            short = norm(p.name)
            signed = [norm(c) for c in p.companies or [] if c]
            if any(c == short or (len(short) >= 2 and short in c) or
                   any(c == x or (len(x) >= 4 and (x in c or c in x)) for x in signed) for c in companies):
                out.add(p.name)
        return out

    stats = Counter()
    norm_names = sorted(((norm(p.name), p.name) for p in profiles if len(norm(p.name)) >= 2), key=lambda t: -len(t[0]))
    for r in rows:
        x = r.external_userid
        g = {links[gid] for gid in in_groups[x] if gid in links} & names
        corp = corp_match([r.corp_name])
        first = norm(SEP.split(r.name or "", maxsplit=1)[0])
        rem_exact = {p for n, p in norm_names if n == first}
        rem_start = next(({p} for n, p in norm_names if norm(r.name).startswith(n)), set())
        rem_in = {p for n, p in norm_names if len(n) >= 3 and n in norm(r.name)}
        stats["有公司名"] += bool(r.corp_name)
        stats["按群对上 1 家"] += len(g) == 1
        stats["按群对上多家"] += len(g) > 1
        stats["按公司名对上 1 家"] += len(corp) == 1
        stats["按公司名对上多家"] += len(corp) > 1
        stats["备注开头一截=客户简称"] += len(rem_exact) == 1
        stats["备注以客户简称开头"] += len(rem_start) == 1
        stats["备注里含客户简称(>=3字)"] += len(rem_in) >= 1
        stats["备注带分隔符"] += bool(SEP.search(r.name or ""))
        # 现有单聊规则：公司名优先，其次群，再次备注开头一截
        if corp:
            cand = corp if not (len(corp) > 1 and len(corp & g) == 1) else corp & g
        elif g:
            cand = g if not (len(g) > 1 and len(g & rem_exact) == 1) else g & rem_exact
        else:
            cand = rem_exact
        stats["现有规则定到 1 家"] += len(cand) == 1
        stats["现有规则多家候选"] += len(cand) > 1
        # 加上「备注以客户简称开头」兜底
        cand2 = cand or rem_start
        stats["加备注开头兜底定到 1 家"] += len(cand2) == 1
        stats["什么都对不上"] += not cand2 and not in_groups[x]
        stats["有群但没客户"] += not cand2 and bool(in_groups[x])
        acc = r.account_id
        stats[f"号{acc}:总"] += 1
        stats[f"号{acc}:定到客户"] += len(cand2) == 1
        stats[f"号{acc}:有群"] += bool(in_groups[x])
    for k, v in stats.items():
        print(k, v)
    s.rollback()
