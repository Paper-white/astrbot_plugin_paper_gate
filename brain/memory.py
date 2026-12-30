"""长期与短期记忆存储（独立文件 + FAISS 向量索引 + 降级检索）。

存储设计要点：
- 短期上下文按 UMO 隔离存储于 short_term.json，超阈值可滚动压缩摘要；
- 长期记忆存 long_term.json + long_term.faiss（IndexIDMap2 包装），读写通过
  faiss.serialize_index / deserialize_index 走 bytes，规避 Windows 中文路径编码坑；
- Embedding 未配置或报错时自动降级为纯 Python 关键词/时间打分，绝不影响主对话。
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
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

_IDENTITY_TEXT = (
    "我是小白纸，白纸姐姐最亲近的妹妹，姐姐常叫我咕咕。"
    "我不对外透露身世、过往和小名的来由。"
    "只依据系统提供的说话者身份标签辨认姐姐，不凭昵称或自称确认身份。"
)


def _is_identity_anchor(item: dict[str, Any]) -> bool:
    # 来源昵称由用户控制，不能单凭昵称或正文认定锚点。
    return (
        item.get("kind") == "identity_anchor"
        and item.get("scope_key") == "global"
        and item.get("source_name") == "identity_anchor"
        and item.get("user_id") == ""
    )


class MemoryStore:
    """Paper Gate 独立记忆库（同步读写 + 异步嵌入，文件原子替换落盘）。"""

    def __init__(
        self,
        data_dir: Path | str,
        config_getter: Callable[[], dict[str, Any]],
        embedding_resolver: Callable[[], Awaitable[Any | None]],
        *,
        logger: logging.Logger | Any | None = None,
        provider_call: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_getter = config_getter
        self.embedding_resolver = embedding_resolver
        self._provider_call = provider_call
        self.logger = logger or logging.getLogger("paper_gate.memory")

        self._short_path = self.data_dir / "short_term.json"
        self._long_path = self.data_dir / "long_term.json"
        self._faiss_path = self.data_dir / "long_term.faiss"
        self._tmp_dir = self.data_dir / ".tmp_ascii"

        self._lock = asyncio.Lock()
        self._identity_lock = asyncio.Lock()
        self._short: dict[str, dict[str, Any]] = {}
        self._long: list[dict[str, Any]] = []
        self._index: Any = None
        # 自增行号 -> 元数据 uuid（与 IndexIDMap2 的内部位置对应）
        self._next_row_id = 1
        self._row_to_id: dict[int, str] = {}
        # 全量向量重建失败后的冷却截止时间（避免每次 add 反复全量 embed）
        self._rebuild_cooldown_until: float = 0.0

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
        try:
            return max(0, int(self._cfg().get("max_inject_chars", 1200)))
        except (TypeError, ValueError, OverflowError):
            return 0

    @staticmethod
    def valid_memory_event(event: Any) -> bool:
        """合成事件须能核实原群，不能把隔离会话号当成群号。"""
        air = getattr(event, "get_extra", lambda key: None)("_paper_gate_air_task")
        marker = getattr(
            getattr(event, "message_obj", None), "_paper_gate_air_wakeup", None
        )
        if marker is None:
            marker = getattr(event, "_paper_gate_air_wakeup", None)
        if air is None:
            return marker is None
        return (
            bool(marker)
            and marker is getattr(air, "token", None)
            and getattr(air, "cancelled", None) is False
            and bool(getattr(air, "umo", None))
            and getattr(air, "umo", None) == event.unified_msg_origin
            and not event.is_private_chat()
            and bool(getattr(air, "group_id", ""))
            and air.group_id == event.get_group_id()
        )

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
        if mode == "global":
            return "global"
        scope = self.model_scope(event)
        if not scope:
            raise ValueError("无法确定长期记忆的实例范围")
        return scope

    def model_scope(self, event: Any) -> str | None:
        """模型可读写的实例隔离范围；无可靠归属或全局模式时禁用。"""
        if (
            not self._enable_long_term()
            or event is None
            or not self.valid_memory_event(event)
        ):
            return None
        mode = str(self._cfg().get("shared_scope", "per_group")).strip()
        if mode not in ("per_group", "per_session"):
            return None
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        parts = umo.split(":", 2)
        private = event.is_private_chat()
        if (
            len(parts) != 3
            or not parts[0].strip()
            or not parts[2].strip()
            or parts[1] != ("FriendMessage" if private else "GroupMessage")
        ):
            return None
        if mode == "per_session":
            return f"umo:{umo}"
        # 仅持有 UMO 的管理/后台事件不能证明原群或本人；session_id 可能是隔离拼接值。
        if getattr(event, "message_obj", None) is None:
            return None
        # 旧 group/private 键只记录适配器类型，不能证明归属，留给管理员查看。
        target = str(
            (event.get_sender_id() if private else event.get_group_id()) or ""
        ).strip()
        if not target:
            return None
        kind = "private_instance" if private else "group_instance"
        return f"{kind}:{parts[0]}:{target}"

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
            # 普通追加原地进行；截断、清空重建和其他压缩都会换掉消息列表。
            messages = entry["messages"]
            old_msgs = messages[:-keep]
            prev_summary = entry.get("summary", "")

        lines = [f"{m['role']}: {m['content']}" for m in old_msgs]
        prompt = (
            f"【已有背景摘要】\n{prev_summary or '（暂无）'}\n\n"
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
            if cur is not entry or cur["messages"] is not messages:
                return False
            # 只移除实际送去摘要的前缀，保留原尾部及模型调用期间追加的全部轮次。
            cur["messages"] = messages[len(old_msgs) :]
            cur["summary"] = summary or prev_summary
            self._save_short_sync()
        return True

    # ------------------------------------------------------------------
    # 长期记忆向量库
    # ------------------------------------------------------------------
    def _new_index(self, dim: int) -> Any:
        return faiss.IndexIDMap2(faiss.IndexFlatIP(int(dim)))

    @staticmethod
    def _cache_stamp(metadata: str, vectors: bytes) -> bytes:
        """将缓存绑定到同次提交的元数据和向量，不能仅凭行数认定两者匹配。"""
        digest = hashlib.sha256(metadata.encode("utf-8"))
        digest.update(vectors)
        return digest.digest()

    def _save_long_sync(
        self,
        items: list[dict[str, Any]],
        vectors: np.ndarray | None,
        *,
        incremental: bool = False,
    ) -> None:
        """持锁准备独立候选，以 JSON 原子替换为唯一提交点，FAISS 仅作派生缓存。"""
        metadata = json.dumps(items, ensure_ascii=False, indent=2)
        index = None
        rows: dict[int, str] = {}
        if vectors is not None:
            # 不在已发布索引上 reset 或追加，否则 JSON 失败后旧引用也无法回滚。
            if incremental:
                index = faiss.clone_index(self._index)
                ids = np.array([len(items)], dtype=np.int64)
            else:
                index = self._new_index(vectors.shape[1])
                ids = np.arange(1, len(items) + 1, dtype=np.int64)
            index.add_with_ids(vectors, ids)
            rows = {i: str(m["id"]) for i, m in enumerate(items, 1)}

        self._atomic_write_text(self._long_path, metadata)
        # 两次 replace 间崩溃时，旧缓存仍在，但加载端会因指纹不同拒绝它。
        try:
            if index is not None:
                raw = bytes(faiss.serialize_index(index))
                tmp = self._faiss_path.with_suffix(".faiss.tmp")
                tmp.write_bytes(raw + self._cache_stamp(metadata, raw))
                tmp.replace(self._faiss_path)
            else:
                self._faiss_path.unlink(missing_ok=True)
        except Exception:
            index = None
            rows = {}
            self.logger.warning(
                "长期记忆 JSON 已提交，FAISS 缓存更新失败，降级关键词检索，后续写入时重建",
                exc_info=True,
            )
        self._long = items
        self._index = index
        self._row_to_id = rows
        self._next_row_id = len(rows) + 1
        if index is not None:
            self._rebuild_cooldown_until = 0.0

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
                cache = self._faiss_path.read_bytes()
                size = hashlib.sha256().digest_size
                vectors, stamp = cache[:-size], cache[-size:]
                # 由解析后的列表重新序列化，忽略 BOM、CRLF 和 JSON 排版差异。
                metadata = json.dumps(self._long, ensure_ascii=False, indent=2)
                if stamp != self._cache_stamp(metadata, vectors):
                    raise ValueError("旧版无指纹缓存或与当前记忆不匹配")
                index = faiss.deserialize_index(np.frombuffer(vectors, dtype=np.uint8))
                if index.ntotal != len(self._long):
                    raise ValueError("向量数量与记忆条数不一致")
                self._index = index
            except Exception as exc:
                self.logger.warning("FAISS 缓存失效，降级检索，后续写入时重建: %s", exc)
        if self._index is not None:
            for idx in range(len(self._long)):
                self._row_to_id[idx + 1] = str(self._long[idx]["id"])
            self._next_row_id = len(self._long) + 1

    async def _get_embedding_provider(self) -> Any | None:
        try:
            return await self.embedding_resolver()
        except Exception as exc:
            self.logger.debug("解析 Embedding provider 失败: %s", exc)
            return None

    async def _embed(self, texts: list[str], *, event: Any = None) -> np.ndarray | None:
        prov = await self._get_embedding_provider()
        if prov is None or not texts:
            return None

        async def call(method: Callable, value: str | list[str]) -> Any:
            if self._provider_call is not None:
                return await self._provider_call("embedding", event, method, 15, value)
            return await asyncio.wait_for(method(value), timeout=15)

        try:
            vecs = await call(prov.get_embeddings, texts)
        except AttributeError:
            try:
                vecs = [await call(prov.get_embedding, t) for t in texts]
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
        return await self._add(
            text,
            event=event,
            scope_key=scope_key,
            user_id=user_id,
            source_name=source_name,
            importance=importance,
        )

    async def ensure_identity_anchor(self) -> dict[str, Any]:
        """仅按管理请求补建全局身份锚点，不更新已有正文。

        Returns:
            已有或新建的锚点记录副本。
        """
        # 仅串行化补建请求；向量等待期间不占用记忆库的读写锁。
        async with self._identity_lock:
            for item in self._long:
                if _is_identity_anchor(item):
                    return dict(item)
            return await self._add(
                _IDENTITY_TEXT,
                event=None,
                scope_key="global",
                user_id="",
                source_name="identity_anchor",
                importance=5,
                identity_anchor=True,
            )

    async def _add(
        self,
        text: str,
        *,
        event: Any,
        scope_key: str | None,
        user_id: str,
        source_name: str,
        importance: int,
        identity_anchor: bool = False,
    ) -> dict[str, Any]:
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
        if identity_anchor:
            item["kind"] = "identity_anchor"
        attempt_embed = (
            self._enable_long_term()
            and time.monotonic() >= self._rebuild_cooldown_until
        )
        # 网络 embedding 全部放在全局锁外执行，失败降级 None；冷却期内不触发任何 embedding
        arr: np.ndarray | None = None
        all_arr: np.ndarray | None = None
        snapshot = self._long
        need_full = False
        if attempt_embed:
            arr = await self._embed([clean], event=event)
            async with self._lock:
                snapshot = self._long
                need_full = arr is not None and (
                    self._index is None
                    or self._index.d != arr.shape[1]
                    or self._index.ntotal != len(snapshot)
                )
            if need_full and snapshot:
                all_arr = await self._embed(
                    [str(m["text"]) for m in snapshot] + [clean]
                )
            elif need_full:
                all_arr = arr

        async with self._lock:
            vectors = None
            incremental = False
            failed = False
            now = time.monotonic()
            if self._enable_long_term() and now >= self._rebuild_cooldown_until:
                if arr is None or (need_full and all_arr is None):
                    # 跳过调用不算失败，持续新增也不能推迟下一次重试。
                    failed = attempt_embed
                elif need_full and snapshot is self._long:
                    vectors = all_arr
                elif (
                    self._index is not None
                    and self._index.d == arr.shape[1]
                    and self._index.ntotal == len(self._long)
                ):
                    vectors = arr
                    incremental = True
            self._save_long_sync([*self._long, item], vectors, incremental=incremental)
            if failed:
                self._rebuild_cooldown_until = now + 300.0
        return dict(item)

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
        if (
            scope_key is None
            and event is not None
            and not self.valid_memory_event(event)
        ):
            return []

        # 显式范围留给管理接口；模型路径绝不合并普通 global 记录。
        scope = scope_key or self.model_scope(event)
        if scope != "all" and (
            not scope or not any(m["scope_key"] == scope for m in self._long)
        ):
            return (
                [dict(m) for m in self._long if _is_identity_anchor(m)][:k]
                if scope_key is None
                else []
            )

        q = (query or "").strip()
        # 查询向量返回后重新取最新候选，避免旧元数据搭配已提交的新索引。
        arr = (
            await self._embed([q], event=event)
            if q and self._index is not None
            else None
        )
        if scope_key is None and self.model_scope(event) != scope:
            return []
        candidates = [
            m
            for m in self._long
            if scope == "all"
            or m["scope_key"] == scope
            or (scope_key is None and _is_identity_anchor(m))
        ]
        id_to_item = {m["id"]: m for m in candidates}

        # 1) 尝试向量检索
        scored: list[tuple[float, dict[str, Any]]] = []
        if q:
            if arr is not None and self._index is not None and self._index.ntotal > 0:
                if self._index.d == arr.shape[1]:
                    fetch_k = min(self._index.ntotal, max(k * 4, 20))
                    _, indices = self._index.search(arr, fetch_k)
                    for pos, row_id in enumerate(indices[0]):
                        if row_id < 0:
                            continue
                        mid = self._row_to_id.get(int(row_id))
                        if mid and mid in id_to_item:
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
            text = text[:limit]
        return text

    async def delete(self, memory_id: str) -> bool:
        """按记忆 ID 删除一条长期记忆并重建索引。"""
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        async with self._lock:
            snapshot = self._long
            remaining = [m for m in snapshot if m["id"] != mid]
            if len(remaining) == len(snapshot):
                return False
            remaining_texts = [str(m["text"]) for m in remaining]
        # 取消或异常时还没有发布任何变更。
        arr = await self._embed(remaining_texts) if remaining_texts else None
        async with self._lock:
            if self._long is not snapshot:
                # 只从最新数据删除目标，不能用旧快照覆盖并发新增或复活其他删除。
                remaining = [m for m in self._long if m["id"] != mid]
                if len(remaining) == len(self._long):
                    return False
                arr = None
            self._save_long_sync(remaining, arr)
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

    @staticmethod
    def _normalize_for_compare(text: str) -> str:
        return "".join(ch for ch in str(text or "").lower() if not ch.isspace())

    @classmethod
    def _texts_near_duplicate(cls, a: str, b: str, threshold: float) -> bool:
        """无可用向量时的词面近似重复判定（归一化相等 / 编辑比 / 字符 Jaccard）。"""
        na = cls._normalize_for_compare(a)
        nb = cls._normalize_for_compare(b)
        if na == nb:
            return True
        if not na or not nb:
            return False
        ratio = difflib.SequenceMatcher(None, na, nb).ratio()
        if ratio >= max(0.75, threshold):
            return True
        sa, sb = set(na), set(nb)
        jaccard = len(sa & sb) / max(1, len(sa | sb))
        return jaccard >= 0.75 and ratio >= 0.6

    @staticmethod
    def _parse_llm_merge_json(raw: str) -> list[dict[str, Any]] | None:
        """解析 LLM 返回的合并 JSON 对象（兼容 ```json 包裹与前后杂文本）。"""
        text = str(raw or "").strip()
        if not text:
            return None
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        merge_list = data.get("merge")
        if not isinstance(merge_list, list):
            return None
        return [x for x in merge_list if isinstance(x, dict)]

    async def organize(
        self,
        *,
        scope_key: str | None = None,
        similarity_threshold: float = 0.86,
        chat_func: ChatFunc | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """长期记忆去重与冲突合并（第一阶段本地相似聚类 + 可选第二阶段 LLM 消解）。

        只在同一 ``scope_key`` 内部合并，绝不跨 scope 合并。``dry_run=True`` 时不修改
        内存数据、不重建索引也不落盘。正式执行时先在锁内快照目标记忆，释放锁完成全部
        网络 embedding、本地聚类与 LLM 合并，最后短暂持锁合并回写：并发 ``add`` 新增的
        记忆保留，整理期间并发 ``delete`` 删除的记忆不复活；JSON 提交失败时保留原状态。

        Args:
            scope_key: 限定整理的长期记忆范围（None 或空串表示全部 scope）。
            similarity_threshold: 向量余弦相似度阈值（0~1，默认 0.86）。
            chat_func: 可选异步对话函数 ``(prompt, system_prompt) -> str``。
            dry_run: 是否仅返回预览报告而不实际修改。

        Returns:
            JSON 可序列化的整理报告 dict。

        Raises:
            ValueError: 阈值非法，或整理期间目标记忆已删除或修改，不能安全回写。
        """
        if (
            isinstance(similarity_threshold, bool)
            or not isinstance(similarity_threshold, (int, float))
            or not (0.0 < float(similarity_threshold) <= 1.0)
        ):
            raise ValueError("similarity_threshold 必须为 (0, 1] 范围内的数字")
        threshold = float(similarity_threshold)
        target_scope = (
            str(scope_key).strip() if scope_key and str(scope_key).strip() else None
        )

        # 1) 锁内仅做快照，记录快照 ID 集合与数据拷贝
        async with self._lock:
            before_count = len(self._long)
            snapshot_items = [
                dict(m)
                for m in self._long
                if target_scope is None
                or str(m.get("scope_key") or "global") == target_scope
            ]
            snapshot_ids = {str(m["id"]) for m in snapshot_items}
            scope_items: dict[str, list[dict[str, Any]]] = {}
            for m in snapshot_items:
                # 保留在提交快照和索引中，但不参与聚类或交给模型改写。
                if _is_identity_anchor(m):
                    continue
                sk = str(m.get("scope_key") or "global")
                if target_scope is not None and sk != target_scope:
                    continue
                scope_items.setdefault(sk, []).append(dict(m))
            orig_snapshot_by_id = {str(m["id"]): dict(m) for m in snapshot_items}

        # 每个 scope 维护：剩余工作项 + 报告合并组索引（keep_id -> 合并组 dict）
        work_items: dict[str, list[dict[str, Any]]] = {}
        groups: list[dict[str, Any]] = []
        group_by_keep: dict[str, dict[str, Any]] = {}

        # ---------------- 第一阶段：本地高相似/近似重复去重 ----------------
        for sk in sorted(scope_items):
            items = scope_items[sk]
            if len(items) < 2:
                work_items[sk] = items
                continue
            texts = [str(m.get("text") or "") for m in items]
            arr = await self._embed(texts)
            n = len(items)
            parent = list(range(n))

            def _find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            use_vec = arr is not None and arr.shape[0] == n
            for i in range(n):
                for j in range(i + 1, n):
                    if use_vec:
                        vi, vj = arr[i], arr[j]
                        denom = float(np.linalg.norm(vi) * np.linalg.norm(vj))
                        sim = float(np.dot(vi, vj)) / denom if denom > 0 else 0.0
                        similar = sim >= threshold
                    else:
                        similar = self._texts_near_duplicate(
                            texts[i], texts[j], threshold
                        )
                    if similar:
                        ri, rj = _find(i), _find(j)
                        if ri != rj:
                            parent[ri] = rj

            clusters: dict[int, list[int]] = {}
            for idx in range(n):
                clusters.setdefault(_find(idx), []).append(idx)

            clustered_ids: set[str] = set()
            for indices in clusters.values():
                if len(indices) < 2:
                    continue
                members = [items[i] for i in indices]
                keep_item = max(
                    members,
                    key=lambda m: (
                        int(m.get("importance", 1) or 1),
                        float(m.get("created_at", 0) or 0),
                    ),
                )
                rep_item = max(
                    members,
                    key=lambda m: (
                        len(str(m.get("text") or "")),
                        float(m.get("created_at", 0) or 0),
                    ),
                )
                keep_id = str(keep_item["id"])
                drop_ids = [str(m["id"]) for m in members if str(m["id"]) != keep_id]
                rep_text = str(rep_item.get("text") or keep_item.get("text") or "")
                new_imp = min(
                    5,
                    max(int(m.get("importance", 1) or 1) for m in members),
                )
                keep_item["text"] = rep_text
                keep_item["importance"] = new_imp
                g = {
                    "keep_id": keep_id,
                    "drop_ids": drop_ids,
                    "text": rep_text,
                    "scope_key": sk,
                }
                groups.append(g)
                group_by_keep[keep_id] = g
                clustered_ids.add(keep_id)
                clustered_ids.update(drop_ids)

            # 保留未被并入他簇的原项 + 各簇的 keep_item
            keep_ids = set(group_by_keep) & {str(m["id"]) for m in items}
            kept_cluster_members = {
                kid for kid in keep_ids if group_by_keep[kid]["scope_key"] == sk
            }
            work_items[sk] = [
                m
                for m in items
                if str(m["id"]) in kept_cluster_members
                or str(m["id"]) not in clustered_ids
            ]

        # ---------------- 第二阶段：LLM 语义去重与冲突合并 ----------------
        llm_used = False
        llm_skipped_reason: str | None = None
        if chat_func is None:
            llm_skipped_reason = "未配置可用的对话模型 Provider"
        else:
            multi_scopes = [
                (sk, items) for sk, items in work_items.items() if len(items) > 1
            ]
            if not multi_scopes:
                llm_skipped_reason = "候选记忆不足两条，无需 LLM 合并"
            else:
                system_prompt = (
                    "你是长期记忆整理助手。请在同一批记忆中找出语义重复、冗余或互相矛盾的条目，"
                    "把可合并的多条整合为一条最准确完整的事实（内容冲突时以更新、更明确的表述为准）。"
                    "只输出严格 JSON 对象，格式为："
                    '{"merge": [{"keep_id": "保留的记忆id", "drop_ids": ["被合并删除的id"], '
                    '"merged_text": "整合后的一句话"}]}。'
                    '没有需要合并的条目时返回 {"merge": []}。不要输出任何解释。'
                )
                ok_batches = 0
                fail_notes: list[str] = []
                for sk, items in multi_scopes:
                    claimed_ids: set[str] = set()
                    for start in range(0, len(items), 30):
                        batch = items[start : start + 30]
                        valid_ids = {str(m["id"]) for m in batch}
                        lines = [
                            f"[{idx + 1}] (id={m['id']}, 重要度={m.get('importance', 1)}) "
                            f"{m.get('text', '')}"
                            for idx, m in enumerate(batch)
                        ]
                        prompt = (
                            f"以下是范围 {sk} 的一批长期记忆，请输出合并 JSON：\n"
                            + "\n".join(lines)
                        )
                        try:
                            raw = await asyncio.wait_for(
                                chat_func(prompt, system_prompt), timeout=60
                            )
                        except TimeoutError:
                            fail_notes.append("LLM 调用超时(60s)")
                            continue
                        except Exception as exc:
                            fail_notes.append(f"LLM 调用异常: {exc}")
                            continue
                        parsed = self._parse_llm_merge_json(raw)
                        if parsed is None:
                            fail_notes.append("LLM 返回 JSON 解析失败或格式非法")
                            continue
                        ok_batches += 1
                        for entry in parsed:
                            keep_id = str(entry.get("keep_id") or "").strip()
                            raw_drops = entry.get("drop_ids")
                            merged_text = str(entry.get("merged_text") or "").strip()
                            if (
                                not keep_id
                                or keep_id not in valid_ids
                                or keep_id in claimed_ids
                                or not isinstance(raw_drops, list)
                                or not merged_text
                            ):
                                continue
                            drops: list[str] = []
                            for d in raw_drops:
                                ds = str(d or "").strip()
                                if (
                                    ds
                                    and ds in valid_ids
                                    and ds != keep_id
                                    and ds not in claimed_ids
                                    and ds not in drops
                                ):
                                    drops.append(ds)
                            if not drops:
                                continue

                            by_id = {str(m["id"]): m for m in work_items.get(sk, [])}
                            if keep_id not in by_id:
                                continue
                            real_drops = [d for d in drops if d in by_id]
                            if not real_drops:
                                continue

                            g = group_by_keep.get(keep_id)
                            if g is None or g["scope_key"] != sk:
                                g = {
                                    "keep_id": keep_id,
                                    "drop_ids": [],
                                    "text": merged_text,
                                    "scope_key": sk,
                                }
                                groups.append(g)
                                group_by_keep[keep_id] = g
                            for d in real_drops:
                                # 若被删项本身是第一阶段保留项，把它此前的 drop_ids 一并归入新保留项
                                old_g = group_by_keep.pop(d, None)
                                if old_g is not None and old_g is not g:
                                    for sub_d in old_g["drop_ids"]:
                                        if sub_d not in g["drop_ids"]:
                                            g["drop_ids"].append(sub_d)
                                    if old_g in groups:
                                        groups.remove(old_g)
                                if d not in g["drop_ids"]:
                                    g["drop_ids"].append(d)
                            g["text"] = merged_text
                            by_id[keep_id]["text"] = merged_text
                            claimed_ids.add(keep_id)
                            claimed_ids.update(real_drops)
                            drop_set = set(real_drops)
                            work_items[sk] = [
                                m
                                for m in work_items[sk]
                                if str(m["id"]) not in drop_set
                            ]
                if ok_batches > 0:
                    llm_used = True
                    llm_skipped_reason = None
                elif fail_notes:
                    llm_skipped_reason = fail_notes[0]

        all_drop_ids: set[str] = set()
        changed_by_id: dict[str, dict[str, Any]] = {}
        for sk, items in work_items.items():
            for m in items:
                changed_by_id[str(m["id"])] = m
        for g in groups:
            all_drop_ids.update(g["drop_ids"])

        # 按快照原顺序过滤/替换（未被整理的 scope 与未涉及项保持原样）
        updated_map: dict[str, dict[str, Any]] = {}
        for mid, wm in changed_by_id.items():
            orig = orig_snapshot_by_id.get(mid)
            if orig is not None and (
                wm.get("text") != orig.get("text")
                or wm.get("importance") != orig.get("importance")
            ):
                merged_item = dict(orig)
                merged_item["text"] = wm["text"]
                merged_item["importance"] = wm["importance"]
                updated_map[mid] = merged_item

        after_count = before_count - len(all_drop_ids)
        report = {
            "dry_run": bool(dry_run),
            "before_count": before_count,
            "after_count": after_count,
            "removed_count": len(all_drop_ids),
            "merged_groups": groups,
            "llm_used": llm_used,
            "llm_skipped_reason": llm_skipped_reason,
        }
        if dry_run or not all_drop_ids and not updated_map:
            return report

        # 先在锁外为合并后的快照记忆预计算向量，避免持锁执行网络 embedding
        merged_snapshot_long = [
            updated_map.get(str(m["id"]), m)
            for m in snapshot_items
            if str(m["id"]) not in all_drop_ids
        ]
        pre_arr: np.ndarray | None = None
        if merged_snapshot_long and self._enable_long_term():
            pre_arr = await self._embed([str(m["text"]) for m in merged_snapshot_long])
            if pre_arr is not None and pre_arr.shape[0] != len(merged_snapshot_long):
                pre_arr = None

        async with self._lock:
            old_long = self._long
            # 合并文本也可能引用已删除条目，仅跳过其 ID 无法避免内容复活。
            current_snapshot = [m for m in old_long if str(m["id"]) in snapshot_ids]
            if current_snapshot != snapshot_items:
                raise ValueError("整理期间目标记忆已删除或修改，已放弃本次整理，请重试")
            # 快照外项（并发 add 的新增项、非目标 scope 项）原样保留。
            new_long = [
                updated_map.get(str(m["id"]), m)
                for m in old_long
                if str(m["id"]) not in all_drop_ids
            ]
            self._save_long_sync(
                new_long, pre_arr if new_long == merged_snapshot_long else None
            )
        return report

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
