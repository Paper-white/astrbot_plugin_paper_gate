"""Paper Gate — 白纸门禁总控与统一大脑插件入口。

架构要点（方案 C，详见 AGENTS.md 与本地 plans/）：
- 对内附属模块由总控统一裁决分发，不进入 star_handlers_registry；
- 对第三方插件在 handler 源头、LLM 工具与 SessionWaiter 四层硬拦截；
- 自研大脑通过显式 ProviderRequest（自带人设、自维护历史、conversation=None）复用原生
  Agent runtime 执行工具循环，不写 AstrBot 原生会话历史库，记忆通过 mark_as_temp 注入。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time
import traceback
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.core.message.components import Json, Plain
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.utils.active_event_registry import active_event_registry

from . import brain_api
from .brain import BrainService
from .brain.service import BRAIN_ERROR_REPLY
from .brain.usage_stats import UsageStats
from .gate_engine import PLUGIN_NAME, GateEngine, normalize_plugin_name
from .guards import (
    _capture_brain_error,
    _is_silent_reply,
    _should_drop_llm_result,
    guard_brain_errors,
    install_guards,
    uninstall_guards,
)
from .module_loader import LoadedModule, ModuleLoader
from .render_service import RenderService
from .sdk import CONTINUE, STOP, MarkdownResult, ModuleContext
from .stats_commands import stats_reply
from .web_api import GateWebAPI

# 不能从模块索引派生：缺包、导入失败和卸载期间也不能把资料转给聊天管道。
_LAYERED_COMMANDS = frozenset({"档案", "记忆诊断"})
_RETIRED_MEMORY_COMMANDS = frozenset(
    "我的记忆 记住我 忘记我 确认记忆 群记忆 记群事 改群事 忘记群事 记群档 忘记群档".split()
)


# /gate 管理指令组（模块级空类 + 类外注册子命令，避免 permission_type 装饰器顺序坑）
@filter.command_group("gate")
class GateGroup:
    """门禁管理指令组。"""


def _s(val: Any) -> str:
    """安全把可能为 int 的参数转为去空白字符串（兼容 CommandFilter 纯数字转 int 的行为）。"""
    return "" if val is None else str(val).strip()


async def _collect_command_output(
    handler: Any, ctx: Any, event: Any, args: list[str]
) -> AsyncIterator[Any]:
    """宽容调用附属模块指令 handler（支持协程或异步生成器），逐个产出其返回值。"""
    result = handler(ctx, event, args)
    if inspect.isasyncgen(result):
        async for item in result:
            yield item
    else:
        value = await result if inspect.isawaitable(result) else result
        if value is not None:
            yield value


async def _collect_listener_output(
    handler: Any, ctx: Any, event: Any
) -> AsyncIterator[Any]:
    """宽容调用附属模块被动监听器（支持协程或异步生成器）。"""
    result = handler(ctx, event)
    if inspect.isasyncgen(result):
        async for item in result:
            yield item
    else:
        value = await result if inspect.isawaitable(result) else result
        if value is not None:
            yield value


class PaperGate(Star):
    """Paper Gate 总控插件。"""

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config: Any = config if config is not None else {}
        self.engine = GateEngine()
        self._renderer = RenderService()
        self._rule_lock = asyncio.Lock()
        self._last_known_groups_save = 0.0
        self._group_names_cache: tuple[float, dict[str, str]] | None = None
        self._group_names_lock = asyncio.Lock()

        self.loader = ModuleLoader(
            Path(__file__).resolve().parent,
            star_instance=self,
            logger=self.logger,
        )
        self.usage_stats = UsageStats(self.loader.data_base_dir.parent)
        self.brain = BrainService(self, logger=self.logger)
        self.web_api = GateWebAPI(self)
        # 每个 UMO 只允许一个未领取的读空气合成事件，任务对象由热加载模块持有。
        self.air_wakeup_queue: dict[str, Any] = {}
        # 捂嘴词禁言截止时间（按 UMO 精确隔离，重启插件后自然清空）：{umo: monotonic_deadline}
        self._mute_until: dict[str, float] = {}
        # 捂嘴触发时刻（墙钟时间戳 time.time()），用于判定迟到 LLM 结果是否产生于捂嘴之前
        self._last_mute_ts: dict[str, float] = {}
        self._turn_aborts: set[Callable[[], None]] = set()

        self.context.register_web_api(
            "/paper_gate/overview",
            self.web_api.overview,
            ["GET"],
            "获取门禁、大脑与附属模块运行概览",
        )
        self.context.register_web_api(
            "/paper_gate/rules",
            self.web_api.rules,
            ["GET"],
            "获取完整门禁规则",
        )
        self.context.register_web_api(
            "/paper_gate/rules/update",
            self.web_api.update_rules,
            ["POST"],
            "更新门禁规则",
        )
        self.context.register_web_api(
            "/paper_gate/stats",
            self.web_api.get_stats,
            ["GET"],
            "查询大脑用量统计",
        )
        self.context.register_web_api(
            "/paper_gate/modules/config",
            self.web_api.get_module_configs,
            ["GET"],
            "查询附属模块配置",
        )
        self.context.register_web_api(
            "/paper_gate/modules/config",
            self.web_api.update_module_config,
            ["POST"],
            "更新附属模块配置",
        )
        self.context.register_web_api(
            "/paper_gate/modules/control",
            self.web_api.control_module,
            ["POST"],
            "控制附属模块加载/卸载/重载",
        )
        self.context.register_web_api(
            "/paper_gate/memory",
            self.web_api.get_memory,
            ["GET"],
            "查询长期记忆与短期历史",
        )
        self.context.register_web_api(
            "/paper_gate/memory/update",
            self.web_api.update_memory,
            ["POST"],
            "添加/删除记忆、清空短期记忆或触发反思",
        )
        self.context.register_web_api(
            "/paper_gate/memory/layered",
            self.web_api.layered_memory,
            ["POST"],
            "管理分层记忆及预览清理范围",
        )
        self.context.register_web_api(
            "/paper_gate/gate/config",
            self.web_api.update_gate_config,
            ["POST"],
            "更新门禁五个全局开关",
        )
        self.context.register_web_api(
            "/paper_gate/persona",
            self.web_api.get_persona,
            ["GET"],
            "读取人设文件内容",
        )
        self.context.register_web_api(
            "/paper_gate/persona",
            self.web_api.update_persona,
            ["POST"],
            "保存人设文件内容（自动备份）",
        )
        self.context.register_web_api(
            "/paper_gate/memory/scopes",
            self.web_api.list_memory_scopes,
            ["GET"],
            "列出长期记忆范围与短期会话 UMO",
        )
        self.context.register_web_api(
            "/paper_gate/air_reader",
            self.web_api.get_air_reader,
            ["GET"],
            "获取读空气配置与运行状态",
        )
        self.context.register_web_api(
            "/paper_gate/air_reader/update",
            self.web_api.update_air_reader,
            ["POST"],
            "更新读空气群开关与参数配置",
        )
        self.context.register_web_api(
            "/paper_gate/kb",
            self.web_api.get_kb_info,
            ["GET"],
            "获取知识库列表与全局/按群绑定配置",
        )
        self.context.register_web_api(
            "/paper_gate/kb/update",
            self.web_api.update_kb,
            ["POST"],
            "更新知识库绑定与检索模式配置",
        )
        self.context.register_web_api(
            "/paper_gate/kb/debug",
            self.web_api.debug_kb,
            ["POST"],
            "调试知识库检索",
        )

    def _guard_flags(self) -> dict[str, Any]:
        """提供给 guards 层的动态开关读取回调。"""
        cfg = self.config
        return {
            "admin_bypass": bool(cfg.get("admin_bypass", True)),
            "protect_builtin_commands": bool(cfg.get("protect_builtin_commands", True)),
            "block_llm_when_blocked": bool(cfg.get("block_llm_when_blocked", False)),
            "enable_third_party_guard": bool(cfg.get("enable_third_party_guard", True)),
        }

    async def save_rules(self) -> None:
        """将当前内存规则持久化到 AstrBot 原生 KV。"""
        await self.put_kv_data("gate_rules", self.engine.to_dict())

    async def initialize(self) -> None:
        """插件初始化：读 KV 规则、加载记忆与模块、安装拦截包装并发布大脑服务。"""
        # 确保直接实例化测试或特殊加载场景下 plugin_id 已设置以便 KV 使用
        if not getattr(self, "plugin_id", None):
            self.plugin_id = "paper-white/paper_gate"
        doc = await self.get_kv_data("gate_rules", default=None)
        need_save_default_policy = not isinstance(doc, dict) or (
            "default_group_mode" not in doc
        )
        if need_save_default_policy:
            doc = dict(doc) if isinstance(doc, dict) else {}
            doc["default_group_mode"] = "silent"
        self.engine.load(doc or {})
        if need_save_default_policy:
            await self.save_rules()
        await self.loader.load_all()
        install_guards(self.engine, self._guard_flags)
        brain_api._set_brain_service(self.brain)
        self.logger.info(
            "Paper Gate 初始化完成：已加载附属模块 %d 个，失败 %d 个。",
            len(self.loader.modules),
            len(self.loader.failed_modules),
        )

    async def terminate(self) -> None:
        """插件卸载：首先还原全部 monkey patch，再卸载模块与关闭大脑。"""
        for abort in tuple(getattr(self, "_turn_aborts", ())):
            abort()
        # 先还原外部包装，即便后续模块卸载报错也绝不残留框架 patch
        uninstall_guards()
        brain_api._set_brain_service(None)
        await self._renderer.close()
        try:
            await self.loader.unload_all()
        except Exception as exc:
            self.logger.error(
                "卸载附属模块时发生异常: %s\n%s", exc, traceback.format_exc()
            )
        try:
            await self.brain.close()
        except Exception as exc:
            self.logger.warning("关闭大脑后台任务异常: %s", exc)
        finally:
            await self.usage_stats.close()

    # ------------------------------------------------------------------
    # LLM 钩子：只对带大脑回合标记的事件生效（保护 paper_gate 永不被 guards 裁掉）
    # ------------------------------------------------------------------
    @filter.on_llm_request(priority=-100)
    async def brain_llm_request_hook(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        await self.brain.on_llm_request(event, req)

    @filter.on_agent_begin(priority=10000)
    async def brain_agent_begin_hook(
        self, event: AstrMessageEvent, run_context: Any
    ) -> None:
        """仅由大脑服务关联受控回合的原生执行上下文。"""
        self.brain.on_agent_begin(event, run_context)

    @filter.on_using_llm_tool(priority=10000)
    async def brain_tool_start_hook(
        self, event: AstrMessageEvent, tool: Any, tool_args: Any
    ) -> None:
        """统计实际触发的工具，不采集参数。"""
        self.brain.on_tool_start(event, tool)

    @filter.on_llm_response(priority=-1000)
    async def brain_llm_response_hook(
        self, event: AstrMessageEvent, response: Any
    ) -> None:
        air = event.get_extra("_paper_gate_air_task")
        if _should_drop_llm_result(event) or (air is not None and air.cancelled):
            # 迟到回复可能发生在回合标记清除之后，仍需在发送前拦截。
            response.completion_text = ""
            response.result_chain = MessageChain(chain=[])
            event.set_extra("_paper_gate_discard_llm_result", True)
            return
        self.brain.on_llm_response(event, response)

    async def fetch_group_names(self, force: bool = False) -> dict[str, str]:
        """从 OneBot 适配器拉取群号到群名的映射（带 120s 缓存与并发锁，绝不抛异常）。"""
        now = time.time()
        cache = getattr(self, "_group_names_cache", None)
        if not force and cache is not None and now - cache[0] < 120.0:
            names = dict(cache[1])
            self.engine.set_group_names(names)
            return names

        lock = getattr(self, "_group_names_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._group_names_lock = lock
        async with lock:
            now = time.time()
            cache = self._group_names_cache
            if not force and cache is not None and now - cache[0] < 120.0:
                names = dict(cache[1])
                self.engine.set_group_names(names)
                return names

            insts = (
                getattr(
                    getattr(self.context, "platform_manager", None),
                    "platform_insts",
                    [],
                )
                or []
            )
            call_action = None
            for inst in insts:
                candidate = getattr(getattr(inst, "bot", None), "call_action", None)
                if callable(candidate):
                    call_action = candidate
                    break

            if call_action is None:
                self.logger.debug("无可用 OneBot 适配器，跳过拉取群名列表")
                return dict(cache[1]) if cache is not None else {}

            try:
                result = await asyncio.wait_for(
                    call_action("get_group_list"), timeout=8.0
                )
                items = result.get("data") if isinstance(result, dict) else result
                if not isinstance(items, list):
                    raise ValueError(
                        f"get_group_list 返回非列表: {type(result).__name__}"
                    )
                names = {
                    str(g["group_id"]): str(g.get("group_name") or "").strip()
                    for g in items
                    if isinstance(g, dict)
                    and g.get("group_id") is not None
                    and str(g.get("group_name") or "").strip()
                }
            except Exception as exc:
                self.logger.warning("拉取 OneBot 群列表失败，回退缓存: %s", exc)
                return dict(cache[1]) if cache is not None else {}

            self._group_names_cache = (time.time(), names)
            self.engine.set_group_names(names)
            return dict(names)

    # ------------------------------------------------------------------
    # 总路由 handler：附属模块指令、被动监听器与大脑接管统一入口
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=10000)
    async def route_messages(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[Any, None]:
        """总控消息路由。"""
        text = str(getattr(event, "message_str", "") or "").strip()

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        token = getattr(
            getattr(event, "message_obj", None), "_paper_gate_air_wakeup", None
        ) or getattr(event, "_paper_gate_air_wakeup", None)
        air = None
        if token:
            # 标记只在本进程内按身份匹配，旧事件不得消费同 UMO 的新任务，也不走普通唤醒。
            air = self.air_wakeup_queue.get(umo)
            if air is None or air.token is not token or not air.claim():
                event.should_call_llm(True)
                event.stop_event()
                return
        else:
            # 1. /gate 管理指令让路给原生 command_group 子命令处理
            if self._is_gate_admin_text(text):
                return

            # 1.5 捂嘴词「咕咕闭嘴」：立即中断当前 LLM 输出，并令当前 UMO 10 分钟内禁止 LLM 发言
            #     （放这里优先于所有模块/大脑处理，群内任何人均可让机器人安静，无安全风险）
            if self._is_mute_keyword(text):
                self._activate_mute(event)
                yield event.plain_result("唔……收到，咕咕安静 10 分钟 (´･_･`)")
                event.stop_event()
                return

            # 记录活跃群（节流落盘，避免每条群消息都写 KV）
            if not event.is_private_chat():
                gid = str(event.get_group_id() or "").strip()
                if gid:
                    msg_obj = getattr(event, "message_obj", None)
                    grp = getattr(msg_obj, "group", None)
                    gname = str(getattr(grp, "group_name", "") or "").strip()
                    self.engine.note_group_seen(
                        gid, str(event.get_platform_name() or ""), label=gname
                    )
                    now = asyncio.get_running_loop().time()
                    last_save = getattr(self, "_last_known_groups_save", 0.0)
                    if not last_save or now - last_save >= 60.0:
                        self._last_known_groups_save = now
                        await self.save_rules()

        # 用户黑名单与模块门禁也要覆盖排队期间规则发生变化的合成事件。
        blacklisted = not (
            event.is_admin() and self.config.get("admin_bypass", True)
        ) and self.engine.is_user_blacklisted(event)
        blocked = blacklisted and self.config.get("block_llm_when_blocked", False)
        if air is None:
            if blocked:
                event.should_call_llm(True)
                event.stop_event()
                return
            # 3. 总控帮助优先于附属模块和原生 help。ALL 也会令普通群聊 is_wake，
            #    只有 is_at_or_wake_command 才能区分剥前缀后的显式唤醒。
            parts = text.split()
            if parts:
                raw_token = parts[0]
                command, at, bot = raw_token.partition("@")
                cmd_token = command.lower()
                builtin = cmd_token.removeprefix("/")
                explicit = (
                    cmd_token.startswith("/")
                    or bot
                    or getattr(event, "is_at_or_wake_command", False)
                )
                if builtin in {"help", "帮助", "stats"} and explicit:
                    if blacklisted or self.engine.is_implicit_silent(event):
                        event.should_call_llm(True)
                        event.stop_event()
                        return
                    if builtin == "stats":
                        try:
                            reply = stats_reply(self.usage_stats, event, parts[1:])
                        except Exception as exc:
                            self.logger.warning(
                                "查询用量统计失败 (%s)", type(exc).__name__
                            )
                            reply = "暂时无法读取用量统计。"
                    else:
                        reply = self._module_help(event, parts[1:])
                    yield await self._builtin_result(
                        event, reply, command="stats" if builtin == "stats" else "help"
                    )
                    event.stop_event()
                    event.should_call_llm(True)
                    return

                # 私聊普通语句也可能被标记唤醒。只拦明确的旧指令，兼容框架剥掉斜杠。
                if builtin in _RETIRED_MEMORY_COMMANDS and (
                    cmd_token.startswith("/")
                    or event.get_extra("_consumed_wake_prefix") == "/"
                    or re.fullmatch(r"[A-Za-z0-9_]+", bot)
                    or str(getattr(event.message_obj, "message_str", ""))
                    .lstrip()
                    .startswith("/" + raw_token)
                ):
                    event.should_call_llm(True)
                    event.stop_event()
                    return

                if (
                    builtin in _LAYERED_COMMANDS
                    and explicit
                    and (not at or re.fullmatch(r"[A-Za-z0-9_]+", bot))
                ):
                    # 不信任共享索引的同名指令或别名；只接受指定子包的标准指令。
                    event.should_call_llm(True)
                    try:
                        mod = self.loader.modules.get("layered_memory")
                        if blacklisted or mod is None or mod.stem != "layered_memory":
                            return
                        for cmd in mod.commands:
                            if cmd["name"] == builtin:
                                async for out in self._dispatch_module_command(
                                    event, mod, cmd, parts[1:]
                                ):
                                    if not isinstance(out, ProviderRequest):
                                        yield out
                                    return
                                break
                    finally:
                        event.stop_event()
                    return

                # 未显式唤醒的群聊讨论仍走旁听，不得执行同名指令。
                hit = (
                    None
                    if builtin in _LAYERED_COMMANDS
                    else self.loader.find_command(cmd_token)
                )
                if hit is not None:
                    consumed = False
                    async for out in self._dispatch_module_command(
                        event, hit[0], hit[1], parts[1:]
                    ):
                        consumed = True
                        if isinstance(out, ProviderRequest) and event.get_extra(
                            "_paper_gate_brain_turn"
                        ):
                            async with self._brain_turn(event):
                                yield out
                            return
                        yield out
                        if event.is_stopped():
                            break
                    if consumed and event.is_stopped():
                        return

            # 4. 若尚未被终止，运行当前作用域允许模块的被动监听器
            if not event.is_stopped():
                # 外层生成器被提前关闭时，同步关闭仍悬挂在 yield req 的监听器。
                async with aclosing(self._dispatch_listeners(event)) as listeners:
                    async for out in listeners:
                        yield out
                        if event.is_stopped():
                            return

            if not getattr(event, "is_at_or_wake_command", False):
                return

        started = False
        try:
            if (
                blocked
                or event.is_stopped()
                or self._is_muted(umo)
                or not self.engine.is_brain_enabled_for(event, self.brain.is_enabled())
                or not self.engine.is_brain_allowed_by_rule(
                    event,
                    admin_bypass=bool(self.config.get("admin_bypass", True)),
                    protect_builtin_commands=bool(
                        self.config.get("protect_builtin_commands", True)
                    ),
                )
                or not self.engine.is_plugin_allowed(event, PLUGIN_NAME)
                or (
                    air is not None
                    and not self.engine.is_plugin_allowed(
                        event, "air_reader", admin_bypass=False
                    )
                )
            ):
                # 普通唤醒仍让路第三方指令；合成事件由 finally 静默终止。
                return
            if air is not None:
                event.set_extra("_paper_gate_air_task", air)
            req = self.brain.build_request(
                event,
                prompt=air.prompt if air is not None else text,
                extra_system_prompt=air.extra_system_prompt if air is not None else "",
                image_urls=[] if air is not None else await self._extract_images(event),
            )
            async with self._brain_turn(event, air):
                started = True
                yield req
        finally:
            if air is not None and not started:
                event.should_call_llm(True)
                event.stop_event()
                air.finish("")

    @asynccontextmanager
    async def _brain_turn(self, event: Any, air: Any = None) -> AsyncIterator[None]:
        """原生管道在消费方执行，超时只停止当前事件，绝不取消消费方的 Task。"""
        loop = asyncio.get_running_loop()
        umo = event.unified_msg_origin
        started = time.time()
        try:
            timeout = max(
                5.0, float((self.config.get("brain") or {}).get("turn_timeout", 120))
            )
        except (ValueError, TypeError):
            timeout = 120.0
        deadline = loop.time() + timeout
        if not hasattr(self, "_turn_aborts"):
            self._turn_aborts = set()
        send = event.send
        consumer = asyncio.current_task()

        def muted() -> bool:
            return (
                self._is_muted(umo)
                or getattr(self, "_last_mute_ts", {}).get(umo, 0.0) >= started
            )

        async def notify_failure() -> None:
            if air is not None or muted() or (consumer and consumer.cancelling()):
                return
            try:
                # 使用原始发送入口，超时后的丢弃标记仍须拦住所有迟到结果。
                message = MessageChain().message(BRAIN_ERROR_REPLY)
                if event.get_platform_name() == "webchat":
                    message = MessageChain(
                        type="chatui_error",
                        chain=[
                            Json({"code": "agent_error", "message": BRAIN_ERROR_REPLY})
                        ],
                    )
                await send(message)
            except Exception as exc:
                self.logger.warning("大脑故障提示发送失败 (%s)", type(exc).__name__)

        def abort(status: str = "cancelled") -> None:
            if abort not in self._turn_aborts:
                return
            self._turn_aborts.remove(abort)
            timer.cancel()
            self._clear_discarded_llm_result(event)
            event.should_call_llm(True)
            event.set_extra("_paper_gate_usage_status", status)
            self.brain.discard_pending_turn(event)
            if air is not None:
                air.finish("")
            # InternalAgentSubStage 将未标明用户中断的 CANCELLED 重新抛给父管道。
            event.set_extra("agent_user_aborted", True)
            event.set_extra("agent_stop_requested", True)
            # 原生 execute_native_loop 的 watcher 监听此信号；不调用按 UMO 群停的 stop_all。
            active_event_registry.get_background_stop_signal(event).set()

        def expire() -> None:
            if abort in self._turn_aborts:
                # abort 自身也会写入停止标记，必须先区分外部中断和真实超时。
                silent = _is_silent_reply(event)
                interrupted = (
                    event.is_stopped()
                    or event.get_extra("agent_stop_requested")
                    or event.get_extra("agent_user_aborted")
                    or (
                        event.get_extra("_paper_gate_discard_llm_result") and not silent
                    )
                )
                notify = air is None and not interrupted and not silent
                abort(
                    "cancelled"
                    if interrupted or muted() or (air is not None and air.cancelled)
                    else "timeout"
                )
                if notify:
                    task = loop.create_task(notify_failure())
                    self._turn_aborts.add(task.cancel)
                    task.add_done_callback(
                        lambda done: self._turn_aborts.discard(done.cancel)
                    )
                self.logger.warning(
                    "大脑回合超时（%s 秒），丢弃迟到回复 (umo=%s)", timeout, umo
                )

        timer = loop.call_at(deadline, expire)
        self._turn_aborts.add(abort)
        event.set_extra("_paper_gate_turn_deadline", deadline)
        event.set_extra("_paper_gate_expire_turn", expire)
        try:
            with guard_brain_errors(event):
                yield
            # 只有消费方正常恢复生成器才可写历史；事件循环繁忙时可能先恢复再执行计时器。
            if loop.time() >= deadline:
                expire()
            if (
                abort not in self._turn_aborts
                or muted()
                or event.get_extra("agent_stop_requested")
                or event.get_extra("agent_user_aborted")
                or (air is not None and air.cancelled)
            ):
                return
            timer.cancel()
            event.set_extra("_paper_gate_turn_deadline", None)
            reply = ""
            if event.get_extra("_paper_gate_discard_llm_result"):
                # 只有正常恢复才结算静默成功，aclose 仍由 finally 按取消处理。
                if _is_silent_reply(event):
                    event.set_extra("_paper_gate_usage_status", "ok")
                self.brain.discard_pending_turn(event)
            elif event.get_extra("_paper_gate_brain_failed") or _capture_brain_error(
                event, event.get_result()
            ):
                self.logger.warning("大脑原生 Agent 请求失败 (umo=%s)", umo)
                event.set_extra("_paper_gate_usage_status", "error")
                self.brain.discard_pending_turn(event)
                if not event.is_stopped():
                    await notify_failure()
                self._clear_discarded_llm_result(event)
            else:
                try:
                    reply = await self.brain.finalize_turn(
                        event, fallback_text=self.brain.peek_reply(event)
                    )
                except Exception:
                    self.logger.exception("大脑回合收尾异常 (umo=%s)", umo)
                    abort("error")
                    return
            if abort not in self._turn_aborts:
                return
            self._turn_aborts.remove(abort)
            if air is not None:
                air.finish(reply)
            elif reply:
                self._sync_air_reader_bot_sent(event, reply)
        except Exception as exc:
            abort("timeout" if isinstance(exc, TimeoutError) else "error")
            raise
        finally:
            abort()
            event.set_extra("_paper_gate_turn_deadline", None)
            event.set_extra("_paper_gate_expire_turn", None)
            if event.get_extra("_paper_gate_discard_llm_result"):
                self._clear_discarded_llm_result(event)
            event.should_call_llm(True)
            event.stop_event()

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-10000)
    async def whitelist_last_guard(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[Any, None]:
        """低优先级兜底守卫（排在所有插件 handler 之后执行）。

        保证白名单内的第三方插件指令已先正常执行；若消息仍处于白名单拦截范围或命中黑名单拦截，
        则静默阻断 AstrBot 默认 LLM 及后续未放行路径，让专用群保持纯净。
        """
        admin_bypass = bool(self.config.get("admin_bypass", True))
        protect_builtin = bool(self.config.get("protect_builtin_commands", True))
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not self._is_muted(umo) and not self.engine.should_silently_block(
            event,
            block_llm_when_blocked=bool(
                self.config.get("block_llm_when_blocked", False)
            ),
            admin_bypass=admin_bypass,
            protect_builtin_commands=protect_builtin,
        ):
            return

        # 若白名单内的插件/处理器已经产出了待发送回复但尚未发出，只阻止默认 LLM、让回复正常发出
        res = event.get_result()
        if (res is not None and getattr(res, "chain", None)) or getattr(
            event, "_has_send_oper", False
        ):
            event.should_call_llm(True)
            return

        event.should_call_llm(True)
        event.stop_event()
        if False:
            yield None

    def _sync_air_reader_bot_sent(self, event: Any, reply: str) -> None:
        """普通大脑回复发出后同步读空气的冷却计时（模块未加载时静默忽略）。"""
        if event.is_private_chat():
            return
        gid = str(event.get_group_id() or "").strip()
        if not gid:
            return
        entry = getattr(getattr(self, "loader", None), "modules", {}).get("air_reader")
        get_rt = getattr(getattr(entry, "module_obj", None), "get_runtime", None)
        if not callable(get_rt):
            return
        try:
            rt = get_rt()
            if rt is not None and hasattr(rt, "note_bot_sent"):
                rt.note_bot_sent(gid, reply)
        except Exception as exc:
            self.logger.debug("同步读空气冷却失败: %s", exc)

    @staticmethod
    def _is_gate_admin_text(text: str) -> bool:
        if not text:
            return False
        first = text.split(None, 1)[0].split("@", 1)[0].lower()
        return first in {"gate", "/gate"}

    @staticmethod
    def _is_mute_keyword(text: str) -> bool:
        """判断是否为捂嘴词「咕咕闭嘴」（兼容 @ 机器人后缀或前导空白）。"""
        compact = str(text or "").strip()
        if not compact:
            return False
        return compact.startswith("咕咕闭嘴")

    def _activate_mute(self, event: Any) -> None:
        """中断当前 UMO 正在进行的 LLM 执行，并设置 10 分钟捂嘴期。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        try:
            stopped = active_event_registry.stop_all(umo, exclude=event)
            self.logger.info(
                "捂嘴词触发：中断当前会话 %d 个活跃 LLM 事件 (umo=%s)",
                stopped,
                umo,
            )
        except Exception as exc:
            self.logger.warning("捂嘴词中断活跃事件异常 (umo=%s): %s", umo, exc)
        self._mute_until[umo] = time.monotonic() + 600.0
        if not hasattr(self, "_last_mute_ts") or not isinstance(
            self._last_mute_ts, dict
        ):
            self._last_mute_ts = {}
        self._last_mute_ts[umo] = time.time()

    @staticmethod
    def _clear_discarded_llm_result(event: Any) -> None:
        """抹除事件上已生成的 LLM 结果并打上丢弃标记，供发送前守卫拦截。"""
        event.set_extra("_paper_gate_discard_llm_result", True)
        if hasattr(event, "clear_result"):
            event.clear_result()
        elif hasattr(event, "set_result"):
            event.set_result(None)
        if hasattr(event, "stop_event"):
            event.stop_event()

    def _is_muted(self, umo: str) -> bool:
        """返回指定 UMO 当前是否处于捂嘴禁言期，顺手清理过期条目。"""
        if not umo:
            return False
        mute_map = getattr(self, "_mute_until", None)
        if not isinstance(mute_map, dict):
            self._mute_until = {}
            return False
        deadline = mute_map.get(umo)
        if deadline is None:
            return False
        if time.monotonic() >= deadline:
            mute_map.pop(umo, None)
            return False
        return True

    async def _extract_images(self, event: Any) -> list[str]:
        """提取消息中的图片路径/URL 传给大脑（兼容 SnowLuma/OneBot 与 Telegram）。"""
        urls: list[str] = []
        try:
            from astrbot.api.message_components import Image

            for comp in event.get_messages():
                if isinstance(comp, Image):
                    try:
                        path = await comp.convert_to_file_path()
                        urls.append(path)
                    except Exception:
                        raw = getattr(comp, "url", None) or getattr(comp, "file", None)
                        if raw:
                            urls.append(str(raw))
        except Exception:
            pass
        return urls

    def _module_allowed(self, event: AstrMessageEvent, mod: LoadedModule) -> bool:
        """帮助、指令和监听器共用同一套会话门禁。"""
        return self.engine.is_plugin_allowed(
            event,
            mod.name,
            admin_bypass=self.config.get("admin_bypass", True),
            protect_builtin_commands=self.config.get("protect_builtin_commands", True),
        )

    def _module_help(self, event: AstrMessageEvent, args: list[str]) -> str:
        """只读取当前可见模块的帮助，不执行模块指令。"""
        if len(args) > 1:
            return "用法：/help 查看列表，/help <模块名> 查看单个模块的帮助。"
        if not args:
            lines = []
            for name in sorted(self.loader.modules):
                mod = self.loader.modules[name]
                if not self._module_allowed(event, mod):
                    continue
                summary = " ".join(mod.help_summary.split())
                if len(summary) > 36:
                    summary = summary[:35] + "…"
                lines.append(
                    f"/help {self.loader.help_key(mod)}  {mod.display_name}：{summary}"
                )
            return (
                "当前可用模块：\n" + "\n".join(lines)
                if lines
                else "当前会话暂无可用模块。"
            )

        mod = self.loader.find_help_module(args[0])
        if mod is None or not self._module_allowed(event, mod):
            return "当前会话未找到可用的模块，请用 /help 查看列表。"
        lines = [mod.display_name, mod.help_summary]
        for cmd in mod.commands:
            if cmd["admin_only"] and not event.is_admin():
                continue
            name = cmd["name"]
            if name in _LAYERED_COMMANDS:
                # 与独占分发一致，不以共享索引的冲突赢家决定帮助归属。
                if mod.name != "layered_memory" or mod.stem != "layered_memory":
                    continue
            else:
                hit = self.loader.find_command(name)
                if not hit or hit[0] is not mod or hit[1] is not cmd:
                    continue
            usage = mod.help_usage[name]
            try:
                text = usage() if callable(usage) else usage
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("帮助用法必须为非空字符串")
                lines.append(text.strip())
            except Exception:
                self.logger.exception(
                    "附属模块 %s 指令 %s 帮助生成失败", mod.name, name
                )
                lines.append(f"/{name}  {cmd['desc']}".rstrip())
        if len(lines) == 2:
            lines.append("当前没有可用指令。")
        return "\n".join(lines)

    async def _dispatch_module_command(
        self, event: Any, mod: Any, cmd: dict[str, Any], args: list[str]
    ) -> AsyncGenerator[Any, None]:
        """执行附属模块指令并按门禁/权限/返回值约定发送与终止。"""
        if not self._module_allowed(event, mod):
            return

        ctx = self.loader._build_context(mod.name)
        if cmd.get("admin_only") and not event.is_admin():
            yield await self._coerce_result(
                event, "❌ 该指令仅限框架管理员使用", ctx, title=mod.display_name
            )
            event.stop_event()
            return

        module_error_reply = bool(self.config.get("module_error_reply", False))
        try:
            continue_propagation = False
            produced_reply = False
            async for item in _collect_command_output(cmd["handler"], ctx, event, args):
                if item == CONTINUE:
                    continue_propagation = True
                    continue
                if item == STOP:
                    event.stop_event()
                    return
                if item is None:
                    continue
                res = await self._coerce_result(
                    event, item, ctx, title=mod.display_name
                )
                if res is not None:
                    produced_reply = True
                    yield res
                    if event.is_stopped():
                        return
                    # 指令默认消费事件：先 yield 让管道发出回复，随后 stop_event
                    if not continue_propagation:
                        event.stop_event()
            if continue_propagation and not produced_reply:
                return
            if not continue_propagation and not event.is_stopped():
                # 指令未显式返回 CONTINUE 且执行完未停止 -> 消费该指令，避免流入 LLM 闲聊
                event.stop_event()
        except Exception as exc:
            if mod.name == "layered_memory":
                # 异常可能含用户输入，不能照常回显或记录异常正文。
                self.logger.error("分层记忆指令执行失败 (%s)", type(exc).__name__)
                return
            self.logger.error(
                "附属模块 %s 指令 %s 执行异常: %s\n%s",
                mod.name,
                cmd["name"],
                exc,
                traceback.format_exc(),
            )
            if module_error_reply and not event.is_stopped():
                yield await self._coerce_result(
                    event,
                    f"⚠️ 模块 {mod.name} 执行出错: {exc}",
                    ctx,
                    title=mod.display_name,
                )
                event.stop_event()

    async def _dispatch_listeners(self, event: Any) -> AsyncGenerator[Any, None]:
        """按优先级运行当前作用域启用的被动监听器（默认旁听不阻断）。"""
        module_error_reply = bool(self.config.get("module_error_reply", False))

        # 汇总所有启用的监听器并按 priority 降序排列
        candidates: list[tuple[int, Any, dict[str, Any]]] = []
        for mod_name, mod in self.loader.modules.items():
            if not self._module_allowed(event, mod):
                continue
            for lis in mod.listeners:
                candidates.append((lis["priority"], mod, lis))
        candidates.sort(key=lambda item: -item[0])

        for _, mod, lis in candidates:
            regex = lis.get("regex")
            text = str(getattr(event, "message_str", "") or "")
            if regex is not None and not regex.search(text):
                continue
            ctx = self.loader._build_context(mod.name)
            try:
                async for item in _collect_listener_output(lis["handler"], ctx, event):
                    if item == CONTINUE or item is None:
                        continue
                    if item == STOP:
                        event.stop_event()
                        return
                    if isinstance(item, ProviderRequest):
                        # 附属模块（如读空气）主动发起的大脑请求：交由原生管道执行
                        req = (
                            item
                            if event.get_extra("_paper_gate_brain_turn")
                            else self._adopt_module_brain_request(event, mod.name, item)
                        )
                        async with self._brain_turn(event):
                            yield req
                        return
                    res = await self._coerce_result(event, item, ctx)
                    if res is not None:
                        yield res
                        if event.is_stopped():
                            return
            except Exception as exc:
                self.logger.error(
                    "附属模块 %s 被动监听异常: %s\n%s",
                    mod.name,
                    exc,
                    traceback.format_exc(),
                )
                if module_error_reply and not event.is_stopped():
                    yield event.plain_result(f"⚠️ 模块 {mod.name} 监听异常: {exc}")

    def _adopt_module_brain_request(
        self, event: Any, module_name: str, raw_req: ProviderRequest
    ) -> ProviderRequest:
        """把附属模块自建的 ProviderRequest 升级为带自研人设/记忆标记的大脑请求。"""
        extra_sys = str(getattr(raw_req, "system_prompt", "") or "")
        prompt = str(getattr(raw_req, "prompt", "") or "")
        # 若模块没有通过 ctx.brain.build_request 而是自建了请求，补齐 conversation=None 与自研历史
        built = self.brain.build_request(
            event,
            prompt=prompt,
            extra_system_prompt=extra_sys,
            image_urls=list(getattr(raw_req, "image_urls", []) or []),
            model=getattr(raw_req, "model", None),
        )
        if getattr(raw_req, "func_tool", None):
            built.func_tool = raw_req.func_tool
        self.logger.debug("附属模块 %s 触发了大脑回合", module_name)
        return built

    async def _builtin_result(
        self, event: AstrMessageEvent, text: str, *, command: str = "gate"
    ) -> MessageChain:
        """总控各指令只看自己的固定布尔开关，不根据内容或长度猜测。"""
        if self.config.get(f"render_{command}", False) is not True:
            return event.plain_result(text)
        return await self._markdown_result(
            event,
            MarkdownResult(text),
            help_menu=command == "help",
            title={"stats": "用量统计", "gate": "门禁管理"}.get(command),
        )

    async def _markdown_result(
        self,
        event: AstrMessageEvent,
        item: MarkdownResult,
        ctx: ModuleContext | None = None,
        *,
        help_menu: bool = False,
        title: str | None = None,
        original: MessageEventResult | None = None,
    ) -> MessageChain:
        """只在交给框架之前二选一，不在投递结果未知时重发。"""
        try:
            if ctx is None or ctx.render_markdown_enabled is True:
                image = await self._renderer.render(
                    item.text, help_menu=help_menu, title=title
                )
                if original is not None:
                    return replace(original, chain=[image])
                return event.chain_result([image])
        except Exception as exc:
            self.logger.warning(
                "Markdown 图片回退原文：%s (%s)",
                ctx.module_name if ctx else PLUGIN_NAME,
                type(exc).__name__,
            )
        if original is not None:
            return original
        return event.plain_result(item.text if item.fallback is None else item.fallback)

    async def _coerce_result(
        self,
        event: AstrMessageEvent,
        item: Any,
        ctx: ModuleContext,
        *,
        title: str | None = None,
    ) -> Any | None:
        """仅注册指令传入标题以补齐普通文本；监听器只渲染显式 Markdown。"""
        if isinstance(item, MarkdownResult):
            return await self._markdown_result(event, item, ctx)
        if isinstance(item, str):
            if not item.strip():
                return None
            if title is None:
                return event.plain_result(item)
            return await self._markdown_result(
                event, MarkdownResult(item), ctx, title=title
            )
        if (
            title is not None
            and isinstance(item, MessageEventResult)
            and item.result_content_type == ResultContentType.GENERAL_RESULT
            and item.async_stream is None
            and item.chain
            and all(isinstance(part, Plain) for part in item.chain)
        ):
            return await self._markdown_result(
                event,
                MarkdownResult(item.get_plain_text()),
                ctx,
                title=title,
                original=item,
            )
        return item

    # ------------------------------------------------------------------
    # /gate 子命令统一辅助方法（方便单测直接绑定 self 调用）
    # ------------------------------------------------------------------
    def _admin_check(self, event: Any) -> bool:
        """L1 框架管理员检查。"""
        return bool(event.is_admin())

    def _group_admin_scope_check(
        self,
        event: Any,
        group_id_arg: Any,
        *,
        allow_global: bool = False,
        allowed_scopes: tuple[str, ...] = ("group",),
    ) -> tuple[bool, str | None, str | None, str]:
        """校验 L1 或本群 L0.5 群管理员能否操作目标作用域。

        Returns:
            (是否允许, scope_type, scope_id, 错误说明)。允许时后两元组有效。
        """
        if event.is_private_chat() and not event.is_admin():
            return False, None, None, "❌ 群管理员仅能在对应群的群聊中执行管理操作"

        gid_arg = _s(group_id_arg)
        is_l1 = event.is_admin()

        # 群管理员绝对禁止任何 global / umo / 其他群的修改请求
        if not is_l1:
            if gid_arg and (
                gid_arg.lower() == "global"
                or gid_arg.lower().startswith("umo:")
                or gid_arg.count(":") >= 2
            ):
                return (
                    False,
                    None,
                    None,
                    "❌ 群管理员不能修改全局规则或 UMO 规则，只能管理本群",
                )
            current_gid = _s(event.get_group_id())
            if not current_gid:
                return False, None, None, "❌ 无法获取当前群号"
            if gid_arg and gid_arg != current_gid:
                return False, None, None, "❌ 群管理员只能管理本群，不能修改其他群规则"
            if not self.engine.is_group_admin(event, current_gid):
                return False, None, None, "❌ 只有框架管理员或本群管理员可以执行此操作"
            return True, "group", current_gid, ""

        st, sid, _ = self._resolve_target_scope(event, gid_arg)
        if st not in allowed_scopes and not allow_global:
            return False, None, None, "❌ 当前命令不允许操作该作用域"
        return True, st, sid, ""

    def _plugin_rule_op_check(
        self, event: Any, plugin_name: str, st: str, sid: str | None, allowed: bool
    ) -> str | None:
        """返回非 None 字符串表示拒绝原因；None 表示允许。"""
        resolved = self.loader.resolve_module_target(plugin_name)
        if event.is_admin():
            return None  # L1 全局管理员不受全局禁用限制（但自身硬保护仍由引擎拦截）
        # L0.5 群管理员只允许操作当前群 group 规则
        if st != "group" or not sid or not self.engine.is_group_admin(event, sid):
            return "❌ 群管理员只能修改本群的插件启用状态"
        protect_builtin = bool(self.config.get("protect_builtin_commands", True))
        # 检查「全局禁用」：若全局规则禁用该插件，群管理员不可将其在本群启用
        if allowed and self.engine.is_globally_disabled(
            resolved, protect_builtin_commands=protect_builtin
        ):
            return f"❌ 插件 `{resolved}` 已被全局禁用，群管理员无权在本群启用它（可联系全局管理员调整）"
        # 保护名单内的插件也不允许群管理员尝试禁用（防绕过框架保护语义）
        if not allowed and normalize_plugin_name(resolved) in ("paper_gate",):
            return "❌ 门禁自身不可禁用"
        return None

    async def _save_and_lock(self, mutate: Any) -> None:
        async with self._rule_lock:
            mutate()
            await self.save_rules()

    def _resolve_target_scope(
        self, event: Any, group_id_raw: Any
    ) -> tuple[str, str | None, str]:
        """根据可选 group_id 参数推断作用域 (scope_type, scope_id, 描述文案)。

        约定：
        - group_id 传 "global" -> global 全局规则
        - group_id 以 "umo:" 开头（或含两个冒号形如 aiocqhttp:GroupMessage:...）-> umo 精确规则
        - group_id 非空 -> group 指定群规则
        - group_id 省略：群聊默认当前群；私聊默认 global（返回描述说明）
        """
        gid_str = _s(group_id_raw)
        if gid_str.lower() == "global":
            return "global", None, "全局"
        if gid_str.lower().startswith("umo:"):
            umo_id = gid_str[4:].strip()
            return "umo", umo_id, f"会话({umo_id})"
        if gid_str.count(":") >= 2 and not gid_str.isdigit():
            return "umo", gid_str, f"会话({gid_str})"
        if gid_str:
            return "group", gid_str, f"群({gid_str})"
        if not event.is_private_chat() and _s(event.get_group_id()):
            cur = _s(event.get_group_id())
            return "group", cur, f"当前群({cur})"
        return "global", None, "全局（私聊未指定群号）"


