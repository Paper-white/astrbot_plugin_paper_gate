"""自研大脑 BrainService 与 MemoryStore / ToolBridge 测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from data.plugins.astrbot_plugin_paper_gate.brain import BrainService, MemoryStore
from data.plugins.astrbot_plugin_paper_gate.brain_api import (
    _set_brain_service,
    get_brain_service,
)
from data.plugins.astrbot_plugin_paper_gate.gate_engine import GateEngine

from tests.conftest import FakeEvent


class FakeEmbeddingProvider:
    """固定维度的伪 Embedding 模型（可区分特定关键词方向）。"""

    def __init__(self, dim: int = 8) -> None:
        self._dim = dim
        self.fail = False

    def get_dim(self) -> int:
        return self._dim

    async def get_embedding(self, text: str) -> list[float]:
        if self.fail:
            raise RuntimeError("embedding service down")
        return self._vec(text)

    async def get_embeddings(self, texts: list[str]) -> list[list[float]]:
        if self.fail:
            raise RuntimeError("embedding service down")
        return [self._vec(t) for t in texts]

    def _vec(self, text: str) -> list[float]:
        # 让包含“茶”或“茉莉”的向量靠近方向 A，“猫”靠近方向 B
        if "茉莉" in text or "茶" in text:
            base = [1.0, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        elif "猫" in text:
            base = [0.0, 0.0, 1.0, 0.1, 0.0, 0.0, 0.0, 0.0]
        else:
            base = [0.1, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        return (base * ((self._dim + 7) // 8))[: self._dim]


class FakeProvider:
    """模拟对话模型 Provider（仅用于非管道 chat / 摘要压缩）。"""

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def text_chat(self, **kwargs: Any):
        from astrbot.core.provider.entities import LLMResponse

        self.calls.append(kwargs)
        text = self.responses.pop(0) if self.responses else "默认回复"
        return LLMResponse(role="assistant", completion_text=text)


class FakeToolManager:
    def __init__(self, tools: list[Any]) -> None:
        self._tools = tools

    def get_registered_tools(self) -> list[Any]:
        return list(self._tools)


class FakeMaster:
    """轻量宿主替身，提供 BrainService / ToolBridge 需要的属性。"""

    def __init__(self, config: dict[str, Any], tools: list[Any] | None = None) -> None:
        self.config = config
        self.engine = GateEngine()
        self.logger = None
        self.brain: BrainService | None = None

        class _Ctx:
            pass

        ctx = _Ctx()
        ctx.get_llm_tool_manager = lambda: FakeToolManager(tools or [])
        ctx.provider_manager = type("PM", (), {"embedding_provider_insts": []})()
        self.context = ctx

    def _guard_flags(self) -> dict[str, Any]:
        return {"admin_bypass": True, "protect_builtin_commands": True}


def _default_cfg(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "brain": {
            "enable": True,
            "chat_provider_id": "",
            "system_prompt": "你是白纸姐姐专属助手",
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
    for group, kv in overrides.items():
        cfg[group].update(kv)
    return cfg


class TestMemoryStore:
    async def test_short_term_isolation_and_persistence(self, tmp_path: Path) -> None:
        store = MemoryStore(tmp_path / "mem", lambda: {}, lambda: _no_embedding())
        await store.append_turn("umo:A", "你好A", "我是A的助手")
        await store.append_turn("umo:B", "你好B", "我是B的助手")

        assert len(store.get_short_entry("umo:A")["messages"]) == 2
        ctx_a = store.get_short_contexts("umo:A")
        assert ctx_a[0]["content"] == "你好A"

        # 重新实例化验证落盘恢复
        store2 = MemoryStore(tmp_path / "mem", lambda: {}, lambda: _no_embedding())
        assert store2.get_short_entry("umo:A")["messages"][0]["content"] == "你好A"
        assert await store2.clear_short("umo:A") is True
        assert store2.get_short_entry("umo:A")["messages"] == []

    async def test_summary_compression(self, tmp_path: Path) -> None:
        cfg = {"enable_memory": True, "short_term_turns": 2, "summary_trigger_turns": 4}
        store = MemoryStore(tmp_path / "m", lambda: cfg, lambda: _no_embedding())
        for i in range(10):
            await store.append_turn("u", f"问题{i}", f"回答{i}")

        async def fake_chat(prompt: str, system_prompt: str) -> str:
            assert "问题0" in prompt
            return "早期讨论过的背景摘要"

        compressed = await store.compress_if_needed("u", fake_chat)
        assert compressed is True
        entry = store.get_short_entry("u")
        assert entry["summary"] == "早期讨论过的背景摘要"
        assert len(entry["messages"]) == 4
        # 摘要作为成对 user/assistant 前缀出现
        ctxs = store.get_short_contexts("u")
        assert ctxs[0]["role"] == "user"
        assert "背景摘要" in ctxs[0]["content"]
        assert ctxs[1]["role"] == "assistant"

    async def test_long_term_vector_recall_and_reload(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 用中文目录名验证 bytes 序列化不受非 ASCII 路径影响
        mem_dir = tmp_path / "中文目录测试" / "brain_memory"
        emb = FakeEmbeddingProvider(dim=8)

        async def _resolve_emb() -> FakeEmbeddingProvider:
            return emb

        store = MemoryStore(mem_dir, lambda: {"enable_long_term": True}, _resolve_emb)
        await store.add(
            "我喜欢喝茉莉花茶", scope_key="global", source_name="白纸", importance=3
        )
        await store.add(
            "家里养了一只橘猫", scope_key="global", source_name="白纸", importance=2
        )

        # 重建实例从磁盘恢复 FAISS bytes 索引与 JSON 元数据
        store2 = MemoryStore(mem_dir, lambda: {"enable_long_term": True}, _resolve_emb)
        assert store2.stats()["vector_index_size"] == 2
        results = await store2.search("想喝点茉莉花茶", scope_key="all", top_k=2)
        assert len(results) == 2
        assert results[0]["text"] == "我喜欢喝茉莉花茶"

        # 删除其中一条后索引同步更新
        mid = results[0]["id"]
        assert await store2.delete(mid) is True
        assert store2.stats()["long_term_count"] == 1

    async def test_vector_fallback_and_empty_short_circuit(
        self, tmp_path: Path
    ) -> None:
        emb = FakeEmbeddingProvider()
        emb.fail = True

        async def _resolve_emb() -> FakeEmbeddingProvider:
            return emb

        store = MemoryStore(tmp_path / "m", lambda: {}, _resolve_emb)
        assert await store.search("茶", scope_key="all") == []  # 空库短路不抛错
        await store.add("用户喜欢茉莉茶", scope_key="all")
        res = await store.search("茉莉茶", scope_key="all", top_k=2)
        assert len(res) == 1 and "茉莉" in res[0]["text"]

    async def test_scope_isolation_and_platform_prefix(self, tmp_path: Path) -> None:
        store = MemoryStore(
            tmp_path / "m",
            lambda: {"shared_scope": "per_group"},
            lambda: _no_embedding(),
        )
        g1_u1 = FakeEvent(group_id="100", sender_id="1", platform="aiocqhttp")
        g1_u2 = FakeEvent(group_id="100", sender_id="2", platform="aiocqhttp")
        g2_u1 = FakeEvent(group_id="200", sender_id="1", platform="aiocqhttp")
        tg_g = FakeEvent(group_id="100", sender_id="1", platform="telegram")

        assert store.scope_key_for(g1_u1) == "group:aiocqhttp:100"
        assert store.scope_key_for(g1_u2) == "group:aiocqhttp:100"  # 同群共享
        assert store.scope_key_for(tg_g) == "group:telegram:100"  # 不同平台不串
        assert store.scope_key_for(g2_u1) == "group:aiocqhttp:200"

        await store.add("群100小秘密", event=g1_u1, source_name="成员1")
        await store.add("全局公告", scope_key="global")
        same_group_res = await store.search("小秘密", event=g1_u2, top_k=5)
        # 群作用域可见范围 = 本群记忆 + global 全局记忆，群 100 的小秘密在列
        assert any(m["text"] == "群100小秘密" for m in same_group_res)
        tg_res = await store.search("小秘密", event=tg_g, top_k=5)
        # 隔离边界：属于 group:aiocqhttp:100 的记忆绝不出现在 telegram 会话召回中
        assert all(m["scope_key"] != "group:aiocqhttp:100" for m in tg_res)
        # 群 200 的成员也看不到群 100 的小秘密
        g2_res = await store.search("小秘密", event=g2_u1, top_k=5)
        assert all(m["scope_key"] != "group:aiocqhttp:100" for m in g2_res)
        global_res = await store.search("公告", event=tg_g, top_k=5)
        assert len(global_res) == 1


async def _no_embedding() -> None:
    return None


class TestBrainServiceAndTools:
    async def test_build_request_and_hook_injection_and_finalize(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "data.plugins.astrbot_plugin_paper_gate.brain.service.BrainService._resolve_plugin_root",
            lambda self: tmp_path / "empty_plugin_root",
        )
        master = FakeMaster(_default_cfg())
        brain = BrainService(master, data_dir=tmp_path / "brain")
        master.brain = brain
        await brain.memory.add(
            "用户喜欢茉莉花茶", scope_key="global", source_name="白纸"
        )

        ev = FakeEvent("推荐点喝的", group_id="555", sender_id="777")
        req = brain.build_request(ev, extra_system_prompt="附加规则")

        assert req.conversation is None
        assert "白纸姐姐专属助手" in req.system_prompt
        assert "身份与输出保护规则" in req.system_prompt
        assert "附加规则" in req.system_prompt
        assert req.contexts == []
        assert ev.get_extra("enable_streaming") is False
        assert req.func_tool is not None
        assert req.func_tool.get_tool("paper_gate_save_memory") is not None
        assert req.func_tool.get_tool("paper_gate_search_memory") is not None

        # on_llm_request 注入 mark_as_temp 片段
        from astrbot.core.provider.entities import ProviderRequest

        req2 = ProviderRequest(prompt="推荐点喝的", extra_user_content_parts=[])
        await brain.on_llm_request(ev, req2)
        assert len(req2.extra_user_content_parts) == 1
        part = req2.extra_user_content_parts[0]
        assert getattr(part, "_no_save", False) is True
        assert "茉莉花茶" in part.text
        assert "白纸" in part.text

        # 非大脑回合（未打标记的事件）不注入
        other_ev = FakeEvent("普通消息")
        other_req = ProviderRequest(prompt="普通消息", extra_user_content_parts=[])
        await brain.on_llm_request(other_ev, other_req)
        assert other_req.extra_user_content_parts == []

        # on_llm_response 跳过工具中间轮，只记录最终回复
        from astrbot.core.provider.entities import LLMResponse

        brain.on_llm_response(
            ev,
            LLMResponse(
                role="assistant",
                tools_call_name=["t"],
                tools_call_ids=["1"],
                tools_call_args=[{}],
                completion_text="工具中",
            ),
        )
        brain.on_llm_response(
            ev, LLMResponse(role="assistant", completion_text="来杯茉莉花茶吧")
        )
        saved = await brain.finalize_turn(ev)
        assert saved == "来杯茉莉花茶吧"
        hist = brain.memory.get_short_entry(ev.unified_msg_origin)["messages"]
        assert len(hist) == 2
        assert hist[0]["content"] == "推荐点喝的"
        assert hist[1]["content"] == "来杯茉莉花茶吧"

        # 静默标记不写入历史
        _ = brain.build_request(ev)
        brain.on_llm_response(
            ev, LLMResponse(role="assistant", completion_text="[不回]")
        )
        silent_out = await brain.finalize_turn(ev)
        assert silent_out == ""
        assert len(brain.memory.get_short_entry(ev.unified_msg_origin)["messages"]) == 2

    async def test_max_inject_chars_limit(self, tmp_path: Path) -> None:
        cfg = _default_cfg(memory={"max_inject_chars": 150})
        master = FakeMaster(cfg)
        brain = BrainService(master, data_dir=tmp_path / "b")
        master.brain = brain
        for i in range(8):
            await brain.memory.add(f"很长的记忆内容第{i}号" * 5, scope_key="global")
        ev = FakeEvent("查记忆")
        req = brain.build_request(ev)
        await brain.on_llm_request(ev, req)
        total_chars = sum(len(p.text) for p in req.extra_user_content_parts)
        assert 0 < total_chars <= 180  # 内容受 150 字符硬顶约束（加上极小缓冲）
        _ = await brain.finalize_turn(ev, "ok")

    async def test_tool_bridge_filters_banned_plugin_tools(
        self, tmp_path: Path
    ) -> None:
        from astrbot.core.agent.tool import FunctionTool

        t_good = FunctionTool(
            name="good_tool",
            description="good",
            parameters={"type": "object", "properties": {}},
            handler_module_path="data.plugins.good_plugin.main",
        )
        t_bad = FunctionTool(
            name="bad_tool",
            description="bad",
            parameters={"type": "object", "properties": {}},
            handler_module_path="data.plugins.bad_plugin.main",
        )
        master = FakeMaster(_default_cfg(), tools=[t_good, t_bad])
        brain = BrainService(master, data_dir=tmp_path / "b")
        master.brain = brain
        master.engine.set_plugin_allowed("global", None, "bad_plugin", False)
        ev = FakeEvent()
        tools = brain.tools.collect_allowed_tools(ev)
        assert tools.get_tool("good_tool") is not None
        assert tools.get_tool("bad_tool") is None
        assert tools.get_tool("paper_gate_save_memory") is not None
        # 确认未修改传入工具的原 active 属性
        assert t_bad.active is True

    async def test_brain_api_service_locator(self, tmp_path: Path) -> None:
        master = FakeMaster(_default_cfg())
        brain = BrainService(master, data_dir=tmp_path / "b")
        _set_brain_service(brain)
        try:
            assert get_brain_service() is brain
        finally:
            _set_brain_service(None)
        assert get_brain_service() is None

    async def test_memory_tools_call_roundtrip(self, tmp_path: Path) -> None:
        master = FakeMaster(_default_cfg())
        brain = BrainService(master, data_dir=tmp_path / "b")
        master.brain = brain
        ev = FakeEvent()
        tools = brain.tools.collect_allowed_tools(ev)
        save_tool = tools.get_tool("paper_gate_save_memory")
        assert save_tool is not None
        out = await save_tool.call(None, content="喜欢草莓蛋糕", importance=3)
        assert "草莓蛋糕" in out
        search_tool = tools.get_tool("paper_gate_search_memory")
        assert search_tool is not None
        found = await search_tool.call(None, query="草莓蛋糕")
        assert "草莓蛋糕" in found

    async def test_wrap_plugin_commands_and_auto_reflect(self, tmp_path: Path) -> None:
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.star import StarMetadata, star_map
        from astrbot.core.star.star_handler import (
            EventType,
            StarHandlerMetadata,
            star_handlers_registry,
        )

        mp = "data.plugins.dummy_cmd_plugin.main"
        star_map[mp] = StarMetadata(name="dummy_cmd_plugin", module_path=mp)
        called: list[str] = []

        async def _cmd_handler(event, city: str = "北京"):
            called.append(city)
            return event.plain_result(f"{city}今天晴")

        cf = CommandFilter("weather")
        cf.handler_params = {"city": "北京"}
        md = StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="dummy_cmd_plugin_weather",
            handler_name="weather",
            handler_module_path=mp,
            handler=_cmd_handler,
            event_filters=[cf],
            desc="查询天气",
        )
        star_handlers_registry.append(md)
        cfg = _default_cfg(brain={"wrap_plugin_commands": True})
        master = FakeMaster(cfg, tools=[])
        brain = BrainService(master, data_dir=tmp_path / "b")
        master.brain = brain
        try:
            ev = FakeEvent("hi")
            tools = brain.tools.collect_allowed_tools(ev)
            wrapped_names = [
                t.name for t in tools.tools if t.name.startswith("cmd_dummy")
            ]
            assert len(wrapped_names) >= 1
            wt = tools.get_tool(wrapped_names[0])
            # 从 guards ContextVar 提供事件上下文并执行工具
            from data.plugins.astrbot_plugin_paper_gate import guards

            token = guards._CURRENT_EVENT.set(ev)
            try:
                out = await wt.call(None, args="上海")
            finally:
                guards._CURRENT_EVENT.reset(token)
            assert "上海" in out and "晴" in out
            assert called == ["上海"]
        finally:
            star_handlers_registry.remove(md)
            star_map.pop(mp, None)

        # auto_reflect 测试：设为 True 后满 6 轮触发后台反思（用假 chat 返回 JSON）
        cfg2 = _default_cfg(memory={"auto_reflect": True})
        master2 = FakeMaster(cfg2)
        brain2 = BrainService(master2, data_dir=tmp_path / "b2")
        master2.brain = brain2
        fake_p = FakeProvider(['[{"text": "用户喜欢夜跑"}]'])
        brain2.resolve_chat_provider = lambda event=None, umo=None: _async_val(fake_p)
        await brain2.memory.append_turn("u1", "我每天晚上去跑步", "真健康")
        for _ in range(6):
            t_id = _make_fake_pending(brain2, "u1")
            ev2 = FakeEvent("我每天晚上去跑步")
            ev2.set_extra("_paper_gate_brain_turn", t_id)
            brain2._pending_turns[t_id]["last_text"] = "坚持夜跑很棒"
            await brain2.finalize_turn(ev2)
        await asyncio.sleep(0.1)
        texts = [m["text"] for m in brain2.memory.list_memories()]
        assert any("夜跑" in t for t in texts)
        await brain2.close()

    async def test_external_persona_file_override_and_traversal_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from data.plugins.astrbot_plugin_paper_gate.brain import service as svc_mod

        # 构造一个假的插件根目录，里面有 persona/persona.md
        fake_plugin_root = tmp_path / "fake_plugin"
        persona_dir = fake_plugin_root / "persona"
        persona_dir.mkdir(parents=True)
        pf = persona_dir / "persona.md"
        pf.write_text(
            "# 人设卡\n你是独一无二的星灵「小白纸」，热爱星空。", encoding="utf-8"
        )

        monkeypatch.setattr(
            BrainService, "_resolve_plugin_root", lambda self: fake_plugin_root
        )

        cfg = _default_cfg()
        cfg["brain"]["persona_file"] = "persona/persona.md"
        master = FakeMaster(cfg)
        brain = BrainService(master, data_dir=tmp_path / "b")
        prompt1 = brain.system_prompt()
        assert "独一无二的星灵「小白纸」" in prompt1
        assert "身份与输出保护规则" in prompt1

        # 修改文件后按 mtime 自动重读（无需重启插件）
        pf.write_text("# 人设卡 v2\n你是咕咕，喜欢数云朵。", encoding="utf-8")
        # 手动推进 mtime 避免同秒精度问题
        import os

        st = pf.stat()
        os.utime(pf, (st.st_atime + 10, st.st_mtime + 10))
        prompt2 = brain.system_prompt()
        assert "你是咕咕，喜欢数云朵" in prompt2

        # 路径穿越防护：../outside.txt 不允许读取
        outside = tmp_path / "outside.txt"
        outside.write_text("SHOULD_NOT_READ", encoding="utf-8")
        cfg["brain"]["persona_file"] = "../outside.txt"
        prompt3 = brain.system_prompt()
        assert "SHOULD_NOT_READ" not in prompt3
        _ = svc_mod  # 保持模块引用

    async def test_master_and_stranger_speaker_tags(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "data.plugins.astrbot_plugin_paper_gate.brain.service.BrainService._resolve_plugin_root",
            lambda self: tmp_path / "empty_plugin_root",
        )
        master = FakeMaster(_default_cfg())
        brain = BrainService(master, data_dir=tmp_path / "b")
        # 姐姐本人的 TG ID
        ev_master = FakeEvent(
            "咕咕，姐姐累了",
            group_id="1000000002",
            sender_id="1000000002",
            private=True,
            platform="telegram",
        )
        req1 = brain.build_request(ev_master)
        assert "白纸姐姐本人" in req1.prompt
        await brain.finalize_turn(ev_master, "姐姐我在，先靠一会儿。")
        # 陌生人 ID
        ev_stranger = FakeEvent(
            "咕咕！在吗",
            group_id="999888",
            sender_id="999888",
            private=True,
            platform="telegram",
        )
        req2 = brain.build_request(ev_stranger)
        assert "白纸姐姐本人" not in req2.prompt
        await brain.finalize_turn(ev_stranger, "在的。")


async def _async_val(v: Any) -> Any:
    return v


def _make_fake_pending(brain: BrainService, umo: str) -> str:
    import uuid

    tid = uuid.uuid4().hex
    brain._pending_turns[tid] = {
        "umo": umo,
        "user_prompt": "跑步",
        "last_text": "",
        "created_at": 0.0,
    }
    return tid
