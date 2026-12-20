"""Offline installer tests. The test archives contain only synthetic metadata."""

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import twin_install as bootstrap

pytestmark = pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="POSIX installer"
)


@pytest.fixture
def options(tmp_path, monkeypatch):
    wheel = tmp_path / "local-testing.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(
            "test.dist-info/METADATA", "Name: marlow-memory-engine\nVersion: 0.3.0\n"
        )
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: "/mock/uv")
    return argparse.Namespace(
        env_dir=tmp_path / "new env",
        platform="feishu",
        engine_wheel=wheel,
        sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
        offline=True,
    )


@pytest.mark.parametrize(
    "platform,extra", [(None, None), ("feishu", "feishu"), ("telegram", "messaging")]
)
def test_build_isolated_and_private_wheel_never_resolved(
    options, monkeypatch, platform, extra
):
    options.platform = platform
    for key in (
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "MARLOW_HOME",
        "UV_SYSTEM_PYTHON",
        "UV_PROJECT_ENVIRONMENT",
        "UV_TARGET",
        "FEISHU_APP_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "MARLOW_TWIN_API_KEY",
    ):
        monkeypatch.setenv(key, "must-not-be-inherited")
    steps = []

    def run(argv, *, cwd, env, check, **kwargs):
        assert check and "must-not-be-inherited" not in env.values()
        assert cwd.is_dir()
        if "sync" in argv:
            assert (cwd / "uv.lock").is_file()
            assert (cwd / "marlow_twin" / "memory.py").is_file()
            assert cwd != bootstrap.ROOT
            assert {"--locked", "--offline", "--no-editable"} <= set(argv)
            assert ("--extra" in argv) is bool(extra)
            if extra:
                assert argv[argv.index("--extra") + 1] == extra
            assert env["UV_PROJECT_ENVIRONMENT"] == str(options.env_dir)
        elif "install" in argv:
            assert {"--no-index", "--offline", "--no-deps", "--no-cache"} <= set(argv)
            assert Path(argv[-1]).read_bytes() == options.engine_wheel.read_bytes()
            assert options.env_dir / "bin" / "python" in argv
        elif argv[0] != "/mock/uv":
            assert Path(env["MARLOW_HOME"]).is_relative_to(cwd)
            assert "MARLOW_TWIN_API_KEY" not in env
            assert "gateway" not in argv
        steps.append(argv)

    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    assert bootstrap.install(options) == options.env_dir / "bin" / "marlow"
    assert all(
        any(subcommand in step for step in steps)
        for subcommand in ("sync", "install", "check", "doctor", "ask")
    )
    assert options.env_dir.stat().st_mode & 0o077 == 0


def test_bad_checksum_fails_before_updating_anything(options, monkeypatch):
    options.sha256 = "0" * 64
    monkeypatch.setattr(
        bootstrap.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("unexpected uv invocation"),
    )
    with pytest.raises(ValueError, match="SHA-256"):
        bootstrap.install(options)
    assert not options.env_dir.exists()


def test_wrong_distribution_rejected(options):
    with ZipFile(options.engine_wheel, "w") as archive:
        archive.writestr("test.dist-info/METADATA", "Name: other\nVersion: 0.3.0\n")
    options.sha256 = None
    with pytest.raises(ValueError, match="0.3.0"):
        bootstrap.install(options)
    assert not options.env_dir.exists()


def test_existing_environment_preserved(options):
    options.env_dir.mkdir()
    marker = options.env_dir / "keep"
    marker.touch()
    with pytest.raises(ValueError, match="目录已存在"):
        bootstrap.install(options)
    assert marker.exists()


def test_existing_symlink_preserved(options):
    target = options.env_dir.parent / "does-not-exist"
    options.env_dir.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="目录已存在"):
        bootstrap.install(options)
    assert options.env_dir.is_symlink() and not target.exists()


def test_build_failure_releases_only_the_new_environment(options, monkeypatch):
    def fail(argv, **kwargs):
        (options.env_dir / "partial").touch()
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(bootstrap.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        bootstrap.install(options)
    assert not options.env_dir.exists()
    assert options.engine_wheel.is_file()


def test_swapped_target_never_cleaned_on_failure(options, monkeypatch):
    def fail(argv, **kwargs):
        options.env_dir.rename(options.env_dir.with_name("old"))
        options.env_dir.mkdir()
        (options.env_dir / "unrelated").touch()
        raise KeyboardInterrupt

    monkeypatch.setattr(bootstrap.subprocess, "run", fail)
    with pytest.raises(KeyboardInterrupt):
        bootstrap.install(options)
    assert (options.env_dir / "unrelated").exists()
