"""Exercise the actual Teams adapter, turn binding, registry and MCP dispatch."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx

from agent.bundled_skills import iter_on_demand_skills
from agent.codex_bridge import BUSINESS_TOOLS, BusinessBridge
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.turn_context import TurnContext, set_current_turn, reset_current_turn
from marlow_cli.tools_config import _get_platform_tools
from model_tools import get_tool_definitions, handle_function_call
from plugins.platforms.teams.adapter import MessageEvent, TeamsPlatformAdapter
from plugins.platforms.teams import chat_context as ctx
from tools.teams_chat_history import history

NAME = "teams_chat_history"
USER = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CHAT = "19:sample@thread.v2"


def row(n, body):
    return {"id": str(n), "chatId": CHAT, "from": {"user": {"id": USER}},
            "createdDateTime": f"2026-06-01T12:{n:02}:00Z", "body": {"content": body}}


class HistoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"TEAMS_CHAT_DELEGATED_CLIENT_ID": "client"}))
        self.enterContext(patch.object(ctx, "delegated_token", return_value="test-only"))
        client = httpx.AsyncClient
        self.requests = []

        def respond(request):
            self.requests.append(request)
            if request.url.path.endswith("/40"):
                return httpx.Response(200, json=row(40, "你怎么看"))
            before = request.url.params["$filter"].split("T12:")[1][:2]
            messages = [row(i, {28: "校友也要报名", 21: "校友可以用邮箱验证"}.get(i, str(i)))
                        for i in range(int(before) - 1, 0, -1)]
            return httpx.Response(200, json={"value": messages[:int(request.url.params["$top"])]})

        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=lambda **kw: client(
            transport=httpx.MockTransport(respond), **kw)))
        adapter = object.__new__(TeamsPlatformAdapter)
        adapter._tenant_id, adapter._bot_client_id = "tenant", "bot"
        self.source = SessionSource(platform=Platform("teams"), chat_type="group", user_id=USER,
                                    chat_id=json.dumps(["tenant", "bot", CHAT]))
        event = MessageEvent(text="你怎么看", source=self.source, message_id="40", raw_message={})
        self.preview = await adapter.enrich_authorized_event(event)
        self.turn = TurnContext.from_source(self.source, turn_id="turn", session_key="key",
                                            session_id="session")

    async def test_registered_bridge_can_go_further(self):
        self.assertNotIn("校友", self.preview.channel_context)
        self.assertIn(NAME, BUSINESS_TOOLS)
        self.assertTrue(list(iter_on_demand_skills("teams-chat-context", trusted_runtime=True)))
        toolsets = _get_platform_tools({}, "teams")
        self.assertIn(NAME, toolsets)
        self.assertNotIn(NAME, _get_platform_tools({"platform_toolsets": {"teams": []}}, "teams"))
        defs = get_tool_definitions(enabled_toolsets=sorted(toolsets), quiet_mode=False,
                                    skip_tool_search_assembly=True)
        schemas = [d["function"] for d in defs if d["function"]["name"] == NAME]
        self.assertEqual(len(schemas), 1)
        agent = SimpleNamespace(business_schemas=lambda: schemas,
                                _dispatch_business_tool=handle_function_call,
                                _business_threads_lock=threading.Lock(), _business_threads=set(),
                                _interrupt_requested=False, _tool_can_write=lambda *_: False,
                                _tool_guardrails=Mock())
        bridge = BusinessBridge(agent)
        self.addCleanup(bridge.close)
        token = set_current_turn(self.turn)
        try:
            bridge.activate()
        finally:
            reset_current_turn(token)

        def call(key, **args):
            req = {"method": "tools/call", "id": key, "params": {"name": NAME, "arguments": args}}
            with ThreadPoolExecutor(max_workers=1) as workers:
                response = workers.submit(bridge.request, req).result()
            return json.loads(response["content"][0]["text"])

        first = call("1", limit=3)
        self.assertEqual([m["body"] for m in first["messages"]], ["31", "32", "33"])
        self.assertEqual(first, call("1", limit=3))
        result = call("2", query="校友", limit=1)
        self.assertEqual(result["messages"][0]["body"], "校友也要报名")
        self.assertTrue(result["more"])
        self.assertEqual(call("3", query="校友")["messages"][0]["body"], "校友可以用邮箱验证")
        self.assertEqual(call("4", limit=2)["messages"][0]["body"], "29")
        self.assertEqual(len(self.requests), 6)
        self.assertNotIn("teams_history", self.source.to_dict())
        bridge.deactivate()
        with self.assertRaises(PermissionError):
            call("5")

    async def test_failed_refresh_drops_previous_access(self):
        with patch.object(ctx, "read_graph", side_effect=PermissionError()):
            out = await ctx.enrich(self.preview, None, "tenant", "bot", "client")
        self.assertNotIn("teams_history", out.source.metadata)
        self.assertIn("unavailable", out.channel_context)

    async def test_scope_and_limits(self):
        self.assertEqual(json.loads(history({}))["status"], "unavailable")
        for key, value in [("chat_type", "dm"), ("chat_id", "other"), ("user_id", "other")]:
            import dataclasses
            source = dataclasses.replace(self.source, **{key: value})
            turn = TurnContext.from_source(source, turn_id="test", session_key="k", session_id="s")
            token = set_current_turn(turn)
            try:
                self.assertEqual(json.loads(history({}))["status"], "unavailable")
            finally:
                reset_current_turn(token)
        token = set_current_turn(self.turn)
        try:
            for args in [{"chat_id": "other"}, {"limit": 100}, {"query": 42}, {"url": "other"}]:
                self.assertEqual(json.loads(history(args))["status"], "invalid_arguments")
            self.assertEqual(len(self.requests), 2)
            for i in range(8):
                result = json.loads(history({"limit": 1}))
                self.assertEqual(result["calls_left"], 7-i)
            self.assertEqual(json.loads(history({}))["status"], "budget_exhausted")
            self.assertEqual(len(self.requests), 10)
        finally:
            reset_current_turn(token)
