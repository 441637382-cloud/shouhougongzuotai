"""研发支持工单的 EP 提交、回读和巡检。"""
import difflib
import html
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select, update

from app import db, popo
from app.config import settings
from app.ep import catalog, client
from app.models import Attachment, SendAgent, Staff, Ticket, TicketEvent
from app.tickets import service, views
from app.tickets.sla import utc

log = logging.getLogger(__name__)
ROUTES = {'有数BI': 932, '知数': 1077, '指标平台': 1078, '数据中台': 933}
LEVELS = {'P0': 1, 'P1': 2, 'P2': 3}
STATE_NAMES = {1: '新建', 3: '已解决', 4: '关闭', 7: '已受理', 8: '已驳回'}
TARGET_NAMES = {932: '有数BI-开发支持', 1077: '知数-开发支持', 1078: '指标平台-开发支持', 933: 'EasyData/基础设施-开发支持'}
# 按样板提的产品（12-17 易永洁和王松定的数据中台提单规则，样板 Ticket-46184）：
# 子产品默认 EasyData/基础设施-开发支持、可改成别的开发支持（EasyData、有数BI 那两个是提建议的，要项目，先不放）；严重程度默认正常；模块 AI 先猜、要人确认；负责人留空必须选；报告人默认自己、可改；
# 描述分「版本、问题概要、问题详情」三段，能带的先带上，缺一段不能提交
TEMPLATE = {'数据中台': [933, 932, 1077, 1078]}
TEMPLATE_SECTIONS = (('version', '1、版本'), ('summary', '2、问题概要'), ('detail', '3、问题详情'))


def now():
    return datetime.now(timezone.utc)


def url(number):
    return f'https://overmind-project.netease.com/v2/my_workbench/ticketdetail/{number}'


# 不限域名：正式员工 @corp.netease.com、外包 @mesg.corp.netease.com、外包公司自己的邮箱都认。
# 12-11 实测 EP 会核对 email 头：外包邮箱照常返回，不存在的邮箱报 402「对应用户不存在」。
EMAIL_RE = popo.EMAIL
NO_EMAIL = '团队设置里还没有你的邮箱（公司邮箱、外包邮箱都行），请管理员在「团队设置 · 成员」里补上'


def company_email(staff):
    """同事提 EP、收泡泡用的邮箱：团队设置里填的优先，没填用绑定的网易账号的邮箱。
    不限域名：外包同事的邮箱（如 mesg 域、外包公司自己的域名）也认，EP 认不认由 EP 自己判断。"""
    if staff is None:
        return None
    sso = getattr(staff, 'sso_account', None)
    for value in (staff.email, sso.email if sso else None):
        if value and EMAIL_RE.fullmatch(value.strip()):
            return value.strip().lower()
    return None


def available(session, ticket, staff):
    if ticket.kind == 'suggestion':
        from app.tickets import ep_advise
        ep_advise.route(ticket, staff)
    elif ticket.product not in ROUTES:
        return '产品未配置 EP 工单路由'
    if settings.ep_transport == 'off':
        return 'EP 对接没开'
    if settings.ep_transport == 'agent' and not session.scalar(select(SendAgent.agent_id).where(
            SendAgent.ep_seen_at >= now() - timedelta(seconds=60)).limit(1)):
        return '发送电脑不在线'
    if not company_email(staff):
        return NO_EMAIL
    return None


def sub_product(ticket, requested=None):
    """这张单提到哪个子产品：按样板提的产品可以改成允许的几个，别的固定。"""
    allowed = TEMPLATE.get(ticket.product)
    if requested is not None and allowed and requested in allowed:
        return requested
    if requested is not None and requested != ROUTES[ticket.product]:
        raise HTTPException(422, '不能提到这个子产品')
    return ROUTES[ticket.product]


def template_sections(ticket):
    """样板三段，从工单里能带的先带上：版本取客户实际版本和「环境与版本」，概要取标题，详情取正文各段。"""
    parts = views.sections(ticket.body)
    version = '\n'.join(dict.fromkeys(x for x in ((ticket.customer_version or '').strip(), parts.get('环境与版本', '').strip())
                                      if x and '待补充' not in x))
    summary = re.sub(r'^(?:【[^】]*】\s*)+', '', ticket.title or '').strip()
    head = re.split(views.SECTION_PATTERN, (ticket.body or '').replace('\r\n', '\n'))[0].strip()
    lines = [head] if head else []
    lines += [f'{name}：{value}' for name, value in parts.items() if name != '环境与版本' and value and '待补充' not in value]
    return {'version': version, 'summary': summary, 'detail': '\n'.join(lines)}


