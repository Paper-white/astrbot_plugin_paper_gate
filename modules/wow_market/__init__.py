"""魔兽世界拍卖行附属模块（数据源：千岛拍卖行公开行情 API）。

由 Paper Gate 总控加载与门禁裁决：
- 确定性指令：/ah（price/profit/trend/deals/markets/help）及 /ah_price、/ah_profit；
- 大脑工具：模块定义可选钩子 `get_llm_tools(ctx, event)`，由 ToolBridge 按
  `engine.is_plugin_allowed(event, "wow_market")` 过滤后注入受控大脑请求。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from ...module_config import validate_values
from ...sdk import ModuleContext, command
from .client import MarketAPIClient, MarketAPIError
from .domain import MARKET_DISPLAY_NAMES, resolve_market_key
from .service import (
    WowMarketService,
    render_craft_text,
    render_history_text,
    render_markets_text,
    render_price_text,
)


# 可选新增格式化函数在 service.py 就绪后惰性导入（避免开发并行期循环依赖）
def _render_overview(d: dict[str, Any]) -> str:
    from .service import render_overview_text

    return render_overview_text(d)


def _render_multi(d: dict[str, Any]) -> str:
    from .service import render_multi_price_text

    return render_multi_price_text(d)


def _split_item_names(text: str) -> list[str]:
    """按中英文逗号、顿号、分号或斜杠拆分多物品名称。"""
    parts = re.split(r"[,，、;/；|]+", str(text or ""))
    return [p.strip() for p in parts if p.strip()]


logger = logging.getLogger("paper_gate.wow_market")

META = {
    "name": "wow_market",
    "display_name": "魔兽世界拍卖行（千岛行情）",
    "version": "1.0.0",
    "description": "查询千岛拍卖行物价、跨市场比价、配方材料与制作利润，并为大模型提供拍卖行查询工具",
}

DEFAULT_CONFIG: dict[str, Any] = {
    # 默认市场：承接常用对比基准 PvP·联盟
    "default_market": "pvp-alliance",
    # HTTP 超时（秒）
    "timeout": 15.0,
    # 上游两次请求最小间隔（秒），避免刷接口
    "min_interval_sec": 0.8,
    # 最大并发上游请求数
    "max_concurrency": 2,
    # 普通行情缓存 TTL（秒），上游快照约 10~20 分钟一轮
    "default_cache_ttl_sec": 300,
    # 是否读取系统代理（千岛为国内站点，默认 False 直连更稳）
    "trust_env_proxy": False,
    "render_markdown": False,
}

CONFIG_SCHEMA = {
    "default_market": {
        "type": "select",
        "label": "默认市场",
        "default": "pvp-alliance",
        "options": [
            {"value": key, "label": name} for key, name in MARKET_DISPLAY_NAMES.items()
        ],
    },
    "timeout": {
        "type": "number",
        "label": "请求超时（秒）",
        "default": 15.0,
        "min": 0.1,
        "max": 300,
    },
    "min_interval_sec": {
        "type": "number",
        "label": "最小请求间隔（秒）",
        "default": 0.8,
        "min": 0,
        "max": 300,
    },
    "max_concurrency": {
        "type": "integer",
        "label": "最大并发请求数",
        "default": 2,
        "min": 1,
        "max": 32,
    },
    "default_cache_ttl_sec": {
        "type": "integer",
        "label": "默认缓存时长（秒）",
        "default": 300,
        "min": 30,
        "description": "部分接口有独立缓存时长，修改后仅影响新写入的缓存。",
    },
    "trust_env_proxy": {"type": "boolean", "label": "使用系统代理", "default": False},
    "render_markdown": {
        "type": "boolean",
        "label": "将拍卖行报告渲染为 Markdown 图片",
        "default": False,
        "description": "仅转换查询成功的报告和 /ah help；渲染失败时返回原文。",
    },
}

# 模块级服务单例：on_load 创建，on_unload 关闭，供指令与 get_llm_tools 共用缓存
_service: WowMarketService | None = None
_client: MarketAPIClient | None = None
_unloaded = False
_render_markdown = False
_retiring: dict[asyncio.Task[None], MarketAPIClient] = {}


def _merged_config(ctx: ModuleContext) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    raw = ctx.load_config()
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg:
                cfg[k] = v
    return cfg


def _make_client(cfg: dict[str, Any]) -> MarketAPIClient:
    return MarketAPIClient(
        timeout=float(cfg["timeout"]),
        min_interval=float(cfg["min_interval_sec"]),
        max_concurrency=int(cfg["max_concurrency"]),
        trust_env=bool(cfg["trust_env_proxy"]),
        default_ttl=int(cfg["default_cache_ttl_sec"]),
    )


def normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    """将旧文件中的市场别名、数字字符串转为面板支持的标准值。"""
    if "default_market" in config:
        try:
            config["default_market"] = resolve_market_key(config["default_market"])
        except ValueError:
            config["default_market"] = DEFAULT_CONFIG["default_market"]
    if "timeout" in config:
        config["timeout"] = float(config["timeout"])
    if "min_interval_sec" in config:
        config["min_interval_sec"] = max(0.0, float(config["min_interval_sec"]))
    if "max_concurrency" in config:
        config["max_concurrency"] = max(1, int(config["max_concurrency"]))
    if "default_cache_ttl_sec" in config:
        config["default_cache_ttl_sec"] = max(30, int(config["default_cache_ttl_sec"]))
    return config


def validate_config(config: dict[str, Any]) -> None:
    """校验市场及请求参数，市场选项以领域层支持的键为准。"""
    validate_values(CONFIG_SCHEMA, config)


def _retired(task: asyncio.Task[None]) -> None:
    _retiring.pop(task, None)
    if not task.cancelled() and (error := task.exception()):
        logger.error("旧行情客户端关闭失败", exc_info=error)


async def apply_config(ctx: ModuleContext, config: dict[str, Any]) -> None:
    """保留指令和工具共用的服务；仅在连接或并发参数变动时切换客户端。"""
    global _client, _render_markdown
    if _unloaded or _client is None or _service is None:
        raise RuntimeError("拍卖行模块未初始化")
    cfg = DEFAULT_CONFIG | config
    market = resolve_market_key(cfg["default_market"])
    old = _client
    if (old.timeout, old.max_concurrency, old.trust_env) != (
        cfg["timeout"],
        cfg["max_concurrency"],
        cfg["trust_env_proxy"],
    ):
        # 先构造成功再发布；旧请求可完成，之后的请求走新连接池和独立缓存。
        new = _make_client(cfg)
        task = asyncio.create_task(old.retire())
        _retiring[task] = old
        task.add_done_callback(_retired)
        _client = _service.client = new
    else:
        old.min_interval = float(cfg["min_interval_sec"])
        old.default_ttl = int(cfg["default_cache_ttl_sec"])
    _service.default_market = market
    _render_markdown = cfg["render_markdown"] is True


def _get_or_init_service(ctx: ModuleContext) -> WowMarketService:
    """惰性获取或初始化模块行情服务（兼容直接调用指令而未经 on_load 的测试场景）。"""
    global _service, _client, _render_markdown
    if _unloaded:
        raise MarketAPIError("拍卖行模块已卸载")
    if _service is not None and _client is not None and not _client._closed:
        return _service
    cfg = _merged_config(ctx)
    _client = _make_client(cfg)
    try:
        default_mk = resolve_market_key(str(cfg["default_market"]))
    except ValueError:
        default_mk = "pvp-alliance"
    _service = WowMarketService(_client, default_market=default_mk)
    _render_markdown = cfg["render_markdown"] is True
    return _service


async def on_load(ctx: ModuleContext) -> None:
    """模块加载钩子：初始化共享行情客户端。"""
    global _unloaded
    _unloaded = False
    _get_or_init_service(ctx)
    logger.info("魔兽世界拍卖行模块已加载（默认市场：%s）", _service.default_market)


async def on_unload(ctx: ModuleContext) -> None:
    """模块卸载钩子：关闭底层 HTTP 连接并清空单例，保证热重载干净。"""
    global _service, _client, _unloaded, _render_markdown
    _unloaded = True
    _render_markdown = False
    client = _client
    _service = None
    _client = None
    if client is not None:
        await client.close()
    if _retiring:
        await asyncio.gather(*(old.close() for old in _retiring.values()), *_retiring)
    logger.info("魔兽世界拍卖行模块已卸载")


def get_llm_tools(ctx: ModuleContext, event: Any) -> list[Any]:
    """Paper Gate 工具桥可选钩子：返回当前模块提供的 LLM 工具列表。

    ToolBridge 在调用前已按 `wow_market` 模块名做过门禁过滤；返回的实例每次新建。
    """
    if _unloaded:
        return []
    from .tools import build_market_tools

    service = _get_or_init_service(ctx)
    return build_market_tools(service)


_MARKET_OPTION = re.compile(r"(?:--)?(?:market(?:[-_]?key)?|市场)[=:：](.*)", re.I)
_MARKET_LIKE = re.compile(
    r"(?:pvp|normal|rp|普通)[·_-]|[a-z-]+-(?:alliance|horde|neutral|market)$", re.I
)


def _parse_price_args(
    args: list[str], *, market_only: bool = False
) -> tuple[str, str | None]:
    """仅拆出可识别的市场后缀；捡漏没有物品名，整段必须是合法市场。"""
    parts = [str(a).strip() for a in args if str(a).strip()]
    for index, token in enumerate(parts):
        option = _MARKET_OPTION.fullmatch(token)
        if option or token.lower() in (
            "--market",
            "--market-key",
            "--market_key",
            "--marketkey",
        ):
            value = " ".join([option[1] if option else "", *parts[index + 1 :]]).strip()
            if not value or (market_only and index):
                raise ValueError("请指定一个有效市场")
            return " ".join(parts[:index]), resolve_market_key(value)
    if market_only:
        return "", resolve_market_key(" ".join(parts)) if parts else None

    # 聊天框按空格分词，优先匹配完整显示名（如 RP-PvP · 联盟），再尝试单独的阵营。
    for size in range(min(3, len(parts) - 1), 0, -1):
        tail = " ".join(parts[-size:])
        try:
            market = resolve_market_key(tail)
        except ValueError:
            if (size == 1 or "·" in tail) and _MARKET_LIKE.match(tail.replace(" ", "")):
                raise
        else:
            return " ".join(parts[:-size]), market
    return " ".join(parts), None


def _parse_profit_args(args: list[str]) -> tuple[str, int, str | None]:
    """解析配方参数：`<名称...> [批次] [市场]`（批次与市场顺序可互换）。"""
    parts = [str(a).strip() for a in args if str(a).strip()]
    batch = None
    if len(parts) > 1 and parts[-1].isdecimal() and 1 <= int(parts[-1]) <= 100:
        batch = int(parts.pop())
    name, market = _parse_price_args(parts)
    prefix, _, tail = name.rpartition(" ")
    if batch is None and prefix and tail.isdecimal() and 1 <= int(tail) <= 100:
        name, batch = prefix, int(tail)
    return name, batch or 1, market


def _ah_usage() -> str:
    key = (
        _service.default_market
        if _service is not None
        else DEFAULT_CONFIG["default_market"]
    )
    label = MARKET_DISPLAY_NAMES[key].replace(" ", "")
    return (
        f"【魔兽世界拍卖行助手】默认市场：{label}（{key}）\n"
        "• /ah 物品名 [批次] [市场] —— 查现价和制作利润，例如 /ah 珍珠披风 2 部落\n"
        "• /ah trend 物品名 [市场] —— 近 7 天价格走势\n"
        "• /ah deals [市场] ｜ /ah markets —— 捡漏参考 / 12 个市场新鲜度\n"
        "• /ah help —— 查看帮助；/ah 也可写作 /物价 或 /wowah。\n"
        "市场可填别名（部落、普通联盟、RP中立、RP-PvP·联盟等）或 marketKey，也可写 市场=部落。\n"
        "也可以直接 @ 机器人自然语言提问。数据来源：千岛拍卖行（快照约 10~20 分钟更新）。"
    )


_AH_SHORTCUTS = {
    "ah_price": "• /ah price 物品名 [市场] —— 查现价、涨跌与跨市场参考，例如 /ah_price 黑莲花 联盟（或 /查物价）",
    "ah_profit": "• /ah profit 名称 [批次] [市场] —— 查配方材料与净利，例如 /ah_profit 珍珠披风 2（或 /配方利润）",
    "ah_now": "• /ah now 物品名 [批次] [市场] —— 同默认综合查询，例如 /ah_now 珍珠披风（或 /ahq、/物价利润）",
    "ah_cmp": "• /ah mprice 物品1,物品2 [市场] —— 多物品并行比价（最多8个），例如 /ah_cmp 黑莲花,珍珠披风（或 /比价）",
}

HELP = {
    "aliases": ["wow", "拍卖行", "交易行"],
    "summary": "查询魔兽世界拍卖行物价、走势、跨市场比价和制作利润。",
    "usage": {"ah": _ah_usage, **_AH_SHORTCUTS},
}


def _report(ctx: ModuleContext, event: Any, plain: str) -> Any:
    """复用纯文本报告的标题、明细和来源，确保图片与降级文本使用同一份行情。"""
    if not _render_markdown:
        return event.plain_result(plain)

    # 先转义物品名称、查询词等外部文本，避免被解释为图片、链接或 HTML。
    title, *rows = re.sub(r"([\\`*_{}\[\]<>|~#!&])", r"\\\1", plain).splitlines()
    lines = [f"## {title}", ""]
    for row in rows:
        if row.startswith("• "):
            body = row[2:]
            if body.startswith("/ah "):
                usage, sep, note = body.partition(" —— ")
                # 帮助中的命令模板是固定文本，行内代码不处理反斜杠转义。
                usage = usage.replace(r"\[", "[").replace(r"\]", "]")
                lines.append(f"- `{usage}`{sep}{note}")
            else:
                label, sep, value = body.partition("：")
                lines.append(f"- **{label}**{sep}{value}" if sep else f"- {body}")
        elif row.startswith("  - "):
            lines.append(row)
        else:
            lines.extend(["", f"> {row}", ""])
    return ctx.markdown("\n".join(lines).strip(), fallback=plain)


@command(
    "ah",
    alias={"物价", "wowah"},
    desc="魔兽世界拍卖行查询：/ah [price|profit|now|mprice|trend|deals|markets|help] ...（默认 PvP 联盟）",
)
async def ah_command(ctx: ModuleContext, event: Any, args: list[str]):
    """拍卖行主指令入口（默认市场 PvP 联盟，未指定时优先展示现价与制作利润）。"""
    raw_args = [str(a) for a in (args or [])]
    sub = raw_args[0].strip().lower() if raw_args else "help"
    rest = raw_args[1:]
    if sub in ("help", "帮助", "-h"):
        yield _report(ctx, event, "\n".join([_ah_usage(), *_AH_SHORTCUTS.values()]))
        return
    try:
        service = _get_or_init_service(ctx)
        if sub == "markets":
            data = await service.list_markets()
            plain = render_markets_text(data)
        elif sub in ("price", "p", "查价"):
            name, market = _parse_price_args(rest)
            if not name:
                yield event.plain_result("请提供物品名称，例如：/ah price 黑莲花 联盟")
                return
            data = await service.get_price(name, market)
            plain = render_price_text(data)
        elif sub in ("profit", "craft", "利润", "配方"):
            name, batch, market = _parse_profit_args(rest)
            if not name:
                yield event.plain_result(
                    "请提供配方或物品名称，例如：/ah profit 珍珠披风 1 联盟"
                )
                return
            data = await service.get_craft_calc(name, market, batch)
            plain = render_craft_text(data)
        elif sub in ("now", "all", "full", "综合", "行情"):
            name, batch, market = _parse_profit_args(rest)
            if not name:
                yield event.plain_result(
                    "用法：/ah now 物品名 [批次] [市场]，例如 /ah now 珍珠披风"
                )
                return
            data = await service.get_overview(name, market, batch)
            plain = _render_overview(data)
        elif sub in ("mprice", "mp", "batch", "比价", "多物品"):
            items_text, market = _parse_price_args(rest)
            names = _split_item_names(items_text)
            data = await service.get_multi_price(names, market)
            plain = _render_multi(data)
        elif sub in ("trend", "history", "走势"):
            name, market = _parse_price_args(rest)
            if not name:
                yield event.plain_result("请提供物品名称，例如：/ah trend 黑莲花 联盟")
                return
            data = await service.get_history(name, market, "7d")
            plain = render_history_text(data)
        elif sub in ("deals", "捡漏"):
            _, market = _parse_price_args(rest, market_only=True)
            data = await service.get_opportunities("deals", market, 5)
            if not data.get("ok"):
                yield event.plain_result(f"❌ 查询捡漏失败：{data.get('error')}")
                return
            lines = [f"💰 捡漏折扣参考（{data['marketLabel']}）"]
            for r in data.get("rows") or []:
                lines.append(
                    f"• {r['nameCn']}：{r['unitPriceText']}（7日基准 {r['baseline7dText']}，折扣 -{r['discountText']}，数量 {r.get('stackQty')}）"
                )
            lines.append("⚠️ 折扣相对 7 日均价计算，购买前请确认实际成交活跃度")
            lines.append(f"来源：{data['dataSource']}")
            plain = "\n".join(lines)
        else:
            # 未识别子命令时默认走「现价 + 制作利润」综合查询（支持 `/ah 珍珠披风`）
            name, batch, market = _parse_profit_args(raw_args)
            if not name:
                yield event.plain_result("请提供物品名称，例如：/ah 珍珠披风")
                return
            data = await service.get_overview(name, market, batch)
            plain = _render_overview(data)
        yield (
            _report(ctx, event, plain) if data.get("ok") else event.plain_result(plain)
        )
    except MarketAPIError as exc:
        logger.warning("拍卖行指令上游错误: %s", exc)
        yield event.plain_result(f"❌ 行情接口暂时不可用：{exc}")
    except ValueError as exc:
        yield event.plain_result(f"❌ 参数错误：{exc}")


@command(
    "ah_price", alias={"查物价"}, desc="查询拍卖行物品价格：/ah_price <物品名> [市场]"
)
async def ah_price_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷查价指令。"""
    async for result in ah_command(ctx, event, ["price", *(args or [])]):
        yield result


@command(
    "ah_profit",
    alias={"配方利润"},
    desc="计算制作材料与利润：/ah_profit <物品或配方名> [批次] [市场]",
)
async def ah_profit_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷利润精算指令。"""
    async for result in ah_command(ctx, event, ["profit", *(args or [])]):
        yield result


@command(
    "ah_now",
    alias={"ahq", "物价利润"},
    desc="一次查现价与制作利润（默认 PvP 联盟）：/ah_now <物品名> [批次] [市场]",
)
async def ah_now_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷综合查询指令（并行查价格与配方精算）。"""
    async for result in ah_command(ctx, event, ["now", *(args or [])]):
        yield result


@command(
    "ah_cmp",
    alias={"比价"},
    desc="并行批量比价：/ah_cmp 物品1,物品2 [市场]（默认 PvP 联盟）",
)
async def ah_cmp_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷多物品并行比价指令。"""
    async for result in ah_command(ctx, event, ["mprice", *(args or [])]):
        yield result
