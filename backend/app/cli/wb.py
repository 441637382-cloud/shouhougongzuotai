#!/usr/bin/env python3
"""wb：售后工作台命令行工具，只能查。给内部同事和本地 AI 用。

  wb login                 粘贴令牌登录（令牌在工作台右上角「命令行工具」里生成）
  wb customer 客户名        查部署版本、最近版本变更、负责人
  wb customer 客户名 --json 同上，输出 JSON，给 AI 或脚本用
  wb whoami                看现在用的是谁的令牌、什么时候到期
  wb logout                删掉本机保存的令牌

看结果时注意：
  已核实   可以直接引用
  未核实、参考   可能过时，回复客户前先找负责人确认
  没登记   系统里没有，不要猜

退出码：0 查到；1 出错；2 用法不对；3 没找到或名字对得上多家（看候选名，用准确的名字再查）
"""
import argparse
import getpass
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

SITE = os.environ.get("WB_SITE", "__SITE__").rstrip("/")
CONFIG = os.path.join(os.path.expanduser("~"), ".config", "wb", "token")
STATUS = {"confirmed": "已核实", "unconfirmed": "未核实", "missing": "没登记"}


class Failed(Exception):
    pass


def saved_token():
    if os.environ.get("WB_TOKEN"):
        return os.environ["WB_TOKEN"].strip()
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def tls():
    ctx = ssl.create_default_context()
    # python.org 装的 Mac 版 Python 自己不带证书，用系统的
    if not ctx.get_ca_certs() and os.path.exists("/etc/ssl/cert.pem"):
        ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟着跳转走，免得把令牌带到别的网站。"""

    def redirect_request(self, *args, **kwargs):
        return None


def get(path, token, **params):
    if not token:
        raise Failed("还没登录。先在工作台右上角「命令行工具」生成令牌，再运行 wb login")
    url = SITE + "/api/cli/v1/" + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls()), NoRedirect())
    try:
        with opener.open(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("detail")
        except (ValueError, AttributeError):
            detail = None
        raise Failed(detail if isinstance(detail, str) else "工作台返回错误 %s" % e.code)
    except (urllib.error.URLError, OSError) as e:
        raise Failed("连不上工作台（%s）：%s" % (SITE, getattr(e, "reason", e)))
    except ValueError:
        raise Failed("工作台返回的不是查询结果，可能被公司网关拦下了，确认连着公司网络再试")


def login(_):
    token = getpass.getpass("粘贴令牌后回车（不会显示出来）：").strip()
    me = get("me", token)
    os.makedirs(os.path.dirname(CONFIG), mode=0o700, exist_ok=True)
    fd = os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token)
    os.chmod(CONFIG, 0o600)
    print("登录好了：%s，令牌 %s 到期" % (me["name"], me["expires_at"][:10]))
    return 0


def logout(_):
    try:
        os.remove(CONFIG)
        print("本机的令牌删掉了。不再用的话，到工作台把它也停用")
    except FileNotFoundError:
        print("本机没有保存令牌")
    return 0


def whoami(_):
    me = get("me", saved_token())
    print("%s，令牌「%s」%s 到期" % (me["name"], me["token"], me["expires_at"][:10]))
    return 0


def customer(args):
    data = get("customer", saved_token(), name=" ".join(args.name), changes=args.changes)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        show(data)
    return 0 if data["found"] else 3


def show(d):
    if not d["found"]:
        if d["candidates"]:
            print("「%s」没有完全对得上的客户，是不是这些：" % d["query"])
            for c in d["candidates"]:
                print("  " + c)
        else:
            print("没找到「%s」，换客户简称试试" % d["query"])
        return
    print(d["customer"])
    for p in d["products"]:
        print("\n%s%s" % (p["product"], "（%s）" % p["service"] if p["service"] else ""))
        print("  负责人：技术支持 %s，运维 %s" % (p["tech_support"] or "没登记", p["ops_support"] or "没登记"))
        if not p["environments"]:
            print("  版本：没登记环境")
        for e in p["environments"]:
            where = "%s%s" % (e["environment"], "/" + e["business_line"] if e["business_line"] else "")
            extra = "，%s" % e["as_of"] if e["as_of"] else ""
            print("  %s：%s" % (where, "%s（%s%s）" % (e["version"], STATUS[e["status"]], extra) if e["version"] else STATUS["missing"]))
        for r in p["references"]:
            print("  参考：%s%s（%s%s）" % (r["environment"] + " " if r["environment"] else "", r["version"], r["source"],
                                         "，" + r["as_of"] if r["as_of"] else ""))
    if d["recent_changes"]:
        print("\n最近版本变更")
        for c in d["recent_changes"]:
            print("  %s%s  %s%s  %s → %s  %s%s" % (
                c["date"] or "日期不详", "（计划）" if c.get("date_is_plan") else "", c["product"],
                " " + c["environment"] if c["environment"] else "", c["from_version"] or "未填", c["to_version"] or "未填",
                c["kind"] + c["status"], "，" + c["people"] if c["people"] else ""))
    for w in d["warnings"]:
        print("\n注意：" + w)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")  # Windows 默认编码打不出部分中文
    parser = argparse.ArgumentParser(prog="wb", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", metavar="命令")
    for name, fn, text in (("login", login, "粘贴令牌登录"), ("logout", logout, "删掉本机的令牌"), ("whoami", whoami, "看现在是谁")):
        sub.add_parser(name, help=text).set_defaults(run=fn)
    c = sub.add_parser("customer", help="查一家客户的版本、变更、负责人")
    c.add_argument("name", nargs="+", metavar="客户名")
    c.add_argument("--json", action="store_true", help="输出 JSON")
    c.add_argument("--changes", type=int, default=5, choices=range(0, 21), metavar="0-20", help="最近变更列几条，默认 5")
    c.set_defaults(run=customer)
    args = parser.parse_args()
    if not args.cmd:
        parser.print_help()
        return 2
    try:
        return args.run(args)
    except Failed as e:
        print(str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    sys.exit(main())
