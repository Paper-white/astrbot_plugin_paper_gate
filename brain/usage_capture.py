"""只读解析 AstrBot 已发布的回合事件和独立模型响应。"""

from __future__ import annotations


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _tokens(
    inputs: int | None, outputs: int | None, cached: int | None
) -> dict[str, object]:
    metrics: dict[str, object] = {}
    if inputs is not None:
        metrics["input_tokens"] = inputs
    if outputs is not None:
        metrics["output_tokens"] = outputs
    if cached is not None:
        metrics["cached_tokens"] = cached
    if inputs is not None and outputs is not None:
        metrics["total_tokens"] = inputs + outputs
    return metrics


def native_metrics(turn: object | None, event: object) -> dict[str, object]:
    """读取当前消息的原生回合快照，不等待也不消费事件流。

    Args:
        turn: 宿主绑定的 AgentTurn，可能尚未结束。
        event: 当前消息对象，必须与回合输入为同一实例。

    Returns:
        已观测的请求、工具和完整回合用量；未知项省略。
    """
    if (
        event is None
        or getattr(getattr(turn, "input", None), "event", None) is not event
    ):
        return {}
    published = getattr(turn, "_events", None)
    if not isinstance(published, (list, tuple)):
        return {}

    metrics: dict[str, object] = {}
    requests: set[str] = set()
    tools: list[str] = []
    for record in tuple(published):
        payload = getattr(record, "payload", None)
        match getattr(payload, "type", None):
            case "request.started":
                request_id = getattr(payload, "request_id", None)
                if isinstance(request_id, str) and request_id.strip():
                    requests.add(request_id)
                model = getattr(payload, "model", None)
                if isinstance(model, str) and model.strip():
                    metrics["model"] = model.strip()
            case "tool.started":
                name = getattr(payload, "name", None)
                if isinstance(name, str) and name.strip():
                    tools.append(name.strip())
            case "turn.finished":
                usage = getattr(getattr(payload, "result", None), "usage", None)
                if getattr(usage, "complete", None) is True:
                    # RuntimeTokenUsage.input_tokens 已含缓存命中部分。
                    tokens = getattr(usage, "tokens", None)
                    metrics.update(
                        _tokens(
                            _count(getattr(tokens, "input_tokens", None)),
                            _count(getattr(tokens, "output_tokens", None)),
                            _count(getattr(tokens, "cached_input_tokens", None)),
                        )
                    )
    if requests:
        metrics["calls"] = len(requests)
    if tools:
        metrics["tools"] = tools
    return metrics


def response_metrics(response: object) -> dict[str, object]:
    """提取独立响应的模型和已报告用量。

    Args:
        response: 宿主 LLMResponse。

    Returns:
        已知指标，不以上下文占用或文本长度替代用量。
    """
    usage = getattr(response, "usage", None)
    other = _count(getattr(usage, "input_other", None))
    cached = _count(getattr(usage, "input_cached", None))
    inputs = other + cached if other is not None and cached is not None else None
    metrics = _tokens(inputs, _count(getattr(usage, "output", None)), cached)
    # 4.30.5 的 LLMResponse 没有固定 model 字段，部分供应商在原始响应中返回。
    model = getattr(response, "model", None)
    if not isinstance(model, str) or not model.strip():
        model = getattr(getattr(response, "raw_completion", None), "model", None)
    if isinstance(model, str) and model.strip():
        metrics["model"] = model.strip()
    return metrics
