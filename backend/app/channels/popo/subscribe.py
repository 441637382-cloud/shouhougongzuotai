"""给公用账号配置消息订阅（权限开通后在后端容器里跑一次）：

    python -m app.channels.popo.subscribe setup https://工作台地址/popo/channel-callback   订阅私聊、群 @、撤回
    python -m app.channels.popo.subscribe teams 群号 …    订阅这些群的全部消息（平台确认支持后才用）
    python -m app.channels.popo.subscribe show            看现在订了什么
    python -m app.channels.popo.subscribe on              推送被平台关掉后重新打开（一天里推送失败太多次会被关）
"""
import sys

from app import popo
from app.channels.popo import client
from app.config import settings

P2P, GROUP_AT, RECALL = 4, 5, 6


def _read(path):
    with open(path, encoding='utf-8') as f:
        return f.read().strip()


def main(args):
    command, rest = (args[0], args[1:]) if args else ('', [])
    try:
        if command == 'setup' and len(rest) == 1:
            client.subscribe(rest[0], _read(settings.popo_channel_event_token_file), _read(settings.popo_channel_event_aes_file))
            client.add_subscription([P2P, GROUP_AT, RECALL])
        elif command == 'teams' and rest and all(x.isdigit() for x in rest):
            client.add_subscription([P2P, GROUP_AT, RECALL], [int(x) for x in rest])
        elif command == 'on' and not rest:
            client.set_push(True)
        elif command != 'show' or rest:
            print(__doc__)
            return 2
        for item in client.subscriptions():
            print(item)
    except (popo.PopoError, OSError) as exc:
        print(exc)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
