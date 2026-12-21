"""Private, host-authorized evidence in the existing owner Twin database.

Only the host supplies records. Search returns opaque host keys, never historical
text, so an access check or a local suppression can take effect before a write.
"""

from __future__ import annotations

import unicodedata
import uuid

from . import ledger
from .config import Settings, digest, prepare_database
from .memory import Memory, MemoryConflict

_SESSION = "personal:authorized"
_TABLE = "twin_personal_sources"


def _project(scope):
    # Twin profile names cannot contain ':'. Explicit teaching searches can
    # never see these records, including between a withdrawal and the next sync.
    return "personal:" + digest(scope)


def _reconcile(memory, records, writable):
    engine = memory._engine
    db = memory.db
    if writable:
        db.execute("""
            CREATE TABLE IF NOT EXISTS twin_personal_sources(
                handle TEXT PRIMARY KEY, event TEXT UNIQUE NOT NULL REFERENCES events(id)
            )
        """)
    elif not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)
    ).fetchone():
        return {}

    previous = dict(db.execute("SELECT handle, event FROM twin_personal_sources"))
    current = {}
    for key, (scope, kind, body) in records.items():
        if kind not in {"message", "quote", "model"}:
            raise ValueError("Invalid personal evidence type")
        handle = digest(key)
        event = previous.pop(handle, None)
        row = engine.event(event) if event else None
        if event and not row:
            # An independent engine forget or quarantine wins over a stale
            # connector snapshot. Do not regenerate an ID on a retry.
            continue
        if row and row["session"] != _SESSION:
            raise MemoryConflict("Personal source binding changed")
        author = memory.owner if kind == "message" else "external:" + kind
        expected = dict(author=author, kind=kind, body=body, project=_project(scope))
        if not row or any(row[field] != value for field, value in expected.items()):
            if not writable:
                continue
            # Explicit forget reserves an ID permanently. A fresh grant after
            # removal starts a different event, never reuses the old identity.
            event = event or "personal:" + uuid.uuid4().hex
            if not engine.observe(
                event, _SESSION, rev=row["rev"] + 1 if row else 1, **expected
            ):
                raise MemoryConflict("Personal evidence was withdrawn")
            if not row:
                db.execute(
                    "INSERT INTO twin_personal_sources VALUES(?,?)", (handle, event)
                )
        current[event] = key

    if writable:
        for handle, event in previous.items():
            row = engine.event(event)
            if row:
                if row["session"] != _SESSION:
                    raise MemoryConflict("Personal source binding changed")
                engine.forget(event)
            db.execute("DELETE FROM twin_personal_sources WHERE handle=?", (handle,))
    return current


def _rank(hit):
    # Merge the two authorized project searches in Engine 0.3 rank order.
    match = hit["match"]
    return (
        -len(match["matched"]),
        -int(match["contiguous"]),
        match["extra_fragments"],
        -match["source_priority"],
        -hit["occurred"],
        hit["id"],
    )


def _search(memory, current, query, project):
    query = query.strip()
    if not query or not current or len(query) > 512 or "\0" in query:
        return []
    normalized = unicodedata.normalize("NFKC", query).casefold()
    mode = "related" if len(normalized) <= 64 else "phrase"
    hits = []
    for scope in {"", project}:
        try:
            rows = memory._engine.search(
                query,
                project=_project(scope),
                session=_SESSION,
                limit=100,
                mode=mode,
                explain=True,
            )
        except ValueError:
            # Chat input can exceed the engine's query grammar limits. Only
            # the lexical lookup is optional, not withdrawals or owner rules.
            return []
        hits.extend(row for row in rows if row["id"] in current)
    return [current[row["id"]] for row in sorted(hits, key=_rank)[:100]]


def _approved(cfg, memory):
    cards = memory.cards()
    links = {
        family: (ref, revision)
        for family, ref, revision in memory.db.execute(
            "SELECT family,ref,revision FROM twin_links"
        )
    }
    if links:
        try:
            valid = ledger.index_for(cfg).valid_links(links.values())
        except (OSError, ValueError):
            valid = set()
        cards = [
            card
            for card in cards
            if card.family not in links or links[card.family] in valid
        ]
    checked = memory.validate(
        [card.key for card in cards], expected_generation=memory.generation
    )
    return [
        dict(when=card.when, text=card.text, why=card.why, unless=card.unless)
        for card in checked
    ]


def snapshot(
    cfg: Settings,
    records: dict[str, tuple[str, str, str]],
    query: str,
    project: str,
    *,
    writable: bool,
) -> tuple[list[str], list[dict], str]:
    """Reconcile the complete owner snapshot and return authorized hits and lessons."""
    if cfg.guests or type(writable) is not bool:
        raise PermissionError("An owner-only Twin profile is required")
    if not writable and not cfg.database.exists():
        return [], [], digest([])
    with (
        Memory(prepare_database(cfg), cfg.owner, cfg.project) as memory,
        memory.atomic(write=writable),
    ):
        if writable:
            ledger.schema(memory)
        else:
            memory.db.execute("PRAGMA query_only=ON")
            scope = memory.db.execute(
                "SELECT project,format FROM twin_scope WHERE singleton=1"
            ).fetchone()
            if not scope or tuple(scope) != (cfg.project, 1):
                raise PermissionError("Wrong Twin project or schema")
        current = _reconcile(memory, records, writable)
        matches = _search(memory, current, query, project)
        cards = _approved(cfg, memory)
        return matches, cards, digest(cards)
