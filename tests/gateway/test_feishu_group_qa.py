import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.feishu import FeishuAdapter


@pytest.fixture
def qa(tmp_path, monkeypatch):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    adapter = FeishuAdapter(PlatformConfig(extra={
        "group_rules": {"group1": {"policy": "mention_qa"}},
        "default_group_policy": "open",
    }))
    adapter._bot_open_id = "bot1"
    adapter._bot_name = "Marlow"
    adapter._process_inbound_message = AsyncMock()
    adapter._send_raw_message = AsyncMock(return_value=NS(success=lambda: True))
    infer = Mock(return_value={"answer": "你好"})
    monkeypatch.setattr("gateway.feishu_group_memory.run_dialogue", infer)
    return adapter, infer


def event(uid="alice", kind="user", chat="group1", mention="bot1", text="问题", mid="msg1"):
    sender = NS(sender_type=kind, sender_id=NS(open_id=uid))
    ref = NS(id=NS(open_id=mention), key="@_user_1", name="Marlow")
    msg = NS(chat_type="group", chat_id=chat, message_id=mid,
             mentions=[ref] if mention else [], message_type="text",
             content=json.dumps({"text": "@_user_1 " + text}), parent_id="never-read")
    return NS(event=NS(sender=sender, message=msg))


@pytest.mark.asyncio
async def test_all_members_get_independent_replies_in_place(qa):
    a, infer = qa
    for user in ["alice", "bob"]:
        incoming = event(uid=user, text="问题" + user, mid=user)
        await a._handle_message_event_data(incoming)
        await a._handle_message_event_data(incoming)
        params = a._send_raw_message.await_args.kwargs
        assert params["reply_to"] == user and params["chat_id"] == "group1"
        assert params["msg_type"] == "text" and json.loads(params["payload"]) == {"text": "你好"}
        prompt = infer.call_args.args[1]
        assert "问题" + user in prompt and "never-read" not in prompt
        assert "group1" not in prompt and "@_user_1" not in prompt
    assert "alice" not in prompt
    assert infer.call_count == a._send_raw_message.await_count == 2
    a._process_inbound_message.assert_not_called()
    assert not a._allow_group_message(NS(open_id="bob"), "group1")


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"kind": "bot"}, {"kind": "app"}, {"kind": "unknown"}, {"uid": ""},
    {"uid": "bot1"}, {"mention": None}, {"mention": "different"},
    {"mention": None, "text": "@_all"}, {"mention": None, "text": "@Marlow"},
])
async def test_requires_verified_direct_mention_by_human(qa, kwargs):
    a, infer = qa
    await a._handle_message_event_data(event(**kwargs))
    infer.assert_not_called()
    a._process_inbound_message.assert_not_called()
    a._send_raw_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["group", "p2p"])
async def test_unrelated_chats_keep_normal_gates(qa, chat_type):
    a, infer = qa
    msg = event(chat="other")
    msg.event.message.chat_type = chat_type
    await a._handle_message_event_data(msg)
    infer.assert_not_called()
    a._process_inbound_message.assert_awaited_once()
    a._send_raw_message.assert_not_called()


@pytest.mark.asyncio
async def test_post_uses_only_visible_text(qa):
    a, infer = qa
    msg = event()
    msg.event.message.message_type = "post"
    msg.event.message.content = json.dumps({"title": "主题", "content": [[
        {"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": "富文本问题"},
        {"tag": "img", "image_key": "not-for-ai"},
    ]]})
    await a._handle_message_event_data(msg)
    prompt = infer.call_args.args[1]
    assert "富文本问题" in prompt and "主题" in prompt
    assert "not-for-ai" not in prompt and "never-read" not in prompt
    a._process_inbound_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,text", [("file", "file"), ("text", "/restart"), ("text", "")])
async def test_no_slash_or_media_dispatch(qa, kind, text):
    a, infer = qa
    msg = event(text=text)
    msg.event.message.message_type = kind
    await a._handle_message_event_data(msg)
    infer.assert_not_called()
    a._process_inbound_message.assert_not_called()
    a._send_raw_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_failure_is_generic_and_no_tool_fallback(qa):
    a, infer = qa
    infer.side_effect = RuntimeError("private diagnostic")
    await a._handle_message_event_data(event())
    assert "private diagnostic" not in a._send_raw_message.await_args.kwargs["payload"]
    a._process_inbound_message.assert_not_called()


@pytest.mark.asyncio
async def test_bound_concurrency_and_no_active_mentions_from_answers(qa):
    a, infer = qa
    infer.return_value = {"answer": '<at user_id="all">all</at>'}
    await a._handle_message_event_data(event())
    assert "<at" not in a._send_raw_message.await_args.kwargs["payload"]
    async with a._group_qa_slots, a._group_qa_slots:
        await asyncio.wait_for(a._handle_message_event_data(event(mid="busy")), 1)
    assert infer.call_count == 1
    assert a._send_raw_message.await_count == 2
