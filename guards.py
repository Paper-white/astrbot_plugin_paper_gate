"""第三方插件运行时硬拦截层（guards）。

所有包装满足：
1. 幂等安装：重复 install_guards 不会嵌套包装；
2. 开关热读：每次通过 flags_getter 动态读取 enable_third_party_guard 等配置，关闭开关立即透传；
3. 干净卸载：uninstall_guards 将所有被包装对象恢复为最初的原函数引用，不残留实例属性。

拦截点（对照 AstrBot 4.30.5 源码核实）：
- PipelineScheduler.execute：绑定当前消息 ContextVar；
- star_handlers_registry.get_handlers_by_event_type：在 filter 匹配前裁剪 handler；
- agent_capabilities.filter_tools：原生主 Agent 工具集构建必经此函数（不受 plugins_name 重算影响）；
- FunctionToolManager.get_full_tool_set：兼容旧接口调用方；
- SessionWaiter.trigger：拦截被禁插件的多轮会话等待器回调（不 stop_event 消息本身）。
"""

from __future__ import annotations

import contextvars
import inspect
import logging
from collections.abc import Callable
from typing import Any

from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.tool import ToolSet
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.core.utils.session_waiter import USER_SESSIONS, SessionWaiter

from .gate_engine import (
    CONTEXT_ALIAS,
    PLUGIN_NAME,
    GateEngine,
    resolve_handler_target,
    resolve_tool_target,
)

logger = logging.getLogger("paper_gate.guards")

# group_context 被禁时只拦截群上下文记录/注入/清理，放行会话控制与空 @ 引导
_GROUP_CONTEXT_FILTERED_HANDLERS = frozenset(
    {"on_message", "decorate_llm_req", "after_message_sent"}
)

_CURRENT_EVENT: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "paper_gate_current_event", default=None
)

_PATCHED = False
_ENGINE: GateEngine | None = None
_FLAGS_GETTER: Callable[[], dict[str, Any]] = dict

# 原始引用缓存（统一通过解包标记保证只指向最原始未包装函数）
_ORIG_EXECUTE: Any = None
_ORIG_GET_HANDLERS: Any = None
_GET_HANDLERS_HAD_INSTANCE_ATTR = False
_ORIG_AGENT_FILTER_TOOLS: Any = None
_ORIG_GET_FULL_TOOL_SET: Any = None
_ORIG_SESSION_TRIGGER: Any = None
_ORIG_WAKING_PROCESS: Any = None
_ORIG_RESPOND_PROCESS: Any = None
_ORIG_DECORATE_PROCESS: Any = None


def _should_drop_llm_result(event: Any) -> bool:
    """判断当前事件的模型结果是否因捂嘴/超时应被拦截丢弃（绝不影响普通功能指令回复）。"""
    if not isinstance(getattr(event, "get_extra", None), Callable):
        return False
    try:
        if event.get_extra("_paper_gate_discard_llm_result"):
            return True
        # 兜底：带大脑标记的事件若对应回合已被取消/超时取消，则不让其结果发出去
        if event.get_extra("agent_stop_requested") and event.get_extra(
            "_paper_gate_brain_turn"
        ):
            return True
    except Exception:
        return False
    return False


def _unwrap_original(fn: Any) -> Any:
    """若函数带 __paper_gate_original__ 标记则递归解包，防止嵌套包装。"""
    cur = fn
    seen: set[int] = set()
    while hasattr(cur, "__paper_gate_original__") and id(cur) not in seen:
        seen.add(id(cur))
        cur = cur.__paper_gate_original__
    return cur


def _mark_wrapper(wrapper: Any, orig: Any) -> Any:
    setattr(wrapper, "__paper_gate_original__", orig)
    return wrapper


def _flags() -> dict[str, Any]:
    try:
        res = _FLAGS_GETTER() or {}
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}


def _guard_enabled() -> bool:
    return _ENGINE is not None and bool(_flags().get("enable_third_party_guard", True))


def _allow_target(event: Any, target: str) -> bool:
    if _ENGINE is None:
        return True
    fl = _flags()
    return _ENGINE.is_plugin_allowed(
        event,
        target,
        admin_bypass=fl.get("admin_bypass", True),
        protect_builtin_commands=fl.get("protect_builtin_commands", True),
    )


