"""售后数字人知识检索：生成回复建议前，到售后数字人（自建实例）的检索服务里查相关知识。

售后数字人是知识的唯一来源，工作台不另存一份。检索服务是 JSON-RPC 形式的 MCP 接口（POST /messages），
这里只用到其中几个只读工具：

- case_match / case_card：BI 纠错卡（技术支持对常答错问题的更正），命中且覆盖度够（candidate=true）才读全文
- search：按「限定手册、限定 FAQ、不限类型」三路检索（和知数里的售后数字人技能一致），合并去重
- read_article：前几篇读全文，其余只用摘要

检索服务地址留空表示不查；查询失败不影响生成建议，只是没有参考资料，并把原因记在建议上。
"""

import json
import logging
import re
from typing import Any

import httpx
from pydantic import BaseModel

from app.ai import embedding, net
from app.config import settings

log = logging.getLogger(__name__)

# 检索结果的来源类型 → 显示名
KIND_LABELS = {
    "card": "纠错卡",
    "manual": "产品手册",
    "faq": "FAQ",
    "ticket": "历史工单",
    "bug": "缺陷单",
    "sop": "处理规范",
    "wiki": "知识文章",
    # 工作台自己的相似问答（app/ai/similar.py）
    "workbench": "工作台知识",
    "history": "历史回复",
}
# 知识库的产品前缀 → 适用分支
BRANCHES = {"bi": "有数", "zs": "知数", "ed": "数据中台"}

# 纯寒暄、确认类消息不查知识库
_SMALL_TALK = re.compile(r"^(好的?|好滴|嗯+|哦+|收到|了解|明白|知道了|谢谢|多谢|感谢|辛苦了?|ok|okay|thx|thanks|👍)+$", re.I)
_MENTION = re.compile(r"@\S+")
_NOT_WORD = re.compile(r"[\W_]+")
_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?", re.S)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


class KnowledgeError(Exception):
    pass


class KnowledgeItem(BaseModel):
    """一条参考知识。content 只用于拼提示词，不保存；其余字段保存在建议上，供工作台显示引用。"""

    ref: str = ""  # 提示词里的编号，如 K1
    kind: str  # card / manual / faq / ticket / bug / sop / wiki
    branch: str  # 有数 / 知数 / 通用
    title: str
    source_id: str  # 纠错卡的 card_id，或文档文件名
    url: str | None = None
    card_status: str | None = None  # 纠错卡状态：draft 表示技术支持还没确认
    snippet: str = ""
    content: str = ""
    cited: bool = False
    # 相似问答才有：谁写的、哪个群、相似度
    author: str | None = None
    group_name: str | None = None
    score: float | None = None

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def to_prompt(self) -> str:
        head = f"[{self.ref}] {self.kind_label}｜{self.branch}"
        if self.kind == "workbench":
            return f"{head}｜技术支持已审核\n{self.content}"
        if self.kind == "history":
            where = f"在「{self.group_name}」" if self.group_name else ""
            return f"[{self.ref}] 历史回复｜技术支持{self.author or ''}以前{where}发出，未经审核\n{self.content}"
        if self.kind == "card":
            head += "｜草稿，技术支持还没确认" if self.card_status == "draft" else "｜技术支持已确认"
        link = f"\n公开链接（客户能打开）：{self.url}" if self.public_url else ""
        return f"{head}\n标题：{self.title}{link}\n{self.content or self.snippet}"

    @property
    def public_url(self) -> bool:
        """产品手册和 FAQ 的原文是公开帮助文档，链接可以发给客户；工单、缺陷单是内部系统，不给链接。"""
        return bool(self.url and self.kind in ("manual", "faq") and self.url.startswith("https://")
                    and "overmind" not in self.url)

    def to_record(self) -> dict:
        return self.model_dump(exclude={"content"})


