"""Safely import a real, private single-project engine. No account data."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from marlow_twin import memory_import
from marlow_twin.memory import Memory, MemoryConflict
from marlow_twin.memory_import import import_database

mme = pytest.importorskip("marlow_memory")


@pytest.fixture
def paths(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir(mode=0o700)
    new.mkdir(mode=0o700)
    return old / "old.db", new / "memory.sqlite3"


def _write(engine):
    engine.observe(
        "src",
        "earlier",
        "owner",
        "The package count is unverified.",
        kind="feedback",
        project="pilot",
        audience=["viewer"],
    )
    rule = mme.Rule(
        "v3-lesson",
        "review",
        {"count": "unknown"},
        "need_evidence",
        "Verify against the original document",
        "A copy could be out of date",
        project="pilot",
    )
    engine.learn(
        "src",
        rule=rule,
        expected_generation=engine.generation,
        tests={
            "include": {
                "task": "review",
                "project": "pilot",
                "context": {"count": "unknown"},
                "expected": "need_evidence",
            },
            "exclude": {
                "task": "review",
                "project": "pilot",
                "context": {"count": "verified"},
                "expected": "skip",
            },
        },
    )
    engine.member("viewer")
    engine.publish(
        "v3-lesson",
        1,
        summary="Check the source.",
        audience=["viewer"],
        expires=engine.now() + 3600,
        project="pilot",
        purpose="review",
        expected_generation=engine.generation,
    )


def _files(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _check(source, target):
    prior = _files(source.parent)
    assert import_database(source, target, "owner", "pilot") == {
        "events": 1,
        "lessons": 1,
        "releases_removed": 1,
    }
    assert _files(source.parent) == prior
    assert list(target.parent.iterdir()) == [target]
    if os.name != "nt":
        assert target.stat().st_mode & 0o077 == 0
    with Memory(target, "owner", "pilot") as mem:
        assert mem.search("package")[0]["session"] == "earlier"
        assert mem.cards()[0].text == "Verify against the original document"
        assert not mem.cards(guest="viewer")
        assert not mem.db.execute("SELECT * FROM releases").fetchall()


def test_committed_wal_is_kept_without_touching_source_or_sidecars(paths):
    source, target = paths
    with mme.Engine(source, "owner") as engine:
        _write(engine)
        assert Path(str(source) + "-wal").stat().st_size > 0
        _check(source, target)
        still_visible = engine.advise(
            "viewer", "review", {"count": "unknown"}, purpose="review", project="pilot"
        )
        assert still_visible["advice"]


def test_closed_database_does_not_acquire_sidecars(paths):
    source, target = paths
    with mme.Engine(source, "owner") as engine:
        _write(engine)
    assert list(source.parent.iterdir()) == [source]
    _check(source, target)


@pytest.mark.parametrize("part", ["", "-wal", "-shm", "-journal"])
def test_never_clobber_a_preexisting_target_or_related_file(paths, part):
    source, target = paths
    with mme.Engine(source, "owner") as engine:
        _write(engine)
    collision = Path(str(target) + part)
    collision.write_bytes(b"untouched")
    with pytest.raises(FileExistsError):
        import_database(source, target, "owner", "pilot")
    assert _files(target.parent) == {collision.name: b"untouched"}


@pytest.mark.parametrize("part", ["", "-wal", "-shm", "-journal"])
def test_never_follow_source_symlink(paths, part):
    source, target = paths
    real = source.parent / "other.db"
    with mme.Engine(real, "owner") as engine:
        _write(engine)
    if part:
        with mme.Engine(source, "owner") as engine:
            _write(engine)
    Path(str(source) + part).symlink_to(real)
    with pytest.raises(PermissionError):
        import_database(source, target, "owner", "pilot")
    assert not list(target.parent.iterdir())


@pytest.mark.parametrize("failure", ["owner", "project", "mixed", "unknown-table", "twin"])
def test_reject_scope_and_schema_mismatch_without_migration(paths, failure):
    source, target = paths
    with mme.Engine(source, "owner") as engine:
        _write(engine)
        if failure == "mixed":
            engine.observe("different", "s", "owner", "other", project="second")
        if failure == "unknown-table":
            engine.db.execute("CREATE TABLE other (x INTEGER)")
    if failure == "twin":
        with Memory(source, "owner", "pilot"):
            pass
    prior = _files(source.parent)
    with pytest.raises((PermissionError, ValueError)):
        import_database(
            source,
            target,
            "other" if failure == "owner" else "owner",
            "other" if failure == "project" else "pilot",
        )
    assert _files(source.parent) == prior
    assert not list(target.parent.iterdir())


def test_mutation_during_import_never_publishes_stale_copy(paths, monkeypatch):
    source, target = paths
    with mme.Engine(source, "owner") as engine:
        _write(engine)
        copy = memory_import._copy_database

        def raced(*args):
            result = copy(*args)
            engine.forget("src")
            return result

        monkeypatch.setattr(memory_import, "_copy_database", raced)
        with pytest.raises(MemoryConflict):
            import_database(source, target, "owner", "pilot")
        assert not list(target.parent.iterdir())


def test_partial_wal_tail_does_not_resurrect_forgotten_content(paths):
    source, target = paths
    with mme.Engine(source, "owner") as m:
        _write(m)
    # Simulate an incomplete log next to a still-readable older database.
    log = Path(str(source) + "-wal")
    log.write_bytes(b"incomplete")
    log.chmod(0o600)
    with pytest.raises((MemoryConflict, sqlite3.DatabaseError)):
        import_database(source, target, "owner", "pilot")
    assert not list(target.parent.iterdir())


def test_older_schema_requires_separate_operator_migration(paths):
    source, target = paths
    with mme.Engine(source, "owner") as m:
        _write(m)
    with closing(sqlite3.connect(source)) as db:
        db.execute("UPDATE meta SET schema_version=2")
        db.commit()
    prior = _files(source.parent)
    with pytest.raises(PermissionError):
        import_database(source, target, "owner", "pilot")
    assert _files(source.parent) == prior
    assert not list(target.parent.iterdir())


def test_cli_can_import_before_first_turn_and_read_the_result_after_restart(paths):
    source, target = paths
    root = Path(__file__).resolve().parents[2]

    def command(*args):
        return subprocess.run(
            [sys.executable, "-m", "marlow_cli.main", "twin", *args],
            cwd=root,
            timeout=15,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={
                "HOME": str(target.parent),
                "MARLOW_HOME": str(target.parent / "profile"),
                "LANG": "C.UTF-8",
                "PYTHONUTF8": "1",
                "PATH": os.environ["PATH"],
            },
        ).stdout

    with mme.Engine(source, "owner") as engine:
        _write(engine)
        command("init", "--owner", "owner", "--project", "pilot", "--model", "offline")
        report = json.loads(command("--json", "import", "--from-db", str(source)))
        assert report["releases_removed"] == 1
        answer = command("ask", "依据 v3-lesson")
        assert "Verify against the original document" in answer
        assert "The package count is unverified." in answer
