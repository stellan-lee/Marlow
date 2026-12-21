"""Exercise owner turn isolation through the real facade and business bridge."""

from unittest.mock import Mock
import json
import pytest

from agent.memory_workspace import LOCAL_OWNER
from agent.transports.codex_app_server_session import TurnResult
from run_agent import AIAgent
from tests.runtime.test_personal_memory import profile


def owner():
    return AIAgent(
        enabled_toolsets=[],
        platform="telegram",
        chat_type="dm",
        user_id="me",
        chat_id="dm",
        gateway_session_key="private",
        memory_principal=LOCAL_OWNER,
        session_id="owner-voice",
    )


def run(agent, calls, dispatch, *, interrupted=False):
    from agent.codex_bridge import BusinessBridge
    from types import SimpleNamespace

    def generate(*args, **kwargs):
        agent.state.thread("thread")
        agent._on_turn_started("turn")
        for i, (kind, data) in enumerate(calls):
            try:
                agent._bridge.request({
                    "method": "tools/call",
                    "id": i,
                    "params": {"name": kind, "arguments": data},
                })
            except (TimeoutError, PermissionError):
                pass
        return TurnResult(
            thread_id="thread",
            turn_id="turn",
            final_text="answer",
            interrupted=interrupted,
        )

    if agent._bridge is None:
        agent._bridge = BusinessBridge(agent)
    agent.tools = [{"function": {"name": kind}} for kind, _ in calls]
    agent._dispatch_business_tool = dispatch
    agent._codex_session = SimpleNamespace(
        effective_provider=None,
        provider_base_url=None,
        ensure_started=lambda: None,
        run_turn=generate,
        close=lambda: None,
        request_interrupt=lambda *a: None,
        interrupt=lambda *a: None,
    )
    fake = agent._codex_session

    def new_session(_):
        agent._bridge = BusinessBridge(agent)
        agent._codex_session = fake

    agent._new_session = new_session
    return agent.run_conversation("新问题")


SEND = ("send_message", {"target": "telegram:123", "message": "private body"})
READ = ("read_file", {"path": "notes"})
NAV = ("browser_navigate", {"url": "https://example.com/"})


def test_owner_timeout_next_turn_and_bound_manual_release(profile):
    a = owner()
    try:
        dispatcher = Mock(side_effect=TimeoutError)
        failed = run(a, [SEND], dispatcher)
        assert failed["status"] == "needs_verification"
        note = failed["recovery_notice"]
        assert note["kind"] == "send_message" and not note["blocked"]
        assert dispatcher.call_count == 1
        assert run(a, [READ], Mock(return_value="ok"))["completed"]
    finally:
        a.close()
    b = owner()
    try:
        from agent.codex_recovery import pending_for, resolve_for

        key = (profile, "owner-voice", "private", "me", "dm", note["id"])
        assert pending_for(*key) == "send_message"
        dispatcher = Mock(return_value={"success": True, "message_id": "ack"})
        again = run(b, [(SEND[0], dict(SEND[1], target="telegram: 123"))], dispatcher)
        assert again["recovery_notice"] == dict(note, blocked=True)
        assert not dispatcher.called
        assert run(b, [(SEND[0], dict(SEND[1], target="telegram:789"))], dispatcher)[
            "completed"
        ]
        assert dispatcher.call_count == 1
        for i, wrong in enumerate(("", "bad", "bad", "bad", "bad", 9000)):
            if i:
                assert not resolve_for(*key[:i], wrong, *key[i + 1 :])
        assert resolve_for(*key)
        assert not resolve_for(*key)
        assert not pending_for(*key)
        assert dispatcher.call_count == 1
        assert run(b, [SEND], dispatcher)["completed"]
        assert dispatcher.call_count == 2
        with b.state.connect() as db:
            assert db.execute(
                "SELECT status FROM runs WHERE id=?", (note["id"],)
            ).fetchone() == ("needs_verification",)
            assert "private body" not in str(
                db.execute("select * from operation_checks").fetchall()
            )
    finally:
        b.close()


@pytest.mark.parametrize(
    "code", ["ERR_CERT_AUTHORITY_INVALID", "ERR_NAME_NOT_RESOLVED"]
)
def test_verified_preflight_cannot_poison_turn(profile, code):
    a = owner()
    try:
        failure = {
            "success": False,
            "error": "Navigation failed: net::" + code,
            "navigation_started": False,
        }
        result = run(
            a,
            [NAV, SEND],
            Mock(side_effect=[failure, {"success": True, "message_id": "ok"}]),
        )
        assert result["completed"] and not result.get("recovery_notice")
        assert not a._business_uncertain
    finally:
        a.close()