def search_query(text: str) -> str | None:
    """从客户消息里取检索用的问题；寒暄、过短的消息返回 None（不查）。"""
    q = _MENTION.sub(" ", text or "").strip()
    core = _NOT_WORD.sub("", q)
    if len(core) < 4 or _SMALL_TALK.match(core):
        return None
    return q[:300]


def skip_reason(text: str) -> str | None:
    """不查售后数字人的原因；要查时返回 None。"""
    if not settings.knowledge_mcp_url:
        return "没配置售后数字人知识库"
    if search_query(text) is None:
        return "寒暄、确认类消息，没查知识库"
    return None


def _branch(prefix_source: str) -> str:
    return BRANCHES.get((prefix_source or "").split("-", 1)[0].lower(), "通用")


def _clean_article(text: str) -> tuple[str, str | None]:
    """去掉文章头部元数据和图片，返回 (正文, 原文链接)。"""
    url = None
    m = _FRONTMATTER.match(text)
    if m:
        u = re.search(r"^source_url:\s*\"?([^\"\n]+)\"?\s*$", m.group(1), re.M)
        if u and u.group(1).startswith("http"):
            url = u.group(1).strip()
        text = text[m.end():]
    text = _IMAGE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, url


# ---- 重排序 ----
# 三路各取前 RERANK_POOL 篇、轮流合并去重后，按三个名次融合重排，再取前几篇给模型：
#   原合并名次 + 问题与「标题+摘要」的 bge-m3 向量相似度名次 + 0.5 × 标题被问题覆盖的比例名次（RRF，k=60）。
# 依据：2026-11-27 评测（有数/知数 120 题、数据中台 36 题，奇偶两半交叉留出），正确文档进前 6
# 从 74→84、23→27，没有原来前 3 掉出前 6 的题；检索服务建索引不算标题，标题几乎等于问题的手册常排在第 10 名开外。
# 向量模型没配置或调用失败时保持原合并顺序。
RERANK_POOL = 20
_RRF_K = 60
_TITLE_WEIGHT = 0.5
_TITLE_PREFIX = re.compile(r"^(faq|info|demo)[-：: ]*")
_WORD_PARTS = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+")


def _words(text: str | None) -> set[str]:
    """中文切成相邻两字、英文数字按词，去掉 FAQ/INFO/DEMO 这类标题前缀。"""
    out: set[str] = set()
    for part in _WORD_PARTS.findall(_TITLE_PREFIX.sub("", (text or "").lower())):
        if "\u4e00" <= part[0] <= "\u9fff" and len(part) > 1:
            out.update(part[i:i + 2] for i in range(len(part) - 1))
        else:
            out.add(part)
    return out


def _ranks(scores: list[float]) -> list[int]:
    """分数从高到低的名次（1 起），同分按原顺序。"""
    order = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
    ranks = [0] * len(scores)
    for pos, i in enumerate(order, 1):
        ranks[i] = pos
    return ranks


def rerank(query: str, rows: list[dict]) -> list[dict]:
    if len(rows) < 2:
        return rows
    client = embedding.get_client()
    if client is None:
        return rows
    texts = [query[:1500]] + [f"{(r.get('title') or '').strip()}\n{(r.get('snippet') or '').strip()}"[:1500] for r in rows]
    try:
        qv, *vecs = client.embed(texts)
    except embedding.EmbeddingError as exc:
        log.warning("重排序用的向量模型调用失败，按原顺序：%s", exc)
        return rows
    qn = sum(x * x for x in qv) ** 0.5 or 1.0
    sims = [sum(a * b for a, b in zip(qv, v)) / (qn * ((sum(x * x for x in v) ** 0.5) or 1.0)) for v in vecs]
    q = _words(query)
    cover = [len(t & q) / len(t) if (t := _words(r.get("title"))) else 0.0 for r in rows]
    v_rank, t_rank = _ranks(sims), _ranks(cover)
    score = [1 / (_RRF_K + i + 1) + 1 / (_RRF_K + v_rank[i]) + _TITLE_WEIGHT / (_RRF_K + t_rank[i])
             for i in range(len(rows))]
    return [rows[i] for i in sorted(range(len(rows)), key=lambda i: (-score[i], i))]


