"""Shared Feishu memory must stay isolated from the owner and other chats."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.feishu import FeishuAdapter

pytest.importorskip("marlow_memory")
START = 1800000000000


def make(chat="group", app="app"):
    a = FeishuAdapter(PlatformConfig(extra={
        "group_rules": {chat: {"policy": "mention_qa", "memory_since_ms": START}},
    }))
    a._app_id = app
    a._bot_open_id = "bot"
    a._send_raw_message = AsyncMock(return_value=NS(success=lambda: True))
    a._process_inbound_message = AsyncMock(side_effect=AssertionError("Agent reached"))
    a._resolve_sender_name_from_api = AsyncMock(side_effect=lambda uid: {"u1":"小林","u2":"小王"}[uid])
    return a


async def ask(a, i, text, user="u1", parent=None, mention=True):
    sender = NS(sender_type="user", sender_id=NS(open_id=user))
    msg = NS(chat_type="group", chat_id=next(iter(a._group_rules)), message_id=f"m{i}",
             message_type="text", content=json.dumps({"text":"@_user_1 " + text}),
             mentions=[NS(id=NS(open_id="bot"))] if mention else [],
             create_time=str(START+i*1000), parent_id=f"m{parent}" if parent else None)
    a._send_raw_message.reset_mock()
    await a._handle_message_event_data(NS(event=NS(message=msg, sender=sender)))
    a._process_inbound_message.assert_not_called()
    if not a._send_raw_message.await_count:
        return None
    return json.loads(a._send_raw_message.await_args.kwargs["payload"])["text"]


@pytest.fixture
def ai(monkeypatch, tmp_path):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    infer = Mock(return_value={"answer":"模拟回答", "sources":[]})
    monkeypatch.setattr("gateway.feishu_group_memory.run_dialogue", infer)
    return infer


@pytest.mark.asyncio
async def test_cross_member_recent_and_historical_recall(ai):
    a = make()
    await ask(a, 1, "北极星验收改到周五")
    await ask(a, 2, "那是哪天？", "u2")
    assert "北极星验收改到周五" in json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "模拟回答" in json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    for i in range(3, 16):
        await ask(a, i, f"别的任务{i}")
    ai.return_value = {"answer":"周五", "sources":["1"]}
    # A fresh adapter has no volatile messages.
    answer = await ask(make(), 16, "北极星验收哪天？", "u2", parent=1)
    prompt = json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "北极星验收改到周五" in prompt and "模拟回答" not in prompt
    assert answer == "周五"
    assert "小林" in prompt and "2027-" in prompt
    assert "u1" not in prompt and "u2" not in prompt
    await ask(make(), 17, "北极星验收日期？")
    assert "北极星验收改到周五" in json.dumps(ai.call_args.args[1:], ensure_ascii=False)


@pytest.mark.asyncio
async def test_correction_forget_and_author_checks(ai):
    a = make()
    await ask(a, 1, "项目A周四交付")
    assert "本人" in await ask(a, 2, "更正为 项目A周一交付", "u2", 1)
    assert "本人" in await ask(a, 3, "忘记这条", "u2", 1)
    assert "已更正" in await ask(a, 4, "更正为 项目A周五交付", parent=1)
    await ask(a, 5, "项目A呢？")
    prompt = json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "周五" in prompt and "周四" not in prompt and "周一" not in prompt
    assert "模拟回答" not in prompt
    assert "已忘记" in await ask(a, 6, "忘记这条", parent=1)
    b = make()
    b._is_duplicate = Mock(return_value=False)
    assert await ask(b, 1, "项目A周四交付") is None
    await ask(b, 7, "项目A呢？")
    assert "周五" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False) and "周四" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False)


@pytest.mark.asyncio
async def test_group_app_authorization_and_time_boundaries(ai):
    a = make()
    assert await ask(a, -1, "过期内容") is None
    assert await ask(a, 1, "普通聊天", mention=False) is None
    assert "敏感" in await ask(a, 2, "密码是测试词")
    ai.assert_not_called()
    await ask(a, 3, "当前群项目")
    assert "过期内容" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    for i, other in enumerate([make(chat="other"), make(app="different")], 5):
        await ask(other, i, "项目", parent=3)
        assert "当前群项目" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "引用" in await ask(a, 9, "忘记这条")
    await ask(a, 10, "项目")
    assert "当前群项目" in json.dumps(ai.call_args.args[1:], ensure_ascii=False)


@pytest.mark.asyncio
async def test_serialized_inference_and_failure(ai):
    a = make()
    ai.side_effect = RuntimeError("private error")
    reply = await ask(a, 1, "任务甲明天验收")
    assert "private" not in reply and "稍后" in reply
    ai.side_effect = None
    await ask(a, 2, "还有什么？")
    assert "任务甲明天验收" in json.dumps(ai.call_args.args[1:], ensure_ascii=False)


@pytest.mark.asyncio
async def test_simultaneous_ask_then_forget_does_not_leak_previous_answer(ai):
    a = make()
    started, release = asyncio.Event(), asyncio.Event()
    normal = a._send_group_answer

    async def hold(message, text):
        if message.message_id == "m1":
            started.set()
            await release.wait()
        await normal(message, text)

    a._send_group_answer = hold
    ai.return_value = {"answer": "不得复现的旧回答", "sources": []}
    first = asyncio.create_task(ask(a, 1, "明天去苏州"))
    await asyncio.wait_for(started.wait(), 3)
    erase = asyncio.create_task(ask(a, 2, "忘记这条", parent=1))
    await asyncio.sleep(0)
    assert not erase.done()
    release.set()
    await asyncio.gather(first, erase)
    await ask(a, 3, "去哪？")
    assert "苏州" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "不得复现" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False)


@pytest.mark.asyncio
async def test_older_edit_and_contact_failure(ai):
    a = make()
    a._resolve_sender_name_from_api.side_effect = RuntimeError("no contact grant")
    await ask(a, 1, "第一版")
    await ask(a, 4, "更正为 最新说明", parent=1)
    assert "已有更新" in await ask(a, 3, "更正为 过期说明", parent=1)
    ai.return_value = {"answer":"最新说明", "sources":["1", "999"]}
    answer = await ask(a, 5, "目前版本", user="u2")
    assert answer == "最新说明"
    assert "群成员" in str(ai.call_args.args[2])
    assert "过期说明" not in json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "最新说明" in json.dumps(ai.call_args.args[1:], ensure_ascii=False)


@pytest.mark.asyncio
async def test_end_of_long_report_is_retrievable_after_restart(ai):
    a = make()
    await ask(a, 1, "例会讨论。" * 600 + "验收地点是星光会议室")
    for n in range(2, 11):
        await ask(a, n, "其他进展。" * 900)
    await ask(make(), 11, "验收地点是哪里？", user="u2")
    prompt = json.dumps(ai.call_args.args[1:], ensure_ascii=False)
    assert "星光会议室" in prompt
    assert len(prompt) < 42000