def section_gaps(values):
    return [label.split('、', 1)[1] for key, label in TEMPLATE_SECTIONS
            if not (values.get(key) or '').strip() or '待补充' in (values.get(key) or '')]


def template_description(values, images):
    """样板正文：三个小标题，截图放在问题详情后面。"""
    out = []
    for key, label in TEMPLATE_SECTIONS:
        out.append(f'<h3>{html.escape(label)}{"：" if key != "version" else ""}</h3>')
        out += [f'<p>{_text_html(block.strip())}</p>' for block in re.split(r'\n\s*\n', values.get(key) or '') if block.strip()]
    out += [f'<p><img src="{html.escape(src, quote=True)}" alt="{html.escape(name, quote=True)}"></p>' for src, name in images]
    return ''.join(out)


_module_guesses = {}


def guess_module(session, ticket, modules):
    """AI 按工单内容猜 EP 里的处理模块，猜不出返回 None。同一张单内容没变就不重复问。"""
    from app.ai import usage
    from app.ai.llm import get_provider
    from app.tickets.schemas import ModuleGuess
    names = [m['name'] for m in modules]
    if not names:
        return None
    key = (ticket.id, str(ticket.updated_at), tuple(names))
    if key not in _module_guesses:
        prompt = (f"EP 处理模块（只能从这里选一个，原样写名字）：{'、'.join(names)}\n"
                  f"工单标题：{ticket.title}\n工单里写的业务模块：{ticket.module or ''}\n正文：{(ticket.body or '')[:3000]}")
        try:
            with usage.scope(channel=ticket.channel.value if ticket.channel else None, group_id=ticket.group_id,
                             group_name=ticket.group_name):
                result, _ = get_provider().generate(
                    '从给出的 EP 处理模块里选最可能负责这个问题的一个；拿不准也选最接近的，名字原样照抄，不要编。', prompt, ModuleGuess)
            _module_guesses[key] = result.module.strip()
        except Exception as exc:  # noqa: BLE001  猜不出就留空让人选
            log.warning('EP 模块 AI 判断失败：%s', type(exc).__name__)
            return None
        if len(_module_guesses) > 500:
            _module_guesses.pop(next(iter(_module_guesses)))
    return next((m for m in modules if m['name'] == _module_guesses[key]), None)


def version_key(value):
    # 数据中台的「发现问题版本」带【LTS】【Hotfix】这样的前缀（12-17 测试单：工单写 EasyData-V8.0，EP 里是「【LTS】EasyData-V8.0」）
    value = re.sub(r'^(?:[【\[][^】\]]*[】\]]\s*)+', '', (value or '').strip())
    return re.sub(r'\s+', '', re.sub(r'^(?:lts|v)', '', value, flags=re.I)).lower()


def attachments(session, ticket, staff):
    items = views.detail(session, ticket, staff)['attachments']
    return [session.get(Attachment, item['id']) for item in items]


BOLD = re.compile(r'\*\*(.+?)\*\*')
LABEL_LINE = re.compile(r'[^\s，。；,;：:]{1,20}[：:]')


def _line_html(line):
    """一行文字转 HTML：转义、**加粗**、行首缩进保留，单独一行的「问题：」这类小标题加粗。"""
    body = line.lstrip(' ')
    indent = '&nbsp;' * (len(line) - len(body))
    text = BOLD.sub(r'<strong>\1</strong>', html.escape(body))
    return indent + (f'<strong>{text}</strong>' if LABEL_LINE.fullmatch(body.strip()) else text)


def _text_html(value):
    return '<br>'.join(_line_html(line) for line in (value or '').split('\n'))


