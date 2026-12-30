"""仅按明确指令维护本人档案、本群补充和群公共记忆。"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from time import monotonic

from astrbot.core.platform.astr_message_event import AstrMessageEvent

from ...sdk import ModuleContext, command
from .scope import Scope, resolve_scope
from .store import LayeredStore

META = {
    "name": "layered_memory",
    "display_name": "分层记忆",
    "version": "1.0.0",
    "description": "按指令维护个人档案、本群成员补充及群公共记忆。",
}
_NOTICE = "群内发言和回复公开，仅操作你在本群的补充，不能查看私聊档案。"
_LIMITS = "每份档案最多20条偏好，每群最多300条事件、50条群档，不自动清理。"
_USAGE = {
    "我的记忆": "/我的记忆 —— 查看本人当前范围内的称呼和偏好。",
    "记住我": "/记住我 称呼 小禾 或 /记住我 喜欢 魔兽世界 —— 只记录本人。",
    "忘记我": "/忘记我 称呼、/忘记我 喜欢 魔兽世界 或 /忘记我 全部（按提示确认，仅清空当前范围）。",
    "群记忆": "/群记忆 [关键词|今天|昨天|设置] [第N页] —— 如 /群记忆 开团 第2页；日期仅查事件，设置查看规则。",
    "记群事": "【管理员】/记群事 内容 —— 如 /记群事 周六晚八点开团。",
    "改群事": "【管理员】/改群事 ID 新内容 —— 如 /改群事 12ab34cd 改到周日（ID 至少8位且本群唯一）。",
    "忘记群事": "【管理员】/忘记群事 ID —— 如 /忘记群事 12ab34cd（ID 至少8位且本群唯一）。",
    "记群档": "【管理员】/记群档 主题 内容 —— 如 /记群档 活动 每周六开团，同主题覆盖。",
    "忘记群档": "【管理员】/忘记群档 主题 —— 如 /忘记群档 活动。",
}
HELP = {
    "aliases": ["记忆", "mem"],
    "summary": f"只按指令记录，私聊档案与各群记忆相互隔离。{_LIMITS}",
    "usage": _USAGE,
}

# 只缓存作用域、验证码、过期时间和版本，不缓存档案正文。
_pending: dict[tuple[str, str, str], tuple[str, float, int]] = {}
_MAX_PENDING = 512
_PAGE_SIZE = 5


def on_unload(ctx: ModuleContext) -> None:
    """卸载时使所有待确认请求失效。"""
    _pending.clear()


def _entry(name: str, *, group: bool = False, manage: bool = False):
    """权限和异常处理集中在指令边界，失败也要消费消息。"""

    def register(fn: Callable[[LayeredStore, Scope, list[str]], Awaitable[str]]):
        @command(name, desc=_USAGE[name])
        async def handle(
            ctx: ModuleContext, event: AstrMessageEvent, args: list[str]
        ) -> str:
            try:
                try:
                    scope = resolve_scope(ctx, event)
                except (ValueError, PermissionError):
                    return "无法确认当前会话身份或权限，未访问记忆。"
                if (group or manage) and not scope.group_id:
                    return "请在目标群内使用，私聊不能访问群公共记忆。"
                if manage and not scope.can_manage:
                    return "仅管理员可以修改本群公共记忆。"
                store = LayeredStore(ctx.data_dir / "layered_memory.db")
                reply = await fn(store, scope, args)
                if scope.group_id and not (group or manage):
                    return f"{_NOTICE}\n{reply}"
                return reply
            except ValueError:
                return "参数无效、记录不唯一或已达容量上限。请检查用法：/help 记忆。"
            except Exception as exc:
                # 只保留异常类型与栈位置，避免日志带上数据、路径或原始参数。
                logger = getattr(ctx.master, "logger", None) or logging.getLogger(
                    __name__
                )
                logger.error(
                    "分层记忆处理失败：%s",
                    name,
                    exc_info=(
                        RuntimeError,
                        RuntimeError(type(exc).__name__),
                        exc.__traceback__,
                    ),
                )
                return "记忆服务暂不可用，请稍后查询确认。"

        setattr(handle, "_layer_group_only", group or manage)
        setattr(handle, "_layer_group_manage", manage)
        return handle

    return register


@_entry("我的记忆")
async def _mine(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if args:
        return _USAGE["我的记忆"]
    profile = await store.get_profile(scope)
    return f"称呼：{profile['name'] or '未设置'}\n喜欢：{'、'.join(profile['likes']) or '未设置'}"


@_entry("记住我")
async def _remember(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if len(args) < 2 or args[0] not in ("称呼", "喜欢"):
        return _USAGE["记住我"]
    await store.remember(
        scope, "name" if args[0] == "称呼" else "likes", " ".join(args[1:])
    )
    return "已记住。"


@_entry("忘记我")
async def _forget(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if args == ["称呼"]:
        removed = await store.forget(scope, "name")
    elif len(args) >= 2 and args[0] == "喜欢":
        removed = await store.forget(scope, "likes", " ".join(args[1:]))
    elif args == ["全部"]:
        profile = await store.get_profile(scope)
        if not profile["name"] and not profile["likes"]:
            return "当前范围内没有可清空的记忆。"
        now = monotonic()
        key = (scope.platform, scope.group_id, scope.user_id)
        _pending.pop(key, None)
        # 超时相同，按插入顺序从最早一项开始清理。
        while _pending:
            oldest = next(iter(_pending))
            if len(_pending) < _MAX_PENDING and _pending[oldest][1] > now:
                break
            del _pending[oldest]
        code = secrets.token_hex(4)
        _pending[key] = (code, now + 60, profile["version"])
        target = "你在本群的补充" if scope.group_id else "你的私聊档案"
        return (
            f"仅清空{target}，不可恢复。请本人在60秒内原会话发送：\n/忘记我 全部 {code}"
        )
    elif len(args) == 2 and args[0] == "全部":
        key = (scope.platform, scope.group_id, scope.user_id)
        pending = _pending.get(key)
        if not pending or pending[0] != args[1] or pending[1] <= monotonic():
            return "确认码无效或已过期，请重新发送 /忘记我 全部。"
        del _pending[key]
        if await store.forget(scope, "all", expected_version=pending[2]):
            return "已清空本人当前范围内的记忆。"
        return "记忆已变化，请重新查看后再确认。"
    else:
        return _USAGE["忘记我"]
    return "已忘记。" if removed else "未找到对应记忆。"


@_entry("群记忆", group=True)
async def _group_memory(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    page = 1
    if args and (match := re.fullmatch(r"第([0-9]+)页", args[-1])):
        if len(match[1]) > 3 or not (page := int(match[1])):
            return _USAGE["群记忆"]
        args = args[:-1]
    keyword = " ".join(args)
    if keyword == "设置":
        return f"本群公共记忆由管理员维护，不自动记录聊天。{_NOTICE}{_LIMITS}"
    day = ""
    if keyword in ("今天", "昨天"):
        day = (date.today() - timedelta(days=int(keyword == "昨天"))).isoformat()
    facts = [] if day else await store.list_facts(scope, keyword)
    events = await store.list_events(scope, "" if day else keyword, day=day)
    count = len(facts) + len(events)
    if not count:
        return "本群暂无匹配的公共记忆。"
    pages = (count + _PAGE_SIZE - 1) // _PAGE_SIZE
    if page > pages:
        return f"本群匹配结果共{pages}页，请重新选择页码。"
    lines = [f"本群公共记忆（第{page}/{pages}页）"]
    start = (page - 1) * _PAGE_SIZE
    for index in range(start, min(start + _PAGE_SIZE, count)):
        if index < len(facts):
            fact = facts[index]
            lines.append(f"群档 · {fact['topic']}：{fact['text']}")
        else:
            event = events[index - len(facts)]
            created = datetime.fromtimestamp(event["created_at"])
            lines.append(
                f"群事 · {created:%Y-%m-%d %H:%M} {event['id']}\n{event['text']}"
            )
    if page < pages:
        lines.append(f"下一页：在原查询后加 第{page + 1}页")
    return "\n".join(lines)


@_entry("记群事", manage=True)
async def _add_event(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if not args:
        return _USAGE["记群事"]
    event = await store.add_event(scope, " ".join(args))
    return f"本群事件已记录，ID：{event['id']}"


@_entry("改群事", manage=True)
async def _update_event(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if len(args) < 2:
        return _USAGE["改群事"]
    if await store.update_event(scope, args[0], " ".join(args[1:])):
        return "已更新本群事件。"
    return "本群未找到唯一对应的事件。"


@_entry("忘记群事", manage=True)
async def _delete_event(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if len(args) != 1:
        return _USAGE["忘记群事"]
    if await store.delete_event(scope, args[0]):
        return "已删除本群事件。"
    return "本群未找到唯一对应的事件。"


@_entry("记群档", manage=True)
async def _set_fact(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if len(args) < 2:
        return _USAGE["记群档"]
    await store.set_fact(scope, args[0], " ".join(args[1:]))
    return "已保存本群群档。"


@_entry("忘记群档", manage=True)
async def _delete_fact(store: LayeredStore, scope: Scope, args: list[str]) -> str:
    if len(args) != 1:
        return _USAGE["忘记群档"]
    if await store.delete_fact(scope, args[0]):
        return "已删除本群群档。"
    return "本群未找到该主题。"
