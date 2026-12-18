"""区分先接住、追问和真正的答复。很短的「不支持」也可能是完整的答案。"""

import logging
import re
from collections import defaultdict
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import Suggestion, SuggestionStatus, SyncCursor

log = logging.getLogger(__name__)

# 「好的，收到」「收到，谢谢」「嗯嗯好的」这类几个词连着说的也只是接住。每个词只认一个字形、靠外层重复，语气字里不放「哈」，
# 不写「嗯+」「好的?」，免得同一串字有多种拆法、对不上时回溯很久。
ACK = re.compile(r"(?:(?:好嘞|好滴|好|嗯|收到|ok|k|行|可以|谢谢|感谢|不客气|客气了|没事|哈|呵)"
                 r"(?:您|你)?[的啦呀啊呢哦哒了]*)+", re.I)
# 只认「我方接下来去做」的说法。「您刷新后再看下」是在教客户操作，「我看了下，是已知问题」已经答了，都不算先稳住。
HOLD = re.compile(r"稍等|等一下|等下|马上|在看|在查|处理中|稍后|晚点|尽快|转给|拉.*(?:同事|研发)|"
                  r"(?:我|我们|这边|咱们)(?:这边)?(?:先|再|马上|去|帮您)?"
                  r"(?:看|查|确认|核实|排查|问|跟进|反馈|同步|处理|联系|远程)(?![了过])|"
                  r"帮您(?:看|查|问|确认|反馈|跟进|处理)(?![了过])")
ASK = re.compile(r"[?？]|请提供|提供一下|发一下|发下|截图|截个图|日志|版本号|哪个|哪里|什么版本|是否|是不是|"
                 r"有没有|能不能|方便|麻烦.*(?:发|提供|看)|具体")
ACK_KINDS = ("ack", "hold")
BACKFILL_KEY = "adoption_ops_backfill"


def plain_text(text: str) -> str:
    # 工作台发送时已经按名单去掉了 @，群里直接说的话和旧记录没有名单。
    return re.sub(r"@[^\s，。！？、；：,!?;:]+\s*", "", text or "").strip()


def kind_of(text: str) -> Literal["answer", "ack", "hold", "ask"]:
    text = plain_text(text)
    words = re.sub(r"[\W_]+", "", re.sub(r"\[[^\]\n]*\]", "", text))
    if not words or ACK.fullmatch(words):
        return "ack"
    if len(text) <= 40 and HOLD.search(text):
        return "hold"
    if len(text) <= 60 and ASK.search(text):
        return "ask"
    return "answer"


def backfill_once(session: Session) -> int:
    """只读分类需要的列，按主键分页。同一批里要改成相同值的合在一条 UPDATE 里。"""
    if session.get(SyncCursor, BACKFILL_KEY) is not None:
        return 0
    s = Suggestion
    stmt = (select(s.id, s.final_content, (s.content.is_not(None) & (s.content != "")).label("ready"), s.missed)
            .where(s.reply_kind.is_(None), s.status.in_((SuggestionStatus.ADOPTED, SuggestionStatus.EDITED)),
                   s.final_content.is_not(None), s.final_content != "").order_by(s.id).limit(500))
    last, count = None, 0
    while True:
        rows = session.execute(stmt if last is None else stmt.where(s.id > last)).all()
        if not rows:
            break
        batches = defaultdict(list)
        for row in rows:
            kind = kind_of(row.final_content)
            clear = (kind != "answer" or not row.ready) and row.missed in ("own", "rewritten")
            batches[kind, row.ready, clear].append(row.id)
        for (kind, ready, clear), ids in batches.items():
            values = dict(reply_kind=kind, ai_ready=ready, updated_at=s.updated_at)
            if kind in ACK_KINDS:
                values.update(ack_content=s.final_content, acked_at=s.handled_at, acked_by=s.handled_by,
                              adoption=None, adoption_score=None)
            if clear:
                values.update(missed=None, missed_by=None, missed_at=None)
            session.execute(update(s).where(s.id.in_(ids)).values(**values).execution_options(synchronize_session=False))
        count += len(rows)
        last = rows[-1].id
    session.add(SyncCursor(key=BACKFILL_KEY, value=str(count)))
    session.commit()
    if count:
        session.expire_all()  # 批量改没有同步会话里已经读出的对象
    log.info("补记历史回复类型和 AI 是否来得及 %d 条", count)
    return count
