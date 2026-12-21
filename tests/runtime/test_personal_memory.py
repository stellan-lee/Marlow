"""Exercise the user visible memory boundary without an account or a network."""

import json
from pathlib import Path
import sys

import pytest

from agent import personal_memory as pm
from agent.memory_workspace import LOCAL_OWNER
from run_agent import AIAgent


@pytest.fixture
def profile(tmp_path, monkeypatch):
    root = tmp_path / "profile"
    root.mkdir()
    fake = tmp_path / "codex"
    fake.write_text(
        (Path(__file__).parents[1] / "fixtures/codex_app_server.py")
        .read_text()
        .replace("#!/usr/bin/python3", f"#!{sys.executable}", 1)
        .replace(
            '"requiresOpenaiAuth": False, "account": None',
            '"requiresOpenaiAuth": True, "account": {"type": "chatgpt"}',
        )
    )
    fake.chmod(0o700)
    (root / "config.yaml").write_text(
        f"runtime:\n  codex:\n    binary: {fake}\n"
        "memory:\n  personal_assistant: {enabled: true}\n"
        "  owner_gateway_routes: [{platform: telegram, user_id: me, chat_id: dm}]\n"
    )
    monkeypatch.setenv("MARLOW_HOME", str(root))
    return root


def run(text, **kwargs):
    agent = AIAgent(enabled_toolsets=[], **kwargs)
    try:
        result = agent.run_conversation(text, raw_user_message=text)
        assert result["completed"], result.get("error")
        return result
    finally:
        agent.close()


def last_request(root):
    calls = [
        json.loads(line)
        for line in (root / "runtime/codex/fixture-events.jsonl")
        .read_text()
        .splitlines()
    ]
    return json.dumps(
        [c["params"]["input"] for c in calls if c["method"] == "turn/start"][-1],
        ensure_ascii=False,
    )


def decision(text, target="", action="save"):
    return [{"action": action, "target": target, "text": text, "scope": "personal"}]


def test_reset_restart_first_turn_apply_correct_forget(profile, monkeypatch):
    dm = dict(
        platform="telegram",
        user_id="me",
        chat_id="dm",
        chat_type="dm",
        memory_principal=LOCAL_OWNER,
    )
    before, after = "我的周报先列风险再写进展", "我的周报先写成果再列行动项"
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(before))
    agent = AIAgent(enabled_toolsets=[], **dm)
    try:
        assert agent.run_conversation(before, raw_user_message=before)["completed"]
        agent.reset_session_state("replacement")
        assert agent.run_conversation("写周报", raw_user_message="写周报")["completed"]
        assert before in last_request(profile)
        assert before not in str(agent._session_db.get_messages("replacement"))
    finally:
        agent.close()
    run("写周报")
    assert before in last_request(profile)
    key = pm.list_notes(profile)[0]["id"]
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(after, key))
    run("更正，" + after)
    run("写周报", **dm)
    assert after in last_request(profile) and before not in last_request(profile)
    monkeypatch.setattr(pm, "_extract", lambda *a: decision("", key, "forget"))
    run("忘掉我的周报格式")
    run("写周报", **dm)
    assert after not in last_request(profile) and before not in last_request(profile)
    assert not pm.list_notes(profile)


def test_only_bound_owner_and_direct_evidence(profile, monkeypatch):
    text = "我喜欢用合成标记 Alpha"
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(text))
    run(text)
    for opts in (
        dict(skip_memory=True),
        dict(
            platform="telegram",
            chat_type="dm",
            chat_id="other",
            user_id="me",
            memory_principal=LOCAL_OWNER,
        ),
        dict(
            platform="telegram",
            chat_type="group",
            chat_id="dm",
            user_id="me",
            memory_principal=LOCAL_OWNER,
            conversation_shared=True,
        ),
    ):
        run("介绍我", **opts)
        assert text not in last_request(profile)
    monkeypatch.setattr(pm, "_extract", lambda *a: decision("invented"))
    run("我喜欢阅读")
    assert [n["text"] for n in pm.list_notes(profile)] == [text]