# ======================================================================
# /gate 子命令注册（全部在 GateGroup 类定义外部注册，严禁叠加 permission_type）
# ======================================================================
@GateGroup.command("help", desc="显示门禁与大脑使用帮助")
async def gate_help(self: PaperGate, event: AstrMessageEvent):
    text = (
        "【Paper Gate 白纸门禁总控】\n"
        "规则优先级：UMO 精确规则 > 群规则 > 全局规则。\n"
        "普通用户可用：/gate help、/gate sid（查你的 ID 与群号/UMO，内置 sid 被关也能用）。\n"
        "管理员常用命令（目标参数省略时默认当前群；传 global 表示全局；传完整 UMO 或 umo:... 表示精确会话）：\n"
        "  /gate list [群号] —— 查看当前或指定作用域规则\n"
        "  /gate mode <blacklist|whitelist> [群号/global/UMO] —— 设置黑白名单模式\n"
        "  /gate allow <插件/模块/brain> [群号] —— 启用插件/模块/大脑\n"
        "  /gate deny <插件/模块/brain> [群号] —— 禁用插件/模块/大脑（whitelist 群只放名单内的）\n"
        "  /gate reset [群号/global] —— 重置指定群或全局规则\n"
        "  /gate user <deny|allow> <QQ或用户ID> [群号/global] —— 设置用户黑名单\n"
        "  /gate modules —— 查看附属模块列表与加载失败信息\n"
        "  /gate load|unload|reload [模块名] —— 管理附属模块（reload 不带参数重载全部）\n"
        "  /gate brain <on|off> [群号] —— 开关全局或单群大脑（白名单群需 /gate allow brain 才会回话）\n"
        "  /gate memory <stats|clear_short|reflect> —— 管理记忆库\n"
        "  /stats [token|group|model|tools] [1d|7d|30d] —— 框架管理员查询用量，默认今日，group 仅查当前群\n"
        "  /gate gadmin <add|del|list> [用户ID] [群号] —— 设置/查询群管理员（仅 L1 可操作）\n"
        "提示：被设为群管理员(L0.5)的成员可在本群用 /gate allow /deny /mode /list 管理本群插件，不能开启全局禁用的插件。"
    )
    yield await self._builtin_result(event, text)
    event.stop_event()


