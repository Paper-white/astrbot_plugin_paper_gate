"""附属模块 SDK 与 ModuleLoader 测试。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from astrbot.core.star.star_handler import star_handlers_registry
from data.plugins.astrbot_plugin_paper_gate.module_loader import ModuleLoader
from data.plugins.astrbot_plugin_paper_gate.sdk import (
    CONTINUE,
    STOP,
    ModuleContext,
    command,
    on_message,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def log() -> logging.Logger:
    return logging.getLogger("test_paper_gate_loader")


class TestSDKDecorators:
    def test_command_and_listener_only_tag_function(self) -> None:
        before = len(star_handlers_registry._handlers)

        @command("  MyCmd ", alias={"别名", ""}, desc="测试", admin_only=True)
        async def my_fn(ctx, event, args):
            return "ok"

        @on_message(priority=5, regex=r"hello.*")
        async def listen_fn(ctx, event):
            return None

        assert len(star_handlers_registry._handlers) == before
        assert my_fn._gate_command == {
            "name": "mycmd",
            "alias": {"别名"},
            "desc": "测试",
            "admin_only": True,
        }
        assert listen_fn._gate_listener["priority"] == 5
        assert listen_fn._gate_listener["regex"].search("hello world") is not None

    def test_command_empty_name_raises(self) -> None:
        with pytest.raises(ValueError):
            command("   ")

    def test_module_context_config_io(self, tmp_path: Path) -> None:
        ctx = ModuleContext(master=None, module_name="demo", data_dir=tmp_path / "m")
        assert ctx.data_dir.exists()
        assert ctx.load_config() == {}
        ctx.save_config({"k": "白纸"})
        assert ctx.load_config() == {"k": "白纸"}
        assert ctx.module_config == {"k": "白纸"}

    def test_constants(self) -> None:
        assert CONTINUE != STOP


class TestModuleLoader:
    async def test_load_builtin_echo_demo_and_registry_isolation(
        self, log: logging.Logger
    ) -> None:
        loader = ModuleLoader(
            PLUGIN_ROOT,
            star_instance=None,
            logger=log,
            data_base_dir=PLUGIN_ROOT / ".pytest_tmp" / "loader_data_echo",
        )
        try:
            await loader.load_all()
            assert "echo_demo" in loader.modules
            info = loader.list_modules_info()
            json.dumps(info)  # 必须可 JSON 序列化
            echo_info = next(item for item in info if item["name"] == "echo_demo")
            assert echo_info["commands"][0]["name"] == "gate_echo"
            assert "回声测试" in echo_info["commands"][0]["alias"]

            found = loader.find_command("gate_echo")
            assert found is not None
            found_alias = loader.find_command("回声测试")
            assert found_alias is not None
            assert found_alias[0].name == "echo_demo"

            assert loader.resolve_module_target("echo_demo") == "echo_demo"

            # 附属模块 handler 绝不进入框架全局注册表
            registered_names = {
                h.handler_full_name for h in star_handlers_registry._handlers
            }
            for cmd in loader.modules["echo_demo"].commands:
                assert cmd["handler"].__module__ not in {
                    getattr(star_handlers_registry, h, "") for h in registered_names
                }
            assert not any("echo_demo" in name for name in registered_names), (
                f"附属模块 handler 被错误注册进框架: {registered_names}"
            )
        finally:
            await loader.unload_all()

    async def test_hot_reload_and_lifecycle_hooks(
        self, tmp_path: Path, log: logging.Logger
    ) -> None:
        mod_dir = tmp_path / "mods"
        mod_dir.mkdir()
        data_dir = tmp_path / "data"
        code_v1 = (
            "from sdk import command\n"
            "META = {'name': 'hot_mod', 'version': '1.0'}\n"
            "async def on_load(ctx):\n"
            "    cfg = ctx.load_config()\n"
            "    cfg['events'] = cfg.get('events', []) + ['load']\n"
            "    ctx.save_config(cfg)\n"
            "async def on_unload(ctx):\n"
            "    cfg = ctx.load_config()\n"
            "    cfg['events'] = cfg.get('events', []) + ['unload']\n"
            "    ctx.save_config(cfg)\n"
            "@command('hi')\n"
            "async def hi(ctx, event, args):\n"
            "    return 'v1'\n"
        )
        (mod_dir / "hot_mod.py").write_text(code_v1, encoding="utf-8")

        # 将插件 sdk 暴露为顶级 sdk 以支持临时目录模块导入
        import sys

        from data.plugins.astrbot_plugin_paper_gate import sdk

        sys.modules["sdk"] = sdk
        loader = ModuleLoader(
            tmp_path,
            star_instance=None,
            logger=log,
            modules_dir=mod_dir,
            data_base_dir=data_dir,
            package_root="pg_tmp_test_pkg",
        )
        try:
            await loader.load_all()
            assert "hot_mod" in loader.modules
            loaded = loader.modules["hot_mod"]
            ctx = ModuleContext(None, "hot_mod", data_dir / "hot_mod")
            assert ctx.load_config().get("events") == ["load"]

            code_v2 = code_v1.replace("return 'v1'", "return 'v2'")
            (mod_dir / "hot_mod.py").write_text(code_v2, encoding="utf-8")
            ok = await loader.reload_module("hot_mod")
            assert ok == ["hot_mod"]
            found = loader.find_command("hi")
            assert found is not None
            # 验证代码确实重新执行：读取新 handler 直接调用
            result = await found[1]["handler"](ctx, None, [])
            assert result == "v2"
            # 旧 on_unload 与新 on_load 均按序执行
            assert ctx.load_config().get("events") == ["load", "unload", "load"]
            _ = loaded
        finally:
            await loader.unload_all()
            sys.modules.pop("sdk", None)

    async def test_broken_module_isolated_and_command_conflict(
        self, tmp_path: Path, log: logging.Logger
    ) -> None:
        mod_dir = tmp_path / "mods"
        mod_dir.mkdir()
        (mod_dir / "broken.py").write_text(
            "def bad(:\n  syntax error\n", encoding="utf-8"
        )
        (mod_dir / "bad_meta.py").write_text(
            "META = {'name': '非法名字!!'}\n", encoding="utf-8"
        )
        # a_first 与 b_second 声明同一个指令 dup_cmd，字典序 a_first 胜出
        (mod_dir / "a_first.py").write_text(
            "from sdk import command\n"
            "META = {'name': 'z_first_meta'}\n"  # META 名 z_first_meta 字典序靠后，测试按模块 META 排序
            "@command('dup_cmd')\n"
            "async def c1(ctx, event, args):\n"
            "    return 'A'\n",
            encoding="utf-8",
        )
        (mod_dir / "b_second.py").write_text(
            "from sdk import command\n"
            "META = {'name': 'a_second_meta'}\n"
            "@command('dup_cmd')\n"
            "async def c2(ctx, event, args):\n"
            "    return 'B'\n",
            encoding="utf-8",
        )

        import sys

        from data.plugins.astrbot_plugin_paper_gate import sdk

        sys.modules["sdk"] = sdk
        loader = ModuleLoader(
            tmp_path,
            star_instance=None,
            logger=log,
            modules_dir=mod_dir,
            data_base_dir=tmp_path / "data",
            package_root="pg_tmp_test_pkg2",
        )
        try:
            await loader.load_all()
            assert "broken" in loader.failed_modules
            assert "bad_meta" in loader.failed_modules
            assert "z_first_meta" in loader.modules
            assert "a_second_meta" in loader.modules

            hit = loader.find_command("dup_cmd")
            assert hit is not None
            # _rebuild_command_index 按模块 META 标准名字典序排序，a_second_meta 排在前面
            assert hit[0].name == "a_second_meta"
            assert loader.resolve_module_target("z_first_meta") == "z_first_meta"
        finally:
            await loader.unload_all()
            sys.modules.pop("sdk", None)