class KnowledgeClient:
    def __init__(self, url: str, timeout: float = 15, client: httpx.Client | None = None):
        self.url = url
        self._client = client or httpx.Client(timeout=timeout, trust_env=False)

    def call(self, tool: str, arguments: dict) -> Any:
        """调用检索服务的一个工具，返回解析后的结果（JSON 解析不了时返回原文）。"""
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        try:
            r = net.connect(lambda: self._client.post(self.url, json=body, headers={"X-Agent": "shouhou-workbench"}),
                            net.QUICK)
            r.raise_for_status()
            data = r.json()
            if "error" in data:
                raise KnowledgeError(f"{tool} 返回错误：{str(data['error'])[:200]}")
            text = data["result"]["content"][0]["text"]
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise KnowledgeError(f"{tool} 调用失败：{exc}") from exc
        try:
            return json.loads(text)
        except ValueError:
            return text

    # ---- 纠错卡 ----
    def cards(self, query: str, product: str) -> list[KnowledgeItem]:
        res = self.call("case_match", {"query": query, "top_k": 3, "product": product})
        if not isinstance(res, dict) or res.get("status") != "ok":
            return []  # 该产品没有卡库时返回 unavailable，不算错误
        items = []
        for hit in res.get("hits") or []:
            if not hit.get("candidate") or not hit.get("card_id"):
                continue
            card = self.call("case_card", {"card_id": hit["card_id"]})
            if not isinstance(card, dict) or card.get("found") is False or not card.get("answer"):
                continue
            lines = [f"适用的问题：{card.get('question', '')}", f"答案：{card['answer']}"]
            if card.get("not_applicable"):
                lines.append(f"不适用：{card['not_applicable']}")
            must_not = card.get("must_not")
            if must_not:
                lines.append("不能说：" + ("；".join(map(str, must_not)) if isinstance(must_not, list) else str(must_not)))
            if card.get("internal_note"):
                lines.append(f"内部说明（只供判断，不要写进回复）：{card['internal_note']}")
            if card.get("versions"):
                lines.append(f"适用版本：{card['versions']}")
            if card.get("visibility") and card["visibility"] != "public":
                lines.append("这张卡标为内部，答案不要直接发给客户")
            items.append(KnowledgeItem(
                kind="card", branch=_branch(card.get("product") or hit["card_id"]),
                title=card.get("title") or hit.get("title") or hit["card_id"], source_id=hit["card_id"],
                card_status=card.get("card_status"), snippet=card["answer"][:200], content="\n".join(lines)))
        return items

    # ---- 手册、FAQ、工单 ----
    def documents(self, query: str, product: str, top: int, read_full: int, max_chars: int) -> list[KnowledgeItem]:
        return self.materialize(self.ranked(query, product)[:top], read_full, max_chars)

    def ranked(self, query: str, product: str) -> list[dict]:
        """一个产品的候选文档：三路各取前 RERANK_POOL 篇，轮流合并去重后重排（还没读全文）。"""
        routes = []
        for source_type in ("manual", "faq", ""):
            res = self.call("search", {"query": query, "top": RERANK_POOL, "product": product, "type": source_type})
            routes.append((res.get("results") if isinstance(res, dict) else None) or [])
        # 三路轮流取，按文件去重
        merged, seen = [], set()
        for rank in range(max((len(r) for r in routes), default=0)):
            for results in routes:
                if rank < len(results):
                    r = results[rank]
                    f = r.get("file")
                    if f and f not in seen:
                        seen.add(f)
                        merged.append(r)
        return rerank(query, merged)

    def materialize(self, rows: list[dict], read_full: int, max_chars: int) -> list[KnowledgeItem]:
        """把候选文档读成参考资料：每篇都读一下取原文链接，正文只给前 read_full 篇。"""
        items = []
        for i, r in enumerate(rows):
            item = KnowledgeItem(
                kind=r.get("source") or "wiki", branch=_branch(r.get("index") or r["file"]),
                title=(r.get("title") or r["file"]).strip(), source_id=r["file"],
                snippet=_IMAGE.sub("", r.get("snippet") or "").strip()[:200])
            # 单篇读不到时只用摘要
            try:
                text = self.call("read_article", {"file": r["file"]})
            except KnowledgeError as exc:
                log.warning("读售后数字人文章失败 %s：%s", r["file"], exc)
                text = None
            if isinstance(text, str) and not text.startswith("File not found"):
                body, item.url = _clean_article(text)
                if i < read_full:
                    item.content = body[:max_chars] + ("…（后略）" if len(body) > max_chars else "")
            items.append(item)
        return items


    # ---- 文档配图 ----
    def images(self, item: KnowledgeItem) -> list[dict]:
        """一篇手册或 FAQ 的配图，按原文先后：带所在段落标题、图前文字，并按地址合并离线识别的文字，去掉装饰图。
        原文读不到图时退回离线识别，再退回原文图片接口。只返回公开帮助文档上的图（study.sf.163.com）；
        工单、缺陷单的图多是客户环境截图，一律不取。"""
        if not item.public_url:
            return []
        try:
            res = self.call("image_caption", {"file": item.source_id})
        except KnowledgeError:
            res = None
        captions = {}
        for img in (res.get("images") if isinstance(res, dict) else None) or []:
            url = _image_url(img.get("url") or "", item.url or "")
            if url:
                captions[url] = img
        try:
            article = self.call("read_article", {"file": item.source_id})
        except KnowledgeError:
            article = None
        if isinstance(article, str) and not article.startswith("File not found"):
            parsed = _article_images(article, item.url or "")
            if parsed:
                out = []
                for img in parsed:
                    info = captions.get(img["url"], {})
                    caption = info.get("caption") or ""
                    if "装饰图" in caption:
                        continue
                    recognized = " ".join(x for x in (caption, info.get("ocr_text") or "") if x)
                    img["text"] = recognized or _image_alt(img.pop("alt"))
                    img.pop("alt", None)
                    out.append(img)
                return out
        out = []
        for url, img in captions.items():
            caption = img.get("caption") or ""
            if "装饰图" not in caption:
                out.append({"url": url, "section": img.get("sec_title") or "", "before": "",
                            "group": img.get("sec_title") or "",
                            "text": " ".join(x for x in (caption, img.get("ocr_text") or "") if x)})
        if captions:
            return out
        try:
            res = self.call("get_article_images", {"file": item.source_id})
        except KnowledgeError:
            return []
        for img in (res.get("images") if isinstance(res, dict) else None) or []:
            url = _image_url(img.get("url") or "", item.url or "")
            if url:
                out.append({"url": url, "section": "", "before": "", "group": "",
                            "text": _image_alt(img.get("alt") or "")})
        return out