@GateGroup.command("sid", desc="查询发送者 ID、群号与 UMO")
async def gate_sid(self: PaperGate, event: AstrMessageEvent):
    platform = str(event.get_platform_name())
    uid = _s(event.get_sender_id())
    gid = _s(event.get_group_id()) if not event.is_private_chat() else ""
    scope_label, _ = self.engine.get_effective_rule(event)
    text = (
        f"发送者 ID：{uid}（跨平台精确写法 {platform}:{uid}）\n"
        f"昵称：{event.get_sender_name()}\n"
        f"群号：{gid if gid else '私聊（非群聊）'}\n"
        f"平台：{platform}\n"
        f"UMO：{event.unified_msg_origin}\n"
        f"当前生效规则作用域：{scope_label}\n"
        f"是否框架管理员：{'是' if event.is_admin() else '否'}"
    )
    yield await self._builtin_result(event, text)
    event.stop_event()


@GateGroup.command("list", desc="查看门禁规则")
async def gate_list(self: PaperGate, event: AstrMessageEvent, group_id: str = ""):
    # L1 可查任意作用域；L0.5 只能查本群
    if not event.is_admin():
        if event.is_private_chat() or not self.engine.is_group_admin(event):
            yield await self._builtin_result(
                event, "❌ 只有框架管理员或本群管理员可以查看完整门禁规则"
            )
            event.stop_event()
            return
    ok, st, sid, err = self._group_admin_scope_check(event, group_id)
    if not ok:
        yield await self._builtin_result(event, err)
        event.stop_event()
        return
    assert st is not None
    desc_label = (
        "全局" if st == "global" else f"群({sid})" if st == "group" else f"会话({sid})"
    )
    doc = self.engine.to_dict()
    if st == "global":
        rule = doc["global_rule"]
    elif st == "group":
        rule = doc["group_rules"].get(
            sid or "", {"mode": "blacklist(默认)", "plugins": []}
        )
    else:
        rule = doc["umo_rules"].get(
            sid or "", {"mode": "blacklist(默认)", "plugins": []}
        )
    enabled_modules = [
        m["name"]
        for m in self.loader.list_modules_info()
        if self.engine.is_plugin_allowed(event, m["name"], admin_bypass=False)
    ]
    text = (
        f"【门禁规则 — {desc_label}】\n"
        f"模式：{rule.get('mode')}\n"
        f"名单：{', '.join(rule.get('plugins', [])) or '（空）'}\n"
        f"当前启用的附属模块：{', '.join(enabled_modules) or '（无）'}\n"
        f"全局用户黑名单：{', '.join(doc['user_blacklist_global']) or '（无）'}"
    )
    yield await self._builtin_result(event, text)
    event.stop_event()


