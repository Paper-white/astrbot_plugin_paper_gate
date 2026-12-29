"""管理员用量指令：只读本地聚合结果，不触发模型。"""

from __future__ import annotations

from typing import Any

from astrbot.api.event import AstrMessageEvent

from .brain.usage_stats import UsageStats

_WINDOWS = {"1d": 1, "7d": 7, "30d": 30}
_USAGE = "用法：/stats [token|group|model|tools] [1d|7d|30d]，例如 /stats 7d。"


def _metric(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    return "未知" if value is None else str(value)


def stats_reply(stats: UsageStats, event: AstrMessageEvent, args: list[str]) -> str:
    """校验权限和查询范围；本群查询缺少平台或群号时绝不回退到全局。"""
    if not event.is_admin():
        return "仅框架管理员可查询用量统计。"
    parts = [arg.lower() for arg in args]
    days = _WINDOWS[parts.pop()] if parts and parts[-1] in _WINDOWS else 1
    mode = parts[0] if parts else ""
    if len(parts) > 1 or mode not in {"", "token", "group", "model", "tools"}:
        return _USAGE

    filters = {}
    if mode == "group":
        platform = str(event.get_platform_name() or "").strip()
        group_id = str(event.get_group_id() or "").strip()
        if event.is_private_chat() or not platform or not group_id:
            return "请在目标群中使用 /stats group，仅支持查询当前群。"
        filters = {"platform": platform, "group_id": group_id}

    data = stats.summary(days=days, **filters)
    totals = data["totals"]
    period = "今日" if days == 1 else f"近 {days} 天"
    scope = "本群" if filters else "全局"
    lines = [f"【{scope}用量 · {period}】"]
    if mode in {"model", "tools"}:
        rows = data["models" if mode == "model" else "tools"]
        if not rows:
            return lines[0] + (
                "暂无模型记录。" if mode == "model" else "暂无工具记录。"
            )
        for row in rows[:10]:
            if mode == "tools":
                lines.append(f"{row['name']}：{row['count']} 次")
            else:
                lines.append(
                    f"{row['name']}：调用 {_metric(row, 'calls')} 次，Token {_metric(row, 'total_tokens')}"
                )
        if len(rows) > 10:
            lines.append("仅显示前 10 项，完整统计请查看面板。")
    else:
        if mode != "token":
            lines.extend(
                [
                    f"回合 {_metric(totals, 'turns')}，调用 {_metric(totals, 'calls')}，重试 {_metric(totals, 'retries')}，工具 {_metric(totals, 'tool_calls')}",
                    f"成功 {_metric(totals, 'success')}，错误 {_metric(totals, 'errors')}，超时 {_metric(totals, 'timeouts')}，取消 {_metric(totals, 'cancelled')}",
                ]
            )
        lines.extend(
            [
                f"Token 总计 {_metric(totals, 'total_tokens')}，已上报 {_metric(totals, 'reported')} 次",
                f"输入 {_metric(totals, 'input_tokens')}，输出 {_metric(totals, 'output_tokens')}，缓存 {_metric(totals, 'cached_tokens')}",
            ]
        )
    return "\n".join(lines)
