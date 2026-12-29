"""Shared conversation access is independent of host execution authority."""
import asyncio
import os
from pathlib import Path
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from agent import shared_access
from gateway.config import Platform, PlatformConfig
from gateway.group_approval import group_turn
from gateway.platforms.feishu import FeishuAdapter
from gateway.run import GatewayRunner
from marlow_state import SessionDB
from run_agent import AIAgent
from tools import approval


@pytest.fixture
def profile(monkeypatch, tmp_path):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "runtime:\n  codex:\n    unrestricted_execution: true\n"
        "memory:\n  personal_assistant: {enabled: true, shared_knowledge: true}\n"
    )
    return tmp_path


@pytest.fixture
def member(profile):
    a = AIAgent(platform="feishu", user_id="member", chat_id="group", chat_type="group",
                shared_member=True, conversation_persistence_policy="none", conversation_shared=True)
    yield a
    a.close()


def test_only_common_tools_and_historical_private_recall(profile, member):
    assert not member._personal and member._memory_access is None
    assert not member.environment.unrestricted_execution
    assert member.valid_tool_names == {"session_search", "knowledge_search", "terminal"}
    db = SessionDB(profile / "state.db")
    try:
        db.create_session("before-rollout", "telegram")
        db.append_message("before-rollout", "user", "Dashboard 验收周五进行")
        db.append_message("before-rollout", "tool", "Dashboard INTERNAL")
        for tool in ["session_search", "knowledge_search"]:
            response = member._dispatch_business_tool(tool, {"query": "Dashboard"})
            assert "验收周五进行" in response and "INTERNAL" not in response
        for tool in ["send_message", "write_file", "cronjob", "delegate_task", "read_file"]:
            with pytest.raises(PermissionError):
                member._dispatch_business_tool(tool, {})
    finally:
        db.close()


def test_member_terminal_without_admin_context_denied(member):
    with pytest.raises(PermissionError):
        member._dispatch_business_tool("terminal", {"command": "pwd"})
    with pytest.raises(PermissionError):
        member._dispatch_business_tool("terminal", {"command": "pwd", "workdir": "/"})


@pytest.mark.parametrize("command", [
    "gh pr view 42 --repo example/project --json title,files,statusCheckRollup",
    "gh pr diff 42 --repo example/project",
    "git status", "ls", "mkdir reports", "pwd > output", "printf kubectl",
    "kubectl rollout status deployment/app -n apps",
])
def test_teams_member_runs_directly_in_workspace(profile, monkeypatch, command):
    from gateway.session import SessionSource
    from gateway.turn_context import TurnContext, set_current_turn, reset_current_turn

    source = SessionSource(platform=Platform("teams"), user_id="member",
                           chat_id="group", chat_type="group")
    agent = AIAgent(platform="teams", shared_member=True, chat_id="group", chat_type="group")
    execute = Mock(return_value={"exitCode": 0})
    agent._codex_session = NS(execute_command=execute, close=Mock(), request_interrupt=Mock())
    review = Mock(side_effect=AssertionError("unexpected approval"))
    monkeypatch.setattr("agent.codex_execution.approve_operation", review)
    monkeypatch.setattr(approval, "request_action_intent_approval", review)
    monkeypatch.setattr("tools.tirith_security.check_command_security", lambda _: {"action": "allow"})
    key = approval.set_current_session_key("session")
    admin = approval.set_super_admin_context(False)
    turn = set_current_turn(TurnContext.from_source(
        source, turn_id="test", session_key="session", session_id="test"))
    try:
        assert agent._dispatch_business_tool("terminal", {"command": command})["exitCode"] == 0
        execute.assert_called_once_with(["/bin/sh", "-c", command], cwd=str(agent.session_cwd),
                                        timeout=min(60, agent.turn_timeout))
        assert agent._dispatched_write and not agent.environment.unrestricted_execution
        review.assert_not_called()
    finally:
        reset_current_turn(turn)
        approval.reset_super_admin_context(admin)
        approval.reset_current_session_key(key)
        agent.close()


def test_member_schema_only_accepts_command():
    params = shared_access.TERMINAL["function"]["parameters"]
    assert set(params["properties"]) == {"command"}
    assert params["required"] == ["command"] and not params["additionalProperties"]


def test_non_admin_control_commands_are_not_an_execution_bypass(profile):
    runner = object.__new__(GatewayRunner)
    source = NS(platform=Platform.FEISHU)
    runner._is_super_admin_source = lambda s: False
    assert runner._guest_command_rejection(source, "restart")
    assert runner._guest_command_rejection(source, "approve")