@GateGroup.command("mode", desc="设置黑白名单模式（群管理员仅可设本群）")
async def gate_mode(
    self: PaperGate, event: AstrMessageEvent, mode: str = "", group_id: str = ""
):
    mode_clean = _s(mode).lower()
    if mode_clean not in ("blacklist", "whitelist"):
        yield await self._builtin_result(
            event, "⚠️ 用法：/gate mode <blacklist|whitelist> [群号/global/UMO]"
        )
        event.stop_event()
        return
    ok, st, sid, err = self._group_admin_scope_check(event, group_id)
    if not ok:
        yield await self._builtin_result(event, err)
        event.stop_event()
        return
    assert st is not None
    desc_label = (
        "全局" if st == "global" else f"群({sid})" if st == "group" else f"会话({sid})"
    )
    try:
        async with self._rule_lock:
            self.engine.set_mode(st, sid, mode_clean)
            await self.save_rules()
        label = (
            "黑名单（默认全放，只禁名单内）"
            if mode_clean == "blacklist"
            else "白名单（默认全禁，只放名单内）"
        )
        msg = f"✅ 已将 {desc_label} 设为{label}"
    except ValueError as exc:
        msg = f"⚠️ 设置失败：{exc}"
    yield await self._builtin_result(event, msg)
    event.stop_event()


