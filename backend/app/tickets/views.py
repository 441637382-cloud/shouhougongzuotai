"""工单列表、详情和提单选项。"""
import json
import re
import uuid
from pathlib import Path
from datetime import datetime, timezone

from sqlalchemy import select
from app.channels import ADAPTERS
from app.models import (Attachment, Message, Role, Staff, Team, Ticket, TicketCollaborator,
                        TicketEvent, TicketLink, TicketRead, KnowledgeCandidate)
from app.tickets.service import OPEN, LABELS, can_edit, can_transfer
from app.tickets.sla import RULES, describe, utc

CATALOG = json.loads(Path(__file__).with_name("support_catalog.json").read_text(encoding="utf-8"))
MODULES = {p["name"]: [m["name"] for m in p["business_modules"]] for p in CATALOG["products"]}
MODULES["数据中台"] = []
CATEGORIES = [c["name"] for c in CATALOG["issue_categories"]]
TARGETS = {p: {"ticket": p + "-开发支持", "suggestion": p} for p in ("有数BI", "知数", "指标平台")}
TARGETS["数据中台"] = None


def ep_path_for(number):
    if (number or "").startswith("Feature-"):
        return "requirementdetail"
    return "advisedetail" if (number or "").startswith(("Feedback-", "Advise-")) else "ticketdetail"


SECTION_NAMES = ("场景", "环境与版本", "实际现象", "预期结果", "影响范围", "证据", "处理诉求",
                 "痛点", "期望效果", "收益", "验收标准")
SECTION_PATTERN = r"(?m)^(" + "|".join(map(re.escape, SECTION_NAMES)) + r")[：:]"
ENVIRONMENTS = ["生产", "测试", "仿真", "验收"]


def environment(value):
    """AI 填的环境只认下拉里的四个；写成一句话（「生产环境（私有化部署）」「【待补充：…】」）时按里面的词归一，认不出算生产。
    12-11 陆宣任「点保存没反应」：环境超过 16 个字，保存被后台拒了。"""
    value = (value or "").strip()
    if value in ENVIRONMENTS:
        return value
    if "待补充" not in value and "生产" not in value:
        for name in ENVIRONMENTS[1:]:
            if name in value:
                return name
    return "生产"


def options():
    return {"kinds": [{"value": k, "label": v} for k, v in (("follow_up", "问题跟进"), ("rd_support", "研发支持"), ("suggestion", "产品建议"))],
            "priorities": [{"value": value, "label": label, "desc": desc, "first_response": RULES[value][0], "resolve": RULES[value][1]}
                           for value, label, desc in (("P0", "P0 紧急", "生产不可用、大面积报错、数据错且影响业务"),
                                                      ("P1", "P1 较急", "功能不能用但有绕过办法、单个报表或任务异常"),
                                                      ("P2", "P2 普通", "咨询、体验、建议"))],
            "statuses": [{"value": k, "label": v} for k, v in LABELS.items()],
            "products": list(MODULES), "modules": MODULES, "categories": CATEGORIES,
            "environments": ENVIRONMENTS, "ep_targets": TARGETS}


def validate_classification(product, module, category):
    from fastapi import HTTPException
    if product and product not in MODULES:
        raise HTTPException(422, "产品不在目录中")
    if module and product and product != "数据中台" and module not in MODULES[product]:
        raise HTTPException(422, "业务模块不在该产品的目录中")
    if category and category not in CATEGORIES:
        raise HTTPException(422, "问题类别不在目录中")


def missing(body, customer="", version=""):
    sections = re.split(SECTION_PATTERN, body or "")
    result = [sections[i].strip() for i in range(1, len(sections) - 1, 2)
              if "待补充" in sections[i + 1]]
    if not customer.strip() or "待补充" in customer:
        result.append("客户")
    if not version.strip() or "待补充" in version:
        result.append("客户实际版本")
    return list(dict.fromkeys(result))


def ids(values):
    out = []
    for value in values or []:
        try:
            out.append(uuid.UUID(str(value)))
        except (ValueError, TypeError):
            continue
    return out


