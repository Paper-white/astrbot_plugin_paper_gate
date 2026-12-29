"""魔兽世界拍卖行领域纯函数：单位格式化、市场别名、材料展开与异常过滤。

本文件不做任何网络或文件 IO，所有函数均可离线确定性测试。
"""

from __future__ import annotations

from typing import Any, overload

BASE_URL = "https://qiandao.com/wow-auction-web/v1"
DATA_SOURCE_LABEL = "千岛拍卖行（qiandao.com/wow-market）"

VALID_MARKET_KEYS: tuple[str, ...] = (
    "normal-alliance",
    "normal-horde",
    "normal-neutral",
    "pvp-alliance",
    "pvp-horde",
    "pvp-neutral",
    "rp-alliance",
    "rp-horde",
    "rp-neutral",
    "rp-pvp-alliance",
    "rp-pvp-horde",
    "rp-pvp-neutral",
)

MARKET_DISPLAY_NAMES: dict[str, str] = {
    "normal-alliance": "普通 · 联盟",
    "normal-horde": "普通 · 部落",
    "normal-neutral": "普通 · 中立",
    "pvp-alliance": "PvP · 联盟",
    "pvp-horde": "PvP · 部落",
    "pvp-neutral": "PvP · 中立",
    "rp-alliance": "RP · 联盟",
    "rp-horde": "RP · 部落",
    "rp-neutral": "RP · 中立",
    "rp-pvp-alliance": "RP-PvP · 联盟",
    "rp-pvp-horde": "RP-PvP · 部落",
    "rp-pvp-neutral": "RP-PvP · 中立",
}

_MARKET_ALIASES: dict[str, str] = {
    "联盟": "pvp-alliance",
    "pvp联盟": "pvp-alliance",
    "pvp·联盟": "pvp-alliance",
    "部落": "pvp-horde",
    "pvp部落": "pvp-horde",
    "pvp·部落": "pvp-horde",
    "中立": "pvp-neutral",
    "pvp中立": "pvp-neutral",
    "pvp·中立": "pvp-neutral",
    "普通联盟": "normal-alliance",
    "普通·联盟": "normal-alliance",
    "普通部落": "normal-horde",
    "普通·部落": "normal-horde",
    "普通中立": "normal-neutral",
    "普通·中立": "normal-neutral",
    "rp联盟": "rp-alliance",
    "rp·联盟": "rp-alliance",
    "rp部落": "rp-horde",
    "rp·部落": "rp-horde",
    "rp中立": "rp-neutral",
    "rp·中立": "rp-neutral",
}


def resolve_market_key(raw: Any, default: str = "pvp-alliance") -> str:
    """把市场键或中文别名解析为合法 marketKey。

    Args:
        raw: 用户输入的市场标识，允许为空表示使用 default。
        default: 默认市场键（也允许是中文别名）。

    Returns:
        规范化后的合法 marketKey。

    Raises:
        ValueError: 市场标识不在支持的 12 个市场之内。
    """
    text = str(raw or "").strip().lower().replace(" ", "")
    if not text:
        text = str(default or "pvp-alliance").strip().lower().replace(" ", "")
    if text in VALID_MARKET_KEYS:
        return text
    if text in _MARKET_ALIASES:
        return _MARKET_ALIASES[text]
    raise ValueError(
        f"未知市场「{raw}」，可选：{', '.join(VALID_MARKET_KEYS)}"
        "（也可用别名：联盟、部落、中立、普通联盟、普通部落等）"
    )


def fmt_copper(copper: int | float | None) -> str:
    """把铜币格式化为「金 / 银」中文可读文本（保留原始整数给模型核对）。"""
    if copper is None:
        return "无报价"
    total_copper = int(round(copper))
    sign = "-" if total_copper < 0 else ""
    abs_c = abs(total_copper)
    if abs_c >= 10000:
        # 大于等于 1 金时四舍五入到银，避免「7金47银77铜」过长
        silver_rounded = int(round(abs_c / 100))
        gold, silver = divmod(silver_rounded, 100)
        return f"{sign}{gold}金{silver}银" if silver else f"{sign}{gold}金"
    silver, cop = divmod(abs_c, 100)
    if silver > 0:
        text = f"{silver}.{cop:02d}银" if cop else f"{silver}银"
        return f"{sign}{text}"
    return f"{sign}{cop}铜"


def fmt_bp(bp: int | float | None) -> str:
    """把万分比（Bp）格式化为带正负号的百分比文本（如 164 → +1.64%）。"""
    if bp is None:
        return "无数据"
    return f"{bp / 100:+.2f}%"


@overload
def parse_int(value: Any, default: int = 0) -> int: ...


@overload
def parse_int(value: Any, default: None) -> int | None: ...


