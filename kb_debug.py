"""Dashboard 只读检索预览。Embedding / Rerank 可能计费，不发起聊天。"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import Any


async def retrieve_preview(
    gate: Any, config: Callable[[], dict[str, Any]], query: str, group_id: str
) -> dict[str, Any]:
    """按当前绑定调用 AstrBot 原生检索，返回有界预览，不记录查询和原生错误。"""
    start = time.monotonic()
    cfg = config()
    top_k = cfg["kb_top_k"]
    data = {
        "mode": cfg["kb_mode"],
        "top_k": top_k,
        "kb_names": [],
        "results": [],
        "context_chars": 0,
    }

    def finish(status: str, message: str) -> dict[str, Any]:
        return {
            **data,
            "status": status,
            "message": message,
            "elapsed_ms": int((time.monotonic() - start) * 1000),
        }

    if not cfg["kb_enabled"]:
        return finish("disabled", "知识库未启用。")
    names = gate.engine.get_bound_kb_names(group_id)
    if not names:
        return finish("unbound", "当前作用域未绑定知识库。")
    manager = getattr(getattr(gate, "context", None), "kb_manager", None)
    retrieve = getattr(manager, "retrieve", None)
    if not callable(retrieve):
        return finish("unavailable", "原生知识库服务不可用。")
    try:
        raw = await asyncio.wait_for(
            retrieve(
                query=query, kb_names=list(names), top_k_fusion=20, top_m_final=top_k
            ),
            timeout=15.0,
        )
    except TimeoutError:
        return finish("timeout", "知识库检索超时。")
    except Exception:
        # 原生异常可能包含模型凭据或正文，不能透传或记录堆栈。
        return finish("error", "知识库检索失败，请检查知识库及模型配置。")

    # 合并上下文无法按库拆分，检索期间撤权必须整批丢弃。
    if not config()["kb_enabled"]:
        return finish("disabled", "知识库已停用。")
    if not set(names).issubset(gate.engine.get_bound_kb_names(group_id)):
        return finish("unbound", "知识库绑定已变更，请重新检索。")
    data["kb_names"] = names
    if raw is None:
        return finish("empty", "本次未命中，不能据此断言全库未收录。")
    if not isinstance(raw, dict) or not raw:
        return finish("unavailable", "绑定的知识库不可用。")
    context = raw.get("context_text")
    context = context if isinstance(context, str) else ""
    rows = raw.get("results")
    # 4.30.5 返回 results[].content/doc_name，旧实现可能只有合并正文。
    if not rows and context.strip():
        rows = [{"content": context}]
    if not isinstance(rows, list):
        return finish("unavailable", "原生检索结果格式不可用。")

    results = []
    for row in rows[:top_k]:
        if not isinstance(row, dict):
            continue
        name = row.get("kb_name")
        if name and name not in names:
            return finish("error", "返回的片段不属于当前绑定。")
        text = row.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        score = row.get("score")
        if type(score) not in (float, int) or not math.isfinite(score):
            score = None
        source = row.get("doc_name")
        chunk_id = row.get("chunk_id")
        results.append(
            {
                "text": text[:2000],
                "source": source[:256] if isinstance(source, str) else "",
                "kb_name": name if isinstance(name, str) else "",
                "chunk_id": chunk_id[:128] if isinstance(chunk_id, str) else "",
                "score": score,
            }
        )
    data["results"] = results
    data["context_chars"] = len(context)
    if not results:
        return finish("empty", "本次未命中。")
    return finish("hit", "检索完成，每条最多预览 2000 字符。")
