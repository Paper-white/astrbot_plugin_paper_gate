"""读空气附属模块（modules/air_reader.py）测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from data.plugins.astrbot_plugin_paper_gate.modules import air_reader

from tests.conftest import FakeEvent
from tests.test_main_router import _cfg


class _FakeMaster:
    def __init__(self) -> None:
        self.air_wakeup_queue: dict[str, list[Any]] = {}
        self.chat_results: list[str] = ["SKIP"]
        self.chat_calls: list[str] = []

        from data.plugins.astrbot_plugin_paper_gate.gate_engine import GateEngine

        self.engine = GateEngine()

        class _BrainStub:
            def __init__(self, outer: _FakeMaster) -> None:
                self.outer = outer
                self.is_enabled = lambda: True

            async def chat(self, event: Any, prompt: str, **kw: Any) -> str:
                self.outer.chat_calls.append(prompt)
                if not self.outer.chat_results:
                    return "SKIP"
                return self.outer.chat_results.pop(0)

        self.brain = _BrainStub(self)
        self.logger = type(
            "L",
            (),
            {
                "info": lambda *a: None,
                "warning": lambda *a: None,
                "error": lambda *a: None,
            },
        )()


class TestAirReader:
    async def test_default_not_speaking_and_self_message_ignored(
        self, tmp_path: Path
    ) -> None:
        master = _FakeMaster()
        ctx = type(
            "Ctx",
            (),
            {
                "master": master,
                "load_config": lambda self: {},
                "save_config": lambda self, d: None,
            },
        )()
        await air_reader.on_load(ctx)
        try:
            rt = air_reader.get_runtime()
            assert rt is not None
            # 默认 allowed_groups 为空：记录缓冲但不调度主动判定
            ev = FakeEvent("大家早上好呀", group_id="111", sender_id="222")
            ev.unified_msg_origin = "aiocqhttp:GroupMessage:111"
            await air_reader.on_group_message(ctx, ev)
            await asyncio.sleep(0.05)
            assert master.chat_calls == []  # 默认绝不在任何群主动调判定插话
            assert len(rt.group_state("111").records) == 1

            # 机器人自己的消息不记录
            self_ev = FakeEvent("我自己说的话", group_id="111", sender_id="999999")
            self_ev.unified_msg_origin = "aiocqhttp:GroupMessage:111"
            await air_reader.on_group_message(ctx, self_ev)
            assert len(rt.group_state("111").records) == 1
        finally:
            await air_reader.on_unload(ctx)

    async def test_pacing_gates(self, tmp_path: Path) -> None:
        master = _FakeMaster()
        rt = air_reader.AirReaderRuntime(master, master.logger)
        st = rt.group_state("222")
        now = 100000.0
        ok, _ = rt.check_pacing_gate("222", now)
        assert ok is True

        st.last_bot_ts = now - 10  # 10 秒前刚发言，间隔不足
        ok2, reason = rt.check_pacing_gate("222", now)
        assert ok2 is False and "间隔" in reason

        st.last_bot_ts = now - 120  # 间隔够，但每小时配额满
        for i in range(int(rt.config["max_replies_per_hour"])):
            st.reply_ts_window.append(now - 60)
        ok3, reason3 = rt.check_pacing_gate("222", now)
        assert ok3 is False and "上限" in reason3

    async def test_debounce_judge_skip_vs_reply_queue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 捕获合成事件投递，不依赖真实平台 adapter
        created_calls: list[dict[str, Any]] = []

        async def fake_create_message(**kwargs: Any) -> Any:
            class _ABM:
                pass

            o = _ABM()
            for k, v in kwargs.items():
                setattr(o, k, v)
            return o

        async def fake_create_event(
            abm: Any, platform: str = "aiocqhttp", is_wake: bool = True
        ) -> None:
            created_calls.append({"abm": abm, "platform": platform, "is_wake": is_wake})

        from astrbot.core.star.star_tools import StarTools

        monkeypatch.setattr(
            StarTools, "create_message", staticmethod(fake_create_message)
        )
        monkeypatch.setattr(StarTools, "create_event", staticmethod(fake_create_event))

        master = _FakeMaster()
        master.chat_results = ["SKIP", "REPLY"]
        rt = air_reader.AirReaderRuntime(master, master.logger)
        rt.config.update(
            {"allowed_groups": ["333"], "quiet_seconds": 0.2, "min_reply_interval": 0.1}
        )
        ev = FakeEvent("今天天气不错，不知道要干嘛", group_id="333", sender_id="888")
        ev.unified_msg_origin = "aiocqhttp:GroupMessage:333"

        # 第一次：判定返回 SKIP，不应投递合成事件
        rt.record_message(ev, "今天天气不错，不知道要干嘛")
        ok_skip = await rt.judge_and_maybe_reply("333")
        assert ok_skip is False
        assert created_calls == []

        # 补几条新消息后第二次：判定 REPLY，队列以真实 UMO 为 key 且成功投递合成事件
        rt.group_state("333").last_bot_ts = 0
        rt.record_message(ev, "有谁能推荐杯奶茶吗")
        ok_reply = await rt.judge_and_maybe_reply("333")
        assert ok_reply is True
        assert len(created_calls) == 1
        assert "aiocqhttp:GroupMessage:333" in master.air_wakeup_queue
        q = master.air_wakeup_queue["aiocqhttp:GroupMessage:333"]
        assert len(q) == 1 and "[不回]" in q[0][1]

        await rt.close()

    async def test_silent_reply_not_sent_and_bot_cooldown_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 测试 PaperGate 总路由消费合成唤醒队列回调与 [不回] 处理
        from tests.test_main_router import _TestableGate

        monkeypatch_dir = tmp_path / "air_gate_test"
        g = _TestableGate.__new__(_TestableGate)
        import logging

        g.logger = logging.getLogger("air_test")
        g.config = _cfg(brain_on=True)
        from data.plugins.astrbot_plugin_paper_gate.gate_engine import GateEngine

        g.engine = GateEngine()
        g._rule_lock = asyncio.Lock()
        g._kv_store = {}
        g.plugin_id = "paper-white/paper_gate"
        g.brain = air_reader  # 占位防止属性访问错误
        from data.plugins.astrbot_plugin_paper_gate.brain import BrainService

        g.brain = BrainService(g, data_dir=monkeypatch_dir / "b", logger=g.logger)
        g.air_wakeup_queue = {}
        g.loader = type(
            "L", (), {"find_command": staticmethod(lambda t: None), "modules": {}}
        )()

        umo = "aiocqhttp:GroupMessage:444"
        done_results: list[str] = []

        def _on_done(reply: str) -> None:
            done_results.append(reply)

        g.air_wakeup_queue[umo] = [("插话指令", "附加规则", _on_done)]

        # 手动驱动生成器：yield 模拟框架发送回复前我们先触发静默标记的 on_llm_response
        ev = FakeEvent("", group_id="444")
        ev.unified_msg_origin = umo
        ev.is_at_or_wake_command = True

        from astrbot.core.provider.entities import LLMResponse

        monkeypatch.setattr(
            "data.plugins.astrbot_plugin_paper_gate.brain.service.BrainService._resolve_plugin_root",
            lambda self: tmp_path / "empty_plugin_root",
        )
        gen = g.route_messages(ev)
        req = await anext(gen)
        assert req.prompt == "插话指令"
        assert "附加规则" in req.system_prompt
        # 模型决定只输出 [不回]
        g.brain.on_llm_response(
            ev, LLMResponse(role="assistant", completion_text="[不回]")
        )
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        assert done_results == [""]  # 回调收到空字符串（未发言）
        assert g.brain.is_silent_reply("[不回]") is True