def parse_int(value: Any, default: int | None = 0) -> int | None:
    """安全整数转换，失败返回 default。"""
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def flatten_materials(materials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """递归展开 `chosenSource == "craft"` 的 children，汇总最底层原材料数量。

    Returns:
        按 itemId 聚合后的列表，每项含 `itemId`、`nameCn`、`quantity`、`subtotalCopper`。
    """
    totals: dict[int, dict[str, Any]] = {}

    def _walk(nodes: list[dict[str, Any]]) -> None:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            children = node.get("children") or []
            if node.get("chosenSource") == "craft" and children:
                _walk(children)
                continue
            item = node.get("item") or {}
            iid = parse_int(item.get("itemId"), -1)
            entry = totals.setdefault(
                iid,
                {
                    "itemId": iid,
                    "nameCn": str(item.get("nameCn") or "未知材料"),
                    "quantity": 0,
                    "subtotalCopper": 0,
                },
            )
            entry["quantity"] += parse_int(node.get("quantity"), 0)
            entry["subtotalCopper"] += parse_int(node.get("subtotalCopper"), 0)

    _walk(materials or [])
    return list(totals.values())


def summarize_materials(materials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """生成简洁的直接材料摘要（含来源与格式化单价/小计）。"""
    source_label = {"ah": "拍卖行", "vendor": "商店", "craft": "自制"}
    out: list[dict[str, Any]] = []
    for m in materials or []:
        if not isinstance(m, dict):
            continue
        item = m.get("item") or {}
        src = str(m.get("chosenSource") or "ah")
        unit_cost = (
            m.get("ahUnitCost")
            if src == "ah"
            else m.get("vendorUnitCost")
            if src == "vendor"
            else m.get("craftUnitCost")
        )
        out.append(
            {
                "itemId": item.get("itemId"),
                "nameCn": item.get("nameCn"),
                "quantity": m.get("quantity"),
                "chosenSource": src,
                "sourceLabel": source_label.get(src, src),
                "unitCostCopper": unit_cost,
                "unitCostText": fmt_copper(unit_cost)
                if unit_cost is not None
                else None,
                "subtotalCopper": m.get("subtotalCopper"),
                "subtotalText": fmt_copper(m.get("subtotalCopper")),
            }
        )
    return out


def build_price_warnings(exact_metrics: dict[str, Any]) -> list[str]:
    """根据 exactMetrics 生成价格波动风险警告。"""
    warnings: list[str] = []
    guard = str(exact_metrics.get("priceGuard") or "")
    change_bp = exact_metrics.get("change24hBp")
    if guard and guard != "normal":
        warnings.append(
            f"价格保护标记 priceGuard={guard}（报价可能受限幅或异常波动影响）"
        )
    if change_bp is not None and abs(parse_int(change_bp)) >= 5000:
        warnings.append(f"24 小时涨跌幅较大（{fmt_bp(change_bp)}），请注意价格波动风险")
    if parse_int(exact_metrics.get("onsaleCount"), 0) <= 5:
        warnings.append("当前在售挂单很少（≤5 件），最低挂价代表性有限")
    return warnings


def is_suspicious_mover(row: dict[str, Any]) -> str | None:
    """判断涨跌榜条目是否为极端挂单/封顶噪声；可疑时返回原因字符串，否则返回 None。"""
    price = row.get("lowestPrice")
    baseline = row.get("baseline7d")
    change_bp = row.get("displayChangeBp", row.get("change24hBp"))
    if price is None or baseline is None:
        return "缺少现价或 7 日基准价"
    p = parse_int(price)
    b = parse_int(baseline)
    if b <= 10:
        return "7 日基准价过低，涨跌幅失真"
    if change_bp is not None and parse_int(change_bp) >= 20000:
        return "涨幅触及 200% 封顶上限，疑似异常挂单"
    if p < b and parse_int(change_bp or 0) > 0:
        return "现价低于基准价却显示上涨，字段口径异常"
    return None


def summarize_series_points(points: list[dict[str, Any]]) -> dict[str, Any]:
    """从历史价格点计算区间统计摘要（纯函数，不让 LLM 逐点口算）。"""
    valid = [
        p
        for p in (points or [])
        if isinstance(p, dict) and p.get("closePrice") is not None
    ]
    if not valid:
        return {"count": 0}
    first = valid[0]
    last = valid[-1]
    low_item = min(
        valid, key=lambda p: parse_int(p.get("lowPrice", p.get("lowestPrice")), 0)
    )
    high_item = max(
        valid, key=lambda p: parse_int(p.get("highPrice", p.get("lowestPrice")), 0)
    )
    open_c = parse_int(first.get("openPrice", first.get("closePrice")))
    close_c = parse_int(last.get("closePrice"))
    change_bp = round((close_c - open_c) / open_c * 10000) if open_c > 0 else None
    sampled = valid
    if len(valid) > 10:
        step = len(valid) / 10
        sampled = [valid[int(i * step)] for i in range(10)] + [valid[-1]]
    return {
        "count": len(valid),
        "firstLabel": first.get("label"),
        "lastLabel": last.get("label"),
        "openCopper": open_c,
        "openText": fmt_copper(open_c),
        "closeCopper": close_c,
        "closeText": fmt_copper(close_c),
        "changeBp": change_bp,
        "changeText": fmt_bp(change_bp),
        "highestCopper": parse_int(
            high_item.get("highPrice", high_item.get("lowestPrice"))
        ),
        "highestText": fmt_copper(
            high_item.get("highPrice", high_item.get("lowestPrice"))
        ),
        "highestLabel": high_item.get("label"),
        "lowestCopper": parse_int(
            low_item.get("lowPrice", low_item.get("lowestPrice"))
        ),
        "lowestText": fmt_copper(low_item.get("lowPrice", low_item.get("lowestPrice"))),
        "lowestLabel": low_item.get("label"),
        "sampledPoints": [
            {
                "label": p.get("label"),
                "closeText": fmt_copper(p.get("closePrice")),
                "closePriceCopper": parse_int(p.get("closePrice")),
            }
            for p in sampled
        ],
    }
