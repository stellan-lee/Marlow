"""Native Feishu audio and confirmation cards, real SDK models without the network."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import MessageEvent, MessageType
from gateway.platforms.feishu import FeishuAdapter
from gateway.session import SessionSource

sdk = pytest.importorskip("lark_oapi.api.im.v1")
callbacks = pytest.importorskip("lark_oapi.event.callback.model.p2_card_action_trigger")

NONCE = "a" * 32


@pytest.fixture()
def adapter():
    client = FeishuAdapter(PlatformConfig(extra={"app_id": "cli_example"}))
    client._client = Mock()
    return client


@pytest.fixture()
def voice():
    raw = sdk.P2ImMessageReceiveV1({
        "header": {"app_id": "cli_example", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {
                "sender_id": {"open_id": "ou_me", "user_id": "tenant_user"},
                "sender_type": "user",
            },
            "message": {
                "message_id": "om_original",
                "message_type": "audio",
                "chat_type": "p2p",
                "chat_id": "oc_dm",
                "content": '{"file_key":"file_a-b","duration":1200}',
            },
        },
    })
    return MessageEvent(
        text="",
        message_type=MessageType.VOICE,
        raw_message=raw,
        message_id="om_original",
        source=SessionSource(
            platform=Platform.FEISHU,
            chat_id="oc_dm",
            chat_type="dm",
            user_id="tenant_user",
        ),
    )


def success(**data):
    return SimpleNamespace(success=lambda: True, data=SimpleNamespace(**data))


@pytest.mark.asyncio
async def test_original_audio_and_resumed_text_use_identical_credential_binding(
    adapter, voice
):
    binding = ("cli_example", "ou_me")
    assert adapter.voice_binding(voice) == binding
    get = adapter._client.im.v1.message_resource.get
    get.return_value = SimpleNamespace(success=lambda: True, file=io.BytesIO(b"OGG"))
    assert await adapter.voice_bytes(voice) == b"OGG"
    request = get.call_args.args[0]
    assert (request.message_id, request.file_key, request.type) == (
        "om_original",
        "file_a-b",
        "file",
    )
    voice.message_type = MessageType.TEXT
    voice.text = "复述这条消息"
    assert adapter.voice_binding(voice) == binding
    voice.raw_message.event.sender.sender_id.user_id = None
    voice.source.user_id = "ou_me"
    assert adapter.voice_binding(voice) == binding


@pytest.mark.parametrize(
    "path,value",
    [
        ("source.is_bot", True),
        ("source.user_id", "other"),
        ("source.chat_type", "group"),
        ("source.platform", Platform.TELEGRAM),
        ("source.thread_id", "thread"),
        ("message_id", "other"),
        ("internal", True),
        ("raw_message.event.sender.sender_type", "app"),
        ("raw_message.header.app_id", "other"),
        ("raw_message.event.sender.sender_id.open_id", None),
        ("raw_message.event.message.chat_id", "oc_other"),
        ("raw_message.event.message.chat_type", "group"),
        ("raw_message.event.message.message_type", "file"),
        ("raw_message.event.message.root_id", "root"),
        ("raw_message.event.message.content", '{"file_key":"../bad"}'),
        ("raw_message.event.message.content", "[]"),
        ("raw_message.event.message.content", "broken"),
    ],
)
@pytest.mark.asyncio
async def test_only_original_private_message_can_download(adapter, voice, path, value):
    obj = voice
    *parts, attr = path.split(".")
    for part in parts:
        obj = getattr(obj, part)
    setattr(obj, attr, value)
    assert adapter.voice_binding(voice) is None
    with pytest.raises(PermissionError):
        await adapter.voice_bytes(voice)
    adapter._client.im.v1.message_resource.get.assert_not_called()


@pytest.mark.parametrize("size", [0, 12 * 1024 * 1024 + 1])
@pytest.mark.asyncio
async def test_rejects_empty_and_oversized_voice(adapter, voice, size):
    get = adapter._client.im.v1.message_resource.get
    get.return_value = SimpleNamespace(
        success=lambda: True, file=io.BytesIO(bytes(size))
    )
    with pytest.raises(ValueError):
        await adapter.voice_bytes(voice)


@pytest.mark.asyncio
async def test_install_card_and_status_use_interactive_and_patch(adapter, voice):
    message = adapter._client.im.v1.message
    message.create.return_value = success(message_id="om_card")
    receipt = await adapter.voice_card(voice, "安装后继续", "安装 Whisper", NONCE)
    assert receipt == "om_card"
    req = message.create.call_args.args[0]
    assert req.receive_id_type == "chat_id"
    assert (
        req.request_body.receive_id == "oc_dm"
        and req.request_body.msg_type == "interactive"
    )
    card = json.loads(req.request_body.content)
    assert card["config"]["update_multi"] is True
    actions = card["elements"][-1]["actions"]
    assert [b["value"] for b in actions] == [
        {"marlow_voice": f"vo:{op}:{NONCE}"} for op in ("i", "n")
    ]
    assert [b["text"]["content"] for b in actions] == ["安装 Whisper", "取消"]
    message.patch.return_value = success()
    await adapter.voice_card_status("oc_dm", receipt, "已安装")
    patch = message.patch.call_args.args[0]
    assert patch.message_id == receipt
    assert (
        "已安装" in patch.request_body.content
        and "marlow_voice" not in patch.request_body.content
    )


def click(**params):
    return callbacks.P2CardActionTrigger({
        "header": {
            "app_id": params.get("app", "cli_example"),
            "event_type": "card.action.trigger",
        },
        "event": {
            "operator": {"open_id": params.get("actor", "ou_me")},
            "context": {
                "open_message_id": params.get("receipt", "om_card"),
                "open_chat_id": params.get("chat", "oc_dm"),
            },
            "action": {
                "tag": "button",
                "value": {"marlow_voice": params.get("value", f"vo:i:{NONCE}")},
            },
        },
    })


@pytest.mark.parametrize("op", ["i", "n"])
@pytest.mark.asyncio
async def test_card_click_binds_original_receipt_and_actor(adapter, op):
    adapter._loop = asyncio.get_running_loop()
    adapter.voice_service = SimpleNamespace(action=AsyncMock())
    adapter._handle_card_action_event = AsyncMock()
    data = f"vo:{op}:{NONCE}"
    ack = adapter._on_card_action_trigger(click(value=data))
    assert isinstance(ack, callbacks.P2CardActionTriggerResponse)
    for _ in range(5):
        await asyncio.sleep(0)
    adapter.voice_service.action.assert_awaited_once_with(
        adapter, "cli_example", "ou_me", "oc_dm", "om_card", data
    )
    adapter._handle_card_action_event.assert_not_called()


@pytest.mark.parametrize(
    "fields",
    [
        {"app": "other"},
        {"actor": ""},
        {"receipt": ""},
        {"chat": ""},
        {"value": "vo:i:bad"},
        {"value": None},
        {"value": "vo:x:" + NONCE},
    ],
)
@pytest.mark.asyncio
async def test_malformed_voice_action_never_replayed_as_generic_command(
    adapter, fields
):
    adapter._loop = asyncio.get_running_loop()
    adapter.voice_service = SimpleNamespace(action=AsyncMock())
    adapter._handle_card_action_event = AsyncMock()
    adapter._on_card_action_trigger(click(**fields))
    assert (
        not adapter.voice_service.action.called
        and not adapter._handle_card_action_event.called
    )


@pytest.mark.asyncio
async def test_native_voice_upload_and_send(adapter, voice):
    im = adapter._client.im.v1

    def upload(request):
        body = request.request_body
        assert body.file_type == "opus" and body.file_name.endswith(".opus")
        from lark_oapi.api.im.v1.resource.file import Files, MultipartEncoder

        payload = MultipartEncoder(Files.parse_form_data(request.body)).to_string()
        assert b'name="file"; filename="reply.opus"' in payload
        assert b"OggS-Opus" in payload
        return success(file_key="file_reply")

    im.file.create.side_effect = upload
    im.message.create.return_value = success(message_id="om_out")
    await adapter.voice_reply(voice, b"OggS-Opus")
    body = im.message.create.call_args.args[0].request_body
    assert body.msg_type == "audio" and body.receive_id == "oc_dm"
    assert json.loads(body.content) == {"file_key": "file_reply"}
    im.message.create.assert_called_once()


@pytest.mark.asyncio
async def test_failed_upload_or_missing_receipt_never_retries(adapter, voice):
    im = adapter._client.im.v1
    im.file.create.return_value = success()
    with pytest.raises(RuntimeError):
        await adapter.voice_reply(voice, b"OggS-Opus")
    im.message.create.assert_not_called()
    im.message.create.return_value = success()
    with pytest.raises(RuntimeError):
        await adapter.voice_card(voice, "提示", "安装", NONCE)
    im.message.create.assert_called_once()


@pytest.mark.parametrize(
    "key,size", [("duration", 300001), ("file_size", 13 * 1024 * 1024)]
)
@pytest.mark.asyncio
async def test_limits_checked_before_fetch(adapter, voice, key, size):
    voice.raw_message.event.message.content = json.dumps({
        "file_key": "file_audio",
        key: size,
    })
    with pytest.raises(ValueError):
        await adapter.voice_bytes(voice)
    adapter._client.im.v1.message_resource.get.assert_not_called()
