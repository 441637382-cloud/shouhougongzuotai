import asyncio
import contextlib
import logging
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from app import answered, auth, blind, customers, db, duty_roster, monitor, reach, routing, sensitive
from app.ai import auto_review, converge, evaluate, eval_refresh, reply_kind, similar, worker
from app.api import (assist, attachments, candidates, colleague_accounts, sender_aliases, conversations, customers as customers_api,
                     evaluation, group_products, messages, metrics, reports, sending, sso, staff, stats, suggestions, usage, ops)
from app.channels.wecom import router as wecom_router
from app.channels.feishu import listener
from app.api import blind as blind_api
from app.api import feishu as feishu_api
from app.api import popo as popo_api
from app.api import dingtalk as dingtalk_api
from app.channels.wecom.archive import get_syncer
from app import send_queue
from app.config import settings
from app.models import EvalCase, EvalRun, SyncCursor
from app.ops_support import scheduler as ops_scheduler
from app.ops_repurchase import scheduler as repurchase_scheduler
from app.api import repurchase, popo_relay, internal_ops, tickets, ep, upgrades, monitor as monitor_api, portal as portal_api, help_videos as help_videos_api
from app.renewals import api as renewals_api
from app.api import live as live_api
from app.api import cli as cli_api
from app.ep import queue as ep_queue
from app.db import init_db
from app.tickets import sla as ticket_sla, sweep as ticket_sweep
from app.metrics import labeling, ledger, ledger_match, worklog

log = logging.getLogger(__name__)


ARCHIVE_RETRY_SECONDS = 30  # 拉取出错（网络断了、IP 不在白名单等）后隔多久再试，免得每几秒刷一屏错误日志


async def _poll_wecom_archive() -> None:
    """定时拉取企业微信会话存档（回调通知之外的兜底）。"""
    while True:
        wait = settings.wecom_archive_poll_interval
        try:
            syncer = get_syncer()
            if syncer is not None:
                await asyncio.to_thread(syncer.sync_once)
                monitor.note_ok("wecom_archive")
        except Exception as exc:  # noqa: BLE001  配置错误或网络问题时记录日志，稍后重试
            log.exception("会话存档拉取失败")
            monitor.note_error("wecom_archive", exc)
            wait = max(wait, ARCHIVE_RETRY_SECONDS)
        await asyncio.sleep(wait)


async def _poll_feishu():
    from app.channels.feishu import usage
    from app.channels.feishu.sync import due, reconcile
    ticks = 0
    while True:
        try:
            if due():
                await asyncio.to_thread(reconcile)
        except Exception:
            log.exception("飞书对账失败")
        ticks += 1
        if ticks % 12 == 0:
            try:
                await asyncio.to_thread(usage.flush)
            except Exception:
                log.exception("飞书接口用量没写进库，下一分钟再写")
        await asyncio.sleep(5)  # 只是看看到没到时间，不联网


async def _poll_dingtalk():
    from app.channels.dingtalk.media import repair_text_media
    from app.channels.dingtalk.sync import poll, reconcile
    import time
    try:
        await asyncio.to_thread(repair_text_media)
    except Exception:
        log.exception("补钉钉存成原文的图片、文件失败")
    last_reconcile = 0.0
    while True:
        try:
            if not last_reconcile or time.monotonic() - last_reconcile >= max(settings.dingtalk_reconcile_minutes, 1) * 60:
                await asyncio.to_thread(reconcile)
                last_reconcile = time.monotonic()
            else:
                await asyncio.to_thread(poll)
        except Exception:
            log.exception("钉钉同步失败")
        await asyncio.sleep(max(settings.dingtalk_poll_seconds, 1))
        try:
            await asyncio.to_thread(send_queue.resume_dingtalk)
        except Exception:
            log.exception("继续查询钉钉发送结果失败")


async def _auto_review() -> None:
    """定时处理候选知识分级审核：观察到期的定下自动收录还是转人工，检查失败的重试。"""
    while True:
        await asyncio.sleep(max(settings.auto_review_sweep_seconds, 30))
        try:
            await asyncio.to_thread(auto_review.sweep)
            monitor.note_ok("auto_review")
        except Exception as exc:  # noqa: BLE001  数据库连不上等，下一轮再试
            log.exception("候选知识自动审核出错")
            monitor.note_error("auto_review", exc)


