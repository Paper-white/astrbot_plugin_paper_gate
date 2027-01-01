"""附属模块（modules/ 下的模块）开发 SDK。

附属模块不是独立的 AstrBot Star：
- 绝不向 star_handlers_registry 注册任何 handler；
- 装饰器只往函数对象上挂载元数据标记，由总控统一收集、裁决和分发。
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from astrbot.core.platform.astr_message_event import AstrMessageEvent

if TYPE_CHECKING:
    from astrbot.api.event import MessageEventResult

# 模块 handler 返回值控制常量
CONTINUE = "paper_gate_continue"  # 不消费事件，继续后续监听器或插件
STOP = "paper_gate_stop"  # 不发送额外回复，直接终止整条事件传播

_COMMAND_ATTR = "_gate_command"
_LISTENER_ATTR = "_gate_listener"


def _write_module_config(path: Path, data: dict[str, Any]) -> None:
    """SDK 和 Web 共用同目录的独占临时文件，关闭后再替换以兼容 Windows。"""
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    _replace_config(path, text.encode("utf-8"))


def _replace_config(path: Path, content: bytes) -> None:
    """原子写入或还原原始文件，避免回滚改变旧配置的格式。"""
    tmp = NamedTemporaryFile(mode="wb", dir=path.parent, suffix=".tmp", delete=False)
    try:
        with tmp:
            tmp.write(content)
        os.replace(tmp.name, path)
    except Exception:
        Path(tmp.name).unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class MarkdownResult:
    """显式单图请求；未指定纯文本退路时原样发送 text。"""

    text: str
    fallback: str | None = None


class ModuleContext:
    """总控传给附属模块 handler 或生命周期钩子的上下文对象。

    Attributes:
        master: 总控 PaperGate 实例引用（也可为测试中的宿主替身对象）。
        module_name: 当前模块的标准名称（META["name"] 小写）。
        data_dir: 该模块专属的持久化数据目录（已自动创建）。
        brain: 总控大脑服务门面引用（BrainService；供模块读取统一记忆或触发大脑回合）。
    """

    def __init__(
        self,
        master: Any,
        module_name: str,
        data_dir: Path | str,
        brain: Any = None,
        *,
        render_flags: dict[str, bool] | None = None,
    ) -> None:
        self.master = master
        self.module_name = module_name
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.brain = brain
        self._render_flags = render_flags if render_flags is not None else {}

    @property
    def render_markdown_enabled(self) -> bool:
        """同一加载器的各次指令共享开关，未配置或读取失败时只发送原文。"""
        if self.module_name not in self._render_flags:
            try:
                enabled = self.load_config().get("render_markdown") is True
            except (OSError, ValueError):
                logging.getLogger(__name__).exception(
                    "读取模块 %s 渲染开关失败", self.module_name
                )
                return False
            self._render_flags[self.module_name] = enabled
        return self._render_flags[self.module_name]

    def command_result(
        self,
        event: AstrMessageEvent,
        text: str,
        *,
        title: str = "",
        markdown: str | None = None,
    ) -> MessageEventResult | MarkdownResult:
        """按本模块开关构造固定指令回复，格式化或绘图失败时保留原文。"""
        if self.render_markdown_enabled:
            try:
                if not markdown:
                    from .command_format import format_command_markdown

                    markdown = format_command_markdown(text, title=title)
                return MarkdownResult(markdown, fallback=text)
            except Exception:
                logging.getLogger(__name__).exception(
                    "模块 %s 指令格式化失败", self.module_name
                )
        return event.plain_result(text)

    def markdown(self, text: str, *, fallback: str | None = None) -> MarkdownResult:
        """保留原文，由总控按本模块 render_markdown 开关决定是否渲染。"""
        return MarkdownResult(text, fallback)

    @property
    def _config_path(self) -> Path:
        path = self.data_dir / "module_config.json"
        if path.is_symlink() or path.is_junction():
            raise ValueError("拒绝访问链接配置文件")
        return path

    def _config_snapshot(self) -> tuple[bytes | None, dict[str, Any]]:
        """面板读改写不能将损坏或不可读的文件误判为空配置。"""
        try:
            raw = self._config_path.read_bytes()
        except FileNotFoundError:
            return None, {}
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            json.dumps(data, allow_nan=False)
        except ValueError as exc:
            raise ValueError("模块配置文件损坏，请先修复") from exc
        return raw, data

    def _restore_config(self, raw: bytes | None) -> None:
        """恢复事务前的配置，包括首次保存前文件不存在的状态。"""
        if raw is None:
            self._config_path.unlink(missing_ok=True)
        else:
            _replace_config(self._config_path, raw)

    def load_config(self) -> dict[str, Any]:
        """读取模块配置文件（module_config.json），不存在或损坏时返回空 dict。

        Returns:
            模块配置的 dict。
        """
        path = self._config_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            logger_obj = getattr(self.master, "logger", None)
            if logger_obj is not None:
                logger_obj.warning(
                    "读取附属模块 %s 配置失败: %s", self.module_name, exc
                )
            return {}

    def save_config(self, data: dict[str, Any]) -> None:
        """将模块配置以 UTF-8 JSON 原子写入 module_config.json。

        Args:
            data: 要保存的配置字典。

        Raises:
            ValueError: data 不是 dict。
        """
        if not isinstance(data, dict):
            raise ValueError("模块配置必须是 dict 类型")
        _write_module_config(self._config_path, data)
        self._render_flags[self.module_name] = data.get("render_markdown") is True

    @property
    def module_config(self) -> dict[str, Any]:
        """兼容属性：等价于调用一次 load_config()。"""
        return self.load_config()


def command(
    name: str,
    alias: set[str] | list[str] | tuple[str, ...] | None = None,
    desc: str = "",
    admin_only: bool = False,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """声明附属模块指令的装饰器（仅打标记，不做任何全局注册）。

    Args:
        name: 指令名（大小写不敏感）。
        alias: 可选的指令别名集合。
        desc: 指令功能说明。
        admin_only: 是否仅限框架管理员使用。
    """
    cmd_name = str(name).strip().lower()
    if not cmd_name:
        raise ValueError("附属模块指令名不能为空")

    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        aliases = {
            str(a).strip().lower()
            for a in (alias or ())
            if str(a).strip() and str(a).strip().lower() != cmd_name
        }
        setattr(
            func,
            _COMMAND_ATTR,
            {
                "name": cmd_name,
                "alias": aliases,
                "desc": str(desc or ""),
                "admin_only": bool(admin_only),
            },
        )
        return func

    return decorator


def on_message(
    priority: int = 0,
    regex: str | None = None,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """声明附属模块被动消息监听器的装饰器（仅打标记）。

    Args:
        priority: 优先级，数值越大越先执行。
        regex: 可选的正则表达式，匹配消息文本（re.search）后才触发该监听器。
    """
    compiled = re.compile(regex) if regex else None

    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        setattr(
            func,
            _LISTENER_ATTR,
            {
                "priority": int(priority),
                "regex": compiled,
                "regex_raw": regex,
            },
        )
        return func

    return decorator


__all__ = [
    "CONTINUE",
    "STOP",
    "AstrMessageEvent",
    "MarkdownResult",
    "ModuleContext",
    "command",
    "on_message",
]