@pytest.mark.parametrize("disable", ["okr_enabled", "feishu_enabled"])
def test_okr_owner_reset_and_withdrawal(profile, monkeypatch, disable):
    from unittest.mock import Mock

    from agent import personal_docs, personal_okr
    from marlow_cli.config import save_config_value

    for key, value in (
        ("feishu_enabled", True),
        ("okr_enabled", True),
        ("lark_profile", "work"),
    ):
        assert save_config_value(f"memory.personal_assistant.{key}", value)
    monkeypatch.setattr(personal_docs, "docs_snapshot", lambda *a, **kw: ("", ""))
    old, latest = "旧目标 Quartz", "新目标 Corundum"
    snapshot = Mock(return_value=(old, "rev-a"))
    monkeypatch.setattr(personal_okr, "okr_snapshot", snapshot)
    dm = dict(
        platform="telegram",
        user_id="me",
        chat_id="dm",
        chat_type="dm",
        memory_principal=LOCAL_OWNER,
    )
    query = "团队 OKR 有哪些风险？"
    agent = AIAgent(enabled_toolsets=[], **dm)
    try:
        assert agent.run_conversation(query, raw_user_message=query)["completed"]
        assert old in last_request(profile)
        snapshot.return_value = (latest, "rev-b")
        agent.reset_session_state("after-reset")
        assert agent.run_conversation(query, raw_user_message=query)["completed"]
        snapshot.assert_called_with(profile, query, lark_profile="work")
        assert latest in last_request(profile) and old not in last_request(profile)
        history = str(agent._session_db.get_messages("after-reset"))
        assert query in history and latest not in history and old not in history
    finally:
        agent.close()

    snapshot.reset_mock()
    for opts in (
        dict(dm, user_id="guest", chat_id="other"),
        dict(dm, chat_type="group", conversation_shared=True),
    ):
        run(query, **opts)
        assert latest not in last_request(profile)
    assert save_config_value(f"memory.personal_assistant.{disable}", False)
    run(query, session_id="after-reset", **dm)
    assert latest not in last_request(profile)
    snapshot.assert_not_called()
    events = (profile / "runtime/codex/fixture-events.jsonl").read_text().splitlines()
    assert not any(json.loads(e)["method"] == "thread/resume" for e in events)


def test_no_save_on_transient_or_secret_or_write_failure(profile, monkeypatch):
    monkeypatch.setattr(
        pm, "_extract", lambda *a: pytest.fail("should not request extraction")
    )
    for text in (
        "这次用短句",
        "我的密码是 synthetic-test",
        "What do you remember about me?",
    ):
        run(text)
    assert not pm.list_notes(profile)
    monkeypatch.setattr(pm, "_extract", lambda *a: decision("我喜欢蓝色"))
    monkeypatch.setattr(pm, "_write", lambda *a: (_ for _ in ()).throw(OSError()))
    result = run("请记住我喜欢蓝色")
    assert "未保存" in result["final_response"]
    assert not pm.list_notes(profile)


def test_real_gateway_store_registers_new_and_reset_dm_only(profile, monkeypatch):
    """Use the real SQLite paths and protocol fixture, no network or live model."""
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore
    from agent import personal_memory

    monkeypatch.setattr(personal_memory, "_extract", lambda *_: [])
    source = SessionSource(
        platform=Platform.TELEGRAM, chat_id="dm", user_id="me", chat_type="dm"
    )
    store = SessionStore(profile / "sessions", GatewayConfig())
    try:
        first = store.get_or_create_session(source)
        for i in range(2):
            entry = first if i == 0 else store.reset_session(first.session_key)
            agent = AIAgent(
                platform="telegram",
                user_id="me",
                chat_id="dm",
                chat_type="dm",
                memory_principal=LOCAL_OWNER,
                session_id=entry.session_id,
                enabled_toolsets=["session_search"],
            )
            try:
                result = agent.run_conversation(f"onlyAfterReset{i}")
                assert result["completed"], result.get("error")
                if i:
                    found = json.loads(
                        agent._dispatch_business_tool(
                            "session_search", {"query": "onlyAfterReset0"}
                        )
                    )
                    assert [r["session_id"] for r in found["results"]] == [
                        first.session_id
                    ]
            finally:
                agent.close()
    finally:
        store._db.close()


