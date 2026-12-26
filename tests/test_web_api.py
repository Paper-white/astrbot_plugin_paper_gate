"""Web API 响应信封与参数校验测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl

import pytest
from astrbot.api.web import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_paper_gate.brain import BrainService
from data.plugins.astrbot_plugin_paper_gate.web_api import GateWebAPI

from tests.test_main_router import _cfg


class _FakeRequestObj:
    def __init__(
        self,
        method: str = "GET",
        path: str = "/api/v1/plugins/extensions/paper_gate/overview",
        query: dict[str, str] | None = None,
        body: Any = None,
    ) -> None:
        self.method = method
        self.url = SimpleNamespace(path=path)
        self.headers = {"content-type": "application/json"}
        self.cookies: dict[str, str] = {}
        self.client = None
        qs_str = "&".join(f"{k}={v}" for k, v in (query or {}).items())
        self.query_params = SimpleNamespace(multi_items=lambda: parse_qsl(qs_str))
        self._body = body

    async def body(self) -> bytes:
        if self._body is None:
            return b""
        if isinstance(self._body, (dict, list)):
            return json.dumps(self._body).encode("utf-8")
        return str(self._body).encode("utf-8")

    async def json(self) -> Any:
        b = await self.body()
        return json.loads(b.decode("utf-8"))


@pytest.fixture
def web_env(tmp_path: Path) -> Any:
    from tests.test_main_router import _TestableGate

    cfg = _cfg()
    gate = _TestableGate.__new__(_TestableGate)
    import asyncio

    from data.plugins.astrbot_plugin_paper_gate.gate_engine import GateEngine
    from data.plugins.astrbot_plugin_paper_gate.module_loader import ModuleLoader

    gate.config = cfg
    gate.engine = GateEngine()
    gate._rule_lock = asyncio.Lock()
    gate._kv_store = {}
    gate.plugin_id = "paper-white/paper_gate"
    fake_log = SimpleNamespace(
        info=print, error=print, warning=print, debug=print, exception=print
    )
    gate.logger = fake_log
    gate.loader = ModuleLoader(
        tmp_path,
        star_instance=gate,
        logger=fake_log,
        data_base_dir=tmp_path / "mods",
    )
    gate.brain = BrainService(gate, data_dir=tmp_path / "brain", logger=gate.logger)
    gate.web_api = GateWebAPI(gate)
    return gate


async def _call(handler: Any, req_obj: _FakeRequestObj) -> tuple[int, dict[str, Any]]:
    preq = PluginRequest(req_obj)
    with bind_request_context(preq):
        resp = await handler()
    status = resp.status_code
    body = json.loads(bytes(resp.body).decode("utf-8"))
    return status, body


class TestWebAPI:
    async def test_overview_and_rules(self, web_env: Any) -> None:
        status, body = await _call(
            web_env.web_api.overview, _FakeRequestObj(query={"group_id": "123"})
        )
        assert status == 200
        assert body["status"] == "ok"
        assert "active_scope" in body["data"]
        assert "brain" in body["data"]

        s2, b2 = await _call(web_env.web_api.rules, _FakeRequestObj())
        assert s2 == 200 and b2["data"]["version"] == 1

    async def test_update_rules_actions_and_400(self, web_env: Any) -> None:
        api = web_env.web_api
        # 正常 set_plugin
        s, b = await _call(
            api.update_rules,
            _FakeRequestObj(
                "POST",
                body={
                    "action": "set_plugin",
                    "scope_type": "group",
                    "scope_id": 123,
                    "plugin_name": "foo",
                    "allowed": False,
                },
            ),
        )
        assert s == 200 and b["status"] == "ok"

        # 非 bool allowed -> 400
        s2, b2 = await _call(
            api.update_rules,
            _FakeRequestObj(
                "POST",
                body={
                    "action": "set_plugin",
                    "scope_type": "group",
                    "scope_id": "123",
                    "plugin_name": "foo",
                    "allowed": "yes",
                },
            ),
        )
        assert s2 == 400 and b2["status"] == "error"

        # 非法 mode -> 400
        s3, b3 = await _call(
            api.update_rules,
            _FakeRequestObj(
                "POST",
                body={"action": "set_mode", "scope_type": "global", "mode": "ban"},
            ),
        )
        assert s3 == 400 and b3["status"] == "error"

        # 非 JSON dict body -> 400
        s4, b4 = await _call(
            api.update_rules, _FakeRequestObj("POST", body="not-json{")
        )
        assert s4 == 400 and b4["status"] == "error"

        # user_blacklist 数字 user_id
        s5, b5 = await _call(
            api.update_rules,
            _FakeRequestObj(
                "POST",
                body={
                    "action": "user_blacklist",
                    "user_id": 10001,
                    "group_id": None,
                    "blacklisted": True,
                },
            ),
        )
        assert s5 == 200 and b5["status"] == "ok"

    async def test_memory_endpoints(self, web_env: Any) -> None:
        api = web_env.web_api
        s, b = await _call(
            api.update_memory,
            _FakeRequestObj(
                "POST",
                body={"action": "add", "text": "用户爱吃草莓", "scope_key": "global"},
            ),
        )
        assert s == 200 and b["status"] == "ok"
        mid = b["data"]["memory"]["id"]

        s2, b2 = await _call(api.get_memory, _FakeRequestObj())
        assert s2 == 200 and b2["data"]["stats"]["long_term_count"] == 1

        s3, b3 = await _call(
            api.update_memory,
            _FakeRequestObj("POST", body={"action": "delete", "id": mid}),
        )
        assert s3 == 200 and b3["status"] == "ok"

        s4, b4 = await _call(
            api.update_memory,
            _FakeRequestObj("POST", body={"action": "delete", "id": "nonexist"}),
        )
        assert s4 == 400 and b4["status"] == "error"
