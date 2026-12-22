"""向量模型（embedding）：OpenAI 兼容的 /v1/embeddings 接口，配置见 EMBEDDING_*。

服务只在内网时经本机 SSH 隧道访问；隧道断了相似问答检索就查不了，回复建议照常生成。
"""

import time

import httpx

from app.ai import net, usage
from app.config import settings


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


class EmbeddingError(Exception):
    pass


class EmbeddingClient:
    def __init__(self, base_url: str, model: str, api_key: str = "", dim: int = 1024, timeout: float = 10,
                 client: httpx.Client | None = None, batch_size: int = 10):
        self.url = base_url.rstrip("/") + "/embeddings"
        self.model, self.api_key, self.dim = model, api_key, dim
        # 公司模型网关的向量模型每次最多收 10 条（text-embedding-v4），多了分几次发
        self.batch_size = max(1, batch_size)
        # 内网地址经本机隧道访问，不走系统代理
        self._client = client or httpx.Client(timeout=timeout, trust_env=False)

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            vectors.extend(self._embed_batch(texts[i:i + self.batch_size]))
        return vectors

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        started = time.monotonic()
        try:
            r = net.connect(lambda: self._client.post(self.url, json={"model": self.model, "input": texts}, headers=headers),
                            net.QUICK)
            r.raise_for_status()
            body = r.json()
            rows = sorted(body["data"], key=lambda d: d.get("index", 0))
            vectors = [[float(x) for x in d["embedding"]] for d in rows]
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            usage.record("embedding", self.model, ok=False, duration_ms=_ms(started), error=str(exc))
            raise EmbeddingError(f"向量模型调用失败：{exc}") from exc
        tokens = usage.openai_tokens(body.get("usage") if isinstance(body, dict) else None)
        usage.record("embedding", body.get("model") or self.model,
                     tokens[0] if tokens else sum(usage.estimate(t) for t in texts),
                     estimated=tokens is None, duration_ms=_ms(started))
        if len(vectors) != len(texts) or any(len(v) != self.dim for v in vectors):
            raise EmbeddingError(f"向量模型返回的条数或维度不对（应为 {len(texts)} 条 {self.dim} 维）")
        return vectors


_client: EmbeddingClient | None = None


def get_client() -> EmbeddingClient | None:
    """没配置 embedding 时返回 None（不查相似问答）。"""
    global _client
    if _client is not None:
        return _client
    if not (settings.embedding_base_url and settings.embedding_model):
        return None
    _client = EmbeddingClient(settings.embedding_base_url, settings.embedding_model, settings.embedding_api_key,
                              settings.embedding_dim, settings.embedding_timeout,
                              batch_size=settings.embedding_batch_size)
    return _client


def set_client(client: EmbeddingClient | None) -> None:
    global _client
    _client = client
