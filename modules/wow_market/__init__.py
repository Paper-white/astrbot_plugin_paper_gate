"""魔兽世界拍卖行附属模块（数据源：千岛拍卖行公开行情 API）。

由 Paper Gate 总控加载与门禁裁决：
- 确定性指令：/ah（price/profit/trend/deals/markets/help）及 /ah_price、/ah_profit；
- 大脑工具：模块定义可选钩子 `get_llm_tools(ctx, event)`，由 ToolBridge 按
  `engine.is_plugin_allowed(event, "wow_market")` 过滤后注入受控大脑请求。
"""

from __future__ import annotations

import logging
from typing import Any

from ...sdk import ModuleContext, command
from .client import MarketAPIClient, MarketAPIError
from .domain import VALID_MARKET_KEYS, resolve_market_key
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
    import re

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
}

# 模块级服务单例：on_load 创建，on_unload 关闭，供指令与 get_llm_tools 共用缓存
_service: WowMarketService | None = None
_client: MarketAPIClient | None = None
_unloaded = False


def _merged_config(ctx: ModuleContext) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    raw = ctx.load_config()
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg:
                cfg[k] = v
    return cfg


def _get_or_init_service(ctx: ModuleContext) -> WowMarketService:
    """惰性获取或初始化模块行情服务（兼容直接调用指令而未经 on_load 的测试场景）。"""
    global _service, _client
    if _unloaded:
        raise MarketAPIError("拍卖行模块已卸载")
    if _service is not None and _client is not None and not _client._closed:
        return _service
    cfg = _merged_config(ctx)
    _client = MarketAPIClient(
        timeout=float(cfg["timeout"]),
        min_interval=float(cfg["min_interval_sec"]),
        max_concurrency=int(cfg["max_concurrency"]),
        trust_env=bool(cfg["trust_env_proxy"]),
        default_ttl=int(cfg["default_cache_ttl_sec"]),
    )
    try:
        default_mk = resolve_market_key(str(cfg["default_market"]))
    except ValueError:
        default_mk = "pvp-alliance"
    _service = WowMarketService(_client, default_market=default_mk)
    return _service


async def on_load(ctx: ModuleContext) -> None:
    """模块加载钩子：初始化共享行情客户端。"""
    global _unloaded
    _unloaded = False
    _get_or_init_service(ctx)
    logger.info("魔兽世界拍卖行模块已加载（默认市场：%s）", _service.default_market)


async def on_unload(ctx: ModuleContext) -> None:
    """模块卸载钩子：关闭底层 HTTP 连接并清空单例，保证热重载干净。"""
    global _service, _client, _unloaded
    _unloaded = True
    client = _client
    _service = None
    _client = None
    if client is not None:
        await client.close()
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


def _parse_price_args(args: list[str]) -> tuple[str, str | None]:
    """解析查价参数：`<物品名...> [市场]`，末尾若是已知市场/别名则拆为 market。"""
    parts = [str(a).strip() for a in args if str(a).strip()]
    market: str | None = None
    if len(parts) >= 2:
        tail = parts[-1].lower().replace(" ", "")
        if tail in VALID_MARKET_KEYS or tail in {
            "联盟",
            "部落",
            "中立",
            "pvp联盟",
            "pvp部落",
            "普通联盟",
            "普通部落",
            "普通中立",
            "普通",
            "rp联盟",
            "rp部落",
        }:
            try:
                market = resolve_market_key(parts[-1])
                parts = parts[:-1]
            except ValueError:
                pass
    return " ".join(parts), market


def _parse_profit_args(args: list[str]) -> tuple[str, int, str | None]:
    """解析配方参数：`<名称...> [批次] [市场]`（批次与市场顺序可互换）。"""
    parts = [str(a).strip() for a in args if str(a).strip()]
    batch = 1
    market: str | None = None
    while len(parts) >= 2:
        tail = parts[-1]
        low = tail.lower().replace(" ", "")
        is_market = False
        try:
            resolve_market_key(tail)
            is_market = True
        except ValueError:
            pass
        if is_market and low not in ("",):
            # 若批次 token 也像数字但不在市场列表则走下面批次判断
            market = resolve_market_key(tail)
            parts = parts[:-1]
            continue
        if tail.isdigit() and 1 <= int(tail) <= 100:
            batch = int(tail)
            parts = parts[:-1]
            continue
        break
    return " ".join(parts), batch, market