def _eval_schedule_once(now=None):
    """补题完成后再考虑本周评测；已有评测时留到下次。"""
    now = eval_refresh.aware(now) if now else datetime.now(eval_refresh.BEIJING)
    now = now.astimezone(eval_refresh.BEIJING)
    with db.SessionLocal() as session:
        name = settings.eval_rolling_set
        if not session.scalar(select(EvalCase.id).where(EvalCase.set_name == name, EvalCase.active.is_(True)).limit(1)):
            return
        evaluate.lock_set(session, name)
        cursor = session.get(SyncCursor, "eval_refresh")
        try:
            last = datetime.fromisoformat(cursor.value).astimezone(eval_refresh.BEIJING) if cursor else None
        except ValueError:
            last = None
        needs_refresh = settings.eval_rolling_enabled and (not last or last.date() != now.date())
        if needs_refresh and now.hour >= settings.eval_refresh_hour:
            eval_refresh.refresh(session, now=now)
            evaluate.lock_set(session, name)
            needs_refresh = False
        due = (now - timedelta(days=now.weekday()) + timedelta(days=settings.eval_weekly_weekday)).replace(
            hour=settings.eval_weekly_hour, minute=0, second=0, microsecond=0)
        if not settings.eval_weekly_enabled or now < due or needs_refresh:
            return
        already = session.scalar(select(EvalRun.id).where(EvalRun.set_name == name,
            EvalRun.started_by == "每周自动评测", EvalRun.started_at >= due).limit(1))
        active = session.scalar(select(EvalRun.id).where(EvalRun.status.in_(evaluate.ACTIVE)).limit(1))
        if not already and not active:
            evaluate.start(session, name, None, "每周自动评测", "每周自动评测")


async def _eval_schedule():
    while True:
        try:
            await asyncio.to_thread(_eval_schedule_once)
            monitor.note_ok("eval_schedule")
        except Exception as exc:  # noqa: BLE001
            log.exception("滚动题库定时任务出错")
            monitor.note_error("eval_schedule", exc)
        await asyncio.sleep(600)


async def _ticket_sweep() -> None:
    while True:
        await asyncio.sleep(max(settings.ticket_sweep_seconds, 1))
        try:
            await asyncio.to_thread(ticket_sweep.sweep)
            monitor.note_ok("ticket_sweep")
        except Exception as exc:
            log.exception("工单巡检出错")
            monitor.note_error("ticket_sweep", exc)


async def _metrics_sweep() -> None:
    while settings.metrics_label_seconds > 0:
        await asyncio.sleep(settings.metrics_label_seconds)
        try:
            await asyncio.to_thread(labeling.sweep)
        except Exception:
            log.exception("整理会话问题出错")
        for step in (ledger.sweep, ledger_match.sweep):
            try:
                result = await asyncio.to_thread(step)
                if step is ledger.sweep and result.get("aliases_failed"):
                    break
            except Exception as exc:
                log.warning("客户问题巡检失败：%s", sensitive.trace(exc))
        try:  # 运营指标、客户问题清单默认那两份先算好，每天第一次打开不用等
            await asyncio.to_thread(metrics.warm)
        except Exception:
            log.exception("预算运营指标出错")


async def _upgrade_sweep() -> None:
    while True:
        await asyncio.sleep(max(settings.upgrade_sync_seconds, 1))
        try:
            await asyncio.to_thread(upgrades.sweep)
            monitor.note_ok("upgrade_sweep")
        except Exception as exc:
            log.exception("升级申请同步出错")
            monitor.note_error("upgrade_sweep", exc)


async def _sync_customers() -> None:
    """定时从售后系统、运维门户只读同步客户档案。"""
    while True:
        if settings.customer_db_config_file:
            try:
                await asyncio.to_thread(customers.sync_once, raise_source_error=True)
                monitor.note_ok("customers_sync")
            except customers.SourceError as exc:
                log.exception("客户档案同步出错")
                monitor.note_error("customers_sync", exc)
            except Exception as exc:
                log.warning("客户档案同步出错：%s", sensitive.trace(exc))
                monitor.note_error("customers_sync", RuntimeError(type(exc).__name__))
        if settings.ops_task_db_config_file:
            try:
                if await asyncio.to_thread(worklog.sync_once) is None:
                    raise RuntimeError("工时来源暂时不可用")
                monitor.note_ok("worklog_sync")
            except Exception:
                monitor.note_error("worklog_sync", RuntimeError("工时同步失败"))
        await asyncio.sleep(max(settings.customer_sync_minutes, 5) * 60)


async def _ledger_daily():
    from app.tickets.worktime import BEIJING

    while True:
        now = datetime.now(BEIJING)
        start = now.replace(hour=3, minute=30, second=0, microsecond=0)
        if start <= now:
            start += timedelta(days=1)
        await asyncio.sleep((start - now).total_seconds())
        try:
            await asyncio.to_thread(ledger.reconcile)
        except Exception as exc:
            log.warning("客户问题每日核对失败：%s", sensitive.trace(exc))


