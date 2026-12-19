"""Profile-local Feishu evidence for a verified owner. No network or model access."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
import unicodedata
from collections.abc import Iterable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from marlow_constants import get_marlow_home

from .config import _private, digest
from .index_schema import inspect_sqlite
from .index_source import Cursor, Export, IndexUnavailable, SourceRow

__all__ = ["FeishuIndex", "IndexRecord", "IndexUnavailable", "inspect_sqlite"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync (
    slot INTEGER PRIMARY KEY CHECK(slot=1), lineage TEXT, binding TEXT, namespace TEXT,
    signature TEXT, synced_at INTEGER, position INTEGER, checksum TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    ref TEXT PRIMARY KEY, revision INTEGER, kind TEXT, title TEXT, body TEXT,
    author TEXT, occurred INTEGER, chat TEXT, thread TEXT, parent TEXT
);
CREATE INDEX IF NOT EXISTS recent ON evidence(occurred DESC,ref) WHERE body<>'';
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(title, body);
"""
_TERMS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+|[^\W_\u3400-\u9fff]+")


@dataclass(frozen=True, slots=True, repr=False)
class IndexRecord:
    ref: str
    revision: int
    kind: str
    title: str
    text: str
    author: str
    occurred: int
    chat: str = ""
    thread: str = ""
    parent: str = ""

    def window(self, query: str, limit: int = 180) -> tuple[int, str]:
        """A contiguous original-text slice and its zero-based character offset."""
        if (
            not isinstance(query, str)
            or len(query) > 512
            or type(limit) is not int
            or not 1 <= limit <= 1200
        ):
            raise IndexUnavailable("请提供简短关键词，片段最多 1200 字")
        query = query.strip()
        hit = re.search(re.escape(query), self.text, re.IGNORECASE) if query else None
        if hit is None and query:
            parts = list(dict.fromkeys(_terms(query, query=True)))[:64]
            if parts:
                hit = re.search(
                    "|".join(map(re.escape, parts)), self.text, re.IGNORECASE
                )
        before = max(0, (limit - len(hit.group())) // 3) if hit else 0
        start = max(0, min(len(self.text) - limit, hit.start() - before)) if hit else 0
        return start, self.text[start : start + limit]

    def excerpt(self, query: str, limit: int = 180) -> str:
        return self.window(query, limit)[1]


def _terms(text: str, *, query: bool = False):
    for word in _TERMS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if not "\u3400" <= word[0] <= "\u9fff":
            yield word
        else:
            if not query or len(word) == 1:
                yield from word
            for i in range(len(word) - 1):
                yield word[i : i + 2]


@contextmanager
def _safe():
    try:
        yield
    except IndexUnavailable:
        raise
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RuntimeError,
        AttributeError,
    ):
        # A malformed row, path or SQL error must not enter a chat or a log.
        raise IndexUnavailable(
            "飞书索引不可用，请检查文件、字段映射与授权后重新同步"
        ) from None


def _configuration(home: Path) -> tuple[bytes, str]:
    path = home / "twin-index.json"
    _private(path)
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        payload = stream.read(65537)
    if len(payload) > 65536:
        raise IndexUnavailable("飞书索引配置过大")
    # A replacement always requires a fresh sync, even if the operator later
    # restores the same bytes. Do not unnecessarily retire unchanged evidence.
    return payload, digest(
        info.st_dev, info.st_ino, info.st_ctime_ns, hashlib.sha256(payload).hexdigest()
    )


def _key(namespace: str, kind: str, key: str, chat: str = "") -> str:
    return "fs_" + digest(namespace, kind, chat, key)[:32] if key else ""


def _apply(db: sqlite3.Connection, namespace: str, row: SourceRow) -> str:
    # Tombstones keep the opaque key and high-water mark, without retaining a
    # copy of a withdrawn text, title or original identity.
    ref = _key(namespace, row.kind, row.key, row.chat)
    previous = db.execute("SELECT rowid,* FROM evidence WHERE ref=?", (ref,)).fetchone()
    visible = previous and previous["body"] != ""
    if previous and previous["revision"] > row.revision:
        return "ignored"

    if row.text:
        db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (ref,))
    payload = (
        ref,
        row.revision,
        row.kind,
        row.title,
        row.text,
        row.author,
        row.occurred,
        _key(namespace, "chat", row.chat) if row.text else "",
        _key(namespace, "thread", row.thread, row.chat),
        _key(namespace, "message", row.parent, row.chat),
    )
    if previous and previous["revision"] == row.revision:
        if not visible or tuple(previous)[1:] == payload:
            return "ignored"
        # Conflicting content at a single revision is withheld until a newer one.
        payload = (ref, row.revision, row.kind, "", "", "", 0, "", "", "")
    if previous:
        if visible:
            db.execute("DELETE FROM words WHERE rowid=?", (previous["rowid"],))
        db.execute("DELETE FROM evidence WHERE ref=?", (ref,))
    cursor = db.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?)", payload)
    if not payload[4]:
        return "withdrawn" if visible else "ignored"
    db.execute(
        "INSERT INTO words(rowid, title, body) VALUES(?,?,?)",
        (cursor.lastrowid, " ".join(_terms(row.title)), " ".join(_terms(row.text))),
    )
    return "changed"


