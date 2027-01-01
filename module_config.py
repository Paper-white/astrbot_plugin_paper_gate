"""附属模块配置声明、校验与面板投影；未声明的历史数据不进入面板。"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
from copy import deepcopy
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .module_loader import LoadedModule

_TYPES = {"string", "integer", "number", "boolean", "string_list", "select"}


def _number(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_values(schema: dict, config: dict) -> None:
    """按已注册声明校验有效值；允许历史文件含面板不可写的其他键。

    Raises:
        ValueError: 配置值类型、范围或选项非法。
    """
    for key, spec in schema.items():
        value = config.get(key, spec["default"])
        kind = spec["type"]
        match kind:
            case "integer" | "number":
                valid = type(value) is int if kind == "integer" else _number(value)
                if valid and not spec.get("min", value) <= value <= spec.get(
                    "max", value
                ):
                    raise ValueError(f"{key} 超出允许范围")
            case "boolean":
                valid = type(value) is bool
            case "string_list":
                valid = isinstance(value, list) and all(
                    isinstance(v, str) for v in value
                )
            case "select":
                valid = isinstance(value, str) and any(
                    value == opt["value"] for opt in spec["options"]
                )
            case "string":
                valid = isinstance(value, str)
            case _:
                valid = False
        if not valid:
            raise ValueError(f"{key} 需要合法的 {kind} 值")


def register_schema(module: object) -> dict[str, dict]:
    """校验可选的 CONFIG_SCHEMA 和钩子签名，返回隔离的声明副本。"""
    schema = getattr(module, "CONFIG_SCHEMA", {})
    if not isinstance(schema, dict):
        raise ValueError("CONFIG_SCHEMA 必须为字典")
    for key, spec in schema.items():
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[\w-]+", key)
            or key in {"__proto__", "constructor", "prototype"}
        ):
            raise ValueError("CONFIG_SCHEMA 字段名非法")
        error = f"CONFIG_SCHEMA.{key} 声明非法"
        if (
            not isinstance(spec, dict)
            or not _text(spec.get("label"))
            or "default" not in spec
        ):
            raise ValueError(error)
        kind = spec.get("type")
        if (
            not isinstance(kind, str)
            or kind not in _TYPES
            or not isinstance(spec.get("description", ""), str)
        ):
            raise ValueError(error)
        allowed = {"type", "label", "default", "description"}
        if kind in {"integer", "number"}:
            allowed.update(("min", "max"))
            if any(not _number(spec[k]) for k in ("min", "max") if k in spec):
                raise ValueError(error)
        elif kind == "select":
            allowed.add("options")
            options = spec.get("options")
            if not isinstance(options, list) or not options:
                raise ValueError(error)
            seen = set()
            for option in options:
                if (
                    not isinstance(option, dict)
                    or option.keys() != {"value", "label"}
                    or not _text(option["label"])
                    or not isinstance(option["value"], str)
                    or option["value"] in seen
                ):
                    raise ValueError(error)
                seen.add(option["value"])
        if spec.keys() - allowed:
            raise ValueError(error)
    try:
        validate_values(schema, {})
    except ValueError as exc:
        raise ValueError(f"CONFIG_SCHEMA 默认值非法: {exc}") from exc
    if schema:
        for name, args in (
            ("validate_config", ({},)),
            ("normalize_config", ({},)),
            ("apply_config", (None, {})),
        ):
            if not hasattr(module, name):
                continue
            fn = getattr(module, name)
            try:
                inspect.signature(fn).bind(*args)
                if any(
                    inspect.isgeneratorfunction(f)
                    or inspect.isasyncgenfunction(f)
                    or (name != "apply_config" and inspect.iscoroutinefunction(f))
                    for f in (fn, fn.__call__)
                ):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError(f"CONFIG_SCHEMA 的 {name} 钩子签名非法") from exc
    # 兼容已有模块的同名声明，统一面板语义，不改模块自己的业务声明。
    public = deepcopy(schema)
    public["render_markdown"] = {
        "type": "boolean",
        "default": False,
        "label": "固定命令渲染为图片",
        "description": "仅将本模块的固定命令回复渲染为 Markdown 图片，与帮助菜单开关独立，不做智能判断。",
    }
    return public


def config_view(
    module: LoadedModule, stored: dict, *, legacy: bool = True
) -> dict[str, Any]:
    """仅返回声明字段，以实例、声明和有效值生成并发控制版本号。"""
    schema = module.config_schema
    render_enabled = stored.get("render_markdown") is True
    normalize = getattr(module.module_obj, "normalize_config", None)
    if (
        legacy
        and getattr(module.module_obj, "CONFIG_SCHEMA", None)
        and normalize is not None
    ):
        normalized = normalize(deepcopy(stored))
        if not isinstance(normalized, dict):
            raise ValueError("normalize_config 必须返回字典")
        stored = stored | normalized
    if legacy:
        # 与 SDK 严格布尔判断一致；旧文件误存字符串时仍可在面板修正。
        stored = stored | {"render_markdown": render_enabled}
    validate_values(schema, stored)
    values = {key: stored.get(key, spec["default"]) for key, spec in schema.items()}
    payload = {
        "name": module.name,
        "display_name": module.display_name,
        "fields": [{"key": key, **spec} for key, spec in schema.items()],
        "values": values,
    }
    data = json.dumps([module.loaded_at, payload], allow_nan=False, sort_keys=True)
    payload["revision"] = hashlib.sha256(data.encode()).hexdigest()
    return deepcopy(payload)