def test_forget_survives_failed_thread_start_and_retry(profile, monkeypatch):
    value = "我喜欢旧标记 DoNotRestoreThis"
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(value))
    run(value, session_id="shared")
    pm.forget_note(profile, pm.list_notes(profile)[0]["id"])
    with monkeypatch.context() as ctx:

        def raise_on_start(*args):
            raise RuntimeError("injected failure")

        ctx.setattr(AIAgent, "_new_session", raise_on_start)
        agent = AIAgent(session_id="shared", enabled_toolsets=[])
        try:
            assert not agent.run_conversation("one")["completed"]
        finally:
            agent.close()
    run("retry", session_id="shared")
    assert "DoNotRestoreThis" not in last_request(profile)


def test_explicit_forget_filters_imported_material_without_editing_original(
    profile, monkeypatch
):
    original = "我的周报偏好是按风险排序"
    path = pm.memory_directory(profile, LOCAL_OWNER) / "existing.md"
    path.write_text(original)

    def withdraw(root, raw, rows):
        assert rows[0]["text"] == original
        return decision("", rows[0]["id"], "forget")

    monkeypatch.setattr(pm, "_extract", withdraw)
    run("忘掉我的周报偏好")
    assert path.read_text() == original
    run("写周报")
    assert original not in last_request(profile)


def test_disable_legacy_retires_thread_and_keeps_new_dm_notes(profile, monkeypatch):
    from marlow_cli.config import save_config_value

    dm = dict(
        platform="telegram",
        user_id="me",
        chat_id="dm",
        chat_type="dm",
        memory_principal=LOCAL_OWNER,
    )
    old = "我的周报先列旧格式"
    path = pm.memory_directory(profile, LOCAL_OWNER) / "original.md"
    path.write_text(old)
    run("写周报", session_id="same-dm", **dm)
    assert old in last_request(profile)

    assert save_config_value("memory.personal_assistant.include_legacy_notes", False)
    monkeypatch.setattr(
        pm, "_legacy_snapshot", lambda *_: pytest.fail("legacy reading disabled")
    )
    run("写周报", session_id="same-dm", **dm)
    assert old not in last_request(profile)
    events = (profile / "runtime/codex/fixture-events.jsonl").read_text().splitlines()
    methods = [json.loads(e)["method"] for e in events]
    assert methods.count("thread/start") == 2
    assert "thread/resume" not in methods

    new = "我的周报只列新格式"
    monkeypatch.setattr(pm, "_extract", lambda *_: decision(new))
    run(new, session_id="same-dm", **dm)
    run("写周报", session_id="fresh-dm", **dm)
    assert new in last_request(profile) and old not in last_request(profile)
    assert path.read_text() == old


def test_private_runtime_override_is_owner_only(profile, monkeypatch):
    from agent.codex_environment import CodexEnvironment
    from marlow_cli.config import save_config_value

    assert save_config_value("runtime.codex.unrestricted_execution", True)
    settings_seen = []
    build = CodexEnvironment.build.__func__

    def capture(cls, *args, **kwargs):
        if args and args[0] == profile and "memory_principal" in kwargs:
            settings_seen.append(kwargs["settings"].get("unrestricted_execution"))
        return build(cls, *args, **kwargs)

    monkeypatch.setattr(CodexEnvironment, "build", classmethod(capture))
    dm = dict(
        platform="telegram",
        user_id="me",
        chat_id="dm",
        chat_type="dm",
        memory_principal=LOCAL_OWNER,
    )
    for opts in (
        dm,
        dict(dm, chat_type="group"),
        dict(dm, chat_id="unbound"),
        dict(dm, skip_memory=True),
        dict(dm, parent_session_id="parent"),
    ):
        agent = AIAgent(enabled_toolsets=[], **opts)
        agent.close()
    assert settings_seen[0] is True
    assert len(settings_seen) == 5
    assert not any(settings_seen[1:])


