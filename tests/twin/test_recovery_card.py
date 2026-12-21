"""Telegram owner verification via real PTB updates and a fake operation ledger."""

import asyncio
from dataclasses import replace
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Bot

from gateway import recovery_card, voice_addons
from gateway.config import Platform
from gateway.platforms.base import MessageType
from marlow_constants import get_marlow_home
from tests.twin.test_telegram_voice_addon import adapter, click, voice


@pytest.fixture()
def setup(adapter, monkeypatch):
    runner = SimpleNamespace(
        adapters={Platform.TELEGRAM: adapter},
        session_store=SimpleNamespace(
            _entries={"key": SimpleNamespace(session_id="session")}
        ),
        _is_user_authorized=Mock(return_value=True),
        _session_key_for_source=Mock(return_value="key"),
        _run_agent=AsyncMock(),
    )
    pending = Mock(return_value="send_message")
    resolve = Mock(return_value=True)
    owner = Mock(return_value=True)
    monkeypatch.setattr(voice_addons, "_owner", owner)
    ledger = SimpleNamespace(pending_for=pending, resolve_for=resolve)
    monkeypatch.setitem(sys.modules, "agent.codex_recovery", ledger)
    event = voice(adapter, voice=None, text="私人消息")
    event.message_type = MessageType.TEXT
    return SimpleNamespace(
        a=adapter,
        runner=runner,
        pending=pending,
        resolve=resolve,
        owner=owner,
        event=event,
        bot=adapter._bot,
        notice={"id": 135, "kind": "send_message", "blocked": False},
    )


async def offer(f):
    return await recovery_card.offer(f.runner, f.event, "session", f.notice)


def buttons(f):
    return f.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0]


async def press(f, data=None, **kwargs):
    f.a._bot.answer_callback_query.reset_mock()
    await click(f.a, data=data or buttons(f)[0].callback_data, **kwargs)
    await asyncio.gather(*list(f.a._background_tasks))


