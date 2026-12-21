"""Pull Teams channel text under the same identity and allowlist as teams_read."""

from __future__ import annotations

from datetime import datetime
import json
import re
import time
from urllib.parse import quote

from agent import teams_history, teams_reader
from agent.redact import redact_sensitive_text
from marlow_twin import memory_backend
from utils import interprocess_file_lock


def _connect(home):
    path, owner, channels = teams_history._scope(home)
    if not path.is_file():
        raise ValueError("Teams history must be initialized first")
    return memory_backend.connect(memory_backend.load_engine(), path, owner, time.time)


def seed(home, start, end):
    """Pin snapshot bounds once. Never advance a channel on reinstallation."""
    if not 0 < start < end <= time.time():
        raise ValueError("Invalid snapshot window")
    channels = teams_reader.settings(home)["channels"]
    with _connect(home) as engine, engine.tx():
        engine.db.execute("""CREATE TABLE IF NOT EXISTS teams_sync_positions(
            project TEXT PRIMARY KEY, floor REAL NOT NULL, through REAL NOT NULL)""")
        engine.db.executemany(
            "INSERT OR IGNORE INTO teams_sync_positions VALUES(?,?,?)",
            [(k, start, end) for k in channels],
        )


def _stamp(s):
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if not dt.tzinfo:
        raise ValueError("Missing Graph timezone")
    return dt.timestamp()


def _modified(m):
    return max(
        _stamp(m[k])
        for k in (
            "createdDateTime",
            "lastModifiedDateTime",
            "lastEditedDateTime",
            "deletedDateTime",
        )
        if m.get(k)
    )


def _id(m):
    if not re.fullmatch("[0-9]{1,24}", m["id"]):
        raise ValueError("Invalid Graph message ID")
    return m["id"]


def _pages(url, fetch):
    seen = set()
    while url:
        if url in seen or not url.startswith(teams_reader.GRAPH):
            raise ValueError("Invalid Graph page")
        seen.add(url)
        page = fetch(url)
        yield page["value"]
        url = page.get("@odata.nextLink")


def _changes(ref, since, fetch):
    base = (
        teams_reader.GRAPH
        + "teams/"
        + ref["team"]
        + "/channels/"
        + quote(ref["id"], safe="")
        + "/messages"
    )
    # Graph orders by activity across the whole discussion. Never use the
    # creation date of the parent, or assume replies themselves are ordered.
    for page in _pages(base + "?$top=8&$expand=replies", fetch):
        crossed = False
        for root in page:
            rid = _id(root)
            changed = _modified(root) >= since
            replies = []

            def keep(items):
                for m in items:
                    if m.get("replyToId") != rid:
                        raise ValueError("Mismatched Teams reply")
                    if _modified(m) >= since:
                        replies.append(m)

            keep(root["replies"])
            continuation = root.get("replies@odata.nextLink")
            # An older fully enumerated chain already established the boundary.
            # Keep any visible newer change on this page, but do not re-fetch
            # hundreds of old pages from a later inactive meeting every hour.
            if continuation and (not crossed or changed or replies):
                for items in _pages(continuation, fetch):
                    keep(items)
            if changed or replies:
                yield root, replies
            else:
                crossed = True
        if crossed:
            break


def _card(node):
    if isinstance(node, list):
        for child in node:
            yield from _card(child)
    elif isinstance(node, dict):
        if node.get("type") in ("TextBlock", "TextRun") and isinstance(
            node.get("text"), str
        ):
            yield node["text"]
        for key in ("body", "items", "columns", "inlines", "rows", "cells"):
            yield from _card(node.get(key))


