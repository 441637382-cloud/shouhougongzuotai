"""EP 产品建议。只允许工作台已确认的子产品和操作人有权使用的实时目录。"""
import json
import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, update

from app import popo
from app.ep import catalog, client
from app.models import Ticket
from app.tickets import ep_match, ep_submit, service, views

# 数科产品目录中原知数、指标平台的名称明确要求使用有数 BI。
ROUTES = {'有数BI': 241, '知数': 241, '指标平台': 241, '数据中台': 240}
PRODUCTS = {241: '有数BI', 240: 'EasyData'}
META_ERRORS = (catalog.EpApiError, client.EpError, TypeError, ValueError, AttributeError, KeyError)


def route(ticket, staff):
    if ticket.kind != 'suggestion' or ticket.product not in ROUTES:
        raise HTTPException(422, '当前产品未配置建议路由')
    return ROUTES[ticket.product]


def _fields(sp, email, refresh):
    def load():
        rows = catalog.call('GET', '/api/subproduct/customfield/list4Advise', email=email,
                            params={'subProductId': sp}, purpose='读取建议必填字段')
        result = {'extras': []}
        for row in rows:
            key = row['fieldkey'].lower()
            if key in ('moduleid', 'level', 'responseuid', 'submituid', 'projectid'):
                continue
            if key == 'description':
                result['description'] = {'id': row['id']}
                continue
            if row['name'] != '客户' and str(row.get('required')) != '1':
                continue
            options = [{'id': x['id'], 'label': x.get('customlabel') or x['customvalue']}
                       for x in row.get('productCustomFieldValueVOList') or []]
            if str(row['type']) != '2' or not options:
                raise ValueError('存在不支持的建议必填项')
            field = {'id': row['id'], 'name': row['name'], 'options': options}
            if row['name'] == '客户':
                result['customer'] = field
            else:
                result['extras'].append(field)
        if not result.get('description') or not result.get('customer') or not any(
                x['name'] == '是否承诺时间' for x in result['extras']):
            raise ValueError('建议字段不完整')
        return result
    return catalog._cached(('advise-fields', sp, email), load, refresh)


def _projects(sp, email, refresh):
    def load():
        page = catalog.call('POST', '/api/project/listByPage', email=email, purpose='读取建议项目',
                            json={'productId': [144], 'subProductId': [sp], 'limit': 500, 'offset': 0})
        if len(page['list']) != int(page['totalCount']):
            raise ValueError('项目清单不完整')
        projects = [{'id': x['id'], 'name': x['title']} for x in page['list']
                    if x['product']['id'] == 144 and x['subProduct']['id'] == sp and x['title'].strip()
                    and x['statusName'] not in ('结项', '已结项', '已关闭', '已取消', '已归档')]
        if not projects or len(set(x['id'] for x in projects)) != len(projects):
            raise ValueError('项目不可用')
        return projects
    return catalog._cached(('advise-projects', sp, email), load, refresh)


def _modules(sp, email, refresh):
    def load():
        rows = catalog.call('POST', '/api/module/list', email=email, purpose='读取建议模块', json={'subProductId': sp})
        modules = []
        for row in rows:
            handler = row.get('responseUser') or {}
            module = row['productModule']
            modules.append({'id': module['id'], 'name': module['name'], 'default_handler_email': handler.get('email'),
                            'default_handler_name': handler.get('realname') or handler.get('nick')})
        if not modules:
            raise ValueError('建议模块为空')
        return modules
    return catalog._cached(('advise-modules', sp, email), load, refresh)


def customers(ticket, staff, query):
    try:
        fields = _fields(route(ticket, staff), ep_submit.company_email(staff), False)
        return catalog.rank_customers(fields['customer']['options'], query)
    except META_ERRORS:
        raise HTTPException(422, '建议客户目录读取失败，请稍后重试') from None


def missing(ticket):
    result = views.ep_draft(ticket)['missing']
    if not ticket.body.strip() or '待补充' in ticket.body:
        result.append('正文')
    if not ticket.title.strip() or '待补充' in ticket.title:
        result.append('标题')
    return list(dict.fromkeys(result))


