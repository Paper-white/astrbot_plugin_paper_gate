"""大脑工具桥：按当前会话门禁规则收集可用工具并提供内置记忆工具。

所有工具收集都不修改全局工具的 active 状态或框架注册表；内置记忆工具在每次
构造请求时按当前 event 闭包实例化，避免多群并发串上下文。
"""

from __future__ import annotations

import logging
from typing import Any

from astrbot.core.agent.tool import FunctionTool, ToolSet

from ..gate_engine import resolve_tool_target

# 门禁自身的保护工具名（防止大脑通过工具绕过管理员限制去改门禁配置）
_RESERVED_BRAIN_TOOL_NAMES = {"paper_gate_admin_override"}


class _BoundMemoryTool(FunctionTool):
    """绑定单次事件与 MemoryStore 的轻量工具对象（handler=None 走 call 方法）。"""

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        callback: Any,
        *,
        timeout: float = 20.0,
    ) -> None:
        super().__init__(
            name=name,
            description=description,
            parameters=parameters,
            execution_timeout=timeout,
        )
        self._callback = callback

    async def call(self, context: Any, **kwargs: Any) -> str:
        return await self._callback(**kwargs)


class ToolBridge:
    """收集经过门禁过滤的第三方工具与大脑内置记忆工具。"""

    def __init__(self, master: Any, logger: logging.Logger | Any | None = None) -> None:
        self.master = master
        self.logger = logger or logging.getLogger("paper_gate.brain_tools")

    def _engine(self) -> Any:
        return self.master.engine

    def _flags(self) -> dict[str, Any]:
        getter = getattr(self.master, "_guard_flags", None)
        if callable(getter):
            return getter()
        return {
            "admin_bypass": True,
            "protect_builtin_commands": True,
        }

    def _allowed_target(self, event: Any, target: str | None) -> bool:
        # target 为 None（如 MCP 工具）时不属于被禁第三方插件来源，保持框架默认可用性
        if not target:
            return True
        flags = self._flags()
        return self._engine().is_plugin_allowed(
            event,
            target,
            admin_bypass=flags.get("admin_bypass", True),
            protect_builtin_commands=flags.get("protect_builtin_commands", True),
        )

    def collect_allowed_tools(self, event: Any) -> ToolSet:
        """为指定会话构建门禁放行后的 ToolSet（含内置记忆工具）。

        Args:
            event: 当前消息事件（提供 UMO/群号/用户权限上下文）。

        Returns:
            新建的 ToolSet，可安全传给 ProviderRequest.func_tool。
        """
        tool_set = ToolSet()
        context = getattr(self.master, "context", None)
        if context is not None:
            try:
                llm_mgr = context.get_llm_tool_manager()
                candidates = llm_mgr.get_registered_tools()
            except Exception as exc:
                self.logger.warning("读取框架工具注册表失败: %s", exc)
                candidates = []
            for tool in candidates:
                if not getattr(tool, "active", True):
                    continue
                name = str(getattr(tool, "name", "") or "")
                if not name or name in _RESERVED_BRAIN_TOOL_NAMES:
                    continue
                target = resolve_tool_target(tool)
                # 不暴露 paper_gate 自身的工具给 LLM（避免改门禁/自触发）
                if target == "paper_gate":
                    continue
                if self._allowed_target(event, target):
                    tool_set.add_tool(tool)

        memory_cfg = (getattr(self.master, "config", {}) or {}).get("memory", {})
        if bool(memory_cfg.get("enable_long_term", True)):
            memory = getattr(self.master, "brain", self.master)
            memory_store = getattr(memory, "memory", None)
            if memory_store is not None:
                tool_set.merge(self._build_memory_tools(event, memory_store))
        return tool_set

    def _build_memory_tools(self, event: Any, memory_store: Any) -> ToolSet:
        """构建绑定当前 event 的 save_memory 与 search_memory 工具。"""
        tools = ToolSet()

        async def _save_memory(content: str, importance: int = 2) -> str:
            try:
                imp = max(1, min(5, int(importance)))
            except (TypeError, ValueError):
                imp = 2
            item = await memory_store.add(
                content,
                event=event,
                importance=imp,
            )
            return f"已成功记住（记忆编号 {item['id'][:8]}）：{item['text']}"

        async def _search_memory(query: str) -> str:
            items = await memory_store.search(query, event=event, top_k=8)
            if not items:
                return "没有找到相关的长期记忆。"
            lines = [
                f"- （关于 {m.get('source_name') or m.get('user_id') or '未知'}）：{m['text']}"
                for m in items
            ]
            return "找到以下相关记忆：\n" + "\n".join(lines)

        tools.add_tool(
            _BoundMemoryTool(
                name="paper_gate_save_memory",
                description=(
                    "将重要的用户偏好、个人信息、约定或长期事实保存到长期记忆库，"
                    "以便在未来的对话中记住。只在确认值得长期记住时调用。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "要长期记住的事实内容，写清楚是谁的事情",
                        },
                        "importance": {
                            "type": "integer",
                            "description": "重要程度 1-5，默认 2（3 为重要约定）",
                        },
                    },
                    "required": ["content"],
                },
                callback=_save_memory,
            )
        )
        tools.add_tool(
            _BoundMemoryTool(
                name="paper_gate_search_memory",
                description="主动搜索长期记忆库中保存的关于用户或过往事件的记忆细节。",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "想搜索的记忆关键词或问题描述",
                        }
                    },
                    "required": ["query"],
                },
                callback=_search_memory,
            )
        )
        return tools