def test_concurrent_withdrawal_prevents_late_reactivation(profile, monkeypatch):
    value = "我偏好深色"
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(value))
    run(value)

    def late(*args):
        pm.forget_note(profile, pm.list_notes(profile)[0]["id"])
        return decision(value)

    monkeypatch.setattr(pm, "_extract", late)
    assert "未保存" in run("记住" + value)["final_response"]
    assert not pm.list_notes(profile)


def test_no_cross_project_rule_and_no_shared_file_grants(profile, monkeypatch):
    from types import SimpleNamespace

    agent = SimpleNamespace(
        profile=profile,
        config={},
        _memory_access=(LOCAL_OWNER, True),
        _closed=False,
        _interrupt_requested=False,
        session_id="rule",
        session_cwd=str(profile / "a-b"),
        environment=SimpleNamespace(workspace=profile / "workspace"),
    )
    value = "这个项目使用景蓝色"
    action = decision(value)
    action[0]["scope"] = "project"
    monkeypatch.setattr(pm, "_extract", lambda *a: action)
    assert value in pm.prepare(agent, value).context
    agent.session_cwd = str(profile / "ab")
    assert value not in pm.prepare(agent, "主题颜色").context
    active = AIAgent(enabled_toolsets=[])
    try:
        assert active.environment.memory is None
    finally:
        active.close()


def test_read_only_does_not_teach(profile, monkeypatch):
    monkeypatch.setattr(pm, "_extract", lambda *a: pytest.fail("must stay read only"))
    run("记住我偏好橙色", memory_write_mode="read-only")
    assert not pm.list_notes(profile)


@pytest.fixture
def twin(profile):
    pytest.importorskip("marlow_memory")
    from marlow_twin.config import initialize

    path = profile / "config.yaml"
    path.write_text(
        path.read_text().replace(
            "{enabled: true}",
            "{enabled: true, include_legacy_notes: false, twin_enabled: true}",
        )
    )
    return initialize(
        dict(version=1, owner=LOCAL_OWNER, project="personal", model="offline"),
        profile / "profiles" / "owner-twin",
    )


def test_twin_learn_correct_and_forget_across_owner_surfaces(
    profile, twin, monkeypatch
):
    from marlow_twin.memory import Memory
    from marlow_cli.personal import _perform
    from marlow_cli.config import load_config

    before = "我喜欢蓝色周报"
    after = "我喜欢白色周报"
    dm = dict(
        platform="telegram",
        user_id="me",
        chat_id="dm",
        chat_type="dm",
        memory_principal=LOCAL_OWNER,
    )
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(before))
    run(before, **dm)

    def search():
        with Memory(twin.database, twin.owner, twin.project) as mem:
            return [r["body"] for r in mem._engine.search("周报")]

    assert search() == [before]
    run("写周报", platform="cli")
    assert before in last_request(profile)
    run("写周报", **dict(dm, user_id="other"))
    assert before not in last_request(profile)
    key = pm.list_notes(profile)[0]["id"]
    monkeypatch.setattr(pm, "_extract", lambda *a: decision(after, key))
    run("更正，" + after)
    assert search() == [after]
    run("写周报", **dm)
    assert after in last_request(profile) and before not in last_request(profile)
    _perform(load_config(), "forget", [key], local=True)
    assert not search()
    run("写周报")
    assert after not in last_request(profile)