def description(ticket, images):
    """EP 正文：分类五行 + 工作台正文原样（段名加粗；段名前的文字、没有段名的正文也都带上），截图放在证据/实际现象后。"""
    def paragraph(name, value):
        return f'<p><strong>{html.escape(name)}：</strong>{_text_html(value)}</p>'

    def free(text):
        return [f'<p>{_text_html(block.strip())}</p>' for block in re.split(r'\n\s*\n', text or '') if block.strip()]

    def image_lines():
        return [f'<p><img src="{html.escape(src, quote=True)}" alt="{html.escape(name, quote=True)}"></p>' for src, name in images]

    lines = [paragraph(name, value) for name, value in (
        ('客户', ticket.customer), ('客户实际版本', ticket.customer_version), ('产品', ticket.product),
        ('业务模块', ticket.module), ('问题类别', ticket.category))]
    parts = re.split(views.SECTION_PATTERN, (ticket.body or '').replace('\r\n', '\n'))
    pairs = [(parts[i].strip(), parts[i + 1].strip()) for i in range(1, len(parts) - 1, 2)]
    names = {name for name, _ in pairs}
    insert_after = '证据' if '证据' in names else '实际现象' if '实际现象' in names else None
    lines += free(parts[0])
    placed = False
    for name, value in pairs:
        lines.append(paragraph(name, value))
        if name == insert_after and not placed:
            lines.extend(image_lines())
            placed = True
    if not placed:
        lines.extend(image_lines())
    return ''.join(lines)


def text_length(markup):
    """正文去掉标签后的字数（不算空白），用来回读核对 EP 有没有截断正文。"""
    reader = TextReader()
    reader.feed(markup or '')
    return len(re.sub(r'\s+', '', html.unescape(''.join(reader.parts))))


def form(session, ticket, staff, refresh=False, sp=None):
    reason = available(session, ticket, staff)
    if reason:
        return {'supported': False, 'reason': reason, 'submit_state': ticket.ep_submit_state, 'ep_number': ticket.ep_number}
    if ticket.kind == 'suggestion':
        from app.tickets import ep_advise
        return ep_advise.form(session, ticket, staff, refresh)
    sp = sub_product(ticket, sp)
    template = ticket.product in TEMPLATE
    try:
        modules = catalog.modules(sp, company_email(staff), refresh)
        fields = catalog.ticket_fields(sp, company_email(staff), refresh)
        matches = [m for m in modules if m['name'] == ticket.module]
        if ticket.product == '有数BI' and ticket.module in ('前端', '后端', '其他'):
            matches = []
        module = matches[0] if len(matches) == 1 else None
        guessed = template and module is None
        if guessed:
            module = guess_module(session, ticket, modules)
        customers = catalog.customers(sp, ticket.customer, company_email(staff), refresh)
        exact = [c for c in customers if c['label'] == ticket.customer]
        selected = exact[0] if len(exact) == 1 else None
        vf = fields.get('version')
        mode = vf['mode'] if vf else 'text'
        versions = (catalog.versions(sp, refresh) if mode == 'select' else
                    [{'id': o['id'], 'name': o['label']} for o in vf['options']] if mode == 'custom' else [])
        matches_v = [v for v in versions if version_key(v['name']) and version_key(v['name']) == version_key(ticket.customer_version)]
        version_id = matches_v[0]['id'] if len(matches_v) == 1 else None
        # 样板产品负责人留空、必须自己选（12-17 定）；别的产品带模块默认处理人或工单里的研发
        handler = None if template else (module or {}).get('default_handler_email') or ticket.rd_contact
        images, files = [], []
        for a in attachments(session, ticket, staff):
            (images if a.is_image else files).append({'attachment_id': a.id, 'file_name': a.filename})
        sections = template_sections(ticket) if template else None
        # 样板产品：正文按三段在弹窗里补，不看工单正文的【待补充】；客户、版本在弹窗里从 EP 选
        missing = section_gaps(sections) if template else views.ep_draft(ticket)['missing'][:]
        for label, value in [('客户', selected), ('版本', version_id if mode != 'text' else ticket.customer_version),
                             ('模块', module), ('处理人', handler)]:
            if not value:
                missing.append(label)
        extras = [{'id': x['id'], 'name': x['name'], 'options': x['options'],
                   'selected_id': default_option(x, ticket.priority)} for x in fields.get('extras', [])]
        missing += [x['name'] for x in extras if not x['selected_id']]
        options = [{'id': x, 'name': TARGET_NAMES[x]} for x in TEMPLATE[ticket.product]] if template else []
        return {'supported': True, 'reason': None,
                'target': {'sub_product_id': sp, 'name': TARGET_NAMES.get(sp, str(sp)), 'kind': '工单', 'options': options},
                'template': template, 'sections': sections, 'module_confirm': template,
                'module_guessed': bool(guessed and module),
                'submitter_email': company_email(staff), 'title': ticket.title, 'priority': ticket.priority, 'level': LEVELS.get(ticket.priority),
                'modules': modules, 'module_id': module['id'] if module else None, 'handler_email': handler,
                'customer': {'query': ticket.customer, 'options': customers, 'selected': selected},
                'version': {'mode': mode, 'label': (vf or {}).get('name') or '发现版本', 'value': ticket.customer_version,
                            'options': versions, 'selected_id': version_id},
                'extras': extras,
                'description_html': description(ticket, [(f'/api/attachments/{x["attachment_id"]}', x['file_name']) for x in images]),
                'images': images, 'files': files, 'missing': list(dict.fromkeys(missing)),
                'submit_state': ticket.ep_submit_state, 'ep_number': ticket.ep_number}
    except catalog.EpApiError as exc:
        reason = exc.msg
        if str(exc.code) == '402' or '用户不存在' in exc.msg:  # 这时只带了报告人的邮箱，EP 不认的就是它
            reason = f'EP 里没有邮箱 {company_email(staff)} 对应的用户，请管理员在「团队设置 · 成员」改成你登录 EP 用的邮箱'
        return {'supported': False, 'reason': reason, 'submit_state': ticket.ep_submit_state, 'ep_number': ticket.ep_number}
    except (client.EpError, ValueError, KeyError):
        return {'supported': False, 'reason': 'EP 暂不可用，请手工回填', 'submit_state': ticket.ep_submit_state, 'ep_number': ticket.ep_number}


