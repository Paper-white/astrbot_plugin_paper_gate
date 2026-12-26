"""供外部自研独立 Star 插件获取 Paper Gate 大脑服务的公开入口。

当 Paper Gate 已加载并初始化完成后，其他插件可通过：
    from data.plugins.astrbot_plugin_paper_gate.brain_api import get_brain_service
    brain = get_brain_service()
若 brain 不为 None，可调用 brain.memory 检索/写入统一长期记忆，或
brain.build_request(event, prompt=...) 在自己的 handler 中 yield 发起受控大脑回合。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .brain import BrainService

_SERVICE: BrainService | None = None


def _set_brain_service(service: BrainService | None) -> None:
    """由 PaperGate 生命周期内部调用，注册或注销当前大脑服务实例。"""
    global _SERVICE
    _SERVICE = service


def get_brain_service() -> BrainService | None:
    """获取当前运行中的 Paper Gate 大脑服务门面。

    Returns:
        已初始化的大脑服务实例；若 Paper Gate 未加载或已卸载则返回 None（不抛异常）。
    """
    return _SERVICE
