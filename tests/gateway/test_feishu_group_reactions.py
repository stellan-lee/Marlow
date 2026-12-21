"""Status feedback belongs to the original, admitted mention only."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.feishu import FeishuAdapter


@pytest.fixture
def group(tmp_path, monkeypatch):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    monkeypatch.setenv("FEISHU_REACTIONS", "true")
    adapter = FeishuAdapter(PlatformConfig(extra={
        "group_rules": {"chat": {"policy": "mention_qa", "memory_since_ms": 1000}}
    }))
    adapter._bot_open_id = "bot"
    adapter._resolve_sender_name_from_api = AsyncMock(return_value="user")
    adapter._process_inbound_message = AsyncMock(side_effect=AssertionError("agent path"))
    adapter._group_memories["chat"] = NS(lock=asyncio.Lock(), answer=Mock(return_value="answer"))
    calls = []
    adapter._add_reaction = AsyncMock(side_effect=lambda mid, icon: calls.append((mid, icon)) or "handle")
    adapter._remove_reaction = AsyncMock(side_effect=lambda mid, rid: calls.append((mid, rid)) or True)
    adapter._send_raw_message = AsyncMock(side_effect=lambda **kw: calls.append((kw["reply_to"], "reply")) or NS(success=lambda: True))
    return adapter, calls


def incoming(mid="m1"):
    return NS(event=NS(
        sender=NS(sender_type="user", sender_id=NS(open_id="user")),
        message=NS(chat_type="group", chat_id="chat", message_id=mid, message_type="text",
                   create_time="1001", content='{"text":"@_user_1 question"}',
                   mentions=[NS(id=NS(open_id="bot"))]),
    ))


@pytest.mark.asyncio
async def test_typing_before_queue_and_removed_after_reply(group):
    adapter, calls = group
    async with adapter._group_memories["chat"].lock:
        task = asyncio.create_task(adapter._handle_message_event_data(incoming()))
        for _ in range(4):
            await asyncio.sleep(0)
        while_waiting = list(calls)
    await task
    await adapter._handle_message_event_data(incoming())
    assert while_waiting == [("m1", "Typing")]
    assert calls == [("m1", "Typing"), ("m1", "reply"), ("m1", "handle")]
    assert not adapter._pending_processing_reactions


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["memory", "send", "rejected", "inference"])
async def test_failure_marked_once(group, failure, monkeypatch):
    adapter, calls = group
    if failure == "memory":
        adapter._group_memories["chat"].answer.side_effect = RuntimeError
    elif failure == "inference":
        adapter._group_rules["chat"].memory_since_ms = None
        monkeypatch.setattr("gateway.feishu_group_memory.run_dialogue", Mock(side_effect=RuntimeError))
    elif failure == "send":
        adapter._send_raw_message.side_effect = RuntimeError
    else:
        adapter._send_raw_message.side_effect = None
        adapter._send_raw_message.return_value = NS(success=lambda: False)
    await adapter._handle_message_event_data(incoming())
    assert calls[0] == ("m1", "Typing")
    assert calls[-2:] == [("m1", "handle"), ("m1", "CrossMark")]
    adapter._send_raw_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_create_never_blocks_reply_and_late_handle_removed(group):
    adapter, calls = group
    release, sent = asyncio.Event(), asyncio.Event()

    async def create(*args):
        await release.wait()
        return "late"

    async def send(**kwargs):
        sent.set()
        return NS(success=lambda: True)

    adapter._add_reaction.side_effect = create
    adapter._send_raw_message.side_effect = send
    task = asyncio.create_task(adapter._handle_message_event_data(incoming()))
    try:
        await asyncio.wait_for(sent.wait(), 2)
    finally:
        release.set()
        await task
    assert calls == [("m1", "late")]


@pytest.mark.asyncio
async def test_cancellation_cleans_up_without_cross(group):
    adapter, calls = group
    async with adapter._group_memories["chat"].lock:
        task = asyncio.create_task(adapter._handle_message_event_data(incoming()))
        for _ in range(4):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls == [("m1", "Typing"), ("m1", "handle")]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["old", "bot", "not_mentioned", "disabled", "missing_identity"])
async def test_no_unwanted_badges(group, reason, monkeypatch):
    adapter, calls = group
    data = incoming()
    if reason == "old":
        data.event.message.create_time = "999"
    elif reason == "bot":
        data.event.sender.sender_type = "app"
    elif reason == "not_mentioned":
        data.event.message.mentions = []
    elif reason == "disabled":
        monkeypatch.setenv("FEISHU_REACTIONS", "false")
    else:
        data.event.sender.sender_id.open_id = ""
    await adapter._handle_message_event_data(data)
    assert calls == ([("m1", "reply")] if reason == "disabled" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("create_ok", [True, False])
async def test_sdk_wire_format_and_reaction_only_timeout(group, monkeypatch, create_ok):
    pytest.importorskip("lark_oapi")
    import json
    import lark_oapi as lark
    import lark_oapi.api.im.v1.resource.message_reaction as sdk

    adapter, calls = group
    del adapter._add_reaction, adapter._remove_reaction
    adapter._client = lark.Client.builder().app_id("demo").app_secret("test").build()
    resource = adapter._client.im.v1.message_reaction
    timeout = resource.config.timeout
    wire = []

    def request(method, url, **kwargs):
        wire.append((method, url.split("/messages/")[-1], kwargs["timeout"],
                     json.loads(kwargs["data"]) if kwargs["data"] else None))
        if not create_ok:
            raise TimeoutError
        return NS(status_code=200, headers={}, content=b'{"code":0,"data":{"reaction_id":"handle"}}')

    monkeypatch.setattr(sdk, "verify", lambda *args: None)
    monkeypatch.setattr("requests.request", request)
    await adapter._handle_message_event_data(incoming())
    expected = [("POST", "m1/reactions", 5, {"reaction_type": {"emoji_type": "Typing"}})]
    if create_ok:
        expected.append(("DELETE", "m1/reactions/handle", 5, None))
    assert wire == expected
    assert calls == [("m1", "reply")]
    assert resource.config.timeout == timeout
    assert not adapter._pending_processing_reactions


@pytest.mark.asyncio
async def test_member_failure_uses_host_notice_without_runtime_details(group, monkeypatch):
    from gateway import feishu_group_memory as gm

    adapter, calls = group
    response = Mock()
    response.run_conversation.return_value = {"completed": False, "error": "raw-error"}
    response._member_notice = "管理员审批已超时，本次操作未执行。"
    monkeypatch.setattr("run_agent.AIAgent", Mock(return_value=response))
    monkeypatch.setattr("marlow_cli.runtime_provider.resolve_runtime_provider", lambda: {"model": "model"})
    adapter._group_memories["chat"].answer.side_effect = lambda *_: gm.run_dialogue(
        "team", "check", member=True)
    await adapter._handle_message_event_data(incoming())
    adapter._send_raw_message.assert_awaited_once()
    text = adapter._send_raw_message.await_args.kwargs["payload"]
    assert response._member_notice in text and "raw-error" not in text
    assert calls[-1] == ("m1", "CrossMark")
    response.close.assert_called_once()