PUBLIC_IMAGE_PREFIX = "https://study.sf.163.com/documents/uploads/"
_SPACE = re.compile(r"/documents/read/([^/]+)/")


def _image_url(url: str, source_url: str) -> str | None:
    """原文里的图片地址转成完整的公开地址：/documents/uploads/... 补上域名；
    ../attachments/YYYYMM/x.png 换成 /documents/uploads/projects/{空间}/YYYYMM/x.png，空间取原文链接里 /documents/read/ 后的第一段。
    先去掉两边的尖括号和地址后面的 Markdown 标题（"标题" 或 '标题'），否则拼出来的地址打不开。"""
    url = url.strip().split(maxsplit=1)[0] if url.strip() else ""
    url = url.removeprefix("<").removesuffix(">")
    if url.startswith(PUBLIC_IMAGE_PREFIX):
        return url
    if url.startswith("/documents/uploads/"):
        return "https://study.sf.163.com" + url
    if url.startswith("../attachments/"):
        m = _SPACE.search(source_url)
        if m:
            return f"{PUBLIC_IMAGE_PREFIX}projects/{m.group(1)}/{url[len('../attachments/'):]}"
    return None


_ARTICLE_IMAGE = re.compile(
    r'!\[([^\]]*)\]\(([^)]*)\)|<img\b[^>]*?\bsrc\s*=\s*["\']([^"\']+)["\'][^>]*>', re.I)
