"""Local operator aid. Only inspect schema names from a completed SQLite file."""

import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .index_source import IndexUnavailable

# A suggestion is never an authorization. Do not infer a tenancy, conversation,
# scope, or revision from row values, a generic id column, or a local file name.
_ALIASES = {
    "tenant": ("tenant_key", "tenant_id"),
    "project": ("project_id",),
    "chat_id": ("conversation_id", "open_chat_id"),
    "message_id": ("msg_id", "open_message_id"),
    "document_id": ("doc_id", "doc_token", "document_token"),
    "text": ("raw_content", "plain_text", "body_text", "message_text", "markdown"),
    "title": ("subject", "document_title"),
    "author": ("sender_id", "author_id", "sender_open_id"),
    "revision": ("revision_id", "rev", "version"),
    "create_time": ("created_at", "created_ms", "occurred"),
    "update_time": ("updated_at", "modified_time", "updated_ms"),
    "deleted": ("is_deleted", "recalled", "is_recalled"),
    "revoked": ("is_revoked", "access_revoked"),
    "visible": ("is_visible", "can_read"),
    "parent_id": ("reply_to",),
    "thread_id": ("root_id",),
    "message_type": ("msg_type",),
}


def _suggest(table: str, columns: list[str]) -> dict:
    fields = {}
    missing = []
    for key, names in _ALIASES.items():
        matches = [col for col in columns if col.lower() in (key, *names)]
        if len(matches) == 1:
            fields[key] = matches[0]
        elif len(matches) > 1:
            missing.append("ambiguous:" + key)
    if "tenant" not in fields:
        missing.append("tenant")
    if not {"message_id", "document_id"} & fields.keys():
        missing.append("message_id|document_id")
    if "message_id" in fields and "chat_id" not in fields:
        missing.append("chat_id")
    if not {"revision", "create_time", "update_time"} & fields.keys():
        missing.append("revision|create_time|update_time")
    if "text" not in fields and "body" not in columns and "content" not in columns:
        missing.append("text")
    return dict(table=table, columns=columns, fields=fields, missing=missing)


def _stamp(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise IndexUnavailable("请指定本地 SQLite 普通文件")
    for side in ("-wal", "-journal"):
        try:
            extra = Path(str(path) + side).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(extra.st_mode) or extra.st_size:
            raise IndexUnavailable(
                "请用已完成的 SQLite 备份，保留源库的 WAL 和日志文件"
            )
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _schema_only(op, table, column, database, source):
    # A PRAGMA may ask a virtual table to connect and look in shadow tables.
    # Do not allow those reads while discovering the schema.
    if op == sqlite3.SQLITE_READ and table not in ("sqlite_master", "sqlite_schema"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def inspect_sqlite(path: str | os.PathLike) -> dict:
    """Suggest names without selecting user rows, writing config or attaching a source."""
    try:
        requested = os.fspath(path)
        if (
            not requested
            or requested.startswith(("//", "\\\\", "file:"))
            or "://" in requested
        ):
            raise IndexUnavailable("请指定本地 SQLite 快照路径")
        source = Path(requested).expanduser().absolute()
        before = _stamp(source)
        found, skipped = [], 0
        # Immutable only for completed files without WAL changes. Ordinary
        # mode=ro can create sidecar files, including during schema inspection.
        uri = source.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024 * 1024)
            db.set_authorizer(_schema_only)
            for _, name, kind, *_ in db.execute("PRAGMA main.table_list"):
                if name.lower().startswith("sqlite_"):
                    continue
                if (
                    kind != "table"
                    or not re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]{0,127}", name)
                    or len(found) >= 100
                ):
                    skipped += 1
                    continue
                columns = [
                    row[1]
                    for row in db.execute(f'PRAGMA main.table_xinfo("{name}")')
                    if row[6] == 0
                ]
                if not all(col.isprintable() and len(col) <= 128 for col in columns):
                    skipped += 1
                    continue
                found.append(_suggest(name, columns))
        if _stamp(source) != before:
            raise IndexUnavailable("索引已变化，请在导出结束后重试")
        return {
            "tables": sorted(found, key=lambda t: (len(t["missing"]), t["table"])),
            "skipped": skipped,
        }
    except IndexUnavailable:
        raise
    except (OSError, sqlite3.Error, TypeError, RuntimeError, ValueError):
        raise IndexUnavailable(
            "无法检查 SQLite 快照，请核对路径、权限和数据库格式"
        ) from None