def list_tickets(sp, name, start, end, email):
    page = catalog.call('POST', '/api/ticket/listByPage/v2', email=email, purpose='查询相似工单', json={
        'subProductId': [sp], 'name': name, 'addtimestart': str(int(start.timestamp() * 1000)),
        'addtimeend': str(int(end.timestamp() * 1000)), 'limit': 20, 'offset': 0})
    if not isinstance(page, dict) or not isinstance(page.get('list'), list):
        raise ValueError('EP 查重结果不完整')
    return page


def duplicates(ticket, email, sp=None):
    stamp = now()
    summary = re.sub(r'^(?:【[^】]*】\s*)+', '', ticket.title).strip()[:20]
    rows = list_tickets(sp or ROUTES[ticket.product], summary, stamp - timedelta(days=90), stamp, email).get('list', [])
    return [{'id': r['id'], 'name': r.get('name'), 'state': r.get('state'), 'state_name': r.get('stateName'),
             'url': url('Ticket-' + str(r['id']))} for r in rows if r.get('id') and
            difflib.SequenceMatcher(None, ticket.title, r.get('name') or '').ratio() >= .6]


# 必填下拉没人选过时：「严重程度」默认正常（12-17 易永洁和王松定，不按工单优先级），别的必填下拉要人选
def default_option(field, priority):
    if field.get('name') == '严重程度':
        found = [o['id'] for o in field['options'] if o['label'].startswith('正常')]
        return found[0] if len(found) == 1 else None
    return None


def custom_values(fields, customer_id, customer_label, body, version_text, version_id=None, extras=None):
    def field(fid, value_id, value):
        return {'customfieldid': str(fid), 'value': [{'customfieldRelationId': 0, 'customfieldvalueid': value_id, 'customvalue': value}]}
    result = [field(fields['description']['id'], 0, body), field(fields['customer']['id'], customer_id, customer_label)]
    version = fields.get('version', {})
    if version.get('mode') == 'text':
        result.append(field(version['id'], 0, version_text))
    elif version.get('mode') == 'custom':  # 自定义下拉：传选项 id 和选项文字，和客户字段一样
        label = next(o['label'] for o in version['options'] if o['id'] == version_id)
        result.append(field(version['id'], version_id, label))
    for extra in fields.get('extras', []):
        option = (extras or {}).get(extra['id'])
        result.append(field(extra['id'], option, next(o['label'] for o in extra['options'] if o['id'] == option)))
    return json.dumps(result, ensure_ascii=False)


def upload(session, ticket, staff):
    images, files, warnings = [], [], []
    for a in attachments(session, ticket, staff):
        if a.is_image and (a.size > 10 * 1024 * 1024 or len(images) >= 10):
            warnings.append(f'{a.filename}：超过 10 MB 或图片数量超过 10 张，已跳过')
            continue
        result = catalog.call('POST', '/api/upload', email=company_email(staff), purpose='上传工单附件', files=[{
            'field': 'file', 'filename': a.filename, 'content_type': a.mime, 'attachment_id': str(a.id)}]) or {}
        address = result.get('url')
        if not address:
            raise ValueError('EP 上传未返回地址')
        if a.is_image:
            images.append((address, a.filename))
        else:
            files.append({'name': a.filename, 'suffix': Path(a.filename).suffix.lstrip('.'), 'size': a.size, 'url': address})
    return images, files, warnings


