"""千岛拍卖行 HTTP 客户端：TTL 缓存、并发单飞去重与全局节流。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from .domain import BASE_URL

logger = logging.getLogger("paper_gate.wow_market.client")

# 各路径前缀默认缓存 TTL（秒）。上游约 10~20 分钟一轮全扫，缓存 5~10 分钟即可。
DEFAULT_TTL_RULES: tuple[tuple[str, int], ...] = (
    ("/markets", 300),
    ("/search", 600),
    ("/items/overview", 300),
    ("/crafting/profits", 300),
    ("/deals", 300),
    ("/calc", 300),
    ("/series", 600),
)


class MarketAPIError(Exception):
    """上游接口返回错误或网络请求失败。"""


class MarketAPIClient:
    """带节流、TTL 缓存与并发去重的千岛公开行情客户端。"""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        min_interval: float = 0.8,
        max_concurrency: int = 2,
        trust_env: bool = False,
        default_ttl: int = 300,
        ttl_overrides: dict[str, int] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.min_interval = max(0.0, float(min_interval))
        self.max_concurrency = max(1, int(max_concurrency))
        self.default_ttl = max(30, int(default_ttl))
        self.ttl_overrides = dict(ttl_overrides or {})
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=httpx.Timeout(self.timeout),
            trust_env=trust_env,
        )
        self._sem = asyncio.Semaphore(self.max_concurrency)
        self._pace_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self._cache: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._closed = False

    def _ttl_for(self, path: str) -> int:
        for key, ttl in self.ttl_overrides.items():
            if key in path:
                return max(10, int(ttl))
        for prefix, ttl in DEFAULT_TTL_RULES:
            if prefix in path:
                return min(self.default_ttl, ttl) if prefix == "/markets" else ttl
        return self.default_ttl

    async def _paced_request(
        self, method: str, path: str, params: dict | None, json_body: dict | None
    ) -> dict[str, Any]:
        """受并发与最小间隔节流约束的单次请求（带最多 2 次瞬时错误重试）。"""
        last_exc: Exception | None = None
        for attempt in range(3):
            async with self._sem:
                async with self._pace_lock:
                    now = time.monotonic()
                    wait = self.min_interval - (now - self._last_request_at)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    self._last_request_at = time.monotonic()
                try:
                    resp = await self._client.request(
                        method, path, params=params, json=json_body
                    )
                    if resp.status_code == 429 or resp.status_code >= 500:
                        raise MarketAPIError(f"上游 HTTP {resp.status_code}")
                    payload = resp.json()
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    if attempt < 2:
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue
                    raise MarketAPIError(f"网络超时或连接失败: {exc}") from exc
                except ValueError as exc:
                    raise MarketAPIError("上游返回非 JSON 数据") from exc
                except MarketAPIError as exc:
                    last_exc = exc
                    if attempt < 2:
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue
                    raise

            code = payload.get("code")
            if code != 0:
                raise MarketAPIError(
                    f"接口返回错误 code={code} message={payload.get('message')}"
                )
            data = payload.get("data")
            return data if isinstance(data, dict) else {}
        raise MarketAPIError(f"请求失败: {last_exc}")

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """查询接口数据（优先返回 TTL 内缓存；并发相同请求只发一次上游调用）。"""
        if self._closed:
            raise MarketAPIError("行情客户端已关闭")
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        key = f"{method.upper()} {path} params={sorted(clean_params.items())} body={sorted((json_body or {}).items())}"
        now = time.monotonic()
        if not force_refresh and key in self._cache:
            expire_at, cached = self._cache[key]
            if expire_at > now:
                return cached

        inflight = self._inflight.get(key)
        if inflight is not None:
            return await asyncio.shield(inflight)

        task = asyncio.create_task(
            self._paced_request(method.upper(), path, clean_params, json_body)
        )
        self._inflight[key] = task
        try:
            result = await task
        finally:
            self._inflight.pop(key, None)

        self._cache[key] = (time.monotonic() + self._ttl_for(path), result)
        # 简单上限保护，防止长期运行缓存无限膨胀
        if len(self._cache) > 1000:
            cutoff = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if v[0] > cutoff}
        return result

    async def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        """GET 请求快捷方法。"""
        return await self.request("GET", path, params=params)

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST 请求快捷方法。"""
        return await self.request("POST", path, json_body=body)

    async def close(self) -> None:
        """关闭底层连接并取消未完成的后台请求引用。"""
        if self._closed:
            return
        self._closed = True
        for task in list(self._inflight.values()):
            if not task.done():
                task.cancel()
        self._inflight.clear()
        self._cache.clear()
        if self._owns_client:
            await self._client.aclose()
