"""大脑工具桥：按当前会话门禁规则收集可用工具并提供内置记忆工具。

所有工具收集都不修改全局工具的 active 状态或框架注册表；内置记忆工具在每次
构造请求时按当前 event 闭包实例化，避免多群并发串上下文。
"""

from __future__ import annotations

import logging
from typing import Any

from astrbot.core.agent.tool import FunctionTool, ToolSet

from ..gate_engine import resolve_handler_target, resolve_tool_target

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

        brain_cfg = (getattr(self.master, "config", {}) or {}).get("brain", {}) or {}
        if bool(brain_cfg.get("wrap_plugin_commands", False)):
            for wrapped in self._wrap_allowed_commands(event, tool_set):
                if not tool_set.get_tool(wrapped.name):
                    tool_set.add_tool(wrapped)

        memory_cfg = (getattr(self.master, "config", {}) or {}).get("memory", {})
        if bool(memory_cfg.get("enable_long_term", True)):
            memory = getattr(self.master, "brain", self.master)
            memory_store = getattr(memory, "memory", None)
            if memory_store is not None:
                tool_set.merge(self._build_memory_tools(event, memory_store))

        raw_cfg = getattr(self.master, "config", None)
        kb_brain_cfg = (
            raw_cfg.get("brain", {})
            if isinstance(raw_cfg, dict) or hasattr(raw_cfg, "get")
            else {}
        )
        if not isinstance(kb_brain_cfg, dict):
            kb_brain_cfg = {}
        if kb_brain_cfg.get("kb_enabled", True) and (
            kb_brain_cfg.get("kb_mode", "agentic") == "agentic"
        ):
            group_id = (
                "" if event.is_private_chat() else str(event.get_group_id() or "")
            )
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            kb_names = self._engine().get_bound_kb_names(group_id, umo)
            if kb_names:
                kb_tool = self._build_kb_tool(event, kb_names)
                if not tool_set.get_tool(kb_tool.name):
                    tool_set.add_tool(kb_tool)

        # 附属模块可选 LLM 工具：模块实现 get_llm_tools(ctx, event) 即参与收集。
        # 工具归属门禁按模块名走 engine.is_plugin_allowed；模块被禁用时其工具一并剔除。
        loader = getattr(self.master, "loader", None)
        loaded_modules = getattr(loader, "modules", None)
        if isinstance(loaded_modules, dict) and loaded_modules:
            for mod_name, loaded in list(loaded_modules.items()):
                provider = getattr(
                    getattr(loaded, "module_obj", None), "get_llm_tools", None
                )
                if not callable(provider):
                    continue
                if not self._allowed_target(event, str(mod_name)):
                    continue
                try:
                    ctx = loader._build_context(str(mod_name))
                    extra_tools = provider(ctx, event)
                    for tool in extra_tools or []:
                        name = str(getattr(tool, "name", "") or "")
                        if name and not tool_set.get_tool(name):
                            tool_set.add_tool(tool)
                except Exception as exc:
                    self.logger.warning(
                        "收集附属模块 %s 的 LLM 工具失败: %s", mod_name, exc
                    )
        return tool_set

    def _build_kb_tool(self, event: Any, kb_names: list[str]) -> _BoundMemoryTool:
        """构建绑定当前 event 与知识库列表的 paper_gate_kb_search 工具。"""
        captured_kb_names = list(kb_names)
        kb_label = "、".join(captured_kb_names)

        async def _search_kb(query: str = "") -> str:
            brain = getattr(self.master, "brain", None)
            if brain is None or not hasattr(brain, "search_knowledge_base"):
                return "知识库检索暂不可用"
            try:
                text = await brain.search_knowledge_base(
                    event, query=query, kb_names=captured_kb_names
                )
            except Exception as exc:
                self.logger.warning("知识库工具检索失败: %s", exc)
                return "知识库检索出现错误，请稍后再试"
            return text if text else "知识库中未找到相关内容"

        return _BoundMemoryTool(
            name="paper_gate_kb_search",
            description=(
                f"查询知识库（当前可用库：{kb_label}）获取事实资料与背景知识，"
                "遇到不确定的专业问题或文档内容时调用"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "简短的关键词或问题",
                    }
                },
                "required": ["query"],
            },
            callback=_search_kb,
            timeout=25.0,
        )

    def _wrap_allowed_commands(
        self, event: Any, existing: ToolSet
    ) -> list[FunctionTool]:
        """把当前作用域允许的第三方非管理员 CommandFilter 指令包装成工具。

        跳过 paper_gate 自身、内置 builtin_commands（指令带权限保护复杂）、带管理员限制或
        未解析出指令名的 handler。执行结果作为字符串返回给模型总结。
        """
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.star_handler import EventType, star_handlers_registry

        wrapped: list[FunctionTool] = []
        try:
            handlers = star_handlers_registry.get_handlers_by_event_type(
                EventType.AdapterMessageEvent, only_activated=True
            )
        except Exception:
            return wrapped

        existing_names = {t.name for t in existing.tools}
        for h in handlers:
            target = resolve_handler_target(h)
            # 自身、群上下文内置插件、框架内置指令、未识别来源不包装
            if target in (None, "paper_gate", "group_context", "builtin_commands"):
                continue
            if not self._allowed_target(event, target):
                continue
            for ef in getattr(h, "event_filters", []):
                if not isinstance(ef, CommandFilter):
                    continue
                cmd_name = str(getattr(ef, "command_name", "") or "").strip()
                if not cmd_name or " " in cmd_name:
                    continue
                # 跳过显式声明管理员权限的指令
                has_admin_filter = any(
                    type(f).__name__ == "PermissionTypeFilter"
                    for f in getattr(h, "event_filters", [])
                )
                if has_admin_filter:
                    break
                safe_tool_name = f"cmd_{target[:20]}_{cmd_name[:20]}".replace(
                    "-", "_"
                ).lower()
                safe_tool_name = "".join(
                    ch for ch in safe_tool_name if ch.isalnum() or ch == "_"
                )
                if not safe_tool_name or safe_tool_name in existing_names:
                    continue
                desc = (
                    str(getattr(h, "desc", "") or "").strip()
                    or f"执行插件指令 /{cmd_name}"
                )
                existing_names.add(safe_tool_name)
                wrapped.append(
                    self._make_command_tool(
                        safe_tool_name, cmd_name, desc, h.handler, ef
                    )
                )
                break
        return wrapped

    def _make_command_tool(
        self,
        tool_name: str,
        cmd_name: str,
        desc: str,
        raw_handler: Any,
        cf: Any,
    ) -> FunctionTool:
        """构造一个以字符串参数 args 调用指令 handler 的工具。"""

        async def _run_command(args: str = "") -> str:
            ev = self._current_event_for_tool()
            if ev is None:
                # 若 guards 上下文外（例如后台），回退使用构造工具时捕获的事件引用
                ev = captured_event

            # 用当前捕获的 CommandFilter 实例做参数转换，避免跨插件同名指令串用
            tokens = [t for t in str(args or "").split() if t]
            try:
                params: dict[str, Any] = cf.validate_and_convert_params(
                    tokens, cf.handler_params
                )
            except ValueError as exc:
                return f"指令 {cmd_name} 参数格式不正确: {exc}"
            except Exception as exc:
                return f"解析指令 {cmd_name} 参数失败: {exc}"

            try:
                res = raw_handler(ev, **params)
            except Exception as exc:
                return f"工具 {cmd_name} 调用失败: {exc}"

            import inspect

            outputs: list[str] = []
            try:
                if inspect.isasyncgen(res):
                    async for item in res:
                        txt = self._extract_text(item)
                        if txt:
                            outputs.append(txt)
                elif inspect.isawaitable(res):
                    val = await res
                    txt = self._extract_text(val)
                    if txt:
                        outputs.append(txt)
                else:
                    txt = self._extract_text(res)
                    if txt:
                        outputs.append(txt)
            except Exception as exc:
                return f"执行 {cmd_name} 时出错: {exc}"
            return (
                "\n".join(outputs)
                if outputs
                else f"指令 {cmd_name} 已执行（无文本返回）。"
            )

        captured_event = self._current_event_for_tool()

        return _BoundMemoryTool(
            name=tool_name,
            description=f"调用第三方插件指令 /{cmd_name}。功能：{desc}。args 为该指令的参数字符串。",
            parameters={
                "type": "object",
                "properties": {
                    "args": {
                        "type": "string",
                        "description": "传给该指令的参数文本（可为空字符串）",
                    }
                },
            },
            callback=_run_command,
            timeout=30.0,
        )

    def _current_event_for_tool(self) -> Any:
        """从 guards 的 _CURRENT_EVENT 或上下文读取当前事件。"""
        try:
            from .. import guards

            ev = guards._CURRENT_EVENT.get(None)
            if ev is not None:
                return ev
        except Exception:
            pass
        ctx = getattr(self.master, "context", None)
        return getattr(ctx, "_current_event", None) if ctx is not None else None

    @staticmethod
    def _extract_text(item: Any) -> str:
        if item is None:
            return ""
        if isinstance(item, str):
            return item
        if hasattr(item, "get_plain_text"):
            try:
                return str(item.get_plain_text() or "")
            except Exception:
                return ""
        return ""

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
