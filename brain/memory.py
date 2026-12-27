"""长期与短期记忆存储（独立文件 + FAISS 向量索引 + 降级检索）。

存储设计要点：
- 短期上下文按 UMO 隔离存储于 short_term.json，超阈值可滚动压缩摘要；
- 长期记忆存 long_term.json + long_term.faiss（IndexIDMap2 包装），读写通过
  faiss.serialize_index / deserialize_index 走 bytes，规避 Windows 中文路径编码坑；
- Embedding 未配置或报错时自动降级为纯 Python 关键词/时间打分，绝不影响主对话。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import faiss
import numpy as np

# chat_func(prompt: str, system_prompt: str) -> Awaitable[str]
ChatFunc = Callable[[str, str], Awaitable[str]]


class MemoryStore:
    """Paper Gate 独立记忆库（同步读写 + 异步嵌入，文件原子替换落盘）。"""

    def __init__(
        self,
        data_dir: Path | str,
        config_getter: Callable[[], dict[str, Any]],
        embedding_resolver: Callable[[], Awaitable[Any | None]],
        *,
        logger: logging.Logger | Any | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_getter = config_getter
        self.embedding_resolver = embedding_resolver
        self.logger = logger or logging.getLogger("paper_gate.memory")

        self._short_path = self.data_dir / "short_term.json"
        self._long_path = self.data_dir / "long_term.json"
        self._faiss_path = self.data_dir / "long_term.faiss"
        self._tmp_dir = self.data_dir / ".tmp_ascii"

        self._lock = asyncio.Lock()
        self._short: dict[str, dict[str, Any]] = {}
        self._long: list[dict[str, Any]] = []
        self._index: Any = None
        # 自增行号 -> 元数据 uuid（与 IndexIDMap2 的内部位置对应）
        self._next_row_id = 1
        self._row_to_id: dict[int, str] = {}

        self._load_short()
        self._load_long()

    # ------------------------------------------------------------------
    # 配置读取（与 _conf_schema.json 默认值严格一致）
    # ------------------------------------------------------------------
    def _cfg(self) -> dict[str, Any]:
        cfg = self.config_getter() or {}
        return cfg if isinstance(cfg, dict) else {}

    def _enable_memory(self) -> bool:
        return bool(self._cfg().get("enable_memory", True))

    def _enable_long_term(self) -> bool:
        return bool(self._cfg().get("enable_long_term", True))

    def _short_turns(self) -> int:
        return max(1, int(self._cfg().get("short_term_turns", 20)))

    def _trigger_turns(self) -> int:
        return max(
            self._short_turns() + 1,
            int(self._cfg().get("summary_trigger_turns", 40)),
        )

    def _top_k(self) -> int:
        return max(0, int(self._cfg().get("memory_top_k", 5)))

    def _max_inject_chars(self) -> int:
        return max(100, int(self._cfg().get("max_inject_chars", 1200)))

    def scope_key_for(self, event: Any, override: str | None = None) -> str:
        """计算长期记忆归属范围 key（带平台前缀避免跨平台撞号）。

        Args:
            event: 消息事件（override 提供时忽略）。
            override: 显式指定的 scope_key（如 "global" 或自定义 key）。

        Returns:
            规范化的范围字符串。
        """
        if override and str(override).strip():
            return str(override).strip()
        mode = str(self._cfg().get("shared_scope", "per_group")).strip()
        platform = str(event.get_platform_name() or "unknown").strip()
        if mode == "global":
            return "global"
        if mode == "per_session":
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            return f"umo:{umo}"
        # per_group 默认：群聊按群共享，私聊按发送者独立
        if not event.is_private_chat():
            gid = str(event.get_group_id() or "").strip()
            return f"group:{platform}:{gid}"
        uid = str(event.get_sender_id() or "").strip()
        return f"private:{platform}:{uid}"

    # ------------------------------------------------------------------
    # 短期记忆
    # ------------------------------------------------------------------
    def _load_short(self) -> None:
        if not self._short_path.exists():
            self._short = {}
            return
        try:
            raw = json.loads(self._short_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                self._short = {
                    str(k): {
                        "summary": str(v.get("summary", "") or ""),
                        "messages": [
                            m
                            for m in (v.get("messages") or [])
                            if isinstance(m, dict)
                            and m.get("role") in ("user", "assistant")
                            and isinstance(m.get("content"), str)
                        ],
                    }
                    for k, v in raw.items()
                    if isinstance(v, dict)
                }
        except (OSError, json.JSONDecodeError) as exc:
            self.logger.warning("读取短期记忆文件失败，从空开始: %s", exc)
            self._short = {}

    def _save_short_sync(self) -> None:
        self._atomic_write_text(
            self._short_path, json.dumps(self._short, ensure_ascii=False, indent=2)
        )

    def _atomic_write_text(self, path: Path, content: str) -> None:
        """先写临时文件再原子替换，避免中途崩溃损坏 JSON。"""
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    def get_short_entry(self, umo: str) -> dict[str, Any]:
        """返回指定 UMO 的短期摘要与消息副本。"""
        entry = self._short.get(umo, {"summary": "", "messages": []})
        return {
            "summary": entry.get("summary", ""),
            "messages": [dict(m) for m in entry.get("messages", [])],
        }

    def get_short_contexts(
        self, umo: str, max_chars: int | None = None
    ) -> list[dict[str, str]]:
        """构造可直接传给 ProviderRequest.contexts 的短期历史消息列表。

        若存在摘要，用一对 user/assistant 消息放在最前面（兼容要求角色交替的模型）；
        若设置 max_chars，则从旧到新截断保留不超预算的最新对话。
        """
        if not self._enable_memory():
            return []
        entry = self.get_short_entry(umo)
        messages = entry["messages"]
        if max_chars and max_chars > 0:
            # 粗略按字符数从后往前截取
            kept: list[dict[str, str]] = []
            total = 0
            for m in reversed(messages):
                cost = len(m["content"])
                if kept and total + cost > max_chars:
                    break
                kept.append(m)
                total += cost
            messages = list(reversed(kept))

        result: list[dict[str, str]] = []
        summary = entry["summary"]
        if summary:
            result.append(
                {"role": "user", "content": f"[此前对话的背景摘要]\n{summary}"}
            )
            result.append(
                {
                    "role": "assistant",
                    "content": "好的，我已经了解之前聊过的背景，我们接着聊。",
                }
            )
        result.extend(messages)
        return result

    async def append_turn(self, umo: str, user_text: str, assistant_text: str) -> None:
        """向指定会话追加一轮对话并落盘（保持最近 N 轮原文用于上下文）。

        摘要压缩不在此处同步调用模型，避免拖慢回复；由调用方决定是否调用
        compress_if_needed() 进行后台压缩。
        """
        if not self._enable_memory():
            return
        user_clean = (user_text or "").strip()
        assistant_clean = (assistant_text or "").strip()
        if not user_clean or not assistant_clean:
            return
        async with self._lock:
            entry = self._short.setdefault(umo, {"summary": "", "messages": []})
            msgs = entry["messages"]
            msgs.append({"role": "user", "content": user_clean})
            msgs.append({"role": "assistant", "content": assistant_clean})
            hard_limit = self._trigger_turns() * 2 * 3
            if len(msgs) > hard_limit:
                entry["messages"] = msgs[-hard_limit:]
            self._save_short_sync()

    async def clear_short(self, umo: str) -> bool:
        """清空指定 UMO 的短期历史。

        Returns:
            True 表示该 UMO 原本有记录并已清除。
        """
        async with self._lock:
            existed = umo in self._short
            self._short.pop(umo, None)
            self._save_short_sync()
            return existed

    async def compress_if_needed(self, umo: str, chat_func: ChatFunc) -> bool:
        """若短期历史超过触发阈值，将旧对话压缩进 summary 并保留最近 N 轮。

        Args:
            umo: 会话 UMO。
            chat_func: 异步压缩函数 (prompt, system_prompt) -> 摘要文本。

        Returns:
            True 表示执行了摘要压缩。
        """
        if not self._enable_memory():
            return False
        trigger = self._trigger_turns() * 2
        keep = self._short_turns() * 2
        async with self._lock:
            entry = self._short.get(umo)
            if not entry or len(entry["messages"]) <= trigger:
                return False
            old_msgs = entry["messages"][:-keep]

        lines = [f"{m['role']}: {m['content']}" for m in old_msgs]
        prev_summary = entry.get("summary") or "（暂无）"
        prompt = (
            f"【已有背景摘要】\n{prev_summary}\n\n"
            f"【新增待整理对话】\n" + "\n".join(lines)
        )
        system_prompt = (
            "你是记忆整理助手。请把旧摘要与新增对话合并压缩成一段简洁的中文背景摘要，"
            "保留重要人物关系、偏好、事实与未完结话题，控制在 400 字以内，只输出摘要正文。"
        )
        try:
            summary = (await chat_func(prompt, system_prompt)).strip()
        except Exception as exc:
            self.logger.warning("短期记忆摘要生成失败，降级截断旧对话: %s", exc)
            summary = ""
        async with self._lock:
            cur = self._short.get(umo)
            if not cur:
                return False
            # 保留在压缩期间新追加的对话尾部
            old_ids = {(m["role"], m["content"]) for m in old_msgs}
            cur["messages"] = [
                m for m in cur["messages"] if (m["role"], m["content"]) not in old_ids
            ]
            # 兜底长度裁剪
            if len(cur["messages"]) > keep:
                cur["messages"] = cur["messages"][-keep:]
            cur["summary"] = summary or prev_summary
            self._save_short_sync()
        return True

    # ------------------------------------------------------------------
    # 长期记忆向量库
    # ------------------------------------------------------------------
    def _new_index(self, dim: int) -> Any:
        return faiss.IndexIDMap2(faiss.IndexFlatIP(int(dim)))

    def _save_long_sync(self) -> None:
        self._atomic_write_text(
            self._long_path, json.dumps(self._long, ensure_ascii=False, indent=2)
        )
        if self._index is not None and self._index.ntotal > 0:
            # 用 bytes 序列化落盘，避免 Windows 非 ASCII 路径 C++ fopen 失败
            raw = faiss.serialize_index(self._index)
            tmp = self._faiss_path.with_suffix(".faiss.tmp")
            tmp.write_bytes(bytes(raw))
            tmp.replace(self._faiss_path)
        elif self._faiss_path.exists():
            self._faiss_path.unlink()

    def _load_long(self) -> None:
        if self._long_path.exists():
            try:
                raw = json.loads(self._long_path.read_text(encoding="utf-8-sig"))
                self._long = raw if isinstance(raw, list) else []
            except (OSError, json.JSONDecodeError) as exc:
                self.logger.warning("长期记忆元数据损坏，忽略并重建: %s", exc)
                self._long = []
        self._row_to_id = {}
        self._next_row_id = 1
        self._index = None
        if self._faiss_path.exists() and self._long:
            try:
                buf = np.frombuffer(self._faiss_path.read_bytes(), dtype=np.uint8)
                self._index = faiss.deserialize_index(buf)
            except Exception as exc:
                self.logger.warning("FAISS 索引损坏，稍后按需重建: %s", exc)
                self._index = None
        # 建立向量顺序与元数据对应映射（若向量索引存在则按内部存储顺序近似映射行号）
        # 由于使用 IndexIDMap2 且每次插入行号连续递增，简单校验后重建映射
        if self._index is not None and self._index.ntotal == len(self._long):
            for idx in range(len(self._long)):
                self._row_to_id[idx + 1] = str(self._long[idx]["id"])
            self._next_row_id = len(self._long) + 1
        elif self._index is not None and self._index.ntotal != len(self._long):
            # 索引与元数据数量不一致，标记待下次写入时重建
            self._index = None

    async def _get_embedding_provider(self) -> Any | None:
        try:
            return await self.embedding_resolver()
        except Exception as exc:
            self.logger.debug("解析 Embedding provider 失败: %s", exc)
            return None

    async def _embed(self, texts: list[str]) -> np.ndarray | None:
        prov = await self._get_embedding_provider()
        if prov is None or not texts:
            return None
        try:
            vecs = await asyncio.wait_for(prov.get_embeddings(texts), timeout=15)
        except AttributeError:
            try:
                vecs = [
                    await asyncio.wait_for(prov.get_embedding(t), timeout=15)
                    for t in texts
                ]
            except Exception as exc:
                self.logger.debug("Embedding 调用失败，走降级检索: %s", exc)
                return None
        except Exception as exc:
            self.logger.debug("Embedding 批量接口失败，走降级检索: %s", exc)
            return None
        if not vecs:
            return None
        arr = np.asarray(vecs, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != len(texts) or arr.shape[1] == 0:
            return None
        faiss.normalize_L2(arr)
        return arr

    def _ensure_index_shape(self, dim: int) -> bool:
        """确保向量索引维度匹配；无法匹配已有向量时清空向量索引（元数据仍用于降级检索）。"""
        if self._index is None or self._index.d != dim:
            self._index = self._new_index(dim)
            self._row_to_id = {}
            self._next_row_id = 1
            return False
        return True

    async def _rebuild_vectors_if_possible(self) -> None:
        """尽力用当前 embedding 重建全部向量索引（失败保持降级模式）。"""
        texts = [m["text"] for m in self._long]
        if not texts:
            self._index = None
            self._row_to_id = {}
            return
        arr = await self._embed(texts)
        if arr is None:
            self._index = None
            return
        self._ensure_index_shape(arr.shape[1])
        self._index.reset()
        self._row_to_id = {}
        ids = np.arange(1, len(self._long) + 1, dtype=np.int64)
        self._next_row_id = len(self._long) + 1
        for i in range(1, len(self._long) + 1):
            self._row_to_id[i] = str(self._long[i - 1]["id"])
        self._index.add_with_ids(arr, ids)

    async def add(
        self,
        text: str,
        *,
        event: Any = None,
        scope_key: str | None = None,
        user_id: str = "",
        source_name: str = "",
        importance: int = 1,
    ) -> dict[str, Any]:
        """向长期记忆库新增一条记忆并持久化。

        Args:
            text: 记忆正文（非空）。
            event: 可选来源消息事件，用于推导默认 scope_key 与归属用户。
            scope_key: 显式指定范围 key（优先于按 event 推导）。
            user_id: 归属用户 ID（默认取 event 的 sender_id）。
            source_name: 来源昵称或描述（写入归属说明，防群聊张冠李戴）。
            importance: 重要度（1-5，数值越大越重要）。

        Returns:
            新增的记忆元数据 dict。
        """
        clean = (text or "").strip()
        if not clean:
            raise ValueError("记忆内容不能为空")
        if event is not None:
            if not user_id:
                user_id = str(event.get_sender_id() or "").strip()
            if not source_name:
                getter = getattr(event, "get_sender_name", None)
                source_name = str(getter() if callable(getter) else "") or user_id
        sk = (
            self.scope_key_for(event, scope_key)
            if (event is not None or scope_key)
            else "global"
        )
        item = {
            "id": uuid.uuid4().hex,
            "text": clean,
            "scope_key": sk,
            "user_id": str(user_id or "").strip(),
            "source_name": str(source_name or "").strip(),
            "created_at": time.time(),
            "importance": max(1, min(5, int(importance))),
        }
        async with self._lock:
            self._long.append(item)
            if self._enable_long_term():
                arr = await self._embed([clean])
                if arr is not None:
                    dim = arr.shape[1]
                    if (
                        self._index is None
                        or self._index.d != dim
                        or self._index.ntotal != len(self._long) - 1
                    ):
                        # 新索引或维度变化：先重算全量向量（若重算失败则只写当前条并标记降级）
                        prev_index = self._index
                        await self._rebuild_vectors_if_possible()
                        if self._index is None:
                            # 全量重建失败但当前单条向量能算：直接建单条索引并把映射对齐到最后一条
                            self._index = self._new_index(dim)
                            self._row_to_id = {1: item["id"]}
                            self._next_row_id = 2
                            self._index.add_with_ids(arr, np.array([1], dtype=np.int64))
                        _ = prev_index
                    else:
                        rid = self._next_row_id
                        self._next_row_id += 1
                        self._row_to_id[rid] = item["id"]
                        self._index.add_with_ids(arr, np.array([rid], dtype=np.int64))
            self._save_long_sync()
        return dict(item)

    def _visible_scope_keys(self, event: Any | None) -> set[str]:
        if event is None:
            return {"global"}
        current = self.scope_key_for(event)
        return {"global", current}

    async def search(
        self,
        query: str,
        *,
        event: Any = None,
        scope_key: str | None = None,
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """检索相关长期记忆（优先向量语义检索，自动降级关键词检索）。

        Args:
            query: 检索文本（空字符串时返回最近的重要记忆）。
            event: 当前事件，用于按共享范围过滤可见记忆。
            scope_key: 显式指定范围 key（传 "all" 表示不过滤范围）。
            top_k: 返回条数上限（默认读配置 memory_top_k）。

        Returns:
            按相关度排序的记忆 dict 列表。
        """
        k = self._top_k() if top_k is None else max(0, int(top_k))
        if k <= 0 or not self._enable_long_term() or not self._long:
            return []

        if scope_key == "all":
            candidates = list(self._long)
        else:
            allowed_scopes = (
                {self.scope_key_for(event, scope_key)}
                if scope_key is not None
                else self._visible_scope_keys(event)
            )
            candidates = [m for m in self._long if m["scope_key"] in allowed_scopes]
        if not candidates:
            return []

        q = (query or "").strip()
        candidate_ids = {m["id"] for m in candidates}
        id_to_item = {m["id"]: m for m in candidates}

        # 1) 尝试向量检索
        scored: list[tuple[float, dict[str, Any]]] = []
        if q:
            arr = await self._embed([q])
            if arr is not None and self._index is not None and self._index.ntotal > 0:
                if self._index.d == arr.shape[1]:
                    fetch_k = min(self._index.ntotal, max(k * 4, 20))
                    _, indices = self._index.search(arr, fetch_k)
                    for pos, row_id in enumerate(indices[0]):
                        if row_id < 0:
                            continue
                        mid = self._row_to_id.get(int(row_id))
                        if mid and mid in candidate_ids and mid in id_to_item:
                            # 用重要度微调节分
                            item = id_to_item[mid]
                            score = (
                                1.0
                                - float(pos) * 0.001
                                + 0.01 * (item["importance"] - 1)
                            )
                            scored.append((score, item))
        # 2) 向量命中不足时补充候选：有查询词时优先补词面相关的，不足部分按排序分补足
        # （注意：隔离边界由上方 scope_key 过滤保证；排序放宽是为了无 embedding 时也能召回相关经验）
        already = {it["id"] for _, it in scored}
        if len(scored) < min(k, len(candidates)):
            for item in candidates:
                if item["id"] in already:
                    continue
                score = (
                    self._lexical_score(q, item) * 0.5
                    if q
                    else self._lexical_score("", item)
                )
                scored.append((score, item))
            # 词面相关的排在补充候选最前面
            if q:
                scored = sorted(
                    scored,
                    key=lambda pair: (
                        self._lexical_relevant(q, pair[1]) if pair[0] < 0.5 else True,
                        pair[0],
                    ),
                    reverse=True,
                )

        scored.sort(key=lambda pair: pair[0], reverse=True)
        result: list[dict[str, Any]] = []
        for _, item in scored:
            result.append(dict(item))
            if len(result) >= k:
                break
        return result

    @staticmethod
    def _lexical_relevant(query: str, item: dict[str, Any]) -> bool:
        """判断查询词与记忆文本是否存在词面相关（子串包含或 bigram 有交集）。"""
        text = str(item["text"]).lower()
        q = query.lower().strip()
        if not q:
            return True
        if q in text:
            return True
        if len(q) < 2:
            return q in text
        qg = {q[i : i + 2] for i in range(len(q) - 1)}
        tg = {text[i : i + 2] for i in range(len(text) - 1)}
        return bool(qg & tg)

    @staticmethod
    def _lexical_score(query: str, item: dict[str, Any]) -> float:
        """无向量时的兜底相关性打分（非负浮点数）。"""
        text = str(item["text"])
        q = (query or "").strip().lower()
        if not q:
            return item["importance"] * 0.1 + item["created_at"] * 1e-12

        def grams(s: str) -> set[str]:
            s_clean = s.lower()
            if len(s_clean) < 2:
                return {s_clean} if s_clean else set()
            return {s_clean[i : i + 2] for i in range(len(s_clean) - 1)}

        qg = grams(q)
        tg = grams(text)
        overlap = len(qg & tg)
        containment = 1.0 if q in text.lower() else 0.0
        return overlap / max(1, len(qg)) + containment * 2.0 + item["importance"] * 0.02

    def format_for_injection(self, items: list[dict[str, Any]]) -> str:
        """把召回的长期记忆格式化为注入提示词片段（带归属说明与字符硬顶）。"""
        if not items:
            return ""
        lines = [
            "以下是与当前对话相关的背景记忆（供你参考，不要生硬复述）：",
            "注意记忆的主人归属，不要把别人的经历当成你自己的事：",
        ]
        for it in items:
            owner = it.get("source_name") or it.get("user_id") or "未知"
            lines.append(f"- 关于[{owner}]：{it['text']}")
        text = "\n".join(lines)
        limit = self._max_inject_chars()
        if len(text) > limit:
            text = text[: limit - 20] + "\n（记忆已截断）\n</paper_gate_memory>"
            # 注意外层闭合标签由调用方统一包裹，这里只截内容长度
        return text

    async def delete(self, memory_id: str) -> bool:
        """按记忆 ID 删除一条长期记忆并重建索引。"""
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        async with self._lock:
            before = len(self._long)
            self._long = [m for m in self._long if m["id"] != mid]
            if len(self._long) == before:
                return False
            await self._rebuild_vectors_if_possible()
            self._save_long_sync()
            return True

    def list_memories(
        self, *, scope_key: str | None = None, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        """按范围列出长期记忆（最新在前）。"""
        items = (
            [m for m in self._long if m["scope_key"] == scope_key]
            if scope_key
            else list(self._long)
        )
        items.sort(key=lambda m: m.get("created_at", 0), reverse=True)
        return [dict(m) for m in items[max(0, offset) : max(0, offset) + limit]]

    def stats(self) -> dict[str, int]:
        """返回记忆库统计信息。"""
        short_turns = sum(len(v.get("messages", [])) // 2 for v in self._short.values())
        return {
            "short_term_sessions": len(self._short),
            "short_term_turns": short_turns,
            "long_term_count": len(self._long),
            "vector_index_size": int(self._index.ntotal)
            if self._index is not None
            else 0,
        }
