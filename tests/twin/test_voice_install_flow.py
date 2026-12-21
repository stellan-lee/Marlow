"""Exercise the complete gateway adapter path with fake network and local speech."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import voice_addons
from gateway.config import Platform
from gateway.platforms.base import SendResult
from marlow_cli import voice
from marlow_constants import set_marlow_home_override, reset_marlow_home_override
from tests.twin.test_telegram_voice_addon import adapter, click, voice as incoming


@pytest.fixture
def flow(adapter, monkeypatch, tmp_path):
    token = set_marlow_home_override(tmp_path)
    runner = SimpleNamespace(
        adapters={Platform.TELEGRAM: adapter},
        _is_user_authorized=Mock(return_value=True),
    )
    owner = Mock(return_value=True)
    monkeypatch.setattr(voice_addons, "_owner", owner)
    plugin = SimpleNamespace(
        probe=Mock(),
        transcribe=Mock(return_value="你好"),
        synthesize=Mock(return_value=b"OggSdata"),
    )
    monkeypatch.setattr(voice, "_provider", lambda kind: plugin)
    voice_addons.attach(runner, Platform.TELEGRAM, adapter)
    adapter.send = AsyncMock()
    adapter.send_typing = AsyncMock()
    adapter.stop_typing = AsyncMock()
    adapter._send_with_retry = AsyncMock(return_value=SendResult(success=True))
    service = adapter.voice_service
    state = SimpleNamespace(
        adapter=adapter,
        service=service,
        owner=owner,
        plugin=plugin,
        runner=runner,
        turns=[],
        streamed=False,
    )

    async def process(event):
        state.turns.append(event.text)
        assert service.matches(event, event.raw_user_message)
        service.record_reply(event, "回复", state.streamed)
        return None if state.streamed else "回复"

    adapter.set_message_handler(process)
    try:
        yield state
    finally:
        reset_marlow_home_override(token)


async def drain(adapter):
    while tasks := [task for task in adapter._background_tasks if not task.done()]:
        await asyncio.gather(*tasks)


def button(adapter):
    card = adapter._bot.send_message.await_args.kwargs["reply_markup"]
    return card.inline_keyboard[0][0].callback_data


async def press(adapter):
    adapter._bot.answer_callback_query.reset_mock()
    await click(adapter, data=button(adapter))
    await drain(adapter)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_two_cards_one_turn_and_no_reprompt(flow, tmp_path, streamed):
    a = flow.adapter
    flow.streamed = streamed
    await (await a.handle_message(incoming(a)))
    await (await a.handle_message(incoming(a)))
    assert not voice.installed(tmp_path, "stt")
    a._bot.get_file.assert_not_called()
    a._bot.send_message.assert_awaited_once()
    await press(a)
    assert flow.turns == ["你好"]
    assert voice.installed(tmp_path, "stt") and not voice.installed(tmp_path, "tts")
    assert a._send_with_retry.await_count == int(not streamed)
    assert a._bot.send_message.await_count == 2
    await press(a)
    assert flow.turns == ["你好"]
    assert voice.installed(tmp_path, "tts")
    flow.plugin.synthesize.assert_called_once_with("回复")
    a._bot.send_voice.assert_awaited_once()
    await (await a.handle_message(incoming(a, message_id=10)))
    await drain(a)
    assert flow.turns == ["你好", "你好"]
    assert a._bot.send_voice.await_count == 2
    assert a._bot.send_message.await_count == 2
    assert not flow.service.active and not flow.service.pending


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["cancel", "expired", "owner", "gateway", "adapter", "probe"]
)
async def test_no_processing_after_failed_check(flow, tmp_path, failure):
    a = flow.adapter
    await (await a.handle_message(incoming(a)))
    data = button(a)
    if failure == "cancel":
        data = data.replace(":i:", ":n:")
    if failure == "expired":
        next(iter(flow.service.pending.values())).expires = 0
    if failure == "owner":
        flow.owner.return_value = False
    if failure == "gateway":
        flow.runner._is_user_authorized.return_value = False
    if failure == "adapter":
        flow.runner.adapters.clear()
    if failure == "probe":
        flow.plugin.probe.side_effect = RuntimeError()
    await click(a, data=data)
    await drain(a)
    assert not flow.turns and not voice.installed(tmp_path, "stt")
    a._bot.get_file.assert_not_called()


@pytest.mark.asyncio
async def test_wrong_binding_and_concurrent_clicks(flow):
    a = flow.adapter
    await (await a.handle_message(incoming(a)))
    fields = ["456", "123", "123", "8", button(a)]
    for i in range(5):
        args = fields.copy()
        args[i] = "other"
        await flow.service.action(a, *args)
    assert not flow.turns and not flow.plugin.probe.called
    await asyncio.gather(*(flow.service.action(a, *fields) for _ in range(3)))
    await drain(a)
    flow.plugin.probe.assert_called_once()
    assert flow.turns == ["你好"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transcript", ["", "/reset", "/approve", "x" * 8001])
async def test_silence_or_command_never_reaches_agent(flow, tmp_path, transcript):
    voice.install(tmp_path, "stt")
    flow.plugin.transcribe.return_value = transcript
    await (await flow.adapter.handle_message(incoming(flow.adapter)))
    assert not flow.turns
    flow.adapter.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_delivery_never_prompts_tts(flow, tmp_path):
    voice.install(tmp_path, "stt")
    flow.adapter._send_with_retry.return_value = SendResult(success=False)
    await (await flow.adapter.handle_message(incoming(flow.adapter)))
    await drain(flow.adapter)
    assert flow.turns == ["你好"]
    assert not flow.service.pending
    flow.adapter._bot.send_voice.assert_not_called()


def test_local_install_is_independent_and_persistent(flow, tmp_path):
    for kind in ("stt", "tts"):
        voice.install(tmp_path, kind)
        voice.install(tmp_path, kind)
    assert flow.plugin.probe.call_count == 2
    voice.remove(tmp_path, "stt")
    assert not voice.installed(tmp_path, "stt")
    assert voice.installed(tmp_path, "tts")
    (tmp_path / "voice-addons/tts.py").write_text("raise AssertionError")
    assert not voice.installed(tmp_path, "tts")
    with pytest.raises(RuntimeError):
        voice.provider(tmp_path, "tts")


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.FEISHU])
async def test_runner_dispatches_transcript_then_offers_reply_audio(
    flow, tmp_path, platform, monkeypatch
):
    from datetime import datetime
    from gateway.session import SessionEntry, build_session_key
    from tests.gateway.test_status_command import _make_runner

    if platform == Platform.TELEGRAM:
        a = flow.adapter
        event = incoming(a)
    else:
        from tests.gateway import test_feishu_voice_addon as sdk

        a = sdk.adapter.__wrapped__()
        event = sdk.voice.__wrapped__()
        event.text, event.message_type, *_ = await a._extract_message_content(
            event.raw_message.event.message
        )
        assert event.is_voice_only()
        a.voice_bytes = AsyncMock(return_value=b"OggSdata")
        a.send = AsyncMock()
        a._send_with_retry = AsyncMock(return_value=SendResult(success=True))
        a.send_typing = a.stop_typing = AsyncMock()
        a._reactions_enabled = lambda: False
    a.voice_card = AsyncMock(return_value="card")
    now = datetime.now()
    entry = SessionEntry(
        session_key=build_session_key(event.source),
        session_id="test-voice",
        created_at=now,
        updated_at=now,
        platform=platform,
        chat_type="dm",
    )
    runner = _make_runner(entry, platform=platform)
    runner.adapters[platform] = a
    runner._run_agent = AsyncMock(
        return_value={
            "final_response": "ok",
            "messages": [],
            "tools": [],
            "history_offset": 0,
            "model": "openai/test-model",
            "completed": True,
        }
    )
    monkeypatch.setattr(
        "gateway.run._resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length", lambda *a, **kw: 100000
    )
    voice_addons.attach(runner, platform, a)
    a.set_message_handler(runner._handle_message)
    voice.install(tmp_path, "stt")
    await (await a.handle_message(event))
    await drain(a)
    runner._run_agent.assert_awaited_once()
    assert runner._run_agent.await_args.kwargs["raw_user_message"] == "你好"
    a._send_with_retry.assert_awaited_once()
    assert next(iter(a.voice_service.pending.values())).reply == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["transcribe", "synthesize"])
async def test_stop_inflight_before_stale_turn_or_reply(flow, tmp_path, stage):
    import threading

    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()

    def block(_):
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(timeout=4)
        return "你好" if stage == "transcribe" else b"OggSdata"

    voice.install(tmp_path, "stt")
    voice.install(tmp_path, "tts")
    getattr(flow.plugin, stage).side_effect = block
    a = flow.adapter
    event = incoming(a)
    await a.handle_message(event)
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        from gateway.run import GatewayRunner
        from gateway.session import build_session_key

        runner = object.__new__(GatewayRunner)
        runner.adapters = flow.runner.adapters
        runner._session_run_generation = {}
        runner._invalidate_session_run_generation(
            build_session_key(event.source), reason="session_reset"
        )
    finally:
        resume.set()
    await drain(a)
    assert len(flow.turns) == int(stage == "synthesize")
    a._bot.send_voice.assert_not_called()


@pytest.mark.asyncio
async def test_reset_clears_unanswered_card(flow, tmp_path):
    a = flow.adapter
    event = incoming(a)
    await (await a.handle_message(event))
    from gateway.session import build_session_key

    flow.service.invalidate(build_session_key(event.source))
    await press(a)
    assert (
        not flow.service.pending
        and not flow.turns
        and not voice.installed(tmp_path, "stt")
    )


@pytest.mark.asyncio
async def test_in_band_text_after_voice_does_not_replace_spoken_answer(
    flow, monkeypatch, tmp_path
):
    import sys
    from dataclasses import replace
    from gateway.platforms.base import MessageType
    from gateway.session import build_session_key
    from tests.gateway.test_run_progress_topics import (
        _make_runner,
        QueuedCommentaryAgent,
    )

    QueuedCommentaryAgent.calls = 0
    a = flow.adapter
    event = replace(
        incoming(a), text="语音", message_type=MessageType.TEXT, raw_user_message="语音"
    )
    key = build_session_key(event.source)
    runner = _make_runner(a)
    runner._is_user_authorized = lambda source: True
    a.send.return_value = SendResult(success=True)
    monkeypatch.setitem(
        sys.modules, "run_agent", SimpleNamespace(AIAgent=QueuedCommentaryAgent)
    )
    monkeypatch.setattr(
        "gateway.run._resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )
    monkeypatch.setattr("gateway.run._marlow_home", tmp_path)
    a._pending_messages[key] = replace(
        event,
        text="followup",
        raw_user_message="followup",
        message_id="8",
        raw_message=None,
    )
    service = flow.service
    binding = await service._binding(a, event)
    service.active[id(event)] = (event, binding, event.text)
    result = await runner._run_agent(
        message=event.text,
        raw_user_message=event.text,
        context_prompt="",
        source=event.source,
        history=[],
        session_id="test-voice",
        session_key=key,
        event=event,
    )
    assert result["final_response"] == "final response 2"
    service.record_reply(event, result["final_response"], False)
    service.after_delivery(a, event, True)
    await drain(a)
    assert [card.reply for card in service.pending.values()] == ["final response 1"]


@pytest.mark.asyncio
async def test_stop_before_agent_starts_rejects_old_install(flow):
    from gateway.session import build_session_key
    from tests.gateway.test_status_command import _make_runner

    a = flow.adapter
    event = incoming(a)
    await (await a.handle_message(event))
    runner = _make_runner(SimpleNamespace(session_key=build_session_key(event.source)))
    runner.adapters = flow.runner.adapters
    await runner._handle_stop_command(event)
    await press(a)
    assert not flow.service.pending and not flow.turns
    flow.plugin.probe.assert_not_called()
