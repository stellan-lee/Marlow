"""Common group dialogue survives adapter restart and supports quoted replies."""
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from gateway.feishu_group_memory import GroupMemory
from marlow_state import SessionDB

START = 1800000000000

@pytest.fixture
def group(tmp_path, monkeypatch):
    monkeypatch.setenv('MARLOW_HOME', str(tmp_path))
    monkeypatch.setitem(sys.modules, 'agent.shared_access', NS(enabled=lambda home: True))
    monkeypatch.setitem(sys.modules, 'agent.shared_knowledge', NS(evidence=lambda home, q: [{'title':'共享文档','text':'验收在周五'}]))
    ai = Mock(return_value={'answer':'周五验收', 'sources':['S1']})
    monkeypatch.setattr('gateway.feishu_group_memory.run_dialogue', ai)
    return GroupMemory(tmp_path,'app','chat'), ai


def ask(g, text, i=1, parent=None, user='u'):
    return g.answer('m'+str(i),user,'小林',text,START+i*1000,parent)


def test_restart_keeps_both_sides_and_shared_sources(group):
    g, ai = group
    assert ask(g,'验收日期') == '周五验收'
    assert '共享文档' in str(ai.call_args.args[2])
    restarted = GroupMemory(g.home,'app','chat')
    ask(restarted,'刚才你说哪天',2)
    assert ai.call_args.kwargs == {'member':True}
    history = ai.call_args.args[3]
    assert [r['role'] for r in history] == ['user','assistant']
    assert history[1]['content'] == '周五验收'
    db=SessionDB(g.home/'state.db')
    try:
        rows=db.get_messages('feishu-group-'+g.scope)
        assert rows[1]["content"] == "周五验收"
        assert [r['role'] for r in rows]==['user','assistant','user','assistant']
    finally: db.close()


def test_bot_reply_resolves_old_turn_after_restart(group):
    g, ai=group
    ask(g,'最初任务',1)
    g.record_delivery('m1','bot-message')
    for i in range(2,17): ask(g,'无关问题'+str(i),i)
    g=GroupMemory(g.home,'app','chat')
    ask(g,'针对这句继续',20,'bot-message')
    assert '最初任务' in str(ai.call_args.args[3])


def test_forget_and_correction_remove_derived_replies_from_search(group):
    g, ai=group
    ask(g,'周五交付',1)
    assert '本人' in ask(g,'忘记这条',2,'m1','other')
    assert '已更正' in ask(g,'更正为 周一交付',3,'m1')
    ask(g,'目前交付时间',4)
    assert '周五' not in str(ai.call_args.args[3])
    assert '周一' in str(ai.call_args.args[3])
    assert '已忘记' in ask(g,'忘记这条',5,'m1')
    g=GroupMemory(g.home,'app','chat')
    ask(g,'交付日期',6)
    assert '周一' not in str(ai.call_args.args[3])
    db=SessionDB(g.home/'state.db')
    try:
        rows=db.get_messages('feishu-group-'+g.scope)
        assert not any('周一交付' in r['content'] or '周五交付' in r['content'] for r in rows)
    finally:db.close()


def test_session_app_chat_boundaries_and_no_secret_storage(group):
    g, ai=group
    ask(g,'原群知识',1)
    ask(GroupMemory(g.home,'different','chat'),'新群',2)
    assert '原群知识' not in str(ai.call_args.args[3])
    assert '敏感' in ask(g,'密码是隐藏值',3)
    db=SessionDB(g.home/'state.db')
    try:assert '隐藏值' not in str(db.get_messages('feishu-group-'+g.scope))
    finally:db.close()


def test_large_history_keeps_latest_and_explicit_quoted_answer(group):
    from gateway.feishu_group_memory import _digest
    g, ai = group
    for i in range(1, 17):
        ai.return_value = {"answer": f"answer-{i}!" + "长" * 3800, "sources":[]}
        ask(g, f"第{i}个事项", i)
    history = g._dialogue(None)
    assert "answer-16!" in history[-1]["content"]
    assert "answer-4!" not in str(history)
    quoted = g._dialogue(_digest(g.scope, "m1"))
    assert "answer-1!" in quoted[-1]["content"]
    assert "answer-16!" in str(quoted)
    assert "【当前引用】" in quoted[-1]["content"]
    import json
    assert len(json.dumps(quoted, ensure_ascii=False)) < 16000

def test_sources_remain_internal_and_uncertainty_is_visible(group):
    g, ai = group
    answer = "开发已完成，线上环境尚未复测。"
    ai.return_value = {"answer": answer, "sources": ["1", "S1", "S2"]}
    ask(g, "昨天已完成开发", 1)
    assert ask(g, "目前进展如何？", 2) == answer
    assert "昨天已完成开发" in str(ai.call_args.args[2])
    ai.return_value = {"answer": "可参考验收文档。", "sources": ["S1"]}
    assert ask(g, "请告诉我出处", 3) == "可参考验收文档。"


@pytest.mark.parametrize("unsafe", [
    "-----BEGIN PRIVATE KEY-----", "tls.key: withheld", '{"kind":"Secret","data":{}}',
])
def test_secret_contents_never_sent_or_persisted(group, unsafe):
    from gateway.feishu_group_memory import GroupOperationFailure

    g, ai = group
    ai.return_value = {"answer": unsafe, "sources": []}
    with pytest.raises(GroupOperationFailure):
        ask(g, "查看证书")
    assert not g.dialogue