@pytest.mark.asyncio
@pytest.mark.parametrize("spoken", [False, True])
async def test_only_one_ack_and_no_replay(setup, spoken):
    f = setup
    if spoken:
        f.event = replace(voice(f.a), text="语音转写", message_type=MessageType.TEXT)
    assert await offer(f)
    card = f.bot.send_message.await_args.kwargs
    assert card["chat_id"] == 123 and card["reply_to_message_id"] == 7
    assert "发送消息" in card["text"] and "10 分钟" in card["text"]
    assert "私人消息" not in card["text"] and "语音转写" not in card["text"]
    yes, no = buttons(f)
    assert (yes.text, no.text) == ("已核实，解除限制", "暂不处理")
    assert len(yes.callback_data) <= 64 and len(no.callback_data) <= 64
    await press(f)
    await press(f)
    f.resolve.assert_called_once_with(
        get_marlow_home(), "session", "key", "123", "123", 135
    )
    f.runner._run_agent.assert_not_called()
    edit = f.bot.edit_message_text.await_args.kwargs
    assert edit["message_id"] == 8 and edit["reply_markup"] is None
    assert "已解除" in edit["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "internal",
        "group",
        "rewritten",
        "other_bot",
        "forward",
        "guest",
        "thread",
        "stale_session",
        "backend_mismatch",
        "denied",
        "not_owner",
        "attachment",
    ],
)
async def test_untrusted_origin_no_offer(setup, change):
    f = setup
    event = f.event
    if change == "internal":
        event.internal = True
    elif change == "group":
        event.source.chat_type = "group"
    elif change == "rewritten":
        event.message_id = "98"
    elif change == "other_bot":
        f.a._bot = Mock(spec=Bot, id=456)
    elif change == "forward":
        f.event = voice(
            f.a,
            forward_origin={
                "type": "hidden_user",
                "sender_user_name": "X",
                "date": 1750000000,
            },
        )
    elif change == "guest":
        event.source.user_id = "999"
    elif change == "thread":
        event.source.thread_id = "topic"
    elif change == "stale_session":
        f.runner.session_store._entries.clear()
    elif change == "backend_mismatch":
        f.pending.return_value = "terminal"
    elif change == "denied":
        f.runner._is_user_authorized.return_value = False
    elif change == "not_owner":
        f.owner.return_value = False
    elif change == "attachment":
        f.event = voice(
            f.a, voice=None, document={"file_id": "f", "file_unique_id": "u"}
        )
    assert not await offer(f)
    f.bot.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"actor": 9},
        {"author": 9},
        {"chat": {"id": 9, "type": "private"}},
        {"chat": {"id": 123, "type": "group"}},
        {"message_id": 9},
        {"message_thread_id": 1},
        {"business_connection_id": "other"},
        {"edit_date": 1750000003},
        {"data": "rv:y:" + "0" * 32},
    ],
)
async def test_reject_forged_action_without_consuming_card(setup, kwargs):
    f = setup
    assert await offer(f)
    await press(f, **kwargs)
    f.resolve.assert_not_called()
    await press(f)
    f.resolve.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["session", "auth", "owner", "adapter", "bot", "ledger", "expired"]
)
async def test_stale_card_cannot_unlock(setup, monkeypatch, change):
    f = setup
    assert await offer(f)
    if change == "session":
        f.runner.session_store._entries["key"].session_id = "new"
    elif change == "auth":
        f.runner._is_user_authorized.return_value = False
    elif change == "owner":
        f.owner.return_value = False
    elif change == "adapter":
        f.runner.adapters.clear()
    elif change == "bot":
        f.a._bot = Mock(spec=Bot, id=456, answer_callback_query=AsyncMock())
    elif change == "ledger":
        f.pending.return_value = None
    elif change == "expired":
        monkeypatch.setattr(recovery_card, "monotonic", lambda: float("inf"))
    await press(f)
    f.resolve.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_and_refresh_only_when_needed(setup):
    f = setup
    await asyncio.gather(offer(f), offer(f))
    f.bot.send_message.assert_awaited_once()
    old = buttons(f)[0].callback_data
    f.notice["blocked"] = True
    await offer(f)
    assert f.bot.send_message.await_count == 2
    assert old != buttons(f)[0].callback_data
    await press(f, data=old)
    await press(f, data=buttons(f)[1].callback_data)
    await press(f)
    f.resolve.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_callback_and_failed_resolution(setup):
    f = setup
    assert await offer(f)
    f.resolve.return_value = False
    for _ in range(3):
        f.bot.answer_callback_query.reset_mock()
        await click(f.a, data=buttons(f)[0].callback_data)
    await asyncio.gather(*list(f.a._background_tasks))
    f.resolve.assert_called_once()
    assert "已解除" not in f.bot.edit_message_text.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_invalid_receipt_rejected(setup):
    f = setup
    f.bot.send_message.return_value.chat.id = 7
    assert not await offer(f)
    await press(f)
    f.resolve.assert_not_called()


@pytest.mark.asyncio
async def test_owner_revoked_during_backend_check(setup):
    f = setup
    assert await offer(f)

    def revoked(*args):
        f.owner.return_value = False
        return "send_message"

    f.pending.side_effect = revoked
    await press(f)
    f.resolve.assert_not_called()


@pytest.mark.asyncio
async def test_busy_backend_can_retry_card_without_duplicate_action(setup):
    f = setup
    assert await offer(f)
    f.resolve.side_effect = [TimeoutError("private"), True]
    button = buttons(f)[0].callback_data
    await press(f)
    assert "稍后" in f.bot.send_message.await_args.kwargs["text"]
    f.bot.edit_message_text.assert_not_called()
    await press(f, data=button)
    assert f.resolve.call_count == 2
    assert "已解除" in f.bot.edit_message_text.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_failed_ack_never_resolves_or_logs_nonce(setup, caplog):
    f = setup
    assert await offer(f)
    data = buttons(f)[0].callback_data
    f.bot.answer_callback_query.side_effect = TimeoutError("private")
    await press(f)
    f.resolve.assert_not_called()
    assert data not in caplog.text and "private" not in caplog.text
