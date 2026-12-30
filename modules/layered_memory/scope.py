"""仅从已通过门禁的当前消息解析分层记忆身份。"""

from __future__ import annotations

from dataclasses import dataclass

from astrbot.api.event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType

from ...sdk import ModuleContext

_INVALID = "无法确认当前会话身份。"
_DENIED = "当前消息不能操作记忆。"


@dataclass(frozen=True, slots=True)
class Scope:
    """当前事件的实例、本人、所在群和本群管理权限快照。"""

    platform: str
    user_id: str
    group_id: str = ""
    can_manage: bool = False


def _identifier(value: object) -> str:
    # 不修剪或折叠身份；冒号在门禁管理员名单里是平台前缀分隔符。
    if type(value) not in (str, int):
        raise ValueError(_INVALID)
    text = str(value)
    if (
        not text.isprintable()
        or " " in text
        or ":" in text
        or text.casefold() in {"", "0", "none", "null", "unknown", "undefined"}
    ):
        raise ValueError(_INVALID)
    return text


def resolve_scope(
    ctx: ModuleContext, event: AstrMessageEvent, *, air: bool = False
) -> Scope:
    """解析已放行的当前事件，不接受外部指定的目标或权限。

    Args:
        ctx: 当前模块上下文。
        event: 宿主投递的消息事件。
        air: 仅接受总控领取的读空气任务，核对原群且不授予管理权限。

    Returns:
        只属于本次消息的不可变作用域。

    Raises:
        ValueError: 标识缺失、格式错误或来源矛盾。
        PermissionError: 合成消息、自回或无法核验授权。
    """
    try:
        message = event.message_obj
        tokens = [
            getattr(source, "_paper_gate_air_wakeup", None)
            for source in (event, message)
        ]
        task = event.get_extra("_paper_gate_air_task")
        if not air and (task is not None or any(token is not None for token in tokens)):
            raise PermissionError(_DENIED)

        # MessageSession 的首段是实例 ID；隔离会话的末段可能含冒号，
        # 也不一定等于群号或发送者 ID，绝不能拿它代替真实身份。
        platform, kind, session = event.unified_msg_origin.split(":", 2)
        get_id = getattr(event, "get_platform_id", None)
        meta_id = getattr(getattr(event, "platform_meta", None), "id", None)
        for instance in (get_id() if get_id is not None else None, meta_id):
            if instance is not None and _identifier(instance) != platform:
                raise ValueError(_INVALID)
        platform = _identifier(platform)
        private = event.is_private_chat()
        if air and private:
            raise PermissionError(_DENIED)
        expected = MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
        if (
            type(private) is not bool
            or event.get_message_type() != expected
            or kind != expected.value
            or not session.strip()
            or not session.isprintable()
        ):
            raise ValueError(_INVALID)

        user_id = _identifier(event.get_sender_id())
        self_id = _identifier(event.get_self_id())
        if user_id == self_id:
            raise PermissionError(_DENIED)
        if user_id != _identifier(message.sender.user_id) or self_id != _identifier(
            getattr(message, "self_id", self_id)
        ):
            raise ValueError(_INVALID)
        group = event.get_group_id()
        if private:
            if group != "" or message.group_id != "":
                raise ValueError(_INVALID)
            return Scope(platform, user_id)
        group_id = _identifier(group)
        if group_id != _identifier(message.group_id):
            raise ValueError(_INVALID)
        if air:
            if (
                task is None
                or task.token is None
                or not any(token is task.token for token in tokens)
                or any(
                    token is not None and token is not task.token for token in tokens
                )
                or task.umo != event.unified_msg_origin
                or _identifier(task.group_id) != group_id
                or getattr(task, "cancelled", False)
            ):
                raise PermissionError(_DENIED)
            return Scope(platform, user_id, group_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(_INVALID) from exc

    try:
        can_manage = (
            event.is_admin() is True
            or ctx.master.engine.is_group_admin(event, group_id) is True
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise PermissionError(_DENIED) from exc
    return Scope(platform, user_id, group_id, can_manage)
