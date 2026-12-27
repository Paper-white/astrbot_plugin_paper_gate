"""Paper Gate REST Web API 处理函数。

通过 main.py 在 PaperGate.__init__ 中用 context.register_web_api 以 /paper_gate/... 前缀注册。
框架（AstrBot 4.30+）对插件扩展路由统一施加 require_plugin_scope 鉴权，
本插件不硬编码任何 token，鉴权完全交给 Dashboard。
"""

from __future__ import annotations

import logging
import traceback
from typing import Any

from astrbot.api.web import error_response, json_response, request

from .gate_engine import PLUGIN_NAME

logger = logging.getLogger("paper_gate.web_api")


class GateWebAPI:
    """Paper Gate 后端 Web API 薄控制器层。"""

    def __init__(self, gate: Any) -> None:
        self.gate = gate

    # ------------------------------------------------------------------
    # 工具辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _ok(data: Any = None, message: str | None = None) -> Any:
        body: dict[str, Any] = {
            "status": "ok",
            "data": data if data is not None else {},
        }
        if message is not None:
            body["message"] = message
        return json_response(body)

    @staticmethod
    def _bad(message: str, status_code: int = 400) -> Any:
        return error_response(message, status_code=status_code)

    async def _json_body(self) -> dict[str, Any] | None:
        body = await request.json(default=None)
        if not isinstance(body, dict):
            return None
        return body

    @staticmethod
    def _is_bool(val: Any) -> bool:
        return isinstance(val, bool)

    # ------------------------------------------------------------------
    # 门禁与概览接口
    # ------------------------------------------------------------------
    async def overview(self) -> Any:
        """获取门禁、大脑与模块运行概览。"""
        try:
            group_id = request.query.get("group_id") or ""
            umo = request.query.get("umo") or ""
            sim_event = _SimEvent(str(group_id or ""), str(umo or ""))
            scope_label, rule = self.gate.engine.get_effective_rule(sim_event)
            cfg = self.gate.config
            gate_flags = {
                k: bool(cfg.get(k, True))
                for k in (
                    "admin_bypass",
                    "protect_builtin_commands",
                    "block_llm_when_blocked",
                    "enable_third_party_guard",
                    "module_error_reply",
                )
            }
            brain_cfg = cfg.get("brain", {}) or {}
            memory_cfg = cfg.get("memory", {}) or {}

            from astrbot.core.star.star import star_registry

            third_party = [
                {
                    "name": md.name,
                    "display_name": md.display_name or md.name,
                    "activated": bool(md.activated),
                    "reserved": bool(md.reserved),
                    "allowed": self.gate.engine.is_plugin_allowed(
                        sim_event, str(md.name or "")
                    ),
                }
                for md in star_registry
                if md.name and md.name != PLUGIN_NAME
            ]

            loader = self.gate.loader
            return self._ok(
                {
                    "config": gate_flags,
                    "brain": {
                        "enable": bool(brain_cfg.get("enable", False)),
                        "system_prompt": brain_cfg.get("system_prompt", ""),
                    },
                    "memory": {
                        "enable_memory": bool(memory_cfg.get("enable_memory", True)),
                        "enable_long_term": bool(
                            memory_cfg.get("enable_long_term", True)
                        ),
                        "shared_scope": memory_cfg.get("shared_scope", "per_group"),
                        "stats": self.gate.brain.memory.stats(),
                    },
                    "active_scope": {
                        "scope": scope_label,
                        "rule": rule,
                        "group_id": group_id,
                        "umo": umo,
                    },
                    "modules": loader.list_modules_info(),
                    "failed_modules": dict(loader.failed_modules),
                    "third_party_plugins": third_party,
                }
            )
        except Exception as exc:
            logger.error("overview 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def rules(self) -> Any:
        """获取完整门禁规则文档。"""
        return self._ok(self.gate.engine.to_dict())

    async def update_rules(self) -> Any:
        """更新门禁规则（action: set_mode / set_plugin / reset_scope / user_blacklist）。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        engine = self.gate.engine
        try:
            async with self.gate._rule_lock:
                if action == "set_mode":
                    mode = body.get("mode")
                    if not isinstance(mode, str) or mode not in (
                        "blacklist",
                        "whitelist",
                    ):
                        return self._bad("mode 必须为 blacklist 或 whitelist")
                    engine.set_mode(
                        body.get("scope_type", ""), body.get("scope_id"), mode
                    )
                elif action == "set_plugin":
                    if "allowed" not in body or not self._is_bool(body["allowed"]):
                        return self._bad("allowed 必须为布尔值 true 或 false")
                    pname = body.get("plugin_name")
                    if not isinstance(pname, str) or not pname.strip():
                        return self._bad("plugin_name 不能为空")
                    # 若目标是已加载附属模块的文件别名，归一到标准模块名
                    resolved_name = self.gate.loader.resolve_module_target(pname)
                    engine.set_plugin_allowed(
                        body.get("scope_type", ""),
                        body.get("scope_id"),
                        resolved_name,
                        body["allowed"],
                    )
                elif action == "brain_scope":
                    if not self._is_bool(body.get("enabled")):
                        return self._bad("enabled 必须为布尔值 true 或 false")
                    engine.set_brain_enabled_for(
                        body.get("scope_type", "group"),
                        body.get("scope_id"),
                        body["enabled"],
                    )
                elif action == "reset_scope":
                    engine.reset_scope(
                        body.get("scope_type", ""),
                        body.get("scope_id"),
                        clear_group_users=bool(body.get("clear_group_users", False)),
                    )
                elif action == "user_blacklist":
                    uid = body.get("user_id")
                    if not self._is_bool(body.get("blacklisted")):
                        return self._bad("blacklisted 必须为布尔值 true 或 false")
                    if uid is None or not str(uid).strip():
                        return self._bad("user_id 不能为空")
                    engine.set_user_blacklisted(
                        uid, body.get("group_id"), body["blacklisted"]
                    )
                else:
                    return self._bad(f"不支持的 action: {action!r}")

                await self.gate.save_rules()
            return self._ok(engine.to_dict(), "已更新")
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        except Exception as exc:
            logger.error("update_rules 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def control_module(self) -> Any:
        """控制附属模块加载/卸载/重载。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        module_name = body.get("module")
        loader = self.gate.loader
        try:
            if action == "load_all":
                await loader.load_all()
            elif action == "reload":
                if module_name is not None and not isinstance(module_name, str):
                    return self._bad("module 必须是字符串")
                await loader.reload_module(module_name or None)
            elif action in ("load", "unload"):
                if not isinstance(module_name, str) or not module_name.strip():
                    return self._bad("load/unload 操作必须提供非空 module 名称")
                if action == "load":
                    await loader.load_module(module_name)
                else:
                    ok = await loader.unload_module(module_name)
                    if not ok:
                        return self._bad(
                            f"模块 {module_name} 未在运行列表中", status_code=400
                        )
            else:
                return self._bad(f"不支持的模块控制 action: {action!r}")

            return self._ok(
                {
                    "modules": loader.list_modules_info(),
                    "failed_modules": dict(loader.failed_modules),
                }
            )
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        except Exception as exc:
            logger.error("control_module 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad(f"模块操作失败: {exc}", status_code=400)

    # ------------------------------------------------------------------
    # 记忆与大脑管理接口
    # ------------------------------------------------------------------
    async def get_memory(self) -> Any:
        """查询长期记忆列表与短期历史统计。"""
        try:
            scope = request.query.get("scope") or None
            umo = request.query.get("umo") or ""
            limit = request.query.get("limit", 100, type=int) or 100
            items = self.gate.brain.memory.list_memories(
                scope_key=scope, limit=min(500, limit)
            )
            short_entry = self.gate.brain.memory.get_short_entry(umo) if umo else None
            return self._ok(
                {
                    "stats": self.gate.brain.memory.stats(),
                    "long_term": items,
                    "short_term": short_entry,
                    "short_term_umo": umo,
                }
            )
        except Exception as exc:
            logger.error("get_memory 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def update_memory(self) -> Any:
        """操作长期/短期记忆（action: add / delete / clear_short / reflect）。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        memory = self.gate.brain.memory
        try:
            if action == "add":
                text = body.get("text")
                if not isinstance(text, str) or not text.strip():
                    return self._bad("text 不能为空")
                item = await memory.add(
                    text,
                    scope_key=str(body.get("scope_key") or "global"),
                    source_name=str(body.get("source_name") or "WebUI手动添加"),
                    importance=int(body.get("importance", 3)),
                )
                return self._ok({"memory": item}, "已添加记忆")
            elif action == "delete":
                mid = str(body.get("id") or "").strip()
                if not mid:
                    return self._bad("id 不能为空")
                ok = await memory.delete(mid)
                if not ok:
                    return self._bad(f"未找到记忆 ID: {mid}", status_code=400)
                return self._ok({"deleted": mid}, "已删除记忆")
            elif action == "clear_short":
                umo = str(body.get("umo") or "").strip()
                if not umo:
                    return self._bad("umo 不能为空")
                existed = await memory.clear_short(umo)
                return self._ok({"cleared": existed}, "已清空该会话短期记忆")
            elif action == "reflect":
                umo = str(body.get("umo") or "").strip()
                if not umo:
                    return self._bad("umo 不能为空")
                # 构造一个仅用于解析 provider 的轻量事件替身
                sim = _SimEvent("", umo)
                added = await self.gate.brain.reflect_session(sim, umo=umo)
                return self._ok({"added": added}, f"反思完成，新增 {added} 条长期记忆")
            else:
                return self._bad(f"不支持的 memory action: {action!r}")
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        except Exception as exc:
            logger.error("update_memory 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad(f"操作失败: {exc}", status_code=500)


class _SimEvent:
    """Web API 模拟作用域的轻量事件替身。"""

    def __init__(self, group_id: str, umo: str) -> None:
        self._group_id = group_id
        self.unified_msg_origin = umo or (
            f"sim:GroupMessage:{group_id}" if group_id else "sim:FriendMessage:0"
        )

    def is_private_chat(self) -> bool:
        return not bool(self._group_id)

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return ""

    def get_platform_name(self) -> str:
        if self.unified_msg_origin and ":" in self.unified_msg_origin:
            return self.unified_msg_origin.split(":", 1)[0]
        return "sim"

    def is_admin(self) -> bool:
        return False
