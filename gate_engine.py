"""Paper Gate 核心规则模型与纯同步内存判定引擎。

本模块只做内存规则规范化、判定与深拷贝导出，绝不执行文件/网络 IO，
以便在同步的 AstrBot handler 查询函数（如 get_handlers_by_event_type）中安全调用。
"""

from __future__ import annotations

import copy
import time
from collections.abc import Iterable
from typing import Any

PLUGIN_NAME = "paper_gate"
CONTEXT_ALIAS = "group_context"
BUILTIN_COMMANDS_NAME = "builtin_commands"

DEFAULT_RULES_DOC: dict[str, Any] = {
    "version": 1,
    "global_rule": {"mode": "blacklist", "plugins": []},
    "group_rules": {},
    "umo_rules": {},
    "user_blacklist_global": [],
    "user_blacklist_group": {},
    "protected_plugins": [BUILTIN_COMMANDS_NAME],
    "kb_bindings": {"global": [], "groups": {}},
}

_KNOWN_GROUPS_LIMIT = 200
_VALID_MODES = ("blacklist", "whitelist")
_VALID_SCOPES = ("global", "group", "umo")


def normalize_plugin_name(raw: Any) -> str:
    """规范化插件/模块名称：去空白、转小写，并将内置群上下文别名归一。"""
    name = str(raw).strip().lower() if raw is not None else ""
    if name == "astrbot" or name == CONTEXT_ALIAS:
        return CONTEXT_ALIAS
    return name


def _normalize_plugins_list(raw: Any) -> list[str]:
    """规范化插件名单列表（去重、保序、过滤空项）。"""
    if not isinstance(raw, (list, tuple, set)):
        return []
    result: list[str] = []
    for item in raw:
        name = normalize_plugin_name(item)
        if name and name not in result:
            result.append(name)
    return result


def _normalize_scope_rule(raw: Any) -> dict[str, Any]:
    """规范化单个作用域规则为合法 ScopeRule。"""
    if not isinstance(raw, dict):
        return {"mode": "blacklist", "plugins": []}
    mode = raw.get("mode", "blacklist")
    if mode not in _VALID_MODES:
        mode = "blacklist"
    return {"mode": mode, "plugins": _normalize_plugins_list(raw.get("plugins", []))}


def _normalize_id(value: Any, field_name: str = "ID") -> str:
    """将入参转为去空白字符串，空值抛 ValueError。"""
    if value is None:
        raise ValueError(f"{field_name}不能为空")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field_name}不能为空")
    return text


def _normalize_kb_names(raw: Any) -> list[str]:
    """规范化知识库名称列表（仅保留非空字符串，去重保序）。"""
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
            if name and name not in result:
                result.append(name)
    return result


def resolve_handler_target(handler: Any) -> str | None:
    """根据 StarHandlerMetadata 解析受控插件标识名。

    Args:
        handler: 具有 handler_module_path 属性的框架 handler 元数据。

    Returns:
        归一化后的目标名（如 paper_gate、group_context、某插件名）；非受控目标返回 None。
    """
    from astrbot.core.star.star import star_map

    module_path = str(getattr(handler, "handler_module_path", "") or "")
    md = star_map.get(module_path)
    if md is not None:
        md_name = normalize_plugin_name(md.name)
        md_module = str(getattr(md, "module_path", "") or "")
        if md_name == PLUGIN_NAME or md_module.endswith(f"{PLUGIN_NAME}.main"):
            return PLUGIN_NAME
        if md_name == BUILTIN_COMMANDS_NAME:
            return BUILTIN_COMMANDS_NAME
        if md_name == "astrbot" and getattr(md, "reserved", False):
            return CONTEXT_ALIAS
        return md_name or None

    return _resolve_module_path_target(module_path)


def resolve_tool_target(tool: Any) -> str | None:
    """解析 LLM 工具所属的来源插件标识名。

    Args:
        tool: FunctionTool 实例（可能带有 handler_module_path 或 handler 回调）。

    Returns:
        归一化后的来源插件名；无法识别时返回 None（视为框架/非受控工具）。
    """
    module_path = str(getattr(tool, "handler_module_path", None) or "")
    if not module_path:
        handler = getattr(tool, "handler", None)
        module_path = str(getattr(handler, "__module__", "") or "")
    if not module_path:
        return None

    from astrbot.core.star.star import star_map

    md = star_map.get(module_path)
    if md is not None:
        md_name = normalize_plugin_name(md.name)
        if md_name == PLUGIN_NAME:
            return PLUGIN_NAME
        if md_name == BUILTIN_COMMANDS_NAME:
            return BUILTIN_COMMANDS_NAME
        if md_name == "astrbot" and getattr(md, "reserved", False):
            return CONTEXT_ALIAS
        return md_name or None
    return _resolve_module_path_target(module_path)