def form(session, ticket, staff, refresh=False):
    sp, email = route(ticket, staff), ep_submit.company_email(staff)
    base = {'advise': True, 'revision': ticket.updated_at.isoformat(), 'submit_state': ticket.ep_submit_state, 'ep_number': ticket.ep_number}
    if missing(ticket):
        return {**base, 'supported': False, 'reason': '请先补齐' + '、'.join(missing(ticket))}
    try:
        fields = _fields(sp, email, refresh)
        projects, modules = _projects(sp, email, refresh), _modules(sp, email, refresh)
    except META_ERRORS:
        return {**base, 'supported': False, 'reason': '无法完整读取建议目录，请核实 EP 权限或稍后重试'}
    choices = catalog.rank_customers(fields['customer']['options'], ticket.customer)
    exact = [x for x in choices if x['label'] == ticket.customer]
    selected = exact[0] if len(exact) == 1 else None
    matches = [x for x in modules if x['name'] == ticket.module]
    module = matches[0] if len(matches) == 1 else {}
    images, files = [], []
    for a in ep_submit.attachments(session, ticket, staff):
        (images if a.is_image else files).append({'attachment_id': a.id, 'file_name': a.filename})
    return {**base, 'supported': True, 'reason': None, 'template': False,
            'target': {'sub_product_id': sp, 'name': PRODUCTS[sp], 'kind': '建议', 'options': []},
            'projects': projects, 'project_id': None, 'modules': modules, 'module_id': module.get('id'),
            'submitter_email': email, 'title': ticket.title, 'priority': ticket.priority,
            'level': ep_submit.LEVELS[ticket.priority], 'handler_email': module.get('default_handler_email'),
            'customer': {'query': ticket.customer, 'options': choices, 'selected': selected},
            'version': {'mode': 'text', 'label': '客户实际版本', 'value': ticket.customer_version, 'selected_id': None},
            'extras': [dict(x, selected_id=None) for x in fields['extras']],
            'description_html': ep_submit.description(ticket, [(f'/api/attachments/{x["attachment_id"]}', x['file_name'])
                                                                  for x in images]),
            'images': images, 'files': files, 'missing': []}


def _validate(session, ticket, staff, body):
    if ticket.ep_number or ticket.ep_submit_state not in (None, 'failed') or ticket.status != 'doing':
        raise HTTPException(409, '请先受理，已关联或提交结果尚未确认时不能再次提交')
    if not staff.can_own or not service.can_edit(session, ticket, staff):
        raise HTTPException(403, '无权提交建议')
    if ticket.updated_at.isoformat() != body.revision:
        raise HTTPException(409, '建议内容已更新，请刷新并重新核对')
    gaps = missing(ticket)
    if gaps:
        raise HTTPException(422, '请补充：' + '、'.join(gaps))
    sp, email = route(ticket, staff), ep_submit.company_email(staff)
    if body.ignore_duplicates or body.submit_email or body.sub_product_id not in (None, sp):
        raise HTTPException(422, '建议须按当前产品、登录人和查重结果提交')
    if body.version_text and body.version_text.strip() != ticket.customer_version.strip():
        raise HTTPException(422, '请先在工作台更新客户实际版本')
    try:
        handler = popo.normalize(body.handler_email)
    except ValueError:
        raise HTTPException(422, '请填写有效的建议负责人') from None
    try:
        fields = _fields(sp, email, True)
        projects = _projects(sp, email, True)
        modules = _modules(sp, email, True)
    except META_ERRORS:
        raise HTTPException(422, '无法重新核验建议目录，未提交') from None
    if body.module_id not in {m['id'] for m in modules}:
        raise HTTPException(422, '请选择本产品的有效建议模块')
    if body.project_id not in {p['id'] for p in projects}:
        raise HTTPException(422, '请选择本产品的有效项目')
    if (body.customer_id, body.customer_label) not in {(x['id'], x['label']) for x in fields['customer']['options']}:
        raise HTTPException(422, '请从 EP 选择正确的客户')
    if set(body.extras) != {x['id'] for x in fields['extras']}:
        raise HTTPException(422, '请核对全部建议必填选项')
    for x in fields['extras']:
        if body.extras[x['id']] not in {o['id'] for o in x['options']}:
            raise HTTPException(422, '请选择' + x['name'])
    images = [a for a in ep_submit.attachments(session, ticket, staff) if a.is_image]
    if len(images) > 10 or any(a.size > 10 * 1024 * 1024 for a in images):
        raise HTTPException(422, '建议最多附 10 张图片，每张不超过 10 MB，请调整后重试')
    return sp, email, handler, fields


