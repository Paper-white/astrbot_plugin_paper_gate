"""拍卖行 LLM 工具封装：基于 AstrBot FunctionTool 暴露给大脑工具循环。

工具实例每次按当前事件新建，不修改任何全局 tool.active 或框架工具注册表。
"""

from __future__ import annotations

import json
from typing import Any

from astrbot.core.agent.tool import FunctionTool

from .service import WowMarketService

_TOOL_RULES = (
    "\n【使用与回答铁律】1. 返回的 *Text 字段是已换算好的中文金额/百分比，直接引用，不要自行换算铜币。"
    "2. 配方净利必须使用返回的 netPerUnit（已扣拍卖行费用），严禁用成品价减材料成本重算。"
    "3. 回答必须说明市场名称、数据来源为千岛拍卖行，并参考 freshness 说明数据为几分钟前快照。"
    "4. 若 warnings 非空或返回 ok=false，必须如实告知用户风险或失败原因，禁止编造价格。"
)


class _WowMarketTool(FunctionTool):
    """绑定一次请求与 WowMarketService 的轻量工具（handler=None，走 call 方法）。"""

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        callback: Any,
        *,
        timeout: float = 25.0,
    ) -> None:
        super().__init__(
            name=name,
            description=description,
            parameters=parameters,
            execution_timeout=timeout,
        )
        self._callback = callback

    async def call(self, context: Any, **kwargs: Any) -> str:
        try:
            result = await self._callback(**kwargs)
        except Exception as exc:  # 工具边界兜底，返回可读错误给模型转述
            result = {
                "ok": False,
                "errorType": "internal_error",
                "error": f"行情工具执行异常：{type(exc).__name__}: {exc}",
            }
        return json.dumps(result, ensure_ascii=False, default=str)


def build_market_tools(service: WowMarketService) -> list[FunctionTool]:
    """构建拍卖行 4 个高层工具列表（每次调用返回新实例）。"""
    mk_prop = {
        "type": "string",
        "description": (
            f"市场标识（marketKey 如 {service.default_market}，或中文别名如 联盟/部落/普通联盟）；"
            f"用户未指定时可省略，默认使用 {service.default_market}"
        ),
        "default": "",
    }

    tools: list[FunctionTool] = [
        _WowMarketTool(
            name="wow_ah_price",
            description=(
                "查询魔兽世界物品在千岛拍卖行的当前最低挂价、在售数量、24h 涨跌，并支持与其他市场比价。"
                "例如用户问「某物品多少钱」「以 PvP 联盟为基准对比部落价格」时调用。"
                + _TOOL_RULES
            ),
            parameters={
                "type": "object",
                "properties": {
                    "item_name": {
                        "type": "string",
                        "description": "物品中文名称或关键词，如 黑莲花、珍珠披风",
                    },
                    "market_key": mk_prop,
                    "compare_market_keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "需要额外对比的其他市场列表（如 ['pvp-horde'] 或 ['部落']），最多 5 个，可不填",
                    },
                },
                "required": ["item_name"],
            },
            callback=lambda item_name, market_key="", compare_market_keys=None: (
                service.get_price(item_name, market_key or None, compare_market_keys)
            ),
        ),
        _WowMarketTool(
            name="wow_ah_craft_calc",
            description=(
                "精算制作某配方/物品所需的完整材料、材料总成本、单件净利与批次总利润（自动判断半成品自制还是直购）。"
                "例如用户问「自己做利润多少」「做 N 次某配方要哪些材料」时调用。"
                + _TOOL_RULES
            ),
            parameters={
                "type": "object",
                "properties": {
                    "recipe_or_item_name": {
                        "type": "string",
                        "description": "配方名或成品物品名，如 月布、珍珠披风",
                    },
                    "market_key": mk_prop,
                    "batch_count": {
                        "type": "integer",
                        "description": "制作批次数（1 表示做 1 次），范围 1~100",
                        "default": 1,
                    },
                },
                "required": ["recipe_or_item_name"],
            },
            callback=lambda recipe_or_item_name, market_key="", batch_count=1: (
                service.get_craft_calc(
                    recipe_or_item_name, market_key or None, batch_count
                )
            ),
        ),
        _WowMarketTool(
            name="wow_ah_history",
            description="查询物品近 24 小时 / 7 天 / 30 天历史价格走势区间统计（最高、最低、区间涨跌）。"
            + _TOOL_RULES,
            parameters={
                "type": "object",
                "properties": {
                    "item_name": {"type": "string", "description": "物品中文名称"},
                    "market_key": mk_prop,
                    "range": {
                        "type": "string",
                        "enum": ["24h", "7d", "30d"],
                        "description": "时间范围，默认 7d",
                        "default": "7d",
                    },
                },
                "required": ["item_name"],
            },
            callback=lambda item_name, market_key="", range="7d": service.get_history(
                item_name, market_key or None, range
            ),
        ),
        _WowMarketTool(
            name="wow_ah_opportunities",
            description=(
                "查看拍卖行捡漏折扣榜（deals）、经异常过滤的涨幅榜（gainers）或制造业利润参考榜（craft_profits）。"
                + _TOOL_RULES
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["deals", "gainers", "craft_profits"],
                        "description": "榜单类型：deals=捡漏，gainers=涨幅，craft_profits=制造利润，默认 deals",
                        "default": "deals",
                    },
                    "market_key": mk_prop,
                    "limit": {
                        "type": "integer",
                        "description": "返回前多少条，1~20，默认 5",
                        "default": 5,
                    },
                },
                "required": [],
            },
            callback=lambda kind="deals", market_key="", limit=5: (
                service.get_opportunities(kind, market_key or None, limit)
            ),
        ),
    ]
    return tools
