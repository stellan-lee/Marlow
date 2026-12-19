"""Exercise legacy profile workflows with synthetic, profile-private Twin state."""

import importlib.util
import json
import tarfile
from pathlib import Path

import pytest

from agent.codex_environment import CodexConfigurationError, CodexEnvironment
from agent.codex_file_scope import file_scope, permits_delivery
from marlow_cli import profiles
from marlow_cli.profile_distribution import install_distribution, update_distribution
from marlow_twin.config import is_twin_profile


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".marlow"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("MARLOW_HOME", str(root))
    monkeypatch.setattr(profiles, "_maybe_register_gateway_service", lambda _: None)
    return root


def _populate(root, marker="private", feed="upstream/source.sqlite"):
    root.mkdir(parents=True, exist_ok=True)
    entries = [
        "twin.json",
        "twin/memory.sqlite3",
        "twin/memory.sqlite3-wal",
        "twin-feishu/index.sqlite3",
        ".twin-abcd1234",
        ".pair-abcd1234",
        ".env",
        "auth.json",
        feed,
        feed + "-wal",
        feed + "-shm",
        feed + "-journal",
    ]
    for name in entries:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(marker)
        path.chmod(0o600)
    (root / "twin-index.json").write_text(
        json.dumps({"path": feed, "format": "sqlite"})
    )
    (root / "twin-index.json").chmod(0o600)
    (root / "skills/twin").mkdir(exist_ok=True, parents=True)
    (root / "skills/twin/SKILL.md").write_text("public")
    (root / "config.yaml").write_text("model: standard\n")


@pytest.mark.parametrize("name", ["default", "review"])
@pytest.mark.parametrize("mode", ["config", "all", "export"])
def test_portable_copy_is_a_separate_unbound_profile(home, name, mode):
    source = profiles.get_profile_dir(name)
    _populate(source)
    for alias, entry in [
        ("bound", "twin.json"),
        ("key", ".env"),
        ("db", "twin/memory.sqlite3"),
        ("raw", "upstream/source.sqlite"),
    ]:
        (source / "skills" / alias).symlink_to(source / entry)
    (source / "skills/hardlink").hardlink_to(source / "twin-feishu/index.sqlite3")
    if mode == "export":
        archive = profiles.export_profile(name, str(home.parent / "portable"))
        assert archive.stat().st_mode & 0o077 == 0
        clone = profiles.import_profile(str(archive), name="separate")
    else:
        clone = profiles.create_profile(
            "separate",
            clone_from=name,
            clone_config=mode == "config",
            clone_all=mode == "all",
            no_alias=True,
        )
    assert not is_twin_profile(clone)
    assert not (clone / "twin-feishu").exists()
    assert not (clone / "twin-index.json").exists()
    assert (clone / "skills/twin/SKILL.md").read_text() == "public"
    assert (clone / "config.yaml").read_text() == "model: standard\n"
    copied = [f for f in clone.rglob("*") if f.is_file()]
    assert all(b"private" not in f.read_bytes() for f in copied)
    assert (source / "twin/memory.sqlite3").read_text() == "private"
    assert (source / ".env").read_text() == "private"


def test_ordinary_profile_keeps_legacy_clone_and_operator_backups(home):
    (home / ".env").write_text("LOCAL_KEY=original\n")
    (home / "workspace/twin").mkdir(parents=True)
    (home / "workspace/twin/twin.json").write_text("non-runtime project")
    backup = home / "memory-migration/backups/state.db"
    backup.parent.mkdir(parents=True)
    backup.write_text("private operator backup")
    backup.chmod(0o600)
    clone = profiles.create_profile("duplicate", clone_all=True, no_alias=True)
    assert (clone / ".env").read_text() == "LOCAL_KEY=original\n"
    archive = profiles.export_profile("default", str(home.parent / "portable"))
    restored = profiles.import_profile(str(archive), name="restored")
    assert (restored / "workspace/twin/twin.json").read_text() == "non-runtime project"
    assert not (restored / "memory-migration").exists()
    assert backup.read_text() == "private operator backup"
    assert backup.stat().st_mode & 0o077 == 0


def test_old_archive_cannot_reactivate_twin_grants(home):
    stale = home.parent / "stale"
    _populate(stale)
    archive = home.parent / "old.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        stream.add(stale, arcname="stale")
    with pytest.raises(ValueError, match="Twin"):
        profiles.import_profile(str(archive), name="review")
    assert not (home / "profiles/review").exists()
    assert (stale / "twin.json").read_text() == "private"