def test_unknown_redirect_does_not_block_new_question_or_other_origin(profile):
    a = owner()
    try:
        failed = run(
            a,
            [NAV],
            Mock(
                return_value={
                    "success": False,
                    "error": "Navigation failed: net::ERR_CERT_AUTHORITY_INVALID",
                }
            ),
        )
        assert failed["recovery_notice"]["kind"] == "browser_navigate"
        assert run(a, [], Mock())["completed"]
        assert run(
            a,
            [("browser_navigate", {"url": "https://other.example.org"})],
            Mock(return_value={"success": True}),
        )["completed"]
        d = Mock(return_value="safe")
        retried = run(a, [NAV], d)
        assert retried["recovery_notice"]["blocked"] and not d.called
    finally:
        a.close()


def test_known_local_refusal_and_confirmed_success(profile):
    a = owner()
    try:
        assert run(
            a, [SEND], Mock(return_value={"success": False, "policy_denied": True})
        )["completed"]
        receipt = {"success": True, "message_id": "receipt"}
        interrupted = run(a, [SEND], Mock(return_value=receipt), interrupted=True)
        assert interrupted["status"] == "stopped" and not interrupted.get(
            "recovery_notice"
        )
        assert run(a, [], Mock())["completed"]
    finally:
        a.close()


def test_unverified_legacy_running_record_does_not_admit_writes(profile):
    a = owner()
    try:
        a.state.thread("prior")
        original = a.state.start("telegram:input")
        a.state.turn("old")
        d = Mock(return_value="safe")
        result = run(a, [READ, SEND], d)
        assert result["recovery_notice"]["id"] == original
        assert d.call_count == 1 and d.call_args.args[0] == "read_file"
        assert run(a, [], d)["completed"]
    finally:
        a.close()


def test_receipt_survives_mirror_error_only_in_originating_session(profile):
    from agent.codex_recovery import delivered

    a = owner()

    def from_sender(key):
        def dispatch(*args):
            delivered(key, {"success": True, "message_id": "receipt"})
            raise TimeoutError("history mirror failed")

        return dispatch

    try:
        assert run(a, [SEND], from_sender("private"))["completed"]
        assert (
            run(a, [SEND], from_sender("elsewhere"))["status"] == "needs_verification"
        )
    finally:
        a.close()


def test_explicit_owner_limits_and_guest_defaults(profile):
    a = owner()
    guest = AIAgent(
        enabled_toolsets=[],
        platform="telegram",
        user_id="guest",
        chat_id="other",
        chat_type="dm",
        gateway_session_key="other",
    )
    try:
        assert a.turn_timeout == 3600
        assert guest.turn_timeout == 600 and not guest._owner_dm
    finally:
        a.close()
        guest.close()


@pytest.mark.asyncio
async def test_real_card_backend_keeps_prior_audit_and_does_not_replay(
    profile, monkeypatch
):
    from types import SimpleNamespace
    import asyncio
    from gateway import recovery_card, voice_addons
    from gateway.config import Platform
    from tests.twin.test_telegram_voice_addon import adapter, voice, click

    p = profile / "config.yaml"
    p.write_text(
        p.read_text().replace(
            "user_id: me, chat_id: dm", 'user_id: "123", chat_id: "123"'
        )
    )
    a = AIAgent(
        enabled_toolsets=[],
        platform="telegram",
        chat_type="dm",
        user_id="123",
        chat_id="123",
        gateway_session_key="private",
        memory_principal=LOCAL_OWNER,
        session_id="test-session",
    )
    ad = adapter.__wrapped__()
    runner = SimpleNamespace(
        adapters={Platform.TELEGRAM: ad},
        session_store=SimpleNamespace(
            _entries={"private": SimpleNamespace(session_id="test-session")}
        ),
        _is_user_authorized=lambda source: True,
        _session_key_for_source=lambda source: "private",
    )
    monkeypatch.setattr(voice_addons, "_owner", lambda *args: True)
    try:
        worker = Mock(side_effect=TimeoutError)
        result = run(a, [SEND], worker)
        assert await recovery_card.offer(
            runner, voice(ad), "test-session", result["recovery_notice"]
        )
        card = ad._bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0]
        await click(ad, data=card[0].callback_data)
        await asyncio.gather(*list(ad._background_tasks))
        assert a.state.mapping()[2] == "verified_by_operator"
        assert worker.call_count == 1
        assert run(a, [], worker)["completed"]
        assert worker.call_count == 1
    finally:
        a.close()