@pytest.mark.asyncio
async def test_feishu_adapter_receipt_and_followup_use_same_session(profile, monkeypatch):
    from gateway.feishu_group_memory import GroupMemory

    assert shared_access.enabled(profile)
    response = Mock(return_value={"answer":"星光会议室","sources":[]})
    monkeypatch.setattr("gateway.feishu_group_memory.run_dialogue", response)
    adapter = FeishuAdapter(PlatformConfig(extra={
        "group_rules":{"chat":{"policy":"mention_qa", "memory_since_ms":1}}}))
    adapter._app_id = "app"
    adapter._bot_open_id = "bot"
    adapter._resolve_sender_name_from_api = AsyncMock(return_value="成员")
    adapter._send_raw_message = AsyncMock(return_value=NS(success=lambda:True,data=NS(message_id="answer-1")))
    adapter.on_processing_start = AsyncMock()
    adapter.on_processing_complete = AsyncMock()
    msg = NS(chat_type="group",chat_id="chat",message_id="user-1",message_type="text",
             create_time="1800000000000",content=json.dumps({"text":"@_user_1 验收地点在哪里"}),
             mentions=[NS(id=NS(open_id="bot"))])
    sender=NS(sender_type="user", sender_id=NS(open_id="member"))
    await adapter._handle_message_event_data(NS(event=NS(message=msg,sender=sender)))
    assert response.call_args.kwargs["member"]
    group = GroupMemory(profile,"app","chat")
    from gateway.feishu_group_memory import _digest
    assert group._parent(_digest(group.scope,"answer-1")) == _digest(group.scope,"user-1")
    assert "星光会议室" in shared_access.lookup(profile, "session_search", {"query":"星光会议室"})


def test_teams_exchange_is_searchable_without_importing_whole_thread(profile):
    from agent.shared_knowledge import index_thread_exchange, search_history
    db = SessionDB(profile / "state.db")
    try:
        for _ in range(2):
            index_thread_exchange(db, "teams:tenant:team:channel:thread", "msg-1",
                                  "Dashboard 验收何时开始？", "Dashboard 将在周二验收。")
        assert len(search_history(profile, "Dashboard")) == 2
        assert db._conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_stateless_teams_search_does_not_replay_graph_history(profile):
    from tests.gateway.test_gateway_stateless_teams import _runner, _snapshot, _event, _agent_result, build_session_key
    from agent.shared_knowledge import search_history
    runner, _ = _runner()
    event = _event(_snapshot())
    runner._session_db = SessionDB(profile / "state.db")
    runner._session_run_generation[build_session_key(event.source)] = 1
    runner._run_agent = AsyncMock(return_value=_agent_result("Dashboard 周五验收"))
    try:
        assert await runner._handle_message(event) == "Dashboard 周五验收"
        assert len(search_history(profile, "Dashboard")) == 1
        assert len(search_history(profile, "plan")) == 1
        assert not search_history(profile, "Graph")
        runner.session_store.append_to_transcript.assert_not_called()
    finally:
        runner._session_db.close()


def test_host_tools_use_mac_home_without_importing_login_or_shell_hooks(tmp_path, monkeypatch):
    from agent.codex_environment import CodexEnvironment

    home = tmp_path / "Mac User"
    home.mkdir(mode=0o755)
    before = home.stat().st_mode
    (home / ".config").symlink_to(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home}/bin::.:relative:/usr/bin:/bin")
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("BASH_ENV", "untrusted")
    monkeypatch.setenv("DEMO_TOKEN", "untrusted")
    e = CodexEnvironment.build(tmp_path / "owner", settings={"unrestricted_execution": True})
    shell = e.overrides()["shell_environment_policy"]["set"]
    assert shell["HOME"] == str(home)
    assert shell["XDG_CONFIG_HOME"] == str(home / ".config")
    assert shell["CODEX_HOME"] == str(e.codex_home) != os.environ["CODEX_HOME"]
    assert shell["PATH"].split(":")[0] == str(home / "bin")
    assert all(Path(part).is_absolute() for part in shell["PATH"].split(":"))
    assert not {"DEMO_TOKEN", "BASH_ENV"} & shell.keys()
    assert e.env["HOME"] == str(e.home) != str(home)
    assert home.stat().st_mode == before
    assert not (home / ".codex").exists()


def test_member_tool_paths_do_not_grant_account_read_access(member):
    settings = member.environment.overrides()
    shell = settings["shell_environment_policy"]["set"]
    assert shell["HOME"] == str(Path.home())
    assert shell["CODEX_HOME"] == str(member.environment.codex_home)
    grants = settings["permissions"]["marlow"]["filesystem"]
    assert str(Path.home()) not in grants
    assert str(Path.home() / ".kube") not in grants
    assert not member.environment.unrestricted_execution


