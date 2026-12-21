"""Private archive integration with synthetic delegated calls only."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from uuid import uuid4

import pytest

from scripts.teams_archive import collect
from agent import teams_reader


@pytest.fixture
def profile(tmp_path, monkeypatch):
    folder = tmp_path / "teams"
    folder.mkdir()
    cfg = {
        "tenant": str(uuid4()),
        "client_id": str(uuid4()),
        "user": str(uuid4()),
        "channels": {
            "Toy Lab / Paper": {"id": "19:paper@thread.tacv2", "team": str(uuid4())}
        },
    }
    path = folder / "connector.json"
    path.write_text(json.dumps(cfg))
    path.chmod(0o600)
    monkeypatch.setattr(collect, "get_marlow_home", lambda: tmp_path)
    monkeypatch.setattr(teams_reader, "_token", lambda cfg: "fake")
    monkeypatch.setattr(
        teams_reader, "_get", lambda *args: pytest.fail("No network permitted")
    )
    return folder


def message(mid, age, text, **fields):
    date = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()
    return dict(
        id=mid,
        createdDateTime=date,
        messageType="message",
        body={"content": text},
        replies=fields.pop("replies", []),
        **fields,
    )


def test_private_archive_round_trip(profile, monkeypatch):
    next_link = teams_reader.GRAPH + "more"
    first = message("1", 400, "older post", **{"replies@odata.nextLink": next_link})
    reply = message(
        "2",
        2,
        "sketch </script><script>unsafe</script>",
        replyToId="1",
        webUrl="https://teams.microsoft.com/l/message/example",
    )
    rows = [
        first,
        message("3", 1, "visible", webUrl="https://example.invalid/"),
        message("4", 1, "gone", deletedDateTime=reply["createdDateTime"]),
        message("5", 1, "", replies=[message("6", 1, "orphan", replyToId="5")]),
    ]

    def fetch(url, cfg, auth):
        if url == next_link:
            return {"value": [reply]}
        assert "paper" in url and "expand=replies" in url
        return {"value": rows}

    monkeypatch.setattr(teams_reader, "_get", fetch)
    directory = collect.export(import_history=True)
    assert directory.parent == profile
    assert not directory.stat().st_mode & 0o077
    for p in directory.iterdir():
        assert not p.stat().st_mode & 0o077
    with closing(sqlite3.connect(directory / "index.sqlite")) as db:
        assert db.execute(
            "select id,role from channel_text order by id"
        ).fetchall() == [
            ("1", "context"),
            ("2", "reply"),
            ("3", "post"),
            ("6", "reply"),
        ]
        assert (
            db.execute(
                "select count(*) from messages_fts where messages_fts match 'sketch'"
            ).fetchone()[0]
            == 1
        )
    with closing(sqlite3.connect(profile / "history.sqlite3")) as db:
        assert db.execute("select count(*) from events").fetchone()[0] == 4
        assert (
            db.execute("select count(*) from teams_sync_positions").fetchone()[0] == 1
        )
    page = (directory / "search.html").read_text()
    assert "</script><script>unsafe" not in page and "example.invalid" not in page
    assert "https://teams.microsoft.com/l/message/example" in page
    with pytest.raises(FileExistsError):
        collect.export(import_history=True)


def test_switching_profiles_aborts_before_publication(profile, monkeypatch):
    def switch(*args):
        p = profile / "connector.json"
        cfg = json.loads(p.read_text())
        cfg["user"] = str(uuid4())
        p.write_text(json.dumps(cfg))
        return {"value": []}

    monkeypatch.setattr(teams_reader, "_get", switch)
    with pytest.raises(PermissionError):
        collect.export(import_history=True)
    assert [p.name for p in profile.iterdir()] == ["connector.json"]


def test_checkout_refused(profile):
    (profile.parent / ".git").mkdir()
    with pytest.raises(PermissionError):
        collect.export()


def test_failed_seed_leaves_history_retryable(profile, monkeypatch):
    monkeypatch.setattr(
        teams_reader, "_get", lambda *args: {"value": [message("1", 1, "note")]}
    )
    history = profile / "history.sqlite3"

    def fail(*args):
        raise OSError("checkpoint unavailable")

    with monkeypatch.context() as isolated:
        isolated.setattr(collect.teams_sync, "seed", fail)
        with pytest.raises(OSError, match="checkpoint unavailable"):
            collect.export(import_history=True)
    assert not history.exists()
    collect.export(import_history=True)
    with closing(sqlite3.connect(history)) as db:
        assert db.execute("SELECT count(*) FROM teams_sync_positions").fetchone() == (
            1,
        )
        assert db.execute("SELECT count(*) FROM events").fetchone() == (1,)


def test_concurrent_initializer_keeps_its_history(profile, monkeypatch):
    monkeypatch.setattr(teams_reader, "_get", lambda *args: {"value": []})
    history = profile / "history.sqlite3"
    seed = collect.teams_sync.seed

    def concurrent(*args):
        seed(*args)
        history.write_bytes(b"other initializer")

    monkeypatch.setattr(collect.teams_sync, "seed", concurrent)
    with pytest.raises(FileExistsError):
        collect.export(import_history=True)
    assert history.read_bytes() == b"other initializer"
