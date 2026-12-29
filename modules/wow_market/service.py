"""拍卖行查询编排服务：名称解析消歧、报价/比价/配方精算/走势/机会聚合。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .client import MarketAPIClient, MarketAPIError
from .domain import (
    DATA_SOURCE_LABEL,
    MARKET_DISPLAY_NAMES,
    build_price_warnings,
    flatten_materials,
    fmt_bp,
    fmt_copper,
    is_suspicious_mover,
    parse_int,
    resolve_market_key,
    summarize_materials,
    summarize_series_points,
)

logger = logging.getLogger("paper_gate.wow_market.service")

_PROFESSION_NAMES = {
    1: "炼金术",
    2: "裁缝",
    3: "锻造",
    4: "制皮",
    5: "附魔",
    6: "工程",
    7: "珠宝",
    8: "铭文",
}


class WowMarketService:
    """面向指令与 LLM 工具的统一行情查询门面。"""

    def __init__(
        self,
        client: MarketAPIClient,
        *,
        default_market: str = "pvp-alliance",
    ) -> None:
        self.client = client
        self.default_market = resolve_market_key(default_market)
        self._server_time_offset_ms: int | None = None

    def _normalize_market(self, raw: Any) -> str:
        return resolve_market_key(raw, self.default_market)

    def _market_label(self, market_key: str) -> str:
        return f"{MARKET_DISPLAY_NAMES.get(market_key, market_key)}（{market_key}）"

    async def list_markets(self) -> dict[str, Any]:
        """返回 12 个市场列表及最新鲜度（来自 /markets 缓存）。"""
        data = await self.client.get("/markets")
        self._server_time_offset_ms = parse_int(data.get("serverTimeMs"), 0) or None
        rows = []
        for m in data.get("markets") or []:
            if not isinstance(m, dict):
                continue
            mk = str(m.get("marketKey") or "")
            rows.append(
                {
                    "marketKey": mk,
                    "displayName": MARKET_DISPLAY_NAMES.get(
                        mk, m.get("displayName") or mk
                    ),
                    "ageSec": m.get("ageSec"),
                    "freshnessStatus": m.get("freshnessStatus"),
                }
            )
        return {
            "ok": True,
            "dataSource": DATA_SOURCE_LABEL,
            "markets": rows,
            "defaultMarket": self.default_market,
        }

    def _freshness_info(self, age_ms: int | None) -> dict[str, Any]:
        age_sec = round(age_ms / 1000) if age_ms is not None and age_ms >= 0 else None
        if age_sec is None:
            text = "扫描时间未知"
        elif age_sec < 60:
            text = "刚刚扫描（1 分钟内）"
        else:
            text = f"约 {age_sec // 60} 分钟前扫描"
        return {"ageSec": age_sec, "snapshotAgeText": text}

    def _estimate_age_ms(self, snapshot_ts_ms: Any) -> int | None:
        ts = parse_int(snapshot_ts_ms, 0)
        if ts <= 0:
            return None
        now_ms = int(time.time() * 1000)
        return max(0, now_ms - ts)

    async def _search(self, keyword: str, market_key: str) -> dict[str, Any]:
        """搜索物品与配方（直接走 client 的 TTL 缓存与并发单飞，不额外维护永不过期的字典）。"""
        return await self.client.get(
            "/search", params={"q": keyword.strip(), "m": market_key}
        )

    @staticmethod
    def _pick_unique_match(
        candidates: list[dict[str, Any]], keyword: str, id_field: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """优先精确同名；只有一个候选时直接命中；否则返回候选列表供澄清。"""
        if not candidates:
            return None, []
        exact = [
            c
            for c in candidates
            if str(c.get("nameCn") or "").strip() == keyword.strip()
        ]
        pool = exact or candidates
        # 同名不同 itemId（如多品质装备）仍视为歧义，返回前几个候选
        unique_ids = {c.get(id_field) for c in pool if c.get(id_field) is not None}
        if len(pool) == 1 or len(unique_ids) == 1:
            return pool[0], []
        return None, pool[:6]

    async def _resolve_item_or_recipe(
        self, name: str, market_key: str, prefer_recipe: bool
    ) -> dict[str, Any]:
        """把关键词解析为唯一 item 或 recipe；歧义时返回 `{ambiguous: True, candidates: ...}`。"""
        query = str(name or "").strip()
        if not query:
            return {
                "ok": False,
                "errorType": "bad_request",
                "error": "物品/配方名称不能为空",
            }
        try:
            found = await self._search(query, market_key)
        except MarketAPIError as exc:
            return {"ok": False, "errorType": "upstream_error", "error": str(exc)}

        items = [i for i in (found.get("items") or []) if isinstance(i, dict)]
        item_cands = [
            {
                "itemId": (i.get("item") or {}).get("itemId"),
                "nameCn": (i.get("item") or {}).get("nameCn"),
                "kind": "item",
                "lowestPriceText": fmt_copper(i.get("lowestPrice")),
            }
            for i in items
            if (i.get("item") or {}).get("itemId") is not None
        ]
        recipes = [r for r in (found.get("recipes") or []) if isinstance(r, dict)]
        recipe_cands = [
            {
                "recipeId": r.get("recipeId"),
                "nameCn": r.get("nameCn"),
                "kind": "recipe",
                "profession": r.get("profession"),
                "professionLabel": _PROFESSION_NAMES.get(
                    parse_int(r.get("profession")), str(r.get("profession") or "")
                ),
            }
            for r in recipes
            if r.get("recipeId") is not None
        ]

        if prefer_recipe and recipe_cands:
            picked, alts = self._pick_unique_match(recipes, query, "recipeId")
            if picked is None:
                return {
                    "ok": False,
                    "errorType": "ambiguous_recipe",
                    "ambiguous": True,
                    "query": query,
                    "message": "找到多个名称相近的配方，请补充更准确的名字",
                    "candidates": recipe_cands[:6],
                }
            return {
                "ok": True,
                "kind": "recipe",
                "recipeId": picked.get("recipeId"),
                "createdItemId": picked.get("createdItemId"),
                "nameCn": picked.get("nameCn"),
            }

        if item_cands and not prefer_recipe:
            # 非配方优先时若同名有多个不同物品 ID 仍需确认
            same_name_ids = {
                i.get("itemId") for i in item_cands if i.get("nameCn") == query
            }
            if len(same_name_ids) > 1:
                return {
                    "ok": False,
                    "errorType": "ambiguous_item",
                    "ambiguous": True,
                    "query": query,
                    "message": f"存在多个同名候选物品，请确认具体物品：「{query}」",
                    "candidates": item_cands[:6],
                }

        if not prefer_recipe:
            # 上游有时只在 recipes[] 里返回精确同名（如「月布」的成品月布 createdItemId=14342），
            # 而 items[] 全是「月布护腿」等模糊匹配。此时优先采用精确同名配方的产出物 ID。
            exact_recipe_items = [
                r
                for r in recipes
                if str(r.get("nameCn") or "").strip() == query.strip()
                and r.get("createdItemId")
            ]
            if exact_recipe_items:
                first_r = exact_recipe_items[0]
                return {
                    "ok": True,
                    "kind": "item",
                    "itemId": parse_int(first_r.get("createdItemId")),
                    "nameCn": str(first_r.get("nameCn") or query.strip()),
                    "exactNameMatch": True,
                }

        if item_cands and not prefer_recipe:
            # 优先返回与关键词完全同名的物品（上游搜索排序常把「恶魔布袍」等排在「恶魔布」前）
            exact_item = next(
                (i for i in item_cands if i.get("nameCn") == query.strip()),
                item_cands[0],
            )
            is_exact = str(exact_item.get("nameCn")) == query.strip()
            return {
                "ok": True,
                "kind": "item",
                "itemId": exact_item["itemId"],
                "nameCn": exact_item["nameCn"],
                "exactNameMatch": is_exact,
            }

        # prefer_recipe 但没搜到配方时，若搜到了同名物品则通过 relations 反查制作配方
        if prefer_recipe and item_cands:
            iid = item_cands[0]["itemId"]
            try:
                rel = await self.client.get(
                    f"/items/{iid}/relations", params={"m": market_key}
                )
            except MarketAPIError as exc:
                return {"ok": False, "errorType": "upstream_error", "error": str(exc)}
            crafted = rel.get("craftedBy") or []
            rcands = [
                {
                    "recipeId": c.get("recipeId"),
                    "nameCn": c.get("nameCn") or query,
                    "kind": "recipe",
                }
                for c in crafted
                if isinstance(c, dict) and c.get("recipeId") is not None
            ]
            if len(rcands) == 1:
                return {"ok": True, "kind": "recipe", **rcands[0]}
            if len(rcands) > 1:
                return {
                    "ok": False,
                    "errorType": "ambiguous_recipe",
                    "ambiguous": True,
                    "query": query,
                    "message": "该物品可由多个配方制作，请指定配方",
                    "candidates": rcands[:6],
                }

        return {
            "ok": False,
            "errorType": "not_found",
            "error": f"在 {self._market_label(market_key)} 未找到名称包含「{query}」的物品或配方",
        }

    async def get_price(
        self,
        item_name: str,
        market_key: str | None = None,
        compare_market_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """查询物品最低价/在售量/涨跌与跨市场比价。"""
        try:
            mk = self._normalize_market(market_key)
        except ValueError as exc:
            return {"ok": False, "errorType": "bad_market", "error": str(exc)}

        resolved = await self._resolve_item_or_recipe(
            item_name, mk, prefer_recipe=False
        )
        if not resolved.get("ok"):
            # 若搜到的是配方而非物品，补充提示可改查配方利润
            if resolved.get("errorType") == "not_found":
                try:
                    s = await self._search(str(item_name or "").strip(), mk)
                    if s.get("recipes"):
                        resolved["hint"] = (
                            "该关键词命中的是配方，想算制作利润请用 wow_ah_craft_calc 或 /ah profit"
                        )
                except MarketAPIError:
                    pass
            resolved["marketKey"] = mk
            return resolved

        iid = resolved["itemId"]
        name_cn = resolved.get("nameCn") or str(item_name)
        try:
            detail = await self.client.get(f"/items/{iid}", params={"m": mk})
        except MarketAPIError as exc:
            return {
                "ok": False,
                "errorType": "upstream_error",
                "error": str(exc),
                "marketKey": mk,
            }

        em = detail.get("exactMetrics") or {}
        lowest = em.get("lowestPrice")
        onsale = em.get("onsaleCount")
        change_bp = em.get("change24hBp")
        snapshot_ts = em.get("quoteSnapshotTsMs") or em.get("snapshotTsMs")
        fresh = self._freshness_info(self._estimate_age_ms(snapshot_ts))
        item_obj = detail.get("item") or {}
        if item_obj.get("nameCn"):
            name_cn = item_obj["nameCn"]

        # 跨市场矩阵
        matrix = {
            str(c.get("marketKey")): c
            for c in (detail.get("crossMarketMatrix") or [])
            if isinstance(c, dict) and c.get("marketKey")
        }
        compare_list: list[dict[str, Any]] = []
        targets: list[str] = []
        if compare_market_keys:
            for raw_mk in compare_market_keys[:5]:
                try:
                    tmk = self._normalize_market(raw_mk)
                except ValueError:
                    continue
                if tmk != mk and tmk not in targets:
                    targets.append(tmk)

        # 不在跨市场矩阵里的目标市场并发拉取详情，避免串行等待拉长响应时间
        missing_targets = [
            tmk for tmk in targets if matrix.get(tmk) is None and tmk != mk
        ]

        async def _fetch_market_row(tmk: str) -> dict[str, Any]:
            try:
                tdet = await self.client.get(f"/items/{iid}", params={"m": tmk})
            except MarketAPIError:
                return {}
            tem = tdet.get("exactMetrics") or {}
            return {
                "lowestPrice": tem.get("lowestPrice"),
                "onsaleCount": tem.get("onsaleCount"),
            }

        fetched_rows = (
            dict(
                zip(
                    missing_targets,
                    await asyncio.gather(
                        *(_fetch_market_row(tmk) for tmk in missing_targets)
                    ),
                    strict=True,
                )
            )
            if missing_targets
            else {}
        )

        for tmk in targets:
            row = matrix.get(tmk)
            if row is None and tmk != mk:
                row = fetched_rows.get(tmk, {})
            row = row or {}
            t_low = row.get("lowestPrice")
            diff = (
                (parse_int(t_low) - parse_int(lowest))
                if (t_low is not None and lowest is not None)
                else None
            )
            compare_list.append(
                {
                    "marketKey": tmk,
                    "displayName": MARKET_DISPLAY_NAMES.get(tmk, tmk),
                    "lowestPriceCopper": parse_int(t_low)
                    if t_low is not None
                    else None,
                    "lowestPriceText": fmt_copper(t_low),
                    "onsaleCount": row.get("onsaleCount"),
                    "diffVsBaseCopper": diff,
                    "diffVsBaseText": (
                        ("+" if diff >= 0 else "-") + fmt_copper(abs(diff)).lstrip("-")
                    )
                    if diff is not None
                    else "无",
                }
            )

        # 基准市场自身跨市场其他报价（最多取另外 3 个有货的 PVP/常用市场用于参考）
        other_markets_brief = []
        if not compare_list:
            for k, row in matrix.items():
                if k == mk or row.get("lowestPrice") is None:
                    continue
                other_markets_brief.append(
                    {
                        "marketKey": k,
                        "displayName": MARKET_DISPLAY_NAMES.get(k, k),
                        "lowestPriceText": fmt_copper(row.get("lowestPrice")),
                        "onsaleCount": row.get("onsaleCount"),
                    }
                )
            other_markets_brief = other_markets_brief[:6]

        warnings = build_price_warnings(em)
        is_exact = resolved.get("exactNameMatch", name_cn == str(item_name).strip())
        if not is_exact:
            warnings.append(
                f"关键词「{item_name}」未找到完全同名物品，当前展示的是最接近的匹配「{name_cn}」（若非你要的物品请用精确全名查询）"
            )
        return {
            "ok": True,
            "itemId": iid,
            "nameCn": name_cn,
            "queryKeyword": str(item_name),
            "isExactNameMatch": is_exact,
            "marketKey": mk,
            "marketLabel": self._market_label(mk),
            "lowestPriceCopper": lowest,
            "lowestPriceText": fmt_copper(lowest),
            "onsaleCount": onsale,
            "change24hBp": change_bp,
            "change24hText": fmt_bp(change_bp),
            "priceGuard": em.get("priceGuard"),
            "warnings": warnings,
            "compareMarkets": compare_list,
            "otherMarketsBrief": other_markets_brief,
            "freshness": fresh,
            "dataSource": DATA_SOURCE_LABEL,
        }

    async def get_craft_calc(
        self,
        recipe_or_item_name: str,
        market_key: str | None = None,
        batch_count: int = 1,
    ) -> dict[str, Any]:
        """查询配方完整材料与制作利润精算。"""
        try:
            mk = self._normalize_market(market_key)
        except ValueError as exc:
            return {"ok": False, "errorType": "bad_market", "error": str(exc)}

        batch = max(1, min(100, parse_int(batch_count, 1)))
        resolved = await self._resolve_item_or_recipe(
            recipe_or_item_name, mk, prefer_recipe=True
        )
        if not resolved.get("ok"):
            resolved["marketKey"] = mk
            return resolved

        rid = parse_int(resolved.get("recipeId"), 0)
        try:
            data = await self.client.post(
                f"/crafting/recipes/{rid}/calc",
                {"marketKey": mk, "intermediateMode": "smart", "batchCount": batch},
            )
        except MarketAPIError as exc:
            return {
                "ok": False,
                "errorType": "upstream_error",
                "error": str(exc),
                "marketKey": mk,
            }

        rec = data.get("recipe") or {}
        materials = rec.get("materials") or []
        direct_mats = summarize_materials(materials)
        flat_mats_raw = flatten_materials(materials)
        flat_mats = [
            {
                "itemId": m["itemId"],
                "nameCn": m["nameCn"],
                "quantity": m["quantity"],
                "subtotalCopper": m["subtotalCopper"],
                "subtotalText": fmt_copper(m["subtotalCopper"]),
            }
            for m in flat_mats_raw
        ]

        mat_cost = rec.get("materialCost")
        lowest = rec.get("productLowestPrice")
        net_per_unit = parse_int(rec.get("netPerUnit"), None)
        profit_bp = rec.get("profitRateBp")
        expected_units = rec.get("expectedUnits")
        net_total = parse_int(rec.get("netTotal"), None)
        if net_total is None and net_per_unit is not None:
            try:
                net_total = round(net_per_unit * float(expected_units or batch))
            except (TypeError, ValueError, OverflowError):
                net_total = net_per_unit * batch

        warnings: list[str] = []
        if (
            parse_int(rec.get("profitRateBp"), 0) >= 20000
            or parse_int(rec.get("profitRateBp"), 0) <= -5000
        ):
            warnings.append(
                "纸面利润率极高或极低，可能受最低挂价偏离真实成交价影响，请注意流动性风险"
            )
        if net_total is not None and net_total > 0 and lowest is not None:
            warnings.append(
                "成品价格按当前最低挂价估算，大批量出货可能需要降价，实际收益受销量限制"
            )

        # 取首个材料报价时间戳估算快照年龄
        fresh = self._freshness_info(None)
        for m in materials:
            if isinstance(m, dict) and m.get("quoteTsMs"):
                fresh = self._freshness_info(self._estimate_age_ms(m.get("quoteTsMs")))
                break

        name_cn = (
            (rec.get("createdItem") or {}).get("nameCn")
            or rec.get("nameCn")
            or resolved.get("nameCn")
        )
        conclusion = (
            "暂无净利数据，无法判断盈亏"
            if net_total is None
            else "按当前最低挂价估算：制作有正收益"
            if net_total > 0
            else "按当前最低挂价估算：制作亏损，直接买成品更划算"
            if net_total < 0
            else "按当前最低挂价估算：基本持平（利润为零）"
        )

        return {
            "ok": True,
            "recipeId": rec.get("recipeId", rid),
            "createdItemId": parse_int(
                (rec.get("createdItem") or {}).get("itemId")
                or rec.get("createdItemId")
                or resolved.get("createdItemId")
            )
            or None,
            "nameCn": name_cn,
            "professionLabel": _PROFESSION_NAMES.get(
                parse_int(rec.get("profession")), str(rec.get("profession") or "")
            ),
            "marketKey": mk,
            "marketLabel": self._market_label(mk),
            "batchCount": batch,
            "expectedUnits": expected_units or str(batch),
            "materialCostCopper": mat_cost,
            "materialCostText": fmt_copper(mat_cost),
            "productLowestPriceCopper": lowest,
            "productLowestPriceText": fmt_copper(lowest),
            "netPerUnitCopper": net_per_unit,
            "netPerUnitText": fmt_copper(net_per_unit),
            "netTotalCopper": net_total,
            "netTotalText": fmt_copper(net_total),
            "profitRateBp": profit_bp,
            "profitRateText": fmt_bp(profit_bp),
            "hasVendorMaterial": bool(rec.get("hasVendorMaterial")),
            "materials": direct_mats,
            "baseMaterials": flat_mats,
            "conclusion": conclusion,
            "warnings": warnings,
            "calcRule": "批次净利优先取接口 netTotal，缺失时按单件净利与预计产出估算；已扣拍卖行费用，请勿用售价减材料成本重算",
            "freshness": fresh,
            "dataSource": DATA_SOURCE_LABEL,
        }

    async def get_overview(
        self,
        item_name: str,
        market_key: str | None = None,
        batch_count: int = 1,
    ) -> dict[str, Any]:
        """并发聚合物品当前报价与制作利润，一次回答「多少钱 + 自己做赚不赚」。

        Args:
            item_name: 物品或配方名称。
            market_key: 市场标识或别名，缺省用默认市场。
            batch_count: 制作批次数量。

        Returns:
            聚合后的行情与制作精算字典；两者均失败时返回价格查询的失败结果。
        """
        try:
            mk = self._normalize_market(market_key)
        except ValueError as exc:
            return {"ok": False, "errorType": "bad_market", "error": str(exc)}
        price_result, craft_result = await asyncio.gather(
            self.get_price(item_name, mk),
            self.get_craft_calc(item_name, mk, batch_count),
        )
        if not price_result.get("ok") and not craft_result.get("ok"):
            return price_result

        price_ok = bool(price_result.get("ok"))
        craft_ok = bool(craft_result.get("ok"))
        craft: dict[str, Any] | None = craft_result if craft_ok else None
        craft_note = ""
        if (
            price_ok
            and craft
            and craft.get("createdItemId")
            and price_result.get("itemId")
            and craft["createdItemId"] != parse_int(price_result["itemId"])
        ):
            craft = None
            craft_note = (
                "配方成品与报价物品 ID 不一致，未合并制作利润，请使用准确全名查询"
            )
        elif not craft_ok:
            if craft_result.get("ambiguous"):
                craft_note = (
                    "找到多个候选配方，无法确定唯一配方计算利润，不影响上方价格展示："
                    + (craft_result.get("message") or "请补充更准确的配方名称")
                )
            else:
                craft_note = (
                    craft_result.get("error")
                    or craft_result.get("message")
                    or "该物品未找到可制作的配方或不可直接制作"
                )

        price_part = price_result if price_ok else None
        warnings: list[str] = []
        for src in (price_part, craft):
            for w in (src or {}).get("warnings") or []:
                if w and w not in warnings:
                    warnings.append(w)

        fresh = (price_part or {}).get("freshness") or (craft or {}).get("freshness")
        return {
            "ok": True,
            "nameCn": (price_part or {}).get("nameCn")
            or (craft or {}).get("nameCn")
            or str(item_name),
            "itemId": (price_part or {}).get("itemId"),
            "recipeId": (craft or {}).get("recipeId"),
            "marketKey": mk,
            "marketLabel": self._market_label(mk),
            "price": price_part,
            "craft": craft,
            "craftNote": craft_note,
            "warnings": warnings,
            "freshness": fresh,
            "dataSource": DATA_SOURCE_LABEL,
        }

    async def get_multi_price(
        self, item_names: list[str], market_key: str | None = None
    ) -> dict[str, Any]:
        """并发批量查询多个物品的当前价格。

        Args:
            item_names: 物品名称列表（自动去空白、去重并截断到最多 8 个）。
            market_key: 市场标识或别名，缺省用默认市场。

        Returns:
            批量查价结果字典，单项失败原样保留在 results 中。
        """
        try:
            mk = self._normalize_market(market_key)
        except ValueError as exc:
            return {"ok": False, "errorType": "bad_market", "error": str(exc)}

        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in item_names or []:
            name = str(raw or "").strip()
            if name and name not in seen:
                seen.add(name)
                cleaned.append(name)
        if not cleaned:
            return {
                "ok": False,
                "error": "请至少提供一个物品名称",
                "errorType": "bad_request",
            }

        truncated = len(cleaned) > 8
        names = cleaned[:8]
        results = await asyncio.gather(*(self.get_price(n, market_key) for n in names))
        return {
            "ok": True,
            "marketKey": mk,
            "marketLabel": self._market_label(mk),
            "results": list(results),
            "truncated": truncated,
            "dataSource": DATA_SOURCE_LABEL,
        }

    async def get_history(
        self,
        item_name: str,
        market_key: str | None = None,
        range_key: str = "7d",
    ) -> dict[str, Any]:
        """查询物品历史价格走势并返回区间统计。"""
        try:
            mk = self._normalize_market(market_key)
        except ValueError as exc:
            return {"ok": False, "errorType": "bad_market", "error": str(exc)}
        rk = str(range_key or "7d").strip().lower()
        if rk not in ("24h", "7d", "30d"):
            rk = "7d"
        resolution = {"24h": "1h", "7d": "1d", "30d": "1d"}[rk]

        resolved = await self._resolve_item_or_recipe(
            item_name, mk, prefer_recipe=False
        )
        if not resolved.get("ok"):
            resolved["marketKey"] = mk
            return resolved
        iid = resolved["itemId"]
        try:
            sdata = await self.client.get(
                f"/items/{iid}/series",
                params={"m": mk, "range": rk, "resolution": resolution},
            )
        except MarketAPIError as exc:
            return {
                "ok": False,
                "errorType": "upstream_error",
                "error": str(exc),
                "marketKey": mk,
            }

        summary = summarize_series_points(sdata.get("points") or [])
        name_cn = str(resolved.get("nameCn") or "")
        is_exact = resolved.get("exactNameMatch", name_cn == str(item_name).strip())
        return {
            "ok": True,
            "itemId": iid,
            "nameCn": name_cn,
            "queryKeyword": str(item_name),
            "isExactNameMatch": is_exact,
            "matchNote": (
                ""
                if is_exact
                else f"注意：未找到完全同名「{item_name}」，当前走势对应的是物品「{name_cn}」"
            ),
            "marketKey": mk,
            "marketLabel": self._market_label(mk),
            "range": rk,
            "resolution": resolution,
            "baseline7dCopper": sdata.get("baseline7d"),
            "baseline7dText": fmt_copper(sdata.get("baseline7d")),
            "summary": summary,
            "dataSource": DATA_SOURCE_LABEL,
        }

    async def get_opportunities(
        self,
        kind: str = "deals",
        market_key: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        """查询捡漏 / 涨跌榜 / 制造业利润参考（带异常过滤）。"""
        try:
            mk = self._normalize_market(market_key)
        except ValueError as exc:
            return {"ok": False, "errorType": "bad_market", "error": str(exc)}
        k = str(kind or "deals").strip().lower()
        top_n = max(1, min(20, parse_int(limit, 5)))
        notes = [
            "挂单最低价为瞬时快照，低流动性物品未必能按此价成交",
            "仅供参考，不构成收益保证；数据来源：" + DATA_SOURCE_LABEL,
        ]

        try:
            if k == "deals":
                data = await self.client.get("/deals", params={"m": mk})
                rows = []
                for r in (data.get("rows") or [])[: max(top_n * 2, top_n)]:
                    if not isinstance(r, dict):
                        continue
                    item = r.get("item") or {}
                    rows.append(
                        {
                            "itemId": item.get("itemId"),
                            "nameCn": item.get("nameCn"),
                            "unitPriceText": fmt_copper(r.get("unitPrice")),
                            "baseline7dText": fmt_copper(r.get("baseline7d")),
                            "discountText": f"{parse_int(r.get('discountBp')) / 100:.2f}%",
                            "stackQty": r.get("stackQty"),
                            "estNetProfitText": fmt_copper(r.get("estNetProfit")),
                        }
                    )
                notes.append(
                    "折扣相对 7 日基准价计算，estNetProfit 为整组预估净利，购买前请核实该物品成交量"
                )
                return {
                    "ok": True,
                    "kind": k,
                    "marketKey": mk,
                    "marketLabel": self._market_label(mk),
                    "rows": rows[:top_n],
                    "filteredOutCount": 0,
                    "notes": notes,
                    "dataSource": DATA_SOURCE_LABEL,
                }

            if k == "gainers":
                data = await self.client.get(f"/markets/{mk}/movers")
                clean: list[dict[str, Any]] = []
                filtered = 0
                for r in data.get("gainers") or []:
                    if not isinstance(r, dict):
                        continue
                    reason = is_suspicious_mover(r)
                    if reason:
                        filtered += 1
                        continue
                    item = r.get("item") or {}
                    clean.append(
                        {
                            "itemId": item.get("itemId"),
                            "nameCn": item.get("nameCn"),
                            "lowestPriceText": fmt_copper(r.get("lowestPrice")),
                            "baseline7dText": fmt_copper(r.get("baseline7d")),
                            "changeText": fmt_bp(r.get("displayChangeBp")),
                        }
                    )
                    if len(clean) >= top_n:
                        break
                notes.append(
                    f"已剔除 {filtered} 条极端挂单或字段异常的涨幅榜噪声；原版涨幅榜前排多为无成交虚高挂单"
                )
                return {
                    "ok": True,
                    "kind": k,
                    "marketKey": mk,
                    "marketLabel": self._market_label(mk),
                    "rows": clean,
                    "filteredOutCount": filtered,
                    "notes": notes,
                    "dataSource": DATA_SOURCE_LABEL,
                }

            if k == "craft_profits":
                data = await self.client.get(
                    "/crafting/profits", params={"m": mk, "limit": max(top_n * 2, 20)}
                )
                rows = []
                for r in (data.get("rows") or [])[: max(top_n * 2, top_n)]:
                    if not isinstance(r, dict):
                        continue
                    bp = r.get("profitRateBp")
                    item_flag = ""
                    if parse_int(bp) > 50000:
                        item_flag = "纸面利润率异常高，注意销量与最低挂价失真"
                    rows.append(
                        {
                            "recipeId": r.get("recipeId"),
                            "nameCn": r.get("nameCn"),
                            "materialCostText": fmt_copper(r.get("materialCost")),
                            "productLowestPriceText": fmt_copper(
                                r.get("productLowestPrice")
                            ),
                            "netPerUnitText": fmt_copper(r.get("netPerUnit")),
                            "profitRateText": fmt_bp(bp),
                            "warning": item_flag,
                        }
                    )
                notes.append(
                    "部分配方（如转化/月布等）有制造冷却 CD，纸面 estDailyProfit 不代表可无限量产"
                )
                return {
                    "ok": True,
                    "kind": k,
                    "marketKey": mk,
                    "marketLabel": self._market_label(mk),
                    "rows": rows[:top_n],
                    "filteredOutCount": 0,
                    "notes": notes,
                    "dataSource": DATA_SOURCE_LABEL,
                }
        except MarketAPIError as exc:
            return {
                "ok": False,
                "errorType": "upstream_error",
                "error": str(exc),
                "marketKey": mk,
            }

        return {
            "ok": False,
            "errorType": "bad_request",
            "error": f"不支持的类型 {kind}，可选 deals/gainers/craft_profits",
        }


# ---------------------------------------------------------------------------
# 确定性指令文本格式化（不经过 LLM，直接给群友回复）
# ---------------------------------------------------------------------------


def render_price_text(d: dict[str, Any]) -> str:
    """把 get_price 结果渲染为易读纯文本。"""
    if not d.get("ok"):
        if d.get("candidates"):
            lines = [f"🔍 {d.get('message', '找到多个候选，请确认：')}"]
            for c in d["candidates"]:
                tag = "配方" if c.get("kind") == "recipe" else "物品"
                extra = (
                    f"（最低 {c['lowestPriceText']}）"
                    if c.get("lowestPriceText")
                    else ""
                )
                lines.append(f"  - [{tag}] {c.get('nameCn')}{extra}")
            return "\n".join(lines)
        return f"❌ 查询失败：{d.get('error') or '未知错误'}"

    lines = [
        f"【{d['nameCn']}】({d['marketLabel']})",
        f"• 最低挂价：{d['lowestPriceText']}（在售 {d['onsaleCount'] if d['onsaleCount'] is not None else '未知'} 件）",
        f"• 24h 涨跌：{d['change24hText']}",
    ]
    if d.get("compareMarkets"):
        lines.append("• 跨市场对比（相对基准价差）：")
        for c in d["compareMarkets"]:
            diff = c["diffVsBaseText"]
            diff_str = (
                f"（比基准 {'贵' if not diff.startswith('-') else '便宜'} {diff.lstrip('+-')}）"
                if diff != "无" and not diff.startswith("+0铜") and diff != "0铜"
                else ""
            )
            lines.append(
                f"  - {c['displayName']}：{c['lowestPriceText']} / 在售 {c['onsaleCount'] or 0} 件{diff_str}"
            )
    elif d.get("otherMarketsBrief"):
        brief = "、".join(
            f"{m['displayName']} {m['lowestPriceText']}"
            for m in d["otherMarketsBrief"][:4]
        )
        lines.append(f"• 其他市场参考：{brief}")
    for w in d.get("warnings") or []:
        lines.append(f"⚠️ {w}")
    lines.append(
        f"⏱ {d.get('freshness', {}).get('snapshotAgeText', '')}｜来源：{DATA_SOURCE_LABEL}"
    )
    return "\n".join(lines)


def render_craft_text(d: dict[str, Any]) -> str:
    """把 get_craft_calc 结果渲染为易读纯文本。"""
    if not d.get("ok"):
        if d.get("candidates"):
            lines = [f"🔍 {d.get('message', '找到多个配方候选：')}"]
            for c in d["candidates"]:
                prof = (
                    f"（{c.get('professionLabel')}）"
                    if c.get("professionLabel")
                    else ""
                )
                lines.append(f"  - {c.get('nameCn')}{prof} [ID:{c.get('recipeId')}]")
            return "\n".join(lines)
        return f"❌ 精算失败：{d.get('error') or '未知错误'}"

    lines = [
        f"【{d['nameCn']}】制作精算（{d['marketLabel']}，做 {d['batchCount']} 次 / 预计产出 {d['expectedUnits']}）",
        f"• 材料总成本：{d['materialCostText']} ｜ 成品最低挂价：{d['productLowestPriceText']}",
        f"• 单件净利：{d['netPerUnitText']}（已扣拍卖行费用，利润率 {d['profitRateText']}）",
        f"• 本批次合计净利：{d['netTotalText']} → {d['conclusion']}",
        "• 直接材料明细：",
    ]
    for m in d.get("materials") or []:
        lines.append(
            f"  - {m['nameCn']} ×{m['quantity']}（{m['sourceLabel']}，单价 {m['unitCostText']}）→ {m['subtotalText']}"
        )
    if d.get("baseMaterials"):
        base_str = "、".join(
            f"{b['nameCn']}×{b['quantity']}" for b in d["baseMaterials"]
        )
        lines.append(f"• 最底层原材料汇总：{base_str}")
    for w in d.get("warnings") or []:
        lines.append(f"⚠️ {w}")
    lines.append(
        f"⏱ {d.get('freshness', {}).get('snapshotAgeText', '')}｜来源：{DATA_SOURCE_LABEL}"
    )
    return "\n".join(lines)


def render_history_text(d: dict[str, Any]) -> str:
    """把 get_history 结果渲染为易读纯文本。"""
    if not d.get("ok"):
        return f"❌ 走势查询失败：{d.get('error') or '未知错误'}"
    s = d.get("summary") or {}
    if not s.get("count"):
        return f"📈 【{d['nameCn']}】({d['marketLabel']}) 近 {d['range']} 暂无走势数据。来源：{DATA_SOURCE_LABEL}"
    return (
        f"📈 【{d['nameCn']}】({d['marketLabel']}) 近 {d['range']} 走势（{s['count']} 个观测点）\n"
        f"• 区间开 → 收：{s['openText']} → {s['closeText']}（{s['changeText']}）\n"
        f"• 区间最高：{s['highestText']}（{s['highestLabel']}）\n"
        f"• 区间最低：{s['lowestText']}（{s['lowestLabel']}）\n"
        f"• 7 日基准参考：{d.get('baseline7dText')}\n"
        f"来源：{DATA_SOURCE_LABEL}"
    )


def render_markets_text(d: dict[str, Any]) -> str:
    """渲染市场列表与新鲜度。"""
    if not d.get("ok"):
        return f"❌ 获取市场列表失败：{d.get('error') or '未知错误'}"
    lines = [
        "🏪 支持的拍卖行市场（默认："
        + MARKET_DISPLAY_NAMES.get(d["defaultMarket"], d["defaultMarket"])
        + "）"
    ]
    for m in d.get("markets") or []:
        age = m.get("ageSec")
        age_s = f"{int(age // 60)}分钟前" if isinstance(age, (int, float)) else "未知"
        lines.append(
            f"• {m['marketKey']:<18} {m['displayName']}  新鲜度:{m['freshnessStatus'] or '?'}（扫描于 {age_s}）"
        )
    lines.append("用法示例：/ah price 黑莲花 联盟  ｜  /ah profit 珍珠披风 1 联盟")
    lines.append(f"来源：{DATA_SOURCE_LABEL}")
    return "\n".join(lines)


def render_overview_text(d: dict[str, Any]) -> str:
    """把 get_overview 聚合结果渲染为紧凑的中文行情 + 制作利润文本。"""
    if not d.get("ok"):
        return render_price_text(d)

    fresh = d.get("freshness") or {}
    lines = [f"【{d['nameCn']}】综合行情（{d['marketLabel']}）"]
    price = d.get("price")
    if price:
        onsale = price.get("onsaleCount")
        lines.append(
            f"• 当前最低挂价：{price.get('lowestPriceText')}"
            f"（在售 {onsale if onsale is not None else '未知'} 件）"
        )
        lines.append(f"• 24h 涨跌：{price.get('change24hText')}")

    craft = d.get("craft")
    if craft:
        lines.append(
            f"• 制作材料成本：{craft.get('materialCostText')}"
            f"（做 {craft.get('batchCount')} 次 / 预计产出 {craft.get('expectedUnits')}）"
        )
        lines.append(
            f"• 单件净利：{craft.get('netPerUnitText')}"
            f"（利润率 {craft.get('profitRateText')}，已扣拍卖行费用）"
        )
        if craft.get("batchCount", 1) > 1:
            lines.append(f"• 本批次合计净利：{craft.get('netTotalText')}")
        lines.append(f"• 结论：{craft.get('conclusion')}")
        if craft.get("baseMaterials"):
            base_str = "、".join(
                f"{b['nameCn']}×{b['quantity']}" for b in craft["baseMaterials"]
            )
            lines.append(f"• 底层原材料汇总：{base_str}")
    else:
        lines.append(f"• 制作利润：{d.get('craftNote') or '暂无可制作的配方数据'}")

    for w in d.get("warnings") or []:
        lines.append(f"⚠️ {w}")
    lines.append(
        f"⏱ {fresh.get('snapshotAgeText') or '扫描时间未知'}｜来源：{d.get('dataSource') or DATA_SOURCE_LABEL}"
    )
    return "\n".join(lines)


def render_multi_price_text(d: dict[str, Any]) -> str:
    """把 get_multi_price 批量查价结果渲染为紧凑列表文本。"""
    if not d.get("ok"):
        return f"❌ 批量查价失败：{d.get('error') or '未知错误'}"

    label = d.get("marketLabel") or d.get("marketKey") or ""
    lines = [f"🏷 批量行情（{label}）"]
    for r in d.get("results") or []:
        if r.get("ok"):
            onsale = r.get("onsaleCount")
            lines.append(
                f"• {r.get('nameCn')}：{r.get('lowestPriceText')}"
                f"（在售 {onsale if onsale is not None else '未知'} 件，"
                f"24h {r.get('change24hText')}）"
            )
        else:
            reason = r.get("error") or r.get("message") or "查询失败"
            q = r.get("query")
            prefix = f"{q}：" if q and str(q) not in str(reason) else ""
            lines.append(f"• {prefix}{reason}")
    if d.get("truncated"):
        lines.append("（物品过多，仅展示前 8 个）")
    lines.append(
        f"来源：{d.get('dataSource') or DATA_SOURCE_LABEL}｜提示：以上为几分钟前的拍卖行快照数据，非实时成交价"
    )
    return "\n".join(lines)


HELP_TEXT = (
    "【魔兽世界拍卖行助手（千岛行情）】\n"
    "用法：\n"
    "  /ah price <物品名> [市场] —— 查现价、涨跌与跨市场对比（也可直接 /ah 黑莲花）\n"
    "  /ah profit <配方或物品名> [批次] [市场] —— 算材料清单与制作净利（也可 /ah_profit）\n"
    "  /ah trend <物品名> [市场] —— 查近 7 天价格走势\n"
    "  /ah deals [市场] —— 查看当前捡漏折扣榜（仅供参考）\n"
    "  /ah markets —— 查看支持的 12 个市场及数据新鲜度\n"
    "市场可填 marketKey（如 pvp-alliance）或别名（联盟/部落/中立/普通联盟/普通部落等）。\n"
    f"也可以直接 @ 我提问，例如「咕咕，联盟珍珠披风多少，自己做赚吗」（需放行 wow_market 与大脑）。\n"
    f"数据来源：{DATA_SOURCE_LABEL}（快照约 10~20 分钟更新一轮）"
)