def person(staff):
    return {"id": staff.id, "name": staff.name} if staff else None


def events_of(session, ticket):
    return list(session.scalars(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id)
                                .order_by(TicketEvent.at, TicketEvent.id)))


def newer_events(session, staff, ticket_ids, *, kinds=None):
    """只取本人上次读过之后的事件，列表和角标都不需要事件正文。"""
    query = (select(TicketEvent.ticket_id, TicketEvent.actor_id, TicketEvent.kind, TicketEvent.data)
             .outerjoin(TicketRead, (TicketRead.ticket_id == TicketEvent.ticket_id) &
                        (TicketRead.staff_id == staff.id))
             .where(TicketEvent.ticket_id.in_(ticket_ids),
                    TicketRead.seen_at.is_(None) | (TicketEvent.at > TicketRead.seen_at)))
    if kinds:
        query = query.where(TicketEvent.kind.in_(kinds))
    result = {}
    for event in session.execute(query):
        result.setdefault(event.ticket_id, []).append(event)
    return result


def attention_for(ticket, staff, sla, newer):
    attention = []
    if ticket.assignee_id == staff.id and ticket.status in OPEN:
        if ticket.status == "new":
            attention.append("new")
        if sla["state"] in ("overdue", "warning"):
            attention.append(sla["state"])
        if ticket.status == "to_reply":
            attention.append("to_reply")
        for kind in ("customer_replied", "ep_stale"):
            if any(e.kind == kind for e in newer):
                attention.append(kind)
        # EP 状态同步：研发已解决、已关闭或驳回时提醒处理人
        if any(e.kind == "ep_status_changed" and (e.data or {}).get("state") in (3, 4, 8) for e in newer):
            attention.append("ep_updated")
    if any(e.kind == "comment" and str(staff.id) in (e.data or {}).get("mention_ids", []) for e in newer):
        attention.append("mentioned")
    return attention


def brief(session, ticket, staff, *, events=None, now=None, prefetched=None):
    if prefetched is None:
        events = events if events is not None else events_of(session, ticket)
        read = session.get(TicketRead, (ticket.id, staff.id))
        seen = utc(read.seen_at) if read else datetime.min.replace(tzinfo=timezone.utc)
        newer = [e for e in events if utc(e.at) > seen]
        collaborator = session.get(TicketCollaborator, (ticket.id, staff.id)) is not None
        assignee = session.get(Staff, ticket.assignee_id) if ticket.assignee_id else None
        team = session.get(Team, ticket.team_id) if ticket.team_id else None
    else:
        newer, collaborator, assignee, team = prefetched
    mine = ticket.assignee_id == staff.id or collaborator
    unread = mine and any(e.actor_id != staff.id for e in newer)
    sla = describe(ticket, now)
    attention = attention_for(ticket, staff, sla, newer)
    return {"id": ticket.id, "number": ticket.number, "title": ticket.title, "kind": ticket.kind,
            "priority": ticket.priority, "product": ticket.product, "module": ticket.module,
            "customer": ticket.customer, "group_name": ticket.group_name, "status": ticket.status,
            "ep_number": ticket.ep_number, "assignee": person(assignee), "team_name": team.name if team else None,
            "is_collaborator": collaborator, "sla": sla, "unread": unread, "attention": attention,
            "created_at": ticket.created_at, "updated_at": ticket.updated_at,
            "solved_at": ticket.solved_at, "closed_at": ticket.closed_at}