async def _set_plugin_rule(
    gate: PaperGate,
    event: AstrMessageEvent,
    plugin_name: Any,
    group_id: Any,
    allowed: bool,
) -> str:
    pname = _s(plugin_name)
    if not pname:
        return "⚠️ 请提供插件或附属模块名称"
    ok, st, sid, err = gate._group_admin_scope_check(event, group_id)
    if not ok or st is None:
        return err or "❌ 权限不足"
    resolved = gate.loader.resolve_module_target(pname)
    reject = gate._plugin_rule_op_check(event, resolved, st, sid, allowed)
    if reject:
        return reject
    desc_label = (
        "全局" if st == "global" else f"群({sid})" if st == "group" else f"会话({sid})"
    )
    try:
        async with gate._rule_lock:
            gate.engine.set_plugin_allowed(st, sid, resolved, allowed)
            await gate.save_rules()
        action_label = "已启用" if allowed else "已禁用"
        return f"✅ 已在 {desc_label} {action_label} `{resolved}`（原名 {pname}）"
    except ValueError as exc:
        return f"⚠️ 操作失败：{exc}"


@GateGroup.command("allow", desc="启用插件/模块（群管理员可管理本群非全局禁用项）")
async def gate_allow(
    self: PaperGate, event: AstrMessageEvent, plugin_name: str = "", group_id: str = ""
):
    msg = await _set_plugin_rule(self, event, plugin_name, group_id, True)
    yield await self._builtin_result(event, msg)
    event.stop_event()