_HTML_ALT = re.compile(r'\balt\s*=\s*["\']([^"\']*)["\']', re.I)
_HEADING = re.compile(r'^\s{0,3}#{1,4}\s+(.+?)\s*#*\s*$')
_FENCE = re.compile(r'^\s{0,3}(```|~~~)')


def _image_alt(alt: str) -> str:
    alt = alt.strip()
    return "" if alt.lower() in ("image", "图片") else alt


def _article_images(article: str, source_url: str) -> list[dict]:
    """按原文顺序记录图片、最近标题和图前同段文字。"""
    article = _FRONTMATTER.sub("", article, count=1)
    images, section, before, paragraph, group = [], "", "", [], 0
    fence = None  # 代码块里的「# 注释」不是标题（中台文档里 shell、SQL 示例很多）
    for line in article.splitlines():
        mark = _FENCE.match(line)
        if mark and (fence is None or mark.group(1)[0] == fence):
            fence = mark.group(1)[0] if fence is None else None
            continue
        if fence is not None:
            continue
        heading = _HEADING.match(line)
        if heading:
            section, before, paragraph, group = heading.group(1), "", [], group + 1
            continue
        if not line.strip():
            if paragraph:
                before, paragraph = " ".join(paragraph), []
            continue
        pos = 0
        for match in _ARTICLE_IMAGE.finditer(line):
            preceding = line[pos:match.start()].strip()
            if preceding:
                paragraph.append(preceding)
            nearby = " ".join(paragraph) if paragraph else before
            url = _image_url(match.group(2) or match.group(3) or "", source_url)
            if url:
                html_alt = _HTML_ALT.search(match.group()) if match.group(3) else None
                images.append({"url": url, "section": section, "before": nearby[:200],
                               "alt": match.group(1) or (html_alt.group(1) if html_alt else ""), "group": group})
            pos = match.end()
        trailing = line[pos:].strip()
        if trailing:
            paragraph.append(trailing)
    return images


def _bigrams(text: str) -> set[str]:
    out: set[str] = set()
    for part in _WORD_PARTS.findall((text or "").lower()):
        if "\u4e00" <= part[0] <= "\u9fff" and len(part) > 1:
            out.update(part[i:i + 2] for i in range(len(part) - 1))
        elif len(part) > 1:
            out.add(part)
    return out


MAX_IMAGES = 3


