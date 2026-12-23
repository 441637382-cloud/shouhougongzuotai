"""通道监控：每分钟检查一遍各渠道、发送电脑、AI 和定时任务，哪一项出问题持续几分钟，就用泡泡机器人私聊通知接收人。

- 去抖：一项出问题要持续「持续多久才报」（默认 5 分钟）才通知，短暂抖一下不报。
- 不刷屏：同一个问题没恢复，过「多久再提醒」（默认 30 分钟）再提醒一次，之后每次间隔加倍，最长 4 小时；
  同一轮里要报的几项合成一张卡片。
- 恢复：通知过的项恢复正常时再发一张「已恢复」。没通知过就恢复了的不打扰。
- 状态存在 alert_states 表，后台重启后接着用，不会重复报。

检查项分三种来源：渠道模块自己记的状态（飞书、钉钉、发送电脑心跳）、数据库里的记录（发送任务、模型调用、EP 转发），
以及后台定时任务每跑一轮记的一笔（note_ok / note_error，比如企业微信会话存档拉取）。
"""

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import db, popo
from app.config import settings
from app.models import AlertEvent, AlertSetting, AlertState

log = logging.getLogger(__name__)
BEIJING = timezone(timedelta(hours=8))
ALERT_HASH = "#team/alerts"


def now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


# ---------- 后台定时任务每跑一轮记一笔 ----------

_beats: dict[str, dict] = {}
_beats_lock = threading.Lock()


def note_ok(key: str) -> None:
    with _beats_lock:
        beat = _beats.setdefault(key, {"fails": 0})
        beat.update(ok_at=now(), at=now(), fails=0)


def note_error(key: str, error: object) -> None:
    with _beats_lock:
        beat = _beats.setdefault(key, {"fails": 0})
        beat.update(error=str(error)[:300] or type(error).__name__, error_at=now(), at=now(), fails=beat["fails"] + 1)


def beat(key: str) -> dict | None:
    with _beats_lock:
        return dict(_beats[key]) if key in _beats else None


# ---------- 检查项 ----------


@dataclass
class Item:
    key: str
    group: str
    name: str
    state: str  # ok / bad / idle（暂时看不出来，保持原状态）/ off（没启用）
    detail: str | None = None
    since: datetime | None = None  # 出问题的真实开始时间（知道的话），比第一次看到更准
    after: float | None = None  # 这一项单独的「持续多久才报」（分钟），不填用设置里的
    # 卡片按钮打开哪里、按钮上写什么。不填用告警页（#team/alerts）。比如要扫码的发送电脑直接打开工作台的二维码
    url: str | None = None
    link_text: str | None = None


