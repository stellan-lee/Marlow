"""Exercise the installed channel SDKs without real bot credentials or traffic."""

import asyncio
import json
import logging
import threading
from types import SimpleNamespace

import pytest

from marlow_twin import gateway as twin
from marlow_twin import gateway_channels as channels


@pytest.fixture(autouse=True)
def local_locks(monkeypatch, tmp_path):
    from gateway import status

    monkeypatch.setattr(status, "_get_lock_dir", lambda: tmp_path / "locks")
    monkeypatch.delenv("TELEGRAM_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("FEISHU_DOMAIN", raising=False)


def event(**fields):
    msg = {
        "message_id": "om_1",
        "create_time": "1700000000000",
        "chat_id": "oc_1",
        "chat_type": "p2p",
        "message_type": "text",
        "content": json.dumps({"text": "private material"}),
        **fields,
    }
    return {
        "schema": "2.0",
        "header": {
            "tenant_key": "ten1",
            "event_type": "im.message.receive_v1",
            "app_id": "cli_123",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": "ou_1"},
                "sender_type": "user",
                "tenant_key": "ten1",
            },
            "message": msg,
        },
    }


@pytest.mark.parametrize(
    "section,patch",
    [
        ("sender", {"sender_type": "app"}),
        ("sender", {"sender_id": {"union_id": "ou_1"}}),
        ("sender", {"tenant_key": "ten2"}),
        ("message", {"chat_type": "group"}),
        ("message", {"thread_id": "omt_2"}),
        ("message", {"message_id": ""}),
        ("message", {"chat_id": ""}),
        ("message", {"content": "malformed"}),
        ("header", {"tenant_key": None}),
        ("header", {"app_id": "cli_other"}),
        ("header", {"event_type": "im.message.recalled_v1"}),
    ],
)
def test_feishu_confused_identity_rejected(section, patch):
    pytest.importorskip("lark_oapi")
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

    data = event()
    (data["header"] if section == "header" else data["event"][section]).update(patch)
    assert channels._feishu_message(P2ImMessageReceiveV1(data), "cli_123") is None


@pytest.mark.asyncio
async def test_feishu_ws_bridge_and_one_text(monkeypatch, caplog, tmp_path):
    pytest.importorskip("lark_oapi")
    from gateway.platforms import feishu

    monkeypatch.setenv("FEISHU_APP_ID", "cli_123")
    monkeypatch.setenv("FEISHU_APP_SECRET", "temporary-fixture")
    done = asyncio.Event()
    seen = []
    acknowledged = []
    sent = []

    async def receive(msg):
        await asyncio.sleep(0.01)
        seen.append(msg)

    def socket(ws, bridge):
        # Run the SDK dispatcher on a real worker thread. It must not
        # acknowledge the event before the receiver returns.
        ws._conn = object()
        for i, item in enumerate((
            event(),
            event(message_type="file", message_id="om_2"),
            event(
                message_id="om_3", content=json.dumps({"text": "/approve" + " " * 8001})
            ),
            event(chat_type="group"),
        )):
            ws._event_handler.do_without_validation(json.dumps(item).encode())
            acknowledged.append(len(seen))
        loop.call_soon_threadsafe(done.set)
        exit_thread.wait(2)

    def send(req):
        sent.append((req, threading.current_thread()))
        return SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(chat_id="oc_1", message_id="om_5"),
        )

    loop = asyncio.get_running_loop()
    exit_thread = threading.Event()
    monkeypatch.setattr(feishu, "_run_official_feishu_ws_client", socket)
    with caplog.at_level(logging.DEBUG):
        async with channels.connect("feishu", "cli_123") as channel:
            monkeypatch.setattr(channel.client.im.v1.message, "create", send)
            try:
                await asyncio.wait_for(
                    twin._listen(channel, receive, lambda: None, done), 4
                )
                assert acknowledged == [1, 2, 3, 3]
                assert seen[0] == channels.Incoming(
                    "ten1", "ou_1", "oc_1", "om_1", "private material", 1700000000
                )
                assert [m.text for m in seen[1:]] == ["/text_only", "/text_limit"]
                reply = "private suggestion **test**"
                assert await channel.send("oc_1", reply, "a-token") == "om_5"
                assert len(sent) == 1
                req, worker = sent[0]
                assert worker != threading.current_thread()
                assert req.receive_id_type == "chat_id"
                assert req.body.receive_id == "oc_1"
                assert req.body.msg_type == "text"
                assert json.loads(req.body.content) == {"text": reply}
                assert req.body.uuid
                # Invalid remote receipt must not be treated as sent.
                assert await channel.send("oc_2", reply, "another-token") is None
            finally:
                exit_thread.set()
    assert not list((tmp_path / "locks").glob("*.lock"))
    for content in ("private material", reply, "temporary-fixture"):
        assert content not in caplog.text


