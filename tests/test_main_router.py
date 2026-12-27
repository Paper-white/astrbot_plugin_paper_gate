"""主入口 PaperGate 路由时序、/gate 子命令与权限测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_paper_gate.main import PaperGate
from data.plugins.astrbot_plugin_paper_gate.module_loader import ModuleLoader

from tests.conftest import FakeEvent


class _FakeContext:
    def __init__(self) -> None:
        self.registered_web_apis: list[Any] = []

    def register_web_api(
        self, route: str, handler: Any, methods: list[str], desc: str
    ) -> None:
        for i, item in enumerate(self.registered_web_apis):
            if item[0] == route and item[2] == methods:
                self.registered_web_apis[i] = (route, handler, methods, desc)
                return
        self.registered_web_apis.append((route, handler, methods, desc))

    def get_llm_tool_manager(self) -> Any:
        return type("TM", (), {"get_registered_tools": staticmethod(list)})()


class _TestableGate(PaperGate):
    """可单测的 PaperGate 子类：绕过原生 KV 并隔离记忆与模块数据目录。"""

    _test_data_dir: Path
    _kv_store: dict[str, Any] = {}

    def __init__(self, config: dict[str, Any]) -> None:
        self._kv_store = {}
        super().__init__(_FakeContext(), config=config)
        self.plugin_id = "paper-white/paper_gate"
        self.loader = ModuleLoader(
            Path(__file__).resolve().parent.parent,
            star_instance=self,
            logger=self.logger,
            data_base_dir=self._test_data_dir / "mods",
        )
        from data.plugins.astrbot_plugin_paper_gate.brain import BrainService

        self.brain = BrainService(
            self, data_dir=self._test_data_dir / "brain", logger=self.logger
        )
        self.web_api.gate = self

    async def get_kv_data(self, key: str, default: Any = None) -> Any:
        return self._kv_store.get(key, default)

    async def put_kv_data(self, key: str, value: Any) -> None:
        self._kv_store[key] = value


def _cfg(brain_on: bool = False) -> dict[str, Any]:
    return {
        "admin_bypass": True,
        "protect_builtin_commands": True,
        "block_llm_when_blocked": False,
        "enable_third_party_guard": True,
        "module_error_reply": False,
        "brain": {
            "enable": brain_on,
            "chat_provider_id": "",
            "system_prompt": "你是测试大脑人设",
            "max_context_chars": 8000,
            "turn_timeout": 10,
            "wrap_plugin_commands": False,
        },
        "memory": {
            "enable_memory": True,
            "short_term_turns": 20,
            "summary_trigger_turns": 40,
            "enable_long_term": True,
            "embedding_provider_id": "",
            "memory_top_k": 3,
            "max_inject_chars": 1200,
            "shared_scope": "per_group",
            "auto_reflect": False,
        },
    }


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _TestableGate:
    monkeypatch.setattr(_TestableGate, "_test_data_dir", tmp_path, raising=False)
    monkeypatch.setattr(
        "data.plugins.astrbot_plugin_paper_gate.brain.service.BrainService._resolve_plugin_root",
        lambda self: tmp_path / "empty_plugin_root",
    )
    g = _TestableGate(_cfg())
    yield g


async def _drain(agen: Any) -> tuple[list[Any], bool]:
    """迭代异步生成器，返回 (每次 yield 时 event.is_stopped() 的布尔快照列表, 最终是否停止)。"""
    snapshots: list[bool] = []
    async for item in agen:
        ev = (
            agen.ag_frame.f_locals.get("event")
            if getattr(agen, "ag_frame", None)
            else None
        )
        snapshots.append(bool(ev.is_stopped()) if ev is not None else False)
    return snapshots, False


async def _drain_ev(agen: Any, ev: FakeEvent) -> tuple[list[Any], list[bool]]:
    items: list[Any] = []
    stops: list[bool] = []
    async for item in agen:
        items.append(item)
        stops.append(ev.is_stopped())
    return items, stops


class TestCommands:
    async def test_non_admin_denied_for_modifying_commands(
        self, gate: _TestableGate
    ) -> None:
        ev = FakeEvent("gate deny foo", admin=False)
        items, stops = await _drain_ev(gate.cmd_deny(ev, "foo", ""), ev)
        assert len(items) == 1
        assert gate.engine.to_dict()["global_rule"]["plugins"] == []
        assert stops == [False]  # 先 yield 让消息发出
        assert ev.is_stopped() is True  # 最后停止

    async def test_numeric_id_parameters_do_not_crash(
        self, gate: _TestableGate
    ) -> None:
        # CommandFilter 可能把纯数字传成 int
        ev = FakeEvent("gate mode whitelist 123456", admin=True, group_id="999")
        items, _ = await _drain_ev(gate.cmd_mode(ev, "whitelist", 123456), ev)
        assert len(items) == 1
        doc = gate.engine.to_dict()
        assert "123456" in doc["group_rules"]
        assert doc["group_rules"]["123456"]["mode"] == "whitelist"
        assert gate._kv_store.get("gate_rules") == doc  # 已持久化

    async def test_deny_and_allow_plugin(self, gate: _TestableGate) -> None:
        admin_ev = FakeEvent(group_id="123", admin=True)
        normal_ev = FakeEvent(group_id="123", admin=False)
        _, _ = await _drain_ev(gate.cmd_deny(admin_ev, "my_plugin", ""), admin_ev)
        # 默认 admin_bypass=True 时管理员自己豁免，普通群员被禁
        assert gate.engine.is_plugin_allowed(normal_ev, "my_plugin") is False
        assert gate.engine.is_plugin_allowed(admin_ev, "my_plugin") is True
        _, _ = await _drain_ev(gate.cmd_allow(admin_ev, "my_plugin", ""), admin_ev)
        assert gate.engine.is_plugin_allowed(normal_ev, "my_plugin") is True

    async def test_sid_available_to_normal_user(self, gate: _TestableGate) -> None:
        ev = FakeEvent(sender_id="888", group_id="777", admin=False)
        items, _ = await _drain_ev(gate.cmd_sid(ev), ev)
        plain = items[0].get_plain_text()
        assert "888" in plain and "777" in plain


class TestRouterAndBrainTiming:
    async def test_gate_prefix_yields_nothing(self, gate: _TestableGate) -> None:
        for txt in ("gate", "gate list", "gate@MyBot list"):
            ev = FakeEvent(txt)
            items, _ = await _drain_ev(gate.route_messages(ev), ev)
            assert items == []
            assert ev.is_stopped() is False

    async def test_attached_command_args_are_strings_and_stop_after_yield(
        self, gate: _TestableGate
    ) -> None:
        await gate.loader.load_all()
        ev = FakeEvent("gate_echo hello 123", is_at_or_wake_command=True)
        items, stops = await _drain_ev(gate.route_messages(ev), ev)
        assert len(items) == 1
        assert "hello 123" in items[0].get_plain_text()
        assert stops == [False]
        assert ev.is_stopped() is True

    async def test_admin_only_module_rejected_for_normal_user(
        self, gate: _TestableGate, tmp_path: Path
    ) -> None:
        # 动态写一个 admin_only 模块并验证非管理员不能执行其函数
        mdir = tmp_path / "custom_mods"
        mdir.mkdir()
        (mdir / "sec.py").write_text(
            "META = {'name': 'sec_mod'}\n"
            "_gate_command_called = []\n"
            "from data.plugins.astrbot_plugin_paper_gate.sdk import command\n"
            "@command('sec_cmd', admin_only=True)\n"
            "async def h(ctx, event, args):\n"
            "    return 'secret'\n",
            encoding="utf-8",
        )
        loader = ModuleLoader(
            tmp_path,
            star_instance=gate,
            logger=gate.logger,
            modules_dir=mdir,
            data_base_dir=tmp_path / "data",
            package_root="pg_sec_pkg",
        )
        gate.loader = loader
        await loader.load_module("sec")
        ev = FakeEvent("sec_cmd", admin=False, is_at_or_wake_command=True)
        items, _ = await _drain_ev(gate.route_messages(ev), ev)
        assert "管理员" in items[0].get_plain_text()
        assert ev.is_stopped() is True
        await loader.unload_all()

    async def test_brain_takeover_yields_provider_request_and_saves_history(
        self, gate: _TestableGate
    ) -> None:
        from astrbot.core.provider.entities import LLMResponse

        gate.config["brain"]["enable"] = True
        ev = FakeEvent("你好大脑", is_at_or_wake_command=True)
        gen = gate.route_messages(ev)
        # 第一次 anext 到达 yield req 点，此时绝不能 stop_event
        req = await anext(gen)
        assert isinstance(req, ProviderRequest)
        assert req.conversation is None
        assert req.system_prompt.startswith("你是测试大脑人设")
        assert "身份与输出保护规则" in req.system_prompt
        assert ev.is_stopped() is False

        # 模拟框架在 yield 后执行 agent_sub_stage：调用钩子记录回复并通过 respond 发送
        gate.brain.on_llm_response(
            ev, LLMResponse(role="assistant", completion_text="你好呀！")
        )
        # 恢复生成器执行收尾逻辑（真实管道中总路由 yield 后立即返回恢复点）
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        # 最终回复已写入自研短期历史，事件被 stop 以阻止后续第三方抢答
        hist = gate.brain.memory.get_short_entry(ev.unified_msg_origin)["messages"]
        assert len(hist) == 2
        assert hist[1]["content"] == "你好呀！"
        assert ev.is_stopped() is True

    async def test_brain_not_triggered_for_banned_user_when_block_llm_enabled(
        self, gate: _TestableGate
    ) -> None:
        gate.config["brain"]["enable"] = True
        gate.config["block_llm_when_blocked"] = True
        gate.engine.set_user_blacklisted("666", None, True)
        ev = FakeEvent("你好", sender_id="666", is_at_or_wake_command=True)
        items, _ = await _drain_ev(gate.route_messages(ev), ev)
        assert items == []
        assert ev.is_stopped() is True
        assert ev.call_llm is True  # should_call_llm(True) 双保险

    def test_web_api_routes_registered(self, gate: _TestableGate) -> None:
        routes = [r[0] for r in gate.context.registered_web_apis]  # type: ignore[attr-defined]
        expected = {
            "/paper_gate/overview",
            "/paper_gate/rules",
            "/paper_gate/rules/update",
            "/paper_gate/modules/control",
            "/paper_gate/memory",
            "/paper_gate/memory/update",
        }
        assert expected.issubset(set(routes))
