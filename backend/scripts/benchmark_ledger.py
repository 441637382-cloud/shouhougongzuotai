"""在 backend 下 python -m scripts.benchmark_ledger。只用临时 SQLite，不读实际连接。"""
import os
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from time import perf_counter

os.environ.update(APP_ENV_FILE="", DATABASE_URL="sqlite://", CUSTOMER_DB_CONFIG_FILE="", OPS_TASK_DB_CONFIG_FILE="")
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import sessionmaker

from app import db
from app.config import settings
from app.metrics import issues, ledger, ledger_match
from app.metrics.common import Period, midnight
from app.models import CustomerIssueLedger as L, CustomerProfile, ServiceRecord
from app.tickets.worktime import BEIJING


def run(folder):
    settings.customer_db_config_file = settings.ops_task_db_config_file = ""
    ledger_match.labeling._provider = lambda: None
    db.engine = create_engine(f"sqlite:///{folder}/test.sqlite")
    db.SessionLocal = sessionmaker(bind=db.engine, autoflush=False, expire_on_commit=False)
    db.Base.metadata.create_all(db.engine)
    end = datetime.now(BEIJING).date()
    period = Period(end - timedelta(days=364), end)
    names = [f"模拟{i:03}" for i in range(606)]
    with db.SessionLocal() as s:
        s.add_all(CustomerProfile(name=n) for n in names)
        s.commit()
        for start in range(0, 190000, 750):
            work, records = [], []
            for i in range(start, min(start + 750, 190000)):
                name = names[0 if i % 20 == 0 else 1 + i % 605]
                served = end - timedelta(days=(i * 37 + i // 365) % 365)
                if i >= 135000:
                    records.append(dict(id=i, customer_name=name, chat_id="", served_on=served.isoformat(),
                                        description="数据源连接异常", category="产品排查"))
                else:
                    source = "task" if i < 1000 else "workhour"
                    work.append(dict(id=f"{source}:{i}", customer=name, customer_raw=name,
                                     source=source, served_on=served, happened_at=midnight(served), counted=True,
                                     summary="调度任务运行失败", original_summary="调度任务运行失败",
                                     handler="模拟人员", category="任务排查", status="未登记", match_pending=True))
            if work:
                s.execute(insert(L), work)
            if records:
                s.execute(insert(ServiceRecord), records)
            s.commit()
    ledger.sweep()
    ledger_match.sweep()
    for _ in range(3):
        with db.SessionLocal() as s:
            start = perf_counter()
            result = issues.customer_list(s, period, "")["customers"]
            mid = perf_counter()
            preview = issues.preview(s, period, result[0]["customer"])
            stop = perf_counter()
            assert sum(r["issues"] + r["records"] for r in result) == 190000
        assert not ledger.sweep()
        local = perf_counter()
        assert not ledger_match.sweep()
        done = perf_counter()
        print(len(result), len(preview["items"]), "list/preview/local/match/combined ms",
              *[round(v * 1000, 1) for v in (mid-start, stop-mid, local-stop, done-local, done-stop)])
    db.engine.dispose()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        run(folder)
