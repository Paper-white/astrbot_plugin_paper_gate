"""GateEngine 规则引擎单元测试。"""

from __future__ import annotations

import pytest
from data.plugins.astrbot_plugin_paper_gate.gate_engine import (
    BUILTIN_COMMANDS_NAME,
    CONTEXT_ALIAS,
    PLUGIN_NAME,
    GateEngine,
    normalize_plugin_name,
)

from tests.conftest import FakeEvent


class TestNormalize:
    def test_alias_and_case(self) -> None:
        assert normalize_plugin_name(" AstrBot ") == CONTEXT_ALIAS
        assert normalize_plugin_name("Group_Context") == CONTEXT_ALIAS
        assert normalize_plugin_name("MyPlugin") == "myplugin"
        assert normalize_plugin_name("*") == "*"
        assert normalize_plugin_name(None) == ""


class TestDefaultAndScopePriority:
    def test_default_allows_all_except_blacklist(self) -> None:
        engine = GateEngine()
        event = FakeEvent(group_id="123456")
        assert engine.is_plugin_allowed(event, "any_plugin") is True
        assert engine.is_plugin_allowed(event, "echo_demo") is True

    def test_scope_priority_umo_over_group_over_global(self) -> None:
        engine = GateEngine()
        event = FakeEvent(group_id="100", umo="aiocqhttp:GroupMessage:100")
        engine.set_mode("global", None, "blacklist")
        engine.set_plugin_allowed("global", None, "foo", False)
        assert engine.is_plugin_allowed(event, "foo") is False

        engine.set_plugin_allowed("group", 100, "foo", True)
        assert engine.is_plugin_allowed(event, "foo") is True

        # UMO 规则独立，设为白名单且不含 foo -> 禁用
        engine.set_mode("umo", event.unified_msg_origin, "whitelist")
        engine.set_plugin_allowed("umo", event.unified_msg_origin, "bar", True)
        scope_label, rule = engine.get_effective_rule(event)
        assert scope_label == f"umo:{event.unified_msg_origin}"
        assert rule == {"mode": "whitelist", "plugins": ["bar"]}
        assert engine.is_plugin_allowed(event, "foo") is False
        assert engine.is_plugin_allowed(event, "bar") is True

    def test_group_and_private_isolation(self) -> None:
        engine = GateEngine()
        engine.set_plugin_allowed("group", "111", "foo", False)
        g1 = FakeEvent(group_id="111")
        g2 = FakeEvent(group_id="222")
        priv = FakeEvent(private=True, sender_id="111")
        assert engine.is_plugin_allowed(g1, "foo") is False
        assert engine.is_plugin_allowed(g2, "foo") is True
        assert engine.is_plugin_allowed(priv, "foo") is True

    def test_telegram_negative_group_id(self) -> None:
        engine = GateEngine()
        # 模拟 CommandFilter 把字符串参数转成 int 的情况（负数或纯数字）
        engine.set_plugin_allowed("group", -100123456789, "foo", False)
        ev = FakeEvent(group_id="-100123456789", platform="telegram")
        assert engine.is_plugin_allowed(ev, "foo") is False
        assert engine.to_dict()["group_rules"]["-100123456789"] == {
            "mode": "blacklist",
            "plugins": ["foo"],
        }

    def test_get_effective_rule_returns_copy(self) -> None:
        engine = GateEngine()
        _, rule = engine.get_effective_rule(FakeEvent())
        rule["plugins"].append("injected")
        assert engine.get_effective_rule(FakeEvent())[1]["plugins"] == []
        doc = engine.to_dict()
        doc["global_rule"]["mode"] = "whitelist"
        assert engine.to_dict()["global_rule"]["mode"] == "blacklist"

    def test_whitelist_and_wildcard(self) -> None:
        engine = GateEngine()
        engine.set_mode("group", 123, "whitelist")
        ev = FakeEvent(group_id=123)
        assert engine.is_plugin_allowed(ev, "foo") is False
        engine.set_plugin_allowed("group", 123, "foo", True)
        assert engine.is_plugin_allowed(ev, "foo") is True
        engine.set_plugin_allowed("group", 123, "*", True)
        assert engine.is_plugin_allowed(ev, "bar") is True

    def test_paper_gate_hard_protected(self) -> None:
        engine = GateEngine()
        engine.set_mode("global", None, "whitelist")
        ev = FakeEvent()
        assert engine.is_plugin_allowed(ev, PLUGIN_NAME) is True
        with pytest.raises(ValueError):
            engine.set_plugin_allowed("global", None, PLUGIN_NAME, False)


