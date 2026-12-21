"""Consent-bound, two-way work summaries. Never store the input or a chat identifier."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from datetime import datetime
from hashlib import sha256
import json
import logging
import os
from threading import BoundedSemaphore, Lock

from agent import work_digest
from agent.personal_memory import _terms, _TRANSIENT, _FORGET
from gateway.config import Platform
from gateway.personal_followups import _binding, _destination, _verified
from marlow_cli.config import read_raw_config
from utils import atomic_json_write, interprocess_file_lock

logger = logging.getLogger(__name__)
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="work-summary")
_slots = BoundedSemaphore(12)
_pending = set()
_guard = Lock()


def _hash(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _routes(home):
    config = read_raw_config()
    owner = _destination(config)
    if not owner or owner.platform != Platform.TELEGRAM or not _verified(home, owner):
        raise PermissionError("Unverified work owner")
    extra = config["platforms"]["feishu"]["extra"]
    app = str(extra.get("app_id") or os.getenv("FEISHU_APP_ID", "")).strip()
    return owner, {_hash("feishu", app, chat) for chat, rule in extra["group_rules"].items()
                   if app and chat and rule.get("policy") == "mention_qa"
                   and rule.get("memory_since_ms", 0) > 0}


class TeamWork:
    def __init__(self, home, binding):
        self.home, self.binding = home, binding
        self.scope = binding["scope"]
        self.path = home / "team-work" / (_hash(binding) + ".json")
        self.lock = self.path.with_suffix(".lock")

    @classmethod
    def active(cls, home, scope=None, *, user=None, chat=None):
        try:
            path = home / "team-work" / "consent.json"
            if not path.is_file() or path.resolve() != path:
                return None
            binding = json.loads(path.read_text())
            owner, groups = _routes(home)
            if (binding["owner"] != _binding(home, owner) or binding["scope"] not in groups
                    or type(binding["since"]) is not int or binding["since"] <= 0):
                return None
            if scope is not None:
                if scope != binding["scope"]:
                    return None
            elif (user, chat) != (owner.user_id, owner.chat_id):
                return None
            journal = cls(home, binding)
            if journal.path.is_symlink() or journal.lock.is_symlink():
                return None
            return journal
        except Exception:
            logger.warning("Work sharing disabled: cannot validate binding")
            return None

    def _read(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {"rows": {}, "epoch": 0}

    def snapshot(self, query, channel):
        state = self._read()
        terms = _terms(query)
        rows = [row for row in state["rows"].values()
                if row.get("summary") and row["channel"] == channel]
        # Group edits and forget operations remain authoritative even after
        # an interruption between the engine commit and a summary update.
        if channel == "feishu" and rows:
            path = self.home / "feishu-group-memory" / (self.scope + ".sqlite3")
            current = set()
            if path.resolve() == path and path.is_file():
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    current = set(db.execute(
                        "SELECT id, rev FROM events WHERE project=? AND removed=0", (self.scope,)
                    ))
            rows = [r for r in rows if (r["event"], r["rev"]) in current]
        rows.sort(key=lambda r: (len(terms & _terms(r["summary"])), r["rev"]), reverse=True)
        label = "群内工作摘要" if channel == "feishu" else "团队工作摘要"
        # Retire a private thread only on edits or withdrawal, not every
        # addition. A missing source after a partial update also invalidates it.
        projected = sum(1 for r in state["rows"].values() if r.get("summary") and r["channel"] == channel)
        epoch = (state["epoch"], projected - len(rows))
        return [{"title": label + datetime.fromtimestamp(r["rev"] / 1000).strftime(" %Y-%m-%d %H:%M"),
                 "text": r["summary"]} for r in rows[:12]], epoch

    def _finish(self, key, rev, text, job):
        try:
            try:
                summary = work_digest.summarize(self.home, text, raise_on_error=True)
            except RuntimeError:
                # Retry transport errors once. Never retry an explicit rejection.
                summary = work_digest.summarize(self.home, text, raise_on_error=True)
            active = self.active(self.home, self.scope)
            if not active or active.binding != self.binding:
                return
            with interprocess_file_lock(self.lock):
                state = self._read()
                row = state["rows"].get(key)
                if row and row["rev"] == rev and not row.get("removed"):
                    row.pop("pending", None)
                    if summary:
                        row["summary"] = summary
                    atomic_json_write(self.path, state, mode=0o600)
        except Exception:
            logger.warning("Work summary unavailable")
        finally:
            with _guard:
                _pending.discard(job)
            _slots.release()

    def update(self, channel, source, text, rev, *, edit=False):
        if rev < self.binding["since"]:
            return False
        eligible = (text and not _TRANSIENT.search(text) and not _FORGET.search(text)
                    and work_digest._eligible_text(text))
        if not eligible and not edit:
            return False
        key = _hash(channel, source)
        with interprocess_file_lock(self.lock):
            state = self._read()
            old = state["rows"].get(key)
            # Pending input is intentionally volatile. Only a finished summary
            # or withdrawal is terminal. Redelivery can retry interrupted work.
            if old and (old["rev"] > rev or old.get("removed") or (
                    old["rev"] == rev and text is not None and old.get("summary"))):
                return False
            if old and old.get("summary"):
                state["epoch"] += 1
            state["rows"][key] = {"rev": rev, "channel": channel, "removed": text is None}
            if channel == "feishu":
                state["rows"][key]["event"] = source
                if eligible:
                    state["rows"][key]["pending"] = True
            atomic_json_write(self.path, state, mode=0o600)
        return self._queue(key, rev, text) if eligible else True

    def resume_group(self, engine):
        """On the next mention recover interrupted jobs, never scan or replay chats."""
        for key, row in self._read()["rows"].items():
            if (not row.get("pending") or row["channel"] != "feishu"
                    or row["rev"] < self.binding["since"] or row.get("removed")):
                continue
            event = engine.event(row["event"])
            if (event and event["project"] == self.scope and event["rev"] == row["rev"]
                    and self._queue(key, row["rev"], event["body"])):
                break

    def _queue(self, key, rev, text):
        job = (self.path, key, rev)
        with _guard:
            if job in _pending:
                return False
            _pending.add(job)
        # The gateway invokes update off the event loop. Apply backpressure
        # there on bursts instead of discarding work or persisting raw input.
        _slots.acquire()
        try:
            _workers.submit(self._finish, key, rev, text, job)
        except Exception:
            with _guard:
                _pending.discard(job)
            _slots.release()
            raise
        return True


def record_owner(home, event):
    """Only a genuine new owner text is eligible, never history or quoted text."""
    from gateway.platforms.base import MessageType

    source = event.source
    if (source.platform != Platform.TELEGRAM or source.chat_type != "dm" or source.thread_id
            or source.is_bot or event.internal or event.message_type != MessageType.TEXT
            or not event.message_id or not event.raw_message or not event.raw_user_message):
        return None
    work = TeamWork.active(home, user=source.user_id, chat=source.chat_id)
    if not work:
        return None
    message = event.raw_message
    if (message.text != event.raw_user_message or event.text != message.text
            or str(message.message_id) != event.message_id
            or str(message.from_user.id) != source.user_id or str(message.chat.id) != source.chat_id
            or message.from_user.is_bot or any(getattr(message, name, None)
                for name in ("forward_origin", "via_bot", "sender_chat", "edit_date", "is_automatic_forward"))):
        return None
    rev = int(message.date.timestamp() * 1000)
    if event.text.strip() in {"取消共享", "撤回共享"} and event.reply_to_message_id:
        removed = work.update("telegram", str(event.reply_to_message_id), None, rev, edit=True)
        return "已撤回这条工作摘要，已发出的消息仍保留。" if removed else "没有新的共享记录可撤回。"
    if not event.reply_to_message_id:
        work.update("telegram", event.message_id, event.text, rev)
    return None