def _filter_handler_list(handlers: list[Any], event: Any) -> list[Any]:
    """根据当前门禁规则从返回列表中裁剪被禁插件的 handler。"""
    out: list[Any] = []
    for handler in handlers:
        target = resolve_handler_target(handler)
        if target is None or target == PLUGIN_NAME:
            out.append(handler)
            continue
        if target == CONTEXT_ALIAS:
            if _allow_target(event, CONTEXT_ALIAS):
                out.append(handler)
            else:
                hname = str(getattr(handler, "handler_name", "") or "")
                if hname not in _GROUP_CONTEXT_FILTERED_HANDLERS:
                    out.append(handler)
            continue
        if _allow_target(event, target):
            out.append(handler)
    return out


def _filter_tool_set(tools: ToolSet | None, event: Any) -> ToolSet:
    """构建过滤后的新 ToolSet，不修改原 ToolSet 与工具 active 字段。"""
    if tools is None:
        return ToolSet()
    out = ToolSet()
    for tool in tools.tools:
        if isinstance(tool, MCPTool):
            out.tools.append(tool)
            continue
        target = resolve_tool_target(tool)
        if target == PLUGIN_NAME or target is None or _allow_target(event, target):
            out.tools.append(tool)
    return out


def _resolve_session_source_targets(session: Any) -> set[str]:
    """从 SessionWaiter 的回调函数精确反查其所属插件 target 集合。"""
    from astrbot.core.star.star import star_map

    fn = getattr(session, "handler", None)
    if fn is None:
        return set()
    candidates_fn: list[Any] = []
    try:
        candidates_fn.append(inspect.unwrap(fn))
    except ValueError:
        candidates_fn.append(fn)
    candidates_fn.append(fn)

    # 遍历闭包中的可调用对象（部分插件用偏函数/闭包包装等待回调）
    for base in list(candidates_fn):
        closure = getattr(base, "__closure__", None) or ()
        for cell in closure:
            try:
                val = cell.cell_contents
            except ValueError:
                continue
            if callable(val):
                candidates_fn.append(val)

    modules: set[str] = set()
    for f in candidates_fn:
        m = getattr(f, "__module__", None)
        if m:
            modules.add(str(m))

    targets: set[str] = set()
    for mod_name in modules:
        # 通过已加载插件 module_path 前缀匹配所属 StarMetadata
        for md in list(star_map.values()):
            md_path = str(getattr(md, "module_path", "") or "")
            if not md_path:
                continue
            if mod_name == md_path or mod_name.startswith(
                md_path.rsplit(".", 1)[0] + "."
            ):
                name = str(md.name or "").strip().lower()
                if name == "astrbot" and getattr(md, "reserved", False):
                    name = CONTEXT_ALIAS
                if name:
                    targets.add(name)
                break
    return targets


