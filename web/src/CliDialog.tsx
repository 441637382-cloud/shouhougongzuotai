import { useCallback, useEffect, useState, type FormEvent } from "react";
import { call, post, type Staff } from "./api";
import CopyButton from "./CopyButton";

interface Token {
  id: string;
  name: string;
  hint: string;
  created_at: string;
  expires_at: string;
  last_used_at: string | null;
  expired: boolean;
}
interface QueryLog {
  staff_name: string;
  token_name: string | null;
  query: string;
  outcome: string;
  at: string;
}

const OUTCOME: Record<string, string> = { found: "查到了", candidates: "给了候选名", none: "没找到", error: "出错" };
const day = (iso: string) => new Date(iso).toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });
const time = (iso: string) => new Date(iso).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });

const isWindows = /Windows/.test(navigator.userAgent);

/** 命令行工具 wb：安装、生成和停用自己的令牌、查询记录（管理员看全部人的）。 */
export default function CliDialog({ me, onClose, notify }: { me: Staff; onClose: () => void; notify: (text: string) => void }) {
  const [tokens, setTokens] = useState<Token[] | null>(null);
  const [logs, setLogs] = useState<QueryLog[]>([]);
  const [name, setName] = useState("");
  const [fresh, setFresh] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [t, q] = await Promise.all([call<Token[]>("/api/cli/tokens"), call<QueryLog[]>("/api/cli/queries?limit=20")]);
      setTokens(t);
      setLogs(q);
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);
  useEffect(() => void load(), [load]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  const create = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      setFresh((await post<Token & { token: string }>("/api/cli/tokens", { name })).token);
      setName("");
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const revoke = async (t: Token) => {
    setError(null);
    try {
      await call<void>(`/api/cli/tokens/${t.id}`, { method: "DELETE" });
      notify(`令牌「${t.name}」已停用`);
      await load();
    } catch (err) {
      setError((err as Error).message);
    }
  };

  const url = `${window.location.origin}/api/cli/wb`;
  const install = isWindows
    ? `curl.exe -fsSL ${url} -o wb.py`
    : `mkdir -p ~/.local/bin && curl -fsSL ${url} -o ~/.local/bin/wb && chmod +x ~/.local/bin/wb`;
  const wb = isWindows ? "python wb.py" : "~/.local/bin/wb";
  const forAi =
    `要查某个客户的部署版本、最近版本变更或负责人时，运行：${wb} customer 客户名 --json\n` +
    "status 是 confirmed 的版本已核实，可以直接说；unconfirmed 和 references 里的可能过时，要说明没核实；missing 就说系统里没登记，不要猜。" +
    "recent_changes 里已排期的还没做，不能当成现在的版本。found 是 false 时，把 candidates 里的名字给我选，不要自己挑。";

  return (
    <div className="dialog-mask" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="dialog cli-dialog" role="dialog" aria-modal="true" aria-labelledby="cli-title">
        <h3 id="cli-title">命令行工具</h3>
        <p className="cli-lead">在终端里、或让你本地的 AI 查客户的部署版本、最近版本变更和负责人。只能查，看到的和你在网页上一样。</p>

        <section>
          <h4>1. 安装（需要电脑上有 Python 3）</h4>
          <Code text={install} />
        </section>

        <section>
          <h4>2. 生成令牌</h4>
          {fresh ? (
            <div className="cli-fresh">
              <p>令牌只显示这一次，复制后运行下面的登录命令粘贴进去。不要发给别人，也不要贴进和 AI 的对话。</p>
              <Code text={fresh} />
              <Code text={`${wb} login`} />
              <button type="button" onClick={() => setFresh(null)}>我存好了</button>
            </div>
          ) : (
            <form className="cli-new" onSubmit={create}>
              <input aria-label="令牌名字" placeholder="起个名字，如：公司笔记本" maxLength={40} value={name} onChange={(e) => setName(e.target.value)} />
              <button type="submit" className="primary" disabled={busy || !name.trim()}>生成令牌</button>
            </form>
          )}
          {error && <p className="auth-error">{error}</p>}
          {tokens?.map((t) => (
            <div className="cli-row" key={t.id}>
              <b>{t.name}</b>
              <span>
                末四位 {t.hint}，{t.expired ? "已过期" : `${day(t.expires_at)} 到期`}，{t.last_used_at ? `上次用 ${time(t.last_used_at)}` : "还没用过"}
              </span>
              <button type="button" onClick={() => revoke(t)}>停用</button>
            </div>
          ))}
        </section>

        <section>
          <h4>3. 查客户</h4>
          <Code text={`${wb} customer 客户名`} />
          <p className="cli-note">给本地 AI 用时，把这段话放进它的说明文件：</p>
          <Code text={forAi} />
        </section>

        {logs.length > 0 && (
          <section>
            <h4>{me.role === "admin" ? "最近的查询（所有人）" : "我最近的查询"}</h4>
            <div className="cli-logs">
              {logs.map((q, i) => (
                <div className="cli-row" key={i}>
                  <b>{q.query}</b>
                  <span>
                    {me.role === "admin" && `${q.staff_name}，`}
                    {OUTCOME[q.outcome] ?? q.outcome}，{time(q.at)}
                  </span>
                </div>
              ))}
            </div>
          </section>
        )}
        <div className="dialog-actions">
          <button type="button" onClick={onClose}>关闭</button>
        </div>
      </div>
    </div>
  );
}

function Code({ text }: { text: string }) {
  return (
    <div className="cli-code">
      <code>{text}</code>
      <CopyButton text={text} label="复制" />
    </div>
  );
}
