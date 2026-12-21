"""Shared Agent receives host-selected context through the standard runtime."""
import json
from pathlib import Path
import sys

import pytest

from run_agent import AIAgent

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"], "additionalProperties": False}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    root = tmp_path / "profile"
    root.mkdir()
    fake = tmp_path / "codex"
    fake.write_text(
        (Path(__file__).parents[1] / "fixtures/codex_app_server.py").read_text()
        .replace("#!/usr/bin/python3", f"#!{sys.executable}", 1)
        .replace('result = {"thread": {"id": thread_id}}',
                 'result = {"thread": {"id": thread_id, "ephemeral": params.get("ephemeral", False)}}')
        .replace('"requiresOpenaiAuth": False, "account": None',
                 '"requiresOpenaiAuth": True, "account": {"type": "chatgpt"}')
    )
    fake.chmod(0o700)
    (root / "config.yaml").write_text(
        f"runtime:\n  codex:\n    binary: {fake}\n"
        "    unrestricted_execution: true\n"
        "memory:\n  personal_assistant: {enabled: true}\n"
    )
    (root / "SOUL.md").write_text("PRIVATE_OWNER_IDENTITY")
    monkeypatch.setenv("MARLOW_HOME", str(root))
    return root


def test_standard_agent_preserves_configuration_and_only_supplied_context(profile, monkeypatch):
    from marlow_cli.plugins import get_plugin_manager
    manager = get_plugin_manager()
    monkeypatch.setattr(manager, "discover_and_load", lambda: pytest.fail("Shared agent loaded plugins"))
    agent = AIAgent(platform="feishu", shared_context_only=True,
                    model="configured-model", reasoning_config={"effort": "xhigh"},
                    output_schema=SCHEMA, ephemeral_system_prompt="Team assistant",
                    prefill_messages=[{"role": "user", "content": "PRIVATE_PREFILL"}])
    try:
        assert not agent._personal and agent._memory_access is None
        assert agent.tools == [] and agent.environment.projects == ()
        assert agent.environment.file_grants == ()
        assert agent.environment.memory is None
        assert not agent.environment.unrestricted_execution
        assert agent._conversation_persistence_policy == "none"
        assert agent.model == "configured-model"
        assert agent.reasoning_config == {"effort": "xhigh"}
        result = agent.run_conversation("Current public question", conversation_history=[
            {"role": "user", "content": "Earlier team question"},
            {"role": "assistant", "content": "Earlier team answer"},
        ])
        assert result["completed"], result.get("error")
        assert agent._bridge is None and agent._codex_session is None
        calls = [json.loads(line) for line in
                 (profile / "runtime/codex/fixture-events.jsonl").read_text().splitlines()]
        turn = next(c for c in calls if c["method"] == "turn/start")
        assert turn["params"]["effort"] == "xhigh"
        assert turn["params"]["outputSchema"] == SCHEMA
        start = next(c for c in calls if c["method"] == "thread/start")
        assert start["params"]["model"] == "configured-model"
        assert start["params"]["ephemeral"] is True
        assert start["params"]["runtimeWorkspaceRoots"] == []
        text = json.dumps(turn)
        assert "Earlier team question" in text and "Earlier team answer" in text
        assert "Current public question" in text
        assert "PRIVATE_OWNER_IDENTITY" not in text and "PRIVATE_PREFILL" not in text
        assert not any(c["method"] == "thread/resume" for c in calls)
        agent.run_conversation("Next independent question")
        calls = [json.loads(line) for line in
                 (profile / "runtime/codex/fixture-events.jsonl").read_text().splitlines()]
        last = [c for c in calls if c["method"] == "turn/start"][-1]
        assert "Earlier team question" not in json.dumps(last)
    finally:
        agent.close()


def test_shared_context_requires_structured_output(profile):
    with pytest.raises(ValueError, match="output schema"):
        AIAgent(shared_context_only=True)