def detail(session, ticket, staff):
    events = events_of(session, ticket)
    result = brief(session, ticket, staff, events=events)
    links = list(session.scalars(select(TicketLink).where(TicketLink.ticket_id == ticket.id).order_by(TicketLink.linked_at)))
    msg_ids = ids(ticket.source_message_ids)
    for link in links:
        msg_ids.extend(ids(link.source_message_ids))
    messages = list(session.scalars(select(Message).where(Message.id.in_(msg_ids)).order_by(Message.sent_at))) if msg_ids else []
    linked_attachment_ids = [item for event in events if event.kind == "linked"
                             for item in ids((event.data or {}).get("attachment_ids", []))]
    hidden = set(ids(ticket.hidden_attachment_ids))
    attachment_ids = [a for a in dict.fromkeys(ids(ticket.attachment_ids) + linked_attachment_ids +
                                               [m.attachment_id for m in messages if m.attachment_id]) if a not in hidden]
    attachments = list(session.scalars(select(Attachment).where(Attachment.id.in_(attachment_ids)))) if attachment_ids else []
    order = {a: i for i, a in enumerate(attachment_ids)}
    attachments.sort(key=lambda a: order.get(a.id, len(order)))  # 按带进来的先后列，不按数据库随手给的顺序
    collaborators = list(session.scalars(select(Staff).join(TicketCollaborator, TicketCollaborator.staff_id == Staff.id)
                                         .where(TicketCollaborator.ticket_id == ticket.id).order_by(Staff.name)))
    merged = session.get(Ticket, ticket.merged_into_id) if ticket.merged_into_id else None
    candidate = session.get(KnowledgeCandidate, ticket.candidate_id) if ticket.candidate_id else None
    creator = session.get(Staff, ticket.creator_id) if ticket.creator_id else None
    ep_path = ep_path_for(ticket.ep_number)
    result.update({"category": ticket.category, "customer_version": ticket.customer_version, "environment": ticket.environment,
                   "body": ticket.body, "missing": missing(ticket.body, ticket.customer, ticket.customer_version),
                   "source": ticket.source, "channel": ticket.channel, "group_id": ticket.group_id,
                   "conversation_id": ticket.conversation_id, "source_suggestion_id": ticket.source_suggestion_id,
                   "close_reason": ticket.close_reason, "merged_into": {"id": merged.id, "number": merged.number} if merged else None,
                   "creator": person(creator) or {"id": ticket.creator_id, "name": ticket.created_by},
                   "accepted_at": ticket.accepted_at, "first_response_due": ticket.first_response_due,
                   "resolve_due": ticket.resolve_due, "ep_status": ticket.ep_status, "ep_filed_at": ticket.ep_filed_at,
                   "ep_filed_by": ticket.ep_filed_by, "rd_contact": ticket.rd_contact, "ep_submit_state": ticket.ep_submit_state,
                   "ep_url": f"https://overmind-project.netease.com/v2/my_workbench/{ep_path}/{ticket.ep_number}" if ticket.ep_number else None,
                   "solution": ticket.solution, "replied_customer": ticket.replied_customer,
                   "candidate": {"id": candidate.id, "status": candidate.status.value} if candidate else None,
                   "collaborators": [person(s) for s in collaborators],
                   "links": [{"id": x.id, "channel": x.channel, "group_id": x.group_id, "group_name": x.group_name,
                              "linked_by": x.linked_by, "linked_at": x.linked_at} for x in links],
                   "messages": [{"id": m.id, "sender_name": m.sender_name, "sender_kind": ADAPTERS[m.channel].sender_kind(m),
                                 "content": m.content, "sent_at": m.sent_at, "msg_type": m.msg_type,
                                 "attachment_id": m.attachment_id} for m in messages],
                   "attachments": [{"id": a.id, "file_name": a.filename, "mime": a.mime, "size": a.size} for a in attachments],
                   "events": [{"id": e.id, "at": e.at, "actor": e.actor, "kind": e.kind, "text": e.text, "data": e.data} for e in events],
                   "permissions": {"can_edit": can_edit(session, ticket, staff), "can_transfer": can_transfer(session, ticket, staff),
                                   "can_accept": ticket.status == "new" and ticket.assignee_id in (None, staff.id)}})
    return result


