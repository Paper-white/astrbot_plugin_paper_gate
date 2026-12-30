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

import asyncio
import contextvars
import inspect
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.tool import ToolSet
from astrbot.core.message.components import Json, Plain
from astrbot.core.persona_error_reply import (
    PERSONA_CUSTOM_ERROR_MESSAGE_EXTRA_KEY,
    set_persona_custom_error_message_on_event,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.core.utils.session_waiter import USER_SESSIONS, SessionWaiter

from .brain.service import BRAIN_ERROR_REPLY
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

# 保存实际安装的对象，不能依赖 functools.wraps 也会复制的函数标记判断归属。
_MISSING = object()
_PATCHES: list[tuple[Any, str, Any, Any]] = []


def _capture_brain_error(event: Any, message: Any) -> bool:
    """只接收本回合的完整固定提示，绝不按模型名、异常名等关键词筛聊天文本。"""
    chain = getattr(message, "chain", None)
    if not chain or len(chain) != 1:
        return False
    part = chain[0]
    if (isinstance(part, Plain) and part.text == BRAIN_ERROR_REPLY) or (
        isinstance(part, Json)
        and message.type == "chatui_error"
        and part.data.get("message") == BRAIN_ERROR_REPLY
    ):
        event.set_extra("_paper_gate_brain_failed", True)
        return True
    return False


@contextmanager
def guard_brain_errors(event: Any) -> Iterator[None]:
    """原生 FAILED 走装饰管道，InternalAgentSubStage 的异常则直接调实例 send。"""
    key = PERSONA_CUSTOM_ERROR_MESSAGE_EXTRA_KEY
    previous = event.get_extra(key, _MISSING)
    original = event.send
    prior_send = vars(event).get("send", _MISSING)

    async def guarded_send(*args: Any, **kwargs: Any) -> Any:
        message = args[0] if args else kwargs.get("message", kwargs.get("chain"))
        if message is not None and (
            _should_drop_llm_result(event) or _capture_brain_error(event, message)
        ):
            return None
        return await original(*args, **kwargs)

    set_persona_custom_error_message_on_event(event, BRAIN_ERROR_REPLY)
    event.send = guarded_send
    try:
        yield
    finally:
        if event.send is guarded_send:
            if prior_send is _MISSING:
                del event.send
            else:
                event.send = prior_send
        if event.get_extra(key) == BRAIN_ERROR_REPLY:
            if previous is _MISSING:
                event.get_extra().pop(key, None)
            else:
                event.set_extra(key, previous)


def _is_silent_reply(event: Any) -> bool:
    """只有仍在正常执行的受控回合才能把丢弃结果视作模型主动静默。"""
    air = event.get_extra("_paper_gate_air_task")
    return bool(
        event.get_extra("_paper_gate_silent_reply") is True
        and event.get_extra("_paper_gate_brain_turn")
        and not event.get_extra("_paper_gate_brain_failed")
        and not event.get_extra("agent_stop_requested")
        and not event.get_extra("agent_user_aborted")
        and not (air is not None and air.cancelled)
        and not event.is_stopped()
    )


def _should_drop_llm_result(event: Any) -> bool:
    """判断当前事件的模型结果是否因捂嘴/超时应被拦截丢弃（绝不影响普通功能指令回复）。"""
    if not isinstance(getattr(event, "get_extra", None), Callable):
        return False
    try:
        if event.get_extra("_paper_gate_discard_llm_result"):
            return True
        # 事件循环阻塞后，发送阶段可能抢在计时器回调之前恢复。
        deadline = event.get_extra("_paper_gate_turn_deadline")
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            if expire := event.get_extra("_paper_gate_expire_turn"):
                expire()
            event.set_extra("_paper_gate_discard_llm_result", True)
            return True
        # 兜底：带大脑标记的事件若对应回合已被取消/超时取消，则不让其结果发出去
        if event.get_extra("agent_stop_requested") and event.get_extra(
            "_paper_gate_brain_turn"
        ):
            return True
    except Exception:
        return False
    return False


def _install(owner: Any, name: str, wrapper: Any) -> None:
    original = vars(owner).get(name, _MISSING)
    wrapper.__paper_gate_original__ = getattr(owner, name)
    setattr(owner, name, wrapper)
    _PATCHES.append((owner, name, original, wrapper))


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
    """构建过滤后的新 ToolSet，不修改原 ToolSet 与工具 active 字段。

    使用 ``ToolSet.add_tool`` 保持同名工具去重/覆盖语义，避免重复 function name
    导致上游 OpenAI/Gemini 报 400。白名单下默认闲聊的拦截不等于禁止已授权工具。
    """
    if tools is None:
        return ToolSet()
    out = ToolSet()
    flags = _flags()
    restrict_mcp = (
        _ENGINE is not None
        and flags.get("enable_third_party_guard", True)
        and (
            _ENGINE.is_implicit_silent(event)
            or (
                flags.get("block_llm_when_blocked", False)
                and _ENGINE.is_user_blacklisted(event)
                and not (flags.get("admin_bypass", True) and event.is_admin())
            )
        )
    )
    for tool in tools.tools:
        if isinstance(tool, MCPTool):
            if not restrict_mcp:
                out.add_tool(tool)
            continue
        target = resolve_tool_target(tool)
        if target == PLUGIN_NAME or target is None or _allow_target(event, target):
            out.add_tool(tool)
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

    _ENGINE = engine
    _FLAGS_GETTER = flags_getter
    if _PATCHED:
        return

    from astrbot.core.star import agent_capabilities

    # 1) PipelineScheduler.execute：绑定 ContextVar
    orig_exec = PipelineScheduler.execute

    async def _wrapped_execute(self: Any, event: Any, *args: Any, **kwargs: Any) -> Any:
        token = _CURRENT_EVENT.set(event)
        try:
            return await orig_exec(self, event, *args, **kwargs)
        finally:
            _CURRENT_EVENT.reset(token)

    _install(PipelineScheduler, "execute", _wrapped_execute)

    # 2) get_handlers_by_event_type：在实例上赋包装函数，卸载删实例属性还原类方法
    orig_get_handlers = star_handlers_registry.get_handlers_by_event_type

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

    _install(
        star_handlers_registry, "get_handlers_by_event_type", _wrapped_get_handlers
    )

    # 3) agent_capabilities.filter_tools：4.30 主 Agent 工具构建主链路
    orig_afilter = agent_capabilities.filter_tools

    def _wrapped_agent_filter_tools(event: Any, tools: ToolSet) -> ToolSet:
        filtered = orig_afilter(event, tools)
        if not _guard_enabled():
            return filtered
        ctx_event = _CURRENT_EVENT.get(None) or event
        return _filter_tool_set(filtered, ctx_event)

    _install(agent_capabilities, "filter_tools", _wrapped_agent_filter_tools)

    # 4) FunctionToolManager.get_full_tool_set：兼容旧调用方
    orig_get_full = FunctionToolManager.get_full_tool_set

    def _wrapped_get_full_tool_set(self: Any, *args: Any, **kwargs: Any) -> ToolSet:
        tool_set = orig_get_full(self, *args, **kwargs)
        event = _CURRENT_EVENT.get(None)
        if not _guard_enabled() or event is None:
            return tool_set
        return _filter_tool_set(tool_set, event)

    _install(FunctionToolManager, "get_full_tool_set", _wrapped_get_full_tool_set)

    # 5) SessionWaiter.trigger（classmethod）
    orig_trigger = vars(SessionWaiter)["trigger"].__func__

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

    _install(SessionWaiter, "trigger", classmethod(_wrapped_trigger))

    # 6) WakingCheckStage.process：默认全群静默群在管道最前阶段直接终止
    # 避免 event_message_type(ALL) 令 WakingCheckStage 误判 is_wake=True 后，
    # 刷屏群消息继续进入 RateLimitStage 触发限流 sleep 并占用调度队列。
    orig_waking = WakingCheckStage.process

    async def _wrapped_waking_process(self: Any, event: Any) -> Any:
        if (
            _guard_enabled()
            and _ENGINE is not None
            and _ENGINE.is_implicit_silent(event)
        ):
            raw_text = str(getattr(event, "message_str", "") or "").strip()
            # 真实适配器 message_str 通常保留前导 '/'（如 "/gate sid"），尚未经
            # WakingCheckStage 剥离；也要兼容 "@Bot /gate" 等情况，防自锁指令不能被拦。
            tokens = raw_text.split(maxsplit=2)
            if len(tokens) > 1 and tokens[0].startswith("@"):
                self_id = str(event.get_self_id() or "").removeprefix("@")
                if self_id and tokens[0][1:].casefold() == self_id.casefold():
                    tokens.pop(0)
            is_gate_cmd = tokens and re.fullmatch(
                r"/?gate(?:@[a-z0-9_]+)?", tokens[0], re.IGNORECASE | re.ASCII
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
            if not is_gate_cmd and not raw_text.startswith("咕咕闭嘴") and not has_file:
                event.should_call_llm(True)
                event.stop_event()
                return None
        return await orig_waking(self, event)

    _install(WakingCheckStage, "process", _wrapped_waking_process)

    # 7) 自有回合的发送保护不依赖第三方门禁开关，避免迟到结果被原生管道重新写回后发出。
    orig_respond = RespondStage.process

    async def _wrapped_respond_process(self: Any, event: Any) -> Any:
        if _should_drop_llm_result(event):
            if hasattr(event, "clear_result"):
                event.clear_result()
            return None
        return await orig_respond(self, event)

    _install(RespondStage, "process", _wrapped_respond_process)

    orig_decorate = ResultDecorateStage.process

    async def _wrapped_decorate_process(self: Any, event: Any):
        if _should_drop_llm_result(event):
            # 正常静默只清结果；此处 stop 会让调度器提前 aclose，误结算为取消。
            silent = _is_silent_reply(event)
            if hasattr(event, "clear_result"):
                event.clear_result()
            if not silent and hasattr(event, "stop_event"):
                event.stop_event()
            return
        # 在 TTS、分段和装饰插件改写之前收拢错误；不 stop，以便生成器正常收尾。
        if event.get_extra("_paper_gate_brain_turn") and _capture_brain_error(
            event, event.get_result()
        ):
            event.clear_result()
            return
        async for item in orig_decorate(self, event):
            yield item

    _install(ResultDecorateStage, "process", _wrapped_decorate_process)

    _PATCHED = True
    logger.info("Paper Gate 第三方拦截包装已安装")


def uninstall_guards() -> None:
    """按逆序还原仍由本插件持有的属性，不覆盖第三方后续包装。"""
    global _PATCHED, _ENGINE, _FLAGS_GETTER
    for owner, name, original, installed in reversed(_PATCHES):
        if vars(owner).get(name) is not installed:
            continue
        if original is _MISSING:
            delattr(owner, name)
        else:
            setattr(owner, name, original)
    _PATCHES.clear()
    _PATCHED = False
    _ENGINE = None
    _FLAGS_GETTER = dict
