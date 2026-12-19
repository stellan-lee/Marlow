"""One-time local migration from a dedicated Memory Engine 0.3 file.

SQLite can create or update a shared-memory file even with mode=ro. Only
open the private staging copy through SQLite. The original is read as bytes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from . import memory_backend as backend
from .memory import Memory, MemoryConflict

_PARTS = ("", "-wal", "-shm", "-journal")


def _path(value: Path | str) -> Path:
    path = Path(value).expanduser().absolute()
    if path.parent.resolve(strict=True) != path.parent:
        raise PermissionError("请使用真实目录，不要经由符号链接导入")
    return path


def _file_stamp(path: Path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise PermissionError("来源和附属文件不能是符号链接、硬链接或特殊文件")
    if os.name != "nt" and (st.st_uid != os.geteuid() or st.st_mode & 0o077):
        raise PermissionError("请用本人持有的私有文件导入，权限设为 0600")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _source_state(source: Path):
    state = {part: _file_stamp(Path(str(source) + part)) for part in _PARTS}
    if state[""] is None:
        raise FileNotFoundError("未找到源记忆库")
    if state["-journal"]:
        raise MemoryConflict("源库有未结束的事务日志，请先用原程序安全关闭")
    return state


def _require_new(destination: Path) -> None:
    if any(os.path.lexists(str(destination) + part) for part in _PARTS):
        raise FileExistsError("目标已有数据库或附属文件，未覆盖")


def _stage(source: Path, temporary: Path, state: dict) -> None:
    for suffix in ("", "-wal"):
        stamp = state[suffix]
        if not stamp:
            continue
        name = str(source) + suffix
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(name, flags), "rb") as handle:
            st = os.fstat(handle.fileno())
            if (st.st_dev, st.st_ino) != stamp[:2]:
                raise MemoryConflict("源文件发生变化，请重新导入")
            with open(str(temporary) + suffix, "xb") as output:
                remaining = stamp[2]
                while remaining:
                    block = handle.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    output.write(block)
                    remaining -= len(block)
                if remaining:
                    raise MemoryConflict("复制期间源文件发生变化，请暂停写入后重试")
    if _source_state(source) != state:
        raise MemoryConflict("复制期间源文件发生变化，请暂停写入后重试")


def _schema(db):
    return {
        (name, kind): " ".join(sql.split()) if sql else None
        for name, kind, sql in db.execute(
            "SELECT name,type,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
    }


def _check_integrity(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("数据库未通过完整性检查")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("数据库包含失效引用")


def _copy_database(temporary: Path, snapshot: Path, owner: str, project: str):
    package = backend.load_engine()
    wal = Path(str(temporary) + "-wal")
    wal_size = wal.stat().st_size if wal.exists() else 0
    with closing(sqlite3.connect(temporary)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if wal_size:
            # SQLite can silently ignore an uncommitted, recycled or damaged
            # tail. Decline an ambiguous import instead of losing a correction.
            # https://www.sqlite.org/fileformat2.html#wal_file_format
            page = db.execute("PRAGMA page_size").fetchone()[0]
            busy, frames, saved = db.execute("PRAGMA main.wal_checkpoint(PASSIVE)").fetchone()
            if busy or frames < 1 or frames != saved or wal_size != 32 + frames * (24 + page):
                raise MemoryConflict("源库日志无法完整核实，先关闭原程序并检查数据库再试")
        with package.Engine(":memory:", owner) as blank:
            if _schema(db) != _schema(blank.db):
                raise ValueError("只能导入独立的 Memory Engine 0.3 数据库")
        _check_integrity(db)
        if db.execute("SELECT owner,schema_version FROM meta").fetchall() != [(owner, 3)]:
            raise PermissionError("所有者或数据库版本不匹配")
        if db.execute(
            "SELECT 1 FROM events WHERE project!=? AND (removed=0 OR project!='')", (project,)
        ).fetchone():
            raise PermissionError("请使用仅包含当前项目的记忆库")
        for family, rule in db.execute("SELECT family, rule FROM revisions"):
            try:
                parsed = package.Rule(**json.loads(rule))
            except (TypeError, ValueError) as exc:
                raise ValueError("旧库中的判断无法完整解析") from exc
            if parsed.family != family or parsed.project != project:
                raise PermissionError("请核对判断编号和范围，每次只导入一个项目")
        if db.execute("SELECT 1 FROM releases WHERE project!=?", (project,)).fetchone():
            raise PermissionError("记忆库里有其他项目的发布")
        with closing(sqlite3.connect(snapshot)) as dst:
            db.backup(dst)
            _check_integrity(dst)

    # Withdraw via the engine's own API. No historic grant is an approval of
    # the additional fields visible in a Twin card.
    with package.Engine(snapshot, owner) as engine:
        published = list(engine.db.execute("SELECT family FROM releases"))
        for row in published:
            engine.revoke(row["family"])
        engine.rebuild()
    with Memory(snapshot, owner, project) as memory:
        events = memory.db.execute("SELECT count(*) FROM events WHERE removed=0").fetchone()[0]
        lessons = len(memory.cards())
        if memory.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise MemoryConflict("导入副本无法完成检查点，已取消")
    return {"events": events, "lessons": lessons, "releases_removed": len(published)}


def import_database(
    source: Path | str, destination: Path | str, owner: str, project: str
) -> dict[str, int]:
    """Publish a verified standalone engine snapshot exactly once, never merge."""
    source, destination = _path(source), _path(destination)
    folder = destination.parent.stat()
    if os.name != "nt" and (folder.st_uid != os.geteuid() or folder.st_mode & 0o077):
        raise PermissionError("请使用本人持有的私有目标目录，权限设为 0700")
    _require_new(destination)
    state = _source_state(source)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".twin-import-") as work:
        copy = Path(work) / "source"
        snapshot = Path(work) / "ready"
        _stage(source, copy, state)
        report = _copy_database(copy, snapshot, owner, project)
        # Do not race a correction or withdrawal that landed during validation.
        if _source_state(source) != state:
            raise MemoryConflict("校验期间源库已变更，请暂停写入后重试")
        with snapshot.open("rb") as handle:
            os.fsync(handle.fileno())
        _require_new(destination)
        os.link(snapshot, destination)
    if os.name != "nt":
        fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return report