class TestProtectionAndAdmin:
    def test_builtin_commands_protection_toggle(self) -> None:
        engine = GateEngine()
        engine.set_plugin_allowed("global", None, BUILTIN_COMMANDS_NAME, False)
        ev = FakeEvent()
        assert (
            engine.is_plugin_allowed(
                ev, BUILTIN_COMMANDS_NAME, protect_builtin_commands=True
            )
            is True
        )
        assert (
            engine.is_plugin_allowed(
                ev, BUILTIN_COMMANDS_NAME, protect_builtin_commands=False
            )
            is False
        )

    def test_protected_plugins_in_rule_doc(self) -> None:
        engine = GateEngine({"protected_plugins": ["VIPPlugin"]})
        engine.set_plugin_allowed("global", None, "vipplugin", False)
        assert engine.is_plugin_allowed(FakeEvent(), "vipplugin") is True

    def test_admin_bypass_semantics(self) -> None:
        engine = GateEngine()
        engine.set_plugin_allowed("global", None, "foo", False)
        engine.set_user_blacklisted("888", None, True)
        admin_ev = FakeEvent(sender_id="888", admin=True)
        assert engine.is_plugin_allowed(admin_ev, "foo", admin_bypass=True) is True
        assert engine.is_plugin_allowed(admin_ev, "foo", admin_bypass=False) is False


class TestUserBlacklistAndCrossPlatform:
    def test_group_vs_global_blacklist_and_cleanup(self) -> None:
        engine = GateEngine()
        engine.set_user_blacklisted(10001, 123456, True)
        g_same = FakeEvent(group_id=123456, sender_id=10001)
        g_other = FakeEvent(group_id=999, sender_id=10001)
        assert engine.is_user_blacklisted(g_same) is True
        assert engine.is_plugin_allowed(g_same, "any") is False
        assert engine.is_user_blacklisted(g_other) is False

        engine.set_user_blacklisted(10001, 123456, False)
        assert "123456" not in engine.to_dict()["user_blacklist_group"]

        engine.set_user_blacklisted(10001, None, True)
        assert engine.is_user_blacklisted(g_other) is True

    def test_platform_prefixed_blacklist_avoids_collision(self) -> None:
        engine = GateEngine()
        # 仅封 telegram:888 时，QQ(aiocqhttp) 的 888 不应被封
        engine.set_user_blacklisted("telegram:888", None, True)
        qq_ev = FakeEvent(sender_id=888, platform="aiocqhttp", private=True)
        tg_ev = FakeEvent(sender_id=888, platform="telegram", private=True)
        assert engine.is_user_blacklisted(qq_ev) is False
        assert engine.is_user_blacklisted(tg_ev) is True

    def test_blocked_from_all_non_protected_edges(self) -> None:
        engine = GateEngine()
        engine.set_mode("global", None, "whitelist")
        ev = FakeEvent()
        # 白名单全拒，但没有候选插件时只返回 False（不误杀纯 LLM 闲聊）
        assert (
            engine.is_blocked_from_all_non_protected(
                ev, [], admin_bypass=True, protect_builtin_commands=True
            )
            is False
        )
        assert (
            engine.is_blocked_from_all_non_protected(
                ev, ["foo"], admin_bypass=True, protect_builtin_commands=True
            )
            is True
        )
        # 用户黑名单则即便无候选也拦截
        engine.set_user_blacklisted("10001", None, True)
        assert (
            engine.is_blocked_from_all_non_protected(
                ev, [], admin_bypass=False, protect_builtin_commands=True
            )
            is True
        )


class TestValidation:
    @pytest.mark.parametrize("bad", ["", "   ", None])
    def test_empty_id_rejected(self, bad: object) -> None:
        engine = GateEngine()
        with pytest.raises(ValueError):
            engine.set_mode("group", bad, "blacklist")
        with pytest.raises(ValueError):
            engine.set_user_blacklisted(bad, None, True)

    def test_invalid_mode_and_scope(self) -> None:
        engine = GateEngine()
        with pytest.raises(ValueError):
            engine.set_mode("group", "123", "deny")
        with pytest.raises(ValueError):
            engine.set_mode("channel", "123", "blacklist")

    def test_reset_scope(self) -> None:
        engine = GateEngine()
        engine.set_mode("group", 123, "whitelist")
        engine.set_plugin_allowed("group", 123, "foo", True)
        engine.set_user_blacklisted("999", 123, True)
        engine.reset_scope("group", 123, clear_group_users=True)
        doc = engine.to_dict()
        assert "123" not in doc["group_rules"]
        assert "123" not in doc["user_blacklist_group"]

        engine.set_mode("global", None, "whitelist")
        engine.reset_scope("global")
        assert engine.to_dict()["global_rule"] == {"mode": "blacklist", "plugins": []}
