"""仅对调用方已授权的本群事实与事件做混合召回，不读取档案或持久化索引。"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING

from .scope import Scope

if TYPE_CHECKING:
    from .providers import Providers

try:
    import faiss
    import numpy as np
except (ImportError, OSError, RuntimeError):
    faiss = None

_BUDGET = 2.6
_EMBED_TIMEOUT = 1.7
_MAX_GROUPS = 12
_BATCH = 16
_STOP = re.compile(
    r"我们|你们|这个|那个|怎么|什么|之前|最近|还记得|有没有|一下|请问|本群|群里|[的了吗呢啊呀吧是]"
)


@dataclass(slots=True)
class _Group:
    model: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    vectors: dict[bytes, np.ndarray] = field(default_factory=dict)
    queries: OrderedDict[bytes, np.ndarray] = field(default_factory=OrderedDict)
    index: faiss.IndexFlatIP | None = None


_cache: OrderedDict[tuple[str, str], _Group] = OrderedDict()


def clear_cache() -> None:
    """卸载或配置变更时丢弃所有派生索引；在途请求不会回填全局缓存。"""
    _cache.clear()


def _terms(text: str) -> set[str]:
    # 汉字用连续双字避免单个常用字造成误召回，英文与数字按整词匹配。
    terms = set()
    for word in re.findall(
        r"[\u3400-\u9fff]+|[a-z0-9]+", _STOP.sub(" ", text.casefold())
    ):
        if word.isascii():
            if len(word) > 1:
                terms.add(word)
        else:
            terms.update(word[i : i + 2] for i in range(len(word) - 1))
    return terms


async def _semantic(
    group: _Group, query: str, docs: list[str], providers: Providers
) -> dict[str, float]:
    keys = {sha256(doc.encode()).digest(): doc for doc in docs}
    q = sha256(query.encode()).digest()
    previous = group.index
    async with group.lock:
        vectors = {k: row for k, row in group.vectors.items() if k in keys}
        question = vectors.get(q)
        if question is None:
            question = group.queries.get(q)
        batch = {} if question is not None else {q: query}
        # 同一波并发查询共享刚完成的补齐，不因排队而连续发送整个群库。
        if previous is group.index or not vectors:
            for k, doc in keys.items():
                if k not in vectors and k not in group.queries:
                    batch[k] = doc
                    if len(batch) == _BATCH:
                        break
        if batch:
            result = await providers.embed(list(batch.values()))
            matrix = np.asarray(result)
            if (
                matrix.ndim != 2
                or matrix.dtype.kind not in "fiu"
                or len(matrix) != len(batch)
                or not 1 <= matrix.shape[1] <= 8192
                or not np.isfinite(matrix).all()
            ):
                raise ValueError("向量格式错误")
            norms = np.linalg.norm(matrix.astype(np.float64), axis=1, keepdims=True)
            if not np.isfinite(norms).all() or (norms == 0).any():
                raise ValueError("向量无法归一化")
            # 各行独立持有内存，淘汰单条时不让同批其他行保留整块矩阵。
            rows = {
                k: row.astype(np.float32)
                for k, row in zip(batch, matrix / norms, strict=True)
            }
            question = rows.get(q, question)
            vectors.update((k, v) for k, v in rows.items() if k in keys)
        for k, row in group.queries.items():
            if k in keys:
                vectors[k] = row
        if question is None or not vectors:
            return {}
        if any(len(row) != len(question) for row in vectors.values()):
            group.vectors.clear()
            group.queries.clear()
            group.index = None
            raise ValueError("向量维度变化")
        if group.index is None or vectors.keys() != group.vectors.keys():
            index = faiss.IndexFlatIP(len(question))
            index.add(np.stack(list(vectors.values())))
            group.index, group.vectors = index, vectors
        group.queries[q] = question
        group.queries.move_to_end(q)
        if len(group.queries) > 8:
            group.queries.popitem(last=False)
        scores, positions = group.index.search(question[None, :], len(vectors))
        indexed = list(group.vectors)
        return {
            keys[indexed[i]]: float(score)
            for score, i in zip(scores[0], positions[0], strict=True)
            if i >= 0 and score >= 0.65
        }


async def rank_group(
    scope: Scope, query: str, docs: list[str], providers: Providers, *, limit: int = 3
) -> list[str]:
    """融合本地关键词、短语和本群余弦相似度，按需重排。

    Args:
        scope: 当前事件已核实的实例和群。
        query: 当前检索问题。
        docs: 当前群授权可见的事实及事件文本，不含个人档案。
        providers: 当前请求绑定的模型接口。
        limit: 最多返回条数。

    Returns:
        相关的输入原文；模型不可用时按本地得分降级。
    """
    query = query.strip()
    if not scope.platform or not scope.group_id or not query or limit <= 0:
        return []
    docs = list(dict.fromkeys(doc for doc in docs[:350] if doc.strip()))
    if not docs:
        return []
    deadline = asyncio.get_running_loop().time() + _BUDGET
    terms = _terms(query)
    scores = {}
    for doc in docs:
        overlap = len(terms & _terms(doc))
        if terms and query.casefold() in doc.casefold():
            scores[doc] = 1.0
        elif overlap and (coverage := overlap / len(terms)) >= 0.25:
            scores[doc] = coverage * 0.85
    semantic = None
    try:
        model = getattr(providers, "embed_key", "")
        if faiss is not None and model:
            key = (scope.platform, scope.group_id)
            group = _cache.get(key)
            if group is None or group.model != model:
                group = _cache[key] = _Group(model)
            _cache.move_to_end(key)
            if len(_cache) > _MAX_GROUPS:
                _cache.popitem(last=False)
            async with asyncio.timeout_at(
                min(deadline, asyncio.get_running_loop().time() + _EMBED_TIMEOUT)
            ):
                semantic = await _semantic(
                    group,
                    query,
                    sorted(docs, key=lambda doc: -scores.get(doc, 0)),
                    providers,
                )
            for doc, similarity in semantic.items():
                scores[doc] = scores.get(doc, 0) + 0.8 * similarity
    except Exception:
        # 供应商异常可能包含请求全文，保留本地得分，不转发异常内容。
        semantic = None
    candidates = sorted(
        (doc for doc in docs if doc in scores), key=scores.__getitem__, reverse=True
    )[:10]
    try:
        if (
            semantic is not None
            and len(candidates) > 1
            and providers.rerank_ready
            and asyncio.get_running_loop().time() < deadline
        ):
            async with asyncio.timeout_at(deadline):
                order = await providers.rerank(query, candidates.copy())
            if all(type(i) is int for i in order) and sorted(order) == list(
                range(len(candidates))
            ):
                candidates = [candidates[i] for i in order]
    except Exception:
        return candidates[:limit]
    return candidates[:limit]
