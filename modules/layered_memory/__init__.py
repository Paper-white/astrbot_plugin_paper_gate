"""按会话隔离本人档案、本群补充和群公共记忆。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime

from astrbot.core.agent.tool import FunctionTool
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from ...command_format import format_command_markdown
from ...module_config import validate_values
from ...sdk import MarkdownResult, ModuleContext, command
from . import actions, dynamic, retrieval
from .providers import Providers
from .scope import resolve_scope
from .store import LayeredStore
from .store import VersionConflict as VersionConflict

META = {
    "name": "layered_memory",
    "display_name": "分层记忆",
    "version": "1.2.0",
    "description": "分会话保存本人印象和群公共事件，支持查看本人当前档案。",
}
_USAGE = {
    "档案": "/档案 印象 —— 查看本人当前会话的称呼、偏好和印象。群内回复公开，仅显示本群档案。启用动态印象时，模型只归纳本范围本人已确认的非敏感资料。",
    "记忆诊断": "【框架管理员】/记忆诊断 查看状态；/记忆诊断 测试 仅向模型发送固定合成样本。",
}
HELP = {
    "aliases": ["记忆", "mem"],
    "summary": "对话模型默认可自动记录本人印象和群公共事件。私聊档案与各群隔离，群公共事件可供本群召回。",
    "usage": _USAGE,
}

CONFIG_SCHEMA = {
    "render_markdown": {
        "type": "boolean",
        "label": "档案与记忆诊断使用 Markdown 图片",
        "default": False,
    },
    "dynamic_enabled": {
        "type": "boolean",
        "label": "启用动态印象",
        "default": False,
        "description": "请先向用户说明并取得同意。仅将本范围本人已确认、可见的非敏感档案交给对话模型归纳，可能产生费用；不发送聊天记录，不自动扩展隐私。",
    },
    "dynamic_min_turns": {
        "type": "integer",
        "label": "动态印象最少成功对话轮数",
        "default": 12,
        "min": 1,
        "max": 10000,
    },
    "dynamic_cooldown_hours": {
        "type": "integer",
        "label": "动态印象冷却小时数",
        "default": 24,
        "min": 1,
        "max": 8760,
    },
    "tools_enabled": {
        "type": "boolean",
        "label": "分层记忆工具",
        "default": True,
        "description": "允许对话模型自动记录本人印象和群公共事件，无需确认。私聊和各群档案相互隔离，群公共事件可供本群其他人的对话召回。",
    },
    "retention_enabled": {
        "type": "boolean",
        "label": "启用过期与定期清理",
        "default": False,
        "description": "启用后非置顶群事件会按期限过期并定期删除，无法恢复；个人偏好只标待复核，不自动删除。",
    },
    "event_days": {
        "type": "integer",
        "label": "普通群事件保留天数",
        "default": 90,
        "min": 1,
        "max": 3650,
    },
    "minor_days": {
        "type": "integer",
        "label": "小事保留天数",
        "default": 7,
        "min": 1,
        "max": 3650,
    },
    "profile_days": {
        "type": "integer",
        "label": "偏好待复核天数（不删除）",
        "default": 180,
        "min": 1,
        "max": 3650,
    },
    "soft_mb": {
        "type": "integer",
        "label": "容量预警阈值（MB）",
        "default": 64,
        "min": 1,
        "max": 4096,
    },
    "hard_mb": {
        "type": "integer",
        "label": "容量硬上限（MB）",
        "default": 128,
        "min": 1,
        "max": 4096,
    },
    "recall_enabled": {
        "type": "boolean",
        "label": "分层记忆召回",
        "default": True,
        "description": "默认本地 SQL 检索，结果会作为临时资料提供给当前对话模型。关闭召回不影响本人查看档案，也不会关闭分层记忆工具。",
    },
    "semantic_enabled": {
        "type": "boolean",
        "label": "群语义检索（会外发群资料和查询）",
        "default": False,
        "description": "开启后会把本群公共资料和当前查询发送给向量模型。私聊档案、本群个人补充和读空气素材不参与。",
    },
    "rerank_enabled": {
        "type": "boolean",
        "label": "群候选重排",
        "default": False,
        "description": "依赖群语义检索；开启后将本群候选资料和查询发送给重排模型。",
    },
    "embedding_provider_id": {
        "type": "string",
        "label": "向量提供商 ID",
        "default": "",
    },
    "rerank_provider_id": {"type": "string", "label": "重排提供商 ID", "default": ""},
}
_defaults = {key: field["default"] for key, field in CONFIG_SCHEMA.items()}
_config = _defaults.copy()
_unloaded = False
_maintenance_task: asyncio.Task[None] | None = None
_DAY = 24 * 60 * 60


def validate_config(config: dict) -> None:
    """校验召回开关及重排的前置条件。"""
    validate_values(CONFIG_SCHEMA, config)
    if config.get("rerank_enabled") and not config.get("semantic_enabled"):
        raise ValueError("启用重排需先开启群语义检索")
    values = _defaults | config
    if values["minor_days"] > values["event_days"]:
        raise ValueError("小事保留期限不能超过普通群事件")
    if values["soft_mb"] >= values["hard_mb"]:
        raise ValueError("容量预警阈值须低于硬上限")


async def _maintain(ctx: ModuleContext) -> None:
    # 先等一个周期，避免加载候选包或反复重载时提前执行删除。
    while _config["retention_enabled"]:
        await asyncio.sleep(_DAY)
        config = _config
        if not config["retention_enabled"]:
            return
        try:
            store = LayeredStore(ctx.data_dir / "layered_memory.db", config)
            preview = await store.maintenance()
            if config is _config and preview["expired"]:
                # 每日仅执行一批，存储层限 500 条。取消不能中断工作线程，提交前再核验配置。
                await store.maintenance(
                    execute=True,
                    expected_revision=preview["revision"],
                    guard=lambda snapshot=config: snapshot is _config and not _unloaded,
                )
                retrieval.clear_cache()
        except Exception as exc:
            logger = getattr(ctx.master, "logger", None) or logging.getLogger(__name__)
            logger.error("分层记忆定期清理失败：%s", type(exc).__name__)


def apply_config(ctx: ModuleContext, config: dict) -> Awaitable[object] | None:
    """替换快照，令旧配置下的在途召回失效。"""
    global _config, _maintenance_task
    validate_config(config)
    _config = _defaults | config
    retrieval.clear_cache()
    cancelled = dynamic.cancel_all()
    if _maintenance_task is not None and not _maintenance_task.done():
        if _config["retention_enabled"]:
            return (
                asyncio.gather(*cancelled, return_exceptions=True)
                if cancelled
                else None
            )
        task, _maintenance_task = _maintenance_task, None
        task.cancel()
        # 加载器可等待取消完成；同步调用者即使忽略返回值也不会遗留裸协程。
        return asyncio.gather(task, *cancelled, return_exceptions=True)
    _maintenance_task = None
    if _config["retention_enabled"] and not _unloaded:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        _maintenance_task = loop.create_task(
            _maintain(ctx), name="layered_memory.maintenance"
        )
    return asyncio.gather(*cancelled, return_exceptions=True) if cancelled else None


def on_load(ctx: ModuleContext) -> Awaitable[object] | None:
    """读取模块自己的配置，不覆盖历史字段。"""
    global _unloaded
    _unloaded = False
    return apply_config(ctx, ctx.load_config())


def on_unload(ctx: ModuleContext) -> Awaitable[object] | None:
    """卸载时禁用工具、取消维护任务并使在途召回与缓存失效。"""
    global _unloaded
    _unloaded = True
    return apply_config(ctx, {"recall_enabled": False, "tools_enabled": False})


def _allowed(ctx: ModuleContext, event: AstrMessageEvent, *, air: bool = False) -> bool:
    engine = ctx.master.engine
    return (
        not engine.is_user_blacklisted(event)
        and not engine.is_implicit_silent(event)
        and engine.is_plugin_allowed(
            event,
            META["name"],
            admin_bypass=not air
            and getattr(ctx.master, "config", {}).get("admin_bypass", True),
        )
    )


def _tools_allowed(ctx: ModuleContext, event: AstrMessageEvent) -> bool:
    if _unloaded or not _config["tools_enabled"]:
        return False
    try:
        if (
            getattr(ctx.master, "config", {})
            .get("memory", {})
            .get("enable_long_term", True)
            is not True
        ):
            return False
        resolve_scope(ctx, event)
        return _allowed(ctx, event)
    except (AttributeError, TypeError, ValueError, PermissionError):
        return False


def get_llm_tools(ctx: ModuleContext, event: AstrMessageEvent) -> list[FunctionTool]:
    """收集时尚无回合标记，由工具在执行时再核验受控回合。"""
    return actions.get_llm_tools(ctx, event) if _tools_allowed(ctx, event) else []


def schedule_impression(
    ctx: ModuleContext, event: AstrMessageEvent
) -> asyncio.Task[None] | None:
    """成功普通回合收尾后调度，不在前台执行数据库或模型调用。"""
    config = _config
    if _unloaded or not config["dynamic_enabled"]:
        return None
    return dynamic.schedule(
        ctx,
        event,
        config,
        lambda: not _unloaded and config is _config and _allowed(ctx, event),
    )


def _command_reply(ctx: ModuleContext, title: str, plain: str) -> str | MarkdownResult:
    if not _config["render_markdown"]:
        return plain
    return ctx.markdown(format_command_markdown(plain, title=title), fallback=plain)


@command("档案", desc=_USAGE["档案"])
async def profile_impression(
    ctx: ModuleContext, event: AstrMessageEvent, args: list[str]
) -> str | MarkdownResult:
    """仅展示本人当前范围的档案，群内绝不回退到私聊。"""
    if args != ["印象"]:
        return _command_reply(ctx, "档案印象", _USAGE["档案"])
    config = _config
    try:
        if _unloaded or not _allowed(ctx, event):
            return _command_reply(ctx, "档案印象", "当前会话无权查看档案。")
        scope = resolve_scope(ctx, event)
        store = LayeredStore(ctx.data_dir / "layered_memory.db", config)
        profile = await store.get_profile(scope)
        if (
            config is not _config
            or not _allowed(ctx, event)
            or resolve_scope(ctx, event) != scope
        ):
            return _command_reply(ctx, "档案印象", "会话或权限已变化，请重新查询。")
    except (ValueError, PermissionError):
        return _command_reply(
            ctx, "档案印象", "无法确认当前会话身份或权限，未展示档案。"
        )
    except Exception as exc:
        logger = getattr(ctx.master, "logger", None) or logging.getLogger(__name__)
        logger.error("分层记忆档案读取失败：%s", type(exc).__name__)
        return _command_reply(ctx, "档案印象", "记忆服务暂不可用，请稍后查询。")
    title = "群内回复公开，仅展示你在本群的档案。" if scope.group_id else "本人私聊档案"
    rows = [
        ("称呼", profile["name"] or "未设置"),
        ("偏好", "、".join(profile["likes"]) or "未设置"),
        (
            "本人自述" if config["dynamic_enabled"] else "印象",
            profile.get("impression") or "暂无",
        ),
    ]
    if config["dynamic_enabled"]:
        rows.append(
            ("咕咕的印象（模型归纳）", profile.get("dynamic_impression") or "暂无")
        )
    plain = "\n".join([title, *(f"{key}：{value}" for key, value in rows)])
    if not config["render_markdown"]:
        return plain
    lines = [f"## {title}"]
    for key, value in rows:
        escaped = re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", " ".join(value.splitlines()))
        lines.append(f"- **{key}**：{escaped}")
    return ctx.markdown("\n".join(lines), fallback=plain)


async def layered_admin(ctx: ModuleContext, body: dict) -> dict:
    """供总控已鉴权的管理接口使用，写入后失效群检索缓存。"""
    from . import admin

    if _unloaded:
        raise ValueError("分层记忆模块已卸载")
    result = await admin.dispatch(ctx, body, _config)
    if body.get("action") in ("create", "update", "delete", "cleanup"):
        retrieval.clear_cache()
    return result


class _RankProviders:
    """读空气和本地搜索不构造真实模型；热切换后不继续外发。"""

    def __init__(
        self, providers: Providers | None, config: dict, allowed: Callable[[], bool]
    ) -> None:
        self._providers = providers
        self._allowed = allowed
        self.embed_key = providers.embed_key if providers else ""
        self.rerank_ready = bool(
            providers and config["rerank_enabled"] and providers.rerank_ready
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """仅向已授权的向量模型提交群资料或当前查询。"""
        if not self._providers or not self.embed_key or not self._allowed():
            raise PermissionError
        return await self._providers.embed(texts)

    async def rerank(self, query: str, texts: list[str]) -> list[int]:
        """仅在重排仍获授权时提交候选。"""
        if not self._providers or not self.rerank_ready or not self._allowed():
            raise PermissionError
        return await self._providers.rerank(query, texts)


async def recall_context(
    ctx: ModuleContext, event: AstrMessageEvent, query: str, *, air: bool = False
) -> str:
    """仅为当前受控回合生成限长 JSON 资料；无匹配或授权失效时返回空串。

    Args:
        ctx: 当前模块上下文。
        event: 总控已放行的真实消息或已领取的插话事件。
        query: 当前查询；插话素材仅在本机匹配。
        air: 插话仅允许访问本群公共层。
    """
    config = _config
    if not config["recall_enabled"] or not _allowed(ctx, event, air=air):
        return ""
    try:
        scope = resolve_scope(ctx, event, air=air)
    except (ValueError, PermissionError):
        return ""

    def current() -> bool:
        if _config is not config or not _allowed(ctx, event, air=air):
            return False
        try:
            return resolve_scope(ctx, event, air=air) == scope
        except (ValueError, PermissionError):
            return False

    store = LayeredStore(ctx.data_dir / "layered_memory.db", config)
    version = await store.revision()
    data = {}
    if not air:
        profile = await store.get_profile(scope)
        if profile["name"] or profile["likes"] or profile.get("impression"):
            data["当前发言者本群补充" if scope.group_id else "本人私聊档案"] = {
                "称呼": profile["name"],
                "喜欢": profile["likes"],
                "本人自述" if config["dynamic_enabled"] else "印象": profile.get(
                    "impression", ""
                ),
            }
            if config["dynamic_enabled"] and profile.get("dynamic_impression"):
                data["咕咕的印象（模型归纳）"] = profile["dynamic_impression"]
    if scope.group_id and query.strip():
        docs = [
            f"群档 · {item['topic']}：{item['text']}"
            for item in await store.list_facts(scope)
        ]
        docs.extend(
            f"群事 · 记录于{datetime.fromtimestamp(item['created_at']):%Y-%m-%d %H:%M}：{item['text']}"
            for item in await store.list_events(scope)
        )
        if docs and current():
            models = (
                Providers(ctx, event, config)
                if not air and config["semantic_enabled"]
                else None
            )
            ranked = await retrieval.rank_group(
                scope, query, docs, _RankProviders(models, config, current), limit=3
            )
            if ranked:
                data["本群公共资料"] = ranked[:3]
    if not data or version != await store.revision() or not current():
        return ""
    # 避免标签逃逸；遇到大量控制字符时也不截断 JSON。
    text = (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
    )
    return text if len(text) <= 1600 else ""


@command("记忆诊断", desc=_USAGE["记忆诊断"], admin_only=True)
async def diagnose(
    ctx: ModuleContext, event: AstrMessageEvent, args: list[str]
) -> str | MarkdownResult:
    """只在框架管理员明确要求测试时发送固定合成样本。"""
    if event.is_admin() is not True or not _allowed(ctx, event):
        return _command_reply(ctx, "记忆诊断", "当前会话无权诊断记忆。")
    if args and args != ["测试"]:
        return _command_reply(ctx, "记忆诊断", _USAGE["记忆诊断"])
    config = _config
    flags = "；".join(
        f"{name}：{'开启' if config[key] else '关闭'}"
        for name, key in (
            ("召回", "recall_enabled"),
            ("语义", "semantic_enabled"),
            ("重排", "rerank_enabled"),
        )
    )
    models = Providers(ctx, event, config)
    result = await models.probe() if args else models.status()
    return _command_reply(ctx, "记忆诊断", f"{flags}\n{result}")
