"""Verify optional dependency behavior without installing the private engine."""

from importlib import metadata

import pytest

from marlow_twin import memory_backend
from marlow_twin.memory import EngineUnavailable, Memory


def test_missing_engine_stops_before_touching_database(tmp_path, monkeypatch):
    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(memory_backend.metadata, "version", missing)
    path = tmp_path / "memory.db"
    with pytest.raises(EngineUnavailable, match="Install"):
        Memory(path, "owner", "project")
    assert not path.exists()


def test_incompatible_engine_stops_before_migration(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_backend.metadata, "version", lambda _: "0.4.0")
    path = tmp_path / "memory.db"
    path.write_bytes(b"test fixture existing file")
    with pytest.raises(EngineUnavailable):
        Memory(path, "owner", "project")
    assert path.read_bytes() == b"test fixture existing file"
