"""Read a trusted, local Feishu export. Never fetch links or execute source SQL."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

_MAX_ROW = 2 * 1024 * 1024
_MAX_REV = (1 << 63) - 1
# Never display terminal escapes, hidden directional overrides or isolated
# surrogates from untrusted source text in confirmation messages.
_UNSAFE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)
_KEYS = {
    "tenant",
    "project",
    "kind",
    "chat_id",
    "message_id",
    "document_id",
    "title",
    "text",
    "author",
    "revision",
    "create_time",
    "update_time",
    "deleted",
    "revoked",
    "visible",
    "sender_type",
    "message_type",
    "content",
    "thread_id",
    "parent_id",
}


class IndexUnavailable(ValueError):
    """No trusted local evidence is available. Messages never contain input data."""


def _require(condition: bool) -> None:
    if not condition:
        raise IndexUnavailable("飞书索引配置或记录不完整，请检查字段映射和版本")


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _decode(data: str | bytes) -> dict:
    result = json.loads(data, object_pairs_hook=_unique)
    _require(type(result) is dict)
    return result


def _identity(value: str) -> str:
    _require(
        isinstance(value, str)
        and 0 < len(value) <= 512
        and value != "*"
        and value.strip() == value
        and value.isprintable()
    )
    return value


def _allowlist(items: list) -> frozenset[str]:
    _require(isinstance(items, list))
    return frozenset(map(_identity, items))


def _number(value: int | str) -> int:
    if isinstance(value, str):
        _require(value.isascii() and value.isdecimal())
        value = int(value)
    _require(type(value) is int and 0 <= value < _MAX_REV)
    return value


def _bool(value) -> bool:
    if isinstance(value, str) and value.lower() in ("true", "false", "0", "1"):
        return value.lower() in ("true", "1")
    _require(type(value) in (int, bool) and value in (0, 1))
    return bool(value)


def _text(value: str, maximum: int = 100_000) -> str:
    _require(
        isinstance(value, str) and len(value) <= maximum and not _UNSAFE.search(value)
    )
    return value if value.strip() else ""


def _content(row: dict) -> str:
    if row.get("text") is not None:
        return _text(row["text"])
    if row.get("document_id") is not None:
        return _text(row.get("raw_content", row.get("content")))
    raw = row.get("content", row.get("body"))
    if isinstance(raw, str):
        raw = _decode(raw)
    _require(isinstance(raw, dict))
    if isinstance(raw.get("content"), str):
        raw = _decode(raw["content"])
    if row.get("message_type", row.get("msg_type", "text")) == "text":
        return _text(raw["text"])
    # Keep rich text in reading order. Do not resolve links, mentions, or media.
    if "content" not in raw:
        raw = raw.get("zh_cn", raw.get("en_us", {}))
    _require(isinstance(raw, dict) and isinstance(raw.get("content"), list))
    title = _text(raw.get("title", ""), 1024)
    lines = [title] if title else []
    for line in raw["content"]:
        _require(isinstance(line, list) and all(isinstance(e, dict) for e in line))
        # Preserve spaces between inline text runs.
        _require(all(isinstance(e.get("text", ""), str) for e in line))
        lines.append("".join(e.get("text", "") for e in line))
    return _text("\n".join(lines))


@dataclass(frozen=True, repr=False)
class SourceRow:
    key: str
    revision: int
    kind: str
    title: str = ""
    text: str = ""
    author: str = ""
    occurred: int = 0
    chat: str = ""
    thread: str = ""
    parent: str = ""


def _message(row: dict) -> dict:
    if "header" not in row:
        return row
    _require(
        not (
            {"tenant", "tenant_key", "visible", "deleted", "revoked", "project"}
            & row.keys()
        )
    )
    header, event = row["header"], row.get("event")
    if not isinstance(header, dict) or not isinstance(event, dict):
        raise IndexUnavailable("飞书事件缺少消息头或正文")
    if header.get("event_type") == "im.message.recalled_v1":
        return {**event, "tenant": header.get("tenant_key"), "deleted": True}
    _require(
        header.get("event_type") == "im.message.receive_v1"
        and isinstance(event.get("message"), dict)
    )
    return {
        **event["message"],
        "tenant": header.get("tenant_key"),
        "sender": event.get("sender"),
    }


def _override(row: dict, fields: dict, *, payload: bool = False) -> dict:
    # Apply filters before reading payloads. Withdrawal records need neither
    # an author nor the old message body to take effect.
    if not fields:
        return row
    mapped = dict(row)
    for name, path in fields.items():
        if (
            name in {"text", "content", "title", "author", "thread_id", "parent_id"}
        ) != payload:
            continue
        data = row
        for key in path.split("."):
            if isinstance(data, str):
                data = _decode(data)
            _require(isinstance(data, dict) and key in data)
            data = data[key]
        if name in row:
            _require(data == row[name])
        mapped[name] = data
    return mapped


@contextmanager
def _file(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        info = os.fstat(file.fileno())
        _require(stat.S_ISREG(info.st_mode))
        yield file, info.st_size


def _stage(source: Path, target: Path) -> int:
    with _file(source) as (reader, size), target.open("xb") as writer:
        remaining = size
        while remaining:
            block = reader.read(min(1024 * 1024, remaining))
            if not block:
                raise IndexUnavailable("飞书库正在变化，请等索引任务完成后重试")
            writer.write(block)
            remaining -= len(block)
    return size


@dataclass
class Cursor:
    offset: int = 0
    digest: str = ""


@dataclass(frozen=True, repr=False)
class Export:
    path: Path
    tenant: str
    project: str
    chats: frozenset[str]
    documents: frozenset[str]
    format: str
    mode: str
    max_age_seconds: int
    table: str
    fields: dict
    tenant_scoped: bool = False

    @classmethod
    def parse(cls, data: bytes, home: Path, owner: str, project: str) -> Export:
        obj = _decode(data)
        _require(
            set(obj)
            <= {
                "path",
                "owner",
                "project",
                "tenant",
                "chats",
                "documents",
                "format",
                "mode",
                "max_age_seconds",
                "table",
                "fields",
                "tenant_scoped",
            }
        )
        _require(
            _identity(owner) == obj.get("owner")
            and _identity(project) == obj.get("project")
        )
        _require(
            obj.get("format") in ("sqlite", "jsonl")
            and obj.get("mode") in ("snapshot", "delta")
        )
        chats, docs = (
            _allowlist(obj.get("chats", [])),
            _allowlist(obj.get("documents", [])),
        )
        _require(bool(chats or docs))
        table, fields = obj.get("table", "messages"), obj.get("fields", {})
        _require(
            isinstance(table, str)
            and bool(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", table))
        )
        _require(isinstance(fields, dict) and set(fields) <= _KEYS)
        for path in fields.values():
            _identity(path)
        max_age = obj.get("max_age_seconds", 36 * 3600)
        _require(type(max_age) is int and 1 <= max_age <= 365 * 86400)
        scoped = obj.get("tenant_scoped", False)
        _require(type(scoped) is bool)
        path = Path(_identity(obj["path"])).expanduser()
        return cls(
            home / path,
            _identity(obj["tenant"]),
            project,
            chats,
            docs,
            obj["format"],
            obj["mode"],
            max_age,
            table,
            fields,
            scoped,
        )

    def normalize(self, source: dict) -> SourceRow | None:
        row = _message(_override(source, self.fields))
        sender = row.get("sender") or {}
        if isinstance(sender, str):
            sender = _decode(sender)
        _require(isinstance(sender, dict))
        tenants = [
            r[k] for r in (row, sender) for k in ("tenant", "tenant_key") if k in r
        ]
        _require(bool(tenants) or self.tenant_scoped)
        if any(_identity(t) != self.tenant for t in tenants):
            return None
        doc = row.get("document_id") is not None
        _require(doc != (row.get("message_id") is not None))
        kind = "document" if doc else "message"
        _require(row.get("kind", kind) == kind)
        key = _identity(row[kind + "_id"])
        chat = "" if doc else _identity(row["chat_id"])
        if (doc and key not in self.documents) or (not doc and chat not in self.chats):
            return None
        deleted = _bool(row.get("deleted", False))
        revoked = _bool(row.get("revoked", False)) or not _bool(
            row.get("visible", True)
        )
        if deleted:
            return SourceRow(key, _MAX_REV, kind, chat=chat)
        # Some exports use zero for an unset update time. Never treat corrupt
        # or negative values as missing and silently switch revision clocks.
        revision = 0
        for field in ("revision", "revision_id", "update_time"):
            if row.get(field) is not None:
                revision = _number(row[field])
                if revision:
                    break
        if revoked and not revision:
            # Creation time cannot order a later access revocation.
            return SourceRow(key, _MAX_REV, kind, chat=chat)
        created = (
            _number(row["create_time"]) if row.get("create_time") is not None else 0
        )
        revision = revision or created
        _require(revision > 0)
        if (
            revoked
            or row.get("project", self.project) != self.project
            or row.get("sender_type", sender.get("sender_type", "user")) != "user"
            or (
                not doc
                and row.get("message_type", row.get("msg_type", "text"))
                not in ("text", "post")
            )
            or row.get("upper_message_id")
        ):
            return SourceRow(key, revision, kind, chat=chat)
        row = _override(row, self.fields, payload=True)
        sender_id = sender.get("sender_id") or {}
        _require(isinstance(sender_id, dict))
        author = row.get("author") or sender.get("id") or sender_id.get("open_id") or ""
        body = _content(row)
        if not body:
            return SourceRow(key, revision, kind, chat=chat)
        return SourceRow(
            key,
            revision,
            kind,
            _text(row.get("title") or ("飞书文档" if doc else "飞书消息"), 1024),
            body,
            _identity(author) if author else "",
            created // 1000 if created >= 10**11 else created,
            chat,
            _text(row.get("thread_id") or row.get("root_id") or "", 512),
            _text(row.get("parent_id") or "", 512),
        )

    def _check_empty_table(self, columns: set[str]) -> None:
        # No row will pass through normalize(). A renamed or placeholder table
        # must not authorize wholesale retirement of every linked lesson.
        roots = {path.partition(".")[0] for path in self.fields.values()}
        names = columns | self.fields.keys()
        message = (
            self.chats
            and {"message_id", "chat_id"} <= names
            and (names & {"text", "content", "body"})
        )
        document = (
            self.documents
            and "document_id" in names
            and (names & {"text", "content", "raw_content"})
        )
        if not (
            roots <= columns
            and (self.tenant_scoped or names & {"tenant", "tenant_key", "sender"})
            and names & {"revision", "revision_id", "update_time", "create_time"}
            and (message or document)
        ):
            raise IndexUnavailable("飞书空表与导出配置不符，请检查字段后重新同步")

    def rows(self, cache_dir: Path, cursor: Cursor) -> Iterator[dict]:
        if self.format == "jsonl":
            with _file(self.path) as (stream, size):
                # A delta file is an append-only feed. Verify the prefix before
                # skipping it, so rotation/truncation never silently drops a recall.
                rolling = hashlib.sha256()
                if cursor.offset:
                    remaining = cursor.offset
                    while remaining:
                        chunk = stream.read(min(1024 * 1024, remaining))
                        _require(bool(chunk))
                        rolling.update(chunk)
                        remaining -= len(chunk)
                    if rolling.hexdigest() != cursor.digest:
                        raise IndexUnavailable(
                            "飞书增量文件的已同步部分发生变化，请核对完整导出"
                        )
                remaining = size - cursor.offset
                while remaining > 0:
                    line = stream.readline(min(_MAX_ROW + 1, remaining))
                    _require(0 < len(line) <= _MAX_ROW)
                    remaining -= len(line)
                    if self.mode == "delta":
                        _require(line.endswith(b"\n"))
                        rolling.update(line)
                    if line.strip():
                        yield _decode(line)
                if self.mode == "delta":
                    cursor.offset, cursor.digest = stream.tell(), rolling.hexdigest()
            return
        # mode=ro alone may create -wal/-shm next to a WAL-mode source. Read a
        # private copy (including committed WAL pages), guarded by before/after
        # file stamps. The original database receives no SQL or sidecar writes.
        with TemporaryDirectory(dir=cache_dir, prefix=".snapshot-") as folder:
            copy = Path(folder) / "export"
            _stage(self.path, copy)
            wal = Path(str(self.path) + "-wal")
            size = _stage(wal, Path(str(copy) + "-wal")) if wal.exists() else 0
            with closing(sqlite3.connect(copy)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                if size:
                    # Check only the disposable copy. A partial, recycled or
                    # damaged WAL tail could otherwise hide a recent withdrawal.
                    page = db.execute("PRAGMA page_size").fetchone()[0]
                    busy, frames, saved = db.execute(
                        "PRAGMA main.wal_checkpoint(PASSIVE)"
                    ).fetchone()
                    if (
                        busy
                        or frames < 1
                        or frames != saved
                        or size != 32 + frames * (24 + page)
                    ):
                        raise IndexUnavailable(
                            "飞书库日志不完整，请使用已完成的 SQLite 备份"
                        )
                db.execute("PRAGMA query_only=ON")
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_ROW)
                _require(
                    db.execute(
                        "SELECT 1 FROM pragma_table_list WHERE schema='main' "
                        "AND name=? AND type='table'",
                        (self.table,),
                    ).fetchone()
                    is not None
                )
                db.row_factory = sqlite3.Row
                records = db.execute(f'SELECT * FROM main."{self.table}"')
                first = records.fetchone()
                if first is None:
                    self._check_empty_table({
                        column[0] for column in records.description
                    })
                    return
                yield dict(first)
                for record in records:
                    yield dict(record)

    def signature(self) -> tuple:
        """Input changes invalidate access even before the next scheduled sync."""
        stamps = []
        suffixes = ("", "-wal", "-journal") if self.format == "sqlite" else ("",)
        for suffix in suffixes:
            try:
                info = Path(str(self.path) + suffix).lstat()
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            _require(
                stat.S_ISREG(info.st_mode)
                and (os.name == "nt" or not info.st_mode & stat.S_IWOTH)
            )
            _require(not (suffix == "-journal" and info.st_size > 0))
            _require(os.access(str(self.path) + suffix, os.R_OK))
            stamps.append((
                suffix,
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_ctime_ns,
                info.st_mtime_ns,
            ))
        return tuple(stamps)
