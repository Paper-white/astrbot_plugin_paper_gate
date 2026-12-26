"""测试全局隔离与共享工具。

注意：本文件顶部在任何 astrbot 导入之前设置临时 ASTRBOT_ROOT，
防止导入 astrbot.core 时读写真实运行的 AstrBot 配置与数据库。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

# 必须在 import astrbot 之前设置临时数据根目录。
# 放在插件目录下的 .pytest_tmp/ 中：既在沙箱可写区内，又绝不触碰真实 AstrBot/data。
_PLUGIN_DIR = Path(__file__).resolve().parent.parent
_TMP_ROOT = _PLUGIN_DIR / ".pytest_tmp" / f"run_{os.getpid()}"
if _TMP_ROOT.exists():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ["ASTRBOT_ROOT"] = str(_TMP_ROOT)

# 确保 AstrBot 项目根目录在 sys.path 中
_ASTRBOT_ROOT = Path(__file__).resolve().parents[3]
if str(_ASTRBOT_ROOT) not in sys.path:
    sys.path.insert(0, str(_ASTRBOT_ROOT))


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    """测试结束后清理临时 ASTRBOT_ROOT 目录。"""
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)
    # 若外层 .pytest_tmp 已空则一并移除
    parent = _TMP_ROOT.parent
    if parent.exists() and not any(parent.iterdir()):
        parent.rmdir()


from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.message_type import MessageType


class FakeEvent:
    """轻量模拟 AstrMessageEvent，覆盖门禁、模块路由与大脑所需接口。"""

    def __init__(
        self,
        text: str = "",
        *,
        group_id: str = "123456",
        sender_id: str = "10001",
        umo: str | None = None,
        platform: str = "aiocqhttp",
        private: bool = False,
        admin: bool = False,
        is_at_or_wake_command: bool = False,
    ) -> None:
        self.message_str = text
        self.unified_msg_origin = (
            umo
            or f"{platform}:{'FriendMessage' if private else 'GroupMessage'}:{group_id or sender_id}"
        )
        self._group_id = "" if private else str(group_id)
        self._sender_id = str(sender_id)
        self._platform = platform
        self._private = private
        self.role = "admin" if admin else "member"
        self.is_at_or_wake_command = is_at_or_wake_command
        self.is_wake = is_at_or_wake_command
        self.call_llm = False
        self.plugins_name: list[str] | None = None
        self._stopped = False
        self._result: MessageEventResult | None = None
        self._extras: dict[str, Any] = {}
        self.sent_messages: list[Any] = []

        class _Sender:
            pass

        class _MessageObj:
            pass

        self.message_obj = _MessageObj()
        self.message_obj.group_id = self._group_id
        self.message_obj.message_id = "fake-msg-1"
        self.message_obj.message = []
        sender = _Sender()
        sender.user_id = self._sender_id
        sender.nickname = f"用户{self._sender_id}"
        self.message_obj.sender = sender

    def is_private_chat(self) -> bool:
        return self._private

    def get_message_type(self) -> MessageType:
        return (
            MessageType.FRIEND_MESSAGE if self._private else MessageType.GROUP_MESSAGE
        )

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return f"用户{self._sender_id}"

    def get_platform_name(self) -> str:
        return self._platform

    def get_self_id(self) -> str:
        return "999999"

    def is_admin(self) -> bool:
        return self.role == "admin"

    def should_call_llm(self, call_llm: bool) -> None:
        self.call_llm = call_llm

    def stop_event(self) -> None:
        self._stopped = True
        if self._result is None:
            self._result = MessageEventResult().stop_event()
        else:
            self._result.stop_event()

    def continue_event(self) -> None:
        self._stopped = False
        if self._result is None:
            self._result = MessageEventResult().continue_event()
        else:
            self._result.continue_event()

    def is_stopped(self) -> bool:
        if self._stopped:
            return True
        return bool(self._result and self._result.is_stopped())

    def plain_result(self, text: str) -> MessageEventResult:
        return MessageEventResult().message(text)

    def set_result(self, result: MessageEventResult) -> None:
        self._result = result
        if result.is_stopped():
            self._stopped = True

    def get_result(self) -> MessageEventResult | None:
        return self._result

    def clear_result(self) -> None:
        self._result = None

    def get_extra(self, key: str | None = None, default: Any = None) -> Any:
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value

    async def send(self, chain: Any) -> None:
        self.sent_messages.append(chain)
