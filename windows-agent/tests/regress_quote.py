"""拿发送电脑日志里真实的引用条，比新旧两版引用核对：原来退回的能多认几条、拿旁边别的消息去套会不会错认。

改引用核对（ui.WeComDriver._looks_quoted）前后在 Mac 上跑：
    python3 regress_quote.py 旧版windows-agent目录 新版windows-agent目录 cases.jsonl
cases.jsonl 一行一条（真实聊天，只放 Mac 本机，不进仓库）：
    {"pc", "result": "shown|mismatch", "lines": [[识字, x0, y0], …],
     "quote": {"content", "sender_name", "msg_type", "from_self"}, "neighbours": [同群前后各几条，字段同 quote]}
只输出条数、字数和行号，不输出正文。
"""
import json, subprocess, sys
from collections import Counter

NEAR = 5  # 右键前同一屏里大约能看到前后几条


def worker(agent, path):
    sys.path.insert(0, agent)
    from wecom_agent.matching import drop_at_alias, message_text
    from wecom_agent.server import Quote
    from wecom_agent.ui import OcrLine, WeComDriver
    d = object.__new__(WeComDriver)
    plain = lambda t: drop_at_alias(message_text(t))
    paras = lambda ms: [p for m in ms for p in map(plain, (m["content"] or "").split("\n")) if p]
    usable = lambda m: m["msg_type"] == "text" and not m["from_self"] and plain(m["content"] or "")

    def accept(texts, m, near):
        d._quote_at, d._quote_nearby = None, near
        lines = [OcrLine(t, x, y, x + 12 * len(t), y + 16) for t, x, y in texts]
        return bool(d._looks_quoted(lines, Quote(sender_name=m["sender_name"] or "", msg_type="text", content=m["content"], prefix="")))

    def bars(m):
        """这条消息的引用条只露出几个字时可能的样子：每一行开头 8~11 个字加省略号、结尾 4~7 个字；带自动加的 @。"""
        at = [["@" + (m["sender_name"] or ""), 0, 40]]
        out = []
        for p in m["content"].split("\n"):
            p = p.strip()
            out += [("head", [[p[:n] + "…", 0, 20]] + at) for n in (8, 9, 11) if len(p) > n]
        end = m["content"].strip().split("\n")[-1].strip()
        out += [("tail", [[end[-n:], 0, 20]] + at) for n in (4, 5, 6, 7) if len(end) > n]
        return out

    res = dict(real=[], wrong=Counter(), wrong_guard=Counter(), wrong_where=[], still=[], syn=Counter())
    for i, line in enumerate(open(path, encoding="utf-8")):
        c = json.loads(line)
        q, ns = c["quote"], c["neighbours"]
        if not usable(q):
            continue
        half = len(ns) // 2
        near = paras(ns[max(0, half - NEAR):half + NEAR])
        res["real"].append([i, c["pc"], c["result"], accept(c["lines"], q, near)])
        same = plain(q["content"])
        if not res["real"][-1][3]:
            rows = [plain(t) for t, _, _ in c["lines"]]
            res["still"].append([i, c["pc"], len(same), len(paras([q])), [
                f"{len(r)}字{'@' if r[:1] == '@' else ''}{'…' if r.endswith('..') else ''}"
                f"{'在原话里' if r.rstrip('.') and r.rstrip('.') in same else ''}{'是发送人' if r == plain('@' + (q['sender_name'] or '')) else ''}"
                for r in rows]])
        for k, n in enumerate(ns):
            if not usable(n) or plain(n["content"]) == same:
                continue
            res["wrong"]["n"] += 1
            if accept(c["lines"], n, []):
                res["wrong"]["accepted"] += 1
                bar = "".join(plain(t[0]) for t in c["lines"] if not t[0].startswith("@"))
                res["wrong_where"].append([i, k, len(same), len(plain(n["content"])), len(bar),
                                           plain(n["content"]) in same or same in plain(n["content"]),
                                           plain(n["content"])[:12] == same[:12], n["sender_name"] == q["sender_name"]])
            if accept(c["lines"], n, [p for p in near if p not in paras([n])] + paras([q])):
                res["wrong_guard"]["accepted"] += 1
        # 造的引用条：点中的是 m、本来要引用旁边的 n
        group = [m for m in ns[:half] + [q] + ns[half:]]
        for a, m in enumerate(group):
            if not usable(m):
                continue
            around = [x for x in group[max(0, a - NEAR):a + NEAR + 1]]
            for kind, bar in bars(m):
                res["syn"][kind + ":right:n"] += 1
                res["syn"][kind + ":right:ok"] += accept(bar, m, paras([x for x in around if x is not m]))
                for n in around:
                    if n is m or not usable(n) or plain(n["content"]) == plain(m["content"]):
                        continue
                    res["syn"][kind + ":wrong:n"] += 1
                    res["syn"][kind + ":wrong:ok_unseen"] += accept(bar, n, [])
                    res["syn"][kind + ":wrong:ok"] += accept(bar, n, paras([x for x in around if x is not n]))
    json.dump(res, sys.stdout)


if __name__ == "__main__":
    if sys.argv[1] == "worker":
        worker(*sys.argv[2:4])
        sys.exit()
    old, new = (json.loads(subprocess.run([sys.executable, __file__, "worker", a, sys.argv[3]], check=True,
                                          capture_output=True, text=True).stdout) for a in sys.argv[1:3])
    table = Counter((pc, r, a, b) for (_, pc, r, a), (_, _, _, b) in zip(old["real"], new["real"]))
    print("真实引用条（电脑, 日志里的结果, 旧版认, 新版认）: 条数")
    for k, v in sorted(table.items()):
        print("  ", k, v)
    print("新版多认的（cases 行号, 电脑）:", [(a[0], a[1]) for a, b in zip(old["real"], new["real"]) if b[3] and not a[3]])
    print("新版少认的:", [(a[0], a[1]) for a, b in zip(old["real"], new["real"]) if a[3] and not b[3]])
    print("新版还是不认的 [行号, 电脑, 原话字数, 原话行数, 引用条各行]:")
    for w in new["still"]:
        print("  ", w)
    for name, r in (("旧版", old), ("新版", new)):
        print(name, "拿真实引用条套旁边别的消息:", r["wrong"], "同屏能看到时:", r["wrong_guard"])
        print("   错认的 [行号, 第几条, 真被引的字数, 旁边那条字数, 引用条字数, 一条包含另一条, 开头12字一样, 同一个人]:", r["wrong_where"][:60])
    was = {tuple(w[:2]) for w in old["wrong_where"]}
    print("新版才错认的 [行号, 第几条]:", [w[:2] for w in new["wrong_where"] if tuple(w[:2]) not in was])
    print("造的引用条（旧, 新）:")
    for k in sorted(set(old["syn"]) | set(new["syn"])):
        print("  ", k, old["syn"].get(k, 0), new["syn"].get(k, 0))