class TextReader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


class ImageCounter(HTMLParser):
    def __init__(self):
        super().__init__()
        self.count = 0
    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'img':
            self.count += 1
    handle_startendtag = handle_starttag


def verify(ep_id, context):
    result = catalog.call('GET', '/api/ticket/get', email=context['email'], params={'id': ep_id}, purpose='回读工单') or {}
    ticket = result.get('ticket') or {}
    relations = result.get('ticketCustomFieldRelationInfoList') or []
    fields = {str((x.get('productCustomField') or {}).get('id')): x.get('ticketCustomFieldRelation') or {} for x in relations}
    desc = fields.get(str(context['description_id']), {}).get('customValue') or ''
    customer = fields.get(str(context['customer_field_id']), {}).get('customFieldValueId')
    counter = ImageCounter()
    counter.feed(desc)
    actual = {'subProductId': ticket.get('subProductId'), 'moduleId': ticket.get('moduleId'), 'name': ticket.get('name'),
              'level': ticket.get('level'), 'images': counter.count, 'customer_id': customer}
    expected = {k: context[k] for k in actual}
    differences = [{'field': k, 'expected': expected[k], 'actual': actual[k]}
                   for k in expected if str(actual[k]) != str(expected[k])]
    sent = context.get('description_chars')
    if sent and text_length(desc) < sent * 0.9:
        differences.append({'field': 'description', 'expected': sent, 'actual': text_length(desc)})
    state = ticket.get('state')
    return differences, result.get('stateName') or STATE_NAMES.get(state, str(state or '新建')), state


def file_ticket(session, ticket, staff, number, status, contact=None):
    ticket.ep_number, ticket.ep_status, ticket.ep_filed_at, ticket.ep_filed_by = number, status, now(), staff.name if staff else '系统'
    service.add_event(session, ticket, staff, 'ep_filed', f'{staff.name if staff else "系统"}回填了 EP 单号 {number}')
    if ticket.status == 'doing':
        service.transition(session, ticket, 'wait_rd', staff)
    if contact:
        ticket.rd_contact = contact


def finish(session, ticket, ep_id, context, elapsed_ms, verification=None):
    if verification is None:
        try:
            verification = verify(ep_id, context)
        except Exception:
            verification = (['回读失败'], '新建', None)
    differences, status, state = verification
    ticket.ep_state_code = state
    ticket.ep_submit_state = 'unverified' if differences else 'created'
    ticket.ep_id = ep_id
    actor = session.get(Staff, uuid.UUID(context['actor_id'])) if context.get('actor_id') else None
    file_ticket(session, ticket, actor, 'Ticket-' + str(ep_id), status, context['handler'])
    service.add_event(session, ticket, actor, 'ep_submitted', 'EP 工单已创建' + ('，回读待核对' if differences else ''),
                      {'ep_id': ep_id, 'elapsed_ms': elapsed_ms, 'images': context['images'],
                       'verified': not differences, 'differences': differences})
    session.commit()
    notice = None
    if context.get('notify') and actor:
        from app.api.tickets import _notify_rd
        try:
            notice = _notify_rd(session, ticket, actor)
        except Exception:
            session.rollback()
            notice = {'ok': False, 'to': context['handler'], 'error': '泡泡通知失败'}
    return notice


FIELD_LABELS = {'subProductId': '产品', 'moduleId': '模块', 'name': '标题', 'level': '优先级', 'images': '截图数',
                'customer_id': '客户', 'description': '正文'}


def _note_reconcile(session, ticket, text, ep_ids):
    """定时核查几分钟一次：同样的结论只记一条处理记录。"""
    last = session.scalar(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id, TicketEvent.kind == 'ep_reconcile')
                          .order_by(TicketEvent.at.desc()).limit(1))
    if last is None or last.text != text:
        service.add_event(session, ticket, None, 'ep_reconcile', text, {'ep_ids': ep_ids})
    session.commit()


