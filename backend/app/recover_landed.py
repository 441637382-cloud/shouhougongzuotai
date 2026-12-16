"""判成失败、其实已经发到群里的企业微信任务改成已发出（12-16 东呈、中粮）。新判的由 send_queue.recover_landed 自动改，
这个命令补上线前就判错的那些。"""
from datetime import timedelta

from sqlalchemy import select

from app.models import Channel, SendTask


def main() -> None:
    """容器内运行：python -m app.recover_landed [--hours 48] [--apply]

    把最近判成失败、会话存档里看得到其实已经发到群里的企业微信任务改成已发出（上线前就判错的那些）。
    不加 --apply 只列出来。"""
    import argparse

    from app import db
    from app.send_queue import S, _aware, _now, _recover_match, recover_landed

    parser = argparse.ArgumentParser(description="判成失败、其实已经发出的企业微信任务改成已发出")
    parser.add_argument("--hours", type=float, default=48, help="看最近多少小时领走的任务")
    parser.add_argument("--apply", action="store_true", help="写进库")
    args = parser.parse_args()
    with db.SessionLocal() as session:
        since = _now() - timedelta(hours=args.hours)
        tasks = list(session.scalars(select(SendTask).where(
            SendTask.channel == Channel.WECOM, SendTask.status == S.FAILED, SendTask.claimed_at >= since)
            .order_by(SendTask.claimed_at)))
        found = 0
        for task in tasks:
            match = _recover_match(session, task)
            if match is None:
                continue
            found += 1
            print(f"{str(task.id)[:8]}｜{task.group_name}｜{_aware(task.claimed_at).astimezone():%m-%d %H:%M:%S}"
                  f"｜原报「{(task.error or '')[:40]}」｜存档 {', '.join(f'{_aware(m.sent_at).astimezone():%H:%M:%S}' for m in match.messages)}")
            if args.apply:
                recover_landed(session, task)
        if args.apply:
            session.commit()
        print(f"最近 {args.hours:g} 小时判成失败的企业微信任务 {len(tasks)} 条，其实已经发出 {found} 条"
              f"{'，已改成已发出' if args.apply else '（没改，加 --apply 才改）'}")


if __name__ == "__main__":
    main()
