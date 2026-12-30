"""只保留最近 30 个本地自然日的用量聚合，不保存请求明细。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Timer

_LOG = logging.getLogger("paper_gate.usage")
_SOURCES = {
    "chat",
    "air_judge",
    "air_reply",
    "summary",
    "reflection",
    "impression",
    "organize",
    "embedding",
    "rerank",
    "other",
}
_STATUS = {
    "ok": "success",
    "error": "errors",
    "timeout": "timeouts",
    "cancelled": "cancelled",
}
_EMPTY = dict.fromkeys(
    ("turns", *_STATUS.values(), "reported", "tool_calls"), 0
) | dict.fromkeys(
    (
        "calls",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_tokens",
        "retries",
    )
)
_MAX_ROWS_PER_DAY = 512
_MAX_TOOLS = 32
_FLUSH_SECONDS = 5


def _number(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _label(value: object) -> str:
    # 只收标识符，拒绝 URL、凭证、参数串、消息正文等误传的内容。
    if not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    if (
        not re.fullmatch(r"[\w./:@+~-]{1,128}", text)
        or "://" in text
        or text.lower().startswith(("sk-", "private:"))
        or ":friendmessage:" in text.lower()
    ):
        return ""
    return text


def _merge(target: dict, metrics: dict) -> None:
    for field in _EMPTY:
        value = _number(metrics.get(field))
        if value is not None:
            target[field] = (target[field] or 0) + value


class UsageStats:
    """按日和调用维度分桶；后台批量原子替换，写盘时不占用记录锁。"""

    def __init__(self, data_dir: Path) -> None:
        self._path = Path(data_dir) / "usage_stats.json"
        self._lock = Lock()
        self._writer = Lock()
        self._timer: Timer | None = None
        self._dirty = self._closed = False
        self._days: dict[str, dict[tuple[str, str, str, str], dict]] = {}
        self._today = date.today()
        try:
            rows = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ValueError("统计文件格式无效")
            valid = {(self._today - timedelta(days=i)).isoformat() for i in range(30)}
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or not isinstance(row.get("day"), str)
                    or row["day"] not in valid
                ):
                    self._dirty = True
                    continue
                tools = row.get("tools")
                self._add(row["day"], row, tools if isinstance(tools, dict) else {})
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            _LOG.warning("无法读取用量统计，继续使用内存统计")

    def _add(self, day: str, row: dict, tools: dict) -> None:
        source = _label(row.get("source"))
        if source not in _SOURCES:
            source = "other"
        key = (
            source,
            _label(row.get("model")),
            _label(row.get("platform")),
            _label(row.get("group_id")),
        )
        buckets = self._days.setdefault(day, {})
        if key not in buckets and len(buckets) >= _MAX_ROWS_PER_DAY:
            # 超额的新维度仍计入对应来源的总量，不冒充任何已知群。
            key = (source, "", "", "")
        bucket = buckets.setdefault(key, {**_EMPTY, "tools": Counter()})
        _merge(bucket, row)
        counts = bucket["tools"]
        for name, n in tools.items():
            name = _label(name)
            if name and _number(n):
                if name not in counts and len(counts) >= _MAX_TOOLS:
                    name = "other"
                counts[name] += n

    def _rollover(self) -> None:
        today = date.today()
        if today != self._today:
            self._today = today
            start = (today - timedelta(days=29)).isoformat()
            for day in list(self._days):
                if not start <= day <= today.isoformat():
                    del self._days[day]
                    self._dirty = True

    def record(
        self,
        *,
        source: str,
        model: str = "",
        platform: str = "",
        group_id: str = "",
        status: str = "ok",
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        cached_tokens: int | None = None,
        tools: list[str] | None = None,
        retries: int | None = None,
        duration_ms: int | None = None,
        calls: int | None = 1,
    ) -> None:
        """结算一个回合；私聊传空群号，不传用户号。未知指标传 None。"""
        input_tokens, output_tokens = _number(input_tokens), _number(output_tokens)
        total_tokens = _number(total_tokens)
        if (
            total_tokens is None
            and input_tokens is not None
            and output_tokens is not None
        ):
            total_tokens = _number(input_tokens + output_tokens)
        names = (
            Counter(filter(None, map(_label, tools)))
            if isinstance(tools, list)
            else Counter()
        )
        row = {
            "source": source,
            "model": model,
            "platform": platform,
            "group_id": group_id,
            "turns": 1,
            _STATUS.get(_label(status), "errors"): 1,
            "calls": calls,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cached_tokens": cached_tokens,
            "reported": int(total_tokens is not None),
            "retries": retries,
            "tool_calls": names.total(),
        }
        with self._lock:
            if self._closed:
                return
            self._rollover()
            self._add(self._today.isoformat(), row, names)
            self._dirty = True
            if self._timer is None:
                timer = Timer(_FLUSH_SECONDS, self._flush)
                timer.daemon = True
                try:
                    timer.start()
                    self._timer = timer
                except RuntimeError:
                    _LOG.warning("用量统计后台写入不可用，等待关闭时保存")

    def _flush(self) -> None:
        with self._writer:
            with self._lock:
                self._timer = None
                self._rollover()
                if not self._dirty:
                    return
                rows = [
                    {
                        "day": day,
                        "source": source,
                        "model": model,
                        "platform": platform,
                        "group_id": gid,
                        **bucket,
                        "tools": dict(bucket["tools"]),
                    }
                    for day, buckets in self._days.items()
                    for (source, model, platform, gid), bucket in buckets.items()
                ]
                self._dirty = False
            tmp = None
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self._path.parent, delete=False
                ) as stream:
                    tmp = Path(stream.name)
                    json.dump(rows, stream, ensure_ascii=False, separators=(",", ":"))
                tmp.replace(self._path)
            except (OSError, ValueError):
                with self._lock:
                    self._dirty = True
                _LOG.warning("用量统计写入失败，保留内存统计")
                if tmp:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        _LOG.warning("用量统计临时文件清理失败")

    async def close(self) -> None:
        """停止接收新记录，等待在途写入并保存余量。"""
        with self._lock:
            self._closed = True
            if self._timer:
                self._timer.cancel()
        await asyncio.to_thread(self._flush)

    def summary(
        self,
        *,
        days: int = 1,
        group_id: str = "",
        platform: str = "",
        source: str = "",
        model: str = "",
    ) -> dict:
        """查询含今天的最近 1~30 天；可选指标仅汇总已知值，全部未知时返回 None。"""
        days = min(30, max(1, int(days)))
        totals = _EMPTY.copy()
        facets = {key: {} for key in ("daily", "sources", "models", "groups")}
        tools = Counter()
        groups, models, sources = set(), set(), set()
        with self._lock:
            self._rollover()
            start = (self._today - timedelta(days=days - 1)).isoformat()
            for day, buckets in self._days.items():
                if day < start:
                    continue
                for (src, mdl, pf, gid), bucket in buckets.items():
                    sources.add(src)
                    if mdl:
                        models.add(mdl)
                    if gid:
                        groups.add((pf, gid))
                    if (
                        (group_id and gid != str(group_id))
                        or (platform and pf != platform)
                        or (source and src != source)
                        or (model and mdl != model)
                    ):
                        continue
                    _merge(totals, bucket)
                    tools.update(bucket["tools"])
                    labels = {"daily": day, "sources": src, "models": mdl or "unknown"}
                    if gid:
                        labels["groups"] = f"{pf}:{gid}"
                    for facet, label in labels.items():
                        _merge(facets[facet].setdefault(label, _EMPTY.copy()), bucket)
        return {
            "days": days,
            "totals": totals,
            **{
                key: [{"name": name, **values[name]} for name in sorted(values)]
                for key, values in facets.items()
            },
            "tools": [
                {"name": name, "count": count} for name, count in tools.most_common()
            ],
            "filters": {
                "groups": [
                    {"platform": pf, "group_id": gid} for pf, gid in sorted(groups)
                ],
                "models": sorted(models),
                "sources": sorted(sources),
            },
        }
