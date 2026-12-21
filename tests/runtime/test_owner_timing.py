"""Owner timing applies only to personal Telegram DMs."""

import time
from types import SimpleNamespace

import pytest

from agent.memory_workspace import LOCAL_OWNER
from agent.owner_timing import owner_reminder_seconds, owner_turn_timeout
from marlow_cli import config


def preferences(**kwargs):
    return {"memory": {"personal_assistant": {"enabled": True, **kwargs}}}


@pytest.mark.parametrize(
    "raw, merged, pref, expected",
    [
        ({}, 600, {}, 3600),
        ({"turn_timeout": 600}, 600, {}, 600),
        ({"turn_timeout": 480}, 480, {"telegram_turn_timeout": 1200}, 480),
        ({}, 300, {}, 300),
        ({}, 600, {"telegram_turn_timeout": 1200}, 1200),
        ({}, 600, {"telegram_turn_timeout": "bad"}, 3600),
        ({}, 600, {"telegram_turn_timeout": -5}, 3600),
        ({}, 600, {"telegram_turn_timeout": 9000}, 3600),
    ],
)
def test_owner_timeout_preserves_explicit_ceiling(
    monkeypatch, raw, merged, pref, expected
):
    monkeypatch.setattr(config, "read_raw_config", lambda: {"runtime": {"codex": raw}})
    assert owner_turn_timeout(preferences(**pref), {"turn_timeout": merged}) == expected


def test_disabled_owner_settings_leave_default_timeout():
    assert owner_turn_timeout({}, {"turn_timeout": 600}) == 600


def test_reminder_scope_and_settings():
    dm = SimpleNamespace(chat_type="dm", thread_id=None)
    owner = (LOCAL_OWNER, "telegram", dm)
    assert owner_reminder_seconds(preferences(), *owner) == 900
    assert owner_reminder_seconds(preferences(telegram_reminder_seconds=0), *owner) == 0
    assert (
        owner_reminder_seconds(preferences(telegram_reminder_seconds="1200"), *owner)
        == 1200
    )
    assert (
        owner_reminder_seconds(preferences(telegram_reminder_seconds="nan"), *owner)
        == 900
    )
    assert owner_reminder_seconds({}, *owner) is None
    assert owner_reminder_seconds(preferences(), None, "telegram", dm) is None
    assert owner_reminder_seconds(preferences(), LOCAL_OWNER, "feishu", dm) is None
    dm.thread_id = "topic"
    assert owner_reminder_seconds(preferences(), *owner) is None
    dm.thread_id, dm.chat_type = None, "group"
    assert owner_reminder_seconds(preferences(), *owner) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_gateway_sends_one_plain_owner_reminder_and_edits(
    monkeypatch, tmp_path, enabled
):
    import agent.owner_timing as timing
    import gateway.run as gateway
    from tests.gateway.test_run_progress_topics import _run_with_agent

    class LongTask:
        def __init__(self, **kwargs):
            self.tools = []

        def get_activity_summary(self):
            return {
                "api_call_count": 2,
                "max_iterations": 40,
                "current_tool": "internal_tool",
            }

        def run_conversation(self, message, **kwargs):
            time.sleep(0.24)
            return {"final_response": "done", "messages": [], "api_calls": 1}

    monkeypatch.setattr(
        gateway, "_private_memory_principal", lambda *a, **k: LOCAL_OWNER
    )
    monkeypatch.setattr(timing, "owner_reminder_seconds", lambda *a, **k: 0.04)
    cfg = preferences()
    cfg["display"] = {"long_running_notifications": enabled, "busy_ack_detail": True}
    adapter, result = await _run_with_agent(
        monkeypatch,
        tmp_path,
        LongTask,
        session_id="timed-test",
        config_data=cfg,
        chat_id="123",
        thread_id=None,
        chat_type="dm",
    )
    assert result["final_response"] == "done"
    assert len(adapter.sent) == int(enabled)
    assert bool(adapter.edits) is enabled
    for delivery in adapter.sent + adapter.edits:
        assert "还在处理" in delivery["content"]
        assert "iteration" not in delivery["content"]
        assert "internal_tool" not in delivery["content"]