def pick_images(client: KnowledgeClient | None, items: list[KnowledgeItem], text: str) -> list[dict]:
    """给建议挑文档截图，规则同售后数字人：只看建议引用了的手册和 FAQ，按引用顺序，全部最多 MAX_IMAGES 张。
    每篇先取和问答最相关那一段的第一张图（入口图），再按重合程度补；同一篇按原文先后输出。
    不调用任何模型（截图不发给模型）。查不到或出错时返回空。"""
    if client is None:
        return []
    want = _bigrams(text)
    seen, out = set(), []
    for item in (k for k in items if k.cited and k.kind in ("manual", "faq")):
        if len(out) >= MAX_IMAGES:
            break
        try:
            imgs = client.images(item)
        except Exception:  # noqa: BLE001  配图是可选的
            log.warning("取文档配图失败 %s", item.source_id, exc_info=True)
            continue
        hits = [len(_bigrams(f"{img['section']} {img['before']} {img['text']}") & want) for img in imgs]
        groups = {}
        for img in imgs:
            groups.setdefault(img["group"], set()).update(_bigrams(f"{img['section']} {img['before']} {img['text']}"))
        relevant = max(groups, key=lambda group: len(groups[group] & want), default=None)
        chosen = []
        if relevant is not None and len(groups[relevant] & want) >= 2:
            entrance = next((i for i, img in enumerate(imgs)
                             if img["group"] == relevant and img["url"] not in seen), None)
            if entrance is not None:
                chosen.append(entrance)
        candidates = sorted(range(len(imgs)), key=lambda i: (-hits[i], i))
        for i in candidates:
            img = imgs[i]
            if (hits[i] >= 2 or (item.kind == "faq" and len(imgs) <= 2 and not img["text"].strip())) \
                    and i not in chosen and img["url"] not in seen:
                chosen.append(i)
        selected = []
        for i in chosen:
            img = imgs[i]
            if img["url"] in seen:
                continue
            seen.add(img["url"])
            selected.append(i)
            if len(selected) >= MAX_IMAGES - len(out):
                break
        for i in sorted(selected):
            img = imgs[i]
            out.append({"url": img["url"], "section": img["section"], "ref": item.ref,
                        "doc_title": item.title, "doc_url": item.url})
        log.info("文档配图 %s：%s", item.source_id, [(imgs[i]["url"], hits[i]) for i in sorted(selected)])
    return out


def append_links(reply: str, items: list[KnowledgeItem], limit: int = 3) -> str:
    """回复末尾附上依据的公开文档链接（建议引用了的手册、FAQ），回复里已经有的链接不重复加。"""
    links = []
    for k in items:
        if k.cited and k.public_url and k.url not in reply and k.url not in [u for _, u in links]:
            links.append((k.title, k.url))
    if not links:
        return reply
    lines = [f"《{t}》{u}" for t, u in links[:limit]]
    return reply.rstrip() + "\n\n参考文档：\n" + "\n".join(lines)


_client: KnowledgeClient | None = None


def get_client() -> KnowledgeClient | None:
    global _client
    if not settings.knowledge_mcp_url:
        return None
    if _client is None:
        _client = KnowledgeClient(settings.knowledge_mcp_url, settings.knowledge_timeout)
    return _client


def set_client(client: KnowledgeClient | None) -> None:
    global _client
    _client = client


def retrieve(text: str, products: list[str] | None = None) -> list[KnowledgeItem]:
    """按客户消息查参考知识：纠错卡在前，然后是手册、FAQ、工单。没配置或不需要查时返回空。

    products 是检索服务的产品参数（bi / zs / ed，见 app.ai.products.mcp_products），不传查默认产品。
    几个产品都查时，各自重排后按名次轮流合并、按文件去重，总篇数不变，最后只读入选的几篇。
    失败抛 KnowledgeError。
    """
    client = get_client()
    query = search_query(text)
    if client is None or query is None:
        return []
    products = products or [settings.knowledge_product]
    cards: list[KnowledgeItem] = []
    per_product: list[list[dict]] = []
    for product in products:
        cards += client.cards(query, product)
        per_product.append(client.ranked(query, product))
    seen: set[str] = set()
    cards = [c for c in cards if not (c.source_id in seen or seen.add(c.source_id))]
    rows: list[dict] = []
    for rank in range(max((len(p) for p in per_product), default=0)):
        for p in per_product:
            if rank < len(p) and p[rank]["file"] not in seen:
                seen.add(p[rank]["file"])
                rows.append(p[rank])
    items = cards + client.materialize(rows[: settings.knowledge_top], settings.knowledge_read_full,
                                       settings.knowledge_article_chars)
    for i, item in enumerate(items, 1):
        item.ref = f"K{i}"
    return items
