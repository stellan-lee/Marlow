"""Onboarding and profile-specific recovery instructions, offline."""

import os
import pytest

from marlow_twin.config import initialize, load

DATA = dict(version=1, project="pilot", owner="me", guests=["colleague"], model="local")


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX modes")
def test_named_profile_has_private_root_and_owned_env(tmp_path):
    home = tmp_path / "profiles" / "review"
    home.mkdir(parents=True)
    home.chmod(0o755)
    settings = initialize(DATA, home)
    assert home.stat().st_mode & 0o777 == 0o700
    assert settings.command == "marlow -p review twin"
    env = home / ".env"
    env.write_text("MARLOW_TWIN_API_KEY=never-log-this")
    env.chmod(0o644)
    with pytest.raises(PermissionError, match="0600"):
        load(home)
    env.chmod(0o600)
    assert load(home).current()
    env.rename(home / "external")
    env.symlink_to("external")
    with pytest.raises(PermissionError, match="0600"):
        load(home)


def test_custom_home_is_not_renamed_or_repermissioned(tmp_path):
    home = tmp_path / "custom"
    home.mkdir()
    before = home.stat().st_mode
    assert initialize(DATA, home).command == "marlow twin"
    assert home.stat().st_mode == before


def test_recover_hint_retains_profile_and_preview_identity(tmp_path):
    pytest.importorskip("marlow_memory")
    from marlow_twin.runtime import Runtime

    rt = Runtime(initialize(DATA, tmp_path / "profiles" / "trial"))
    rt.accept("colleague", "local", "identity", "help")
    with pytest.raises(
        ValueError, match="marlow -p trial twin recover --as-guest colleague"
    ):
        rt.local("帮助", principal="colleague")


def test_offline_never_opens_the_network_even_with_ambient_key(tmp_path, monkeypatch):
    pytest.importorskip("marlow_memory")
    from marlow_twin import runtime

    monkeypatch.setenv("MARLOW_TWIN_API_KEY", "do-not-use")
    monkeypatch.setattr(
        runtime, "Responses", lambda *_: pytest.fail("Should never instantiate")
    )
    rt = runtime.Runtime(initialize(dict(DATA, model="offline"), tmp_path))
    assert "离线模式" in rt.local("教我 如果看不到数据，请核对设备，因为可能没有连接")
    assert "离线模式" in rt.local("如何判断")
    assert "确认 " in rt.local("教我 无数据 | 核对设备 | 可能没有连接")


def test_template_is_private_and_never_opens_an_existing_key(tmp_path, capsys):
    from scripts import twin_console

    twin_console.coordinates(tmp_path)
    path = tmp_path / ".env"
    assert not (path.stat().st_mode & 0o077)
    assert all(x.startswith("#") for x in path.read_text().splitlines())
    data = "MARLOW_TWIN_API_KEY=no-echo"
    path.write_text(data)
    twin_console.coordinates(tmp_path)
    assert path.read_text() == data and "no-echo" not in capsys.readouterr().out


def test_operator_menu_never_overwrites_work_profiles(tmp_path, monkeypatch):
    from scripts import twin_console as ui

    root = tmp_path / "work"
    root.mkdir()
    choices = iter(["default", "work", "/"])
    monkeypatch.setattr(ui.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(ui.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(ui, "get_profile_dir", lambda name: root)
    monkeypatch.setattr(ui, "prompt", lambda *_: next(choices))
    monkeypatch.setattr(ui, "cli", lambda *_: pytest.fail("Do not run a work profile"))
    ui.console()
    assert not list(root.iterdir())


def test_operator_menu_runs_gateway_only_when_explicitly_requested(
    tmp_path, monkeypatch
):
    from scripts import twin_console as ui

    root = tmp_path / "profiles" / "review"
    initialize(DATA, root)
    choices = iter(["review", "5", "no", "2", "1", "5", "run", "0"])
    calls = []
    monkeypatch.setattr(ui.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(ui.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(ui, "get_profile_dir", lambda name: root)
    monkeypatch.setattr(ui, "prompt", lambda *_: next(choices))
    monkeypatch.setattr(ui, "cli", lambda *args: calls.append(args))
    ui.console()
    assert calls == [
        ("-p", "review", "twin", "doctor"),
        ("-p", "review", "twin", "chat"),
        ("-p", "review", "gateway", "run"),
    ]