_AH_HELP_TEXT = (
    "【魔兽世界拍卖行助手】默认市场：PvP·联盟（pvp-alliance）\n"
    "• /ah 物品名 [批次] —— 一次查【现价 + 自己做利润】（最推荐）\n"
    "• /ah price 物品名 [市场] —— 只查现价/涨跌与跨市场参考\n"
    "• /ah profit 名称 [批次] [市场]（或 /ah_profit）—— 详细配方材料与净利精算\n"
    "• /ah now 物品名 [批次] [市场]（或 /ah_now / /ahq）—— 同默认综合查询\n"
    "• /ah mprice 物品1,物品2 [市场]（或 /ah_cmp 物品1,物品2）—— 多物品并行比价（最多8个）\n"
    "• /ah trend 物品名 [市场] —— 近 7 天价格走势\n"
    "• /ah deals [市场] ｜ /ah markets —— 捡漏参考 / 12 个市场新鲜度\n"
    "市场可填别名（部落、中立、普通联盟、普通部落等）或 marketKey；不填一律默认 PvP 联盟。\n"
    "也可以直接 @ 机器人自然语言提问。数据来源：千岛拍卖行（快照约 10~20 分钟更新）。"
)


@command(
    "ah",
    alias={"物价", "wowah"},
    desc="魔兽世界拍卖行查询：/ah [price|profit|now|mprice|trend|deals|markets|help] ...（默认 PvP 联盟）",
)
async def ah_command(ctx: ModuleContext, event: Any, args: list[str]):
    """拍卖行主指令入口（默认市场 PvP 联盟，未指定时优先展示现价与制作利润）。"""
    raw_args = [str(a) for a in (args or [])]
    if not raw_args:
        yield event.plain_result(_AH_HELP_TEXT)
        return

    sub = raw_args[0].strip().lower()
    rest = raw_args[1:]
    try:
        service = _get_or_init_service(ctx)
        if sub in ("help", "帮助", "-h"):
            yield event.plain_result(_AH_HELP_TEXT)
        elif sub == "markets":
            data = await service.list_markets()
            yield event.plain_result(render_markets_text(data))
        elif sub in ("price", "p", "查价"):
            name, market = _parse_price_args(rest)
            if not name:
                yield event.plain_result("请提供物品名称，例如：/ah price 黑莲花 联盟")
                return
            data = await service.get_price(name, market)
            yield event.plain_result(render_price_text(data))
        elif sub in ("profit", "craft", "利润", "配方"):
            name, batch, market = _parse_profit_args(rest)
            if not name:
                yield event.plain_result(
                    "请提供配方或物品名称，例如：/ah profit 珍珠披风 1 联盟"
                )
                return
            data = await service.get_craft_calc(name, market, batch)
            yield event.plain_result(render_craft_text(data))
        elif sub in ("now", "all", "full", "综合", "行情"):
            name, batch, market = _parse_profit_args(rest)
            if not name:
                yield event.plain_result(
                    "用法：/ah now 物品名 [批次] [市场]，例如 /ah now 珍珠披风"
                )
                return
            data = await service.get_overview(name, market, batch)
            yield event.plain_result(_render_overview(data))
        elif sub in ("mprice", "mp", "batch", "比价", "多物品"):
            market: str | None = None
            items_text = " ".join(rest)
            # 末尾若是市场别名/键则拆出
            tail_parts = [p.strip() for p in rest if p.strip()]
            if tail_parts:
                try:
                    market = resolve_market_key(tail_parts[-1])
                    items_text = " ".join(tail_parts[:-1])
                except ValueError:
                    pass
            names = _split_item_names(items_text)
            data = await service.get_multi_price(names, market)
            yield event.plain_result(_render_multi(data))
        elif sub in ("trend", "history", "走势"):
            name, market = _parse_price_args(rest)
            if not name:
                yield event.plain_result("请提供物品名称，例如：/ah trend 黑莲花 联盟")
                return
            data = await service.get_history(name, market, "7d")
            yield event.plain_result(render_history_text(data))
        elif sub in ("deals", "捡漏"):
            market: str | None = None
            if rest:
                try:
                    market = resolve_market_key(rest[0], service.default_market)
                except ValueError:
                    market = None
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
            yield event.plain_result("\n".join(lines))
        else:
            # 未识别子命令时默认走「现价 + 制作利润」综合查询（支持 `/ah 珍珠披风`）
            name, batch, market = _parse_profit_args(raw_args)
            if not name:
                yield event.plain_result(_AH_HELP_TEXT)
                return
            data = await service.get_overview(name, market, batch)
            yield event.plain_result(_render_overview(data))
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
    name, market = _parse_price_args([str(a) for a in (args or [])])
    if not name:
        yield event.plain_result(
            "用法：/ah_price 物品名 [市场]，例如 /ah_price 珍珠披风 联盟"
        )
        return
    try:
        service = _get_or_init_service(ctx)
        data = await service.get_price(name, market)
        yield event.plain_result(render_price_text(data))
    except MarketAPIError as exc:
        yield event.plain_result(f"❌ 行情接口暂时不可用：{exc}")