@GateGroup.command("deny", desc="禁用插件/模块（群管理员可管理本群）")
async def gate_deny(
    self: PaperGate, event: AstrMessageEvent, plugin_name: str = "", group_id: str = ""
):
    msg = await _set_plugin_rule(self, event, plugin_name, group_id, False)
    yield await self._builtin_result(event, msg)
    event.stop_event()


@GateGroup.command("gadmin", desc="设置/查询群管理员（仅限 L1 全局管理员）")
async def gate_gadmin(
    self: PaperGate,
    event: AstrMessageEvent,
    action: str = "",
    user_id: str = "",
    group_id: str = "",
):
    # 严格只有 L1 能操作 gadmin（群管理员无权任免群管理员）
    if not event.is_admin():
        yield await self._builtin_result(
            event, "❌ 只有框架管理员（L1）可以任免群管理员"
        )
        event.stop_event()
        return
    act = _s(action).lower()
    gid_str = _s(group_id) or (
        _s(event.get_group_id()) if not event.is_private_chat() else ""
    )
    if act in ("list", "") or (
        act and not user_id and act not in ("add", "del", "remove")
    ):
        # 支持 /gate gadmin list [群号]
        gid_q = _s(user_id) if act == "list" and user_id else gid_str
        if gid_q.lower() == "all":
            doc = self.engine.to_dict().get("group_admins", {})
            lines = [f"群 {g}：{', '.join(us)}" for g, us in sorted(doc.items())]
            msg = "【各群群管理员列表】\n" + ("\n".join(lines) or "（暂无）")
        elif gid_q:
            admins = self.engine.list_group_admins(gid_q)
            msg = f"群({gid_q}) 的群管理员：{', '.join(admins) or '（暂无）'}"
        else:
            msg = "用法：/gate gadmin <add|del|list> [用户ID] [群号]"
        yield await self._builtin_result(event, msg)
        event.stop_event()
        return

    if act not in ("add", "del", "remove") or not _s(user_id) or not gid_str:
        yield await self._builtin_result(
            event,
            "⚠️ 用法：/gate gadmin <add|del> <用户ID> [群号]（在群里执行可省略群号；跨平台用户可加 telegram:123 前缀）",
        )
        event.stop_event()
        return
    uid = _s(user_id)
    async with self._rule_lock:
        self.engine.set_group_admin(gid_str, uid, act == "add")
        await self.save_rules()
    word = "设为" if act == "add" else "移除"
    yield await self._builtin_result(
        event,
        f"✅ 已将用户 `{uid}` {word} 群({gid_str}) 的群管理员（L0.5）。\n"
        f"当前该群管理员：{', '.join(self.engine.list_group_admins(gid_str))}",
    )
    event.stop_event()