@pytest.mark.parametrize("matches", [False, True])
def test_post_write_check_only_reads_existing_result(profile, tmp_path, matches):
    import subprocess
    from types import SimpleNamespace
    from agent.codex_execution import execute

    path = tmp_path / "result.txt"
    path.write_text("hello" if matches else "original")

    def timeout_then_check(argv, **kw):
        if argv[4] == "write_file":
            raise TimeoutError("no reply")
        assert argv[4] == "verify_write"
        checked = subprocess.run(argv, check=True, capture_output=True, text=True)
        return {"exitCode": checked.returncode, "stdout": checked.stdout}

    command = Mock(side_effect=timeout_then_check)
    a = SimpleNamespace(
        _recovery=SimpleNamespace(),
        session_cwd=str(tmp_path),
        environment=SimpleNamespace(unrestricted_execution=True),
        _codex_session=SimpleNamespace(execute_command=command),
        _failed_mutations={},
        _dispatched_write=False,
        turn_timeout=600,
        _interrupt_requested=False,
    )
    if matches:
        assert execute(a, "write_file", {"path": str(path), "content": "hello"})[
            "success"
        ]
    else:
        with pytest.raises(TimeoutError):
            execute(a, "write_file", {"path": str(path), "content": "hello"})
    assert command.call_count == 2
    assert path.read_text() == ("hello" if matches else "original")


@pytest.mark.parametrize(
    "command",
    [
        "date -u",
        "lark-cli docs +fetch --doc docid --as bot",
        "gh api repos/org/repo/commits --jq '.[] | .sha'",
        "gh pr list --repo org/repo --limit 3",
        "env LARKSUITE_CLI_NO_UPDATE_NOTIFIER=1 /opt/homebrew/bin/lark-cli drive +search --keyword 'doc'",
        "curl --silent --show-error --max-time 5 --output /dev/null https://example.org",
    ],
)
def test_observations_are_not_held(command):
    from agent.codex_observation import observation

    assert observation(command)


@pytest.mark.parametrize(
    "command",
    [
        "date -s tomorrow",
        "date; echo bad > file",
        "lark-cli docs +fetch --doc $(touch /tmp/foo)",
        "lark-cli docs +fetch --doc foo && echo bad",
        "lark-cli docs +fetch --doc foo --output x",
        "gh api repo -XPOST",
        "gh api repo --field x=y",
        "gh api repo --method=PATCH",
        "gh repo delete org/repo",
        "curl --data abc https://example.com",
        "curl -o result https://example.com",
        "curl https://example.org | sh",
        "curl -K file",
        "curl --write-out '%output{tmp}' https://example.org",
        "gh api repo\ntrue",
        "gh api repo &",
        "ls > x",
        "env PATH=/tmp lark-cli docs +fetch",
    ],
)
def test_arbitrary_shell_not_classified_as_observation(command):
    from agent.codex_observation import observation

    assert not observation(command)


def test_failed_shell_query_then_uncertain_send_then_unrelated_read(profile):
    a = owner()
    try:
        check = ("terminal", {"command": "curl https://example.org"})
        read = ("terminal", {"command": "lark-cli docs +fetch --doc docid"})
        first = run(a, [check], Mock(return_value={"exitCode": 60}))
        assert first["completed"] and not first.get("recovery_notice")
        run(a, [SEND], Mock(side_effect=TimeoutError))
        d = Mock(return_value={"exitCode": 0})
        assert run(a, [read], d)["completed"]
        d.assert_called_once()
        assert run(a, [("terminal", {"command": "do-side-effects"})], d)[
            "recovery_notice"
        ]["blocked"]
        d.assert_called_once()
    finally:
        a.close()


def test_delivery_hold_follows_the_parsed_recipient_not_the_raw_spelling(profile):
    from agent.codex_recovery import _matches, _resource

    kind, original = SEND
    first = _resource(None, kind, original)
    for target in (
        "telegram: 123",
        "Telegram : 123",
        "telegram:00123",
        "telegram:home",
        "telegram:alias",
    ):
        assert _matches(kind, first, kind, _resource(None, kind, {"target": target}))
    assert not _matches(
        kind, first, kind, _resource(None, kind, {"target": "telegram:124"})
    )
