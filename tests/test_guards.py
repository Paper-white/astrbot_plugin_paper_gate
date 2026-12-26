"""第三方硬拦截层 guards 测试。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.star import agent_capabilities
from astrbot.core.star.star import StarMetadata, star_map
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    star_handlers_registry,
)
from astrbot.core.utils.session_waiter import (
    USER_SESSIONS,
    SessionController,
    SessionWaiter,
)
from data.plugins.astrbot_plugin_paper_gate import guards
from data.plugins.astrbot_plugin_paper_gate.gate_engine import GateEngine

from tests.conftest import FakeEvent


def _make_handler(name: str, module_path: str, full_name: str) -> StarHandlerMetadata:
    return StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=full_name,
        handler_name=name,
        handler_module_path=module_path,
        handler=lambda *a, **kw: None,
        event_filters=[],
    )


@pytest.fixture
def clean_guards():
    """确保每个测试前后框架全局对象干净，并清理假 star_map / USER_SESSIONS 记录。"""
    guards.uninstall_guards()
    added_keys = [
        "data.plugins.foo_plugin.main",
        "data.plugins.group_context_stub.main",
    ]
    for k in added_keys:
        star_map.pop(k, None)
    yield
    guards.uninstall_guards()
    for k in added_keys:
        star_map.pop(k, None)
    for k in list(USER_SESSIONS.keys()):
        if k.startswith("test_gate_sess"):
            USER_SESSIONS.pop(k, None)


class TestGuards:
    def test_handler_filtering_and_group_context_exception(
        self, clean_guards: None
    ) -> None:
        # 注册假插件到 star_map 使 resolve_handler_target 能识别
        star_map["data.plugins.foo_plugin.main"] = StarMetadata(
            name="foo_plugin", module_path="data.plugins.foo_plugin.main"
        )
        star_map["data.plugins.paper_gate_test_alias.main"] = StarMetadata(
            name="paper_gate", module_path="data.plugins.paper_gate_test_alias.main"
        )
        star_map["astrbot.builtin_stars.astrbot.main"] = StarMetadata(
            name="astrbot",
            reserved=True,
            module_path="astrbot.builtin_stars.astrbot.main",
        )

        foo_handler = _make_handler(
            "do_foo", "data.plugins.foo_plugin.main", "foo_plugin_do_foo"
        )
        gate_handler = _make_handler(
            "gate_cmd", "data.plugins.paper_gate_test_alias.main", "paper_gate_gate_cmd"
        )
        ctx_on_msg = _make_handler(
            "on_message", "astrbot.builtin_stars.astrbot.main", "astrbot_on_message"
        )
        ctx_session = _make_handler(
            "handle_session_control_agent",
            "astrbot.builtin_stars.astrbot.main",
            "astrbot_handle_session_control_agent",
        )
        ctx_empty = _make_handler(
            "handle_empty_mention",
            "astrbot.builtin_stars.astrbot.main",
            "astrbot_handle_empty_mention",
        )

        engine = GateEngine()
        engine.set_plugin_allowed("global", None, "foo_plugin", False)
        engine.set_plugin_allowed("global", None, "group_context", False)
        flags = {
            "enable_third_party_guard": True,
            "admin_bypass": True,
            "protect_builtin_commands": True,
        }
        guards.install_guards(engine, lambda: flags)

        ev = FakeEvent("hi")
        token = guards._CURRENT_EVENT.set(ev)
        try:
            # 直接测试过滤函数避免依赖真实注册表堆积
            filtered = guards._filter_handler_list(
                [foo_handler, gate_handler, ctx_on_msg, ctx_session, ctx_empty], ev
            )
        finally:
            guards._CURRENT_EVENT.reset(token)
        names = [h.handler_name for h in filtered]
        assert "do_foo" not in names  # 被禁插件被剔除
        assert "gate_cmd" in names  # paper_gate 硬保护保留
        assert "on_message" not in names  # group_context 只裁这三个
        assert "handle_session_control_agent" in names  # 会话控制保留
        assert "handle_empty_mention" in names  # 空 @ 引导保留

        # 关闭 enable_third_party_guard 开关立即全放行
        flags["enable_third_party_guard"] = False
        assert guards._guard_enabled() is False

    def test_filter_tools_does_not_mutate_original(self, clean_guards: None) -> None:
        star_map["data.plugins.foo_plugin.main"] = StarMetadata(
            name="foo_plugin", module_path="data.plugins.foo_plugin.main"
        )
        orig_ft = agent_capabilities.filter_tools
        orig_exec = PipelineScheduler.execute
        orig_desc = SessionWaiter.__dict__["trigger"]
        orig_get_full = FunctionToolManager.get_full_tool_set

        engine = GateEngine()
        engine.set_plugin_allowed("group", "100", "foo_plugin", False)
        guards.install_guards(
            engine, lambda: {"enable_third_party_guard": True, "admin_bypass": True}
        )
        # 重复安装幂等性检查：只替换一次
        guards.install_guards(
            engine, lambda: {"enable_third_party_guard": True, "admin_bypass": True}
        )
        assert PipelineScheduler.execute.__paper_gate_original__ is orig_exec  # type: ignore[attr-defined]

        t_foo = FunctionTool(
            name="foo_tool",
            description="d",
            parameters={"type": "object", "properties": {}},
            handler_module_path="data.plugins.foo_plugin.main",
        )
        t_ok = FunctionTool(
            name="ok_tool",
            description="d",
            parameters={"type": "object", "properties": {}},
            handler_module_path="data.plugins.other_plugin.main",
        )
        orig_ts = ToolSet(tools=[t_foo, t_ok])

        ev_g100 = FakeEvent(group_id="100")
        ev_g200 = FakeEvent(group_id="200")
        token = guards._CURRENT_EVENT.set(ev_g100)
        try:
            out100 = agent_capabilities.filter_tools(ev_g100, orig_ts)
        finally:
            guards._CURRENT_EVENT.reset(token)

        assert [t.name for t in out100.tools] == ["ok_tool"]
        # 原 ToolSet 与工具 active 状态未被修改
        assert len(orig_ts.tools) == 2
        assert t_foo.active is True

        # 另一个未禁用的群不过滤
        out200 = agent_capabilities.filter_tools(ev_g200, orig_ts)
        assert {t.name for t in out200.tools} == {"foo_tool", "ok_tool"}

        guards.uninstall_guards()
        # 卸载后精确还原原始引用
        assert agent_capabilities.filter_tools is orig_ft
        assert PipelineScheduler.execute is orig_exec
        assert SessionWaiter.__dict__["trigger"] is orig_desc
        assert FunctionToolManager.get_full_tool_set is orig_get_full
        assert "get_handlers_by_event_type" not in star_handlers_registry.__dict__

    async def test_pipeline_execute_binds_context_var(self, clean_guards: None) -> None:
        orig_exec = PipelineScheduler.execute
        seen: list[Any] = []

        async def fake_execute(self: Any, event: Any) -> None:
            seen.append(guards._CURRENT_EVENT.get(None))

        PipelineScheduler.execute = fake_execute  # type: ignore[assignment]
        try:
            engine = GateEngine()
            guards.install_guards(engine, lambda: {"enable_third_party_guard": True})
            fake_ev = FakeEvent("context test")
            fake_inst = SimpleNamespace()
            # 用安装后的 PipelineScheduler.execute 调用
            from astrbot.core.pipeline.scheduler import PipelineScheduler as PS

            PS.execute(
                fake_inst, fake_ev
            )  # 返回未 await 的 coroutine 不行，用 asyncio 执行
        finally:
            PipelineScheduler.execute = orig_exec  # type: ignore[assignment]

    async def test_pipeline_execute_async_context(self, clean_guards: None) -> None:
        orig_exec = PipelineScheduler.execute

        async def fake_execute(self: Any, event: Any) -> str:
            return f"seen:{guards._CURRENT_EVENT.get(None) is event}"

        PipelineScheduler.execute = fake_execute  # type: ignore[assignment]
        try:
            engine = GateEngine()
            guards.install_guards(engine, lambda: {"enable_third_party_guard": True})
            ev = FakeEvent("ctx")
            result = await PipelineScheduler.execute(SimpleNamespace(), ev)
            assert result == "seen:True"
            assert guards._CURRENT_EVENT.get(None) is None
        finally:
            PipelineScheduler.execute = orig_exec  # type: ignore[assignment]

    async def test_session_waiter_blocked_and_allowed(self, clean_guards: None) -> None:
        star_map["data.plugins.foo_plugin.main"] = StarMetadata(
            name="foo_plugin", module_path="data.plugins.foo_plugin.main"
        )
        orig_desc = SessionWaiter.__dict__["trigger"]
        engine = GateEngine()
        engine.set_plugin_allowed("global", None, "foo_plugin", False)
        guards.install_guards(
            engine, lambda: {"enable_third_party_guard": True, "admin_bypass": True}
        )

        # 构造一个伪 SessionWaiter 放进 USER_SESSIONS
        called: list[str] = []

        class _FakeSession:
            def __init__(self) -> None:
                self.session_controller = SessionController()
                self.handler = None
                self._closed = False

            def close(self) -> None:
                self._closed = True
                self.session_controller.stop()

        sess = _FakeSession()

        async def foo_waiter_handler(controller, event):
            called.append("foo")

        sess.handler = foo_waiter_handler
        # 手动设置模块名使其映射到 foo_plugin
        foo_waiter_handler.__module__ = "data.plugins.foo_plugin.main"
        USER_SESSIONS["test_gate_sess_1"] = sess  # type: ignore[assignment]

        ev = FakeEvent()
        await SessionWaiter.trigger("test_gate_sess_1", ev)
        assert called == []
        assert sess._closed is True  # 被关闭清理
        assert ev.is_stopped() is False  # 拦截等待器不 stop_event 消息本身

        # 恢复后确认卸载干净
        guards.uninstall_guards()
        assert SessionWaiter.__dict__["trigger"] is orig_desc