def _verify(ident, context, desc, extras):
    """建议详情将描述和下拉值放在自定义字段关系中，不能只核对标题。"""
    try:
        data = catalog.call('GET', '/api/advise/get', email=context['email'], params={'id': ident}, purpose='回读建议')
        row = data['advise']
        checks = [('标识', row['id'] == ident and row['productid'] == 144 and row['isDeleted'] == 0),
                  ('子产品', row['subProductId'] == context['subProductId']),
                  ('标题', row['name'] == context['name']), ('模块', row['moduleid'] == context['moduleId']),
                  ('项目', str(row['projectId']) == str(context['projectId'])), ('优先级', row['level'] == context['level']),
                  ('负责人', data['responseUser']['email'].lower() == context['handler']),
                  ('报告人', data['submitUser']['email'].lower() == context['email'])]
        fields = {int(r['adviseCustomFieldRelation']['customfieldid']): r['adviseCustomFieldRelation']
                  for r in data['adviseCustomFieldRelationInfoList']}
        for fid, value in extras.items():
            checks.append(('客户或必填选项', str(fields.get(fid, {}).get('customfieldvalueid')) == str(value)))
        markup = fields.get(context['description_id'], {}).get('customvalue') or row.get('description') or ''
        checks.append(('正文与截图', markup == desc))
        if context['files']:
            checks.append(('附件数量', data.get('attachmentCount') == context['files']))
        return [name for name, ok in checks if not ok], (data.get('stateName') or '新建')[:16]
    except META_ERRORS:
        return ['详情未能完整回读'], '待核实'


def _claim(session, ticket, context):
    # 先持久化唯一提交尝试再上传，不在等待外部 API 时持有工作台行锁。
    changed = session.execute(update(Ticket).where(
        Ticket.id == ticket.id, Ticket.updated_at == ticket.updated_at, Ticket.kind == 'suggestion',
        Ticket.status == 'doing', Ticket.ep_number.is_(None), Ticket.ep_submit_state == ticket.ep_submit_state
    ).values(ep_submit_state='submitting', ep_submit_at=ep_submit.now(), ep_submit_context=context)).rowcount
    if not changed:
        raise HTTPException(409, '建议正在处理或已更新，请刷新')
    session.commit()
    session.refresh(ticket)


def _current(session, ticket, context):
    session.refresh(ticket, with_for_update=True)
    if (ticket.ep_number or ticket.ep_submit_state != 'submitting'
            or (ticket.ep_submit_context or {}).get('attempt') != context['attempt']):
        raise HTTPException(409, '建议状态已变化，请先核实 EP 结果')


def _release(session, ticket, context, state):
    session.rollback()
    _current(session, ticket, context)
    ticket.ep_submit_state = state
    if state == 'unknown':
        service.add_event(session, ticket, None, 'ep_reconcile', '建议提交结果不明，请核对同名建议，未自动重试')
    session.commit()