# ----------------------------------------------------------------------
# 安装与卸载
# ----------------------------------------------------------------------
def install_guards(
    engine: GateEngine,
    flags_getter: Callable[[], dict[str, Any]],
) -> None:
    """安装全部第三方拦截包装（幂等；重复调用仅更新 engine 与配置读取器引用）。

    Args:
        engine: 规则引擎实例（供包装内同步判定）。
        flags_getter: 返回当前配置开关字典的回调。
    """
    global _PATCHED, _ENGINE, _FLAGS_GETTER
    global _ORIG_EXECUTE, _ORIG_GET_HANDLERS, _GET_HANDLERS_HAD_INSTANCE_ATTR
    global _ORIG_AGENT_FILTER_TOOLS, _ORIG_GET_FULL_TOOL_SET, _ORIG_SESSION_TRIGGER
    global _ORIG_WAKING_PROCESS, _ORIG_RESPOND_PROCESS, _ORIG_DECORATE_PROCESS

    _ENGINE = engine
    _FLAGS_GETTER = flags_getter
    if _PATCHED:
        return

    from astrbot.core.star import agent_capabilities

    # 1) PipelineScheduler.execute：绑定 ContextVar
    orig_exec = _unwrap_original(PipelineScheduler.execute)
    _ORIG_EXECUTE = orig_exec

    async def _wrapped_execute(self: Any, event: Any, *args: Any, **kwargs: Any) -> Any:
        token = _CURRENT_EVENT.set(event)
        try:
            return await orig_exec(self, event, *args, **kwargs)
        finally:
            _CURRENT_EVENT.reset(token)

    PipelineScheduler.execute = _mark_wrapper(_wrapped_execute, orig_exec)  # type: ignore[method-assign]

    # 2) get_handlers_by_event_type：在实例上赋包装函数，卸载删实例属性还原类方法
    orig_get_handlers = _unwrap_original(
        star_handlers_registry.get_handlers_by_event_type
    )
    _ORIG_GET_HANDLERS = orig_get_handlers
    _GET_HANDLERS_HAD_INSTANCE_ATTR = (
        "get_handlers_by_event_type" in star_handlers_registry.__dict__
    )

    def _wrapped_get_handlers(
        event_type: Any,
        only_activated: bool = True,
        plugins_name: list[str] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> list[Any]:
        result = orig_get_handlers(
            event_type,
            only_activated=only_activated,
            plugins_name=plugins_name,
            *args,
            **kwargs,
        )
        event = _CURRENT_EVENT.get(None)
        if not _guard_enabled() or event is None:
            return result
        return _filter_handler_list(list(result), event)

    star_handlers_registry.get_handlers_by_event_type = (  # type: ignore[method-assign]
        _mark_wrapper(_wrapped_get_handlers, orig_get_handlers)
    )

    # 3) agent_capabilities.filter_tools：4.30 主 Agent 工具构建主链路
    orig_afilter = _unwrap_original(agent_capabilities.filter_tools)
    _ORIG_AGENT_FILTER_TOOLS = orig_afilter

    def _wrapped_agent_filter_tools(event: Any, tools: ToolSet) -> ToolSet:
        filtered = orig_afilter(event, tools)
        if not _guard_enabled():
            return filtered
        ctx_event = _CURRENT_EVENT.get(None) or event
        return _filter_tool_set(filtered, ctx_event)

    agent_capabilities.filter_tools = _mark_wrapper(  # type: ignore[assignment]
        _wrapped_agent_filter_tools, orig_afilter
    )

    # 4) FunctionToolManager.get_full_tool_set：兼容旧调用方
    orig_get_full = _unwrap_original(FunctionToolManager.get_full_tool_set)
    _ORIG_GET_FULL_TOOL_SET = orig_get_full

    def _wrapped_get_full_tool_set(self: Any, *args: Any, **kwargs: Any) -> ToolSet:
        tool_set = orig_get_full(self, *args, **kwargs)
        event = _CURRENT_EVENT.get(None)
        if not _guard_enabled() or event is None:
            return tool_set
        return _filter_tool_set(tool_set, event)

    FunctionToolManager.get_full_tool_set = (  # type: ignore[method-assign]
        _mark_wrapper(_wrapped_get_full_tool_set, orig_get_full)
    )

    # 5) SessionWaiter.trigger（classmethod）
    orig_desc = SessionWaiter.__dict__["trigger"]
    orig_trigger = _unwrap_original(SessionWaiter.__dict__["trigger"])
    _ORIG_SESSION_TRIGGER = (
        orig_desc  # 保存原始 classmethod descriptor，保证卸载后 is 完全相等
    )

    async def _wrapped_trigger(cls: Any, session_id: str, event: Any) -> Any:
        if not _guard_enabled() or _ENGINE is None:
            return await orig_trigger(cls, session_id, event)

        # 命中用户黑名单（且不受管理员豁免保护）时拦截插件多轮等待器
        admin_bypass = _flags().get("admin_bypass", True)
        blacklisted = _ENGINE.is_user_blacklisted(event) and not (
            admin_bypass and event.is_admin()
        )
        if blacklisted:
            session = USER_SESSIONS.get(session_id)
            if session is not None:
                session.close()
            logger.debug("用户黑名单拦截 SessionWaiter: %s", session_id)
            return None

        session = USER_SESSIONS.get(session_id)
        if session is None or session.session_controller.future.done():
            return await orig_trigger(cls, session_id, event)

        sources = _resolve_session_source_targets(session)
        if sources and any(not _allow_target(event, t) for t in sources):
            logger.debug(
                "来源插件被门禁禁用，关闭并跳过 SessionWaiter: sources=%s", sources
            )
            session.close()
            return None

        # 无法识别来源时，若该用户已封禁全部非保护插件则拦截
        if not sources and _ENGINE.is_blocked_from_all_non_protected(
            event,
            [],
            admin_bypass=admin_bypass,
            protect_builtin_commands=_flags().get("protect_builtin_commands", True),
        ):
            session.close()
            return None

        return await orig_trigger(cls, session_id, event)

    SessionWaiter.trigger = _mark_wrapper(classmethod(_wrapped_trigger), orig_trigger)  # type: ignore[assignment]

    # 6) WakingCheckStage.process：默认全群静默群在管道最前阶段直接终止
    # 避免 event_message_type(ALL) 令 WakingCheckStage 误判 is_wake=True 后，
    # 刷屏群消息继续进入 RateLimitStage 触发限流 sleep 并占用调度队列。
    orig_waking = _unwrap_original(WakingCheckStage.process)
    _ORIG_WAKING_PROCESS = orig_waking

    async def _wrapped_waking_process(self: Any, event: Any) -> Any:
        if (
            _guard_enabled()
            and _ENGINE is not None
            and _ENGINE.is_implicit_silent(event)
        ):
            raw_text = str(getattr(event, "message_str", "") or "").strip()
            first_token = (
                raw_text.split()[0].split("@", 1)[0].lower() if raw_text else ""
            )
            msg_obj = getattr(event, "message_obj", None)
            raw_msg = getattr(msg_obj, "raw_message", None)
            has_file = (
                isinstance(raw_msg, dict)
                and raw_msg.get("notice_type") == "group_upload"
            )
            if not has_file:
                comps = getattr(msg_obj, "message", None)
                has_file = isinstance(comps, list) and any(
                    type(c).__name__ == "File" for c in comps
                )
            if (
                first_token != "gate"
                and not raw_text.startswith("咕咕闭嘴")
                and not has_file
            ):
                event.should_call_llm(True)
                event.stop_event()
                return None
        return await orig_waking(self, event)

    WakingCheckStage.process = _mark_wrapper(  # type: ignore[method-assign]
        _wrapped_waking_process, orig_waking
    )

    # 7) ResultDecorateStage / RespondStage：发送前最后一道防线，拦截被捂嘴/超时取消的迟到 LLM 结果
    orig_respond = _unwrap_original(RespondStage.process)
    _ORIG_RESPOND_PROCESS = orig_respond

    async def _wrapped_respond_process(self: Any, event: Any) -> Any:
        if _guard_enabled() and _should_drop_llm_result(event):
            if hasattr(event, "clear_result"):
                event.clear_result()
            return None
        return await orig_respond(self, event)

    RespondStage.process = _mark_wrapper(  # type: ignore[method-assign]
        _wrapped_respond_process, orig_respond
    )

    orig_decorate = _unwrap_original(ResultDecorateStage.process)
    _ORIG_DECORATE_PROCESS = orig_decorate

    async def _wrapped_decorate_process(self: Any, event: Any):
        if _guard_enabled() and _should_drop_llm_result(event):
            if hasattr(event, "clear_result"):
                event.clear_result()
            if hasattr(event, "stop_event"):
                event.stop_event()
            return
            yield None  # 保持异步生成器协议
        async for item in orig_decorate(self, event):
            yield item

    ResultDecorateStage.process = _mark_wrapper(  # type: ignore[method-assign]
        _wrapped_decorate_process, orig_decorate
    )

    _PATCHED = True
    logger.info("Paper Gate 第三方拦截包装已安装")


def uninstall_guards() -> None:
    """卸载并 100% 还原全部运行时包装（未安装时安全空操作）。"""
    global _PATCHED, _ENGINE
    if not _PATCHED:
        _ENGINE = None
        return

    from astrbot.core.star import agent_capabilities

    if _ORIG_EXECUTE is not None:
        PipelineScheduler.execute = _ORIG_EXECUTE  # type: ignore[method-assign]

    if _GET_HANDLERS_HAD_INSTANCE_ATTR:
        star_handlers_registry.get_handlers_by_event_type = _ORIG_GET_HANDLERS  # type: ignore[method-assign]
    else:
        star_handlers_registry.__dict__.pop("get_handlers_by_event_type", None)

    if _ORIG_AGENT_FILTER_TOOLS is not None:
        agent_capabilities.filter_tools = _ORIG_AGENT_FILTER_TOOLS  # type: ignore[assignment]

    if _ORIG_GET_FULL_TOOL_SET is not None:
        FunctionToolManager.get_full_tool_set = _ORIG_GET_FULL_TOOL_SET  # type: ignore[method-assign]

    if _ORIG_SESSION_TRIGGER is not None:
        # 还原原始 descriptor 对象（__dict__ 中 is 相等）
        setattr(SessionWaiter, "trigger", _ORIG_SESSION_TRIGGER)

    if _ORIG_WAKING_PROCESS is not None:
        WakingCheckStage.process = _ORIG_WAKING_PROCESS  # type: ignore[method-assign]

    if _ORIG_RESPOND_PROCESS is not None:
        RespondStage.process = _ORIG_RESPOND_PROCESS  # type: ignore[method-assign]

    if _ORIG_DECORATE_PROCESS is not None:
        ResultDecorateStage.process = _ORIG_DECORATE_PROCESS  # type: ignore[method-assign]

    _PATCHED = False
    _ENGINE = None
    logger.info("Paper Gate 第三方拦截包装已全部还原")
