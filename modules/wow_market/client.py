"""千岛拍卖行 HTTP 客户端：TTL 缓存、并发单飞去重与全局节流。"""

from __future__ import annotations

import asyncio
import logging
import time
from email.utils import parsedate_to_datetime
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
        self.trust_env = trust_env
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
        self._close_task: asyncio.Task[None] | None = None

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
        for attempt in range(3):
            delay = float(2**attempt)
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
                except httpx.TransportError as exc:
                    if attempt == 2:
                        raise MarketAPIError(f"网络超时或连接失败: {exc}") from exc
                else:
                    status = resp.status_code
                    if status < 400:
                        break
                    if attempt == 2 or (status < 500 and status != 429):
                        raise MarketAPIError(f"上游 HTTP {status}")
                    if status == 429 and (retry := resp.headers.get("Retry-After")):
                        try:
                            seconds = float(retry)
                        except ValueError:
                            try:
                                seconds = (
                                    parsedate_to_datetime(retry).timestamp()
                                    - time.time()
                                )
                            except (TypeError, ValueError, OverflowError, OSError):
                                seconds = delay
                        # 等待过长时直接返回限流错误，不提前重试。
                        if seconds > 30:
                            raise MarketAPIError("上游 HTTP 429，请稍后再试")
                        delay = max(delay, seconds)
            await asyncio.sleep(delay)

        try:
            payload = resp.json()
        except ValueError as exc:
            raise MarketAPIError("上游返回非 JSON 数据") from exc
        if not isinstance(payload, dict):
            raise MarketAPIError("上游返回数据格式异常")
        code = payload.get("code")
        if code != 0:
            raise MarketAPIError(
                f"接口返回错误 code={code} message={payload.get('message')}"
            )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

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

        async def _fetch_and_cache() -> Any:
            """把「请求 + 写缓存」放进同一个原子 task：
            即使发起方被取消，其他 single-flight 等待者仍能拿到结果且缓存必写入。"""
            result = await self._paced_request(
                method.upper(), path, clean_params, json_body
            )
            if self._closed:
                raise MarketAPIError("行情客户端已关闭")
            self._cache[key] = (time.monotonic() + self._ttl_for(path), result)
            # 上限保护：优先清过期项，仍超 1500 条则按过期时间淘汰最旧一半
            if len(self._cache) > 1500:
                now_m = time.monotonic()
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now_m}
                if len(self._cache) > 1000:
                    for old_k in list(self._cache.keys())[: len(self._cache) - 1000]:
                        self._cache.pop(old_k, None)
            return result

        def _finished(done: asyncio.Task[Any]) -> None:
            if self._inflight.get(key) is done:
                self._inflight.pop(key)
            if not done.cancelled():
                done.exception()  # 即使所有等待者都已离开，也要回收异常。

        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(_fetch_and_cache())
            self._inflight[key] = task
            task.add_done_callback(_finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if (
                task.cancelled()
                and self._closed
                and not (caller and caller.cancelling())
            ):
                raise MarketAPIError("行情客户端已关闭") from None
            raise

    async def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        """GET 请求快捷方法。"""
        return await self.request("GET", path, params=params)

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST 请求快捷方法。"""
        return await self.request("POST", path, json_body=body)

    async def retire(self) -> None:
        """服务切换客户端后，等待旧的单飞任务自然完成再释放连接。"""
        await asyncio.gather(*self._inflight.values(), return_exceptions=True)
        await self.close()

    async def close(self) -> None:
        """取消并等待所有在途请求退出，再关闭自有连接。"""
        if self._close_task is None:
            self._closed = True
            tasks = list(self._inflight.values())
            for task in tasks:
                task.cancel()
            self._cache.clear()

            async def _drain() -> None:
                await asyncio.gather(*tasks, return_exceptions=True)
                if self._owns_client:
                    await self._client.aclose()

            self._close_task = asyncio.create_task(_drain())
        await asyncio.shield(self._close_task)