def _fill_owners_once() -> int:
    from app import knowledge_owners
    from app.ops_support import assignments

    def fetch():
        data = assignments.fetch(settings.ops_task_db_config_file)
        try:
            groups = assignments.fetch_group_customers(settings.ops_task_db_config_file)
        except assignments.AssignmentError:
            groups = {}  # 群对照读不了时只按客户档案对上的客户
        return data["assignments"], groups

    with db.SessionLocal() as session:
        filled = knowledge_owners.autofill(session, fetch)
    try:
        with db.SessionLocal() as session:
            bound = knowledge_owners.team_autofill(
                session, lambda: assignments.fetch_ops(settings.ops_task_db_config_file),
                lambda: assignments.fetch_group_customers(settings.ops_task_db_config_file),
                lambda: assignments.fetch(settings.ops_task_db_config_file)["assignments"])
        if bound:
            log.info("按任务表给 %d 个群绑了各组负责人", bound)
    except assignments.AssignmentError:
        log.warning("按任务表绑各组负责人：任务表读不了，下一轮再试")
    return filled


def _assign_waiting_once() -> int:
    with db.SessionLocal() as session:
        # 先查好收件人名单里没有接入的号的群的企业微信成员名单：群列表直接用，不在页面请求里现查
        try:
            reach.refresh(session)
        except Exception:  # noqa: BLE001  查不成照旧显示，不耽误分配
            session.rollback()
            log.exception("查没接入的号的群的成员名单出错")
        try:
            duty_roster.refresh(session)  # 十分钟一次；分人时只看缓存
        except Exception:  # noqa: BLE001  取不到照原来的规则分
            session.rollback()
            log.exception("读值班排班出错")
        return routing.assign_waiting(session)


async def _route_waiting() -> None:
    """会话没人接的两种情况定时补：新群还没负责人（按任务表补，几分钟一次）；
    没负责人的群来消息时没人在线、或刚补上负责人（每分钟按分流规则再分一次）。"""
    last_fill = None
    while True:
        fill_every = settings.owner_autofill_minutes * 60
        if settings.ops_task_db_config_file and fill_every > 0 and (
                last_fill is None or asyncio.get_running_loop().time() - last_fill >= fill_every):
            last_fill = asyncio.get_running_loop().time()
            try:
                filled = await asyncio.to_thread(_fill_owners_once)
                if filled:
                    log.info("按任务表给 %d 个新群补了群负责人", filled)
                monitor.note_ok("owners_fill")
            except Exception as exc:  # noqa: BLE001  任务表连不上等，下一轮再试
                log.exception("按任务表补群负责人出错")
                monitor.note_error("owners_fill", exc)
        try:
            moved = await asyncio.to_thread(_assign_waiting_once)
            if moved:
                log.info("分出去 %d 个等着的会话", moved)
            monitor.note_ok("route_waiting")
        except Exception as exc:  # noqa: BLE001
            log.exception("分配等着的会话出错")
            monitor.note_error("route_waiting", exc)
        await asyncio.sleep(max(settings.waiting_assign_seconds, 10))


def _auto_colleagues_once() -> int:
    from app import colleagues

    with db.SessionLocal() as session:
        return len(colleagues.auto_mark(session))


async def _auto_colleagues() -> None:
    """定时自动认出用个人微信在客户群里说话的同事（启动 20 秒后先跑一次）。"""
    await asyncio.sleep(20)
    while True:
        try:
            await asyncio.to_thread(_auto_colleagues_once)
        except Exception:  # noqa: BLE001  数据库连不上等，下一轮再试
            log.exception("自动识别同事的个人微信出错")
        await asyncio.sleep(max(settings.colleague_auto_minutes, 1) * 60)


def _sync_friends_once() -> None:
    from app.channels.wecom import friends

    with db.SessionLocal() as session:
        wanted = friends.accounts(session)
        counts = friends.sync(session)
    if counts is None:
        raise RuntimeError("会话存档没启用，查不了企业微信好友")
    missed = [name for account, name in wanted.items() if account not in counts]
    if missed:
        raise RuntimeError(f"{'、'.join(missed)} 的好友名单没查成（企业微信接口出错，见后台日志）")


