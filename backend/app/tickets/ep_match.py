"""产品建议查重。需求与建议分别检索，用户确认后仅关联工作台记录。"""
import difflib
import re
import unicodedata

from fastapi import HTTPException
from sqlalchemy import update

from app.ep import catalog, client
from app.models import Ticket
from app.tickets import ep_submit, service

_TYPES = {'Feature': 'requirement', 'Feedback': 'advise'}
_PAGE_SIZE = 50
_MAX_PAGES = 3
_TAG = re.compile(r'【[^】]*】|\[[^\]]*\]')
_ERRORS = (catalog.EpApiError, client.EpError, ValueError, TypeError, KeyError, AttributeError)


def _plain(text):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())


def _subject(text):
    return _TAG.sub('', text).strip() or text.strip()


def _topic(text):
    # 客户、版本、模块标签不参与相似度，避免两条相邻需求仅因标签相同而互相命中。
    return re.sub(r'需要|支持|能够|可以|希望|的', '', _plain(_subject(text)))


def _versions(text):
    return set(re.findall(r'(?i)(?<!\d)v?(\d+\.\d+(?:\.\d+)*)', text))


def _keywords(text):
    # 同一个动作、同一个英文术语可召回不同措辞的历史建议，但不作为直接命中。
    subject = unicodedata.normalize('NFKC', _subject(text)).casefold()
    words = set(re.findall(r'[a-z][a-z0-9]{2,}', subject))
    pairs = set(re.findall(r'(?=([\u3400-\u9fff]{2}))', subject))
    return words, pairs


def _match(ticket, name):
    customer = _plain(ticket.customer)
    # 客户字段可能是内部归口，客户名在标题末尾的复合标签中。
    named = bool(customer and customer in {
        _plain(part) for part in re.split(r'[【】\[\]，,、：:;；/\s]+', name)
    })
    a, b = _topic(ticket.title), _topic(name)
    if not a or not b:
        return None
    if not named:
        # 同题但未核实客户时不能高置信。其他客户的带标签标题不列为本客户的候选。
        if _plain(ticket.title) == _plain(name) or (a == b and not _TAG.search(name)):
            return 'possible', '事项相同，标题未核实客户'
        return None
    if a == b:
        local = _versions(ticket.title) or _versions(ticket.customer_version)
        remote = _versions(name)
        if local and remote and local != remote:
            return 'possible', '客户和事项相同，版本不同，请核对'
        return 'high', '标题中客户和事项一致'
    short, long = sorted((a, b), key=len)
    if len(short) >= 5 and short in long:
        return 'possible', '标题包含客户和相同事项，请核对范围'
    if (min(len(a), len(b)) >= 4 and a[-2:] == b[-2:]
            and difflib.SequenceMatcher(None, a, b).ratio() >= .6):
        return 'possible', '标题包含客户，事项相近，请核对范围'
    words, pairs = _keywords(ticket.title)
    other_words, other_pairs = _keywords(name)
    if words & other_words and pairs & other_pairs:
        return 'possible', '客户和部分主题词相同，请核对具体诉求'
    return None


def _access(session, ticket, staff):
    from app.tickets import ep_advise
    unassigned = ticket.status == 'new' and ticket.assignee_id is None
    if (not staff.can_own or not service.can_view(session, ticket, staff)
            or not (unassigned or service.can_edit(session, ticket, staff))):
        raise HTTPException(403, '没有权限关联此建议')
    if ticket.kind != 'suggestion' or ticket.status not in service.OPEN:
        raise HTTPException(409, '仅未办结的产品建议可匹配 EP')
    email = ep_submit.company_email(staff)
    if not email:
        raise HTTPException(422, ep_submit.NO_EMAIL)
    return ep_advise.route(ticket, staff), email


def _valid(row, sp):
    if (not isinstance(row, dict) or str(row.get('productid')) != '144'
            or str(row.get('subProductId')) != str(sp)
            or not re.fullmatch(r'[1-9][0-9]{0,14}', str(row.get('id')))
            or not isinstance(row.get('name'), str) or not row['name'].strip()):
        raise ValueError('EP 记录不完整或跨产品')