def _resolve_module_path_target(module_path: str) -> str | None:
    """在 star_map 中找不到元数据时，从模块路径回退提取受控目标名。"""
    if not module_path:
        return None
    parts = module_path.split(".")
    if module_path.startswith("data.plugins.") and len(parts) >= 4:
        plugin_dir = parts[2].strip().lower()
        if plugin_dir.endswith("paper_gate"):
            return PLUGIN_NAME
        return plugin_dir or None
    if module_path.startswith("astrbot.builtin_stars.astrbot"):
        return CONTEXT_ALIAS
    if module_path.startswith("astrbot.builtin_stars.builtin_commands"):
        return BUILTIN_COMMANDS_NAME
    return None


class GateEngine:
    """门禁核心规则引擎（纯同步内存快照）。

    内部状态通过一次性替换 ``self._state`` 完成原子更新；所有对外暴露的
    dict 返回值均为深拷贝，外部修改不会污染内部规则。
    """

    def __init__(self, rules_doc: dict[str, Any] | None = None) -> None:
        self._state: dict[str, Any] = {}
        self.load(rules_doc or {})

    def load(self, rules_doc: dict[str, Any] | None) -> None:
        """规范化并原子替换内部规则状态。

        Args:
            rules_doc: 持久化存储读取出的规则字典；结构异常时回退默认项。
        """
        if not isinstance(rules_doc, dict):
            rules_doc = {}
        group_rules_raw = rules_doc.get("group_rules")
        umo_rules_raw = rules_doc.get("umo_rules")
        group_users_raw = rules_doc.get("user_blacklist_group")

        group_rules: dict[str, dict[str, Any]] = {}
        if isinstance(group_rules_raw, dict):
            for key, value in group_rules_raw.items():
                s_key = str(key).strip()
                if s_key:
                    group_rules[s_key] = _normalize_scope_rule(value)

        umo_rules: dict[str, dict[str, Any]] = {}
        if isinstance(umo_rules_raw, dict):
            for key, value in umo_rules_raw.items():
                s_key = str(key).strip()
                if s_key:
                    umo_rules[s_key] = _normalize_scope_rule(value)

        user_blacklist_global: list[str] = []
        if isinstance(rules_doc.get("user_blacklist_global"), list):
            for uid in rules_doc["user_blacklist_global"]:
                s_uid = str(uid).strip()
                if s_uid and s_uid not in user_blacklist_global:
                    user_blacklist_global.append(s_uid)

        user_blacklist_group: dict[str, list[str]] = {}
        if isinstance(group_users_raw, dict):
            for gid, users in group_users_raw.items():
                s_gid = str(gid).strip()
                if not s_gid or not isinstance(users, list):
                    continue
                cleaned: list[str] = []
                for uid in users:
                    s_uid = str(uid).strip()
                    if s_uid and s_uid not in cleaned:
                        cleaned.append(s_uid)
                if cleaned:
                    user_blacklist_group[s_gid] = cleaned

        protected = _normalize_plugins_list(rules_doc.get("protected_plugins", []))
        protected = [p for p in protected if p != PLUGIN_NAME and p != "*"]

        brain_disabled_groups: list[str] = []
        raw_bdg = rules_doc.get("brain_disabled_scopes")
        if isinstance(raw_bdg, list):
            for item in raw_bdg:
                s_item = str(item or "").strip()
                if s_item and s_item not in brain_disabled_groups:
                    brain_disabled_groups.append(s_item)

        default_group_mode = rules_doc.get("default_group_mode", "normal")
        if default_group_mode not in ("silent", "normal"):
            default_group_mode = "normal"
        private_default_brain_raw = rules_doc.get("private_default_brain", True)
        private_default_brain = (
            private_default_brain_raw
            if isinstance(private_default_brain_raw, bool)
            else True
        )

        known_groups: dict[str, dict[str, Any]] = {}
        raw_known = rules_doc.get("known_groups")
        if isinstance(raw_known, dict):
            for gid, info in raw_known.items():
                s_gid = str(gid or "").strip()
                if not s_gid or not isinstance(info, dict):
                    continue
                try:
                    last_seen = float(info.get("last_seen", 0.0) or 0.0)
                except (TypeError, ValueError):
                    last_seen = 0.0
                known_groups[s_gid] = {
                    "platform": str(info.get("platform") or ""),
                    "last_seen": last_seen,
                    "label": str(info.get("label") or ""),
                }
        known_groups = self._prune_known_groups(known_groups)

        group_capabilities: dict[str, dict[str, bool]] = {}
        raw_caps = rules_doc.get("group_capabilities")
        if isinstance(raw_caps, dict):
            for gid, caps in raw_caps.items():
                s_gid = str(gid or "").strip()
                if not s_gid or not isinstance(caps, dict):
                    continue
                group_capabilities[s_gid] = {
                    "brain": bool(caps.get("brain", False)),
                    "plugins": bool(caps.get("plugins", False)),
                }

        kb_bindings = {"global": [], "groups": {}}
        raw_kb = rules_doc.get("kb_bindings")
        if isinstance(raw_kb, dict):
            kb_bindings["global"] = _normalize_kb_names(raw_kb.get("global"))
            raw_groups = raw_kb.get("groups")
            if isinstance(raw_groups, dict):
                for gid, names in raw_groups.items():
                    s_gid = str(gid or "").strip()
                    if s_gid and isinstance(names, list):
                        # 空列表保留：表示该群显式禁用知识库，不继承全局
                        kb_bindings["groups"][s_gid] = _normalize_kb_names(names)

        new_state = {
            "version": 1,
            "global_rule": _normalize_scope_rule(rules_doc.get("global_rule")),
            "group_rules": group_rules,
            "umo_rules": umo_rules,
            "user_blacklist_global": user_blacklist_global,
            "user_blacklist_group": user_blacklist_group,
            "protected_plugins": protected,
            "brain_disabled_scopes": brain_disabled_groups,
            "group_admins": self._normalize_group_admins(rules_doc.get("group_admins")),
            "default_group_mode": default_group_mode,
            "private_default_brain": private_default_brain,
            "known_groups": known_groups,
            "group_capabilities": group_capabilities,
            "kb_bindings": kb_bindings,
        }
        self._state = new_state

    def get_bound_kb_names(self, group_id: str | None, umo: str = "") -> list[str]:
        """获取指定群生效的知识库名称列表。

        群在 ``kb_bindings.groups`` 中有自定义记录（含空列表）时用该群配置，
        否则回退全局 ``kb_bindings.global``；私聊或未知群直接用全局配置。

        Args:
            group_id: 群号字符串（私聊/未知传空或 None）。
            umo: 预留的会话唯一标识参数（当前不参与知识库作用域判定）。

        Returns:
            知识库名称列表的深拷贝。
        """
        _ = umo
        kb_cfg = self._state.get("kb_bindings") or {}
        global_names = kb_cfg.get("global", [])
        groups = kb_cfg.get("groups", {})
        gid = str(group_id or "").strip()
        if gid and isinstance(groups, dict) and gid in groups:
            return copy.deepcopy(groups[gid])
        return copy.deepcopy(global_names)

    def set_kb_binding(
        self, scope_type: str, scope_id: Any, kb_names: list[str] | None
    ) -> None:
        """设置全局或指定群的知识库绑定。

        Args:
            scope_type: ``"global"`` 或 ``"group"``。
            scope_id: 群号（global 时忽略）。
            kb_names: 知识库名称列表（None 在 global 时视为清空，在 group 时恢复继承全局）。

        Raises:
            ValueError: scope_type 非法、群号为空或 kb_names 非 None/list。
        """
        if scope_type not in ("global", "group"):
            raise ValueError(f"不支持的知识库作用域类型: {scope_type!r}")
        if kb_names is not None and not isinstance(kb_names, list):
            raise ValueError("kb_names 必须为字符串列表或 None")
        kb_cfg = self._state.setdefault("kb_bindings", {"global": [], "groups": {}})
        kb_cfg.setdefault("global", [])
        kb_cfg.setdefault("groups", {})
        cleaned = _normalize_kb_names(kb_names)
        if scope_type == "global":
            kb_cfg["global"] = cleaned
            return
        gid = _normalize_id(scope_id, "群号")
        if kb_names is None:
            kb_cfg["groups"].pop(gid, None)
        else:
            kb_cfg["groups"][gid] = cleaned

    @staticmethod
    def _prune_known_groups(
        known_groups: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """按最近活跃时间保留最多 _KNOWN_GROUPS_LIMIT 个群。"""
        if len(known_groups) <= _KNOWN_GROUPS_LIMIT:
            return known_groups
        ordered = sorted(
            known_groups.items(),
            key=lambda item: float(item[1].get("last_seen") or 0.0),
            reverse=True,
        )[:_KNOWN_GROUPS_LIMIT]
        return dict(ordered)

    @staticmethod
    def _normalize_group_admins(raw: Any) -> dict[str, list[str]]:
        """规范化群管理员映射 {group_id: [user_id, ...]}。"""
        result: dict[str, list[str]] = {}
        if not isinstance(raw, dict):
            return result
        for gid, users in raw.items():
            sg = str(gid or "").strip()
            if not sg or not isinstance(users, list):
                continue
            cleaned: list[str] = []
            for u in users:
                su = str(u or "").strip()
                if su and su not in cleaned:
                    cleaned.append(su)
            if cleaned:
                result[sg] = cleaned
        return result

    def is_group_admin(self, event: Any, group_id: Any = None) -> bool:
        """判断发送者是否为指定群（默认当前群）的群管理员（L0.5 级）。

        支持名单里写纯用户 ID 或带平台前缀（platform:user_id）的格式。
        """
        if event.is_private_chat():
            return False
        gid = (
            str(group_id).strip()
            if group_id is not None
            else str(event.get_group_id() or "").strip()
        )
        if not gid:
            return False
        admins = self._state.get("group_admins", {}).get(gid, [])
        uid = str(event.get_sender_id() or "").strip()
        platform = str(event.get_platform_name() or "").strip()
        candidates = {uid} if uid else set()
        if uid and platform:
            candidates.add(f"{platform}:{uid}")
        return bool(candidates.intersection(admins))

    def is_globally_disabled(
        self, plugin_name: str, *, protect_builtin_commands: bool = True
    ) -> bool:
        """判断某插件/模块是否在「全局规则」中处于禁用状态（用于限制群管理员越权开启）。

        注意：此处只看全局规则本身（不受管理员豁免或 protected_plugins 干扰，
        但 builtin_commands 若被保护则视为全局可用）。黑白名单里的 '*' 通配同样生效。
        """
        name = normalize_plugin_name(plugin_name)
        if not name or name == PLUGIN_NAME:
            return False
        if name == BUILTIN_COMMANDS_NAME and protect_builtin_commands:
            return False
        gr = self._state["global_rule"]
        matched = name in gr["plugins"] or "*" in gr["plugins"]
        return (not matched) if gr["mode"] == "whitelist" else matched

    def set_group_admin(
        self, group_id: str | int, user_id: str | int, enabled: bool
    ) -> None:
        """添加或移除指定群的分群管理员。"""
        gid = _normalize_id(group_id, "群号")
        uid = _normalize_id(user_id, "用户 ID")
        ga: dict[str, list[str]] = self._state.setdefault("group_admins", {})
        users = ga.get(gid, [])
        if enabled and uid not in users:
            users.append(uid)
        elif not enabled and uid in users:
            users.remove(uid)
        if users:
            ga[gid] = users
        else:
            ga.pop(gid, None)

    def list_group_admins(self, group_id: str | int) -> list[str]:
        """返回指定群的群管理员 ID 列表。"""
        gid = str(group_id).strip()
        return list(self._state.get("group_admins", {}).get(gid, []))

    def to_dict(self) -> dict[str, Any]:
        """返回当前完整规则文档的深拷贝（用于持久化和 Web API 返回）。"""
        return copy.deepcopy(self._state)

    def get_effective_rule(self, event: Any) -> tuple[str, dict[str, Any]]:
        """获取当前事件命中的作用域标签与规则副本。

        优先级：umo_rules > group_rules（群聊）> 隐式静默群规则 > global_rule。

        Returns:
            (作用域标签, 规则深拷贝)，标签形如 "umo:..." / "group:123" /
            "group_default_silent:123" / "global"。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        state = self._state
        if umo and umo in state["umo_rules"]:
            return f"umo:{umo}", copy.deepcopy(state["umo_rules"][umo])

        gid = (
            str(event.get_group_id() or "").strip()
            if not event.is_private_chat()
            else ""
        )
        if gid and gid in state["group_rules"]:
            return f"group:{gid}", copy.deepcopy(state["group_rules"][gid])

        if gid and state.get("default_group_mode") == "silent":
            return f"group_default_silent:{gid}", {
                "mode": "whitelist",
                "plugins": [],
            }

        return "global", copy.deepcopy(state["global_rule"])

    def is_implicit_silent(self, event: Any) -> bool:
        """判断当前事件是否处于「默认群静默」隐式作用域（未命中显式 UMO/群桶）。"""
        if event.is_private_chat():
            return False
        gid = str(event.get_group_id() or "").strip()
        if not gid or self._state.get("default_group_mode") != "silent":
            return False
        state = self._state
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if umo and umo in state["umo_rules"]:
            return False
        return gid not in state["group_rules"]

    def set_default_policy(
        self,
        default_group_mode: str | None = None,
        private_default_brain: bool | None = None,
    ) -> None:
        """设置默认群策略与私聊默认大脑开关。

        Raises:
            ValueError: default_group_mode 非 silent/normal 或 private_default_brain 非布尔。
        """
        if default_group_mode is not None and default_group_mode not in (
            "silent",
            "normal",
        ):
            raise ValueError("default_group_mode 必须为 silent 或 normal")
        if private_default_brain is not None and not isinstance(
            private_default_brain, bool
        ):
            raise ValueError("private_default_brain 必须为布尔值")
        if default_group_mode is not None:
            self._state["default_group_mode"] = default_group_mode
        if private_default_brain is not None:
            self._state["private_default_brain"] = private_default_brain

    def note_group_seen(
        self, group_id: Any, platform: str = "", label: str = ""
    ) -> None:
        """记录一个近期活跃过的群（纯内存更新，KV 落盘由调用方节流执行）。"""
        gid = _normalize_id(group_id, "群号")
        known = self._state.setdefault("known_groups", {})
        info = known.get(gid, {})
        known[gid] = {
            "platform": str(platform or info.get("platform") or ""),
            "last_seen": time.time(),
            "label": str(label or info.get("label") or ""),
        }
        self._state["known_groups"] = self._prune_known_groups(known)

    def set_group_names(self, names: dict[str, str]) -> None:
        """批量合并群名到 known_groups（纯同步内存更新，不改动已有群的活跃时间）。"""
        if not isinstance(names, dict) or not names:
            return
        known = self._state.setdefault("known_groups", {})
        for raw_gid, raw_name in names.items():
            gid = str(raw_gid or "").strip()
            label = str(raw_name or "").strip()
            if not gid or not label:
                continue
            info = known.get(gid)
            if info is None:
                # 目录补充的新群 last_seen 记 0，避免把最近活跃群挤出上限
                known[gid] = {
                    "platform": "aiocqhttp",
                    "last_seen": 0.0,
                    "label": label,
                }
            else:
                info["label"] = label
                if not info.get("platform"):
                    info["platform"] = "aiocqhttp"
        self._state["known_groups"] = self._prune_known_groups(known)

    def is_user_blacklisted(self, event: Any) -> bool:
        """判断用户是否命中全局或当前群黑名单（兼容平台前缀 ID 防撞号）。"""
        sender_id = str(event.get_sender_id() or "").strip()
        platform = str(event.get_platform_name() or "").strip()
        candidates = {sender_id} if sender_id else set()
        if sender_id and platform:
            candidates.add(f"{platform}:{sender_id}")

        state = self._state
        if candidates.intersection(state["user_blacklist_global"]):
            return True

        if not event.is_private_chat():
            gid = str(event.get_group_id() or "").strip()
            group_list = state["user_blacklist_group"].get(gid, [])
            if candidates.intersection(group_list):
                return True
        return False

    def is_plugin_allowed(
        self,
        event: Any,
        target_name: str,
        *,
        admin_bypass: bool = True,
        protect_builtin_commands: bool = True,
        extra_protected: Iterable[str] = (),
    ) -> bool:
        """判定目标插件/附属模块在当前事件上下文中是否允许使用。

        判定顺序：paper_gate 硬保护 → builtin_commands 开关保护 →
        （隐式静默群跳过 protected_plugins 与管理员豁免）→ protected_plugins /
        extra_protected → 管理员豁免 → 用户黑名单 → 当前作用域黑白名单。
        """
        name = normalize_plugin_name(target_name)
        if not name or name == PLUGIN_NAME:
            return True

        if name == BUILTIN_COMMANDS_NAME and protect_builtin_commands:
            return True

        implicit_silent = self.is_implicit_silent(event)
        state = self._state
        if not implicit_silent:
            protected_set = set(state["protected_plugins"]) | {
                normalize_plugin_name(p) for p in extra_protected if p is not None
            }
            protected_set.discard("")
            if name in protected_set:
                return True

            if admin_bypass and event.is_admin():
                return True

        if self.is_user_blacklisted(event):
            return False

        _, rule = self.get_effective_rule(event)
        plugins = rule["plugins"]
        matched = name in plugins or "*" in plugins
        if rule["mode"] == "whitelist":
            return matched
        return not matched

    def is_blocked_from_all_non_protected(
        self,
        event: Any,
        candidate_targets: Iterable[str],
        *,
        admin_bypass: bool = True,
        protect_builtin_commands: bool = True,
    ) -> bool:
        """判断是否应阻断该事件的所有非保护处理（含默认 LLM 兜底判定）。

        触发条件（需未被管理员豁免）：命中用户黑名单，或候选非保护目标非空且全部被拒。
        候选列表为空时只看用户黑名单，避免误杀没有第三方插件的普通会话。

        Returns:
            True 表示该会话的非保护功能整体被封禁。
        """
        # 管理员豁免时不因黑白名单触发整体阻断
        implicit_silent = self.is_implicit_silent(event)
        if not implicit_silent and admin_bypass and event.is_admin():
            return False
        if self.is_user_blacklisted(event):
            return True
        if implicit_silent:
            return True

        candidates = [
            normalize_plugin_name(t)
            for t in candidate_targets
            if normalize_plugin_name(t) and normalize_plugin_name(t) != PLUGIN_NAME
        ]
        if not candidates:
            return False
        return all(
            not self.is_plugin_allowed(
                event,
                c,
                admin_bypass=admin_bypass,
                protect_builtin_commands=protect_builtin_commands,
            )
            for c in candidates
        )

    def _scope_bucket(
        self, scope_type: str, scope_id: str | int | None
    ) -> tuple[str, str | None]:
        """校验作用域类型并返回存储桶标识，非法时抛 ValueError。"""
        st = str(scope_type).strip().lower()
        if st not in _VALID_SCOPES:
            raise ValueError(
                f"不支持的作用域类型: {scope_type}（应为 global/group/umo）"
            )
        if st == "global":
            return st, None
        return st, _normalize_id(scope_id, "作用域 ID")

    def set_mode(
        self,
        scope_type: str,
        scope_id: str | int | None,
        mode: str,
    ) -> None:
        """设置指定作用域的黑白名单模式。

        Raises:
            ValueError: scope_type 非法、mode 非 blacklist/whitelist 或作用域 ID 为空。
        """
        mode_str = str(mode).strip().lower()
        if mode_str not in _VALID_MODES:
            raise ValueError(f"模式必须为 blacklist 或 whitelist，收到: {mode!r}")
        st, sid = self._scope_bucket(scope_type, scope_id)
        state = self._state
        if st == "global":
            state["global_rule"]["mode"] = mode_str
        elif st == "group":
            assert sid is not None
            self._state.get("group_capabilities", {}).pop(sid, None)
            rule = state["group_rules"].get(sid, {"mode": mode_str, "plugins": []})
            rule["mode"] = mode_str
            state["group_rules"][sid] = rule
        else:
            assert sid is not None
            rule = state["umo_rules"].get(sid, {"mode": mode_str, "plugins": []})
            rule["mode"] = mode_str
            state["umo_rules"][sid] = rule

    def set_plugin_allowed(
        self,
        scope_type: str,
        scope_id: str | int | None,
        plugin_name: str,
        allowed: bool,
    ) -> None:
        """在指定作用域中启用或禁用某个插件/附属模块。

        Raises:
            ValueError: 参数非法、ID 为空或试图禁用门禁自身。
        """
        st, sid = self._scope_bucket(scope_type, scope_id)
        name = normalize_plugin_name(plugin_name)
        if not name:
            raise ValueError("插件名称不能为空")
        if name == PLUGIN_NAME and not allowed:
            raise ValueError("门禁自身 (paper_gate) 不可被禁用")

        if st == "global":
            rule = self._state["global_rule"]
        else:
            assert sid is not None
            if st == "group":
                # 手动细粒度调整某群插件时，退出群快捷能力简档模式，避免两套规则冲突
                self._state.get("group_capabilities", {}).pop(sid, None)
            bucket = (
                self._state["group_rules"]
                if st == "group"
                else self._state["umo_rules"]
            )
            rule = bucket.get(sid, {"mode": "blacklist", "plugins": []})
            bucket[sid] = rule

        plugins: list[str] = rule["plugins"]
        if rule["mode"] == "whitelist":
            if allowed and name not in plugins:
                plugins.append(name)
            elif not allowed and name in plugins:
                plugins.remove(name)
        else:
            if not allowed and name not in plugins:
                plugins.append(name)
            elif allowed and name in plugins:
                plugins.remove(name)

    def _rule_bucket_ref(
        self, st: str, sid: str | None
    ) -> tuple[dict[str, dict[str, Any]] | None, dict[str, Any] | None]:
        """按已校验的作用域返回 (存储桶字典, global_rule 引用)。"""
        if st == "global":
            return None, self._state["global_rule"]
        bucket = (
            self._state["group_rules"] if st == "group" else self._state["umo_rules"]
        )
        return bucket, None

    def ensure_whitelist_bucket(
        self,
        scope_type: str,
        scope_id: str | int | None = None,
        candidates: Iterable[str] = (),
    ) -> dict[str, Any]:
        """确保作用域桶为白名单模式；不存在的桶建空白名单，黑名单桶按候选集等价迁移。

        Args:
            scope_type: "group" / "umo" / "global"。
            scope_id: 作用域 ID（global 时忽略）。
            candidates: 从黑名单迁移为白名单时用于枚举「原本被放行项」的候选名。

        Returns:
            迁移/确保后的白名单桶深拷贝。
        """
        st, sid = self._scope_bucket(scope_type, scope_id)
        if st == "group" and sid is not None:
            self._state.get("group_capabilities", {}).pop(sid, None)
        bucket_map, global_rule = self._rule_bucket_ref(st, sid)
        if global_rule is not None:
            rule: dict[str, Any] | None = global_rule
        else:
            assert bucket_map is not None and sid is not None
            rule = bucket_map.get(sid)
        if rule is None:
            rule = {"mode": "whitelist", "plugins": []}
            assert bucket_map is not None and sid is not None
            bucket_map[sid] = rule
        elif rule["mode"] == "blacklist":
            denied = set(rule["plugins"])
            allowed_list: list[str] = []
            for cand in candidates:
                name = normalize_plugin_name(cand)
                if (
                    name
                    and name != "*"
                    and name not in denied
                    and "*" not in denied
                    and name not in allowed_list
                ):
                    allowed_list.append(name)
            rule["mode"] = "whitelist"
            rule["plugins"] = allowed_list
        return copy.deepcopy(rule)

    def set_scope_item_allowed(
        self,
        scope_type: str,
        scope_id: str | int | None,
        item_name: str,
        enabled: bool,
        *,
        candidates: Iterable[str] = (),
    ) -> dict[str, Any]:
        """在作用域白名单桶中单独开关一个模块/第三方插件/brain 名单项。

        单一事实源：直接读写作用域黑白名单桶，不再依赖 group_capabilities 短路。
        不存在的桶建空白名单，黑名单桶按 candidates 等价迁移成白名单；
        item 为 brain 且非全局作用域时同步调用 set_brain_enabled_for 维护关闭名单，
        非 brain 项迁移建桶时若大脑在 brain_disabled_scopes 中已关闭，则同步从白名单
        移除被候选集带入的 brain 项，避免桶显示允许 brain 但关闭名单又禁用的漂移。

        Args:
            scope_type: "group" / "umo" / "global"。
            scope_id: 作用域 ID（global 时忽略）。
            item_name: 目标项名称（非空且不能为 "*" 通配符）。
            enabled: True 加入白名单放行；False 从白名单移除。
            candidates: 黑名单桶迁移白名单时枚举已放行项的候选名列表。

        Returns:
            更新后的白名单桶深拷贝。

        Raises:
            ValueError: item_name 为空、为 "*" 或 enabled 非布尔值。
        """
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须为布尔值")
        raw_item = str(item_name or "").strip()
        if not raw_item:
            raise ValueError("item 不能为空")
        if raw_item == "*":
            raise ValueError("item 不能为通配符 '*'")
        name = normalize_plugin_name(raw_item)

        self.ensure_whitelist_bucket(scope_type, scope_id, candidates)
        st, sid = self._scope_bucket(scope_type, scope_id)
        bucket_map, global_rule = self._rule_bucket_ref(st, sid)
        if global_rule is not None:
            rule = global_rule
        else:
            assert bucket_map is not None and sid is not None
            rule = bucket_map[sid]
        plugins: list[str] = rule["plugins"]
        if enabled and name not in plugins:
            plugins.append(name)
        elif not enabled and name in plugins:
            plugins.remove(name)

        if name == "brain" and st != "global":
            self.set_brain_enabled_for(st, sid, enabled)
        elif st != "global":
            scope_key = f"{st}:{sid}"
            if scope_key in self._state.get("brain_disabled_scopes", []):
                if "brain" in plugins:
                    plugins.remove("brain")
        return copy.deepcopy(rule)

    def set_group_capability(
        self, group_id: str | int, capability: str, enabled: bool
    ) -> dict[str, Any]:
        """兼容旧调用：按群开关单个名单项（等价于 set_scope_item_allowed('group', ...)）。"""
        return self.set_scope_item_allowed("group", group_id, capability, enabled)

    def is_whitelist_mode(self, event: Any) -> bool:
        """返回当前事件生效的作用域是否为白名单模式。"""
        _, rule = self.get_effective_rule(event)
        return rule.get("mode") == "whitelist"

    def should_silently_block(
        self,
        event: Any,
        *,
        block_llm_when_blocked: bool = True,
        admin_bypass: bool = True,
        protect_builtin_commands: bool = True,
    ) -> bool:
        """判断当前消息是否应被门禁静默拦截（用于阻断默认 LLM 与未授权回复）。

        触发条件：
        1) 命中用户黑名单，且调用方允许阻断（不受管理员豁免影响黑名单安全约束时除外）；
        2) 当前作用域处于 whitelist 白名单模式，或命中隐式静默群——
           注意：白名单未放行 brain 时，**管理员也不能豁免「默认 LLM 兜底闲聊」拦截**
           （否则关闭群大脑后原生 LLM 会钻管理员豁免空子继续接话）；第三方插件 handler
           自身的放行仍由 is_plugin_allowed 的 admin_bypass 控制，不受此处影响。

        Args:
            event: 消息事件（调用前若已产出结果可据此跳过）。
            block_llm_when_blocked: 用户黑名单拦截 LLM 的全局开关。
            admin_bypass: 管理员豁免开关（仅对用户黑名单豁免生效）。
            protect_builtin_commands: 内置指令保护开关。

        Returns:
            True 表示应直接静默终止事件并阻止默认 LLM。
        """
        if block_llm_when_blocked and self.is_user_blacklisted(event):
            if not (
                admin_bypass and event.is_admin() and not self.is_implicit_silent(event)
            ):
                return True
        if self.is_implicit_silent(event) or self.is_whitelist_mode(event):
            return True
        # 非白名单模式下，若大脑在规则/开关层面已被关闭，也不让默认 LLM 兜底闲聊
        if event.is_private_chat():
            return False
        _, rule = self.get_effective_rule(event)
        plugins = rule.get("plugins", [])
        brain_listed = "brain" in plugins or "*" in plugins
        brain_in_blacklist = (
            brain_listed if rule.get("mode") == "blacklist" else not brain_listed
        )
        disabled_scopes = set(self._state.get("brain_disabled_scopes", []))
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        gid = str(event.get_group_id() or "").strip()
        brain_toggled_off = (umo and f"umo:{umo}" in disabled_scopes) or (
            gid and f"group:{gid}" in disabled_scopes
        )
        return bool(brain_in_blacklist or brain_toggled_off)

    def is_brain_allowed_by_rule(
        self,
        event: Any,
        *,
        admin_bypass: bool = True,
        protect_builtin_commands: bool = True,
    ) -> bool:
        """按作用域黑白名单判断大脑闲聊是否被允许（大脑目标名为 brain）。

        注意：这里与 hard-protected 的 paper_gate 不同，brain 在黑名单模式下默认放行，
        在白名单模式下必须显式 allow brain 或包含 '*' 才放行（除非管理员豁免）。
        """
        flags_ok = self.is_plugin_allowed(
            event,
            "brain",
            admin_bypass=admin_bypass,
            protect_builtin_commands=protect_builtin_commands,
        )
        return flags_ok

    def is_brain_enabled_for(self, event: Any, global_enabled: bool) -> bool:
        """判断自研大脑是否在当前会话/群启用（独立于插件黑白名单自保护）。

        若当前群（group:<gid>）、UMO（umo:<origin>）在 brain_disabled_scopes 中，则强制关闭；
        否则返回全局 brain.enable 开关状态。

        Args:
            event: 消息事件。
            global_enabled: 全局 brain.enable 配置值。

        Returns:
            True 表示该会话允许大脑回复。
        """
        if not global_enabled:
            return False
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        disabled = set(self._state.get("brain_disabled_scopes", []))
        if umo and f"umo:{umo}" in disabled:
            return False
        if not event.is_private_chat():
            gid = str(event.get_group_id() or "").strip()
            if gid and f"group:{gid}" in disabled:
                return False
        if event.is_private_chat() and not self._state.get(
            "private_default_brain", True
        ):
            return False
        return True

    def set_brain_enabled_for(
        self,
        scope_type: str,
        scope_id: str | int | None,
        enabled: bool,
    ) -> None:
        """开启或关闭指定作用域的大脑回复（global 表示从关闭名单中移除所有群组）。

        Args:
            scope_type: "global" / "group" / "umo"。
            scope_id: 群号或 UMO（global 时可传 None 清空所有单群关闭）。
            enabled: True 开启大脑；False 关闭大脑。
        """
        st, sid = self._scope_bucket(scope_type, scope_id)
        scopes: list[str] = self._state.setdefault("brain_disabled_scopes", [])
        if st == "global":
            # global off 由全局 brain.enable=False 负责；此处 global on 表示一键恢复所有被单独关闭的群
            if enabled:
                self._state["brain_disabled_scopes"] = []
            return
        assert sid is not None
        key = f"{st}:{sid}"
        if enabled and key in scopes:
            scopes.remove(key)
        elif not enabled and key not in scopes:
            scopes.append(key)

    def reset_scope(
        self,
        scope_type: str,
        scope_id: str | int | None = None,
        *,
        clear_group_users: bool = False,
    ) -> None:
        """重置指定作用域规则；global 重置回默认黑名单空列表。"""
        st, sid = self._scope_bucket(scope_type, scope_id)
        if st == "global":
            self._state["global_rule"] = {"mode": "blacklist", "plugins": []}
        elif st == "group":
            assert sid is not None
            self._state["group_rules"].pop(sid, None)
            self._state.get("group_capabilities", {}).pop(sid, None)
            kb_cfg = self._state.get("kb_bindings")
            if isinstance(kb_cfg, dict) and isinstance(kb_cfg.get("groups"), dict):
                kb_cfg["groups"].pop(sid, None)
            if clear_group_users:
                self._state["user_blacklist_group"].pop(sid, None)
        else:
            assert sid is not None
            self._state["umo_rules"].pop(sid, None)

    def set_user_blacklisted(
        self,
        user_id: str | int,
        group_id: str | int | None,
        blacklisted: bool,
    ) -> None:
        """设置用户全局或分群黑名单；移除后自动清理空列表 key。"""
        uid = _normalize_id(user_id, "用户 ID")
        if group_id is None or str(group_id).strip() == "":
            g_list = self._state["user_blacklist_global"]
            if blacklisted and uid not in g_list:
                g_list.append(uid)
            elif not blacklisted and uid in g_list:
                g_list.remove(uid)
            return

        gid = _normalize_id(group_id, "群号")
        group_map = self._state["user_blacklist_group"]
        users = group_map.get(gid, [])
        if blacklisted and uid not in users:
            users.append(uid)
        elif not blacklisted and uid in users:
            users.remove(uid)
        if users:
            group_map[gid] = users
        else:
            group_map.pop(gid, None)


__all__ = [
    "BUILTIN_COMMANDS_NAME",
    "CONTEXT_ALIAS",
    "DEFAULT_RULES_DOC",
    "PLUGIN_NAME",
    "GateEngine",
    "normalize_plugin_name",
    "resolve_handler_target",
    "resolve_tool_target",
]