async def _sync_wecom_friends() -> None:
    """定时同步发送号的企业微信好友名单（启动 30 秒后先跑一次）。"""
    await asyncio.sleep(30)
    while True:
        try:
            await asyncio.to_thread(_sync_friends_once)
            monitor.note_ok("wecom_friends")
        except Exception as exc:  # noqa: BLE001  企业微信接口出错等，下一轮再试
            log.exception("同步企业微信好友名单出错")
            monitor.note_error("wecom_friends", exc)
        await asyncio.sleep(max(settings.wecom_friends_sync_minutes, 1) * 60)


def configure_ops_logging():
    # app.ep：每次调 EP 的一行摘要（用途、路径、状态码、耗时）要进容器日志，出问题时靠它排查
    for name in ("app.ops_support", "app.ops_repurchase", "app.ep", "app.main", "app.colleagues", "app.monitor", "app.cards_sync",
                 "app.gc_watch", "app.reach", "app.ai.latency"):
        logger = logging.getLogger(name)
        if not any(getattr(h, "_ops_stdout", False) for h in logger.handlers):
            handler = logging.StreamHandler(sys.stdout)
            handler._ops_stdout = True
            handler.setLevel(logging.INFO)
            logger.addHandler(handler)
        else:
            next(h for h in logger.handlers if getattr(h, "_ops_stdout", False)).stream = sys.stdout
        logger.setLevel(logging.INFO)
        logger.propagate = False


async def _popo_subscriptions():
    """每小时和泡泡平台对一遍群订阅：收过消息的群都订上全部消息，掉了的补订。"""
    from app.channels.popo import sync as popo_sync
    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.to_thread(popo_sync.reconcile_subscriptions)
        except Exception:
            log.exception("泡泡群订阅对账失败")
        await asyncio.sleep(3600)


async def _blind_review():
    from app.tickets.worktime import BEIJING

    while True:
        try:
            await asyncio.to_thread(blind.check_week)
        except Exception:
            log.exception("每周盲评抽样失败")
        # 启动时补漏，之后对齐整点，周一 9 点不用再等一小时。
        now = datetime.now(BEIJING)
        next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        await asyncio.sleep((next_hour - now).total_seconds())


async def _ep_sweep():
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(ep_queue.sweep)
        except Exception:
            log.exception("EP 任务清理失败")


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_ops_logging()
    if settings.ops_popo_relay_url and not settings.ops_popo_relay_url.startswith("http://"):
        log.warning("POPO 回调地址必须以 http:// 开头，回调已关闭。")
    init_db()
    with db.SessionLocal() as session:
        auth.seed_teams(session)
        reply_kind.backfill_once(session)
        answered.backfill_once(session)  # 上线前积下的、我方已在群里回过的客户消息补标已回复（只跑一次）
        # 接入的企业微信号都不在的群里已经开着的会话（12-08 上线前分出去的）：结束（只跑一次）
        ended = reach.release_once(session)
        if ended:
            log.info("结束了 %d 个开在没接入企业微信号的群里的会话", ended)
        routing.backfill(session)
        sso.backfill_emails(session)  # 团队设置里邮箱空着、绑了网易账号的成员补上网易账号的邮箱
        # 12-17 工单时限改成 P0 当天、P1 当天响应一周解决、P2 当月：未结的工单按新规则重算一次（只跑一次）
        rebased = ticket_sla.rebase_once(session)
        if rebased:
            log.info("按新时限规则重算了 %d 张未结工单", rebased)
        moved = blind.realign_once(session)
        if moved:
            log.info("这周还没评的盲评按产品线重新分了 %d 条", moved)
    # 重启前没生成完的建议重新生成；接入 embedding 之前、或隧道断开期间发出的回复，补存相似问答向量
    worker.resume_pending()
    worker.submit(similar.backfill)
    worker.submit(converge.backfill_once)  # 上线前就攒了好几轮待回复的群，AI 收敛一次（只跑一次，后台跑）
    worker.submit(send_queue.remember_former_accounts_once)  # 补记发送电脑换号前的企业微信号（只跑一次，后台跑）
    evaluate.resume()  # 重启前没跑完的评测接着跑
    tasks = []
    from app.channels.feishu.client import apps as feishu_apps
    if feishu_apps():
        listener.start()
        send_queue.resume_feishu()
        tasks.append(asyncio.create_task(_poll_feishu()))
    if settings.popo_channel_enabled:
        send_queue.resume_popo()
        tasks.append(asyncio.create_task(_popo_subscriptions()))
    if settings.dingtalk_enabled:
        from app.channels.dingtalk import listener as ding_listener
        await asyncio.to_thread(ding_listener.start)
        send_queue.resume_dingtalk()
        tasks.append(asyncio.create_task(_poll_dingtalk()))
    if settings.blind_review_enabled:
        tasks.append(asyncio.create_task(_blind_review()))
    tasks.append(asyncio.create_task(_ticket_sweep()))
    if settings.metrics_label_seconds > 0:
        tasks.append(asyncio.create_task(_metrics_sweep()))
    if settings.upgrade_sync_seconds > 0:
        tasks.append(asyncio.create_task(_upgrade_sweep()))
    tasks.append(asyncio.create_task(_ep_sweep()))
    if settings.eval_rolling_enabled or settings.eval_weekly_enabled:
        tasks.append(asyncio.create_task(_eval_schedule()))
    if settings.wecom_archive_enabled and settings.wecom_archive_poll_interval > 0:
        tasks.append(asyncio.create_task(_poll_wecom_archive()))
    if settings.auto_review_enabled:
        tasks.append(asyncio.create_task(_auto_review()))
    tasks.append(asyncio.create_task(_ledger_daily()))
    if settings.customer_db_config_file or settings.ops_task_db_config_file:
        tasks.append(asyncio.create_task(_sync_customers()))
    if settings.ops_support_db_config_file:
        tasks.append(asyncio.create_task(ops_scheduler.run_interval_loop()))
    if settings.ops_repurchase_db_config_file:
        tasks.append(asyncio.create_task(repurchase_scheduler.run_interval_loop()))
    tasks.append(asyncio.create_task(_route_waiting()))
    if settings.wecom_archive_enabled and settings.wecom_contact_secret and settings.wecom_friends_sync_minutes > 0:
        tasks.append(asyncio.create_task(_sync_wecom_friends()))
    if settings.colleague_auto_minutes > 0:
        tasks.append(asyncio.create_task(_auto_colleagues()))
    if settings.cards_sync_dir:
        from app import cards_sync
        tasks.append(asyncio.create_task(cards_sync.loop()))
    if settings.monitor_enabled:
        tasks.append(asyncio.create_task(monitor.loop()))
    from app import gc_watch
    gc_watch.install()  # 启动时的对象冻结，之后的全量垃圾回收不再查它们；停顿长的记日志
    yield
    for task in tasks:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    listener.stop()
    if settings.dingtalk_enabled:
        from app.channels.dingtalk import listener as ding_listener
        ding_listener.stop()
    await ops_scheduler.shutdown()
    worker.shutdown()
    evaluate.shutdown()


