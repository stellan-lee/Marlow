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


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["once", "deny"])
async def test_real_member_dispatch_approves_exactly_one_command(member, choice):
    executed = Mock(return_value={"exitCode":0})
    member._codex_session = NS(execute_command=executed, close=lambda: None, request_interrupt=lambda: None)
    async def send(**kwargs):
        assert kwargs["authorized_user_id"] == "owner" and kwargs["binary"]
        assert kwargs["action_intent"]["parameters"]["command"] == "mkdir reports"
        executed.assert_not_called()
        approval.resolve_gateway_approval(kwargs["session_key"], choice,
                                          request_id=kwargs["request_id"])
        return NS(success=True)
    runner = object.__new__(GatewayRunner)
    runner._resolve_approval_delivery_route = Mock(return_value=dict(
        adapter=NS(send_exec_approval=AsyncMock(side_effect=send)),
        admin_routed=True, admin_platform=Platform.TELEGRAM, authorized_user_id="owner",
        chat_id="owner", metadata={}, title="Review", binary=True))
    adapter = NS(_message_handler=runner._handle_message)
    loop = asyncio.get_running_loop()
    def perform():
        with group_turn(adapter, "user", "group", loop):
            return member._dispatch_business_tool("terminal", {"command":"mkdir reports", "purpose":"创建报表目录"})
    if choice == "deny":
        with pytest.raises(PermissionError):
            await asyncio.to_thread(perform)
        executed.assert_not_called()
    else:
        assert (await asyncio.to_thread(perform))["exitCode"] == 0
        assert executed.call_count == 1
        assert executed.call_args.args[0] == ["/bin/sh", "-c", "mkdir reports"]
    assert runner._resolve_approval_delivery_route.call_count == 1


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


def test_approved_dispatch_reports_command_not_found_without_waiting(member, monkeypatch):
    member.output_schema = {"type": "object"}
    member._codex_session = NS(execute_command=Mock(return_value={"exitCode": 127}),
                               close=Mock(), request_interrupt=Mock())
    monkeypatch.setattr("agent.codex_execution.approve_operation", Mock())
    with group_turn(NS(), "member", "group", None):
        member._dispatch_business_tool("terminal", {"command": "missing-tool", "purpose": "构建报告"})
    assert "PATH" in member._member_notice
    member._codex_session.request_interrupt.assert_called_once()


@pytest.mark.parametrize("decision", [
    {"approved": True, "decision": "super_admin"},
    {"approved": True, "decision": "approved", "request_id": "other", "action_intent": {}},
    {"approved": False, "decision": "timeout"},
])
def test_member_cannot_execute_unbound_or_expired_approval(member, monkeypatch, decision):
    monkeypatch.setattr("tools.approval.request_action_intent_approval", lambda _: decision)
    member._codex_session = NS(execute_command=Mock(), close=Mock(), request_interrupt=Mock())
    with group_turn(NS(), "member", "group", None), pytest.raises(PermissionError):
        member._dispatch_business_tool("terminal", {"command": "mkdir reports", "purpose": "创建报表目录"})
    assert "未执行" in member._member_notice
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


def test_read_no_card_no_shell_and_no_write_flag(member):
    execute = Mock(return_value={"exitCode": 0})
    member._codex_session = NS(execute_command=execute, close=Mock(), request_interrupt=Mock())
    # A live authenticated turn is needed, but the administrator can be offline.
    with group_turn(NS(), "member", "group", None):
        member._dispatch_business_tool("terminal", {"command": "pwd"})
        assert execute.call_args.args[0] == ["/bin/pwd"]
        assert not member._dispatched_write
        with pytest.raises(PermissionError):
            member._dispatch_business_tool("terminal", {"command": "pwd > output", "purpose": "记录目录"})
        execute.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["ok", "failure", "expired"])
async def test_task_cross_turn_once_and_private_failure_notice(member, end):
    from agent import member_tasks
    from gateway.platforms.telegram import _format_terminal_action_intent_html

    process = Mock(return_value={"exitCode": 0})
    member._codex_session = NS(execute_command=process, close=Mock(), request_interrupt=Mock())
    cards = []

    async def approve(**kwargs):
        card = _format_terminal_action_intent_html(
            title="Review", action_intent=kwargs["action_intent"], description=kwargs["description"])
        assert "创建报表目录" in card and "requester=user" in card and "15 分钟" in card
        assert "mkdir reports" in card and "touch reports/ready" in card and "失败处理" in card
        cards.append(card)
        approval.resolve_gateway_approval(kwargs["session_key"], "once", request_id=kwargs["request_id"])
        return NS(success=True)

    target = NS(send_exec_approval=AsyncMock(side_effect=approve), send=AsyncMock(return_value=NS(success=True)))
    runner = object.__new__(GatewayRunner)
    runner._resolve_approval_delivery_route = Mock(return_value=dict(
        adapter=target, admin_routed=True, admin_platform=Platform.TELEGRAM, authorized_user_id="owner",
        chat_id="owner", metadata={}, title="Review", binary=True))
    adapter = NS(_message_handler=runner._handle_message)
    loop = asyncio.get_running_loop()

    def perform(args, uid="user", chat="group"):
        with group_turn(adapter, uid, chat, loop):
            return member._dispatch_business_tool("terminal", args)

    result = await asyncio.to_thread(perform, {"command": "mkdir reports", "purpose": "创建报表目录",
                                             "next_commands": ["touch reports/ready"]})
    ident = result["task_id"]
    step = {"command": "touch reports/ready", "task_id": ident}
    with group_turn(adapter, "user", "group", loop):
        assert ident in member_tasks.pending_context(member)
    for args, user, chat in [(step, "other", "group"), (step, "user", "different"),
                             (dict(step, command="touch elsewhere"), "user", "group")]:
        with pytest.raises(PermissionError):
            await asyncio.to_thread(perform, args, user, chat)
    if end == "expired":
        from dataclasses import replace
        member_tasks._plans[ident] = replace(member_tasks._plans[ident], expires=0)
        with pytest.raises(PermissionError):
            await asyncio.to_thread(perform, step)
        process.assert_called_once()
    else:
        if end == "failure":
            process.return_value = {"exitCode": 2, "stderr": "sensitive raw output"}
        await asyncio.to_thread(perform, step)
        assert process.call_count == 2
        with pytest.raises(PermissionError):
            await asyncio.to_thread(perform, step)
        assert process.call_count == 2
    if end == "failure":
        target.send.assert_awaited_once()
        msg = target.send.await_args.kwargs
        assert msg["chat_id"] == "owner" and "未自动回滚" in msg["content"]
        assert "sensitive raw output" not in msg["content"]
    else:
        target.send.assert_not_awaited()
    assert len(cards) == 1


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
