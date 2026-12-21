"""A group caller can never approve its own requested host action."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.group_approval import group_turn
from gateway.turn_context import get_current_turn
from tools import approval
from tools.action_intent import build_action_intent


def intent(command="kubectl get pods"):
    return build_action_intent(tool_name="terminal", args={"command": command}, builder={
        "action_type": "runtime.execution", "operation": "terminal", "target": "cluster",
        "reason": "Requested cluster access", "impact": "Reads cluster state",
    })


class Runner:
    def __init__(self, target):
        self.target = target
        self.route = dict(adapter=target, chat_id="admin-dm", metadata={},
                          authorized_user_id="admin", binary=True, title="Action Approval Required",
                          admin_routed=True, admin_platform=Platform.TELEGRAM)

    def handle(self):
        pass

    def _resolve_approval_delivery_route(self, **kwargs):
        assert kwargs["kind"] == "action_intent"
        assert kwargs["source"].user_id == "member"
        return self.route


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,approved", [("once", True), ("deny", False)])
async def test_exact_admin_request_and_context_cleanup(choice, approved):
    async def send(**kwargs):
        assert kwargs["authorized_user_id"] == "admin" and kwargs["binary"]
        assert "kubectl get pods" in kwargs["command"]
        assert kwargs["chat_id"] == "admin-dm"
        assert approval.resolve_gateway_approval(kwargs["session_key"], choice,
                                                 request_id=kwargs["request_id"]) == 1
        return NS(success=True)
    target = NS(send_exec_approval=AsyncMock(side_effect=send))
    runner = Runner(target)
    adapter = NS(_message_handler=runner.handle)
    loop = asyncio.get_running_loop()
    def work():
        original = approval.set_super_admin_context(True)
        try:
            with group_turn(adapter, "member", "group", loop):
                key = approval.get_current_session_key()
                assert not approval.is_super_admin_context()
                assert get_current_turn().actor.user_ids == frozenset({"member"})
                decision = approval.request_action_intent_approval(intent())
            assert approval.is_super_admin_context()
            assert key not in approval._gateway_notify_cbs
            assert get_current_turn() is None
            return decision
        finally:
            approval.reset_super_admin_context(original)
    decision = await asyncio.to_thread(work)
    assert decision["approved"] is approved
    target.send_exec_approval.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "offline", "send", "origin", "platform", "oversize", "wrong_kind"])
async def test_fail_closed_without_blocking_knowledge(failure):
    target = NS(send_exec_approval=AsyncMock(return_value=NS(success=failure != "send")))
    runner = Runner(target)
    adapter = NS(_message_handler=runner.handle if failure != "missing" else None)
    if failure == "origin":
        runner.route["admin_routed"] = False
    if failure == "platform":
        runner.route["admin_platform"] = Platform.FEISHU
    loop = asyncio.get_running_loop()
    def work():
        with group_turn(adapter, "member", "group", None if failure == "offline" else loop):
            if failure == "wrong_kind":
                callback = approval._gateway_notify_cbs[approval.get_current_session_key()]
                with pytest.raises(PermissionError):
                    callback({"kind": "command", "request_id": "request"})
                return {"approved": False}
            return approval.request_action_intent_approval(intent("x" * 3000 if failure == "oversize" else "kubectl get pods"))
    result = await asyncio.to_thread(work)
    assert result["approved"] is False
    if failure != "send":
        target.send_exec_approval.assert_not_awaited()


def test_exit_without_action_needs_no_live_gateway():
    with group_turn(NS(), "member", "group", None):
        assert get_current_turn() is not None
    assert get_current_turn() is None