class FeishuIndex:
    """Read-only upstream export with a separately revocable private search cache."""

    def __init__(self, home: Path, source: Export, owner: str, binding: str):
        self._home, self._source, self._binding = home, source, binding
        self._lineage = digest(
            owner,
            source.project,
            source.tenant,
            str(source.path),
            source.format,
            source.table,
        )
        self._folder = home / "twin-feishu"

    @classmethod
    def load(cls, *, owner: str, project: str, home: Path | None = None) -> FeishuIndex:
        with _safe():
            root = (Path(home) if home is not None else get_marlow_home()).resolve()
            payload, binding = _configuration(root)
            source = Export.parse(payload, root, owner, project)
            if source.path.resolve().is_relative_to(root / "twin-feishu"):
                raise IndexUnavailable("上游索引与本地缓存必须分开")
            return cls(root, source, owner, binding)

    def _signature(self) -> str:
        if _configuration(self._home)[1] != self._binding:
            raise IndexUnavailable("飞书索引配置已变更，请重新加载")
        files = self._source.signature()
        age = (
            time.time()
            - max(info[-1] for info in files if info[3] or not info[0]) / 1e9
        )
        if age < -300 or age > self._source.max_age_seconds:
            raise IndexUnavailable("飞书索引已过期，请刷新已授权的上游数据")
        return digest(files)

    @contextmanager
    def _database(self, *, write: bool):
        if write:
            self._folder.mkdir(mode=0o700, exist_ok=True)
        info = self._folder.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or os.name != "nt"
            and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
        ):
            raise IndexUnavailable("请检查飞书缓存目录权限")
        path = self._folder / "index.sqlite3"
        if write:
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        _private(path)
        for side in ("-wal", "-shm", "-journal"):
            try:
                _private(Path(str(path) + side))
            except FileNotFoundError:
                pass
        target = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(
            sqlite3.connect(target, uri=True, timeout=5, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            if write:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript(_SCHEMA)
            yield db

    def sync(self) -> dict[str, int]:
        """Refresh from a completed export. Commit rows and cursor together."""
        counts = dict(seen=0, changed=0, withdrawn=0, ignored=0, active=0)
        with _safe(), self._database(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("SAVEPOINT refresh")
            try:
                before = self._signature()
                last = db.execute("SELECT * FROM sync").fetchone()
                if not last or last["lineage"] != self._lineage:
                    db.execute("DELETE FROM words")
                    db.execute("DELETE FROM evidence")
                    namespace, cursor = secrets.token_hex(16), Cursor()
                    last = None
                else:
                    namespace = last["namespace"]
                    cursor = Cursor(last["position"], last["checksum"])

                policy_changed = last is not None and last["binding"] != self._binding
                if policy_changed:
                    # A changed allowlist may admit earlier items in an append-only
                    # feed or revoke an entire chat without a per-item event.
                    cursor = Cursor()
                if not last or policy_changed or before != last["signature"]:
                    db.execute("CREATE TEMP TABLE seen(ref TEXT PRIMARY KEY)")
                    for record in self._source.rows(self._folder, cursor):
                        row = self._source.normalize(record)
                        counts["seen"] += 1
                        counts[_apply(db, namespace, row) if row else "ignored"] += 1
                    if self._source.mode == "snapshot" or policy_changed:
                        # Config edits replay the complete local history. Normal
                        # deltas must never assume absent records were withdrawn.
                        db.execute(
                            "DELETE FROM words WHERE rowid IN (SELECT rowid FROM evidence "
                            "WHERE body<>'' AND ref NOT IN (SELECT ref FROM seen))"
                        )
                        counts["withdrawn"] += db.execute(
                            "UPDATE evidence SET title='',body='',author='',occurred=0,"
                            "chat='',thread='',parent='' WHERE body<>'' AND ref NOT IN (SELECT ref FROM seen)"
                        ).rowcount
                counts["active"] = db.execute(
                    "SELECT count(*) FROM evidence WHERE body<>''"
                ).fetchone()[0]
                if before != self._signature():
                    raise IndexUnavailable("飞书索引更新中，请稍后重新同步")
                db.execute(
                    "INSERT OR REPLACE INTO sync VALUES(1,?,?,?,?,?,?,?)",
                    (
                        self._lineage,
                        self._binding,
                        namespace,
                        before,
                        int(time.time()),
                        cursor.offset,
                        cursor.digest,
                    ),
                )
                db.commit()
            except Exception:
                db.execute("ROLLBACK TO refresh")
                db.execute("UPDATE sync SET signature=NULL")
                db.commit()
                raise
        return counts

    @contextmanager
    def _snapshot(self):
        with _safe(), self._database(write=False) as db:
            before = self._signature()
            db.execute("BEGIN")
            state = db.execute("SELECT * FROM sync").fetchone()
            if (
                not state
                or state["binding"] != self._binding
                or state["signature"] != before
                or time.time() - state["synced_at"] > self._source.max_age_seconds
            ):
                raise IndexUnavailable("请先同步飞书索引")
            yield db
            if before != self._signature():
                raise IndexUnavailable("飞书索引已变更，请重新同步")

    def _read(self, sql: str, params: tuple) -> list[IndexRecord]:
        with self._snapshot() as db:
            return [IndexRecord(*row) for row in db.execute(sql, params)]

    def get(self, ref: str, revision: int | None = None) -> IndexRecord | None:
        if (
            not isinstance(ref, str)
            or revision is not None
            and type(revision) is not int
        ):
            return None
        rows = self._read("SELECT * FROM evidence WHERE body<>'' AND ref=?", (ref,))
        if rows and (revision is None or revision == rows[0].revision):
            return rows[0]
        return None

    def current(self, ref: str, revision: int) -> bool:
        return self.current_many([(ref, revision)])

    def current_many(self, links: Iterable[tuple[str, int]]) -> bool:
        """Verify all dependencies in a single read snapshot without returning text."""
        try:
            items = list(links)
            valid = self.valid_links(items)
            return all((ref, rev) in valid for ref, rev in items)
        except IndexUnavailable:
            return False

    def valid_links(self, links: Iterable[tuple[str, int]]) -> set[tuple[str, int]]:
        """A cache failure raises. Only a successful read can retire a lesson."""
        valid = set()
        with self._snapshot() as db:
            for ref, revision in links:
                if not isinstance(ref, str) or type(revision) is not int:
                    raise IndexUnavailable("飞书依据缺少编号或版本")
                if db.execute(
                    "SELECT 1 FROM evidence WHERE ref=? AND revision=? AND body<>''",
                    (ref, revision),
                ).fetchone():
                    valid.add((ref, revision))
        return valid

    def recent(self, limit: int = 5) -> list[IndexRecord]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise IndexUnavailable("请一次读取 1 至 50 条记录")
        return self._read(
            "SELECT * FROM evidence WHERE body<>'' ORDER BY occurred DESC, ref LIMIT ?",
            (limit,),
        )

    def review_candidates(self):
        """Page through up to 1,000 short source records without loading the full feed."""
        cursor = None
        for _ in range(20):
            sql = "SELECT * FROM evidence WHERE body<>'' AND length(body) BETWEEN 12 AND 1200"
            params = ()
            if cursor is not None:
                sql += " AND (occurred<? OR (occurred=? AND ref>?))"
                params = (cursor.occurred, cursor.occurred, cursor.ref)
            page = self._read(sql + " ORDER BY occurred DESC, ref LIMIT 50", params)
            if page:
                yield page
            if len(page) < 50:
                break
            cursor = page[-1]

    def search(self, query: str, limit: int = 5) -> list[IndexRecord]:
        if (
            not isinstance(query, str)
            or len(query) > 512
            or type(limit) is not int
            or not 1 <= limit <= 50
        ):
            raise IndexUnavailable("请提供简短关键词，每次最多 50 条记录")
        tokens = list(dict.fromkeys(_terms(query, query=True)))[:64]
        if not tokens:
            return []
        expr = " OR ".join('"' + word + '"' for word in tokens)
        return self._read(
            "SELECT evidence.* FROM evidence JOIN words ON words.rowid=evidence.rowid "
            "WHERE evidence.body<>'' AND words MATCH ? ORDER BY bm25(words,3,1), occurred DESC, ref LIMIT ?",
            (expr, limit),
        )