def ep_draft(ticket):
    missing_fields = missing(ticket.body, ticket.customer, ticket.customer_version)
    for label, value in (("产品", ticket.product), ("业务模块", ticket.module), ("问题类别", ticket.category)):
        if not value or "待补充" in value:
            missing_fields.append(label)
    fields = [("客户", ticket.customer), ("客户实际版本", ticket.customer_version), ("产品", ticket.product),
              ("业务模块", ticket.module), ("问题类别", ticket.category)]
    body = "\n".join(f"{name}：{value or '【待补充：' + name + '】'}" for name, value in fields) + "\n\n" + ticket.body
    target_names = TARGETS.get(ticket.product)
    is_suggestion = ticket.kind == "suggestion"
    if is_suggestion:
        from app.tickets.ep_advise import ROUTES, PRODUCTS
        target_names = {"suggestion": PRODUCTS[ROUTES[ticket.product]]} if ticket.product in ROUTES else None
    target = ({"name": target_names["suggestion" if is_suggestion else "ticket"],
               "kind": "建议" if is_suggestion else "工单", "url": "https://overmind-project.netease.com/"}
              if target_names else None)
    classification = [{"label": name, "value": value or "待确认"} for name, value in
                      (("产品", ticket.product), ("业务模块", ticket.module), ("问题类别", ticket.category), ("处理模块", "待确认"))]
    return {"title": ticket.title, "body": body, "classification": classification,
            "target": target, "missing": list(dict.fromkeys(missing_fields)), "ready": not missing_fields}


def sections(body):
    """正文按「场景：」「实际现象：」这样的段拆开，返回 {段名: 内容}。"""
    parts = re.split(SECTION_PATTERN, body or "")
    return {parts[i].strip(): parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}


FREE_LABEL = re.compile(r"\s*([^\s，。；,;：:]{1,20})[：:]\s*")


def free_section(body):
    """正文没有固定段名时，取第一段：开头单独一行的「问题：」这类小标题和它下面的内容；没有小标题就取整段。"""
    lines = (body or "").strip().splitlines()
    head = FREE_LABEL.fullmatch(lines[0]) if lines else None
    if not head:
        return ("问题", re.sub(r"\s+", " ", body or "").strip())
    taken = []
    for line in lines[1:]:
        if FREE_LABEL.fullmatch(line):
            break
        taken.append(line.strip())
    return (head.group(1), " ".join(x for x in taken if x))


def rd_card(ticket, staff):
    """泡泡发给研发的工单卡片：标题、正文（Markdown）、底部一行、不支持卡片时的文字版、会话列表里的摘要。"""
    found = sections(ticket.body)
    names = ("痛点", "期望效果") if ticket.kind == "suggestion" else ("实际现象", "处理诉求")
    picked = [(n, found[n]) for n in names if found.get(n) and "待补充" not in found[n]]
    if not picked:
        picked = [free_section(ticket.body)]
    clip = lambda v, n: v if len(v) <= n else v[:n - 1] + "…"
    ep_path = ep_path_for(ticket.ep_number)
    ep_url = f"https://overmind-project.netease.com/v2/my_workbench/{ep_path}/{ticket.ep_number}" if ticket.ep_number else ""
    product = "/".join(v for v in (ticket.product, ticket.module) if v)
    customer = ticket.customer + (f"（{ticket.customer_version}）" if ticket.customer_version else "")
    head = [f"**优先级**：{ticket.priority}"]
    if product:
        head.append(f"**产品**：{product}")
    if customer:
        head.append(f"**客户**：{customer}")
    lines = ["　".join(head)]
    lines += [f"**{n}**：{clip(v, 300)}" for n, v in picked]
    word = "需求" if ep_path == "requirementdetail" else ("建议" if ticket.kind == "suggestion" else "工单")
    title = clip(f"【{word}请处理】{ticket.title}", 120)
    footer = f"售后对接人：{staff.name}，有问题直接在泡泡里找对接人"
    plain = "\n".join([title, *(l.replace("**", "") for l in lines)]
                      + ([f"EP：{ticket.ep_number} {ep_url}"] if ep_url else []) + [footer])
    if ep_url:
        lines.append(f"**EP**：[{ticket.ep_number}]({ep_url})")
    return {"title": title, "body": "\n\n".join(lines), "footer": footer, "plain": plain,
            "last": clip(f"【{word}请处理】{ticket.title}", 60), "url": ep_url,
            "link_text": f"打开 EP {word} {ticket.ep_number}" if ep_url else ""}