def _text(m):
    content = m.get("body") or {}
    text = content.get("content") or ""
    if content.get("contentType") == "html":
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(text, "lxml")
        for node in soup.find_all(
            [
                "script",
                "style",
                "attachment",
                "img",
                "object",
                "iframe",
                "video",
                "audio",
            ]
        ):
            node.decompose()
        for node in soup.find_all("br"):
            node.replace_with("\n")
        for node in soup.find_all(
            ["p", "div", "li", "tr", "pre", "blockquote", "h1", "h2", "h3"]
        ):
            node.insert_after("\n")
        for node in soup.find_all(["td", "th"]):
            node.insert_after(" ")
        text = soup.get_text()
    parts = [text]
    for item in m.get("attachments") or ():
        if item.get(
            "contentType"
        ) == "application/vnd.microsoft.card.adaptive" and item.get("content"):
            try:
                parts.extend(_card(json.loads(item["content"])))
            except (ValueError, TypeError):
                pass
    raw = "\n".join(
        filter(None, [(m.get("subject") or "").strip(), "\n".join(parts).strip()])
    )
    raw = raw.replace("\x00", "").replace("\xa0", " ")
    raw = re.sub(
        r"(?i)((?:密码|password|passwd|secret|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|[?&](?:token|sig|code))\s*[:=：]\s*)[^\s&<>]{4,}",
        r"\1[已隐藏]",
        raw,
    )
    return redact_sensitive_text(
        re.sub(r"\n\s*\n\s*\n+", "\n\n", raw).strip(), force=True
    )


def _apply(engine, project, root_id, m, floor, context, counts):
    event = project + ":" + _id(m)
    old = engine.event(event)
    created = _stamp(m["createdDateTime"])
    if created < floor and not (context or old):
        return
    if not m.get("deletedDateTime") and m.get("messageType") not in (
        "message",
        "reply",
    ):
        return
    revision = int(_modified(m) * 1000000)
    if old and old["rev"] > revision:
        return
    body = "" if m.get("deletedDateTime") else _text(m)
    if not body:
        if old and m.get("deletedDateTime"):
            engine.forget(event)
            counts["deleted"] += 1
        elif old and m.get("lastEditedDateTime") and old["body"] != "[无文字]":
            body = "[无文字]"
        else:
            return
        if not body:
            return
    source = m.get("from") or {}
    author = next(
        (
            (source[k] or {})["displayName"]
            for k in ("user", "application", "device")
            if (source.get(k) or {}).get("displayName")
        ),
        "未知发言人",
    )
    author = redact_sensitive_text(author, force=True)
    if old and old["body"] == body and old["author"] == author:
        return
    if engine.observe(
        event,
        project + ":" + root_id,
        author,
        body,
        rev=revision,
        occurred=int(created),
        project=project,
        kind="quote" if created < floor else "message",
    ):
        counts["updated" if old else "added"] += 1


def sync(profile, *, authorized):
    result = {
        "status": "error",
        "channels": 0,
        "added": 0,
        "updated": 0,
        "deleted": 0,
        "failed": 0,
    }
    if not authorized():
        return result
    cfg = teams_reader.settings(profile)
    lock = profile / "teams" / "hourly.lock"
    if lock.is_symlink():
        raise PermissionError("Unsafe Teams lock")
    with interprocess_file_lock(lock), _connect(profile) as engine:
        auth = [teams_reader._token(cfg)]

        def fetch(url):
            if not authorized():
                raise PermissionError()
            return teams_reader._get(url, cfg, auth)

        for label, ref in cfg["channels"].items():
            if not authorized():
                return result
            through = time.time()
            row = engine.one(
                "SELECT floor,through FROM teams_sync_positions WHERE project=?", label
            )
            if not row or through < row["through"]:
                raise ValueError("Missing or invalid Teams checkpoint")
            counts = dict(added=0, updated=0, deleted=0)
            try:
                changes = list(_changes(ref, row["through"] - 600, fetch))
                if not authorized() or teams_reader.settings(profile) != cfg:
                    return result
                with engine.tx():
                    for root, replies in changes:
                        rid = root["id"]
                        _apply(
                            engine,
                            label,
                            rid,
                            root,
                            row["floor"],
                            bool(replies),
                            counts,
                        )
                        for m in replies:
                            _apply(engine, label, rid, m, row["floor"], False, counts)
                    engine.db.execute(
                        "UPDATE teams_sync_positions SET through=? WHERE project=?",
                        (through, label),
                    )
                result["channels"] += 1
                for key, count in counts.items():
                    result[key] += count
            except teams_reader.GraphError as exc:
                result["failed"] += 1
                if exc.args[0] in (401, 429):
                    break
            except Exception:
                result["failed"] += 1
    result["status"] = "ok" if result["channels"] == len(cfg["channels"]) else "partial"
    return result
