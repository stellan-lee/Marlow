import sqlite3
from contextlib import closing

import pytest

from agent import shared_knowledge as shared
from agent import teams_history as history


@pytest.fixture
def source(tmp_path, monkeypatch):
    config = {"user": "owner1", "tenant": "tenant1", "channels": {
        "Sample Lab / Lobby": {"team": "eng", "id": "a"},
        "Toybox / Lobby": {"team": "prod", "id": "b"},
    }}
    monkeypatch.setattr(history, "settings", lambda home: config)
    monkeypatch.setattr(shared, "_notes", lambda home: {"excluded": [], "suppressed": []})
    source = tmp_path / "snapshot.db"
    with closing(sqlite3.connect(source)) as db, db:
        db.executescript("""
            CREATE TABLE channels(id, team, name, status);
            INSERT INTO channels VALUES ('a','Sample Lab','Lobby','done'),
                                        ('b','Toybox 小组','Lobby','done');
            CREATE TABLE messages(channel_id,id,root_id,created,author,subject,body,context_only);
        """)
        when = "2026-03-01T03:17:50.123Z"
        db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
            ("a","100","100","2025-01-01T00:00:00Z","Alex","排查","门店网络",1),
            ("a","102","100",when,"Mia","","网关复测已完成",0),
            ("b","100","100",when,"Ray","","different-channel",0),
            ("a","103","101",when,"","","report " * 1900 + "finalprobe",0),
            ("a","104","104",when,"Ray","","sensitiveprobe 密码",0),
        ])
    return tmp_path, source, config


def test_import_search_and_restart(source):
    home, db, config = source
    assert history.search(home, "网关") == []
    stats = history.import_snapshot(home, db)
    assert stats["inserted"] == 5 and stats["replies"] == 2 and stats["context"] == 1
    assert history.import_snapshot(home, db)["inserted"] == 0
    rows = history.search(home, "网关复测")
    assert len(rows) == 1
    assert all(s in rows[0]["title"] for s in ("Sample Lab / Lobby", "100", "Mia", "2026-03-01"))
    assert "网关复测已完成" in rows[0]["text"] and "门店网络" in rows[0]["text"]
    assert "different-channel" not in rows[0]["text"]
    assert "Toybox / Lobby" in history.search(home, "different-channel")[0]["title"]
    long = history.search(home, "finalprobe")[0]["text"]
    assert len(long) < 1500 and "finalprobe" in long
    assert not history.search(home, "sensitiveprobe")
    with closing(sqlite3.connect(home / "teams/history.sqlite3")) as engine:
        assert engine.execute("SELECT count(*) FROM events").fetchone()[0] == 5
        assert engine.execute("SELECT count(*) FROM revisions").fetchone()[0] == 0
    config["user"] = "other"
    assert not history.search(home, "网关")
    with pytest.raises(PermissionError):
        history.import_snapshot(home, db)


def test_withdrawn_message_and_context(source, monkeypatch):
    home, db, _ = source
    history.import_snapshot(home, db)
    suppressed = [shared.pm._fingerprint("门店网络")]
    monkeypatch.setattr(shared, "_notes", lambda home: {"excluded": [], "suppressed": suppressed})
    assert "门店网络" not in history.search(home, "网关")[0]["text"]
    suppressed.append(shared.pm._fingerprint("网关复测已完成"))
    assert not history.search(home, "网关")


def test_scope_and_atomic_import(source):
    home, db, config = source
    config["channels"]["Toybox / Lobby"]["id"] = "c"
    with pytest.raises(PermissionError):
        history.import_snapshot(home, db)
    config["channels"]["Toybox / Lobby"]["id"] = "b"
    with closing(sqlite3.connect(db)) as source_db, source_db:
        source_db.execute("UPDATE messages SET created='oops' WHERE id='104'")
    with pytest.raises(ValueError):
        history.import_snapshot(home, db)
    assert not history.search(home, "网关")


def test_conflicting_replay_preserves_original_and_respects_removed_events(source):
    home, db, _ = source
    history.import_snapshot(home, db)
    with closing(sqlite3.connect(db)) as source_db, source_db:
        source_db.execute("UPDATE messages SET body='unapproved change' WHERE id='102'")
    engine = history.memory_backend.load_engine()
    with pytest.raises(engine.Conflict):
        history.import_snapshot(home, db)
    assert history.search(home, "网关")
    path, owner, _ = history._scope(home)
    with engine.Engine(path, owner) as memory:
        memory.forget("Sample Lab / Lobby:102")
    assert not history.search(home, "网关")
    assert history.import_snapshot(home, db)["inserted"] == 0
    assert not history.search(home, "unapproved")


def test_label_matching_works_across_projects():
    choices = ["Toybox / Lobby", "Sample Lab / Lobby", "Sample Lab / Orbit 星环"]
    assert history._preferred_channels(choices, "lobby") == choices[:2]
    assert history._preferred_channels(choices, "Sample Lab Lobby") == choices[1:2]
    for term in ("Orbit", "星环", "Orbit 星环"):
        assert history._preferred_channels(choices, term) == choices[2:]


def test_foreign_archive_rejected_before_creating_history(source):
    home, db, _ = source
    with closing(sqlite3.connect(db)) as src, src:
        src.execute("CREATE TABLE metadata(key, value)")
        src.execute("INSERT INTO metadata VALUES ('owner', 'foreign-profile')")
    with pytest.raises(PermissionError):
        history.import_snapshot(home, db)
    assert not history._scope(home)[0].exists()