def telegram_update(id=21, **fields):
    return {
        "update_id": id,
        "message": {
            "from": {"id": 123, "is_bot": False, "first_name": "demo"},
            "chat": {"id": 123, "type": "private"},
            "message_id": 9,
            "date": 1700000000,
            "text": "sensitive text",
            **fields,
        },
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"chat": {"id": 123, "type": "group"}},
        {"chat": {"id": 234, "type": "private"}},
        {"from": {"id": 123, "is_bot": True, "first_name": "bot"}},
        {"message_id": -1},
        {"is_topic_message": True},
        {"via_bot": {"id": 234, "is_bot": True, "first_name": "bot"}},
        {"message_thread_id": 1},
        {"business_connection_id": "impersonator"},
        {"edit_date": 1700020000},
        {
            "forward_origin": {
                "type": "hidden_user",
                "sender_user_name": "test",
                "date": 123,
            }
        },
    ],
)
def test_telegram_ignores_non_direct_message(fields):
    tg = pytest.importorskip("telegram")
    update = tg.Update.de_json(telegram_update(**fields), None)
    assert channels._telegram_message(update) is None


@pytest.mark.asyncio
async def test_telegram_real_update_and_delivery_shape(monkeypatch, caplog):
    pytest.importorskip("telegram")
    from telegram.request import HTTPXRequest

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "456:fake_token_for_test")
    calls, accepted = [], []
    stopped = asyncio.Event()

    async def offline(self, url, method, request_data, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        params = request_data.parameters
        calls.append((endpoint, params))
        if endpoint == "getMe":
            result = {"id": 456, "is_bot": True, "first_name": "test"}
        elif endpoint == "getWebhookInfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 1,
            }
        elif endpoint == "getUpdates":
            if params.get("offset"):
                assert accepted and params["offset"] == 22
                stopped.set()
                await asyncio.Event().wait()
            result = [telegram_update()]
        elif endpoint == "sendMessage":
            result = telegram_update(message_id=10)["message"]
        else:
            raise AssertionError(endpoint)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def accept(msg):
        accepted.append(msg)

    monkeypatch.setattr(HTTPXRequest, "do_request", offline)
    with caplog.at_level(logging.DEBUG):
        async with channels.connect("telegram", "456") as channel:
            await asyncio.wait_for(
                twin._listen(channel, accept, lambda: None, stopped), 3
            )
            assert accepted == [
                channels.Incoming("", "123", "123", "9", "sensitive text", 1700000000)
            ]
            assert await channel.send("123", "sensitive answer", "token") == "10"
            assert calls[-1][0] == "sendMessage"
            body = calls[-1][1]
            assert body["chat_id"] == 123 and body["text"] == "sensitive answer"
            assert (
                not body.get("parse_mode")
                and body["link_preview_options"]["is_disabled"]
            )
    assert [c[0] for c in calls] == [
        "getMe",
        "getWebhookInfo",
        "getUpdates",
        "getUpdates",
        "sendMessage",
    ]
    assert not any(
        v in caplog.text
        for v in ("fake_token_for_test", "sensitive text", "sensitive answer")
    )


@pytest.mark.asyncio
async def test_mismatch_checked_before_network(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "789:fixture")
    monkeypatch.setenv("FEISHU_APP_ID", "cli_123")
    monkeypatch.setenv("FEISHU_APP_SECRET", "test")
    for platform, account in (("telegram", "456"), ("feishu", "cli_other")):
        with pytest.raises(channels.ChannelError, match="凭证不一致"):
            async with channels.connect(platform, account):
                pytest.fail("unexpected connected client")
    assert not (tmp_path / "locks").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["config", "env"])
async def test_requested_feishu_webhook_never_silently_starts_socket(
    monkeypatch, source
):
    from gateway.config import PlatformConfig
    from gateway.platforms import feishu
    from unittest.mock import AsyncMock

    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "fake")
    extra = {"connection_mode": "websocket"}
    if source == "config":
        extra["connection_mode"] = "webhook"
    else:
        monkeypatch.setenv("FEISHU_CONNECTION_MODE", " WebHook ")
        with pytest.raises(channels.ChannelError, match="websocket"):
            async with channels.connect("feishu"):
                pytest.fail("Opened a socket")

    legacy = feishu.FeishuAdapter(PlatformConfig(enabled=True, extra=extra))
    attempt = AsyncMock()
    monkeypatch.setattr(legacy, "_connect_with_retry", attempt)
    assert not await legacy.connect()
    assert not legacy.fatal_error_retryable
    assert "websocket" in legacy.fatal_error_message
    attempt.assert_not_awaited()