def reconcile(session, ticket):
    """提单超时后按标题去 EP 找。返回 (状态, 要同事确认的候选单)。

    同名单只有一张、回读后客户、模块、正文等都对得上才自动记下；回读失败或有对不上的只列出来，
    不绑定、不转等研发、不通知研发，免得把别人的单记成这张。"""
    if ticket.ep_submit_state != 'unknown' or not ticket.ep_submit_at or not ticket.ep_submit_context:
        raise HTTPException(409, '工单不在待核查状态')
    if ticket.kind == 'suggestion':
        raise HTTPException(409, '请通过建议查重核对提交结果')
    context = ticket.ep_submit_context
    stamp = utc(ticket.ep_submit_at)
    page = list_tickets(context['subProductId'], context['name'], stamp - timedelta(minutes=10), stamp + timedelta(minutes=10), context['email'])
    rows = [r for r in page.get('list', []) if r.get('name') == context['name'] and r.get('id')]
    incomplete = (page.get('totalCount') or 0) > len(page.get('list', []))
    candidates = [{'id': int(r['id']), 'name': r.get('name'), 'state': r.get('state'), 'state_name': r.get('stateName'),
                   'url': url('Ticket-' + str(r['id'])), 'mismatch': []} for r in rows]
    if len(rows) == 1 and not incomplete:
        ep_id = candidates[0]['id']
        try:
            verification = verify(ep_id, context)
        except Exception:
            verification = None
        if verification is None or verification[0]:
            why = ('、'.join(FIELD_LABELS.get(d['field'], d['field']) for d in verification[0]) + '对不上'
                   if verification else '回读不到内容')
            candidates[0]['mismatch'] = [why]
            _note_reconcile(session, ticket, f'EP 上有一张同名的 Ticket-{ep_id}，但{why}，没有自动记下，请看一眼是不是这张', [ep_id])
            return ticket.ep_submit_state, candidates
        claimed = session.execute(update(Ticket).where(Ticket.id == ticket.id, Ticket.ep_submit_state == 'unknown',
                                  Ticket.ep_number.is_(None)).values(ep_submit_state='unverified')).rowcount
        if claimed:
            session.refresh(ticket)
            finish(session, ticket, ep_id, context, int((now() - stamp).total_seconds() * 1000), verification)
        else:
            session.rollback()
            session.refresh(ticket)
        return ticket.ep_submit_state, []
    if not rows and not incomplete and now() - stamp > timedelta(minutes=5):
        claimed = session.execute(update(Ticket).where(Ticket.id == ticket.id, Ticket.ep_submit_state == 'unknown',
                                  Ticket.ep_number.is_(None)).values(ep_submit_state='failed')).rowcount
        if not claimed:
            session.rollback()
            session.refresh(ticket)
            return ticket.ep_submit_state, []
        session.refresh(ticket)
        service.add_event(session, ticket, None, 'ep_reconcile', '未找到 EP 工单，可重新提交')
        session.commit()
    elif len(rows) > 1 or incomplete:
        _note_reconcile(session, ticket, '找到多条同名 EP 工单或结果未返回完整，请人工核对回填', [c['id'] for c in candidates])
    return ticket.ep_submit_state, candidates


