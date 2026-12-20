"""Gateway lifecycle, fail-closed identity, ordering and delivery tests."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from marlow_twin import config, gateway as twin
from marlow_twin.gateway_channels import ChannelError, Incoming


def customer():
    return {
        "platform": "feishu",
        "app_id": "cli_bot",
        "tenant_key": "team",
        "bindings": {
            "owner": {"user_id": "ou_owner", "chat_id": "oc_owner"},
            "pm": {"user_id": "ou_pm", "chat_id": "oc_pm"},
        },
    }


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    return config.initialize(
        dict(
            version=1,
            owner="owner",
            project="pilot",
            model="model",
            guests=["pm"],
            gateway=customer(),
        )
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"platform": "unknown"},
        {"extra": "untrusted"},
        {"tenant_key": "*"},
        {"tenant_key": ["team"]},
        {"app_id": "other"},
        {"bindings": {}},
        {"bindings": {"pm": {"user_id": "ou_pm", "chat_id": "oc_pm"}}},
        {
            "bindings": {
                "owner": {"user_id": "ou_owner", "chat_id": "oc_owner", "extra": 1}
            }
        },
        {"bindings": {"owner": ["ou_owner", "oc_owner"]}},
        {"bindings": {"owner": {"user_id": "display-name", "chat_id": "oc_owner"}}},
        {
            "bindings": dict(
                customer()["bindings"], other={"user_id": "ou_2", "chat_id": "oc_2"}
            )
        },
        {
            "bindings": dict(
                customer()["bindings"], pm={"user_id": "ou_owner", "chat_id": "oc_pm"}
            )
        },
        {
            "bindings": dict(
                customer()["bindings"], pm={"user_id": "ou_pm", "chat_id": "oc_owner"}
            )
        },
    ],
)
def test_invalid_bindings(settings, patch):
    with pytest.raises(ChannelError):
        twin.parse_gateway(replace(settings, gateway={**settings.gateway, **patch}))


def test_telegram_binding_requires_exact_user_dm(settings):
    data = {
        "platform": "telegram",
        "bot_id": "123",
        "bindings": {"owner": {"user_id": "42", "chat_id": "42"}},
    }
    assert twin.parse_gateway(replace(settings, gateway=data)).account == "123"
    for key, val in [
        ("bot_id", 123),
        ("bot_id", "42"),
        ("bot_id", ""),
        ("bindings", {"owner": {"user_id": 42, "chat_id": 42}}),
        ("bindings", {"owner": {"user_id": "42", "chat_id": "43"}}),
    ]:
        with pytest.raises(ChannelError):
            twin.parse_gateway(replace(settings, gateway={**data, key: val}))


def test_stable_route_is_specific_to_bot_tenant_user_chat_and_project(settings):
    def owner_route(s):
        return twin.parse_gateway(s).bindings[0].route

    before = owner_route(settings)
    assert before == owner_route(config.load())
    assert "owner" not in before and "oc_" not in before
    for patch in ({"app_id": "cli_other"}, {"tenant_key": "other"}):
        assert before != owner_route(
            replace(settings, gateway={**settings.gateway, **patch})
        )
    for field, value in (("chat_id", "oc_new"), ("user_id", "ou_new")):
        data = customer()
        data["bindings"]["owner"][field] = value
        assert before != owner_route(replace(settings, gateway=data))
    assert before != owner_route(replace(settings, project="other"))


@pytest.mark.parametrize("body", ["", "   ", "x\x00", "😃" * 2049, "x" * 4097])
def test_no_silent_truncation_or_split(body):
    assert twin.delivery_text("telegram", body) != body
    assert twin.delivery_text("feishu", body) != body


@pytest.mark.parametrize(
    "body",
    [
        "HTTP://example.com",
        "https://example.com",
        "www.example.org",
        '<at user_id="all">a</at>',
        "雪" * 2667,
    ],
)
def test_feishu_unsafe_or_oversize_text_rejected(body):
    assert twin.delivery_text("feishu", body) != body


def dm(mid, name="owner", *, text="confidential lesson"):
    return Incoming("team", "ou_" + name, "oc_" + name, mid, text, int(time.time()) + 1)


class LocalRuntime:
    def __init__(self):
        self.submitted = []
        self.processed = []
        self.claimed = []
        self.finished = []
        self.preexisting = []

    def pending(self):
        return list(self.preexisting)

    def accept(self, actor, route, mid, text):
        if any(m[0:3] == (actor, route, mid) for m in self.submitted):
            return None
        self.submitted.append((actor, route, mid, text))
        return mid

    def process(self, token):
        self.processed.append(token)

    def claim(self, token):
        self.claimed.append(token)
        return "sealed reply " + token

    def finish(self, token, receipt):
        self.finished.append((token, receipt))


@pytest.fixture
def harness(settings):
    g = twin.TwinGateway(settings)
    g.runtime = LocalRuntime()
    g.channel = SimpleNamespace(send=AsyncMock(return_value="remote-id"))
    g._ready.set()
    return g


@pytest.mark.asyncio
async def test_only_bound_direct_identities_reach_runtime(harness):
    ok = dm("om_1")
    for msg in (
        replace(ok, tenant="another"),
        replace(ok, sent_at=harness._not_before - 1),
        replace(ok, user="ou_pm"),
        replace(ok, chat="oc_pm"),
        dm("om_2", "unbound"),
        dm("om_3", text="/marlow_link never-forward"),
    ):
        await harness._receive(msg)
    assert not harness.runtime.submitted
    await harness._receive(ok)
    await harness._receive(ok)
    await asyncio.gather(*harness._workers)
    assert harness.runtime.submitted == [
        ("owner", harness.config.bindings[0].route, ok.message_id, ok.text)
    ]
    assert harness.runtime.finished == [("om_1", "remote-id")]
    harness.channel.send.assert_awaited_once_with(
        "oc_owner", "sealed reply om_1", "om_1"
    )


@pytest.mark.asyncio
async def test_different_actors_progress_while_one_actor_blocks(harness):
    processing = threading.Event()
    release = threading.Event()
    rt = harness.runtime

    def process(token):
        rt.processed.append(token)
        if token == "first":
            processing.set()
            if not release.wait(3):
                raise AssertionError("second actor blocked")
        elif token == "independent":
            release.set()

    rt.process = process
    await harness._receive(dm("first"))
    assert await asyncio.to_thread(processing.wait, 2)
    await harness._receive(dm("second"))
    await harness._receive(dm("independent", "pm"))
    await asyncio.gather(*harness._workers)
    assert rt.processed == ["first", "independent", "second"]
    assert len(rt.finished) == 3
    harness.channel.send.assert_any_await(
        "oc_pm", "sealed reply independent", "independent"
    )
    assert not harness._lanes


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["before", "process", "claim"])
async def test_credential_or_route_changes_disable_delivery(harness, point):
    def change():
        (harness.settings.home / "twin.json").unlink()

    if point == "before":
        change()
        with pytest.raises(ChannelError):
            await harness._receive(dm("input"))
        assert not harness.runtime.submitted
    else:
        previous = getattr(harness.runtime, point)

        def on_change(token):
            change()
            return previous(token)

        setattr(harness.runtime, point, on_change)
        await harness._receive(dm("input"))
        await asyncio.gather(*harness._workers)
    assert harness._draining
    assert harness.runtime.finished == ([("input", None)] if point == "claim" else [])
    harness.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_send_has_only_one_attempt_and_no_raw_exception(
    harness, caplog
):
    harness.channel.send.side_effect = TimeoutError("secret sdk url")
    await harness._receive(dm("uncertain"))
    await asyncio.gather(*harness._workers)
    assert harness.runtime.finished == [("uncertain", None)]
    assert "secret sdk url" not in caplog.text
    assert "confidential lesson" not in caplog.text
    assert "unconfirmed" in caplog.text
    harness.channel.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalidated_claim_never_sent(harness):
    harness.runtime.claim = lambda _: None
    await harness._receive(dm("stale"))
    await asyncio.gather(*harness._workers)
    assert not harness.runtime.finished
    harness.channel.send.assert_not_awaited()


def bind_fake_transport(monkeypatch, listen, send=None):
    channel = SimpleNamespace(
        listen=listen, account="cli_bot", send=send or AsyncMock(return_value="receipt")
    )

    @asynccontextmanager
    async def connected(platform, account=None):
        assert platform == "feishu"
        yield channel

    monkeypatch.setattr(twin, "connect", connected)
    return channel


@pytest.mark.asyncio
async def test_restart_only_recovers_matching_pending_addresses(settings, monkeypatch):
    g = twin.TwinGateway(settings)
    rt = LocalRuntime()
    old = g.config.bindings[0].route
    rt.preexisting = [
        ("wrong-reader", "pm", old),
        ("moved", "owner", "another-route"),
        ("safe", "owner", old),
    ]
    monkeypatch.setitem(
        sys.modules, "marlow_twin.runtime", SimpleNamespace(Runtime=lambda s: rt)
    )

    async def listen(receive, ready, *, identify):
        assert not identify
        ready()
        await receive(dm("followup"))
        await asyncio.gather(*g._workers)
        await g.stop()
        await asyncio.Event().wait()

    channel = bind_fake_transport(monkeypatch, listen)
    assert await asyncio.wait_for(g.serve(), 4)
    assert rt.processed == ["safe", "followup"]
    assert rt.finished == [("safe", "receipt"), ("followup", "receipt")]
    assert channel.send.await_count == 2


@pytest.mark.asyncio
async def test_discovery_uses_fresh_private_challenge_and_writes_no_grant(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))

    async def listen(receive, ready, *, identify):
        assert identify
        ready()
        prompt = capsys.readouterr().err.splitlines()[-1]
        assert prompt.startswith("/marlow_link ") and len(prompt.split()[1]) >= 16
        await receive(dm("other"))
        await receive(dm("match", "pm", text=prompt))
        await receive(dm("late", text=prompt))
        await asyncio.Event().wait()

    channel = bind_fake_transport(monkeypatch, listen)
    assert await twin.discover("feishu", timeout=3) == {
        "platform": "feishu",
        "app_id": "cli_bot",
        "tenant_key": "team",
        "binding": {"user_id": "ou_pm", "chat_id": "oc_pm"},
    }
    channel.send.assert_not_awaited()
    assert not (tmp_path / "twin.json").exists()
    assert not (tmp_path / "twin").exists()


@pytest.mark.asyncio
async def test_failed_discovery_never_exposes_provider_secret(monkeypatch, caplog):
    async def listen(*args, **kwargs):
        raise RuntimeError("secret bot credential")

    bind_fake_transport(monkeypatch, listen)
    with pytest.raises(ValueError) as exc:
        await twin.discover("feishu")
    assert "secret bot credential" not in str(exc.value) + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [None, "{", "{}", "local", "permissions", "missing"]
)
async def test_explicit_invalid_profile_cannot_start_legacy_or_replace_existing(
    settings, monkeypatch, payload
):
    from gateway import run, status

    path = settings.home / "twin.json"
    if payload is None:
        path.unlink()
        path.symlink_to("missing")
    elif payload == "missing":
        assert (settings.home / "twin").is_dir()
        path.unlink()
    elif payload == "local":
        data = json.loads(path.read_text())
        data.pop("gateway")
        path.write_text(json.dumps(data))
    elif payload == "permissions":
        path.chmod(0o644)
    else:
        path.write_text(payload)
    legacy = Mock(side_effect=AssertionError)
    check_existing = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run, "GatewayRunner", legacy)
    monkeypatch.setattr(status, "get_running_pid", check_existing)
    assert not await run.start_gateway(replace=True, verbosity=None)
    legacy.assert_not_called()
    check_existing.assert_not_called()


@pytest.mark.asyncio
async def test_profile_changed_while_waiting_for_lock_never_touches_inbox(
    settings, monkeypatch
):
    g = twin.TwinGateway(settings)
    changed = settings.home / "twin.json"
    changed.write_bytes(changed.read_bytes() + b"\n")
    connect = Mock(side_effect=AssertionError)
    monkeypatch.setattr(twin, "connect", connect)
    assert not await g.serve()
    assert not settings.database.exists()
    connect.assert_not_called()


@pytest.mark.asyncio
async def test_twin_initialized_during_startup_blocks_legacy_runner(
    settings, monkeypatch
):
    from gateway import run, status

    runner = Mock()
    runner.start = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(run, "_marlow_home", settings.home)
    monkeypatch.setattr(run, "GatewayRunner", Mock(return_value=runner))
    monkeypatch.setattr(run, "is_twin_profile", Mock(side_effect=[False, True]))
    with monkeypatch.context() as local:
        local.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
        local.setattr(logging.getLogger(), "level", logging.WARNING)
        assert not await run.start_gateway(verbosity=None)
    assert not status.is_gateway_runtime_lock_active()
    assert not (settings.home / "gateway.pid").exists()
    runner.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_gateway_startup_excludes_legacy_agent_and_tools(
    settings, monkeypatch
):
    from gateway import run, status

    monitor = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run, "_marlow_home", settings.home)
    monkeypatch.setattr(run, "GatewayRunner", monitor)
    monkeypatch.setattr(run, "_start_cron_ticker", monitor)
    monkeypatch.setitem(
        sys.modules, "tools.mcp_tool", SimpleNamespace(discover_mcp_tools=monitor)
    )

    async def stub_serve(g):
        assert status.is_gateway_runtime_lock_active()
        assert g.settings == settings
        return True

    monkeypatch.setattr(twin.TwinGateway, "serve", stub_serve)
    with monkeypatch.context() as local:
        # Exercise the real PID and process lock; don't install process signals.
        local.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
        local.setattr(logging.getLogger(), "level", logging.WARNING)
        assert await run.start_gateway(verbosity=None)
    assert not status.is_gateway_runtime_lock_active()
    assert not (settings.home / "gateway.pid").exists()
    monitor.assert_not_called()


@pytest.mark.asyncio
async def test_burst_refills_in_order_and_holds_only_bounded_tokens(harness):
    # Exercise a burst larger than two in-memory windows. The rest stays
    # recoverable in the accepted inbox instead of restarting unrelated DMs.
    binding = harness.config.bindings[0]
    tokens = [str(i) for i in range(140)]
    rt = harness.runtime
    rt.pending = lambda: [
        (t, binding.principal, binding.route) for t in tokens if t not in rt.processed
    ]
    for token in tokens:
        harness._enqueue(binding, token)
    assert len(harness._lanes[binding]) <= 64
    await asyncio.gather(*harness._workers)
    assert rt.processed == tokens and [row[0] for row in rt.finished] == tokens
    assert not harness._overflow


@pytest.mark.asyncio
async def test_contradictory_duplicate_is_dropped_without_retry(harness):
    from marlow_twin.memory import MemoryConflict

    harness.runtime.accept = Mock(side_effect=MemoryConflict())
    await harness._receive(dm("om_replay"))
    harness.channel.send.assert_not_awaited()
    assert not harness._draining and not harness._workers


def test_mac_token_lock_survives_short_profile_argv_but_not_pid_reuse(
    tmp_path, monkeypatch
):
    import psutil
    from gateway import status

    start_time = 1700000000.123456
    monkeypatch.setattr(
        status, "sys", SimpleNamespace(platform="darwin", argv=["marlow", "gateway"])
    )
    monkeypatch.setattr(
        psutil, "Process", lambda pid: SimpleNamespace(create_time=lambda: start_time)
    )
    monkeypatch.setattr(status, "_pid_exists", lambda pid: True)
    monkeypatch.setattr(status, "_get_process_start_time", lambda pid: None)
    monkeypatch.setattr(
        status, "_read_process_cmdline", lambda pid: "marlow -p review twin identify"
    )
    monkeypatch.setattr(status, "_get_lock_dir", lambda: tmp_path)
    args = ("feishu-app-id", "cli_trial")
    lock = status._get_scope_lock_path(*args)
    meta = {"platform": "feishu", "twin": True}
    # Pre-upgrade lock has a PID but no start time.
    lock.write_text(json.dumps({"pid": 1122334455, "start_time": None}))
    assert not status.acquire_scoped_lock(*args, metadata=meta)[0]
    monkeypatch.setattr(status, "_pid_exists", lambda pid: False)
    assert status.acquire_scoped_lock(*args, metadata=meta)[0]
    monkeypatch.setattr(status, "_pid_exists", lambda pid: True)
    current = json.loads(lock.read_text())
    assert current["twin_start_us"] == round(start_time * 1_000_000)
    current["pid"] = 1122334455
    lock.write_text(json.dumps(current))
    # The other process may be the classic gateway without twin metadata.
    assert not status.acquire_scoped_lock(*args)[0]
    with monkeypatch.context() as denied:
        denied.setattr(psutil, "Process", Mock(side_effect=psutil.AccessDenied()))
        assert not status.acquire_scoped_lock(*args, metadata=meta)[0]
    start_time += 1
    assert status.acquire_scoped_lock(*args, metadata=meta)[0]
    status.release_scoped_lock(*args)
    assert not lock.exists()


@pytest.mark.asyncio
async def test_owner_can_revoke_with_all_guest_workers_busy(harness):
    # The owner never queues behind guests waiting for an inference slot.
    harness._guest_slots = asyncio.Semaphore(1)
    entered, release = threading.Event(), threading.Event()

    def process(token):
        if token == "guest":
            entered.set()
            release.wait(3)
        harness.runtime.processed.append(token)

    harness.runtime.process = process
    await harness._receive(dm("guest", "pm"))
    assert await asyncio.to_thread(entered.wait, 2)
    try:
        await harness._receive(dm("withdraw"))
        async with asyncio.timeout(2):
            while not harness.runtime.finished:
                await asyncio.sleep(0.01)
        assert harness.runtime.finished == [("withdraw", "remote-id")]
    finally:
        release.set()
        await asyncio.gather(*harness._workers)
