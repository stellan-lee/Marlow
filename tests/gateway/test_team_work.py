"""End-to-end group and personal context boundaries, without sending messages."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from agent import personal_memory as pm
from gateway import team_work as tw
from gateway.config import Platform
from gateway.feishu_group_memory import GroupMemory, run_dialogue
from gateway.platforms.base import MessageType

START = 1800000000000
RAW = "记一下小松的问题，门店网关重复掉线，周五需要复测"
SUMMARY = "小松反馈网关断连，周五安排复测。"


@pytest.fixture
def team(monkeypatch, tmp_path):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    group = GroupMemory(tmp_path, "bot", "chat")
    owner = NS(platform=Platform.TELEGRAM, user_id="1", chat_id="1", thread_id=None,
               is_bot=False, chat_type="dm")
    monkeypatch.setattr(tw, "_routes", lambda home: (owner, {group.scope}))
    binding = {"owner": tw._binding(tmp_path, owner), "scope": group.scope, "since": START}
    tw.atomic_json_write(tmp_path/"team-work"/"consent.json", binding, mode=0o600)
    monkeypatch.setattr(tw._workers, "submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr(tw.work_digest, "summarize", Mock(return_value=SUMMARY))
    response = Mock(return_value={"answer": "周五复测", "sources": ["W1"]})
    monkeypatch.setattr("gateway.feishu_group_memory.run_dialogue", response)
    return group, owner, response


def event(owner, text=RAW, mid="1", when=START, reply=None):
    msg = NS(text=text, from_user=NS(id=1, is_bot=False), chat=NS(id=1),
             date=datetime.fromtimestamp(when / 1000, timezone.utc), message_id=int(mid))
    return NS(raw_message=msg, text=text, message_id=mid, message_type=MessageType.TEXT,
              raw_user_message=text, internal=False, reply_to_message_id=reply, source=owner)


def ask(group, text="小松的问题呢？", mid="m1", offset=10, parent=None):
    return group.answer(mid, "sender", "小林", text, START + offset, parent)


def test_forward_only_owner_to_team_and_revoke(team):
    group, owner, ai = team
    tw.record_owner(group.home, event(owner))
    tw.record_owner(group.home, event(owner))
    tw.work_digest.summarize.assert_called_once()
    assert ask(group) == "周五复测"
    assert "团队工作摘要" in str(ai.call_args.args[2])
    assert SUMMARY in str(ai.call_args) and RAW not in str(ai.call_args)
    assert RAW not in next(f for f in (group.home/"team-work").glob("*.json")
                           if f.name != "consent.json").read_text()
    assert "已撤回" in tw.record_owner(group.home, event(owner, "撤回共享", "2", START+1000, "1"))
    ask(group, mid="m2")
    assert SUMMARY not in str(ai.call_args) and "周五复测" not in str(ai.call_args)


@pytest.mark.parametrize("case", ["old", "different", "forward", "internal", "private", "disabled",
                                  "other_group", "wrong_app", "quote", "rewrite", "secret"])
def test_no_export(team, case):
    group, owner, ai = team
    e = event(owner, when=START-1000 if case == "old" else START)
    if case == "different":
        e.source = NS(**{**vars(owner), "user_id": "other"})
    if case == "forward":
        e.raw_message.forward_origin = object()
    if case == "internal":
        e.internal = True
    if case == "private":
        e = event(owner, "不要共享，" + RAW)
    if case == "secret":
        e = event(owner, "密码是测试字符串，" + RAW)
    if case == "disabled":
        (group.home/"team-work"/"consent.json").unlink()
    if case == "quote":
        e.reply_to_message_id = "12"
    if case == "rewrite":
        e.text = "changed"
    tw.record_owner(group.home, e)
    if case in {"wrong_app", "other_group"}:
        group = GroupMemory(group.home, "other" if case == "wrong_app" else "bot", "elsewhere" if case == "other_group" else "chat")
    else:
        tw.work_digest.summarize.assert_not_called()
    ask(group)
    assert SUMMARY not in str(ai.call_args) and RAW not in str(ai.call_args)


def test_group_to_owner_edit_forget_restart_and_no_raw(team, monkeypatch):
    group, owner, ai = team
    a = NS(profile=group.home, _owner_dm=True, _user_id="1", _chat_id="1", config={},
           session_cwd=group.home, environment=NS(workspace=group.home), _memory_access=(pm.LOCAL_OWNER, False))
    def recall():
        return pm.prepare(a, "门店网关")
    ask(group, RAW)
    assert SUMMARY in recall().context and RAW not in recall().context
    a._owner_dm = False
    assert SUMMARY not in recall().context
    a._owner_dm = True
    group = GroupMemory(group.home, "bot", "chat")
    before = recall().revision
    tw.work_digest.summarize.return_value = "小松反馈网关断连，周一复测。"
    assert "已更正" in ask(group, "更正为 小松的门店项目改成周一复测", "m2", 20, "m1")
    assert "周一" in recall().context and "周五" not in recall().context
    assert before != recall().revision
    assert "已忘记" in ask(group, "忘记这条", "m3", 30, "m1")
    assert "周一" not in recall().context


def test_withdraw_during_summary_cannot_restore(team, monkeypatch):
    group, owner, ai = team
    jobs = []
    monkeypatch.setattr(tw._workers, "submit", lambda fn, *args: jobs.append((fn, args)))
    tw.record_owner(group.home, event(owner))
    tw.record_owner(group.home, event(owner, "撤回共享", "2", START + 1000, "1"))
    for fn, args in jobs:
        fn(*args)
    ask(group)
    assert SUMMARY not in str(ai.call_args)


def test_multi_turn_and_document_revocation(team, monkeypatch):
    group, owner, ai = team
    monkeypatch.setattr(group.docs, "_owner", lambda user: user == "sender")
    monkeypatch.setattr(group.docs, "_fetch", lambda url: ("流程", "约定编号ABC"))
    url = "https://example.feishu.cn/docx/Abcdefghi"
    assert "已共享" in ask(group, "共享文档 " + url)
    ai.return_value = {"answer": "约定编号ABC", "sources": ["D1"]}
    assert ask(group, mid="m2") == "约定编号ABC"
    assert "流程" in str(ai.call_args.args[2])
    ask(group, mid="m3")
    ask(group, mid="m4")
    assert len(ai.call_args.args[3]) == 4
    assert "已取消" in ask(group, "取消共享 " + url, "m5")
    ask(group, mid="m6")
    assert "ABC" not in str(ai.call_args) and url not in str(ai.call_args)


def test_normal_runtime_model_and_effort(monkeypatch):
    from gateway.run import GatewayRunner
    from run_agent import AIAgent
    factory = Mock(spec=AIAgent)
    monkeypatch.setattr("run_agent.AIAgent", factory)
    monkeypatch.setattr("marlow_cli.runtime_provider.resolve_runtime_provider", lambda: {"model": "configured"})
    monkeypatch.setattr(GatewayRunner, "_load_reasoning_config", lambda: {"effort": "xhigh"})
    factory.return_value.run_conversation.return_value = {"completed": True, "final_response": json.dumps({"answer": "OK", "sources": []})}
    assert run_dialogue("group", "question")["answer"] == "OK"
    assert factory.call_args.kwargs["model"] == "configured"
    assert factory.call_args.kwargs["reasoning_config"] == {"effort":"xhigh"}
    assert factory.call_args.kwargs["shared_context_only"]
    factory.return_value.close.assert_called_once()


def test_capacity_recovers_without_losing_record(team, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    group, owner, ai = team
    waiting = threading.Event()
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    original = slots.acquire

    def block(*args, **kwargs):
        waiting.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(slots, "acquire", block)
    monkeypatch.setattr(tw, "_slots", slots)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(tw.record_owner, group.home, event(owner))
        try:
            assert waiting.wait(2)
        finally:
            slots.release()
        job.result(timeout=2)
    ask(group)
    assert SUMMARY in str(ai.call_args)


def test_pending_or_interrupted_row_is_retryable_on_redelivery(team, monkeypatch):
    group, owner, ai = team
    tw.work_digest.summarize.side_effect = ["", SUMMARY]
    tw.record_owner(group.home, event(owner))
    tw.record_owner(group.home, event(owner))
    ask(group)
    assert SUMMARY in str(ai.call_args)


def test_next_mention_recovers_interrupted_group_summary_without_redelivery(team, monkeypatch):
    group, owner, ai = team
    submit = tw._workers.submit
    monkeypatch.setattr(tw._workers, "submit", Mock())
    monkeypatch.setattr(tw, "_slots", tw.BoundedSemaphore(12))
    monkeypatch.setattr(tw, "_pending", set())
    ask(group, RAW)
    tw.work_digest.summarize.assert_not_called()
    # Lose the original worker as on process restart, without replaying any input.
    monkeypatch.setattr(tw, "_pending", set())
    monkeypatch.setattr(tw, "_slots", tw.BoundedSemaphore(12))
    monkeypatch.setattr(tw._workers, "submit", submit)
    restarted = GroupMemory(group.home, "bot", "chat")
    ask(restarted, mid="m2", offset=20)
    work = tw.TeamWork.active(group.home, restarted.scope)
    assert work.snapshot("网关", "feishu")[0][0]["text"] == SUMMARY
    ask(restarted, mid="m3", offset=30)
    tw.work_digest.summarize.assert_called_once_with(group.home, RAW, raise_on_error=True)

def test_resume_on_new_message_after_inference_outage(team):
    group, owner, ai = team
    tw.work_digest.summarize.side_effect = [RuntimeError(), RuntimeError(), SUMMARY]
    ask(group, RAW)
    ask(group, mid="m2", offset=20)
    assert tw.TeamWork.active(group.home, group.scope).snapshot("网关", "feishu")[0][0]["text"] == SUMMARY