def test_distribution_cannot_introduce_or_replace_twin(home):
    staged = home.parent / "package"
    _populate(staged, marker="distributed")
    (staged / "distribution.yaml").write_text("name: review\n")
    target = install_distribution(str(staged)).target_dir
    assert not is_twin_profile(target)
    assert (target / "skills/twin/SKILL.md").read_text() == "public"
    assert not (target / "upstream/source.sqlite").exists()
    _populate(target, feed="imports/feed.sqlite")
    (staged / "imports").mkdir()
    (staged / "imports/feed.sqlite").write_text("replacement")
    update_distribution("review", force_config=True)
    assert (target / "twin.json").read_text() == "private"
    assert (target / "twin/memory.sqlite3").read_text() == "private"
    assert (target / "twin-feishu/index.sqlite3").read_text() == "private"
    assert (target / "imports/feed.sqlite").read_text() == "private"
    assert (
        json.loads((target / "twin-index.json").read_text())["path"]
        == "imports/feed.sqlite"
    )


def test_active_profile_rename_cannot_orphan_the_private_feed(home, monkeypatch):
    source = profiles.get_profile_dir("review")
    _populate(source, feed="feishu.jsonl")
    config = source / "twin-index.json"
    config.write_text(
        json.dumps({"path": str(source / "feishu.jsonl"), "format": "jsonl"})
    )
    profiles.set_active_profile("review")
    monkeypatch.setattr(profiles, "check_alias_collision", lambda _: "skip")
    with pytest.raises(ValueError, match="relative"):
        profiles.rename_profile("review", "renamed")
    assert profiles.get_active_profile() == "review"
    assert (source / "feishu.jsonl").read_text() == "private"
    config.write_text(json.dumps({"path": "feishu.jsonl", "format": "jsonl"}))
    renamed = profiles.rename_profile("review", "renamed")
    assert profiles.get_active_profile() == "renamed"
    assert (renamed / "twin/memory.sqlite3").read_text() == "private"
    archive = profiles.export_profile("renamed", str(home.parent / "fresh"))
    with tarfile.open(archive, "r:gz") as tar:
        assert "renamed/feishu.jsonl" not in tar.getnames()


def test_sibling_profile_links_do_not_bypass_portable_export(home):
    source = profiles.get_profile_dir("review")
    _populate(source)
    workspace = home / "workspace"
    workspace.mkdir()
    (workspace / "document").symlink_to(source / "twin.json")
    (workspace / "source").symlink_to(source / "upstream/source.sqlite")
    (workspace / "independent").write_text("public")
    (workspace / "alias").hardlink_to(workspace / "independent")
    archive = profiles.export_profile("default", str(home.parent / "portable"))
    with tarfile.open(archive, "r:gz") as tar:
        assert "default/workspace/document" not in tar.getnames()
        assert "default/workspace/source" not in tar.getnames()
        assert "default/workspace/independent" in tar.getnames()
        assert "default/workspace/alias" in tar.getnames()


@pytest.mark.parametrize("name", ["default", "review"])
def test_cleanup_and_delivery_exclude_state_but_allow_nested_project_names(home, name):
    module = (
        Path(__file__).resolve().parents[2] / "plugins/disk-cleanup/disk_cleanup.py"
    )
    spec = importlib.util.spec_from_file_location("disk_cleanup_twin_test", module)
    cleanup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cleanup)
    profile = profiles.get_profile_dir(name)
    _populate(profile)
    with file_scope([home]):
        for rel in [
            "twin.json",
            "twin/memory.sqlite3",
            "twin-index.json",
            "twin-feishu/index.sqlite3",
            ".pair-abcd1234",
            "upstream/source.sqlite",
        ]:
            assert permits_delivery(profile / rel) is False
            assert cleanup.is_safe_path(profile / rel) is False
        assert cleanup.is_safe_path(profile / "upstream") is False
        assert cleanup.is_safe_path(profile / "skills/twin/SKILL.md") is True
        assert permits_delivery(profile / "skills/twin/SKILL.md") is True


@pytest.mark.parametrize("project", ["twin", "twin-feishu", "upstream"])
def test_work_profile_cannot_mount_default_twin_state(home, project):
    _populate(home)
    with pytest.raises(CodexConfigurationError, match="another profile"):
        CodexEnvironment.build(
            home / "profiles/work",
            parent={},
            settings={"projects": [{"path": str(home / project)}]},
        )