def _rows(kind, sp, email, term):
    seen = set()
    total = None
    for page in range(_MAX_PAGES):
        result = catalog.call('POST', f'/api/{_TYPES[kind]}/listByPage/v2', email=email, purpose='产品建议查重',
                              json={'subProductId': [sp], 'name': term, 'offset': page * _PAGE_SIZE, 'limit': _PAGE_SIZE})
        count, rows = result['totalCount'], result['list']
        if (not str(count).isdigit() or not isinstance(rows, list) or len(rows) > _PAGE_SIZE
                or (total is not None and int(count) != total)):
            raise ValueError('EP 分页异常')
        total = int(count)
        for row in rows:
            _valid(row, sp)
            ident = int(row['id'])
            if row.get('issueId') != f'{kind}-{ident}':
                raise ValueError('EP 类型或编号不符')
            if ident in seen:
                raise ValueError('EP 分页重复')
            seen.add(ident)
            yield row
        if len(seen) == total:
            return
        if len(rows) != _PAGE_SIZE or len(seen) > total:
            break
    raise ValueError('EP 查重不完整')


def search(session, ticket, staff):
    sp, email = _access(session, ticket, staff)
    terms = dict.fromkeys(t for t in (ticket.customer.strip(), _subject(ticket.title)) if t)
    matches = {}
    try:
        if not terms or not _topic(ticket.title):
            raise ValueError('缺少主题')
        for kind, endpoint in _TYPES.items():
            for term in terms:
                for row in _rows(kind, sp, email, term):
                    name, ident = row['name'], int(row['id'])
                    score = _match(ticket, name)
                    if not score:
                        continue
                    key = kind, ident
                    if key in matches and matches[key]['name'] != name:
                        raise ValueError('EP 标题已变更')
                    confidence, reason = score
                    matches[key] = {
                        'kind': kind, 'id': ident, 'name': name, 'state_name': row.get('stateName') or '',
                        'url': f'https://overmind-project.netease.com/v2/my_workbench/{endpoint}detail/{kind}-{ident}',
                        'confidence': confidence, 'reason': reason,
                    }
    except _ERRORS:
        return {'complete': False, 'candidates': [], 'reason': 'EP 需求或建议查重未完成，请重试或人工核对'}
    rows = sorted(matches.values(), key=lambda r: (r['kind'] != 'Feature', r['confidence'] != 'high', -r['id']))
    return {'complete': True, 'candidates': rows, 'reason': ''}


def link(session, ticket, staff, kind, ident, name):
    sp, email = _access(session, ticket, staff)
    state, stamp = ticket.ep_submit_state, ticket.updated_at
    if ticket.status != 'doing':
        raise HTTPException(409, '请在受理后关联建议')
    if ticket.ep_number or state not in (None, 'failed', 'unknown'):
        raise HTTPException(409, '建议已关联或正在提交，请刷新')
    if kind not in _TYPES or type(ident) is not int or ident <= 0:
        raise HTTPException(422, '无效的 EP 类型或编号')
    if state == 'unknown' and (kind != 'Feedback' or name != (ticket.ep_submit_context or {}).get('name')):
        raise HTTPException(409, '提交结果待核查，仅可核对原提交的同名建议')
    checked = search(session, ticket, staff)
    if not checked['complete']:
        raise HTTPException(409, checked['reason'])
    if not any(r['kind'] == kind and r['id'] == ident and r['name'] == name for r in checked['candidates']):
        raise HTTPException(409, '所选记录已变化或不在当前候选中，请重新核对')
    endpoint = _TYPES[kind]
    try:
        detail = catalog.call('GET', f'/api/{endpoint}/get', params={'id': ident}, email=email, purpose='核对 EP 关联')
        row = detail[endpoint]
        _valid(row, sp)
        if int(row['id']) != ident or row['name'] != name or str(row.get('isDeleted')) != '0':
            raise ValueError('EP 详情不一致')
        status = detail.get('stateName') or ''
        if not isinstance(status, str) or len(status) > 16:
            raise ValueError('异常状态')
    except _ERRORS:
        raise HTTPException(409, '无法核实所选 EP 记录的最新详情，请重新核对') from None

    # 不在访问 EP 期间持有工单行锁。写入时仅接受查重前的原状态，防止与提交、修改、回填互相覆盖。
    claimed = session.execute(update(Ticket).where(
        Ticket.id == ticket.id, Ticket.updated_at == stamp, Ticket.ep_number.is_(None),
        Ticket.ep_submit_state == state, Ticket.kind == 'suggestion', Ticket.status == 'doing'
    ).values(ep_submit_state='linked', ep_id=None, ep_state_code=None)).rowcount
    if not claimed:
        raise HTTPException(409, '建议已变化，请刷新后重新核对')
    session.refresh(ticket)
    if (sp, email) != _access(session, ticket, staff):
        raise HTTPException(409, '建议归属已变化，请重新核对')
    ep_submit.file_ticket(session, ticket, staff, f'{kind}-{ident}', status)
