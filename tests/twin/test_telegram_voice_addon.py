"""Synthetic SDK messages and bot receipts. No downloads or Telegram connection."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Bot, Update

from gateway.config import PlatformConfig
from gateway.platforms.base import MessageType
from gateway.platforms.telegram import TelegramAdapter


NONCE = "a" * 32
INSTALL = f"vo:i:{NONCE}"


@pytest.fixture
def adapter():
    adapter = TelegramAdapter(PlatformConfig(enabled=True))
    bot = Mock(spec=Bot, id=456)
    receipt = SimpleNamespace(
        message_id=8, chat=SimpleNamespace(id=123, type="private")
    )
    bot.send_message = AsyncMock(return_value=receipt)
    bot.send_voice = AsyncMock(return_value=receipt)
    bot.edit_message_text = AsyncMock()
    bot.answer_callback_query = AsyncMock(return_value=True)
    bot.get_file = AsyncMock(
        return_value=SimpleNamespace(
            file_unique_id="unique",
            file_size=8,
            download_as_bytearray=AsyncMock(return_value=bytearray(b"OggSdata")),
        )
    )
    adapter._bot = bot
    adapter.voice_service = SimpleNamespace(action=AsyncMock())
    return adapter


def voice(adapter, *, size=8, duration=2, **fields):
    message = {
        "message_id": 7,
        "date": 1750000000,
        "chat": {"type": "private", "id": 123},
        "from": {"first_name": "Owner", "id": 123, "is_bot": False},
        "voice": {
            "file_id": "original",
            "file_unique_id": "unique",
            "file_size": size,
            "duration": duration,
        },
        **fields,
    }
    raw = Update.de_json({"update_id": 9, "message": message}, adapter._bot).message
    return adapter._build_message_event(raw, MessageType.VOICE, update_id=9)


@pytest.mark.asyncio
async def test_owner_download_card_edit_and_reply(adapter):
    event = voice(adapter)
    assert adapter.voice_binding(event) == ("456", "123")
    assert await adapter.voice_bytes(event) == b"OggSdata"
    assert adapter._bot.get_file.await_args.kwargs["file_id"] == "original"
    mid = await adapter.voice_card(event, "需要语音插件", "安装并继续", NONCE)
    assert mid == "8"
    card = adapter._bot.send_message.await_args.kwargs
    assert card["reply_to_message_id"] == 7 and card["parse_mode"] is None
    (row,) = card["reply_markup"].inline_keyboard
    assert [(b.text, b.callback_data) for b in row] == [
        ("安装并继续", INSTALL),
        ("取消", f"vo:n:{NONCE}"),
    ]
    await adapter.voice_card_status("123", mid, "安装完成")
    edit = adapter._bot.edit_message_text.await_args.kwargs
    assert edit["message_id"] == 8 and edit["reply_markup"] is None
    resumed = replace(event, message_type=MessageType.TEXT, text="合成测试")
    assert adapter.voice_binding(resumed) == ("456", "123")
    await adapter.voice_reply(resumed, b"OggSdata")
    sent = adapter._bot.send_voice.await_args.kwargs
    assert sent["voice"] == b"OggSdata" and sent["filename"].endswith(".ogg")
    assert sent["reply_to_message_id"] == 7 and sent["chat_id"] == 123


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {
            "forward_origin": {
                "type": "hidden_user",
                "sender_user_name": "A",
                "date": 1750000000,
            }
        },
        {"via_bot": {"first_name": "Bot", "id": 333, "is_bot": True}},
        {"business_connection_id": "other"},
        {"message_thread_id": 123},
        {"edit_date": 1750000001},
        {"chat": {"type": "group", "id": -100}},
        {"from": {"first_name": "Guest", "id": 789, "is_bot": False}},
        {"from": {"first_name": "Bot", "id": 123, "is_bot": True}},
        {"voice": None},
    ],
)
async def test_bad_origin_never_downloads(adapter, fields):
    event = voice(adapter, **fields)
    assert adapter.voice_binding(event) is None
    with pytest.raises(PermissionError):
        await adapter.voice_bytes(event)
    adapter._bot.get_file.assert_not_awaited()


def test_binding_rejects_wrong_bot_or_rewritten_identity(adapter):
    event = voice(adapter)
    assert not adapter.voice_binding(replace(event, message_id="42"))
    assert not adapter.voice_binding(
        replace(event, source=replace(event.source, user_id="42"))
    )
    adapter._bot = Mock(spec=Bot, id=456)
    assert not adapter.voice_binding(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("size,duration", [(12582913, 10), (100, 301)])
async def test_oversized_voice_rejected_before_download(adapter, size, duration):
    with pytest.raises(ValueError):
        await adapter.voice_bytes(voice(adapter, size=size, duration=duration))
    adapter._bot.get_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_size_and_identity_rechecked_on_remote(adapter):
    file = adapter._bot.get_file.return_value
    file.file_size = 12582913
    with pytest.raises(ValueError):
        await adapter.voice_bytes(voice(adapter))
    file.file_size = 8
    file.file_unique_id = "another"
    with pytest.raises(ValueError):
        await adapter.voice_bytes(voice(adapter))
    file.download_as_bytearray.assert_not_awaited()
    file.file_unique_id = "unique"
    file.download_as_bytearray.return_value = bytearray(12582913)
    with pytest.raises(ValueError):
        await adapter.voice_bytes(voice(adapter))


@pytest.mark.asyncio
async def test_wrong_receipt_rejected(adapter):
    adapter._bot.send_message.return_value.chat.id = 777
    with pytest.raises(ValueError):
        await adapter.voice_card(voice(adapter), "安装？", "安装", NONCE)


async def click(adapter, *, data=INSTALL, actor=123, author=456, **fields):
    payload = {
        "id": "query",
        "chat_instance": "private",
        "data": data,
        "from": {"id": actor, "is_bot": False, "first_name": "Owner"},
        "message": {
            "date": 1750000000,
            "message_id": 8,
            "chat": {"type": "private", "id": 123},
            "from": {"id": author, "is_bot": True, "first_name": "Bot"},
            "text": "安装？",
            **fields,
        },
    }
    update = Update.de_json({"update_id": 10, "callback_query": payload}, adapter._bot)
    await adapter._handle_callback_query(update, None)
    adapter._bot.answer_callback_query.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [INSTALL, f"vo:n:{NONCE}"])
async def test_valid_callback_acks_and_uses_bot_bound_receipt(adapter, data):
    seen = asyncio.Event()
    finish = asyncio.Event()

    async def handle(*args):
        assert adapter._bot.answer_callback_query.await_count == 1
        seen.set()
        await finish.wait()

    adapter.voice_service.action.side_effect = handle
    await asyncio.wait_for(click(adapter, data=data), timeout=1)
    await asyncio.wait_for(seen.wait(), timeout=1)
    adapter.voice_service.action.assert_awaited_once_with(
        adapter, "456", "123", "123", "8", data
    )
    finish.set()
    await asyncio.gather(*adapter._background_tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"data": "vo:i:bad"},
        {"data": f"vo:s:{NONCE}"},
        {"actor": 777},
        {"author": 777},
        {"chat": {"id": 123, "type": "group"}},
        {"message_thread_id": 88},
        {
            "forward_origin": {
                "type": "hidden_user",
                "sender_user_name": "A",
                "date": 1750000000,
            }
        },
        {"business_connection_id": "other"},
    ],
)
async def test_invalid_card_does_not_invoke_service(adapter, fields):
    await click(adapter, **fields)
    await asyncio.gather(*adapter._background_tasks)
    adapter.voice_service.action.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_service_acks_without_falling_through(adapter):
    del adapter.voice_service
    await click(adapter)
    assert not adapter._background_tasks