app = FastAPI(title="售后技术支持工作台", version="0.1.0", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def _validation_logged(request: Request, exc: RequestValidationError):
    """填的内容被拒（422）时日志里记一行：哪个接口、哪一项、什么原因（不记填的内容）。
    12-11 建工单一上午全被拒，日志里只有 422 看不出是哪一项。"""
    fields = "；".join(f"{'.'.join(str(p) for p in e.get('loc', ())[1:]) or '-'} {e.get('type', '')}" for e in exc.errors()[:5])
    log.warning("请求内容被拒 %s %s：%s", request.method, request.url.path, fields)
    return await request_validation_exception_handler(request, exc)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 企业微信回调需返回纯文本，路由需在通用 /webhooks/{channel} 之前注册
app.include_router(wecom_router.router)
app.include_router(messages.router)
app.include_router(suggestions.router)
app.include_router(sending.router)
app.include_router(feishu_api.router)
app.include_router(popo_api.router)
app.include_router(dingtalk_api.router)
app.include_router(conversations.router)
app.include_router(group_products.router)
app.include_router(attachments.router)
app.include_router(staff.router)
app.include_router(colleague_accounts.router)
app.include_router(sender_aliases.router)
app.include_router(sso.router)
app.include_router(assist.router)
app.include_router(tickets.router)
app.include_router(upgrades.router)
app.include_router(candidates.router)
app.include_router(candidates.sync_router)
app.include_router(stats.router)
app.include_router(blind_api.router)
app.include_router(evaluation.router)
app.include_router(usage.router)
app.include_router(customers_api.router)
app.include_router(ops.router)
app.include_router(metrics.router)
app.include_router(reports.router)
app.include_router(live_api.router)
app.include_router(repurchase.router)
app.include_router(renewals_api.router)
app.include_router(popo_relay.router)
app.include_router(internal_ops.router)
app.include_router(internal_ops.debug)
app.include_router(sending.agent_router)
app.include_router(ep.router)
app.include_router(monitor_api.router)
app.include_router(portal_api.router)
app.include_router(cli_api.router)
app.include_router(help_videos_api.router)


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok"}