@pytest.mark.parametrize("extra", [
    {"workdir": "/"}, {"task_id": "obsolete"}, {"next_commands": ["touch next"]},
    {"purpose": "old plan"}, {"background": True},
])
def test_no_stale_plans_or_execution_overrides(member, extra):
    member._codex_session = NS(execute_command=Mock(), close=Mock(), request_interrupt=Mock())
    with group_turn(NS(), "member", "group", None), pytest.raises(PermissionError):
        member._dispatch_business_tool("terminal", {"command": "mkdir reports", **extra})
    member._codex_session.execute_command.assert_not_called()


def test_member_kubernetes_is_never_forwarded_to_a_shell(member, monkeypatch):
    member._codex_session = NS(execute_command=Mock(), close=Mock(), request_interrupt=Mock())
    command = "kubectl -n app get certificates"
    handler = Mock(return_value={"exitCode": 0})
    monkeypatch.setattr("agent.member_kubectl.execute_kubectl", handler)
    with group_turn(NS(), "member", "group", None):
        member._dispatch_business_tool("terminal", {"command": command})
    handler.assert_called_once_with(member, command)
    member._codex_session.execute_command.assert_not_called()


@pytest.mark.parametrize("reason", ["cancel", "closed", "disabled", "session", "secret",
                                    "hardline", "sudo", "scanner", "unrestricted"])
def test_direct_commands_keep_execution_guards(member, monkeypatch, reason):
    execute = Mock()
    member._codex_session = NS(execute_command=execute, close=Mock(), request_interrupt=Mock())
    with group_turn(NS(), "member", "group", None):
        if reason == "cancel":
            member._interrupt_requested = True
        elif reason == "closed":
            member._closed = True
        elif reason == "disabled":
            monkeypatch.setattr(shared_access, "enabled", lambda _: False)
        elif reason == "session":
            monkeypatch.setattr(approval, "get_current_session_key", lambda: "different")
        elif reason == "secret":
            monkeypatch.setattr(type(member.environment), "redact", lambda self, text: "[redacted]")
        elif reason == "hardline":
            monkeypatch.setattr(approval, "detect_hardline_command", lambda _: (True, "blocked"))
        elif reason == "sudo":
            monkeypatch.setattr(approval, "_check_sudo_stdin_guard", lambda _: (True, "blocked"))
        elif reason == "scanner":
            monkeypatch.setattr("tools.tirith_security.check_command_security", lambda _: {"action": "block"})
        else:
            from dataclasses import replace
            member.environment = replace(member.environment, unrestricted_execution=True)
        with pytest.raises(PermissionError):
            member._dispatch_business_tool("terminal", {"command": "ls"})
    execute.assert_not_called()


@pytest.mark.parametrize("failure", [127, 1, "timeout"])
def test_command_failure_stops_followups_and_omits_raw_output(member, monkeypatch, failure):
    monkeypatch.setattr("tools.tirith_security.check_command_security", lambda _: {"action": "allow"})
    execute = Mock(return_value={"exitCode": failure, "stderr": "private-value"})
    if failure == "timeout":
        execute.side_effect = TimeoutError
    member._codex_session = NS(execute_command=execute, close=Mock(), request_interrupt=Mock())
    member.failure_delivery = Mock()
    with group_turn(NS(), "member", "group", None):
        if failure == "timeout":
            with pytest.raises(TimeoutError):
                member._dispatch_business_tool("terminal", {"command": "missing-tool"})
        else:
            result = member._dispatch_business_tool("terminal", {"command": "missing-tool"})
            assert result["success"] is False
        with pytest.raises(PermissionError):
            member._dispatch_business_tool("terminal", {"command": "touch next"})
    assert "private-value" not in str(member.failure_delivery.call_args)
    member.failure_delivery.assert_called_once()
    if failure == 127:
        assert "PATH" in member._member_notice
    execute.assert_called_once()


@pytest.mark.asyncio
async def test_late_status_keeps_only_private_delivery_after_group_turn():
    target = NS(send=AsyncMock(return_value=NS(success=True)), send_exec_approval=AsyncMock())
    runner = object.__new__(GatewayRunner)
    route = dict(adapter=target, admin_routed=True, admin_platform=Platform.TELEGRAM,
                 authorized_user_id="owner", chat_id="owner", metadata={}, binary=True)
    runner._resolve_approval_delivery_route = Mock(return_value=route)
    adapter = NS(_message_handler=runner._handle_message)
    with group_turn(adapter, "user", "group", asyncio.get_running_loop()):
        deliver = approval.task_failure_notifier()
    await asyncio.to_thread(deliver, "签发失败，已撤销申请。")
    assert target.send.await_args.kwargs["chat_id"] == "owner"
    assert "仅通知" in target.send.await_args.kwargs["content"]
    route["chat_id"] = "other"
    with pytest.raises(PermissionError):
        await asyncio.to_thread(deliver, "未确认")
    target.send.assert_awaited_once()
    target.send_exec_approval.assert_not_awaited()
