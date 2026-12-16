"""按主键锁行，以及点发送撞上死锁时重来一次。

建议（suggestions）、发送任务（send_tasks）这两张表，加锁读（FOR UPDATE）和批量改（UPDATE … WHERE）一律按主键找行。
带条件的加锁语句在 MySQL 上会顺着优化器挑的索引一路锁过去：按「状态」找某个群的待处理建议，全库待处理的只有十几条时，
MySQL 走状态索引，把所有群的待处理建议连索引带行一起锁上。同一时刻别的群有人点发送：先按主键锁住自己那条建议，
再改状态（要动状态索引里它那一项），两边各等对方，MySQL 判死锁，回滚其中一边（12-16 早上点发送两次报错就是这样）。

做法：先不加锁按条件查出编号，再按主键、按编号从小到大锁这几行，锁到后按原条件再查一遍（期间可能被别人改了）。
测试里 tests/conftest.py 的 guard_row_locks 守着这条规则：两张表上不按主键的加锁读、批量改、删除会直接报错。
"""

import logging
import time

from sqlalchemy import Select, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

DEADLOCK_RETRIES = 3


def lock_ids(session: Session, ids_stmt: Select) -> list:
    """ids_stmt 是 select(某表.id)…（可以 join 别的表、带任意条件）。返回锁住、且锁住后仍符合条件的编号。"""
    pk = ids_stmt.selected_columns[0]
    found = set(session.scalars(ids_stmt))
    if not found:
        return []
    locked = list(session.scalars(select(pk).where(pk.in_(list(found))).order_by(pk).with_for_update()))
    still = set(session.scalars(ids_stmt.where(pk.in_(locked))))
    return [i for i in locked if i in still]


def lock_rows(session: Session, model, ids_stmt: Select) -> list:
    """同 lock_ids，返回按编号排好的对象（读的是锁住后的最新值）。"""
    ids = lock_ids(session, ids_stmt)
    if not ids:
        return []
    pk = ids_stmt.selected_columns[0]
    return list(session.scalars(select(model).where(pk.in_(ids)).order_by(pk)
                                .execution_options(populate_existing=True)))


def is_deadlock(exc: BaseException) -> bool:
    """数据库判了死锁、整个事务已回滚（MySQL 1213，PostgreSQL 40P01）。"""
    orig = getattr(exc, "orig", None)
    if orig is None:
        return False
    args = getattr(orig, "args", None) or ()
    return (bool(args) and args[0] == 1213) or getattr(orig, "sqlstate", None) == "40P01"


def retry_on_deadlock(session: Session, fn, *args, what: str = ""):
    """fn 在一个事务里做完（自己提交）。撞上死锁时库已整个回滚、什么都没写，回滚会话后重来，最多 DEADLOCK_RETRIES 次。
    只给提交前没有对外动作的操作用（点发送：真正发到群里在提交之后）。"""
    for attempt in range(1, DEADLOCK_RETRIES + 1):
        try:
            return fn(*args)
        except OperationalError as exc:
            if attempt == DEADLOCK_RETRIES or not is_deadlock(exc):
                raise
            session.rollback()
            log.warning("%s撞上数据库死锁，第 %d 次重来", what, attempt)
            time.sleep(0.05 * attempt)
