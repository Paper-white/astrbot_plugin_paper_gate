"""分层记忆的 AstrBot 向量与重排服务适配器。"""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ...brain.service import usage_scope

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider

    from ...sdk import ModuleContext

_TIMEOUT = 8.0


def _safe(name: str) -> str:
    if not re.fullmatch(r"[\w./:-]{1,128}", name) or re.search(
        r"//|\bsk-|\bBearer\b", name, re.I
    ):
        return "名称已隐藏"
    return name


class Providers:
    """按当前事件选择已加载的服务；构造和状态查询不发请求。"""

    def __init__(
        self, ctx: ModuleContext, event: AstrMessageEvent, config: dict
    ) -> None:
        self._master = ctx.master
        self._event = event
        memory = getattr(ctx.master, "config", {}).get("memory") or {}
        self._names: dict[str, str] = {}
        self.embed_key = ""

        def select(source: str) -> EmbeddingProvider | RerankProvider | None:
            key = f"{source}_provider_id"
            wanted = (
                str(config.get(key) or "").strip() or str(memory.get(key) or "").strip()
            )
            self._names[source] = _safe(wanted) if wanted else "自动"
            try:
                context = ctx.master.context
                providers = (
                    context.get_all_embedding_providers()
                    if source == "embedding"
                    else context.get_all_rerank_providers()
                )
                for provider in providers:
                    metadata = provider.provider_config
                    pid = str(metadata.get("id") or "").strip()
                    if not pid or (wanted and pid != wanted):
                        continue
                    # 4.30.5 的 OpenAI/Gemini embedding 未调用 set_model；
                    # Xinference 的 model 又是客户端句柄，不能直接字符串化。
                    model = getattr(provider, "model", None)
                    if not isinstance(model, str) or not model.strip():
                        model = provider.get_model() or metadata.get(f"{source}_model")
                    model = model.strip() if isinstance(model, str) else ""
                    self._names[source] = _safe(model or pid)
                    if source == "embedding":
                        if not model:
                            return None
                        self.embed_key = json.dumps(
                            [pid, model, int(provider.get_dim() or 0)],
                            ensure_ascii=False,
                        )
                    return provider
            except Exception:
                # 第三方适配器的元数据错误不应拖垮另一个服务或暴露配置。
                return None
            return None

        self._embedding = select("embedding")
        self._rerank = select("rerank")
        self.rerank_ready = self._rerank is not None

    @asynccontextmanager
    async def _request(self, source: str) -> AsyncIterator[None]:
        status = "error"
        try:
            async with asyncio.timeout(_TIMEOUT):
                yield
            status = "ok"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except TimeoutError:
            status = "timeout"
            raise RuntimeError("模型请求超时") from None
        except Exception:
            raise RuntimeError("模型请求失败") from None
        finally:
            try:
                platform, group_id = usage_scope(self._event)
                self._master.usage_stats.record(
                    source=source,
                    model=self._names[source],
                    platform=platform,
                    group_id=group_id,
                    calls=1,
                    status=status,
                )
            except Exception:
                # 统计不可用时仍须保留业务结果和原始取消语义。
                if logger := getattr(self._master, "logger", None):
                    logger.warning("分层记忆模型用量统计失败")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """批量获取等维、有限的向量，模型不可用或响应非法时抛 RuntimeError。"""
        if not texts:
            return []
        if self._embedding is None:
            raise RuntimeError("向量模型未加载")
        async with self._request("embedding"):
            rows = await self._embedding.get_embeddings(texts)
            if len(rows) != len(texts) or not rows[0]:
                raise ValueError
            for row in rows:
                if (
                    len(row) != len(rows[0])
                    or not all(math.isfinite(x) for x in row)
                    or not any(row)
                ):
                    raise ValueError
            return rows

    async def rerank(self, query: str, texts: list[str]) -> list[int]:
        """按 RerankResult 的相关度降序返回候选下标，不用原顺序冒充成功。"""
        if not texts:
            return []
        if self._rerank is None:
            raise RuntimeError("重排模型未加载")
        async with self._request("rerank"):
            results = await self._rerank.rerank(
                query, documents=texts, top_n=len(texts)
            )
            seen = set()
            for item in results:
                if (
                    type(item.index) is not int
                    or not 0 <= item.index < len(texts)
                    or item.index in seen
                    or not math.isfinite(item.relevance_score)
                ):
                    raise ValueError
                seen.add(item.index)
            if len(seen) != len(texts):
                raise ValueError
            return [
                item.index for item in sorted(results, key=lambda r: -r.relevance_score)
            ]

    def status(self) -> str:
        """只报告加载状态，不推断服务连通性。"""
        return (
            f"向量 {self._names['embedding']}：{'已加载' if self.embed_key else '未加载'}\n"
            f"重排 {self._names['rerank']}：{'已加载' if self.rerank_ready else '未加载'}"
        )

    async def probe(self) -> str:
        """仅以固定中文样本独立测试两项服务，不发送真实聊天或记忆。"""
        query = "雨天出门带什么？"
        try:
            vectors = await self.embed([query])
            embedding = f"成功，{len(vectors[0])} 维"
        except RuntimeError as exc:
            embedding = str(exc)
        try:
            await self.rerank(query, ["小猫正在睡觉。", "下雨出门要带伞。"])
            rerank = "成功"
        except RuntimeError as exc:
            rerank = str(exc)
        return f"向量实测：{embedding}\n重排实测：{rerank}"