def submit(session, ticket, staff, body):
    reason = available(session, ticket, staff)
    if reason:
        raise HTTPException(422, reason)
    if ticket.ep_number:
        raise HTTPException(422, '已回填 EP 单号')
    if ticket.kind == 'suggestion':
        from app.tickets import ep_advise
        return ep_advise.submit(session, ticket, staff, body)
    if {'project_id', 'revision', 'dismissed_matches'} & body.model_fields_set:
        raise HTTPException(409, '建议类型已变化，请刷新并重新核对')
    if ticket.status != 'doing':
        raise HTTPException(422, '请先接单并进入处理中')
    template = ticket.product in TEMPLATE
    sp = sub_product(ticket, body.sub_product_id)
    missing = section_gaps(body.sections) if template else views.ep_draft(ticket)['missing'][:]
    for label, value in [('模块', body.module_id), ('处理人', body.handler_email),
                         ('客户', body.customer_id and body.customer_label.strip())]:
        if not value:
            missing.append(label)
    if template and body.module_id and not body.module_confirmed:
        missing.append('确认处理模块')  # AI 猜的模块要人点一下确认（12-17 定）
    try:
        handler = popo.normalize(body.handler_email) if body.handler_email.strip() else None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    try:  # 报告人默认自己，样板产品可以改成别人（12-17 定）
        reporter = popo.normalize(body.submit_email) if template and body.submit_email.strip() else company_email(staff)
    except ValueError:
        raise HTTPException(422, '报告人要写公司邮箱，如 zhangsan@corp.netease.com') from None
    if missing:
        raise HTTPException(422, '请补充：' + '、'.join(dict.fromkeys(missing)))
    started = time.monotonic()
    stamp = now()
    claimed = session.execute(update(Ticket).where(Ticket.id == ticket.id, Ticket.ep_number.is_(None),
        Ticket.kind == ticket.kind, Ticket.status == 'doing', Ticket.updated_at == ticket.updated_at,
        (Ticket.ep_submit_state.is_(None) | (Ticket.ep_submit_state == 'failed'))).values(
            ep_submit_state='submitting', ep_submit_at=stamp, ep_submit_context=None)).rowcount
    session.commit()
    session.refresh(ticket)
    if not claimed:
        if ticket.ep_submit_state == 'submitting' and ticket.ep_submit_at and now() - utc(ticket.ep_submit_at) > timedelta(minutes=10):
            ticket.ep_submit_state = 'unknown'
            session.commit()
        raise HTTPException(409, '正在提交或提交结果待核查')
    sent = False
    ticket_id = ticket.id
    try:
        fields = catalog.ticket_fields(sp, company_email(staff))
        modules = catalog.modules(sp, company_email(staff))
        if body.module_id not in [m['id'] for m in modules]:
            raise HTTPException(422, '请选择有效的 EP 模块')
        customer = [x for x in fields['customer']['options'] if x['id'] == body.customer_id and x['label'] == body.customer_label]
        if len(customer) != 1:
            raise HTTPException(422, '请选择有效的客户')
        if not fields.get('version'):
            raise HTTPException(422, 'EP 缺少发现版本字段')
        mode = fields['version']['mode']
        if mode == 'select':
            if body.version_id not in [v['id'] for v in catalog.versions(sp)]:
                raise HTTPException(422, '请选择发现版本')
        elif mode == 'custom':
            if body.version_id not in [o['id'] for o in fields['version']['options']]:
                raise HTTPException(422, f"请选择{fields['version']['name']}")
        elif not (body.version_text or '').strip():
            raise HTTPException(422, '请填写发现版本')
        for extra in fields.get('extras', []):
            if body.extras.get(extra['id']) not in [o['id'] for o in extra['options']]:
                raise HTTPException(422, f"请选择{extra['name']}")
        matches = duplicates(ticket, company_email(staff), sp)
        if matches and not body.ignore_duplicates:
            ticket.ep_submit_state = None
            session.commit()
            return {'duplicates': matches}
        images, files, warnings = upload(session, ticket, staff)
        desc = template_description(body.sections, images) if template else description(ticket, images)
        values = custom_values(fields, body.customer_id, body.customer_label, desc, (body.version_text or '').strip(),
                               body.version_id, body.extras)
        payload = {'subProductId': sp, 'moduleId': body.module_id, 'name': ticket.title, 'level': LEVELS[ticket.priority],
                   'responseEmail': handler, 'submitEmail': reporter, 'projectId': 0, 'customFieldValues': values}
        if files:
            payload['attachments'] = json.dumps(files, ensure_ascii=False)
        if mode == 'select':
            payload['findVersionId'] = body.version_id
        context = {'subProductId': sp, 'moduleId': body.module_id, 'name': ticket.title, 'level': LEVELS[ticket.priority],
                   'images': len(images), 'customer_id': body.customer_id, 'description_id': fields['description']['id'],
                   'customer_field_id': fields['customer']['id'], 'email': company_email(staff), 'handler': handler,
                   'actor_id': str(staff.id), 'notify': body.notify, 'description_chars': text_length(desc)}
        ticket.ep_submit_context = context
        session.commit()
        sent = True
        try:
            ep_id = catalog.call('POST', '/api/ticket/add', email=company_email(staff), json=payload, purpose='创建研发工单')
        except catalog.EpApiError as exc:
            # 只有 EP 明确拒绝版本必填时，才补 0 重试；超时等不重试。
            if mode in ('text', 'custom') and ('findVersionId' in exc.msg or '发现版本' in exc.msg) and ('必填' in exc.msg or '不能为空' in exc.msg):
                payload['findVersionId'] = 0
                ep_id = catalog.call('POST', '/api/ticket/add', email=company_email(staff), json=payload, purpose='创建研发工单')
            else:
                raise
        if isinstance(ep_id, bool) or not str(ep_id).isdigit() or int(ep_id) <= 0:
            raise ValueError('EP 未返回工单编号')
        ep_id = int(ep_id)
        elapsed = int((time.monotonic() - started) * 1000)
        notice = finish(session, ticket, ep_id, context, elapsed)
        return {'state': ticket.ep_submit_state, 'ep_number': ticket.ep_number, 'url': url(ticket.ep_number),
                'elapsed_ms': elapsed, 'warnings': warnings, 'notify': notice}
    except catalog.EpApiError as exc:
        session.rollback()
        session.get(Ticket, ticket_id).ep_submit_state = 'failed'
        session.commit()
        raise HTTPException(422, f'EP 返回错误：{exc.msg}') from None
    except HTTPException:
        session.rollback()
        session.get(Ticket, ticket_id).ep_submit_state = 'failed'
        session.commit()
        raise
    except Exception as exc:
        # 创建请求已发出且结果不明时，绝不能再创建。
        session.rollback()
        session.get(Ticket, ticket_id).ep_submit_state = 'unknown' if sent else 'failed'
        session.commit()
        if sent:
            return {'state': 'unknown'}
        raise HTTPException(422, client.safe(str(exc)) if isinstance(exc, client.EpError) else 'EP 请求失败') from None


