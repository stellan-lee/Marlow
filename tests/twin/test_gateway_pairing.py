"""Local human confirmation must precede any new route or reader grant."""

import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from marlow_twin import config, pairing


class LocalTerminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def profile(tmp_path):
    return config.initialize(
        {
            "version": 1,
            "owner": "me",
            "project": "pilot",
            "model": "model",
            "guests": ["old"],
            "history_to_model": False,
            "timezone": "Asia/Shanghai",
        },
        tmp_path,
    )


def operator(
    monkeypatch, decision="绑定 me\n", *, member="me", platform="feishu", **account
):
    info = dict(
        platform="feishu",
        app_id="cli_trial",
        tenant_key="team",
        binding=dict(user_id="ou_" + member, chat_id="oc_" + member),
    )
    if platform == "telegram":
        info = dict(
            platform="telegram",
            bot_id="123",
            binding=dict(user_id="456", chat_id="456"),
        )
    terminal = SimpleNamespace(stdin=LocalTerminal(decision), stderr=LocalTerminal())
    monkeypatch.setattr(pairing, "sys", terminal)
    monkeypatch.setattr(
        pairing, "discover", AsyncMock(return_value={**info, **account})
    )
    return terminal


@pytest.mark.asyncio
async def test_enroll_operator_then_colleagues_no_rebinding(profile, monkeypatch):
    terminal = operator(monkeypatch)
    await pairing.pair(profile, "feishu", "me")
    assert "私人记忆" in terminal.stderr.getvalue()
    first = config.load(profile.home)
    assert first.owner == "me" and first.guests == ("old",)
    operator(monkeypatch, "绑定 old\n", member="old")
    await pairing.pair(first, "feishu", "old")
    second = config.load(profile.home)
    assert second.identity("old") != first.identity("old")
    terminal = operator(monkeypatch, "绑定 reader\n", member="reader")
    await pairing.pair(second, "feishu", "reader")
    assert "先前的分享" in terminal.stderr.getvalue()
    third = config.load(profile.home)
    assert third.identity("old") == second.identity("old")
    assert (
        third.model == profile.model
        and third.timezone == profile.timezone
        and not third.history_to_model
    )
    assert set(third.gateway["bindings"]) == {"me", "old", "reader"}
    assert third.guests == ("old", "reader")
    assert (profile.home / "twin.json").stat().st_mode & 0o777 == 0o600
    assert not profile.database.exists()
    for name in ("me", "old", "reader"):
        operator(monkeypatch, "绑定 " + name + "\n", member="other")
        with pytest.raises(ValueError):
            await pairing.pair(third, "feishu", name)
        pairing.discover.assert_not_called()
    assert third.current()


@pytest.mark.asyncio
async def test_telegram_owner(profile, monkeypatch):
    terminal = operator(monkeypatch, platform="telegram")
    await pairing.pair(profile, "telegram", "me")
    assert "456" in terminal.stderr.getvalue()
    assert config.load(profile.home).gateway["bot_id"] == "123"


@pytest.mark.asyncio
async def test_non_interactive_and_unknown_role_cannot_issue_challenges(
    profile, monkeypatch
):
    t = operator(monkeypatch)
    t.stdin = io.StringIO("绑定 me\n")
    with pytest.raises(ValueError):
        await pairing.pair(profile, "feishu", "me")
    pairing.discover.assert_not_called()
    operator(monkeypatch, "绑定 old\n", member="old")
    with pytest.raises(ValueError, match="先绑定本人"):
        await pairing.pair(profile, "feishu", "old")
    pairing.discover.assert_not_called()
    assert profile.current()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision", ["", "y\n", "yes\n", "确认\n", "绑定 other\n", "取消\n"]
)
async def test_specific_confirmation_is_required(profile, monkeypatch, decision):
    operator(monkeypatch, decision)
    with pytest.raises(ValueError):
        await pairing.pair(profile, "feishu", "me")
    assert profile.current()


@pytest.mark.asyncio
async def test_expired_confirmation(profile, monkeypatch):
    operator(monkeypatch)
    monkeypatch.setattr(
        pairing, "time", SimpleNamespace(monotonic=Mock(side_effect=[12, 132]))
    )
    with pytest.raises(ValueError, match="确认超时"):
        await pairing.pair(profile, "feishu", "me")
    assert profile.current()


@pytest.mark.asyncio
async def test_readers_must_be_unique_and_match_tenant_and_bot(profile, monkeypatch):
    operator(monkeypatch)
    await pairing.pair(profile, "feishu", "me")
    current = config.load(profile.home)
    operator(monkeypatch, "绑定 BAD ALIAS\n")
    with pytest.raises(ValueError):
        await pairing.pair(current, "feishu", "BAD ALIAS")
    pairing.discover.assert_not_called()
    for fields in (
        {"tenant_key": "other"},
        {"app_id": "cli_other"},
        {},
        {"binding": {"user_id": "ou_other", "chat_id": "oc_me"}},
    ):
        operator(monkeypatch, "绑定 old\n", **fields)
        with pytest.raises(ValueError):
            await pairing.pair(current, "feishu", "old")
        assert current.current()
    operator(monkeypatch, "绑定 old\n", platform="telegram")
    with pytest.raises(ValueError):
        await pairing.pair(current, "telegram", "old")
    pairing.discover.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_change_has_priority_over_old_pair_request(
    profile, monkeypatch
):
    terminal = operator(monkeypatch)
    path = profile.home / "twin.json"

    def edit(*_):
        data = json.loads(path.read_text())
        data["timezone"] = "UTC"
        path.write_text(json.dumps(data))
        return "绑定 me"

    terminal.stdin.readline = edit
    with pytest.raises(ValueError, match="档案有变化"):
        await pairing.pair(profile, "feishu", "me")
    assert (
        config.load(profile.home).timezone == "UTC"
        and not config.load(profile.home).gateway
    )
    assert not list(profile.home.glob(".pair-*"))


@pytest.mark.asyncio
async def test_failed_replace_preserves_profile(profile, monkeypatch):
    operator(monkeypatch)
    monkeypatch.setattr(pairing.os, "replace", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        await pairing.pair(profile, "feishu", "me")
    assert profile.current() and not list(profile.home.glob(".pair-*"))
