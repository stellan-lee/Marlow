"""Import a closed Teams text snapshot as external evidence, never as lessons."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from agent import shared_knowledge as shared
from agent.redact import redact_sensitive_text
from agent.teams_reader import settings
from marlow_twin import memory_backend


def _scope(home):
    cfg = settings(home)
    binding = json.dumps([cfg["tenant"], cfg["user"], cfg["channels"]], sort_keys=True)
    owner = "teams-" + sha256(binding.encode()).hexdigest()
    path = Path(home) / "teams" / "history.sqlite3"
    if path.parent.is_symlink() or path.is_symlink():
        raise PermissionError("Invalid Teams memory path")
    return path, owner, cfg["channels"]


def import_snapshot(home, source):
    """Import all rows atomically. Replaying the same source is a no-op."""
    path, owner, channels = _scope(home)
    source = Path(source).absolute()
    if not source.is_file() or source.is_symlink():
        raise ValueError("Expected a regular Teams snapshot")
    stats = dict(inserted=0, posts=0, replies=0, context=0)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        # Earlier local archives predate the account fingerprint. Always
        # require the full channel mapping and verify any declared binding.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone():
            bindings = db.execute("SELECT value FROM metadata WHERE key='owner'").fetchall()
            if bindings and (len(bindings) != 1 or bindings[0][0] != owner):
                raise PermissionError("Teams archive belongs to another profile")
        expected = {item["id"]: key for key, item in channels.items()}
        rows = db.execute("SELECT id, team, name, status FROM channels").fetchall()
        # Legacy snapshots used the first word of a localized team name.
        if (len(rows) != len(channels) or set(expected) != {r["id"] for r in rows}
                or any(r["status"] != "done" or expected[r["id"]] not in (
                    r["team"] + " / " + r["name"],
                    r["team"].partition(" ")[0] + " / " + r["name"],
                ) for r in rows)):
            raise PermissionError("Teams channels do not match approved snapshot")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The Twin transaction bridge nests observe() under one host transaction.
        with memory_backend.connect(memory_backend.load_engine(), path, owner, time.time) as engine, engine.tx():
            for row in db.execute("SELECT * FROM messages"):
                project = expected[row["channel_id"]]
                mid, root = row["id"], row["root_id"]
                if not all(re.fullmatch("[0-9]{1,30}", value) for value in (mid, root)):
                    raise ValueError("Invalid Teams message identity")
                context = row["context_only"]
                if context not in (0, 1) or (context and mid != root):
                    raise ValueError("Invalid historical context")
                created = datetime.fromisoformat(row["created"].replace("Z", "+00:00"))
                if created.tzinfo is None:
                    raise ValueError("Missing Teams timezone")
                body = "\n".join(filter(None, (row["subject"], row["body"])))
                added = engine.observe(
                    f"{project}:{mid}", f"{project}:{root}",
                    redact_sensitive_text(row["author"] or "未知发言人", force=True),
                    redact_sensitive_text(body, force=True), project=project,
                    occurred=int(created.timestamp()), kind="quote" if context else "message",
                )
                stats["inserted"] += int(added)
                stats["context" if context else "posts" if mid == root else "replies"] += 1
    return stats


def _preferred_channels(channels, query):
    """Match full labels or bilingual channel names. Resolve ties by team."""
    q = query.casefold().replace(" ", "")
    candidates, qualified = [], []
    for label in channels:
        team, name = label.casefold().split(" / ", 1)
        parts = name.split()
        aliases = [name.replace(" ", "")]
        if len(parts) == 2 and parts[0].isascii() != parts[1].isascii():
            aliases.extend(parts)
        if any(alias in q for alias in aliases):
            candidates.append(label)
            if team.replace(" ", "") in q:
                qualified.append(label)
    return qualified or candidates


def search(home, query, limit=5):
    """Read the engine's current visible revisions without creating or migrating a DB."""
    if not isinstance(query, str) or not query.strip() or limit < 1:
        return []
    path, owner, channels = _scope(home)
    if not path.is_file():
        return []
    memory_backend.load_engine()  # Require the same v0.3 retrieval API and schema.
    from marlow_memory import retrieval

    notes = shared._notes(Path(home))
    suppressed = set(notes["suppressed"])
    excluded = set(notes["excluded"])
    result = []
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM meta WHERE slot=1 AND owner=? AND schema_version=3",
                          (owner,)).fetchone():
            return []
        terms = sorted(shared._terms(query) - {"teams"}, key=lambda t: (-len(t), t))[:24]
        keywords = " ".join(terms)[:512] or query.strip()[:60]
        hits = retrieval.search(db, keywords, mode="any", limit=min(limit * 5, 50),
                                kinds=["message", "quote", "model"])
        # Prefer records in a specifically named channel, preserving cross-channel hits.
        preferred = _preferred_channels(channels, query)
        if len(preferred)==1:
            local = retrieval.search(db, keywords, project=preferred[0], mode="any",
                                     limit=min(limit*5,50), kinds=["message","quote","model"])
            hits = local + [h for h in hits if h["project"] != preferred[0]]
        for hit in hits:
            project = hit["project"]
            session = hit["session"]
            if project not in channels or session in excluded:
                continue
            text = shared._clean(hit["body"], suppressed)
            if not text:
                continue
            author = shared._clean(hit["author"], suppressed) or "未知发言人"
            stamp = datetime.fromtimestamp(hit["occurred"], timezone(timedelta(hours=8)))
            root = session.rsplit(":", 1)[-1]
            role = "旧主帖" if hit["kind"] == "quote" else "主帖" if session == hit["id"] else "回复"
            title = f"Teams 历史 {project} · {stamp:%Y-%m-%d %H:%M %z} {author} {role} · thread_id={root}"
            snippet = shared._window(query, text, cap=900)
            if hit["kind"] == "model":
                parent = db.execute(
                    """SELECT e.author,e.body FROM derived d JOIN events e ON e.id=d.parent
                       WHERE d.child=? AND e.rev=d.parent_rev AND e.removed=0
                       AND e.project=? AND e.session=? AND e.kind='message'""",
                    (hit["id"], project, session)).fetchone()
                if not (parent and shared._clean(parent["body"], suppressed)
                        and shared._clean(parent["author"], suppressed)):
                    continue
                title = f"Teams 自动整理 {project} · {stamp:%Y-%m-%d %H:%M %z} · thread_id={root}"
            elif role == "回复":
                parent = db.execute("""SELECT kind,body FROM events WHERE id=? AND project=?
                                       AND session=? AND removed=0""", (session, project, session)).fetchone()
                if parent and (body := shared._clean(parent["body"], suppressed)):
                    label = "旧主帖" if parent["kind"] == "quote" else "主帖"
                    snippet += f"\n{label}片段：{shared._window(query, body, cap=280)}"
            result.append({"title": title, "text": snippet})
            if len(result) >= min(limit, 10):
                break
    return result
