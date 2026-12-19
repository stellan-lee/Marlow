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