@command(
    "ah_profit",
    alias={"配方利润"},
    desc="计算制作材料与利润：/ah_profit <物品或配方名> [批次] [市场]",
)
async def ah_profit_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷利润精算指令。"""
    name, batch, market = _parse_profit_args([str(a) for a in (args or [])])
    if not name:
        yield event.plain_result(
            "用法：/ah_profit 物品或配方名 [批次] [市场]，例如 /ah_profit 月布 10 联盟"
        )
        return
    try:
        service = _get_or_init_service(ctx)
        data = await service.get_craft_calc(name, market, batch)
        yield event.plain_result(render_craft_text(data))
    except MarketAPIError as exc:
        yield event.plain_result(f"❌ 行情接口暂时不可用：{exc}")


@command(
    "ah_now",
    alias={"ahq", "物价利润"},
    desc="一次查现价与制作利润（默认 PvP 联盟）：/ah_now <物品名> [批次] [市场]",
)
async def ah_now_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷综合查询指令（并行查价格与配方精算）。"""
    name, batch, market = _parse_profit_args([str(a) for a in (args or [])])
    if not name:
        yield event.plain_result(
            "用法：/ah_now 物品名 [批次] [市场]，例如 /ah_now 珍珠披风"
        )
        return
    try:
        service = _get_or_init_service(ctx)
        data = await service.get_overview(name, market, batch)
        yield event.plain_result(_render_overview(data))
    except MarketAPIError as exc:
        yield event.plain_result(f"❌ 行情接口暂时不可用：{exc}")


@command(
    "ah_cmp",
    alias={"比价"},
    desc="并行批量比价：/ah_cmp 物品1,物品2 [市场]（默认 PvP 联盟）",
)
async def ah_cmp_command(ctx: ModuleContext, event: Any, args: list[str]):
    """快捷多物品并行比价指令。"""
    parts = [str(a).strip() for a in (args or []) if str(a).strip()]
    market: str | None = None
    if parts:
        try:
            market = resolve_market_key(parts[-1])
            parts = parts[:-1]
        except ValueError:
            pass
    names = _split_item_names(" ".join(parts))
    try:
        service = _get_or_init_service(ctx)
        data = await service.get_multi_price(names, market)
        yield event.plain_result(_render_multi(data))
    except MarketAPIError as exc:
        yield event.plain_result(f"❌ 行情接口暂时不可用：{exc}")