@GateGroup.command("reset", desc="重置指定群或全局门禁规则")
async def gate_reset(self: PaperGate, event: AstrMessageEvent, group_id: str = ""):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    # 私聊未指定群号时防误清全局，要求显式传 global
    gid_str = _s(group_id)
    if event.is_private_chat() and not gid_str:
        yield await self._builtin_result(
            event, "⚠️ 私聊中执行 reset 请明确指定群号，或传 global 确认重置全局规则。"
        )
        event.stop_event()
        return
    st, sid, desc_label = self._resolve_target_scope(event, group_id)
    async with self._rule_lock:
        self.engine.reset_scope(st, sid)
        await self.save_rules()
    extra = ""
    if st == "group" and self.engine.to_dict().get("default_group_mode") == "silent":
        extra = "（当前默认群策略为全群静默，该群未重新开启能力前将禁止一切非门禁回复）"
    yield await self._builtin_result(
        event, f"✅ 已重置 {desc_label} 的作用域规则（用户黑名单保持不变）{extra}"
    )
    event.stop_event()


@GateGroup.command("user", desc="设置用户黑名单（deny/allow）")
async def gate_user(
    self: PaperGate,
    event: AstrMessageEvent,
    action: str = "",
    user_id: str = "",
    group_id: str = "",
):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    act = _s(action).lower()
    uid = _s(user_id)
    if act not in ("deny", "allow") or not uid:
        yield await self._builtin_result(
            event,
            "⚠️ 用法：/gate user <deny|allow> <用户ID> [群号/global]，跨平台可加平台前缀如 telegram:123",
        )
        event.stop_event()
        return
    scope_str = _s(group_id).lower()
    if scope_str == "global":
        gid_target = None
        label = "全局"
    elif scope_str:
        gid_target = _s(group_id)
        label = f"群({gid_target})"
    elif not event.is_private_chat():
        gid_target = _s(event.get_group_id())
        label = f"当前群({gid_target})"
    else:
        gid_target = None
        label = "全局（私聊默认）"
    try:
        async with self._rule_lock:
            self.engine.set_user_blacklisted(uid, gid_target, act == "deny")
            await self.save_rules()
        word = "加入" if act == "deny" else "移出"
        msg = f"✅ 已将用户 {uid} {word} {label}黑名单"
    except ValueError as exc:
        msg = f"⚠️ 操作失败：{exc}"
    yield await self._builtin_result(event, msg)
    event.stop_event()


