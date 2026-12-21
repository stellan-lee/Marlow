"""New chat input can proceed after an uncertain turn, without replaying it."""
import json

import pytest

from agent.codex_state import RuntimeState
from run_agent import AIAgent
from tests.runtime.test_shared_agent import profile


def chat(profile, platform="teams", **options):
    config = profile / "config.yaml"
    config.write_text(config.read_text().replace(
        "personal_assistant: {enabled: true}",
        "personal_assistant: {enabled: true, shared_knowledge: true}",
    ))
    return AIAgent(
        session_id="live-chat", platform=platform, user_id="member", chat_id="chat",
        gateway_session_key="chat-key", shared_member=True, **options,
    )


def pending(state, status):
    with state.lease():
        state.claim_scope(memory_access=None)
        state.thread("old-thread")
        run = state.start("previous")
        state.turn("old-turn")
        if status != "running":
            state.finish(run, thread_id="old-thread", turn_id="old-turn",
                         status=status, error_type="runtime_error")
    return run


def requests(profile):
    return [json.loads(line) for line in
            (profile / "runtime/codex/fixture-events.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("platform", ["teams", "telegram", "feishu"])
@pytest.mark.parametrize("status", ["needs_verification", "running"])
def test_fresh_chat_keeps_history_and_never_resumes_pending_turn(profile, platform, status):
    a = chat(profile, platform)
    try:
        old = pending(a.state, status)
        result = a.run_conversation("NEW_QUESTION", conversation_history=[
            {"role": "user", "content": "CONTEXT_ONLY"},
            {"role": "tool", "content": "OLD_RAW_TOOL_OUTPUT"},
        ])
        assert result["completed"], result.get("error")
        sent = requests(profile)
        assert not any(c["method"] in ("thread/resume", "command/exec") for c in sent)
        turns = [c for c in sent if c["method"] == "turn/start"]
        assert len(turns) == 1
        text = json.dumps(turns[0])
        assert "NEW_QUESTION" in text and "CONTEXT_ONLY" in text
        assert "OLD_RAW_TOOL_OUTPUT" not in text
        with a.state.connect() as db:
            assert db.execute("SELECT status,turn_id,error_type FROM runs WHERE id=?", (old,)).fetchone() == (
                "needs_verification", "old-turn", "abandoned" if status == "running" else "runtime_error",
            )
        assert a.state.mapping()[2] == "completed"
        assert a.run_conversation("follow-up")["completed"]
        assert len([c for c in requests(profile) if c["method"] == "thread/start"]) == 1
    finally:
        a.close()


def test_new_stateless_chat_does_not_inherit_old_block(profile):
    a = chat(profile, conversation_persistence_policy="none")
    try:
        old = RuntimeState(profile, dict(a.scope, ephemeral_turn="earlier"))
        pending(old, "needs_verification")
        result = a.run_conversation("new thread input")
        assert result["completed"], result.get("error")
        assert old.mapping() == ("old-thread", "old-turn", "needs_verification")
        assert not any(c["method"] == "thread/resume" for c in requests(profile))
    finally:
        a.close()


@pytest.mark.parametrize("case", ["task", "background", "compact", "child", "other-platform"])
def test_no_automatic_or_non_chat_replay(profile, case):
    options = {"task": {"runtime_task_id": "scheduled"},
               "child": {"parent_session_id": "parent"},
               "other-platform": {"platform": "slack"}}.get(case, {})
    a = chat(profile, **options)
    try:
        pending(a.state, "needs_verification")
        args = {"background": {"turn_origin": "gateway_background"},
                "compact": {"runtime_action": "compact"}}.get(case, {})
        result = a.run_conversation("not a new chat", **args)
        assert not result["completed"] and "verification" in result["error"]
        assert not (profile / "runtime/codex/fixture-events.jsonl").exists()
        assert a.state.mapping()[2] == "needs_verification"
    finally:
        a.close()


def test_teams_failed_command_does_not_replay_on_cached_agent(profile, monkeypatch):
    from unittest.mock import Mock
    from agent.transports.codex_app_server_session import CodexAppServerSession

    a = chat(profile)
    execute = Mock(return_value={"success": False, "exitCode": 1, "stderr": "xcrun: error"})
    monkeypatch.setattr(a, "_dispatch_business_tool", execute)
    run_turn = CodexAppServerSession.run_turn

    def fail_once(session, *args, **kwargs):
        monkeypatch.setattr(CodexAppServerSession, "run_turn", run_turn)
        a._bridge.request({
            "method": "tools/call", "id": 1,
            "params": {"name": "terminal", "arguments": {"command": "fake-command"}},
        })
        return run_turn(session, *args, **kwargs)

    monkeypatch.setattr(CodexAppServerSession, "run_turn", fail_once)
    try:
        first = a.run_conversation("old operation")
        assert first["status"] == "needs_verification"
        second = a.run_conversation("你怎么看？")
        assert second["completed"], second.get("error")
        assert first["codex_thread_id"] != second["codex_thread_id"]
        assert execute.call_count == 1
        assert not any(c["method"] == "thread/resume" for c in requests(profile))
        prompt = [c for c in requests(profile) if c["method"] == "turn/start"][-1]
        assert "Never replay" in json.dumps(prompt)
        assert "fake-command" not in json.dumps(prompt)
    finally:
        a.close()


def test_changed_memory_access_cannot_detach_previous_chat(profile):
    a = chat(profile)
    try:
        pending(a.state, "needs_verification")
        a._memory_access = ("different", False)
        result = a.run_conversation("new input")
        assert not result["completed"] and "memory access changed" in result["error"]
        assert a.state.mapping()[2] == "needs_verification"
    finally:
        a.close()