def test_twin_preview_confirmation_and_rule_retirement(profile, twin, monkeypatch):
    import re
    from marlow_twin.memory import Memory

    monkeypatch.setattr(pm, "_extract", lambda *a: pytest.fail("no silent approval"))
    raw = "教我 门店断网 | 检查备用网关 | 避免误判 | 已定位故障"
    result = run(raw, platform="cli", session_id="case-A")
    assert "检查备用网关" in result["final_response"]
    code = re.search("确认 [0-9a-f]{6}", result["final_response"])[0]
    assert not pm.list_notes(profile)
    run("门店断网怎么做？")
    assert "检查备用网关" not in last_request(profile)
    assert (
        "请先确认"
        in run("教我 新条件 | 新动作 | 新原因", platform="cli", session_id="case-A")[
            "final_response"
        ]
    )
    assert (
        "没有可确认" in run(code, platform="cli", session_id="case-B")["final_response"]
    )
    run("取消", platform="cli", session_id="case-B")
    run(code, platform="cli", session_id="case-A")
    agent = AIAgent(
        enabled_toolsets=[],
        platform="telegram",
        user_id="me",
        chat_id="dm",
        chat_type="dm",
        memory_principal=LOCAL_OWNER,
    )
    try:
        agent.reset_session_state("new-twin-session")
        assert agent.run_conversation(
            "门店断网怎么办", raw_user_message="门店断网怎么办"
        )["completed"]
        assert "检查备用网关" in last_request(profile) and "已定位故障" in last_request(
            profile
        )
        with Memory(twin.database, twin.owner, twin.project) as mem:
            (card,) = mem.cards()
            mem.pause(card.family, card.version, expected_generation=mem.generation)
        assert agent.run_conversation(
            "门店断网怎么办", raw_user_message="门店断网怎么办"
        )["completed"]
        assert "检查备用网关" not in last_request(profile)
    finally:
        agent.close()


def test_twin_docs_are_untrusted_and_revoked_on_sync(profile, twin, monkeypatch):
    from agent import personal_twin, personal_docs
    from marlow_twin.memory import Memory

    path = profile / "config.yaml"
    path.write_text(
        path.read_text().replace(
            "twin_enabled: true", "twin_enabled: true, feishu_enabled: true"
        )
    )
    doc = {
        "shared": True,
        "source": "PortalBlue",
        "facts": [
            {"summary": "PortalBlue launch", "evidence": "Pilot starts tomorrow"}
        ],
        "items": [],
        "url": "https://example.feishu.cn/docx/Sample",
        "digest": "v",
        "revision": 1,
    }
    monkeypatch.setattr(personal_docs, "_visible", lambda *a: ({"fake": doc}, ""))
    assert personal_twin.refresh(profile)
    run("PortalBlue")
    assert "Pilot starts tomorrow" in last_request(profile)
    with Memory(twin.database, twin.owner, twin.project) as mem:
        hits = mem._engine.search("PortalBlue")
        assert {r["kind"] for r in hits} == {"model", "quote"}
        assert all(r["author"] != LOCAL_OWNER for r in hits)
        assert not mem.cards()
    monkeypatch.setattr(personal_docs, "_visible", lambda *a: ({}, ""))
    assert personal_twin.refresh(profile)
    with Memory(twin.database, twin.owner, twin.project) as mem:
        assert not mem._engine.search("PortalBlue")
    run("PortalBlue")
    assert "Pilot starts tomorrow" not in last_request(profile)


@pytest.mark.parametrize(
    "text",
    [
        "以后如果客户要求退款，先核对订单，因为需要确认金额。",
        "以后遇到退货就检查单据",
        "教我 条件 | 建议 | 原因",
    ],
)
def test_durable_conditions_get_preview(text):
    assert pm.is_twin_rule(text)


@pytest.mark.parametrize(
    "text",
    [
        "以后如果客户要求退款，能先核对订单吗？",
        "这次如果客户要求退款，先核对订单",
        "以后如果客户要求退款，先帮我核对订单",
        "转发自别人：以后如果客户要求退款，先核对订单",
        "以后如果要报销，先查密码",
        "以后回答短一点",
        "/twin 教我 订单 | 先核实 | 需要凭证",
        "以后如果客户要求退款，先核对订单。现在帮我退这单。",
    ],
)
def test_twin_preview_is_narrow(text):
    assert not pm.is_twin_rule(text)