@GateGroup.command("modules", desc="列出附属模块加载状态")
async def gate_modules(self: PaperGate, event: AstrMessageEvent):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    infos = self.loader.list_modules_info()
    lines = [f"已加载附属模块（{len(infos)}）："]
    for info in infos:
        cmds = ", ".join(c["name"] for c in info["commands"]) or "无指令"
        lines.append(
            f"- {info['name']} v{info['version']}（指令: {cmds}，监听器: {info['listener_count']}）"
        )
    if self.loader.failed_modules:
        lines.append("加载失败模块：")
        for k, err in self.loader.failed_modules.items():
            lines.append(f"- {k}: {err}")
    yield await self._builtin_result(event, "\n".join(lines))
    event.stop_event()


@GateGroup.command("load", desc="加载指定附属模块")
async def gate_load(self: PaperGate, event: AstrMessageEvent, module_name: str = ""):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    try:
        mod = await self.loader.load_module(_s(module_name))
        msg = f"✅ 已加载附属模块 {mod.name} (v{mod.version})"
    except Exception as exc:
        msg = f"⚠️ 加载失败：{exc}"
    yield await self._builtin_result(event, msg)
    event.stop_event()


@GateGroup.command("unload", desc="卸载指定附属模块")
async def gate_unload(self: PaperGate, event: AstrMessageEvent, module_name: str = ""):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    ok = await self.loader.unload_module(_s(module_name))
    msg = (
        f"✅ 已卸载模块 {_s(module_name)}"
        if ok
        else f"⚠️ 未找到已加载模块：{_s(module_name)}"
    )
    yield await self._builtin_result(event, msg)
    event.stop_event()


@GateGroup.command("reload", desc="重载指定附属模块（不填则重载全部并扫描新模块）")
async def gate_reload(self: PaperGate, event: AstrMessageEvent, module_name: str = ""):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    target = _s(module_name)
    names = await self.loader.reload_module(target or None)
    if names:
        msg = f"✅ 成功重载/加载 {len(names)} 个模块：{', '.join(names)}"
    else:
        msg = "⚠️ 没有模块被成功重载，请用 /gate modules 查看失败原因。"
    yield await self._builtin_result(event, msg)
    event.stop_event()


@GateGroup.command(
    "brain", desc="开关自研大脑（支持指定群：/gate brain on|off [群号/global/UMO]）"
)
async def gate_brain(
    self: PaperGate, event: AstrMessageEvent, state: str = "", group_id: str = ""
):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    st = _s(state).lower()
    gid_str = _s(group_id)
    if st not in ("on", "off"):
        here_ok = self.engine.is_brain_enabled_for(event, self.brain.is_enabled())
        disabled = self.engine.to_dict().get("brain_disabled_scopes", [])
        enabled = "开启" if self.brain.is_enabled() else "关闭"
        yield await self._builtin_result(
            event,
            f"自研大脑全局开关：{enabled}；当前会话是否允许回复：{'允许' if here_ok else '已关闭'}\n"
            f"单独关闭的群/会话：{', '.join(disabled) or '（无）'}\n"
            "用法：\n"
            "  /gate brain on|off —— 开关全局大脑\n"
            "  /gate brain off <群号> —— 单独关闭指定群的大脑回复（不影响 /gate 指令和附属模块）\n"
            "  /gate brain on <群号> —— 重新开启指定群的大脑回复\n"
            "  /gate brain on global —— 清除所有单独关闭名单（恢复跟随全局开关）",
        )
        event.stop_event()
        return

    gid_arg = gid_str
    # 若用户在群里只输入 /gate brain off 且明确写了第二个词为群号则按群处理；未写群号默认改全局开关
    if gid_arg:
        lowered = gid_arg.lower()
        if lowered == "global":
            if st == "on":
                async with self._rule_lock:
                    self.engine.set_brain_enabled_for("global", None, True)
                    await self.save_rules()
                msg = "✅ 已清除所有单群关闭记录，全部群恢复跟随全局大脑开关。"
            else:
                msg = "提示：关闭全局大脑请直接使用 /gate brain off（不带群号）。"
            yield await self._builtin_result(event, msg)
            event.stop_event()
            return
        # 指定群或 UMO
        st_scope, sid_scope, desc_label = self._resolve_target_scope(event, gid_arg)
        async with self._rule_lock:
            self.engine.set_brain_enabled_for(st_scope, sid_scope, st == "on")
            await self.save_rules()
        msg = f"✅ 已{'开启' if st == 'on' else '关闭'} {desc_label} 的大脑回复。" + (
            "（该群仍可正常使用 /gate 指令和已启用的附属模块）" if st == "off" else ""
        )
        yield await self._builtin_result(event, msg)
        event.stop_event()
        return

    # 无群号参数：切换全局 brain.enable
    brain_cfg = dict(self.config.get("brain", {}) or {})
    brain_cfg["enable"] = st == "on"
    try:
        self.config["brain"] = brain_cfg
        save_fn = getattr(self.config, "save_config", None)
        if callable(save_fn):
            save_fn()
    except Exception:
        pass
    yield await self._builtin_result(
        event, f"✅ 自研大脑全局已{'开启'}" if st == "on" else "✅ 自研大脑全局已关闭"
    )
    event.stop_event()


@GateGroup.command("memory", desc="管理记忆库（stats / clear_short / reflect）")
async def gate_memory(self: PaperGate, event: AstrMessageEvent, action: str = "stats"):
    if not self._admin_check(event):
        yield await self._builtin_result(event, "❌ 只有框架管理员可以管理门禁")
        event.stop_event()
        return
    act = _s(action).lower() or "stats"
    umo = str(event.unified_msg_origin)
    if act == "stats":
        s = self.brain.memory.stats()
        msg = (
            f"【记忆库统计】\n短期会话数：{s['short_term_sessions']}\n"
            f"短期总轮数：{s['short_term_turns']}\n长期记忆条数：{s['long_term_count']}\n"
            f"向量索引条数：{s['vector_index_size']}"
        )
    elif act == "clear_short":
        existed = await self.brain.memory.clear_short(umo)
        msg = "✅ 已清空当前会话的短期历史" if existed else "当前会话没有短期历史记录"
    elif act == "reflect":
        try:
            added = await self.brain.reflect_session(event, umo=umo)
            msg = f"✅ 记忆反思完成，新增 {added} 条长期记忆"
        except Exception as exc:
            msg = f"⚠️ 反思失败（请确认已配置对话模型）：{exc}"
    else:
        msg = "⚠️ 用法：/gate memory <stats|clear_short|reflect>"
    yield await self._builtin_result(event, msg)
    event.stop_event()


# 为单测与外部调用提供 PaperGate 类上的指令绑定属性（与框架 partial 绑定兼容）
PaperGate.cmd_help = gate_help  # type: ignore[attr-defined]
PaperGate.cmd_sid = gate_sid  # type: ignore[attr-defined]
PaperGate.cmd_list = gate_list  # type: ignore[attr-defined]
PaperGate.cmd_mode = gate_mode  # type: ignore[attr-defined]
PaperGate.cmd_allow = gate_allow  # type: ignore[attr-defined]
PaperGate.cmd_deny = gate_deny  # type: ignore[attr-defined]
PaperGate.cmd_reset = gate_reset  # type: ignore[attr-defined]
PaperGate.cmd_user = gate_user  # type: ignore[attr-defined]
PaperGate.cmd_modules = gate_modules  # type: ignore[attr-defined]
PaperGate.cmd_load = gate_load  # type: ignore[attr-defined]
PaperGate.cmd_unload = gate_unload  # type: ignore[attr-defined]
PaperGate.cmd_reload = gate_reload  # type: ignore[attr-defined]
PaperGate.cmd_brain = gate_brain  # type: ignore[attr-defined]
PaperGate.cmd_memory = gate_memory  # type: ignore[attr-defined]
PaperGate.cmd_gadmin = gate_gadmin  # type: ignore[attr-defined]

__all__ = ["GateGroup", "PaperGate", "PLUGIN_NAME"]
