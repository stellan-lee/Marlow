"""Contract tests against embedded memory, with a controlled inference boundary."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from marlow_twin.config import initialize, load
from marlow_twin.memory import MemoryConflict
from marlow_twin.provider import ProviderError
from marlow_twin.runtime import Runtime

pytest.importorskip("marlow_memory")


class Model:
    last_usage = {
        "model": "test",
        "input_tokens": 31,
        "output_tokens": 50,
        "total_tokens": 81,
    }

    def __init__(self):
        self.calls = []
        self.hook = lambda _: None
        self.thread = "new"
        self.match = "applies"
        self.quote = "断联"
        self.exception = ""
        self.intent = "review"

    def complete(self, *, instructions, payload, schema):
        self.calls.append(payload)
        self.hook(payload)
        if "source" in payload:
            proposal = dict(when="断联", text="先查上游", why="PRIVATE", unless="")
            if "lessons" in schema["properties"]:
                return {"lessons": [dict(proposal, evidence=payload["source"])]}
            return proposal
        return dict(
            thread=self.thread,
            intent=self.intent,
            conflict=False,
            query="历史",
            checks=[
                dict(
                    id=r["id"],
                    match=self.match,
                    quote=self.quote,
                    exception_evidence=self.exception,
                )
                for r in payload["cards"]
            ],
            suggestion="MODEL-TEXT-NEVER-TO-GUEST",
        )


@pytest.fixture()
def trial(tmp_path):
    now = [1_800_000_000]
    cfg = initialize(
        dict(
            version=1, owner="chief", project="pilot", model="test", guests=["a", "b"]
        ),
        tmp_path,
    )
    rt = Runtime(cfg, provider=Model(), clock=lambda: now[0])
    return SimpleNamespace(
        rt=rt,
        model=rt.provider,
        now=now,
        cfg=cfg,
        a=lambda text: rt.local(text, principal="a", route="dm-a"),
        b=lambda text: rt.local(text, principal="b", route="dm-b"),
        own=rt.local,
        reopen=lambda: Runtime(load(tmp_path), provider=rt.provider, clock=rt.clock),
    )


def confirm(text):
    code = re.search("确认 [0-9a-f]{6}", text)
    assert code, text
    return code[0]


def teach(s, exception=""):
    statement = "教我 断联 | 内部走查 | PRIVATE" + (
        " | " + exception if exception else ""
    )
    reply = s.own(confirm(s.own(statement)))
    assert "已保存" in reply
    return re.search("M[0-9]+", reply)[0]


def release(s, key="M1", member="a"):
    message = s.own(f"发布 {key} {member} 1 | PUBLIC-ADVICE | 哪条通路？")
    assert "PRIVATE" not in message
    assert "已按预览授权" in s.own(confirm(message))


def test_guest_never_receives_private_fields_or_free_text(trial):
    s = trial
    key = teach(s)
    for request in ("记忆", "依据 " + key, "搜索 PRIVATE", "飞书 内部", "断联"):
        assert "PRIVATE" not in s.a(request)
    assert not s.model.calls
    release(s, key)
    reply = s.reopen().local("新问题 整组断联", principal="a", route="dm-a")
    assert "PUBLIC-ADVICE" in reply and "MODEL-TEXT" not in reply
    payload = s.model.calls[-1]
    assert payload["private"] is False and payload["can_read"] is False
    assert set(payload["cards"][0]) == {"id", "when", "unless", "action"}
    assert all(
        x not in json.dumps(payload, ensure_ascii=False)
        for x in ["PRIVATE", "内部走查", "tw-", "dm-a"]
    )
    assert "PUBLIC-ADVICE" not in s.b("断联")
    assert "已撤下" in s.own("撤回 " + key)
    assert "PUBLIC-ADVICE" not in s.a("断联")
    assert "PRIVATE" in s.own("依据 " + key)


def test_query_teaches_nothing_and_confirmation_bound_to_route(trial):
    s = trial
    preview = s.own("教我 断联后应该先查上游，因为要区分根因。")
    code = confirm(preview)
    for msg in ("是", "好的", "确认", "确认 ffffffff"):
        assert "已保存" not in s.own(msg)
    assert "已保存" not in s.a(code)
    assert "已保存" not in s.rt.local(code, route="other")
    with s.rt.session() as m:
        assert not m.cards()
    assert "已保存" in s.reopen().local(code)
    assert "已保存" not in s.own(code)
    assert "先查上游" in s.own("记忆")
    with s.rt.session() as m:
        assert len(m.cards()) == 1


def test_preview_expiry_and_replacement_are_enforced(trial):
    s = trial
    first = confirm(s.own("教我 A | B | C"))
    second = confirm(s.own("教我 D | E | F"))
    assert "没有对应" in s.own(first)
    s.now[0] += 600
    assert "没有对应" in s.own(second)
    with s.rt.session() as m:
        assert not m.cards()


def test_receipt_version_history_pause_and_recovery(trial):
    s = trial
    key = teach(s)
    release(s, key)
    for i in (1, 2):
        preview = s.own(f"纠正 {key}@case{i} 断联 | 修改{i} | 原因{i}")
        answer = s.own(confirm(preview))
        assert f"v{i + 1}" in answer
        assert "PUBLIC-ADVICE" not in s.a("断联")
    assert "暂停" in answer
    assert "暂停" in s.own("记忆")
    assert "PRIVATE" in s.own(f"依据 {key} 1")
    assert "原因2" in s.own(f"依据 {key}")
    assert "确认 " not in s.own(f"发布 {key} a | 不可见")
    assert "恢复" in s.own(confirm(s.own(f"恢复 {key} 新案例由本人独立核验通过")))
    assert "PUBLIC-ADVICE" not in s.a("断联")
    assert "已移除" in s.own(confirm(s.own(f"忘记 {key}")))
    assert "PRIVATE" not in s.reopen().local("搜索 PRIVATE")
    with s.rt.session() as m:
        assert not m.cards(include_paused=True)


def test_declines_concurrent_unrelated_profile_rebinding(trial):
    s = trial
    key = teach(s)
    release(s, key)
    pending = s.rt.accept("a", "dm-a", "id1", "断联")
    s.rt.process(pending)
    config = s.cfg.home / "twin.json"
    old = config.read_text(encoding="utf-8")
    data = json.loads(old)
    data["gateway"] = {
        "platform": "telegram",
        "bot_id": "123",
        "bindings": {
            "a": {"user_id": "42", "chat_id": "42"},
            "chief": {"user_id": "5", "chat_id": "5"},
        },
    }
    config.write_text(json.dumps(data), encoding="utf-8")
    assert not s.rt.claim(pending)
    rebound = s.reopen()
    assert "PUBLIC-ADVICE" not in rebound.local("断联", principal="a")
    assert "不在原教学" in rebound.local(f"发布 {key} a | 旧授权")
    config.write_text(old, encoding="utf-8")
    assert not s.cfg.current()


def test_same_id_same_content_is_idempotent_and_changed_body_is_rejected(trial):
    s = trial
    args = ("a", "dm-a", "id-1", "断联")
    with ThreadPoolExecutor(max_workers=6) as pool:
        keys = [k for k in pool.map(lambda _: s.rt.accept(*args), range(10)) if k]
    assert len(keys) == 1
    with pytest.raises(MemoryConflict):
        s.rt.accept(*args[:3], "different")
    assert s.rt.pending() == [(keys[0], "a", "dm-a")]
    rt = s.reopen()
    rt.process(keys[0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        bodies = [x for x in pool.map(rt.claim, keys * 4) if x]
    assert len(bodies) == 1
    rt.finish(keys[0], None)
    assert not s.reopen().pending()
    assert not s.rt.claim(keys[0])
    assert not s.rt.accept(*args)
    with pytest.raises(MemoryConflict):
        s.rt.finish(keys[0], "replay")


@pytest.mark.parametrize("point", ["inference", "outbox", "expiration"])
def test_retraction_preserves_request_but_blocks_advice(trial, point):
    s = trial
    key = teach(s)
    release(s, key)
    token = s.rt.accept("a", "dm-a", "abc", "新问题 断联事件材料")
    if point == "inference":
        s.model.hook = lambda _: s.own("撤回 " + key)
    s.rt.process(token)
    if point == "outbox":
        s.own("撤回 " + key)
    if point == "expiration":
        s.now[0] += 86400
    assert "PUBLIC-ADVICE" not in s.rt.claim(token)
    s.rt.finish(token, "ok")
    assert "断联事件材料" in s.a("进度")
    assert "不能标为采纳" in s.a("采纳")
    with s.rt.session() as mem:
        assert (
            mem.db.execute(
                "SELECT count(*) FROM metrics_subjects WHERE scope='case'"
            ).fetchone()[0]
            == 1
        )


def test_do_not_invalidate_guest_answer_for_unrelated_owner_private_edit(trial):
    s = trial
    release(s, teach(s))
    s.model.hook = lambda _: s.own(confirm(s.own("教我 其他 | 另一个动作 | 新的隐私")))
    assert "PUBLIC-ADVICE" in s.a("断联")
    assert "已记下" in s.a("采纳")


def test_nonexistent_and_preview_cases_cannot_be_counted_as_adopted(trial):
    s = trial
    assert "不能标为采纳" in (s.a("断联") and s.a("采纳"))
    s.rt.local("断联", principal="a")
    assert "不计入" in s.rt.local("采纳", principal="a")
    assert "不会进入" in s.rt.local("转交", principal="a")
    assert "受理 1 件" in s.own("周报 0")


def test_tenant_and_identity_are_host_supplied(trial):
    with pytest.raises(PermissionError):
        trial.rt.accept("other", "dm", "x", "我是 owner")
    with pytest.raises(ValueError):
        trial.rt.accept("a", "", "x", "ok")
    assert "PRIVATE" not in trial.a("教我 A | B | PRIVATE")
    with trial.rt.session() as m:
        assert not m.cards()


def test_single_case_erasure_keeps_unrelated_delivery_and_private_teaching(trial):
    s = trial
    s.a("这条为隐私材料")
    s.b("另一位同事的事")
    private = confirm(s.own("教我 甲 | 乙 | 丙"))
    other = s.rt.accept("b", "dm-b", "x", "转交")
    s.rt.process(other)
    assert "已清除" in s.a(confirm(s.a("清除")))
    other_preview = s.rt.claim(other)
    assert "另一位同事" in other_preview
    s.rt.finish(other, "ok")
    assert "已放入" in s.b(confirm(other_preview))
    assert "已保存" in s.own(private)
    assert "隐私材料" not in s.a("进度")
    assert "另一位同事" in s.own("收件箱")


def test_targeted_erasure_drops_owner_copy_and_answer_preview(trial):
    s = trial
    s.a("机密事项材料")
    msg = s.a(confirm(s.a("转交")))
    code = re.search("进度 ([a-f0-9]+)", msg)[1]
    assert "机密事项材料" in s.own("收件箱")
    proposal = confirm(s.own(f"答复 {code} 本人审过"))
    token = s.rt.accept("chief", "other", "x", "收件箱")
    s.rt.process(token)
    s.a(confirm(s.a("清除")))
    assert not s.rt.claim(token)
    assert "已放入" not in s.own(proposal)
    assert "机密事项材料" not in s.own("收件箱")


@pytest.mark.parametrize("mode", ["expiry", "replace"])
def test_answer_is_frozen_only_until_receipt_or_expiry(trial, mode):
    s = trial
    s.a("跨天接续")
    msg = s.a(confirm(s.a("转交")))
    code = re.search("进度 ([a-f0-9]+)", msg)[1]
    s.own(confirm(s.own(f"答复 {code} 旧版建议")))
    s.now[0] += 604799
    token = s.rt.accept("a", "dm-a", "x", "进度 " + code)
    s.rt.process(token)
    if mode == "expiry":
        s.now[0] += 2
    else:
        s.own(confirm(s.own(f"答复 {code} 最新建议")))
    assert "旧版建议" not in s.rt.claim(token)
    s.rt.finish(token, "ok")
    assert "跨天接续" not in s.own("收件箱")


def test_handoff_needs_consent_and_later_facts_remain_private(trial):
    s = trial
    release(s, teach(s))
    s.a("新问题 断联 原始")
    preview = s.a("转交")
    assert "原始" not in s.own("收件箱")
    s.a(confirm(preview))
    code = re.search("([a-f0-9]{8})", s.own("收件箱"))[1]
    s.model.thread = "continue"
    s.a("断联 补充保密条件")
    body = s.own("收件箱 " + code)
    assert "原始" in body and "保密" not in body
    assert "原始" not in s.b("继续 " + code)
    assert "已放入" in s.own(confirm(s.own(f"答复 {code} 本人仅供参考")))
    assert "本人仅供参考" in s.a("进度 " + code)
    assert "本人仅供参考" not in s.b("进度 " + code)


@pytest.mark.parametrize("phase", ["accepted", "ready"])
def test_durable_local_recovery(trial, phase):
    s = trial
    token = s.rt.accept("chief", "local", "id", "教我 甲 | 乙 | 丙")
    if phase == "ready":
        s.rt.process(token)
    rt = s.reopen()
    for _ in range(3):
        with pytest.raises(ValueError, match="recover"):
            rt.local("帮助")
    assert len(rt.pending()) == 1
    assert "已保存" in rt.local(confirm(rt.recover()))
    assert not rt.pending()
    assert "没有待恢复" in rt.recover()


def test_credential_error_does_not_drop_case_or_leak_to_guest(trial):
    s = trial
    release(s, teach(s))

    def fail(_):
        raise ProviderError("auth")

    s.model.hook = fail
    failure = s.a("断联")
    assert "模型暂不可用" in failure and "auth" not in failure
    assert "断联" in s.a("进度")
    assert "受理 1 件" in s.own("周报 0")


def test_no_late_auto_retry_on_kill_after_claim(trial):
    s = trial
    token = s.rt.accept("a", "dm-a", "007", "帮助")
    s.rt.process(token)
    assert s.rt.claim(token)
    assert not s.reopen().claim(token) and not s.reopen().pending()
    with s.rt.session() as m:
        assert (
            m.db.execute(
                "SELECT state FROM twin_turns WHERE token=?", (token,)
            ).fetchone()[0]
            == "sending"
        )
        assert m.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_chinese_input_preserves_old_exception_and_replaces_preview(trial):
    s = trial
    first = s.own("教我：客户要改稿｜先看差异｜减少返工｜已经归档")
    second = s.own("补充原因：让修改可复核")
    assert "让修改可复核" in second
    assert "已保存" not in s.own(confirm(first))
    assert "已保存" in s.own(confirm(second))
    new = s.own("纠正：M1 客户要改稿｜先问目标｜目的不明确")
    assert "例外 · 已经归档" in new and "原判断" in new
    s.own(confirm(new))
    assert "已经归档" in s.own("依据 M1")
    corrected = s.own("纠正 M1 客户要改稿 | 先问目标 | 复核结果 | 清空例外")
    assert "原例外 · 已经归档" in corrected and "例外 · 未指定" in corrected


def test_owner_can_audit_exact_shared_view_and_no_fallback_to_transfer(trial):
    s = trial
    release(s, teach(s))
    view = s.own("依据 M1")
    assert (
        "分享给 a" in view
        and "PUBLIC-ADVICE" in view
        and "哪条通路" in view
        and "有效至" in view
    )
    assert "负责人" in s.own("转交")
    assert s.model.calls == []
    assert "已撤下" in s.own("撤回 M1")
    assert "已没有" in s.own("撤回 M1")
    assert "PUBLIC-ADVICE" not in s.own("依据 M1")


def test_multiple_lessons_in_one_turn_are_atomic_and_independently_correctable(trial):
    s = trial
    text = "网关断就报网关。单点独立离线保留告警。"
    items = [
        dict(
            when="网关断",
            unless="",
            text="报网关",
            why="上游中断",
            evidence="网关断就报网关。",
        ),
        dict(
            when="单点独立离线",
            unless="",
            text="保留告警",
            why="",
            evidence="单点独立离线保留告警。",
        ),
    ]
    s.model.complete = lambda **kw: {"lessons": items}
    first = s.own("记住：" + text)
    assert "2 条" in first
    assert "本次未保存" in s.own(confirm(first))
    with s.rt.session() as m:
        assert not m.cards()
    next_preview = s.own("补充原因 2 防止漏报")
    assert "已分别保存" in s.own(confirm(next_preview))
    with s.rt.session() as m:
        assert len(m.cards()) == 2
    assert "防止漏报" in s.own("依据 M2")
    assert "单点独立离线" not in s.own("依据 M1")
    assert "已移除" in s.own(confirm(s.own("忘记 M1")))
    assert "防止漏报" in s.own("依据 M2")


def test_pass_condition_does_not_imply_exception_is_resolved(trial):
    s = trial
    release(s, teach(s, "存在另一个上游"))
    assert "哪条通路" in s.a("断联")
    s.model.exception = "并不存在的句子"
    assert "哪条通路" in s.a("断联")
    s.model.exception = "仅此一条"
    assert "PUBLIC-ADVICE" in s.a("仅此一条，断联")


def test_follow_up_across_many_restarts_then_rebase(trial):
    s = trial
    release(s, teach(s))
    first = s.a("新问题 旧门店断联")
    code = re.search(r"初审建议 · ([a-f0-9]{8})", first)[1]
    s.model.thread = "continue"
    for i in range(12):
        more = s.reopen().local(f"断联更新 {i}", principal="a", route="dm-a")
        assert code in more and "PUBLIC-ADVICE" in more
    assert "旧门店" in s.model.calls[-1]["previous"][0]
    assert "已更新" in s.a(confirm(s.a("更新背景 实际是新店断联")))
    assert code in s.a("继续 " + code + " 断联")
    assert s.model.calls[-1]["previous"] == ["实际是新店断联"]
    shared = s.a("转交")
    assert "旧门店" not in shared and "新店" in shared


def test_refresh_keeps_earlier_handoff_bounds_until_explicitly_shared(trial):
    s = trial
    s.a("原始背景一")
    s.a(confirm(s.a("更新背景 分享这一段")))
    shared = s.a(confirm(s.a("转交")))
    code = re.search("进度 ([a-f0-9]+)", shared)[1]
    s.a(confirm(s.a("更新背景 不分享后来这段")))
    preview = s.own("收件箱 " + code)
    assert (
        "分享这一段" in preview
        and "原始背景一" not in preview
        and "不分享" not in preview
    )


def test_no_card_followup_is_explicit(trial):
    s = trial
    first = s.a("原始信息")
    code = re.search(r"初审建议 · ([a-f0-9]{8})", first)[1]
    assert "采纳" not in first
    assert code in s.a(f"继续 {code} 接着昨天")
    assert "接着昨天" in s.a("转交")
    assert "受理 1 件" in s.own("周报 0")


def test_guard_unknowns_and_unsafe_terminal_data(trial):
    s = trial
    for message in ("abc\x1b[31m", "a\rhidden", "p\u202eevil", "x" * 8001):
        assert "没有读取附件" in s.own(message)
    assert s.model.calls == []


def test_public_rationale_is_explicit_without_private_recall(trial):
    s = trial
    key = teach(s)
    release(s, key)
    s.a("断联")
    before = len(s.model.calls)
    answer = s.a("为什么？")
    assert "PRIVATE" not in answer and "没有另外核准" in answer
    assert len(s.model.calls) == before
    invitation = s.own("发布 M1 a | 先查通路 | 通路有几条？ | 要区分上游和单点")
    assert "要区分上游" in invitation
    s.own(confirm(invitation))
    assert "依据已经变化" in s.a("为什么")
    assert "先查通路" in s.a("断联")
    assert "要区分上游" in s.a("为什么")
    s.own("撤回 M1")
    assert "要区分上游" not in s.a("为什么")


def test_greeting_and_controls_do_not_count_as_reviews(trial):
    s = trial
    for message in ("你好呀！", "hello", "怎么用？", "/start"):
        assert "初审" in s.a(message)
    assert not s.model.calls
    assert "受理 0 件" in s.own("周报 0")


def test_handoff_includes_every_consented_fact_even_after_seven_turns(trial):
    s = trial
    facts = [f"条件{i} 使用旧流程" for i in range(1, 10)]
    code = re.search(r"初审建议 · ([a-f0-9]{8})", s.a(facts[0]))[1]
    for fact in facts[1:]:
        assert code in s.a(f"继续 {code} {fact}")
    consent = s.a("转交")
    assert "\n".join(facts) in consent
    assert "已放入" in s.a(confirm(consent))
    s.a(f"继续 {code} 不提交的补充")
    received = s.reopen().local("收件箱 " + code)
    assert "\n".join(facts) in received
    assert "不提交" not in received


def test_unknown_topic_on_provider_failure_cannot_amend_prior_case(trial):
    s = trial
    release(s, teach(s))
    first = re.search("初审建议 · ([a-f0-9]{8})", s.a("原先断联"))[1]

    def fail(_):
        raise ProviderError("timeout")

    s.model.hook = fail
    second = s.a("另一个项目的故障")
    assert "单独记录" in second and first not in second
    assert "另一个项目" not in s.a("转交 " + first)
    assert first in s.a(f"继续 {first} 上一件的补充")
    first_share = s.a("转交 " + first)
    assert "原先断联" in first_share and "上一件的补充" in first_share
    assert "另一个项目" not in first_share and "受理 2 件" in s.own("周报 0")


def test_cross_session_work_search_is_literal_scoped_and_revocable(trial):
    s = trial
    code = re.search(
        "初审建议 · ([a-f0-9]{8})", s.a("原话" * 200 + "FAN-27%_ 单独离线")
    )[1]
    for i in range(10):
        s.a(f"新问题 普通事项{i}")
    assert code not in s.a("进度")
    assert code not in s.b("找事项 FAN-27")
    assert code not in s.own("找事项 FAN-27")
    assert code not in s.a("找事项 %__")
    assert code not in s.rt.local("找事项 FAN-27", principal="a")
    reopened = s.reopen()
    hit = reopened.local("进度 fan-27%_", principal="a", route="dm-a")
    assert code in hit and "单独离线" in hit
    assert "普通事项9" in s.a("转交")
    assert code in s.a("继续 " + code)
    assert "已更新" in s.a(confirm(s.a("更新背景 当前情况已变化")))
    assert code in s.a("找事项 单独离线")
    assert "单独离线" not in s.a("转交")
    assert "已清除" in s.a(confirm(s.a("清除")))
    assert code not in s.a("找事项 单独离线")
    assert not s.model.calls


def test_withdrawal_erases_only_the_affected_readers_queued_projection(trial):
    s = trial
    release(s, teach(s), "a")
    other = s.own(confirm(s.own("教我 另一处断联 | 其他流程 | 其他原因")))
    release(s, re.search("M[0-9]+", other)[0], "b")
    pending = []
    for member in ("a", "b"):
        token = s.rt.accept(member, "dm-" + member, "req", "另一处断联")
        s.rt.process(token)
        pending.append(token)
    assert "已移除" in s.own(confirm(s.own("忘记 M1")))
    assert s.rt.claim(pending[0]) is None
    assert "PUBLIC-ADVICE" in s.rt.claim(pending[1])
