"""Example attached module for testing Paper Gate rules and hot reload.

This file lives inside the master plugin package and is loaded ONLY by the
master module loader (never scanned by AstrBot's PluginManager).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from ...sdk import ModuleContext, command

META = {
    "name": "echo_demo",
    "display_name": "回声示例",
    "version": "1.0.0",
    "description": "演示门禁总控的启用/禁用与指令转发",
}


HELP = {
    "aliases": ["echo", "回声"],
    "summary": "回显消息，测试门禁和指令转发。",
    "usage": {
        "gate_echo": "/gate_echo 文本（或 /回声测试）—— 例如发送 /gate_echo 你好，收到 [gate_echo] 你好。",
    },
}


@command("gate_echo", alias={"回声测试"}, desc="回复收到的事件文本")
async def echo_cmd(
    ctx: ModuleContext, event: Any, args: list[str]
) -> AsyncGenerator[Any, None]:
    """回显参数或原始消息。"""
    text = " ".join(args) if args else event.message_str
    yield ctx.command_result(event, f"[gate_echo] {text}", title="回声测试")