def _clock(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    local = _aware(dt).astimezone(BEIJING)
    today = now().astimezone(BEIJING).date()
    return f"{local:%H:%M}" if local.date() == today else f"{local.month}-{local.day} {local:%H:%M}"


def duration(seconds: float) -> str:
    minutes = max(int(seconds // 60), 0)
    if minutes < 1:
        return "不到 1 分钟"
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时" + (f" {minutes} 分钟" if minutes else "")
    days, hours = divmod(hours, 24)
    return f"{days} 天" + (f" {hours} 小时" if hours else "")


def _short(text: object, limit: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _wecom_hint(error: str) -> str:
    if "301042" in error or "whiteip" in error.lower():
        return "（企业微信说出口 IP 不在会话存档的可信 IP 里，多半是公司网络出口换了）"
    if "Missing" in error or "私钥" in error:
        return "（缺少解密私钥）"
    return ""


def _loop_item(key: str, group: str, name: str, enabled: bool, every: float, fails_needed: int = 3) -> Item:
    """定时任务：连续失败几轮算出问题；太久没跑完一轮（卡住了）也算。every 是正常多久跑一轮（秒）。"""
    if not enabled:
        return Item(key, group, name, "off")
    b = beat(key)
    if b is None:
        return Item(key, group, name, "idle", "后台刚启动，还没跑完第一轮")
    stale = max(every * 3, 300)
    if now() - b["at"] > timedelta(seconds=stale):
        return Item(key, group, name, "bad", f"已经 {duration((now() - b['at']).total_seconds())}没跑完一轮了，可能卡住",
                    since=b["at"] + timedelta(seconds=every))
    if b["fails"] >= fails_needed:
        error = b.get("error") or ""
        return Item(key, group, name, "bad", f"连续 {b['fails']} 轮出错：{_short(error)}{_wecom_hint(error) if key == 'wecom_archive' else ''}",
                    since=b.get("ok_at") or b.get("error_at"))
    if b["fails"]:
        return Item(key, group, name, "idle", f"刚出错一次：{_short(b.get('error'))}")
    return Item(key, group, name, "ok")


def check_wecom(session: Session) -> list[Item]:
    from app import send_queue

    archive = _loop_item("wecom_archive", "企业微信", "会话存档收消息",
                         settings.wecom_archive_enabled and settings.wecom_archive_poll_interval > 0,
                         max(settings.wecom_archive_poll_interval, 30))
    items = [archive, _wecom_quiet(session, archive)]
    if not send_queue.enabled():
        items.append(Item("send_agents", "企业微信", "发送电脑", "off"))
        return items
    for agent in send_queue.known_agents(session):
        name = f"发送电脑 {send_queue.label(agent)}"
        key = f"send_agent:{agent.agent_id}"
        if not send_queue.is_online(agent):
            seen = _aware(agent.last_seen)
            items.append(Item(key, "企业微信", name, "bad", f"离线：发送程序 {_clock(seen)} 之后没再连上工作台（电脑关了、断网或发送程序没开）",
                              since=seen + timedelta(seconds=settings.send_agent_offline_seconds)))
        elif scan := _scan_item(agent, key, name):
            items.append(scan)
        elif not agent.wecom_ready:
            items.append(Item(key, "企业微信", name, "bad", f"在线但企业微信没就绪：{_short(agent.detail or '企业微信现在操作不了')}",
                              since=_aware(agent.unready_since)))
        else:
            items.append(Item(key, "企业微信", name, "ok"))
    return items


def scan_link(agent_id: str) -> str:
    from urllib.parse import quote

    base = settings.site_url
    return f"{base}/#team/scan/{quote(agent_id, safe='')}" if base.startswith("https://") else ""


SCAN_HINT = "打开工作台看"  # 要扫码这类告警的说明里都有这几个字（恢复时据此判断要不要也告诉这个号的手机持有人）


def scan_holders(session: Session) -> dict[str, str]:
    """各发送电脑的告警项 → 这个号的手机持有人的泡泡账号（要扫码时也提醒他）。没设持有人、持有人没邮箱的不在里面。"""
    from app import send_queue
    from app.tickets.ep_submit import company_email

    out = {}
    for agent in send_queue.known_agents(session):
        holder = agent.holder
        email = company_email(holder) if holder is not None and holder.active else None
        if email:
            try:
                out[f"send_agent:{agent.agent_id}"] = popo.normalize(email)
            except ValueError:
                continue
    return out


def _scan_item(agent, key: str, name: str) -> Item | None:
    """企业微信要扫码（被踢下线要重新登录、弹出扫码验证）：不等几分钟，下一轮就报，按钮直接打开工作台的二维码。
    卡片里只有链接，二维码本身不发出去。"""
    from app import wecom_scan

    scan = wecom_scan.summary(agent.agent_id)
    if scan is None or scan["kind"] not in ("login", "verify", "screen"):
        return None
    who = f"用「{agent.account_name}」的手机企业微信扫" if agent.account_name else "用这个号的手机企业微信扫"
    what = {"login": f"企业微信要扫码登录（被踢下线或登录过期），打开工作台看二维码，{who}",
            "verify": f"企业微信弹出了扫码验证，打开工作台看二维码，{who}",
            "screen": "企业微信没登录，打开工作台看发送电脑上的画面（可以在截图上点按钮）"}[scan["kind"]]
    url = scan_link(agent.agent_id)
    return Item(key, "企业微信", name, "bad", what, since=_aware(scan["since"]), after=0,
                url=url or None, link_text="打开工作台扫码" if url else None)


def _wecom_quiet(session: Session, archive: Item) -> Item:
    """工作日白天企业微信群消息一分钟好几条：拉取没报错、却半小时一条都没进来，多半是哪里悄悄断了。"""
    from app.models import Channel, Message
    from app.tickets import worktime

    quiet = settings.monitor_wecom_quiet_minutes
    key, name = "wecom_quiet", f"工作时间 {quiet} 分钟没进新消息"
    if archive.state == "off" or quiet <= 0:
        return Item(key, "企业微信", name, "off")
    local = now().astimezone(BEIJING)
    if not (worktime.is_workday(local.date(), settings.ticket_holidays, settings.ticket_workdays)
            and (local.hour, local.minute) >= (9, 30) and local.hour < 18):
        return Item(key, "企业微信", name, "ok", "只在工作日 9:30–18:00 看")
    last = session.scalar(select(Message.sent_at).where(Message.channel == Channel.WECOM)
                          .order_by(Message.sent_at.desc()).limit(1))
    last = _aware(last)
    if last is not None and now() - last >= timedelta(minutes=quiet) and archive.state != "bad":
        return Item(key, "企业微信", name, "bad",
                    f"最近一条企业微信消息是 {_clock(last)}，平时工作时间一分钟就有好几条；拉取没报错，可能是会话存档那边没给数据",
                    since=last + timedelta(minutes=quiet))
    return Item(key, "企业微信", name, "ok")


def check_feishu() -> list[Item]:
    from app.channels.feishu import client as feishu_client, listener

    configured = feishu_client.apps()
    if not configured:
        return [Item("feishu", "飞书", "飞书机器人", "off")]
    state = listener.status()
    raw = listener._state
    items = []
    for bot in state["bots"]:
        label = bot["name"] or bot["app_id"]
        if bot["mode"] == "listen":
            key, name = f"feishu_listen:{bot['app_id']}", f"{label}（实时收消息）"
            if bot.get("connected"):
                items.append(Item(key, "飞书", name, "ok"))
            else:
                items.append(Item(key, "飞书", name, "bad", f"长连接断开：{_short(bot.get('listen_error') or '正在重连')}"))
            continue
        key, name = f"feishu_poll:{bot['app_id']}", f"{label}（轮询收消息）"
        if bot.get("error") and not bot.get("ready"):
            items.append(Item(key, "飞书", name, "bad", f"机器人身份查不到：{_short(bot['error'])}"))
        elif raw.get("poll_ok") is None:
            items.append(Item(key, "飞书", name, "idle", "还没轮询完第一轮"))
        elif raw.get("poll_ok"):
            items.append(Item(key, "飞书", name, "ok"))
        else:
            items.append(Item(key, "飞书", name, "bad", f"轮询出错：{_short(raw.get('poll_error'))}"))
    return items


def check_feishu_quota(session: Session) -> list[Item]:
    """飞书按企业限制每月接口调用次数，用完后发消息、下载图片都会被拒。照现在的用法撑不到月底就提前报。"""
    from app.channels.feishu import client as feishu_client, usage

    key, name = "feishu_quota", "飞书接口用量"
    if not feishu_client.apps() or settings.feishu_monthly_quota <= 0:
        return [Item(key, "飞书", name, "off")]
    if usage.exhausted():
        return [Item(key, "飞书", name, "bad", "飞书本月的接口调用额度用完了：新消息还能收到，但发消息、下载图片和文件会被拒。"
                     "要升级飞书套餐，或等下月 1 号恢复", after=1)]
    use = usage.summary(session)
    text = f"本月约 {use['used']:,} / {use['limit']:,} 次，今天 {use['today']:,} 次"
    if use["forecast"] >= use["limit"]:
        return [Item(key, "飞书", name, "bad", f"{text}；照这个用法（一天约 {use['per_day']:,} 次）撑不到月底，用完后发不出消息")]
    return [Item(key, "飞书", name, "ok", text)]


def check_dingtalk() -> list[Item]:
    if not settings.dingtalk_enabled:
        return [Item("dingtalk", "钉钉", "钉钉收发", "off")]
    from app.channels.dingtalk import listener

    state = listener.status()
    name = f"钉钉 {state.get('account_name')}" if state.get("account_name") else "钉钉收发"
    if state.get("expired"):
        return [Item("dingtalk", "钉钉", name, "bad", "钉钉账号登录已失效，要在「团队设置 · 钉钉群」里重新扫码登录")]
    if not state.get("logged_in"):
        return [Item("dingtalk", "钉钉", name, "bad", f"钉钉账号没登录：{_short(state.get('detail') or '在「团队设置 · 钉钉群」里扫码登录')}")]
    if state.get("ready"):
        return [Item("dingtalk", "钉钉", name, "ok")]
    how = "实时收消息没连上" if settings.dingtalk_listen else "定时拉消息出错"
    return [Item("dingtalk", "钉钉", name, "bad", f"{how}：{_short(state.get('detail') or '正在重连')}")]


def check_sending(session: Session) -> list[Item]:
    """发送：同一台电脑（飞书、钉钉按渠道）最近连着 3 条没发出去；或者有消息排队 2 分钟以上没人领。"""
    from app import send_queue
    from app.models import Channel, SendStatus as S, SendTask

    channels = []
    if send_queue.enabled():
        channels.append(Channel.WECOM)
    from app.channels.feishu import client as feishu_client
    if feishu_client.apps():
        channels.append(Channel.FEISHU)
    if settings.dingtalk_enabled:
        channels.append(Channel.DINGTALK)
    if settings.popo_channel_enabled:
        channels.append(Channel.POPO)
    names = {Channel.WECOM: "企业微信", Channel.FEISHU: "飞书", Channel.DINGTALK: "钉钉", Channel.POPO: "泡泡"}
    items = []
    t = now()
    recent = session.scalars(select(SendTask).where(
        SendTask.status.in_([S.SENT, S.FAILED, S.MANUAL]), SendTask.finished_at >= t - timedelta(hours=6))
        .order_by(SendTask.finished_at.desc()).limit(300)).all()
    queued = session.scalars(select(SendTask).where(SendTask.status == S.QUEUED).order_by(SendTask.created_at)).all()
    agents = {a.agent_id: a for a in send_queue.known_agents(session)} if send_queue.enabled() else {}
    for channel in channels:
        group = names[channel]
        # 连续发送失败
        streams: dict[str, list] = {}
        for task in recent:
            if task.channel != channel:
                continue
            who = (task.agent_id or task.assigned_agent or "") if channel == Channel.WECOM else ""
            streams.setdefault(who, []).append(task)
        if channel == Channel.POPO:
            streams.setdefault("", [])
        if channel == Channel.WECOM:
            for agent_id in agents:
                streams.setdefault(agent_id, [])
        for who, tasks in streams.items():
            if channel == Channel.WECOM and not who:
                continue  # 没派给哪台电脑的（比如没有电脑在线时排队过期），算在「排队」里
            label = send_queue.label(agents[who]) if who in agents else who
            key = f"send_fail:{channel.value}:{who}" if who else f"send_fail:{channel.value}"
            name = f"发送结果 {label}" if who else f"{group}发送结果"
            last = tasks[:3]
            if len(last) == 3 and all(x.status != S.SENT for x in last):
                newest = last[0]
                items.append(Item(key, group, name, "bad",
                                  f"最近连着 {len(last)} 条没发出去，最近一条（{_clock(newest.finished_at)}，{newest.group_name}）："
                                  f"{_short(newest.error or '发送失败', 100)}", since=_aware(last[-1].finished_at)))
            elif not tasks:
                items.append(Item(key, group, name, "idle", "最近 6 小时没有发送"))
            elif tasks[0].status == S.SENT:
                items.append(Item(key, group, name, "ok"))
            else:
                items.append(Item(key, group, name, "idle", "最近有没发出去的，还没连着 3 条"))
        # 排队太久没人领
        waiting = [x for x in queued if x.channel == channel and (x.retry_at is None or _aware(x.retry_at) <= t)
                   and _aware(x.created_at) <= t - timedelta(minutes=2)]
        key = f"send_backlog:{channel.value}"
        if waiting:
            oldest = waiting[0]
            items.append(Item(key, group, f"{group}发送排队", "bad",
                              f"{len(waiting)} 条消息排队超过 2 分钟没发出（最早一条 {_clock(oldest.created_at)}，{oldest.group_name}）；"
                              f"排满 {settings.send_queue_timeout_minutes} 分钟会自动取消",
                              since=_aware(oldest.created_at) + timedelta(minutes=2), after=2))
        else:
            items.append(Item(key, group, f"{group}发送排队", "ok"))
    return items



def _popo_work_hours(start, end):
    from app.tickets import worktime
    start, end = _aware(start).astimezone(BEIJING), _aware(end).astimezone(BEIJING)
    total = 0.0
    cursor = start
    while cursor < end:
        tomorrow = (cursor + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        stop = min(tomorrow, end)
        if worktime.is_workday(cursor.date(), settings.ticket_holidays, settings.ticket_workdays):
            total += (stop - cursor).total_seconds() / 3600
        cursor = stop
    return total


def check_popo_channel(session: Session) -> list[Item]:
    from app.channels.popo import status
    from app.models import Channel, Message, SendStatus, SendTask
    name = f"泡泡账号（{settings.popo_account_name}）"
    if not settings.popo_channel_enabled:
        return [Item("popo_channel", "泡泡", name, "off"), Item("popo_receive", "泡泡", "泡泡收消息", "off")]
    ready, detail = status.readiness()
    failures = session.scalars(select(SendTask).where(SendTask.channel == Channel.POPO,
        SendTask.status == SendStatus.FAILED, SendTask.finished_at >= now() - timedelta(hours=24))).all()
    # 账号不在群里、被禁言是那个群的事，不算渠道坏了
    failures = [task for task in failures if '不在这个群里' not in (task.error or '')]
    if not ready:
        sender = Item("popo_channel", "泡泡", name, "bad", detail)
    elif failures:
        sender = Item("popo_channel", "泡泡", name, "bad", f"最近 24 小时有 {len(failures)} 条泡泡消息发送失败")
    else:
        sender = Item("popo_channel", "泡泡", name, "ok")
    recent = session.scalar(select(Message.id).where(Message.channel == Channel.POPO, Message.sender_id != "popo-bot",
        Message.received_at >= now() - timedelta(days=7)).limit(1)) is not None
    last = status.last_event(session)
    hours = settings.monitor_popo_quiet_hours
    if recent and last and hours > 0 and _popo_work_hours(last, now()) >= hours:
        receive = Item("popo_receive", "泡泡", "泡泡收消息", "idle", f"工作日累计 {hours} 小时没有渠道事件，请留意")
    else:
        receive = Item("popo_receive", "泡泡", "泡泡收消息", "ok")
    return [sender, receive]

def check_ep(session: Session) -> list[Item]:
    from app.models import EpJob, SendAgent

    if settings.ep_transport not in ("agent", "direct"):
        return [Item("ep", "EP", "EP 转发", "off")]
    items = []
    if settings.ep_transport == "agent":
        relays = session.scalars(select(SendAgent).where(SendAgent.ep_seen_at.is_not(None))).all()
        live = [a for a in relays if _aware(a.ep_seen_at) >= now() - timedelta(seconds=60)]
        if live:
            items.append(Item("ep_relay", "EP", "EP 转发（经发送电脑）", "ok"))
        else:
            last = max((_aware(a.ep_seen_at) for a in relays), default=None)
            items.append(Item("ep_relay", "EP", "EP 转发（经发送电脑）", "bad",
                              "没有发送电脑在转发 EP 请求" + (f"（最近一次 {_clock(last)}）" if last else "")
                              + "：提 EP、同步 EP 状态都做不了", since=last and last + timedelta(seconds=60)))
    jobs = session.scalars(select(EpJob).where(EpJob.finished_at >= now() - timedelta(hours=3))
                           .order_by(EpJob.finished_at.desc()).limit(3)).all()

    def failed(job):
        return job.status == "failed" or (job.response_status is not None and not 200 <= job.response_status < 300)

    if len(jobs) == 3 and all(failed(j) for j in jobs):
        from app.ep import client

        items.append(Item("ep_calls", "EP", "EP 接口", "bad",
                          f"最近连着 3 次调用 EP 都失败：{_short(client.safe(jobs[0].error or f'EP 返回 {jobs[0].response_status}'), 120)}",
                          since=_aware(jobs[-1].finished_at)))
    elif jobs and not failed(jobs[0]):
        items.append(Item("ep_calls", "EP", "EP 接口", "ok"))
    else:
        items.append(Item("ep_calls", "EP", "EP 接口", "idle"))
    return items


def check_popo_feedback(session: Session) -> list[Item]:
    """泡泡群里 @ 机器人、私聊机器人报 bug：最近一条没能回「收到」就报（多半是机器人被移出群或凭据失效）。"""
    from app import popo_feedback
    from app.models import PopoFeedback

    name = "泡泡群反馈回「收到」"
    if not (popo_feedback.enabled() and popo_feedback.groups() and settings.popo_feedback_ack.strip()):
        return [Item("popo_feedback", "泡泡", name, "off")]
    last = session.scalars(select(PopoFeedback).where(
        or_(PopoFeedback.group_id != "", PopoFeedback.event_type == popo_feedback.PRIVATE))
                           .order_by(PopoFeedback.id.desc()).limit(1)).first()
    if last is None or last.acked_at:
        return [Item("popo_feedback", "泡泡", name, "ok")]
    if last.ack_error:
        return [Item("popo_feedback", "泡泡", name, "bad",
                     f"{_clock(last.received_at)} {'群里有人 @' if last.group_id else '有人私聊'}机器人，"
                     f"没能回「收到」：{_short(last.ack_error, 120)}",
                     since=_aware(last.received_at), after=0)]
    return [Item("popo_feedback", "泡泡", name, "idle")]


def _usage_item(session: Session, key: str, name: str, purposes: list[str] | None, exclude: list[str] | None,
                enabled: bool) -> Item:
    from app.models import TokenUsage

    if not enabled:
        return Item(key, "AI", name, "off")
    query = select(TokenUsage).where(TokenUsage.is_eval.is_(False), TokenUsage.created_at >= now() - timedelta(hours=3))
    if purposes:
        query = query.where(TokenUsage.purpose.in_(purposes))
    if exclude:
        query = query.where(TokenUsage.purpose.not_in(exclude))
    rows = session.scalars(query.order_by(TokenUsage.created_at.desc()).limit(3)).all()
    if not rows:
        return Item(key, "AI", name, "idle", "最近 3 小时没有调用")
    if rows[0].ok:
        return Item(key, "AI", name, "ok")
    if len(rows) == 3 and not any(r.ok for r in rows):
        return Item(key, "AI", name, "bad", f"最近连着 3 次调用都失败：{_short(rows[0].error, 120)}",
                    since=_aware(rows[-1].created_at))
    return Item(key, "AI", name, "idle", f"最近一次调用失败：{_short(rows[0].error, 120)}")


def check_ai(session: Session) -> list[Item]:
    items = [_usage_item(session, "llm", "AI 回复建议（模型网关）", None, ["embedding", "vision"],
                         settings.ai_suggest_enabled)]
    items.append(_usage_item(session, "vision", "识图", ["vision"], None,
                             settings.media_extract_enabled and bool(settings.vision_base_url or settings.llm_base_url)))
    items.append(_usage_item(session, "embedding", "向量模型", ["embedding"], None, bool(settings.embedding_base_url)))
    items.append(_knowledge_item())
    return items


_probe = {"at": None, "ok": None, "error": None, "fails": 0, "ok_at": None}
_probe_lock = threading.Lock()


def probe_knowledge() -> None:
    """主动查一次售后数字人检索服务（每 monitor_probe_minutes 分钟一次）。"""
    from app.ai import knowledge

    client = knowledge.get_client()
    if client is None:
        return
    try:
        # MCP 标准的 tools/list：不查知识、几十毫秒，能列出工具就说明服务在
        r = client._client.post(client.url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                headers={"X-Agent": "shouhou-workbench-monitor"})
        r.raise_for_status()
        data = r.json()
        if "error" in data or not (data.get("result") or {}).get("tools"):
            raise RuntimeError(f"返回不对：{str(data.get('error') or data)[:120]}")
        with _probe_lock:
            _probe.update(at=now(), ok=True, error=None, fails=0, ok_at=now())
    except Exception as exc:  # noqa: BLE001
        with _probe_lock:
            _probe.update(at=now(), ok=False, error=str(exc)[:300], fails=_probe["fails"] + 1)


def _knowledge_item() -> Item:
    name = "售后数字人知识检索"
    if not settings.knowledge_mcp_url:
        return Item("knowledge", "AI", name, "off")
    with _probe_lock:
        p = dict(_probe)
    if p["at"] is None:
        return Item("knowledge", "AI", name, "idle", "还没查过")
    if p["ok"]:
        return Item("knowledge", "AI", name, "ok")
    if p["fails"] >= 2:
        return Item("knowledge", "AI", name, "bad", f"检索服务连不上，AI 建议暂时没有参考资料：{_short(p['error'], 120)}",
                    since=p["ok_at"])
    return Item("knowledge", "AI", name, "idle", f"刚失败一次：{_short(p['error'], 120)}")


def check_jobs(session: Session) -> list[Item]:
    from app.models import EvalCase, EvalRun, SyncCursor

    group = "定时任务"
    items = [
        _loop_item("customers_sync", group, "客户档案同步（每小时）", bool(settings.customer_db_config_file),
                   max(settings.customer_sync_minutes, 5) * 60, fails_needed=2),
        _loop_item("worklog_sync", group, "工时同步（每小时）", bool(settings.ops_task_db_config_file),
                   max(settings.customer_sync_minutes, 5) * 60, fails_needed=2),
        _loop_item("owners_fill", group, "按任务表补群负责人", bool(settings.ops_task_db_config_file) and settings.owner_autofill_minutes > 0,
                   settings.owner_autofill_minutes * 60),
        _loop_item("route_waiting", group, "没人接的会话自动分配", True, max(settings.waiting_assign_seconds, 10)),
        _loop_item("auto_review", group, "知识自动审核", settings.auto_review_enabled, max(settings.auto_review_sweep_seconds, 30)),
        _loop_item("ticket_sweep", group, "工单巡检（时限提醒、EP 状态同步）", True, max(settings.ticket_sweep_seconds, 1)),
        _loop_item("upgrade_sweep", group, "升级申请读回 BI运维任务进度", settings.upgrade_sync_seconds > 0, max(settings.upgrade_sync_seconds, 1)),
        _loop_item("wecom_friends", group, "同步企业微信好友名单（发起会话用）",
                   settings.wecom_archive_enabled and bool(settings.wecom_contact_secret) and settings.wecom_friends_sync_minutes > 0,
                   max(settings.wecom_friends_sync_minutes, 1) * 60),
    ]
    # 滚动题库：每天 eval_refresh_hour 点补题，每周一次自动评测
    rolling = settings.eval_rolling_set
    has_set = settings.eval_rolling_enabled or settings.eval_weekly_enabled
    has_set = has_set and session.scalar(select(EvalCase.id).where(EvalCase.set_name == rolling, EvalCase.active.is_(True)).limit(1))
    local = now().astimezone(BEIJING)
    if settings.eval_rolling_enabled and has_set:
        cursor = session.get(SyncCursor, "eval_refresh")
        try:
            last = datetime.fromisoformat(cursor.value) if cursor else None
        except ValueError:
            last = None
        due = local.replace(hour=settings.eval_refresh_hour, minute=0, second=0, microsecond=0) + timedelta(hours=1)
        if local >= due and (last is None or _aware(last).astimezone(BEIJING).date() != local.date()):
            items.append(Item("eval_refresh", group, f"滚动题库每天补题（{settings.eval_refresh_hour} 点）", "bad",
                              f"今天的补题没跑（上次 {_clock(last) if last else '没跑过'}）", since=due))
        else:
            items.append(Item("eval_refresh", group, f"滚动题库每天补题（{settings.eval_refresh_hour} 点）", "ok"))
    else:
        items.append(Item("eval_refresh", group, "滚动题库每天补题", "off"))
    if settings.eval_weekly_enabled and has_set:
        due = (local - timedelta(days=local.weekday()) + timedelta(days=settings.eval_weekly_weekday)).replace(
            hour=settings.eval_weekly_hour, minute=0, second=0, microsecond=0)
        if due > local:
            due -= timedelta(days=7)
        started = session.scalar(select(EvalRun.id).where(EvalRun.set_name == rolling, EvalRun.started_by == "每周自动评测",
                                                          EvalRun.started_at >= due).limit(1))
        weekday = "一二三四五六日"[settings.eval_weekly_weekday % 7]
        name = f"每周评测（周{weekday} {settings.eval_weekly_hour} 点）"
        if not started and local >= due + timedelta(hours=3):
            items.append(Item("eval_weekly", group, name, "bad", f"这周的自动评测到 {_clock(due + timedelta(hours=3))} 还没开始",
                              since=due + timedelta(hours=3)))
        else:
            items.append(Item("eval_weekly", group, name, "ok"))
    else:
        items.append(Item("eval_weekly", group, "每周评测", "off"))
    items.append(_loop_item("eval_schedule", group, "评测定时任务", has_set and (settings.eval_rolling_enabled or settings.eval_weekly_enabled), 600, 2))
    items.append(_cards_sync_item(session))
    items.append(_ops_support_item())
    return items


def _cards_sync_item(session: Session) -> Item:
    """审核通过的知识每天定时（默认 18:30）同步到售后数字人卡库：后台同步连着出错，或有卡超过 30 小时还没同步
    （同步没在跑），都算出问题。"""
    from app import cards
    from app.models import CandidateStatus, KnowledgeCandidate

    name = f"知识同步到数字人（每天 {settings.cards_sync_time}）"
    if not settings.cards_sync_dir and not settings.cards_sync_token:
        return Item("cards_sync", "定时任务", name, "off")
    b = beat("cards_sync") if settings.cards_sync_dir else None
    if b and b["fails"] >= 2:
        return Item("cards_sync", "定时任务", name, "bad", f"同步连着 {b['fails']} 次出错：{_short(b.get('error'))}",
                    since=b.get("ok_at") or b.get("error_at"))
    cutoff = now() - timedelta(hours=30)
    rows = session.scalars(select(KnowledgeCandidate).where(
        KnowledgeCandidate.status == CandidateStatus.APPROVED, KnowledgeCandidate.card_id.is_not(None),
        KnowledgeCandidate.synced_status.is_(None), KnowledgeCandidate.reviewed_at < cutoff)).all()
    late = [c for c in rows if cards.needs_sync(c)]
    if late:
        oldest = min(_aware(c.reviewed_at) for c in late)
        last = session.scalar(select(KnowledgeCandidate.synced_at).where(KnowledgeCandidate.synced_at.is_not(None))
                              .order_by(KnowledgeCandidate.synced_at.desc()).limit(1))
        return Item("cards_sync", "定时任务", name, "bad",
                    f"{len(late)} 条审核通过的知识超过 30 小时还没同步到数字人（最早 {_clock(oldest)} 通过；"
                    f"上次同步 {_clock(last) if last else '没有记录'}），每天的同步可能没在跑", since=oldest + timedelta(hours=30))
    return Item("cards_sync", "定时任务", name, "ok")


def _ops_support_item() -> Item:
    name = "运营看板数据刷新"
    if not settings.ops_support_db_config_file:
        return Item("ops_support", "定时任务", name, "off")
    from app.ops_support import refresh

    state = refresh.status()
    if state.get("state") == "failed" or state.get("autoCheckState") == "failed":
        return Item("ops_support", "定时任务", name, "bad", f"刷新失败：{_short(state.get('message') or '数据源连不上')}")
    return Item("ops_support", "定时任务", name, "ok")


def check_drill(session: Session) -> list[Item]:
    """演练：管理员在告警页点「演练」，模拟一项出问题，走一遍真实的通知流程（1 分钟后报，到点自动恢复再报一次）。"""
    drill = get_setting(session, "drill")
    if not isinstance(drill, dict) or not drill.get("until"):
        return []
    until = datetime.fromisoformat(drill["until"])
    started = datetime.fromisoformat(drill["started"]) if drill.get("started") else now()
    if now() < until:
        return [Item("drill", "演练", "演练（模拟故障）", "bad",
                     f"这是演练，不是真的出问题：{drill.get('by') or '管理员'}点了「演练」，{_clock(until)} 自动恢复",
                     since=started, after=1)]
    return [Item("drill", "演练", "演练（模拟故障）", "ok")]


CHECKS = ("wecom", "feishu", "feishu_quota", "dingtalk", "sending", "ep", "ai", "jobs", "popo", "popo_channel", "drill")


def collect(session: Session) -> tuple[list[Item], list[str]]:
    """跑一遍所有检查，返回 (检查项, 自己出错的那几类检查)。"""
    items: list[Item] = []
    failed: list[str] = []
    runners = {
        "wecom": lambda: check_wecom(session), "feishu": check_feishu,
        "feishu_quota": lambda: check_feishu_quota(session), "dingtalk": check_dingtalk,
        "sending": lambda: check_sending(session), "ep": lambda: check_ep(session), "ai": lambda: check_ai(session),
        "jobs": lambda: check_jobs(session), "popo": lambda: check_popo_feedback(session),
        "popo_channel": lambda: check_popo_channel(session), "drill": lambda: check_drill(session),
    }
    for name in CHECKS:
        try:
            items += runners[name]()
        except Exception:  # noqa: BLE001  一类检查自己出错不影响别的，这一类这一轮当作看不出来
            session.rollback()
            log.exception("通道检查出错：%s", name)
            failed.append(name)
    return items, failed


# ---------- 设置 ----------

DEFAULTS = {"receivers": None, "after_minutes": None, "repeat_minutes": None, "muted": [], "drill": None}


def get_setting(session: Session, key: str):
    row = session.get(AlertSetting, key)
    return row.value if row is not None else DEFAULTS.get(key)


def set_setting(session: Session, key: str, value, by: str | None = None) -> None:
    row = session.get(AlertSetting, key) or AlertSetting(key=key)
    row.value, row.updated_by, row.updated_at = value, by, now()
    session.add(row)


def receivers(session: Session) -> list[str]:
    value = get_setting(session, "receivers")
    if value is None:
        value = [x for x in settings.monitor_receivers.replace("，", ",").split(",") if x.strip()]
    out = []
    for raw in value or []:
        try:
            email = popo.normalize(str(raw))
        except ValueError:
            continue
        if email not in out:
            out.append(email)
    return out


def after_minutes(session: Session) -> float:
    value = get_setting(session, "after_minutes")
    return float(value) if isinstance(value, (int, float)) and value >= 1 else float(settings.monitor_after_minutes)


def repeat_minutes(session: Session) -> float:
    value = get_setting(session, "repeat_minutes")
    return float(value) if isinstance(value, (int, float)) and value >= 5 else float(settings.monitor_repeat_minutes)


def muted(session: Session) -> set[str]:
    value = get_setting(session, "muted")
    return {str(x) for x in value} if isinstance(value, list) else set()


def repeat_gap(session: Session, count: int) -> timedelta:
    """第 count 次通知之后，过多久再提醒：30 分钟、1 小时、2 小时……最长 monitor_repeat_max_minutes。"""
    base = repeat_minutes(session)
    return timedelta(minutes=min(base * (2 ** max(count - 1, 0)), max(settings.monitor_repeat_max_minutes, base)))


# ---------- 每一轮 ----------

RETRY_SEND = timedelta(minutes=5)  # 泡泡没发出去时，隔多久再试
_run_lock = threading.Lock()
_last_run: dict = {"at": None, "error": None}


def link() -> str:
    base = settings.site_url
    return f"{base}/{ALERT_HASH}" if base.startswith("https://") else ""


@dataclass
class Notice:
    kind: str  # problem / repeat / recovery
    state: AlertState
    seconds: float  # 出问题多久了（恢复的是前后一共多久）
    holder: str | None = None  # 要扫码这类：另外单独提醒这个号的手机持有人（泡泡账号）


def compose(notices: list[Notice], after: float, repeat: float, immediate: frozenset[str] = frozenset()) -> tuple[str, str, str]:
    """一轮要报的几项合成一张卡片：标题、正文（Markdown）、纯文字。immediate：一出问题就马上报的项（企业微信要扫码这类）。"""
    new = [n for n in notices if n.kind == "problem"]
    again = [n for n in notices if n.kind == "repeat"]
    fixed = [n for n in notices if n.kind == "recovery"]

    def who(n):
        return f"{n.state.group}·{n.state.name}" if n.state.group and n.state.group not in n.state.name else n.state.name

    if new:
        title = f"【工作台告警】{who(new[0])} 出问题" if len(new) == 1 else f"【工作台告警】{len(new)} 项出问题"
    elif again:
        title = f"【工作台告警】{who(again[0])} 还没恢复" if len(again) == 1 else f"【工作台告警】{len(again)} 项还没恢复"
    else:
        title = f"【工作台恢复】{who(fixed[0])} 已恢复" if len(fixed) == 1 else f"【工作台恢复】{len(fixed)} 项已恢复"
    lines, plain = [], [title]
    for label, group in (("出问题", new), ("还没恢复", again), ("已恢复", fixed)):
        if not group:
            continue
        lines.append(f"**{label}**")
        plain.append(f"{label}：")
        for n in group:
            if n.kind == "recovery":
                text = f"{_clock(now())} 恢复正常，前后 {duration(n.seconds)}"
            else:
                text = f"{n.state.detail or '出问题'}（{_clock(n.state.since)} 起，已 {duration(n.seconds)}）"
            lines.append(f"- **{who(n)}**：{text}")
            plain.append(f"- {who(n)}：{text}")
    open_keys = [n.state.key for n in new + again]
    if open_keys and all(k in immediate for k in open_keys):
        when = "要扫码这类问题一出现就马上报"  # 12-07 用户看到「持续 5 分钟以上才报」以为要等 5 分钟
    elif any(k in immediate for k in open_keys):
        when = f"要扫码的一出现就马上报，其他问题持续 {int(after)} 分钟以上才报"
    else:
        when = f"持续 {int(after)} 分钟以上才报"
    footer = f"{when}；没恢复的 {int(repeat)} 分钟后再提醒一次，之后间隔加倍。接收人在工作台「团队设置 · 告警」里改"
    return title, "\n".join(lines), "\n".join(plain) + "\n" + footer


def deliver(session: Session, kind: str, title: str, body: str, plain: str, keys: list[str], footer: str,
            url: str | None = None, link_text: str | None = None, to: list[str] | None = None) -> AlertEvent:
    """发给每个接收人，记一条告警记录。至少一个人收到算成功。url / link_text：卡片按钮换成别的链接（不填打开告警页）。
    to：只发给这几个人（要扫码时单独提醒号的手机持有人）；不填发给告警接收人。"""
    to = receivers(session) if to is None else to
    errors, sent = [], 0
    if not popo.ready():
        errors.append("还没配置泡泡机器人")
    elif not to:
        errors.append("还没设接收人")
    else:
        if not url:
            url, link_text = link(), None
        for email in to:
            try:
                popo.send(email, title=title, body=body, footer=footer, plain=plain, last=title,
                          url=url, link_text=(link_text or "打开工作台看各通道状态") if url else "", prefix="alert")
                sent += 1
            except popo.PopoError as exc:
                errors.append(f"{email}：{exc}")
                log.warning("告警泡泡没发出去 %s：%s", email, exc)
    event = AlertEvent(created_at=now(), kind=kind, title=title[:200], body=body, keys=keys, receivers=to,
                       ok=sent > 0, error="；".join(errors)[:2000] or None)
    session.add(event)
    return event


def run_once() -> list[Notice]:
    """检查一轮，该报的报。返回这一轮发出的通知（测试用）。"""
    if not _run_lock.acquire(blocking=False):
        return []
    try:
        with db.SessionLocal() as session:
            result = _run(session)
        _last_run.update(at=now(), error=None)
        return result
    except Exception as exc:
        _last_run.update(at=now(), error=str(exc)[:300])
        raise
    finally:
        _run_lock.release()


def _run(session: Session) -> list[Notice]:
    t = now()
    items, failed = collect(session)
    states = {s.key: s for s in session.scalars(select(AlertState)).all()}
    silent = muted(session)
    after = after_minutes(session)
    notices: list[Notice] = []
    seen = set()
    by_key = {item.key: item for item in items}
    holders = scan_holders(session)
    for item in items:
        seen.add(item.key)
        row = states.get(item.key)
        if row is None:
            row = AlertState(key=item.key, status="ok", since=t, notify_count=0)
            session.add(row)
            states[item.key] = row
        row.group, row.name, row.checked_at = item.group, item.name, t
        row.shown = item.state if item.state != "idle" else ("bad" if row.status == "bad" else "idle")
        if item.state == "off":
            row.status, row.detail, row.notified_at, row.notify_count, row.attempt_at = "off", None, None, 0, None
            continue
        if item.state == "idle":
            if row.status == "off":
                row.status, row.since = "ok", t
            if row.status != "bad":
                row.detail = item.detail
            continue
        if item.state == "bad":
            if row.status != "bad":
                row.status, row.since, row.notified_at, row.notify_count, row.attempt_at = "bad", min(_aware(item.since) or t, t), None, 0, None
            row.detail = item.detail
            if item.key in silent:
                continue
            if row.attempt_at and t - _aware(row.attempt_at) < RETRY_SEND:
                continue
            since = _aware(row.since)
            wait = timedelta(minutes=item.after if item.after is not None else after)
            holder = holders.get(item.key) if item.url else None  # 要扫码：也提醒这个号的手机持有人
            if row.notified_at is None and t - since >= wait:
                notices.append(Notice("problem", row, (t - since).total_seconds(), holder))
            elif row.notified_at is not None and t - _aware(row.notified_at) >= repeat_gap(session, row.notify_count or 1):
                notices.append(Notice("repeat", row, (t - since).total_seconds(), holder))
            continue
        # ok
        if row.status == "bad" and row.notified_at is not None and item.key not in silent:
            holder = holders.get(item.key) if SCAN_HINT in (row.detail or "") else None  # 扫完了：也告诉持有人
            notices.append(Notice("recovery", row, (t - _aware(row.since)).total_seconds(), holder))
        if row.status != "ok":
            row.status, row.since = "ok", t
        row.detail, row.notified_at, row.notify_count, row.attempt_at = item.detail, None, 0, None
    # 不再出现的项（比如发送电脑 7 天没连、移除了）：删掉状态，不再报。有哪类检查这一轮自己出错了就先不删
    if not failed:
        for key, row in states.items():
            if key not in seen:
                session.delete(row)
    if notices:
        kinds = {n.kind for n in notices}
        kind = "problem" if "problem" in kinds else "repeat" if "repeat" in kinds else "recovery"
        immediate = frozenset(item.key for item in items if item.after == 0)
        title, body, plain = compose(notices, after, repeat_minutes(session), immediate)
        footer = plain.rsplit("\n", 1)[-1]
        # 这一轮有要扫码这类自带链接的项（还没恢复的），卡片按钮就打开它
        linked = [by_key[n.state.key] for n in notices if n.kind != "recovery" and n.state.key in by_key
                  and by_key[n.state.key].url]
        event = deliver(session, kind, title, body, plain, [n.state.key for n in notices], footer,
                        url=linked[0].url if linked else None, link_text=linked[0].link_text if linked else None)
        _tell_holders(session, notices, by_key, after, immediate, event.receivers or [])
        for n in notices:
            if n.kind == "recovery":
                continue
            if event.ok:
                n.state.notified_at, n.state.attempt_at = t, None
                n.state.notify_count = (n.state.notify_count or 0) + 1
            else:
                n.state.attempt_at = t
    # 演练到点恢复、恢复通知发过之后，清掉演练
    if drill_finished(session, states):
        set_setting(session, "drill", None)
        if states.get("drill") is not None and states["drill"] in session:
            session.delete(states["drill"])
    session.commit()
    return notices


def _tell_holders(session: Session, notices: list[Notice], by_key: dict, after: float, immediate: frozenset[str],
                  already: list[str]) -> None:
    """要扫码的发送电脑：另发一张只有这台的卡片给这个号的手机持有人（他已经是告警接收人的就不重复发）。"""
    mine: dict[str, list[Notice]] = {}
    for n in notices:
        if n.holder and n.holder not in already:
            mine.setdefault(n.holder, []).append(n)
    for email, group in mine.items():
        kinds = {n.kind for n in group}
        kind = "problem" if "problem" in kinds else "repeat" if "repeat" in kinds else "recovery"
        title, body, plain = compose(group, after, repeat_minutes(session), immediate)
        linked = [by_key[n.state.key] for n in group if n.kind != "recovery" and n.state.key in by_key and by_key[n.state.key].url]
        deliver(session, kind, title, body, plain, [n.state.key for n in group], plain.rsplit("\n", 1)[-1],
                url=linked[0].url if linked else None, link_text=linked[0].link_text if linked else None, to=[email])


def drill_finished(session: Session, states: dict) -> bool:
    drill = get_setting(session, "drill")
    if not isinstance(drill, dict) or not drill.get("until"):
        return False
    row = states.get("drill")
    return now() >= datetime.fromisoformat(drill["until"]) and (row is None or row.status != "bad")


def send_test(session: Session, by: str) -> AlertEvent:
    title = "【工作台告警·测试】泡泡告警能收到"
    body = (f"这是 {by} 在工作台「团队设置 · 告警」里点的测试，不是真的出问题。\n\n"
            "以后企业微信、发送电脑、钉钉、飞书、EP、AI 模型、定时任务哪一项出问题持续几分钟，会这样发给你；恢复时再发一次。")
    event = deliver(session, "test", title, body, title + "\n" + body, [], "工作台通道监控")
    session.commit()
    return event


def last_run() -> dict:
    return dict(_last_run)


async def loop() -> None:
    """后台循环：启动 1 分钟后开始，每 monitor_interval_seconds 秒一轮；数字人检索每几分钟主动查一次。"""
    import asyncio

    await asyncio.sleep(60)
    last_probe = None
    while True:
        try:
            if settings.knowledge_mcp_url and (
                    last_probe is None or time.monotonic() - last_probe >= max(settings.monitor_probe_minutes, 1) * 60):
                last_probe = time.monotonic()
                await asyncio.to_thread(probe_knowledge)
            await asyncio.to_thread(run_once)
        except Exception:  # noqa: BLE001
            log.exception("通道监控出错")
        await asyncio.sleep(max(settings.monitor_interval_seconds, 10))