def submit(session, ticket, staff, body):
    started = time.monotonic()
    sp, email, handler, fields = _validate(session, ticket, staff, body)
    checked = ep_match.search(session, ticket, staff)
    if not checked['complete']:
        raise HTTPException(409, '查重未完成，未提交，请稍后重试')
    matches = checked['candidates']
    if (any(x['confidence'] != 'possible' for x in matches)
            or set(body.dismissed_matches) != {f"{x['kind']}-{x['id']}" for x in matches}):
        return {'duplicates': matches}
    context = {'attempt': str(uuid4()), 'name': ticket.title, 'actor_id': str(staff.id), 'email': email,
               'subProductId': sp, 'handler': handler, 'moduleId': body.module_id, 'projectId': body.project_id,
               'level': ep_submit.LEVELS[ticket.priority], 'description_id': fields['description']['id'],
               'dismissed': body.dismissed_matches}
    _claim(session, ticket, context)
    sent = False
    try:
        # 同客户同标题的另一张工作台记录也可能正在提交，或刚创建成功尚未进入 EP 搜索索引。
        peer = session.scalar(select(Ticket.id).where(
            Ticket.id != ticket.id, Ticket.kind == 'suggestion', Ticket.customer == ticket.customer,
            Ticket.title == ticket.title, Ticket.product.in_([p for p, i in ROUTES.items() if i == sp]),
            (Ticket.ep_number.is_not(None) | Ticket.ep_submit_state.in_(['submitting', 'unknown']))).limit(1))
        if peer:
            raise HTTPException(409, '工作台已有同客户同标题的关联或待核对提交，请先核实')
        images, files, warnings = ep_submit.upload(session, ticket, staff)
        if warnings:
            raise HTTPException(422, '附件未全部上传，建议未提交')
        desc = ep_submit.description(ticket, images)
        values = ep_submit.custom_values(fields, body.customer_id, body.customer_label, desc, '', extras=body.extras)
        payload = {'name': ticket.title, 'subproductid': sp, 'moduleid': body.module_id, 'level': context['level'],
                   'responseemail': handler, 'submitemail': email, 'projectId': str(body.project_id),
                   'description': desc, 'custom_field_values': values}
        if files:
            payload['attachments'] = json.dumps(files, ensure_ascii=False)
        # 再核验一次授权和本次尝试。落库后仅执行一次创建，超时、解析失败均禁止重放。
        session.rollback()
        _current(session, ticket, context)
        session.refresh(staff)
        if (ticket.status != 'doing' or ticket.kind != 'suggestion' or not staff.can_own
                or not service.can_edit(session, ticket, staff) or ep_submit.company_email(staff) != email):
            raise HTTPException(409, '建议状态或权限已变化，未提交')
        context.update(files=len(files), images=len(images), customer_id=body.customer_id)
        ticket.ep_submit_context = dict(context)
        session.commit()
        sent = True
        result = catalog.call('POST', '/api/advise/add', email=email, json=payload, purpose='创建产品建议')
        if isinstance(result, bool) or not str(result).isdigit() or int(result) < 1:
            raise ValueError('未收到建议编号')
        ident = int(result)
    except Exception as exc:
        # 明确的参数拒绝可修改后重提。网关与服务异常即使 HTTP 已返回也可能已落单。
        rejected = isinstance(exc, catalog.EpApiError) and str(exc.code) in {'400', '401', '402', '403', '422'}
        if sent and not rejected:
            _release(session, ticket, context, 'unknown')
            return {'state': 'unknown', 'ep_number': None}
        _release(session, ticket, context, 'failed')
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(422, 'EP 拒绝提交，请核实目录与权限' if rejected else '建议准备失败，未发送创建请求') from None
    differences, status = _verify(ident, context, desc, {**body.extras, fields['customer']['id']: body.customer_id})
    _current(session, ticket, context)
    number = f'Feedback-{ident}'
    ticket.ep_id = ticket.ep_state_code = None
    ticket.ep_submit_state = 'unverified' if differences else 'created'
    ep_submit.file_ticket(session, ticket, staff, number, status, handler)
    elapsed = int((time.monotonic() - started) * 1000)
    service.add_event(session, ticket, staff, 'ep_submitted', 'EP 建议已创建' + ('，待核对' if differences else '，已核对'),
                      {'verified': not differences, 'differences': differences, 'elapsed_ms': elapsed})
    session.commit()
    return {'state': ticket.ep_submit_state, 'ep_number': number, 'elapsed_ms': elapsed, 'notify': None,
            'warnings': differences, 'url': f'https://overmind-project.netease.com/v2/my_workbench/advisedetail/{number}'}