def sync_email(session, ticket):
    """查 EP 用谁的邮箱：一键提单时的提交人，手工回填的用处理人。"""
    email = (ticket.ep_submit_context or {}).get('email')
    if not email and ticket.assignee_id:
        email = company_email(session.get(Staff, ticket.assignee_id))
    return email if email and EMAIL_RE.fullmatch(email.strip()) else None


def sync_state(session, ticket):
    email = sync_email(session, ticket)
    if not email:
        return
    asked = ticket.ep_id
    result = catalog.call('GET', '/api/ticket/get', email=email, params={'id': asked}, purpose='同步工单状态') or {}
    state = (result.get('ticket') or {}).get('state')
    name = result.get('stateName') or STATE_NAMES.get(state, str(state))
    if state is None:
        return
    # 查 EP 要一会儿：这期间有人改绑了 EP 单号，查到的是旧单的状态，不能记到新单上
    session.refresh(ticket, with_for_update=True)
    if ticket.ep_id != asked:
        session.rollback()
        return
    changed = ticket.ep_state_code != state
    if not changed and not (state in (3, 4) and ticket.status == 'wait_rd'):
        return
    first = ticket.ep_state_code is None
    ticket.ep_state_code, ticket.ep_status = state, name
    if first and state not in (3, 4, 8):
        # 手工回填的单子第一次同步只记下当前状态，不刷一条“状态变为新建”
        session.commit()
        return
    service.add_event(session, ticket, None, 'ep_status_changed', f'EP 状态变为 {name}', {'state': state})
    if state in (3, 4) and ticket.status == 'wait_rd':
        service.transition(session, ticket, 'to_reply', None)
    session.commit()


_last_sync = None
_sync_offset = 0


def sweep_ep(stamp):
    global _last_sync, _sync_offset
    with db.SessionLocal() as session:
        session.execute(update(Ticket).where(Ticket.ep_submit_state == 'submitting',
                        Ticket.ep_submit_at < stamp - timedelta(minutes=10)).values(ep_submit_state='unknown'))
        session.commit()
        # 建议的创建结果不明时只能由本人在建议列表核对，禁止按研发工单核查或释放重试。
        ids = list(session.scalars(select(Ticket.id).where(Ticket.kind != 'suggestion', Ticket.ep_submit_state == 'unknown',
            Ticket.ep_submit_at >= stamp - timedelta(minutes=30))))
    for ticket_id in ids:
        with db.SessionLocal() as session:
            try:
                ticket = session.get(Ticket, ticket_id)
                if ticket and ticket.ep_submit_state == 'unknown':
                    reconcile(session, ticket)  # 对不上的候选记在处理记录里，等同事确认
            except Exception:
                session.rollback()
                log.warning('EP 工单核查失败：%s', ticket_id)
    if _last_sync and stamp - _last_sync < timedelta(minutes=5):
        return
    _last_sync = stamp
    with db.SessionLocal() as session:
        query = select(Ticket.id).where(Ticket.ep_id.is_not(None), Ticket.status == 'wait_rd').order_by(Ticket.id)
        ids = list(session.scalars(query.offset(_sync_offset).limit(50)))
        if not ids and _sync_offset:
            _sync_offset = 0
            ids = list(session.scalars(query.limit(50)))
        _sync_offset = _sync_offset + len(ids) if len(ids) == 50 else 0
    for ticket_id in ids:
        with db.SessionLocal() as session:
            try:
                ticket = session.get(Ticket, ticket_id)
                if ticket and ticket.status == 'wait_rd':
                    sync_state(session, ticket)
            except Exception:
                session.rollback()
                log.warning('EP 工单状态同步失败：%s', ticket_id)
