"""Paper Gate REST Web API 处理函数。

通过 main.py 在 PaperGate.__init__ 中用 context.register_web_api 以 /paper_gate/... 前缀注册。
框架（AstrBot 4.30.5）对 v1 扩展路由施加 require_plugin_scope 鉴权，旧入口要求 Dashboard 登录，
本插件不硬编码任何 token，鉴权完全交给 Dashboard。
"""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from pathlib import Path
from typing import Any

from astrbot.api.web import error_response, json_response, request
from astrbot.core.star.star_tools import StarTools

from .gate_engine import PLUGIN_NAME
from .kb_debug import retrieve_preview
from .sdk import _write_module_config

logger = logging.getLogger("paper_gate.web_api")

_GATE_FLAG_KEYS = (
    "admin_bypass",
    "protect_builtin_commands",
    "block_llm_when_blocked",
    "enable_third_party_guard",
    "module_error_reply",
)

_AIR_READER_DEFAULTS: dict[str, Any] = {
    "allowed_groups": [],
    "quiet_seconds": 6.0,
    "max_batch_size": 12,
    "min_reply_interval": 60.0,
    "max_replies_per_hour": 15,
    "bot_cooldown_after_reply": 15.0,
    "max_records": 60,
}
_AIR_READER_FLOAT_KEYS = (
    "quiet_seconds",
    "min_reply_interval",
    "bot_cooldown_after_reply",
)
_AIR_READER_INT_KEYS = (
    "max_batch_size",
    "max_replies_per_hour",
    "max_records",
)


