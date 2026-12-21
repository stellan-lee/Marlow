"""Capture the previous 365 days in a new private directory per invocation."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from agent import teams_history, teams_reader, teams_sync
from agent.redact import redact_sensitive_text
from marlow_constants import get_marlow_home
from . import build_index, build_search


def _record(channel, root, message, start, end, *, parent=False):
    created = datetime.fromtimestamp(
        teams_sync._stamp(message["createdDateTime"]), timezone.utc
    )
    if created > end or (created < start and not parent):
        return None
    if message.get("deletedDateTime") or message.get("messageType") not in (
        "message",
        "reply",
    ):
        return None
    subject = teams_sync._text({"subject": message.get("subject")})
    body = teams_sync._text(dict(message, subject=None))
    if not subject and not body:
        return None
    source = message.get("from") or {}
    author = next(
        (
            (source[key] or {})["displayName"]
            for key in ("user", "application", "device")
            if (source.get(key) or {}).get("displayName")
        ),
        "",
    )
    return (
        channel,
        teams_sync._id(message),
        root,
        created.isoformat(),
        redact_sensitive_text(author, force=True),
        subject,
        body,
        build_search.teams_url(message.get("webUrl")),
        int(created < start),
    )


def _channel(db, label, ref, fetch, start, end):
    channel = ref["id"]
    team, name = label.split(" / ", 1)
    db.execute("INSERT INTO channels VALUES(?,?,?,'pending')", (channel, team, name))
    for root, replies in teams_sync._changes(ref, start.timestamp(), fetch):
        rid = teams_sync._id(root)
        rows = [
            row
            for reply in replies
            if (row := _record(channel, rid, reply, start, end))
        ]
        # A prior-year post is context only when a visible reply falls in this window.
        post = _record(channel, rid, root, start, end, parent=bool(rows))
        if post:
            rows.append(post)
        db.executemany(
            "INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?,?,?,?)", rows
        )
    db.execute("UPDATE channels SET status='done' WHERE id=?", (channel,))


def export(*, import_history=False):
    home = Path(get_marlow_home()).resolve()
    folder = home / "teams"
    if folder.is_symlink() or any(
        (p / ".git").exists() for p in (folder, *folder.parents)
    ):
        raise PermissionError("Choose a private profile outside a Git checkout")
    cfg = teams_reader.settings(home)
    history, owner, channels = teams_history._scope(home)
    if channels != cfg["channels"] or teams_reader.settings(home) != cfg:
        raise PermissionError("Teams configuration changed")
    if import_history and history.exists():
        raise FileExistsError("A Teams history already exists; use scheduled sync")
    auth = [teams_reader._token(cfg)]

    def fetch(url):
        if teams_reader.settings(home) != cfg:
            raise PermissionError("Teams configuration changed")
        return teams_reader._get(url, cfg, auth)

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=365)
    directory = Path(tempfile.mkdtemp(prefix="archive-", dir=folder))
    database = directory / "index.sqlite"
    try:
        database.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(database)) as db:
            build_index.initialize(db, owner, start, end)
            for label, ref in channels.items():
                _channel(db, label, ref, fetch, start, end)
            build_index.finalize(db)
        if teams_reader.settings(home) != cfg:
            raise PermissionError("Teams configuration changed")
        build_search.build(directory)
    except BaseException:
        shutil.rmtree(directory)
        raise
    if import_history:
        if teams_reader.settings(home) != cfg or history.exists():
            raise PermissionError("Profile changed before import")
        # Build under the same private filesystem. Publish only a closed,
        # seeded database, without replacing a concurrent initializer's work.
        with tempfile.TemporaryDirectory(dir=folder) as workspace:
            staging = Path(workspace)
            target = staging / "teams"
            target.mkdir(mode=0o700)
            config = target / "connector.json"
            config.touch(mode=0o600, exist_ok=False)
            fields = ("client_id", "tenant", "user", "channels")
            config.write_text(
                json.dumps({key: cfg[key] for key in fields}), encoding="utf-8"
            )
            teams_history.import_snapshot(staging, database)
            teams_sync.seed(staging, start.timestamp(), end.timestamp())
            if teams_reader.settings(home) != cfg:
                raise PermissionError("Profile changed during import")
            prepared = target / history.name
            if Path(str(prepared) + "-wal").exists():
                raise RuntimeError("History checkpoint incomplete")
            prepared.chmod(0o600)
            history.hardlink_to(prepared)
    return directory
