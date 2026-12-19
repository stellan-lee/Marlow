"""Versioned bridge to Marlow Memory Engine. Only imported on twin activation.

The v0.3 public API does not enumerate releases or join a host transaction.
Keep the schema dependency and SAVEPOINT extension here. Never write engine
tables directly. The two host tables carry receipts and explicit publication
grants, never duplicate private teaching text.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from importlib import import_module, metadata


class EngineUnavailable(RuntimeError):
    """The opted-in runtime cannot safely use the configured engine."""


class MemoryConflict(ValueError):
    """The action no longer refers to the reviewed material."""


def load_engine():
    try:
        version = metadata.version("marlow-memory-engine")
        if version != "0.3.0":
            raise EngineUnavailable("This version of Marlow requires Marlow Memory Engine 0.3.0")
        marlow_memory = import_module("marlow_memory")
    except ImportError as exc:
        raise EngineUnavailable(
            "Install Marlow Memory Engine 0.3.0 before enabling the twin"
        ) from exc

    return marlow_memory


def lesson_spans(engine, family, version):
    """Load the owner's original condition and exception using the public tracer."""
    learning = import_module("marlow_memory.learning")
    return learning.trace(engine, family, version)["evidence"]


def connect(package, path, owner, clock):
    class TransactionalEngine(package.Engine):
        @contextmanager
        def tx(self, write=True):
            if not self.db.in_transaction:
                with super().tx(write):
                    yield
                return
            # SQLite permits the same name at nested levels. ROLLBACK TO
            # retains the savepoint, so always release it after rollback.
            self.db.execute("SAVEPOINT twin_memory_api")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK TO twin_memory_api")
                raise
            finally:
                self.db.execute("RELEASE twin_memory_api")

    try:
        engine = TransactionalEngine(path, owner, clock=clock)
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" in str(exc).lower():
            raise EngineUnavailable("Marlow Memory Engine requires SQLite FTS5") from exc
        raise
    try:
        with engine.tx():
            if engine.one("SELECT schema_version FROM meta WHERE slot=1")[0] != 3:
                raise EngineUnavailable("Unsupported Marlow Memory Engine schema")
            # A tombstoned event keeps its reserved identity. This prevents
            # an old confirmation from silently recreating a forgotten lesson.
            engine.db.execute("""
                CREATE TABLE IF NOT EXISTS twin_memory_receipts(
                    event TEXT PRIMARY KEY REFERENCES events(id),
                    project TEXT NOT NULL,
                    family TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    UNIQUE(family, version)
                )
            """)
            # v0.3 only approves public advice and an optional question.
            # The twin additionally requires explicit approval of conditions.
            # Replacing or deleting the engine release erases this approval.
            engine.db.execute("""
                CREATE TABLE IF NOT EXISTS twin_memory_grants(
                    family TEXT PRIMARY KEY REFERENCES releases(family) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    condition TEXT NOT NULL,
                    exception TEXT NOT NULL,
                    digest TEXT NOT NULL
                )
            """)
        return engine
    except BaseException:
        engine.close()
        raise


def revisions(db, project, now, *, family=None, include_paused=False):
    """Current rules with valid evidence only. Never return a stale ancestor."""
    return db.execute(
        """
        SELECT r.family, r.version, r.rule, f.paused,
               m.project AS managed_project,
               (SELECT count(*) FROM cases c WHERE c.family=f.id
                AND c.category='correction') AS corrections
        FROM families f
        JOIN revisions r ON r.family=f.id AND r.version=f.version
        LEFT JOIN twin_memory_receipts m ON m.family=f.id AND m.version=f.version
        WHERE (:family IS NULL OR f.id=:family)
          AND (:include_paused OR f.paused=0)
          AND r.status='active' AND r.starts<=:now AND (r.ends IS NULL OR r.ends>:now)
          AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.family=f.id AND d.state='open')
          AND EXISTS (SELECT 1 FROM sources s WHERE s.family=f.id AND s.version=f.version)
          AND NOT EXISTS (
              SELECT 1 FROM sources s LEFT JOIN events e ON e.id=s.event
              WHERE s.family=f.id AND s.version=f.version
                AND (e.id IS NULL OR e.removed!=0 OR e.project!=:project OR e.rev!=s.rev)
          )
        ORDER BY f.id
    """,
        {"project": project, "now": now, "family": family, "include_paused": include_paused},
    )


def publications(db, project, purpose, now, guest):
    """Guest view, independent of the private Rule and event body columns."""
    return db.execute(
        """
        SELECT p.family, p.version, p.audience, p.summary, p.expires,
               g.condition, g.exception, g.digest, coalesce(q.question, '') AS question
        FROM twin_memory_grants g
        JOIN releases p USING(family, version)
        JOIN families f ON f.id=p.family AND f.version=p.version
        JOIN revisions r ON r.family=f.id AND r.version=f.version
        JOIN twin_memory_receipts m ON m.family=f.id AND m.version=f.version
        LEFT JOIN public_questions q ON q.family=p.family
        WHERE m.project=:project AND p.project=:project AND p.purpose=:purpose
          AND p.expires>:now AND f.paused=0 AND r.status='active'
          AND r.starts<=:now AND (r.ends IS NULL OR r.ends>:now)
          AND (:guest IS NULL OR EXISTS (
              SELECT 1 FROM members WHERE id=:guest AND enabled=1
          ))
          AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.family=f.id AND d.state='open')
        ORDER BY p.family
    """,
        {"project": project, "purpose": purpose, "now": now, "guest": guest},
    )
