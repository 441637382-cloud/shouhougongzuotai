"""泡泡私聊会话的工作台编号。"""


def p2p_id(email: str) -> str:
    return "p2p:" + email.strip().lower()


def p2p_email(group_id: str) -> str | None:
    if not group_id.startswith("p2p:"):
        return None
    return group_id[4:] or None


def is_p2p(group_id: str) -> bool:
    return p2p_email(group_id) is not None
