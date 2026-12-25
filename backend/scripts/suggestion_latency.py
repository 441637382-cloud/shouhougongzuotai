"""离线分别统计首轮输入与每版出稿。传入完整窗口日志（含前后缓冲），不打印事件标识或正文。"""
import json
import sys
from collections import defaultdict
from math import ceil

SECOND = 1_000_000


def group(media):
    kinds = set(media)
    if "image" in kinds:
        return "image"
    return "text" if kinds == {"text"} else "other"


def summarize(events, start, end, cutoff):
    """按首次涵盖输入的提交去重。未被任何提交涵盖的输入各保留一条。"""
    queued, seen, commits = {}, {}, []
    for e in sorted(events, key=lambda e: e["at"]):
        if e["at"] > cutoff:
            break
        if e["event"] == "queued":
            queued.setdefault(e["key"], e)
        elif e["event"] == "visible":
            seen.setdefault((e["key"], e["version"]), e)
        elif e["event"] in ("ready", "auto", "empty", "failed"):
            commits.append(e)
    groups = defaultdict(list)
    versions = defaultdict(list)
    counted = set()
    used = set()
    for c in commits:
        # 展示时延以每次成功提交为分母。重打日志只算一次，重生成要另算。
        version = (c["key"], c["version"])
        if version in counted:
            continue
        counted.add(version)
        vis = seen.get(version) if c["event"] == "ready" else None
        if vis and vis["at"] < c["at"]:
            vis = None
        if start <= c["at"] < end:
            versions[group(c["media"])].append((c, vis))
        fresh = set(c["inputs"]) - used
        used.update(fresh)
        if not fresh or not start <= c["first"] < end:
            continue
        groups[group(c["media"])].append((c, vis))
    for k, q in queued.items():
        if k not in used and start <= q["received"] < end:
            groups[group([q["media"]])].append((dict(event="unresolved", first=q["received"]), None))
    report = {}
    for name in sorted(groups.keys() | versions.keys()):
        rows = groups[name]
        due = {"text": 15, "image": 30}.get(name)
        first_visible = [(c, v) for c, v in rows if v]
        ready = [r for r in versions[name] if r[0]["event"] == "ready"]
        visible = [(c, v) for c, v in ready if v and v["at"] >= c["at"]]
        def stats(values, limit):
            values = sorted(values)
            return dict(n=len(values), p95_s=values[ceil(len(values)*.95)-1]/SECOND if values else None,
                        over=sum(d > limit * SECOND for d in values) if limit else None)
        eligible = len(rows) - sum(c["event"] == "auto" for c, _ in rows)
        delays = [v["at"] - c["first"] for c, v in first_visible]
        render = [v["at"] - c["at"] for c, v in visible]
        # 浏览器和服务器可能不共钟，越界单列，达标判定始终用服务端接收上界。
        plausible = [(c, v) for c, v in visible if c["at"] <= v["browser"] <= v["at"]]
        report[name] = dict(total=len(rows), eligible=eligible, ready=len(ready), unseen=len(ready)-len(visible),
                            **{s: sum(c["event"] == s for c, _ in rows) for s in ("failed", "empty", "auto", "unresolved")},
                            first_unseen=eligible-len(first_visible),
                            version_failures=sum(c["event"] in ("failed", "empty") for c, _ in versions[name]),
                            first_to_ack=stats(delays, due),
                            last_to_ack=stats([v["at"]-c["last"] for c, v in first_visible], due),
                            ready_to_ack=stats(render, 3),
                            first_to_browser=stats([v["browser"]-c["first"] for c, v in first_visible if c["at"] <= v["browser"] <= v["at"]], due),
                            ready_to_browser=stats([v["browser"]-c["at"] for c, v in plausible], 3),
                            first_met=sum(d <= due*SECOND for d in delays) if due else None,
                            ready_met=sum(d <= 3*SECOND for d in render),
                            clock_suspect=sum(not c["at"] <= v["browser"] <= v["at"] for c, v in visible))
    return report


if __name__ == "__main__":
    start, end, cutoff = map(int, sys.argv[1:])
    if not start < end <= cutoff:
        raise SystemExit("expected start < end <= cutoff (UTC microseconds)")
    rows = (json.loads(line.split("suggest_latency ", 1)[1]) for line in sys.stdin if "suggest_latency " in line)
    print(json.dumps(summarize(rows, start, end, cutoff), indent=2))