class GateWebAPI:
    """Paper Gate 后端 Web API 薄控制器层。"""

    def __init__(self, gate: Any) -> None:
        self.gate = gate
        self._organize_lock = asyncio.Lock()
        self._air_config_lock = getattr(gate, "_rule_lock", None) or asyncio.Lock()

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
    async def get_stats(self) -> Any:
        """按自然日和精确条件查询用量；拒绝拼错或重复的筛选条件。"""
        try:
            query = request.query
            keys = ("platform", "group_id", "source", "model")
            if any(
                key not in (*keys, "days") or len(query.getlist(key)) != 1
                for key in query.keys()
            ):
                return self._bad("统计参数未知或重复")
            days = query.get("days", "1")
            if not (
                1 <= len(days) <= 2
                and days.isascii()
                and days.isdecimal()
                and 1 <= int(days) <= 30
            ):
                return self._bad("days 必须为 1 至 30 的整数")
            filters = {key: query.get(key, "") for key in keys}
            if any(
                len(value) > 256 or value.strip() != value or not value.isprintable()
                for value in filters.values()
            ):
                return self._bad("统计筛选条件格式不正确")
            return self._ok(self.gate.usage_stats.summary(days=int(days), **filters))
        except Exception as exc:
            logger.error("读取统计失败 (%s)", type(exc).__name__)
            return self._bad("暂时无法读取用量统计", 500)

    async def get_module_configs(self) -> Any:
        """读取加载器公开的模块配置。"""
        try:
            return self._ok({"modules": self.gate.loader.list_module_configs()})
        except Exception as exc:
            logger.error("读取模块配置失败 (%s)", type(exc).__name__)
            return self._bad("读取模块配置失败", 500)

    async def update_module_config(self) -> Any:
        """加载器在同一把锁内校验版本、合并并保存模块配置。"""
        try:
            body = await self._json_body()
            if body is None or body.keys() != {"name", "values", "revision"}:
                return self._bad("请提供 name、values、revision")
            name, values, revision = body["name"], body["values"], body["revision"]
            if not isinstance(values, dict) or any(
                not isinstance(s, str)
                or not s
                or s.strip() != s
                or not s.isprintable()
                or len(s) > 256
                for s in (name, revision)
            ):
                return self._bad("模块名、配置对象或版本格式不正确")
            row = await self.gate.loader.update_module_config(name, values, revision)
            return self._ok(row)
        except ValueError:
            # 模块自定义校验可能把原始配置拼进异常，禁止透传。
            return self._bad("模块配置无效或版本已变更，请刷新后检查配置")
        except Exception as exc:
            logger.error("保存模块配置失败 (%s)", type(exc).__name__)
            return self._bad("保存模块配置失败", 500)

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

            engine = self.gate.engine
            state = engine.to_dict()
            engine_doc = state
            is_implicit_silent = engine.is_implicit_silent(sim_event)
            brain_allowed = engine.is_brain_allowed_by_rule(
                sim_event, admin_bypass=False
            ) and engine.is_brain_enabled_for(
                sim_event, bool(brain_cfg.get("enable", False))
            )
            loader = self.gate.loader
            modules_info = loader.list_modules_info()
            for mod_info in modules_info:
                mod_info["allowed"] = engine.is_plugin_allowed(
                    sim_event, str(mod_info.get("name") or ""), admin_bypass=False
                )
            plugins_cap = (
                all(bool(m["allowed"]) for m in modules_info)
                if modules_info
                else engine.is_plugin_allowed(
                    sim_event,
                    "__capability_probe_third_party__",
                    admin_bypass=False,
                )
            )
            capabilities = {
                "brain": bool(brain_allowed),
                "plugins": bool(plugins_cap),
            }

            known_groups = engine_doc.get("known_groups", {})
            group_names: dict[str, str] = {}
            fetcher = getattr(self.gate, "fetch_group_names", None)
            if callable(fetcher):
                try:
                    fetched = await fetcher(False)
                    if isinstance(fetched, dict):
                        group_names = {
                            str(k): str(v)
                            for k, v in fetched.items()
                            if str(k or "").strip() and str(v or "").strip()
                        }
                except Exception as exc:
                    logger.warning("overview 获取群名映射失败: %s", exc)
            for gid, info in known_groups.items():
                if not isinstance(info, dict):
                    continue
                label = str(info.get("label") or "").strip()
                if label:
                    info["label"] = label
                    group_names.setdefault(str(gid), label)
            for gid, gname in group_names.items():
                if gid in known_groups and isinstance(known_groups[gid], dict):
                    known_groups[gid]["label"] = gname
            return self._ok(
                {
                    "config": gate_flags,
                    "policy": {
                        "default_group_mode": engine_doc.get(
                            "default_group_mode", "normal"
                        ),
                        "private_default_brain": engine_doc.get(
                            "private_default_brain", True
                        ),
                    },
                    "known_groups": known_groups,
                    "group_names": group_names,
                    "brain": {
                        "enable": bool(brain_cfg.get("enable", False)),
                        "system_prompt": brain_cfg.get("system_prompt", ""),
                        "provider_id": brain_cfg.get("chat_provider_id", ""),
                        "persona_file": brain_cfg.get(
                            "persona_file", "persona/persona.md"
                        ),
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
                        "is_implicit_silent": bool(is_implicit_silent),
                        "brain_allowed": bool(brain_allowed),
                        "brain_admin_bypass": False,
                        "capabilities": capabilities,
                    },
                    "modules": modules_info,
                    "failed_modules": dict(loader.failed_modules),
                    "third_party_plugins": third_party,
                    "brain_disabled_scopes": list(
                        engine_doc.get("brain_disabled_scopes", [])
                    ),
                    "global_rule": engine_doc["global_rule"],
                }
            )
        except Exception as exc:
            logger.error("overview 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def rules(self) -> Any:
        """获取完整门禁规则文档。"""
        return self._ok(self.gate.engine.to_dict())

    async def update_rules(self) -> Any:
        """更新门禁规则（action: set_mode / set_plugin / set_default_policy / set_group_capability 等）。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        engine = self.gate.engine
        try:
            if action == "set_global_brain":
                if not self._is_bool(body.get("enabled")):
                    return self._bad("enabled 必须为布尔值 true 或 false")
                brain_cfg = self.gate.config.get("brain")
                if not isinstance(brain_cfg, dict):
                    brain_cfg = {}
                    self.gate.config["brain"] = brain_cfg
                brain_cfg["enable"] = body["enabled"]
                save_fn = getattr(self.gate.config, "save_config", None)
                if callable(save_fn):
                    save_fn()
                return self._ok(engine.to_dict(), "已更新")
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
                elif action == "gadmin":
                    gid = body.get("group_id")
                    uid = body.get("user_id")
                    if (
                        gid is None
                        or isinstance(gid, bool)
                        or not isinstance(gid, (str, int))
                        or not str(gid).strip()
                    ):
                        return self._bad("group_id 不能为空")
                    if uid is None or not str(uid).strip():
                        return self._bad("user_id 不能为空")
                    if not self._is_bool(body.get("enabled")):
                        return self._bad("enabled 必须为布尔值 true 或 false")
                    engine.set_group_admin(str(gid).strip(), uid, body["enabled"])
                elif action == "set_default_policy":
                    dgm = body.get("default_group_mode")
                    pdb = body.get("private_default_brain")
                    if dgm is None and pdb is None:
                        return self._bad(
                            "default_group_mode 与 private_default_brain 至少传一个"
                        )
                    if dgm is not None and dgm not in ("silent", "normal"):
                        return self._bad("default_group_mode 必须为 silent 或 normal")
                    if pdb is not None and not self._is_bool(pdb):
                        return self._bad(
                            "private_default_brain 必须为布尔值 true 或 false"
                        )
                    engine.set_default_policy(
                        default_group_mode=dgm,
                        private_default_brain=pdb,
                    )
                elif action in ("set_scope_item", "set_group_capability"):
                    scope_type = body.get("scope_type", "group")
                    if not isinstance(scope_type, str) or scope_type not in (
                        "group",
                        "umo",
                        "global",
                    ):
                        return self._bad("scope_type 必须为 group、umo 或 global")
                    raw_sid = body.get("scope_id")
                    if raw_sid is None:
                        raw_sid = body.get("group_id")
                    if scope_type != "global" and (
                        raw_sid is None
                        or isinstance(raw_sid, bool)
                        or not isinstance(raw_sid, (str, int))
                        or not str(raw_sid).strip()
                    ):
                        return self._bad("scope_id 必须为非空字符串或数字")
                    item = body.get("item")
                    if item is None:
                        item = body.get("capability")
                    if (
                        not isinstance(item, str)
                        or not item.strip()
                        or item.strip() == "*"
                    ):
                        return self._bad("item 必须为非空名称且不能为 '*'")
                    if not self._is_bool(body.get("enabled")):
                        return self._bad("enabled 必须为布尔值 true 或 false")
                    sid = None if scope_type == "global" else str(raw_sid).strip()
                    # 迁移黑名单桶时枚举所有候选目标，把当前放行的项保留进白名单
                    from astrbot.core.star.star import star_registry

                    candidates = ["brain"]
                    for m_info in self.gate.loader.list_modules_info():
                        m_name = str(m_info.get("name") or "").strip()
                        if m_name and m_name not in candidates:
                            candidates.append(m_name)
                    for md in star_registry:
                        tp_name = str(md.name or "").strip().lower()
                        if tp_name and tp_name not in candidates:
                            candidates.append(tp_name)

                    enabled_val = body["enabled"]
                    clean_item = item.strip()
                    if (
                        action == "set_group_capability"
                        and clean_item.lower() == "plugins"
                    ):
                        # 旧版 capability="plugins" 兼容：批量切换所有非 brain 候选插件/模块
                        engine.ensure_whitelist_bucket(scope_type, sid, candidates)
                        for cand in candidates:
                            if cand == "brain":
                                continue
                            engine.set_scope_item_allowed(
                                scope_type, sid, cand, enabled_val
                            )
                    else:
                        resolved_item = (
                            "brain"
                            if clean_item.lower() == "brain"
                            else self.gate.loader.resolve_module_target(clean_item)
                        )
                        engine.set_scope_item_allowed(
                            scope_type,
                            sid,
                            resolved_item,
                            enabled_val,
                            candidates=candidates,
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
            raw_limit = request.query.get("limit", 100)
            try:
                limit = max(1, min(500, int(raw_limit)))
            except (TypeError, ValueError):
                limit = 100
            items = self.gate.brain.memory.list_memories(scope_key=scope, limit=limit)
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

    async def layered_memory(self) -> Any:
        """通过原生插件管理入口访问当前分层记忆实例。"""
        media_type = (request.content_type or "").partition(";")[0].strip().lower()
        body = await self._json_body() if media_type == "application/json" else None
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        if action not in ("list", "create", "update", "delete", "preview", "cleanup"):
            return self._bad("不支持的分层记忆操作")
        if action in ("create", "update", "delete", "cleanup"):
            if body.get("confirm") is not True:
                return self._bad("写入操作须明确确认")
            if action == "create":
                kind = body.get("kind")
                if (
                    not isinstance(kind, str)
                    or not kind.strip()
                    or not isinstance(body.get("row"), dict)
                ):
                    return self._bad("新增时须指定记忆类型和记录")
            elif action == "cleanup":
                revision = body.get("revision")
                if type(revision) is not int or revision < 0:
                    return self._bad("请先预览清理范围并提供有效 revision")
            else:
                row = body.get("row")
                version = row.get("version") if isinstance(row, dict) else None
                if type(version) is not int or version < 1:
                    return self._bad("请提供有效的记录版本 row.version")

        try:
            loader = self.gate.loader
            # 与卸载、重载互斥，锁内获取实例和异常类，避免静态导入旧模块。
            async with loader._lifecycle_lock:
                mod = loader.modules.get("layered_memory")
                module = mod.module_obj if mod else None
                if getattr(module, "_unloaded", False) or not callable(
                    getattr(module, "layered_admin", None)
                ):
                    return self._bad("分层记忆模块未就绪", 503)
                ctx = loader._build_context("layered_memory")
                try:
                    data = await module.layered_admin(ctx, body)
                except module.VersionConflict:
                    return self._bad("分层记忆已变化，请刷新后重新确认", 409)
                except ValueError:
                    return self._bad("分层记忆操作参数无效")
            response = self._ok(data)
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:
            # 异常文本和堆栈可能含档案内容或查询条件。
            logger.error("分层记忆管理服务暂不可用")
            return self._bad("分层记忆管理服务暂不可用", 503)

    async def update_memory(self) -> Any:
        """操作长期/短期记忆，包括手动确认全局身份锚点。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        if action == "ensure_identity_anchor":
            if body.keys() != {"action"}:
                return self._bad("确认身份锚点只接受 action 字段")
            try:
                item = await self.gate.brain.memory.ensure_identity_anchor()
                return self._ok(
                    {
                        k: item[k]
                        for k in ("id", "scope_key", "importance", "source_name")
                    },
                    "身份锚点已就绪，重复确认不会新增记忆",
                )
            except Exception as exc:
                # 异常正文和路径可能含私密信息，只记录调用位置。
                logger.error(
                    "确认身份锚点失败（%s）：%s",
                    type(exc).__name__,
                    " -> ".join(
                        f"{frame.f_code.co_name}:{line}"
                        for frame, line in traceback.walk_tb(exc.__traceback__)
                    ),
                )
                return self._bad("确认身份锚点失败，请稍后重试", status_code=500)
        memory = self.gate.brain.memory
        try:
            if action == "add":
                text = body.get("text")
                if not isinstance(text, str) or not text.strip():
                    return self._bad("text 不能为空")
                imp = body.get("importance", 3)
                if isinstance(imp, bool) or not isinstance(imp, int):
                    return self._bad("importance 必须为 1~5 的整数")
                if not 1 <= imp <= 5:
                    return self._bad("importance 必须在 1~5 之间")
                item = await memory.add(
                    text,
                    scope_key=str(body.get("scope_key") or "global"),
                    source_name=str(body.get("source_name") or "WebUI手动添加"),
                    importance=imp,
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
                # UMO 末段可能是隔离会话号，不能用于推断真实群或发送者。
                sim = _SimEvent("", umo)
                if not memory.model_scope(sim):
                    return self._bad(
                        "当前模式不支持从面板反思。global 已停用反思；"
                        "按群模式请在原会话发送 /gate memory reflect。"
                    )
                added = await self.gate.brain.reflect_session(sim, umo=umo)
                return self._ok({"added": added}, f"反思完成，新增 {added} 条长期记忆")
            elif action == "organize":
                scope_key = body.get("scope_key")
                if scope_key is not None and not isinstance(scope_key, str):
                    return self._bad("scope_key 必须为字符串或 null")
                threshold = body.get("similarity_threshold", 0.86)
                if isinstance(threshold, bool) or not isinstance(
                    threshold, (int, float)
                ):
                    return self._bad("similarity_threshold 必须为 0.5~1.0 的数字")
                threshold_f = float(threshold)
                if not (0.5 <= threshold_f <= 1.0):
                    return self._bad("similarity_threshold 必须在 0.5~1.0 之间")
                dry_run = body.get("dry_run", False)
                if not self._is_bool(dry_run):
                    return self._bad("dry_run 必须为布尔值 true 或 false")
                use_llm = body.get("use_llm", True)
                if not self._is_bool(use_llm):
                    return self._bad("use_llm 必须为布尔值 true 或 false")
                clean_scope = (
                    scope_key.strip() if scope_key and scope_key.strip() else None
                )
                async with self._organize_lock:
                    brain = getattr(self.gate, "brain", None)
                    organize_svc = getattr(brain, "organize_memory", None)
                    if callable(organize_svc):
                        report = await organize_svc(
                            scope_key=clean_scope,
                            similarity_threshold=threshold_f,
                            dry_run=dry_run,
                            use_llm=use_llm,
                        )
                    else:
                        chat_func = None
                        report = await memory.organize(
                            scope_key=clean_scope,
                            similarity_threshold=threshold_f,
                            chat_func=chat_func,
                            dry_run=dry_run,
                        )
                return self._ok(report, "预览整理结果" if dry_run else "记忆整理完成")
            else:
                return self._bad(f"不支持的 memory action: {action!r}")
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        except Exception as exc:
            logger.error("update_memory 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad(f"操作失败: {exc}", status_code=500)

    async def list_memory_scopes(self) -> Any:
        """列出长期记忆去重范围与所有短期会话 UMO。"""
        try:
            memory = self.gate.brain.memory
            items = memory.list_memories(limit=100000)
            scopes = ["global"]
            seen = {"global"}
            for item in items:
                sk = str(item.get("scope_key") or "").strip()
                if sk and sk not in seen:
                    seen.add(sk)
                    scopes.append(sk)
            short = getattr(memory, "_short", None)
            umos = sorted(str(k) for k in short) if isinstance(short, dict) else []
            return self._ok({"scopes": scopes, "umos": umos})
        except Exception as exc:
            logger.error("list_memory_scopes 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    # ------------------------------------------------------------------
    # 面板扩展：门禁开关、人设文件与读空气模块
    # ------------------------------------------------------------------
    async def update_gate_config(self) -> Any:
        """更新门禁五个全局布尔开关并持久化。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        flags = body.get("flags", {})
        if not isinstance(flags, dict):
            return self._bad("flags 必须为 JSON 对象")
        for key, val in flags.items():
            if key in _GATE_FLAG_KEYS and not self._is_bool(val):
                return self._bad(f"{key} 必须为布尔值 true 或 false")
        try:
            cfg = self.gate.config
            changes = {k: v for k, v in flags.items() if k in _GATE_FLAG_KEYS}
            missing = object()
            previous = {key: cfg.get(key, missing) for key in changes}
            try:
                cfg.update(changes)
                save_fn = getattr(cfg, "save_config", None)
                if callable(save_fn):
                    save_fn()
            except Exception:
                # 拦截层实时读取共享配置，只原地还原本次修改的开关。
                for key, old in previous.items():
                    if old is missing:
                        cfg.pop(key, None)
                    else:
                        cfg[key] = old
                raise
            current = {key: bool(cfg.get(key, True)) for key in _GATE_FLAG_KEYS}
            return self._ok({"config": current}, "门禁开关已保存")
        except Exception as exc:
            logger.error("update_gate_config 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    def _resolve_persona_file(self) -> tuple[Path, str]:
        """解析人设文件绝对路径与相对路径，拒绝超出插件根目录的路径。

        Returns:
            (解析后绝对路径, 相对插件根正斜杠路径)。

        Raises:
            ValueError: 路径穿越或超出插件目录。
        """
        brain_obj = getattr(self.gate, "brain", None)
        resolve_root = getattr(brain_obj, "_resolve_plugin_root", None)
        root = (
            Path(resolve_root()).resolve()
            if callable(resolve_root)
            else Path(__file__).resolve().parent.resolve()
        )
        brain_cfg = self.gate.config.get("brain", {})
        if not isinstance(brain_cfg, dict):
            brain_cfg = {}
        rel_raw = str(brain_cfg.get("persona_file", "persona/persona.md") or "").strip()
        rel = rel_raw or "persona/persona.md"
        candidate_arg = Path(rel)
        candidate = (
            candidate_arg.resolve()
            if candidate_arg.is_absolute()
            else (root / candidate_arg).resolve()
        )
        try:
            rel_posix = candidate.relative_to(root).as_posix()
        except ValueError as exc:
            raise ValueError("人设文件路径不能超出插件目录") from exc
        return candidate, rel_posix

    def _read_persona_data(self) -> dict[str, Any]:
        candidate, rel_posix = self._resolve_persona_file()
        exists = candidate.is_file()
        content = candidate.read_text(encoding="utf-8-sig") if exists else ""
        return {
            "path": rel_posix,
            "content": content,
            "exists": exists,
            "using_file": exists and bool(content.strip()),
        }

    async def get_persona(self) -> Any:
        """读取当前人设文件内容与生效状态。"""
        try:
            return self._ok(self._read_persona_data())
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        except Exception as exc:
            logger.error("get_persona 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def update_persona(self) -> Any:
        """备份并保存人设文件（UTF-8），立即使 BrainService 文件缓存失效。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        content = body.get("content")
        if not isinstance(content, str):
            return self._bad("content 必须为字符串")
        if len(content) > 200_000:
            return self._bad("人设文件内容不能超过 200000 字符")
        try:
            candidate, _ = self._resolve_persona_file()
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            if candidate.is_file():
                backup = candidate.parent / "persona.md.bak"
                backup.write_text(
                    candidate.read_text(encoding="utf-8-sig"), encoding="utf-8"
                )
            candidate.write_text(content, encoding="utf-8")
            brain_obj = getattr(self.gate, "brain", None)
            if brain_obj is not None and hasattr(brain_obj, "_persona_file_cache"):
                brain_obj._persona_file_cache = None
            return self._ok(
                self._read_persona_data(), "人设文件已保存，下轮对话自动生效"
            )
        except Exception as exc:
            logger.error("update_persona 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    def _air_reader_config_path(self) -> Path:
        loader = getattr(self.gate, "loader", None)
        data_base = getattr(loader, "data_base_dir", None)
        base = (
            Path(data_base)
            if data_base is not None
            else StarTools.get_data_dir("paper_gate") / "modules"
        )
        return base / "air_reader" / "module_config.json"

    def _air_reader_runtime(self) -> Any:
        loader = getattr(self.gate, "loader", None)
        entry = self._air_reader_module_entry(loader)
        mod_obj = getattr(entry, "module_obj", None) if entry is not None else None
        get_rt = getattr(mod_obj, "get_runtime", None)
        if callable(get_rt):
            return get_rt()
        return None

    @staticmethod
    def _air_reader_module_entry(loader: Any) -> Any:
        for attr in ("_modules", "modules"):
            mods = getattr(loader, attr, None)
            if isinstance(mods, dict) and "air_reader" in mods:
                return mods["air_reader"]
        return None

    def _read_air_reader_config(self) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            key: list(val) if isinstance(val, list) else val
            for key, val in _AIR_READER_DEFAULTS.items()
        }
        path = self._air_reader_config_path()
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("读取读空气配置失败 (%s): %s", path, exc)
                raw = {}
            if isinstance(raw, dict):
                for key in cfg:
                    if key in raw:
                        cfg[key] = raw[key]
        ag = cfg.get("allowed_groups")
        cfg["allowed_groups"] = (
            [str(g) for g in ag if str(g).strip()] if isinstance(ag, list) else []
        )
        for key in _AIR_READER_FLOAT_KEYS:
            try:
                cfg[key] = float(cfg[key])
            except (TypeError, ValueError):
                cfg[key] = float(_AIR_READER_DEFAULTS[key])
        for key in _AIR_READER_INT_KEYS:
            try:
                cfg[key] = int(cfg[key])
            except (TypeError, ValueError):
                cfg[key] = int(_AIR_READER_DEFAULTS[key])
        return cfg

    def _save_air_reader_config(self, cfg: dict[str, Any]) -> None:
        path = self._air_reader_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # 旧面板只读写已知字段；避免把未展示的配置回传给浏览器或覆盖掉。
        raw = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        if not isinstance(raw, dict):
            raise ValueError("读空气配置文件不是 JSON 对象")
        _write_module_config(path, raw | cfg)
        rt = self._air_reader_runtime()
        if rt is not None:
            update = getattr(rt, "update_config", None)
            if callable(update):
                update(dict(cfg))
            else:
                rt.config = dict(cfg)

    def _air_reader_payload(self) -> dict[str, Any]:
        loader = self.gate.loader
        entry = self._air_reader_module_entry(loader)
        loaded = entry is not None
        if not loaded:
            list_info = getattr(loader, "list_modules_info", None)
            if callable(list_info):
                loaded = any(info.get("name") == "air_reader" for info in list_info())
        cfg = self._read_air_reader_config()
        rt = self._air_reader_runtime()
        groups: list[dict[str, Any]] = []
        known_gids: set[str] = {
            str(g) for g in cfg["allowed_groups"] if str(g) and str(g) != "*"
        }
        gdict = getattr(rt, "groups", None) if rt is not None else None
        if isinstance(gdict, dict):
            for gid in sorted(gdict, key=str):
                st = gdict[gid]
                records = getattr(st, "records", None)
                known_gids.add(str(gid))
                groups.append(
                    {
                        "group_id": str(gid),
                        "pending_count": int(getattr(st, "pending_count", 0) or 0),
                        "buffer_size": len(records) if records is not None else 0,
                        "last_reason": str(getattr(st, "last_reason", "") or ""),
                        "in_flight": bool(getattr(st, "in_flight", False)),
                        "last_bot_ts": float(getattr(st, "last_bot_ts", 0.0) or 0.0),
                    }
                )
        engine = getattr(self.gate, "engine", None)
        if engine is not None and hasattr(engine, "to_dict"):
            try:
                edoc = engine.to_dict()
                for key in ("group_rules", "known_groups"):
                    sub = edoc.get(key)
                    if isinstance(sub, dict):
                        known_gids.update(str(k) for k in sub.keys() if str(k).strip())
            except Exception:
                pass

        allowed_list = cfg["allowed_groups"]
        max_per_hour = int(cfg.get("max_replies_per_hour", 15))
        get_info = getattr(rt, "get_group_dashboard_info", None)
        group_states: list[dict[str, Any]] = []
        for gid in sorted(known_gids):
            info = None
            if callable(get_info):
                try:
                    raw_info = get_info(gid)
                    if isinstance(raw_info, dict):
                        info = dict(raw_info)
                        info["group_id"] = str(info.get("group_id") or gid)
                except Exception as exc:
                    logger.debug("读取群读空气仪表盘状态失败 (%s): %s", gid, exc)
                    info = None
            if info is None:
                st = gdict.get(gid) if isinstance(gdict, dict) else None
                records = getattr(st, "records", None) if st is not None else None
                module_allowed = True
                if engine is not None and hasattr(engine, "is_plugin_allowed"):
                    try:
                        module_allowed = bool(
                            engine.is_plugin_allowed(
                                _SimEvent(gid, f"aiocqhttp:GroupMessage:{gid}"),
                                "air_reader",
                                admin_bypass=False,
                            )
                        )
                    except Exception:
                        module_allowed = True
                in_allowed = "*" in allowed_list or gid in allowed_list
                info = {
                    "group_id": gid,
                    "air_enabled": bool(module_allowed and in_allowed),
                    "module_allowed": bool(module_allowed),
                    "in_allowed_groups": in_allowed,
                    "cooldown_remaining": 0.0,
                    "replies_this_hour": 0,
                    "max_replies_per_hour": max_per_hour,
                    "pending_count": int(getattr(st, "pending_count", 0) or 0)
                    if st is not None
                    else 0,
                    "buffer_size": len(records) if records is not None else 0,
                    "last_reason": str(getattr(st, "last_reason", "") or "")
                    if st is not None
                    else "",
                    "in_flight": bool(getattr(st, "in_flight", False))
                    if st is not None
                    else False,
                    "last_bot_ts": float(getattr(st, "last_bot_ts", 0.0) or 0.0)
                    if st is not None
                    else 0.0,
                }
            group_states.append(info)

        return {
            "loaded": loaded,
            "config": cfg,
            "groups": groups,
            "group_states": group_states,
            "policy_note": (
                "当群已在门禁中单独建桶配置时，以门禁中该模块的开关为准；"
                "未建桶群仍受模块 allowed_groups 白名单约束"
            ),
        }

    def _scope_item_candidates(self) -> list[str]:
        """枚举黑名单桶等价迁移为白名单时的候选模块/插件名。"""
        candidates = ["brain", "air_reader"]
        try:
            for m_info in self.gate.loader.list_modules_info():
                m_name = str(m_info.get("name") or "").strip()
                if m_name and m_name not in candidates:
                    candidates.append(m_name)
        except Exception:
            pass
        try:
            from astrbot.core.star.star import star_registry

            for md in star_registry:
                tp_name = str(md.name or "").strip().lower()
                if tp_name and tp_name not in candidates:
                    candidates.append(tp_name)
        except Exception:
            pass
        return candidates

    async def get_air_reader(self) -> Any:
        """获取读空气配置、加载状态与各群运行缓冲。"""
        try:
            return self._ok(self._air_reader_payload())
        except Exception as exc:
            logger.error("get_air_reader 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def update_air_reader(self) -> Any:
        """更新读空气群白名单或参数配置（保存文件并同步运行时实例）。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        try:
            if action in ("set_group", "toggle_group"):
                gid = body.get("group_id")
                if not isinstance(gid, str) or not gid.strip():
                    return self._bad("group_id 必须为非空字符串")
                if not self._is_bool(body.get("enabled")):
                    return self._bad("enabled 必须为布尔值 true 或 false")
                gid_str = gid.strip()
                enabled = body["enabled"]
                async with self._air_config_lock:
                    cfg = self._read_air_reader_config()
                    allowed = cfg["allowed_groups"]
                    if enabled and gid_str not in allowed:
                        allowed.append(gid_str)
                    elif not enabled:
                        cfg["allowed_groups"] = [g for g in allowed if g != gid_str]
                    # 只写一次；运行时的 set_group_air_enabled 也会落盘，不能重复调用。
                    self._save_air_reader_config(cfg)
                    if action == "toggle_group":
                        self.gate.engine.set_scope_item_allowed(
                            "group",
                            gid_str,
                            "air_reader",
                            enabled,
                            candidates=self._scope_item_candidates(),
                        )
                        await self.gate.save_rules()
                        return self._ok(self._air_reader_payload(), "读空气开关已更新")
            elif action == "save_config":
                patch = body.get("config")
                if not isinstance(patch, dict):
                    return self._bad("config 必须为 JSON 对象")
                for key, val in patch.items():
                    if key == "allowed_groups":
                        if not isinstance(val, list) or not all(
                            isinstance(g, str) for g in val
                        ):
                            return self._bad("allowed_groups 必须为字符串数组")
                    elif key in _AIR_READER_FLOAT_KEYS:
                        if (
                            isinstance(val, bool)
                            or not isinstance(val, (int, float))
                            or val < 0
                        ):
                            return self._bad(f"{key} 必须为 >= 0 的数字")
                    elif key in _AIR_READER_INT_KEYS:
                        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                            return self._bad(f"{key} 必须为 >= 1 的整数")
                async with self._air_config_lock:
                    cfg = self._read_air_reader_config()
                    for key in _AIR_READER_DEFAULTS:
                        if key in patch:
                            cfg[key] = patch[key]
                    for key in _AIR_READER_FLOAT_KEYS:
                        cfg[key] = float(cfg[key])
                    self._save_air_reader_config(cfg)
            else:
                return self._bad(f"不支持的读空气 action: {action!r}")
            return self._ok(self._air_reader_payload(), "读空气配置已更新")
        except Exception as exc:
            logger.error("update_air_reader 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    # ------------------------------------------------------------------
    # 知识库绑定与检索配置接口
    # ------------------------------------------------------------------
    def _kb_config_view(self) -> dict[str, Any]:
        cfg = self.gate.config
        brain_cfg = (
            cfg.get("brain", {}) if isinstance(cfg, dict) or hasattr(cfg, "get") else {}
        )
        if not isinstance(brain_cfg, dict):
            brain_cfg = {}
        mode = brain_cfg.get("kb_mode", "agentic")
        if mode not in ("agentic", "auto_inject"):
            mode = "agentic"
        try:
            top_k = max(1, min(10, int(brain_cfg.get("kb_top_k", 5))))
        except (TypeError, ValueError):
            top_k = 5
        return {
            "kb_enabled": bool(brain_cfg.get("kb_enabled", True)),
            "kb_mode": mode,
            "kb_top_k": top_k,
        }

    async def _kb_payload(self) -> dict[str, Any]:
        kbs: list[dict[str, Any]] = []
        ctx = getattr(self.gate, "context", None)
        kb_mgr = getattr(ctx, "kb_manager", None) if ctx is not None else None
        list_kbs = getattr(kb_mgr, "list_kbs", None) if kb_mgr is not None else None
        if callable(list_kbs):
            try:
                raw_list = await list_kbs()
            except Exception as exc:
                logger.warning("获取 AstrBot 知识库列表失败: %s", exc)
                raw_list = []
            if isinstance(raw_list, list):
                for item in raw_list:
                    try:
                        doc_count = int(getattr(item, "doc_count", 0) or 0)
                    except (TypeError, ValueError):
                        doc_count = 0
                    try:
                        chunk_count = int(getattr(item, "chunk_count", 0) or 0)
                    except (TypeError, ValueError):
                        chunk_count = 0
                    kbs.append(
                        {
                            "kb_id": str(getattr(item, "kb_id", "") or ""),
                            "name": str(getattr(item, "kb_name", "") or ""),
                            "description": str(getattr(item, "description", "") or ""),
                            "doc_count": doc_count,
                            "chunk_count": chunk_count,
                        }
                    )

        doc = self.gate.engine.to_dict()
        bindings = doc.get("kb_bindings")
        if not isinstance(bindings, dict):
            bindings = {"global": [], "groups": {}}
        return {
            "kbs": kbs,
            "bindings": bindings,
            "config": self._kb_config_view(),
        }

    async def get_kb_info(self) -> Any:
        """获取知识库列表与全局/按群绑定配置。"""
        try:
            return self._ok(await self._kb_payload())
        except Exception as exc:
            logger.error("get_kb_info 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)

    async def debug_kb(self) -> Any:
        """由 Dashboard 插件管理路由鉴权，只读检索当前绑定，不发起聊天。"""
        media_type = (request.content_type or "").partition(";")[0].strip().lower()
        body = await self._json_body() if media_type == "application/json" else None
        query = body.get("query") if body else None
        group = body.get("group_id", "") if body else ""
        if body is None or body.keys() - {"query", "group_id"}:
            response = self._bad("请提交仅含 query 和可选 group_id 的 JSON 对象")
        elif not isinstance(query, str) or not query.strip() or len(query) > 300:
            response = self._bad("query 必须是 1~300 字符的非空文本")
        elif (
            not isinstance(group, str)
            or len(group) > 128
            or not group.strip().isprintable()
            or any(c.isspace() for c in group.strip())
        ):
            response = self._bad(
                "group_id 必须是最多 128 字符的群号字符串，留空表示全局"
            )
        else:
            try:
                response = self._ok(
                    await retrieve_preview(
                        self.gate, self._kb_config_view, query.strip(), group.strip()
                    )
                )
            except Exception:
                logger.error("知识库调试服务异常")
                response = self._bad("知识库调试服务异常", 500)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def update_kb(self) -> Any:
        """更新知识库绑定（set_bindings）与检索模式配置（set_config）。"""
        body = await self._json_body()
        if body is None:
            return self._bad("请求体必须是合法的 JSON 对象")
        action = body.get("action")
        engine = self.gate.engine
        try:
            if action == "set_bindings":
                scope_type = body.get("scope_type")
                if scope_type not in ("global", "group"):
                    return self._bad("scope_type 必须为 global 或 group")
                if "inherit" in body and not self._is_bool(body["inherit"]):
                    return self._bad("inherit 必须为布尔值 true 或 false")
                inherit = body.get("inherit", False)
                if inherit and scope_type != "group":
                    return self._bad("只有 group 作用域支持恢复继承全局（inherit）")

                gid: str | None = None
                if scope_type == "group":
                    raw_gid = body.get("group_id")
                    if raw_gid is None:
                        raw_gid = body.get("scope_id")
                    if (
                        raw_gid is None
                        or isinstance(raw_gid, bool)
                        or not isinstance(raw_gid, (str, int))
                        or not str(raw_gid).strip()
                    ):
                        return self._bad("group_id 必须为非空字符串或数字")
                    gid = str(raw_gid).strip()

                if inherit:
                    kb_names = None
                else:
                    kb_names = body.get("kb_names")
                    if (
                        "kb_names" not in body
                        or not isinstance(kb_names, list)
                        or not all(isinstance(x, str) and x.strip() for x in kb_names)
                    ):
                        return self._bad(
                            "kb_names 必须为字符串数组（元素不能为空字符串）"
                        )

                async with self.gate._rule_lock:
                    engine.set_kb_binding(scope_type, gid, kb_names)
                    await self.gate.save_rules()
                return self._ok(await self._kb_payload(), "知识库绑定已更新")

            if action == "set_config":
                keys = ("kb_enabled", "kb_mode", "kb_top_k")
                if not any(k in body for k in keys):
                    return self._bad("至少提供一个知识库配置字段")
                if "kb_enabled" in body and not self._is_bool(body["kb_enabled"]):
                    return self._bad("kb_enabled 必须为布尔值 true 或 false")
                if "kb_mode" in body and body["kb_mode"] not in (
                    "agentic",
                    "auto_inject",
                ):
                    return self._bad("kb_mode 必须为 agentic 或 auto_inject")
                if "kb_top_k" in body and (
                    isinstance(body["kb_top_k"], bool)
                    or not isinstance(body["kb_top_k"], int)
                    or not 1 <= body["kb_top_k"] <= 10
                ):
                    return self._bad("kb_top_k 必须为 1~10 的整数")

                brain_cfg = self.gate.config.get("brain")
                if not isinstance(brain_cfg, dict):
                    brain_cfg = {}
                    self.gate.config["brain"] = brain_cfg
                for key in keys:
                    if key in body:
                        brain_cfg[key] = body[key]
                save_fn = getattr(self.gate.config, "save_config", None)
                if callable(save_fn):
                    save_fn()
                return self._ok(await self._kb_payload(), "知识库配置已保存")

            return self._bad(f"不支持的知识库 action: {action!r}")
        except ValueError as exc:
            return self._bad(str(exc), status_code=400)
        except Exception as exc:
            logger.error("update_kb 失败: %s\n%s", exc, traceback.format_exc())
            return self._bad("内部错误", status_code=500)


class _SimEvent:
    """Web API 模拟作用域的轻量事件替身。"""

    def __init__(self, group_id: str, umo: str) -> None:
        self._group_id = group_id
        self.unified_msg_origin = umo or (
            f"sim:GroupMessage:{group_id}" if group_id else "sim:FriendMessage:0"
        )

    def is_private_chat(self) -> bool:
        return not self._group_id and self.unified_msg_origin.split(":", 2)[1:2] != [
            "GroupMessage"
        ]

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
